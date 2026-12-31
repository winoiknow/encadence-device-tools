"""Shows admins whether phone certificates work: which CA this server uses, and whether each part is set up right.

A light check runs all the time, and also notices certificates revoked at the CA. The full test, started from the admin page,
gets a real certificate, presents it to the reverse proxy as a phone would, and revokes it again.
"""

import asyncio
import datetime as dt
import hashlib
import json
import logging
import secrets
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from .certificates import CaProblem, Certificates, Issued, common_name, serial
from .store import Device

log = logging.getLogger("device-tools.ca")

OK, WARN, FAIL = "ok", "warn", "fail"
TEST_NAME = "device-tools-test"  # the CN of test certificates


def _check(name: str, state: str, detail: str) -> dict:
    return {"name": name, "state": state, "detail": detail}


class CaCheck:
    def __init__(self, certificates: Certificates):
        self.certificates, self.settings, self.store = certificates, certificates.settings, certificates.store
        self._light: list[dict] = []
        self._issuer: str | None = None
        self._testing = asyncio.Lock()
        if certificates.on:
            pem = Path(self.settings.ca_roots).read_bytes()
            self._roots = [common_name(c.subject) for c in x509.load_pem_x509_certificates(pem)]
            # A test counts only for the settings it was made with.
            self._setup = hashlib.sha256(json.dumps([
                self.settings.ca_url, self.settings.ca_provisioner, self.settings.public_url, self.settings.proxy_secret,
                certificates.key_id, hashlib.sha256(pem).hexdigest()]).encode()).hexdigest()

    def state(self) -> dict:
        """For the admin page."""
        s = self.settings
        if not self.certificates.on:
            return {"mtls": s.mtls, "status": "off"}
        tested = self._tested()
        checks = self._light + (tested["checks"] if tested else [])
        states = {c["state"] for c in checks}
        status = ("checking" if not self._light else "problem" if FAIL in states else "untested" if not tested
                  else "limited" if WARN in states else "working")
        return {"mtls": s.mtls, "status": status, "url": s.ca_url, "provisioner": s.ca_provisioner, "roots": self._roots,
                "issuer": self._issuer or (tested and tested["issuer"]), "checks": checks,
                "tested_s_ago": tested and max(0, round(self.store.clock() - tested["at"]))}

    def tested_at(self) -> float | None:
        tested = self.certificates.on and self._tested()
        return tested["at"] if tested else None

    @property
    def testing(self) -> bool:
        return self._testing.locked()

    def _tested(self) -> dict | None:
        tested = json.loads(self.store.setting("ca_test") or "null")
        return tested if tested and tested["setup"] == self._setup else None

    # The light check

    async def forever(self):
        while self.certificates.on:
            try:
                await self.refresh()
            except Exception:
                log.exception("checking the CA failed; will retry")
            await asyncio.sleep(self.settings.check_ca_every)

    async def refresh(self):
        before = {c["name"]: c["state"] for c in self._light}
        async with self.certificates.ca() as http:
            self._light = [await self._provisioner(http), await self._revocations(http)]
        for c in self._light:
            if c["state"] != before.get(c["name"], OK):
                log.log(logging.INFO if c["state"] == OK else logging.WARNING, "%s: %s", c["name"], c["detail"])

    async def _provisioner(self, http) -> dict:
        title, name = "Connected to the CA", self.settings.ca_provisioner
        try:
            found, cursor = [], ""
            while True:
                r = await http.get("/provisioners", params={"limit": 100, "cursor": cursor})
                r.raise_for_status()
                page = r.json()
                found += page["provisioners"]
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except httpx.HTTPStatusError as e:
            return _check(title, FAIL, f"The CA answered {e.response.status_code}.")
        except httpx.HTTPError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                return _check(title, FAIL, "Its certificate isn't trusted. Check CA_ROOTS, and that CA_URL uses a name in the CA's dnsNames.")
            return _check(title, FAIL, f"Can't reach it ({type(e).__name__}). Check CA_URL, DNS and the firewall.")
        except (ValueError, KeyError, TypeError):
            return _check(title, FAIL, "The answer isn't from step-ca. Check CA_URL.")
        named = [p for p in found if p.get("name") == name and p.get("type") == "JWK"]
        if not named:
            return _check(title, FAIL, f"It has no JWK provisioner named “{name}”. Add it to ca.json and restart the CA.")
        if not any(self.certificates.is_own_key(p.get("key") or {}) for p in named):
            return _check(title, FAIL, f"Its provisioner “{name}” has another key than CA_KEY_FILE.")
        return _check(title, OK, f"It accepts this server's key for “{name}”.")

    async def _revoked(self, http) -> set[str] | None:
        """Serial numbers on the CA's revocation list, or None if it doesn't publish one."""
        r = await http.get("/1.0/crl")
        if r.status_code in (404, 501):
            return None
        r.raise_for_status()
        crl = x509.load_der_x509_crl(r.content)
        self._issuer = common_name(crl.issuer)
        return {serial(c.serial_number) for c in crl}

    async def _revocations(self, http) -> dict:
        title = "Follows the CA's revocations"
        try:
            revoked = await self._revoked(http)
        except (httpx.HTTPError, ValueError) as e:
            return _check(title, FAIL, f"Can't read the revocation list ({type(e).__name__}). Phones revoked earlier stay blocked.")
        if revoked is None:
            return _check(title, WARN, "The CA doesn't publish a revocation list, so revoking there doesn't stop a phone. "
                                       "Turn on “crl” in ca.json, or remove the phone here.")
        for device in self.store.revoke_certificates(revoked):
            log.warning("the CA revoked the certificate of %s (%s)", device.name, device.id)
        return _check(title, OK, "A phone whose certificate is revoked there is disconnected within about a minute.")

    # The full test

    async def test(self):
        async with self._testing:
            await self.refresh()
            key = ec.generate_private_key(ec.SECP256R1())
            csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(key, hashes.SHA256())
            title = "Issues phone certificates"
            issuer = None
            try:
                issued = await self.certificates.issue(Device(TEST_NAME, TEST_NAME, (), None), csr)
            except CaProblem as e:
                checks = [_check(title, FAIL, f"No test certificate: {e}.")]
            else:
                cert = x509.load_pem_x509_certificate(issued.chain.encode())
                issuer = common_name(cert.issuer)
                days = round((cert.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)) / dt.timedelta(days=1))
                checks = [_check(title, OK, f"Got a test certificate from “{issuer}”, valid for {days} days and only for phones.")]
                try:
                    checks.append(await self._proxy(issued, key))
                finally:  # never leave a usable test certificate behind
                    checks.append(await self._revoke(cert))
            self.store.set_setting("ca_test", json.dumps({
                "at": self.store.clock(), "setup": self._setup, "issuer": issuer, "checks": checks}))

    async def _proxy(self, issued: Issued, key) -> dict:
        title = "The reverse proxy checks certificates"
        if not self.settings.public_url:
            return _check(title, WARN, "Not tested, because PUBLIC_URL isn't set.")
        leaf = issued.chain[:issued.chain.index("-----END CERTIFICATE-----") + 26]
        forged = {"X-Client-Proxy": "made-up", "X-Client-Verify": "SUCCESS", "X-Client-Cert": quote(leaf),
                  "X-Forwarded-Tls-Client-Cert": quote(leaf)}
        private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        try:
            status, seen = await self.through_proxy(issued.chain + private, {})
            status_without, without = await self.through_proxy(None, forged)
        except httpx.HTTPError as e:
            return _check(title, WARN, f"Not tested: this server can't open {self.settings.public_url} itself ({type(e).__name__}). "
                                       "A phone that shows “Verified by its certificate” proves the same.")
        if status_without == 400:
            return _check(title, FAIL, "It insists on a certificate, so new phones can't pair. Make client certificates optional there.")
        if status == 400:
            return _check(title, FAIL, "It refused the test certificate. It must trust the CA's root and intermediate certificates.")
        if seen is None or without is None:
            return _check(title, FAIL, f"{self.settings.public_url} doesn't lead to this server's phone port (it answered {status}).")
        if not seen["proxy"]:
            return _check(title, FAIL, "It doesn't send X-Client-Proxy with the value of MTLS_PROXY_SECRET. Check the three header lines.")
        if without["fingerprint"]:
            return _check(title, FAIL, "It lets visitors make up the certificate headers. Check the lines that set them.")
        if seen["fingerprint"] != issued.fingerprint:
            return _check(title, FAIL, "It doesn't pass the certificate on. Ask for client certificates there, and check the three header lines.")
        return _check(title, OK, "It passed on the test certificate, and not a made-up one.")

    async def through_proxy(self, identity: str | None, headers: dict) -> tuple[int, dict | None]:
        """Opens our own public address as a phone would. Returns the status, and what arrived here, if anything."""
        tls = httpx.create_ssl_context()
        if identity:
            with tempfile.TemporaryDirectory() as folder:
                file = Path(folder) / "test.pem"
                file.write_text(identity)
                tls.load_cert_chain(file)
        nonce = secrets.token_hex(16)
        self.certificates.expected[nonce] = None
        try:
            async with httpx.AsyncClient(verify=tls, timeout=10) as http:
                r = await http.get(f"{self.settings.public_url}/health", headers={**headers, "X-Device-Tools-Check": nonce})
            return r.status_code, self.certificates.expected[nonce]
        finally:
            del self.certificates.expected[nonce]

    async def _revoke(self, cert: x509.Certificate) -> dict:
        title, number = "Revoking works", serial(cert.serial_number)
        try:
            await self.certificates.revoke(cert)
            async with self.certificates.ca() as http:
                revoked = await self._revoked(http)
        except (CaProblem, httpx.HTTPError, ValueError) as e:
            return _check(title, FAIL, f"Test certificate {number} may still be valid: {e}. Revoke it at the CA.")
        if revoked is None:
            return _check(title, WARN, "The test certificate was revoked, but the CA doesn't publish a list of those.")
        if number not in revoked:
            return _check(title, WARN, "The test certificate was revoked, but isn't on the CA's list yet. Turn on “generateOnRevoke” under “crl”.")
        return _check(title, OK, "The test certificate was revoked again and is on the CA's list.")
