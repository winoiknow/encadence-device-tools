"""A small OpenID Connect provider for tests. It signs everyone in at once, as `person`."""

import base64
import contextlib
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qsl, urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

CLIENT, SECRET = "client-1", "a secret + with/odd=characters"


class Provider:
    def __init__(self):
        self.person = {"sub": "u1", "name": "Eric", "email": "eric@example.com", "groups": ["phone-admins", "family"]}
        self.change = {}  # overrides for the ID token's claims
        self.new_key("k1")
        self.alg = "RS256"
        self.codes = {}

    def new_key(self, kid):
        self.kid, self.key = kid, rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def app(self):
        async def metadata(_):
            return JSONResponse({"issuer": self.issuer + "/", "authorization_endpoint": self.issuer + "/authorize",
                                 "token_endpoint": self.issuer + "/token", "jwks_uri": self.issuer + "/jwks"})

        async def jwks(_):
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return JSONResponse({"keys": [{**key, "kid": self.kid, "use": "sig", "alg": "RS256"}]})

        async def authorize(request):
            q = request.query_params
            code = secrets.token_urlsafe(8)
            self.codes[code] = dict(q)
            return RedirectResponse(q["redirect_uri"] + "?" + urlencode({"code": code, "state": q["state"]}), 302)

        async def token(request):
            form = dict(parse_qsl((await request.body()).decode()))
            asked = self.codes.pop(form["code"], None)
            proof = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if (asked is None or proof != asked["code_challenge"] or form["redirect_uri"] != asked["redirect_uri"]
                    or (form["client_id"], form["client_secret"]) != (CLIENT, SECRET)):
                return JSONResponse({"error": "invalid_grant"}, 400)
            now = time.time()
            claims = {"iss": self.issuer + "/", "aud": CLIENT, "iat": now, "exp": now + 300, "nonce": asked["nonce"],
                      **self.person, **self.change}
            key = "x" * 40 if self.alg == "HS256" else None if self.alg == "none" else self.key
            return JSONResponse({"id_token": jwt.encode(claims, key, self.alg, {"kid": self.kid}), "token_type": "Bearer"})

        return Starlette(routes=[
            Route("/o/app/.well-known/openid-configuration", metadata), Route("/o/app/jwks", jwks),
            Route("/o/app/authorize", authorize), Route("/o/app/token", token, methods=["POST"])])

    @contextlib.asynccontextmanager
    async def running(self, port=0):
        import asyncio
        self.issuer = ""
        server = uvicorn.Server(uvicorn.Config(self.app(), host="127.0.0.1", port=port, log_config=None))
        server.capture_signals = contextlib.nullcontext
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        self.issuer = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/o/app"
        try:
            yield self
        finally:
            server.should_exit = True
            await task
