"""A pretend step-ca: checks tokens the way version 0.31.0 does, and signs."""

import base64
import contextlib
import datetime as dt
import hashlib
import json

import jwt
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from device_tools.certificates import new_ca_key


def name(text=None):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)] if text else [])


def request(key=None, subject=None, *extensions) -> str:
    """What a phone sends."""
    builder = x509.CertificateSigningRequestBuilder().subject_name(name(subject))
    for e in extensions:
        builder = builder.add_extension(e, critical=False)
    return builder.sign(key or ec.generate_private_key(ec.SECP256R1()), hashes.SHA256()).public_bytes(Encoding.PEM).decode()


class FakeCa:
    def __init__(self, folder):
        self.key, self.used, self.asked = ec.generate_private_key(ec.SECP384R1()), set(), 0
        self.revoked, self.publishes = set(), True
        self.days, self.use, self.status, self.rename = 90, ExtendedKeyUsageOID.CLIENT_AUTH, 201, None
        private, self.provisioner = new_ca_key("device-tools")
        self.key_file, self.roots = folder / "ca-key.json", folder / "roots.pem"
        self.key_file.write_text(json.dumps(private))
        self.root = self.make("root", self.key.public_key())
        self.roots.write_bytes(self.root.public_bytes(Encoding.PEM))

    def make(self, subject, key):
        now = dt.datetime.now(dt.timezone.utc)
        return (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name("root")).public_key(key)
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(1))
                .not_valid_after(now + dt.timedelta(self.days, minutes=5))
                .add_extension(x509.ExtendedKeyUsage([self.use]), critical=False).sign(self.key, hashes.SHA384()))

    def _claims(self, token, path):
        assert jwt.get_unverified_header(token)["kid"] == self.provisioner["key"]["kid"]
        return jwt.decode(token, jwt.PyJWK(self.provisioner["key"]).key, algorithms=["ES256"], issuer="device-tools",
                          audience=self.url + path, options={"require": ["exp", "nbf", "jti"]})

    async def provisioners(self, r):
        """Two pages, as on a CA with many."""
        if not r.query_params.get("cursor"):
            return JSONResponse({"provisioners": [{"type": "ACME", "name": "acme"}], "nextCursor": "2"})
        return JSONResponse({"provisioners": [self.provisioner]})

    async def revoke(self, r):
        body = await r.json()
        assert self._claims(body["ott"], "/1.0/revoke")["sub"] == body["serial"] and body["passive"]
        self.revoked.add(int(body["serial"]))
        return JSONResponse({"status": "ok"})

    async def crl(self, _):
        if not self.publishes:
            return JSONResponse({"message": "no CRL available"}, 404)
        now = dt.datetime.now(dt.timezone.utc)
        crl = x509.CertificateRevocationListBuilder().issuer_name(name("root")).last_update(now).next_update(now + dt.timedelta(1))
        for n in self.revoked:
            crl = crl.add_revoked_certificate(x509.RevokedCertificateBuilder().serial_number(n).revocation_date(now).build())
        return Response(crl.sign(self.key, hashes.SHA384()).public_bytes(Encoding.DER), media_type="application/pkix-crl")

    async def sign(self, r):
        self.asked += 1
        if self.status != 201:
            return JSONResponse({"message": "no"}, self.status)
        body = await r.json()
        claims = self._claims(body["ott"], "/1.0/sign")
        csr = x509.load_pem_x509_csr(body["csr"].encode())
        digest = hashlib.sha256(csr.public_bytes(Encoding.DER)).digest()
        assert claims["cnf"]["x5rt#S256"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert claims["jti"] not in self.used and claims["exp"] - claims["iat"] <= 60
        self.used.add(claims["jti"])
        cert = self.make(self.rename or claims["sub"], csr.public_key())
        return JSONResponse({"certChain": [c.public_bytes(Encoding.PEM).decode() for c in (cert, self.root)]}, 201)

    @contextlib.asynccontextmanager
    async def running(self):
        import asyncio
        server = uvicorn.Server(uvicorn.Config(Starlette(routes=[
            Route("/1.0/sign", self.sign, methods=["POST"]), Route("/1.0/revoke", self.revoke, methods=["POST"]),
            Route("/provisioners", self.provisioners), Route("/1.0/crl", self.crl)]), port=0, log_config=None))
        server.capture_signals = contextlib.nullcontext
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        self.url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        try:
            yield self
        finally:
            server.should_exit = True
            await task
