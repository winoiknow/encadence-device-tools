import asyncio
import contextlib
import json
import sqlite3
import stat
import subprocess
import sys
from dataclasses import replace
from urllib.parse import quote, unquote

import httpx
import pytest
import websockets
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

from device_tools.config import TOOLS, Settings
from device_tools.store import Store
from fake_ca import FakeCa, request

pytestmark = pytest.mark.anyio
PROXY = "p" * 40
DAY = 86400


def shown(chain, secret=PROXY, verify="SUCCESS"):
    """The headers NPMPlus adds for a phone that presented this certificate."""
    leaf = chain[:chain.index("-----END CERTIFICATE-----") + 26]
    return {"X-Client-Proxy": secret, "X-Client-Verify": verify, "X-Client-Cert": quote(leaf)}


def serial_of(headers):
    """In hex, as dashboards show it."""
    return format(x509.load_pem_x509_certificate(unquote(headers["X-Client-Cert"]).encode()).serial_number, "x")


NOTHING_SHOWN = {"X-Client-Proxy": PROXY, "X-Client-Verify": "NONE"}


@pytest.fixture
def certs(rig, tmp_path):
    @contextlib.asynccontextmanager
    async def start(mtls="optional", **settings):
        async with FakeCa(tmp_path).running() as ca, httpx.AsyncClient(timeout=20) as http:
            async with rig(mtls=mtls, proxy_secret=PROXY, ca_url=ca.url, ca_roots=str(ca.roots), ca_key_file=str(ca.key_file), **settings) as r:
                async def ask(token, headers=NOTHING_SHOWN, csr=None):
                    return await http.post(f"{r.phone_url}/certificate", json={"csr": csr or request()},
                                           headers={**headers, "Authorization": f"Bearer {token}"})

                async def get(token, headers=NOTHING_SHOWN):
                    answer = await ask(token, headers)
                    assert answer.status_code == 200, answer.text
                    return shown(answer.json()["certificate"])
                r.ca, r.ask, r.get, r.http = ca, ask, get, http
                yield r
    return start


async def security(r, token, headers=NOTHING_SHOWN):
    async with r.phone(token, headers=headers) as phone:
        return phone.ready["security"]


async def refusal(r, token, headers=NOTHING_SHOWN):
    with pytest.raises(websockets.InvalidStatus) as e:
        await security(r, token, headers)
    return e.value.response.status_code, json.loads(e.value.response.body)["error"]


async def test_a_paired_phone_gets_a_certificate_and_must_then_use_it(certs):
    async with certs() as r:
        token = r.paired()
        assert await security(r, token) == {"mtls": "optional", "client_verified": False, "request_certificate": True}
        mine = await r.get(token)
        assert (await security(r, token))["client_verified"] is False  # not used yet, so the token still does
        assert await security(r, token, mine) == {"mtls": "optional", "client_verified": True, "request_certificate": False}
        assert await refusal(r, token) == (403, "certificate_mismatch")
        assert (await r.ask(token)).status_code == 403  # nor can a stolen token get another one
        async with r.phone(token, headers=mine) as phone:
            assert (await r.call("show_map", phone.code, query="cafe"))["ok"]


async def test_required_keeps_out_phones_without_one_until_they_get_it(certs):
    async with certs("required") as r:
        token = r.paired()
        assert await refusal(r, token) == (403, "certificate_required")
        assert (await security(r, token, await r.get(token)))["client_verified"]


@pytest.mark.parametrize("change", [
    {"X-Client-Proxy": "wrong" * 8}, {"X-Client-Proxy": ""}, {"X-Client-Verify": "FAILED:certificate has expired"},
    {"X-Client-Verify": "NONE"}, {"X-Client-Cert": "junk"}, {"X-Client-Cert": ""}])
async def test_headers_count_only_from_the_proxy_and_with_a_good_certificate(certs, change):
    async with certs() as r:
        token = r.paired()
        mine = await r.get(token)
        assert (await security(r, token, {**mine, **change}))["client_verified"] is False
        assert (await security(r, token, mine))["client_verified"]
        assert await refusal(r, token, {**mine, **change}) == (403, "certificate_mismatch")


def other_proxies(headers):
    """The same certificate as Caddy and Traefik pass it on."""
    pem = unquote(headers["X-Client-Cert"])
    bare = "".join(pem.split("-----")[2].split())
    proxy = {"X-Client-Proxy": headers["X-Client-Proxy"]}
    return ({**proxy, "X-Client-Verify": "SUCCESS", "X-Client-Cert": bare},
            {**proxy, "X-Client-Verify": "TRAEFIK", "X-Forwarded-Tls-Client-Cert": f"{bare},{bare[::-1]}"})


async def test_caddy_and_traefik_pass_it_on_their_own_way(certs):
    async with certs() as r:
        token = r.paired()
        mine = await r.get(token)
        for headers in other_proxies(mine):
            assert (await security(r, token, headers))["client_verified"], headers
        caddy, traefik = other_proxies(mine)
        for headers in ({**caddy, "X-Client-Cert": ""}, {**caddy, "X-Client-Cert": "!junk"}, {**traefik, "X-Forwarded-Tls-Client-Cert": ""},
                        {**traefik, "X-Client-Verify": "NONE"}, {**caddy, "X-Client-Cert": "", "X-Forwarded-Tls-Client-Cert": mine["X-Client-Cert"]}):
            assert await refusal(r, token, headers) == (403, "certificate_mismatch"), headers


async def test_another_phones_certificate_is_no_use(certs):
    async with certs() as r:
        token, other = r.paired("One"), r.paired("Two")
        mine, theirs = await r.get(token), await r.get(other)
        await security(r, token, mine), await security(r, other, theirs)
        assert await refusal(r, token, theirs) == (403, "certificate_mismatch")
        assert (await r.ask(token, theirs)).status_code == 403


async def test_renewal_keeps_the_old_one_working_until_the_new_one_is_used(certs):
    async with certs() as r:
        token = r.paired()
        old = await r.get(token)
        await security(r, token, old)
        lost = await r.get(token, old)  # the answer never reaches the phone
        new = await r.get(token, old)
        assert (await security(r, token, old))["client_verified"]
        assert await refusal(r, token, lost) == (403, "certificate_mismatch")
        assert (await security(r, token, new))["client_verified"]
        assert await refusal(r, token, old) == (403, "certificate_mismatch")


@pytest.mark.parametrize("days, wanted", [(29, True), (31, False)])
async def test_asks_for_a_new_one_in_the_last_30_days(certs, days, wanted):
    async with certs() as r:
        r.ca.days = days
        token = r.paired()
        assert (await security(r, token, await r.get(token)))["request_certificate"] is wanted


async def test_removing_a_phone_stops_its_certificate(certs):
    async with certs() as r:
        token = r.paired()
        mine = await r.get(token)
        async with r.phone(token, headers=mine) as phone:
            r.hub.store.revoke(phone.ready["device_id"])
            await asyncio.wait_for(phone.task, 3)
            assert phone.ws.close_code == 4401
        assert await refusal(r, token, mine) == (401, "unauthorized")
        assert (await r.ask(token, mine)).status_code == 401


async def test_reset_from_the_admin_page(certs):
    async with certs() as r:
        token = r.paired()
        r.hub.store.set_admin_password("long enough password")
        head = {"X-Device-Tools": "admin"}
        await r.http.post(f"{r.admin_url}/admin/api/session", json={"password": "long enough password"}, headers=head)

        async def phone_state():
            return (await r.http.get(f"{r.admin_url}/admin/api/state")).json()["phones"][0]["certificate"]
        blank = {"serial": None, "revoked": False, "in_use": False, "days_left": None}
        assert await phone_state() == {"name": r.hub.store.devices()[0].id, **blank}
        mine = await r.get(token)
        async with r.phone(token, headers=mine) as phone:
            assert await phone_state() == {"name": phone.ready["device_id"], "serial": serial_of(mine), "revoked": False,
                                           "in_use": True, "days_left": 90}
            path = f"{r.admin_url}/admin/api/phones/{phone.ready['device_id']}/certificate"
            assert (await r.http.delete(path)).status_code == 403  # without the page's header
            assert (await r.http.delete(path, headers=head)).status_code == 200
            await asyncio.wait_for(phone.task, 3)
            assert phone.ws.close_code == 1012  # not 4401: it should come back
        assert await security(r, token, mine) == {"mtls": "optional", "client_verified": False, "request_certificate": True}
        assert (await security(r, token, await r.get(token)))["client_verified"]


@pytest.mark.parametrize("csr", [
    "junk", request(subject="someone-else"),
    request(None, None, x509.SubjectAlternativeName([x509.DNSName("phone-tools.example.com")])),
    request(ec.generate_private_key(ec.SECP521R1())), request(rsa.generate_private_key(65537, 2048))],
    ids=["junk", "named", "extension", "p521", "rsa"])
async def test_only_plain_requests_reach_the_ca(certs, csr):
    async with certs() as r:
        assert (await r.ask(r.paired(), csr=csr)).status_code == 400
        assert r.ca.asked == 0


async def test_strangers_big_bodies_and_floods_are_refused(certs):
    async with certs() as r:
        assert (await r.ask("wrong")).status_code == 401
        token = r.paired()
        assert (await r.ask(token, csr="x" * 5000)).status_code == 413
        assert [(await r.ask(token)).status_code for _ in range(3)] == [200, 200, 429]


@pytest.mark.parametrize("wrong", [{"status": 403}, {"use": ExtendedKeyUsageOID.SERVER_AUTH}, {"rename": "someone-else"}])
async def test_a_ca_problem_leaves_the_phone_as_it_was(certs, wrong):
    async with certs() as r:
        token = r.paired()
        for k, v in wrong.items():
            setattr(r.ca, k, v)
        answer = await r.ask(token)
        assert answer.status_code == 503 and "CA" not in answer.text
        assert (await security(r, token))["request_certificate"]


async def test_off_ignores_certificates(certs, rig):
    async with certs("off") as r:
        token = r.paired()
        assert (await r.ask(token)).status_code == 404
        assert await security(r, token, NOTHING_SHOWN) == {"mtls": "off", "client_verified": False, "request_certificate": False}


def test_settings_must_be_complete(tmp_path):
    good = Settings(mcp_key="k" * 40, mtls="optional", proxy_secret=PROXY, ca_url="https://ca.test", ca_roots="r", ca_key_file="k")
    for bad in ({"mtls": "on"}, {"proxy_secret": "short"}, {"ca_url": "http://ca.test"}, {"ca_roots": ""}, {"ca_key_file": ""}):
        with pytest.raises(SystemExit):
            replace(good, **bad)


def test_databases_from_before_certificates_still_open(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, tools TEXT NOT NULL,"
               "created REAL NOT NULL, last_seen REAL, revoked REAL, cert_fingerprint TEXT)")
    db.execute("INSERT INTO devices VALUES ('a','Old','h','[]',1,NULL,NULL,NULL)")
    db.commit(), db.close()
    store = Store(path)
    assert store.offer_certificate("a", "f", 9) and store.use_certificate("a", "f", "1f")
    assert store.device("a").cert_expires == 9 and not store.use_certificate("a", "", "1f")


def test_new_ca_key_command(tmp_path):
    path = tmp_path / "key.json"
    run = lambda: subprocess.run([sys.executable, "-m", "device_tools", "new-ca-key", str(path)], capture_output=True, text=True)
    out = run().stdout
    private, provisioner = json.loads(path.read_text()), json.loads(out[out.index("{"):])
    assert provisioner["key"]["kid"] == private["kid"] and "d" not in provisioner["key"] and private["d"] not in out
    assert sys.platform == "win32" or stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.read_text()
    assert run().returncode != 0 and path.read_text() == before  # never overwrites a key
