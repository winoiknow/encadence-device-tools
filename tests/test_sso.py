import logging
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from device_tools.config import from_env
from fake_provider import SECRET

pytestmark = pytest.mark.anyio

PASSWORD = "correct horse battery"


async def test_a_member_of_the_group_gets_in(site):
    async with site() as (r, provider, visitor):
        v = visitor()
        first = (await v.get("/admin/api/session")).json()
        assert first == {"signed_in": False, "name": None, "role": None, "sso": {"name": "Authentik", "ready": True}, "console": False, "password": "off"}
        assert not await v.inside()
        assert await v.sign_in() is None
        assert await v.inside() and (await v.get("/admin/api/session")).json()["name"] == "Eric"
        person, = r.hub.store._db.execute("SELECT * FROM people").fetchall()
        assert (person["subject"], person["email"]) == ("u1", "eric@example.com")
        assert not await visitor().inside()
        await v.get("/admin/api/session", "DELETE")
        assert not await v.inside()


async def test_cookies_are_locked_down(site):
    async with site() as (_, _, visitor):
        v = visitor()
        waiting = (await v.get("/admin/sso/login")).headers["set-cookie"].lower()
        assert all(x in waiting for x in ("httponly", "secure", "samesite=lax", "path=/;"))
        v = visitor()
        r = await v.get(await v.back_from(await v.to_provider()))
        session = next(c.lower() for c in r.headers.get_list("set-cookie") if c.startswith("device_tools_admin"))
        assert all(x in session for x in ("httponly", "secure", "samesite=strict", "path=/admin"))


@pytest.mark.parametrize("groups", [["family"], [], None, "phone-admins", ["phone-admins-2"], {"phone-admins": 1}])
async def test_everyone_else_stays_out(site, groups):
    async with site() as (r, provider, visitor):
        provider.person["groups"] = groups
        v = visitor()
        assert await v.sign_in() == "not_member"
        assert not await v.inside()
        assert r.hub.store._db.execute("SELECT count(*) FROM people").fetchone()[0] == 0


@pytest.mark.parametrize("change, problem", [
    ({"aud": "another-app"}, "setup"), ({"iss": "https://evil.test/"}, "setup"), ({"exp": time.time() - 3600}, "setup"),
    ({"nonce": "replayed"}, "expired"), ({"nonce": None}, "expired"), ({"sub": None}, "setup"),
])
async def test_bad_tokens_are_refused(site, change, problem):
    async with site() as (_, provider, visitor):
        provider.change = change
        v = visitor()
        assert await v.sign_in() == problem
        assert not await v.inside()


@pytest.mark.parametrize("alg", ["HS256", "none"])
async def test_unsigned_or_weakly_signed_tokens_are_refused(site, alg):
    async with site() as (_, provider, visitor):
        provider.alg = alg
        v = visitor()
        assert await v.sign_in() == "setup" and not await v.inside()


async def test_a_token_signed_by_someone_else_is_refused(site):
    async with site() as (_, provider, visitor):
        v = visitor()
        assert await v.sign_in() is None  # the real key is now known
        provider.new_key("k1")            # same ID, different key
        w = visitor()
        assert await w.sign_in() == "setup" and not await w.inside()


async def test_a_sign_in_belongs_to_the_browser_that_started_it(site):
    async with site() as (_, _, visitor):
        attacker, victim = visitor(), visitor()
        callback = await attacker.back_from(await attacker.to_provider())
        assert "problem=expired" in (await victim.get(callback)).headers["location"]
        await victim.to_provider()  # even with a sign-in of their own under way
        assert "problem=expired" in (await victim.get(callback)).headers["location"]
        assert not await victim.inside()


async def test_a_callback_works_once(site):
    async with site() as (_, _, visitor):
        v = visitor()
        callback = await v.back_from(await v.to_provider())
        kept = dict(v.cookies)
        await v.get(callback)
        w = visitor()
        w.cookies = kept
        assert "problem=refused" in (await w.get(callback)).headers["location"] and not await w.inside()


async def test_nonsense_callbacks(site):
    async with site() as (_, _, visitor):
        v = visitor()
        for query in ("", "?code=x", "?state=", "?code=x&state=", "?state=%C3%A9&code=x", "?error=access_denied"):
            assert "problem=expired" in (await v.get("/admin/sso/callback" + query)).headers["location"]
        state = parse_qs(urlsplit(await v.to_provider()).query)["state"][0]
        assert "problem=refused" in (await v.get(f"/admin/sso/callback?error=access_denied&state={state}")).headers["location"]


async def test_the_password_works_only_when_turned_on(site):
    async def tries(r, visitor):
        r.hub.store.set_admin_password(PASSWORD)
        v = visitor()
        shown = (await v.get("/admin/api/session")).json()["password"]
        there = (await v.get("/admin/api/session", "POST", json={"password": PASSWORD})).status_code
        async with httpx.AsyncClient(base_url=r.admin_url + "/admin", headers={"X-Device-Tools": "admin"}) as local:
            here = (await local.post("/api/session", json={"password": PASSWORD})).status_code
            return shown, there, await v.inside(), here

    async with site() as (r, _, visitor):
        assert await tries(r, visitor) == ("off", 403, False, 403)
    async with site(local_admin=True, oidc_issuer="http://127.0.0.1:9") as (r, _, visitor):  # the provider is down
        assert await tries(r, visitor) == ("set", 200, True, 200)


async def test_faked_addresses_dont_get_more_password_guesses(site):
    async with site(local_admin=True) as (r, _, visitor):
        r.hub.store.set_admin_password(PASSWORD)
        async with httpx.AsyncClient(base_url=r.admin_url + "/admin/api") as http:
            headers = {"X-Device-Tools": "admin", "Host": "tools.test", "X-Forwarded-Proto": "https"}
            codes = [(await http.post("/session", json={"password": 5}, headers={
                **headers, "X-Forwarded-For": f"203.0.113.{i}"})).status_code for i in range(22)]
            assert codes == [403] * 20 + [429] * 2
            local = await http.post("/session", json={"password": PASSWORD}, headers={"X-Device-Tools": "admin"})
            assert local.status_code == 200  # the way in on the server stays open


@pytest.mark.parametrize("switch, issuer, on", [
    ("", "", True), ("", "https://id.test/", False), ("True", "https://id.test/", True), ("false", "", False)])
def test_local_admin_switch(monkeypatch, switch, issuer, on):
    monkeypatch.setenv("DEVICE_TOOLS_KEY", "k" * 40)
    monkeypatch.setenv("OIDC_ISSUER", issuer)
    monkeypatch.setenv("LOCAL_ADMIN_LOGON", switch)
    assert from_env().local_admin is on
    monkeypatch.setenv("LOCAL_ADMIN_LOGON", "maybe")
    with pytest.raises(SystemExit):
        from_env()


@pytest.mark.parametrize("missing", ["oidc_client_id", "oidc_client_secret", "oidc_admin_group"])
async def test_half_a_setup_lets_nobody_in(site, missing):
    async with site(**{missing: ""}) as (r, _, visitor):
        r.hub.store.set_admin_password(PASSWORD)
        v = visitor()
        assert (await v.get("/admin/api/session")).json()["sso"]["ready"] is False
        assert "problem=setup" in (await v.get("/admin/sso/login")).headers["location"]
        assert "problem=setup" in (await v.get("/admin/sso/callback?code=x&state=y")).headers["location"]
        assert (await v.get("/admin/api/session", "POST", json={"password": PASSWORD})).status_code == 403


async def test_provider_down_or_wrong(site):
    async with site(oidc_issuer="http://127.0.0.1:9") as (_, _, visitor):
        assert "problem=unreachable" in (await visitor().get("/admin/sso/login")).headers["location"]


async def test_new_provider_keys_are_picked_up(site, monkeypatch):
    async with site() as (_, provider, visitor):
        assert await visitor().sign_in() is None
        provider.new_key("k2")
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + 11)
        assert await visitor().sign_in() is None


async def test_secrets_stay_out_of_the_log(site, caplog):
    caplog.set_level(logging.DEBUG)
    async with site() as (_, provider, visitor):
        v = visitor()
        callback = await v.back_from(await v.to_provider())
        code = parse_qs(urlsplit(callback).query)["code"][0]
        await v.get(callback)
        provider.person["groups"] = []
        await visitor().sign_in()
        ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("device-tools"))
        assert "signed in with single sign-on" in ours and "isn't in the group" in ours
        assert not any(x in ours for x in (SECRET, code, *v.cookies.values()))
