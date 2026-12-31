"""Phone certificates (mTLS): checks the one a phone presents, and gets new ones from step-ca.

The reverse proxy does the TLS part: it checks the phone's certificate and passes it on in headers. Those
count only together with a secret the proxy adds, so nobody else can make them up, even if a proxy
setting goes missing.

A phone may use only the certificate issued to it here. The proxy accepts anything the CA signed, so
its word alone isn't enough. PROTOCOL.md describes the phone's side.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

import httpx
import jwt
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .store import Device, Store

log = logging.getLogger("device-tools.certificates")

TOKEN_LIFETIME = 60
CLOCK_SKEW = 30


class Refused(Exception):
    """The phone may not go on without a (different) certificate."""


class BadRequest(Exception):
    pass


class CaProblem(Exception):
    pass


@dataclass(frozen=True)
class Issued:
    chain: str
    fingerprint: str
    expires: float


def _public(key) -> bytes:
    return key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)


def serial(number: int) -> str:
    """As step-ca's tools and dashboards usually show it."""
    return format(number, "x")


def common_name(name: x509.Name) -> str:
    return next((a.value for a in name.get_attributes_for_oid(NameOID.COMMON_NAME)), "") or name.rfc4514_string()


def fingerprint(cert: x509.Certificate) -> str:
    return hashlib.sha256(cert.public_bytes(Encoding.DER)).hexdigest()


def read_request(pem) -> x509.CertificateSigningRequest:
    """Only the key counts. The certificate's name is decided here, so a request that asks for one is refused."""
    try:
        csr = x509.load_pem_x509_csr(pem.encode())
        key, signed = csr.public_key(), csr.is_signature_valid
        named = len(list(csr.subject)) or len(csr.extensions)
    except (AttributeError, ValueError, TypeError, UnsupportedAlgorithm, InvalidSignature, x509.DuplicateExtension):
        raise BadRequest("that isn't a certificate request") from None
    if not (isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name in ("secp256r1", "secp384r1")):
        raise BadRequest("the key must be P-256 or P-384")
    if not signed:
        raise BadRequest("the request's signature is wrong")
    if named:
        raise BadRequest("leave the name and extensions empty")
    return csr


# What the proxy says in X-Client-Verify when it checked a certificate, and the header the certificate is then in. It has to say
# where to look, because a proxy passes on headers it doesn't know, and a visitor could have made those up.
CERTIFICATE_IN = {"SUCCESS": "x-client-cert", "TRAEFIK": "x-forwarded-tls-client-cert"}


def read_shown(headers) -> x509.Certificate | None:
    """The certificate the proxy passed on, or None if the device showed none. Raises ValueError if it can't be read.

    nginx sends escaped PEM. Caddy and Traefik send only the base64 in it, Traefik also the issuers after a comma.
    """
    where = CERTIFICATE_IN.get(headers.get("x-client-verify", ""))
    text = unquote(headers.get(where, "")).split(",")[0].strip() if where else ""
    if not text:
        return None
    if text.startswith("-----BEGIN"):
        return x509.load_pem_x509_certificate(text.encode())
    return x509.load_der_x509_certificate(base64.b64decode(text, validate=True))


class Certificates:
    def __init__(self, settings, store: Store):
        self.settings, self.store = settings, store
        self.on = settings.mtls != "off"
        self.expected: dict[str, dict | None] = {}  # test requests on their way through the proxy, and how they arrived
        if not self.on:
            return
        try:
            self._key = json.loads(Path(settings.ca_key_file).read_text())
            self._signer = jwt.PyJWK(self._key)
            if "d" not in self._key or not self._key.get("kid"):
                raise ValueError("it needs a private key with a kid")
        except (OSError, ValueError, jwt.PyJWTError) as e:
            raise SystemExit(f"CA_KEY_FILE can't be used: {e}") from None
        try:
            self._tls = ssl.create_default_context(cafile=settings.ca_roots)
        except OSError as e:
            raise SystemExit(f"CA_ROOTS can't be used: {e}") from None

    # Checking

    def from_proxy(self, headers) -> bool:
        return self.on and hmac.compare_digest(headers.get("x-client-proxy", "").encode(), self.settings.proxy_secret.encode())

    def presented(self, headers) -> x509.Certificate | None:
        """The certificate the proxy checked on this connection, if any."""
        if not self.from_proxy(headers):
            return None
        try:
            return read_shown(headers)
        except ValueError:
            log.warning("the proxy sent a certificate that can't be read")
            return None

    def arrived(self, headers):
        """Notes how a test request looked after the proxy. Anyone else's request is ignored."""
        nonce = headers.get("x-device-tools-check", "")
        if nonce in self.expected:
            cert = self.presented(headers)
            self.expected[nonce] = {"proxy": self.from_proxy(headers), "fingerprint": cert and fingerprint(cert)}

    def check(self, device: Device, headers) -> bool:
        """True if the phone proved itself with its certificate, False if it doesn't have one yet.

        Once a phone has used a certificate its token alone isn't enough, or a stolen token would do.
        """
        if not self.on:
            return False
        shown = self.presented(headers)
        if shown and self.store.use_certificate(device.id, fingerprint(shown), serial(shown.serial_number)):
            return True
        if device.cert_fingerprint:
            raise Refused("certificate_revoked" if device.cert_revoked else "certificate_mismatch")
        return False

    def wanted(self, device: Device, verified: bool) -> bool:
        """Whether the phone should ask for a certificate now: it has none, or its own runs out soon."""
        return self.on and (not verified or device.cert_expires - self.store.clock() < self.settings.renew_before)

    # The CA

    @property
    def key_id(self) -> str:
        return self._key["kid"]

    def is_own_key(self, public: dict) -> bool:
        return all(public.get(k) == self._key.get(k) for k in ("kid", "crv", "x", "y"))

    def ca(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.settings.ca_url, verify=self._tls, timeout=15)

    def _token(self, audience: str, subject: str, **more) -> str:
        now = int(time.time())
        return jwt.encode({"iss": self.settings.ca_provisioner, "aud": audience, "sub": subject, "jti": secrets.token_hex(16),
                           "iat": now, "nbf": now - CLOCK_SKEW, "exp": now + TOKEN_LIFETIME, **more},
                          self._signer.key, algorithm=self._signer.algorithm_name, headers={"kid": self.key_id})

    async def issue(self, device: Device, csr: x509.CertificateSigningRequest) -> Issued:
        """Has step-ca sign this one request, under the phone's ID."""
        sign = f"{self.settings.ca_url}/1.0/sign"
        digest = hashlib.sha256(csr.public_bytes(Encoding.DER)).digest()
        token = self._token(sign, device.id, cnf={"x5rt#S256": base64.urlsafe_b64encode(digest).rstrip(b"=").decode()})
        try:
            async with self.ca() as http:
                r = await http.post(sign, json={"csr": csr.public_bytes(Encoding.PEM).decode(), "ott": token})
        except httpx.HTTPError as e:
            raise CaProblem(f"can't reach the CA: {type(e).__name__} {e}") from None
        if r.status_code != 201:
            raise CaProblem(f"the CA answered {r.status_code}: {r.text[:300]}")
        try:
            chain = [x509.load_pem_x509_certificate(c.encode()) for c in r.json()["certChain"]]
            cert = chain[0]
            names = [a.value for a in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
            uses = list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, x509.ExtensionNotFound) as e:
            raise CaProblem(f"the CA's answer can't be used: {type(e).__name__}") from None
        # A mistake in the CA's settings should show up here, not as a phone that can't connect.
        if names != [device.id] or uses != [ExtendedKeyUsageOID.CLIENT_AUTH] or _public(cert.public_key()) != _public(csr.public_key()):
            raise CaProblem("the CA's certificate isn't the one asked for; check the provisioner's template")
        return Issued("".join(c.public_bytes(Encoding.PEM).decode() for c in chain), fingerprint(cert),
                      cert.not_valid_after_utc.timestamp())

    async def revoke(self, cert: x509.Certificate):
        """Only used for test certificates."""
        address, number = f"{self.settings.ca_url}/1.0/revoke", str(cert.serial_number)
        try:
            async with self.ca() as http:
                r = await http.post(address, json={"serial": number, "ott": self._token(address, number), "passive": True,
                                                   "reasonCode": 5, "reason": "test certificate"})
        except httpx.HTTPError as e:
            raise CaProblem(f"can't reach the CA: {type(e).__name__}") from None
        if r.status_code != 200:
            raise CaProblem(f"the CA answered {r.status_code}")


def new_ca_key(provisioner: str) -> tuple[dict, dict]:
    """A key for asking step-ca for certificates, and the provisioner to add to its ca.json."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = jwt.algorithms.ECAlgorithm.to_jwk(key, as_dict=True)
    public = {k: private[k] for k in ("crv", "kty", "x", "y")}
    kid = base64.urlsafe_b64encode(hashlib.sha256(json.dumps(public, sort_keys=True, separators=(",", ":")).encode()).digest())
    named = {"use": "sig", "alg": "ES256", "kid": kid.rstrip(b"=").decode()}
    return {**private, **named}, {
        "type": "JWK", "name": provisioner, "key": {**public, **named},
        # No renewing at the CA itself: phones renew here, where a removed phone is refused.
        "claims": {"minTLSCertDuration": "1h", "defaultTLSCertDuration": "2160h", "maxTLSCertDuration": "2160h",
                   "disableRenewal": True},
        "options": {"x509": {"templateFile": "config/templates/certs/x509/phone.tpl"}}}
