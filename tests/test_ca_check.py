"""The admin's view of the CA, and certificates revoked there."""
import asyncio
from dataclasses import replace

import httpx
import pytest

from device_tools import phone_app
from device_tools.ca_check import CaCheck
from device_tools.certificates import Certificates
from test_certificates import NOTHING_SHOWN, PROXY, certs, refusal, security, serial_of, shown  # noqa: F401

pytestmark = pytest.mark.anyio
PASSWORD = "long enough password"
HEAD = {"X-Device-Tools": "admin"}


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.02)


def a_proxy(r, monkeypatch, change=None, leaks=False, keep=None, answer=lambda with_certificate: 200):
    """Stands in for NPMPlus. `change` edits the headers it adds; with `leaks` the visitor's own win."""
    async def through(identity, visitors):
        nonce = "n" * 32
        r.hub.certificates.expected[nonce] = None
        added = {**(shown(identity) if identity else NOTHING_SHOWN), **(change or {})}
        sent = {**added, **visitors, "X-Client-Proxy": added["X-Client-Proxy"], **({keep: added[keep]} if keep else {})} if leaks else {**visitors, **added}
        status = answer(bool(identity))
        if status == 200:
            await r.http.get(f"{r.phone_url}/health", headers={**sent, "X-Device-Tools-Check": nonce})
        return status, r.hub.certificates.expected.pop(nonce)
    monkeypatch.setattr(r.hub.ca_check, "through_proxy", through)


async def full_test(r):
    await r.hub.ca_check.test()
    state = r.hub.ca_check.state()
    return state["status"], {c["name"]: (c["state"], c["detail"]) for c in state["checks"]}


async def test_a_good_setup_is_shown_as_working_and_leaves_no_certificate_behind(certs, monkeypatch):
    async with certs(public_url="https://tools.test") as r:
        await until(lambda: r.hub.ca_check.state()["status"] == "untested")
        a_proxy(r, monkeypatch)
        status, checks = await full_test(r)
        assert status == "working" and len(checks) == 5 and {s for s, _ in checks.values()} == {"ok"}, checks
        state = r.hub.ca_check.state()
        assert (state["issuer"], state["roots"], state["provisioner"], state["url"]) == ("root", ["root"], "device-tools", r.ca.url)
        assert len(r.ca.revoked) == 1 and not r.hub.store.devices()


@pytest.mark.parametrize("proxy, says", [
    ({"change": {"X-Client-Proxy": ""}}, "MTLS_PROXY_SECRET"),
    ({"change": {"X-Client-Verify": "NONE"}}, "doesn't pass the certificate on"),
    ({"leaks": True}, "make up"),
    ({"leaks": True, "change": {"X-Client-Verify": "TRAEFIK"}, "keep": "X-Client-Verify"}, "make up"),
    ({"answer": lambda with_certificate: 400}, "optional"),
    ({"answer": lambda with_certificate: 400 if with_certificate else 200}, "must trust"),
    ({"answer": lambda with_certificate: 404}, "phone port")], ids=["secret", "verify", "forged", "forged for Traefik", "insists", "untrusted", "elsewhere"])
async def test_proxy_mistakes_are_named(certs, monkeypatch, proxy, says):
    async with certs(public_url="https://tools.test") as r:
        a_proxy(r, monkeypatch, **proxy)
        overall, checks = await full_test(r)
        state, detail = checks["The reverse proxy checks certificates"]
        assert (overall, state) == ("problem", "fail") and says in detail, detail
        assert len(r.ca.revoked) == 1


@pytest.mark.parametrize("break_it, name, says", [
    (lambda r: r.ca.provisioner.update(name="other"), "Connected to the CA", "no JWK provisioner"),
    (lambda r: r.ca.provisioner["key"].update(x="AAAA"), "Connected to the CA", "another key"),
    (lambda r: setattr(r.ca, "status", 403), "Issues phone certificates", "403")], ids=["name", "key", "refuses"])
async def test_ca_mistakes_are_named(certs, break_it, name, says):
    async with certs() as r:
        break_it(r)
        status, checks = await full_test(r)
        assert status == "problem" and checks[name][0] == "fail" and says in checks[name][1], checks


async def test_an_unreachable_ca_or_proxy_is_reported(certs, monkeypatch):
    async with certs(public_url="http://127.0.0.1:9") as r:
        status, checks = await full_test(r)  # nothing listens at the public address
        assert status == "limited" and "Not tested" in checks["The reverse proxy checks certificates"][1]
        monkeypatch.setattr(r.hub.certificates, "ca", lambda: httpx.AsyncClient(base_url="http://127.0.0.1:9", timeout=2))
        status, checks = await full_test(r)
        assert status == "problem" and "Can't reach it" in checks["Connected to the CA"][1]
        assert (await security(r, r.paired()))["request_certificate"]  # phones can still connect


async def test_a_test_result_outlives_a_restart_but_not_a_change_of_settings(certs):
    async with certs() as r:
        await r.hub.ca_check.test()
        assert r.hub.ca_check.state()["tested_s_ago"] == 0
        again = lambda **kw: CaCheck(Certificates(replace(r.hub.settings, **kw), r.hub.store)).state()["tested_s_ago"]
        assert again() == 0 and again(public_url="https://new.test") is None


async def test_a_certificate_revoked_at_the_ca_stops_the_phone_until_it_is_reset(certs, monkeypatch):
    monkeypatch.setattr(phone_app, "CERTIFICATES_PER_MINUTE", 10)
    async with certs(check_ca_every=0.1) as r:
        token, other = r.paired("One"), r.paired("Two")
        mine, theirs = await r.get(token), await r.get(other)
        async with r.phone(token, headers=mine) as phone, r.phone(other, headers=theirs) as untouched:
            waiting = await r.get(token, mine)  # a renewal that was never used
            r.ca.revoked.add(int(serial_of(mine), 16))
            await asyncio.wait_for(phone.task, 3)
            assert phone.ws.close_code == 1012
            assert not untouched.task.done()
            device_id = phone.ready["device_id"]
        for headers in (mine, waiting):
            assert await refusal(r, token, headers) == (403, "certificate_revoked")
        assert (await r.ask(token, mine)).status_code == 403  # nor can it get a new one by itself
        assert await refusal(r, token) == (403, "certificate_revoked")
        r.hub.store.reset_certificate(device_id)
        assert await security(r, token, mine) == {"mtls": "optional", "client_verified": False, "request_certificate": True}
        assert (await security(r, token, await r.get(token)))["client_verified"]


async def test_revocations_are_remembered_while_the_ca_is_away(certs):
    async with certs(check_ca_every=0.1) as r:
        token = r.paired()
        mine = await r.get(token)
        await security(r, token, mine)
        r.ca.revoked.add(int(serial_of(mine), 16))
        await until(lambda: r.hub.store.devices()[0].cert_revoked)
        r.ca.revoked.clear(), setattr(r.ca, "publishes", False)
        await until(lambda: r.hub.ca_check.state()["checks"][1]["state"] == "warn")
        assert await refusal(r, token, mine) == (403, "certificate_revoked")


async def test_only_admins_see_the_ca_and_may_test_it(certs):
    async with certs() as r:
        r.hub.store.set_admin_password(PASSWORD)
        assert (await r.http.post(f"{r.admin_url}/admin/api/ca/test", headers=HEAD)).status_code == 401
        await r.http.post(f"{r.admin_url}/admin/api/session", json={"password": PASSWORD}, headers=HEAD)
        assert (await r.http.post(f"{r.admin_url}/admin/api/ca/test")).status_code == 403  # without the page's header
        answers = [await r.http.post(f"{r.admin_url}/admin/api/ca/test", headers=HEAD) for _ in range(4)]
        assert [a.status_code for a in answers] == [200, 200, 200, 429]
        text = (await r.http.get(f"{r.admin_url}/admin/api/state")).text
        assert '"provisioner":"device-tools"' in text and PROXY not in text and r.hub.certificates._key["d"] not in text


async def test_users_do_not_see_the_ca(site):
    async with site(oidc_user_group="phone-users") as (r, provider, visitor):
        provider.person["groups"] = ["phone-users"]
        user = visitor()
        await user.sign_in()
        r.hub.store.set_role(r.hub.store.accounts()[0].id, "user")
        assert (await user.get("/admin/api/state")).json()["ca"] is None
        assert (await user.get("/admin/api/ca/test", "POST")).status_code == 403


async def test_turned_off_there_is_nothing_to_check(certs):
    async with certs("off") as r:
        assert r.hub.ca_check.state() == {"mtls": "off", "status": "off"}
        assert not r.ca.asked


async def test_strangers_learn_nothing_from_the_test_header(certs):
    async with certs() as r:
        answer = await r.http.get(f"{r.phone_url}/health", headers={"X-Device-Tools-Check": "guess"})
        assert answer.json() == {"ok": True} and not r.hub.certificates.expected
