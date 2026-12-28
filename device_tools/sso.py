"""Signing in to the admin page with OpenID Connect (Authentik, Keycloak and others).

The authorization code flow with PKCE, state and nonce. Those three wait in the visitor's own cookie,
so half-finished sign-ins take no memory here. This says who someone is and which of our two groups they're
in; admin_app.py decides what they may do.
"""

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from .config import Settings

log = logging.getLogger("device-tools.sso")

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
METADATA_LIFETIME_S = 3600
CLOCK_SKEW_S = 60


class SignInFailed(Exception):
    """`reason` is a short code the page explains; `detail` is only for the log."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason


@dataclass(frozen=True)
class Person:
    issuer: str
    subject: str  # the provider's permanent ID for this person
    name: str
    email: str | None
    in_admin_group: bool
    in_user_group: bool


def _printable(value, limit: int) -> str:
    return "".join(c for c in value if c.isprintable()).strip()[:limit] if isinstance(value, str) else ""


def _secure(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost"))


class SingleSignOn:
    def __init__(self, settings: Settings, redirect_uri: str):
        self.settings, self.redirect_uri = settings, redirect_uri
        self._metadata: dict | None = None
        self._keys: jwt.PyJWKSet | None = None
        self._fetched = 0.0
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        s = self.settings
        return bool(s.oidc_issuer and s.oidc_client_id and s.oidc_client_secret and s.oidc_admin_group)

    @staticmethod
    async def _json(request) -> dict:
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
                response = await http.send(request)
                data = response.json()
        except (httpx.HTTPError, ValueError) as e:
            raise SignInFailed("unreachable", f"{request.url.copy_with(query=None)}: {type(e).__name__}") from None
        if response.status_code != 200 or not isinstance(data, dict):
            problem = data.get("error") if isinstance(data, dict) else None
            raise SignInFailed("refused", f"{request.url.copy_with(query=None)}: {response.status_code} {problem or ''}")
        return data

    async def _provider(self, fresh: bool = False) -> tuple[dict, jwt.PyJWKSet]:
        async with self._lock:
            age = time.monotonic() - self._fetched
            if self._metadata and age < (10 if fresh else METADATA_LIFETIME_S):
                return self._metadata, self._keys
            issuer = self.settings.oidc_issuer.rstrip("/")
            metadata = await self._json(httpx.Request("GET", f"{issuer}/.well-known/openid-configuration"))
            if str(metadata.get("issuer", "")).rstrip("/") != issuer:
                raise SignInFailed("setup", f"the provider calls itself {metadata.get('issuer')!r}, not OIDC_ISSUER")
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not _secure(str(metadata.get(name, ""))):
                    raise SignInFailed("setup", f"the provider's {name} isn't https")
            try:
                keys = jwt.PyJWKSet.from_dict(await self._json(httpx.Request("GET", metadata["jwks_uri"])))
            except jwt.PyJWTError as e:
                raise SignInFailed("setup", f"no usable signing keys; choose a signing key in the provider ({e})") from None
            self._metadata, self._keys, self._fetched = metadata, keys, time.monotonic()
            return metadata, keys

    async def start(self) -> tuple[str, str]:
        """Returns where to send the visitor, and what to keep in their cookie."""
        metadata, _ = await self._provider()
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode({
            "response_type": "code", "client_id": self.settings.oidc_client_id, "redirect_uri": self.redirect_uri,
            "scope": "openid profile email", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        endpoint = metadata["authorization_endpoint"]
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", ".".join((state, nonce, verifier))

    async def finish(self, query, kept: str) -> Person:
        """Check the visitor's return from the provider; returns who they are."""
        state, nonce, verifier = parts if len(parts := kept.split(".")) == 3 else ("", "", "")
        if not state or not hmac.compare_digest(state.encode(), query.get("state", "").encode()):
            raise SignInFailed("expired", "the state doesn't match this browser")
        if "error" in query or not query.get("code"):
            raise SignInFailed("refused", f"the provider answered {query.get('error', 'without a code')[:80]!r}")
        s = self.settings
        metadata, _ = await self._provider()
        tokens = await self._json(httpx.Request("POST", metadata["token_endpoint"], data={
            "grant_type": "authorization_code", "code": query["code"], "redirect_uri": self.redirect_uri,
            "client_id": s.oidc_client_id, "client_secret": s.oidc_client_secret, "code_verifier": verifier,
        }))
        claims = await self._claims(tokens.get("id_token"), nonce)
        name = next((n for k in ("name", "preferred_username", "email") if (n := _printable(claims.get(k), 80))), "No name")
        groups = claims.get("groups")
        if not isinstance(groups, list):
            groups = []
        return Person(claims["iss"], claims["sub"], name, _printable(claims.get("email"), 200) or None,
                      in_admin_group=s.oidc_admin_group in groups,
                      in_user_group=bool(s.oidc_user_group) and s.oidc_user_group in groups)

    async def _claims(self, id_token, nonce: str) -> dict:
        if not isinstance(id_token, str):
            raise SignInFailed("setup", "the provider sent no ID token")
        try:
            header = jwt.get_unverified_header(id_token)
            if header.get("alg") not in ALGORITHMS:
                raise SignInFailed("setup", f"ID token signed with {header.get('alg')}; choose a signing key in the provider")
            metadata, keys = await self._provider()
            key = self._key(keys, header.get("kid"))
            if key is None:  # the provider may have changed its keys
                metadata, keys = await self._provider(fresh=True)
                key = self._key(keys, header.get("kid"))
            if key is None:
                raise SignInFailed("setup", "ID token signed with an unknown key")
            claims = jwt.decode(id_token, key, algorithms=ALGORITHMS, audience=self.settings.oidc_client_id,
                                issuer=metadata["issuer"], leeway=CLOCK_SKEW_S,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as e:
            raise SignInFailed("setup", f"bad ID token: {e}") from None
        if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
            raise SignInFailed("expired", "the nonce doesn't match this browser")
        return claims

    @staticmethod
    def _key(keys: jwt.PyJWKSet, kid):
        usable = [k for k in keys.keys if k.public_key_use in (None, "sig")]
        if kid is None:
            return usable[0] if len(usable) == 1 else None
        return next((k for k in usable if k.key_id == kid), None)
