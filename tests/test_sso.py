import contextlib
import logging
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from fake_provider import CLIENT, SECRET, Provider

pytestmark = pytest.mark.anyio

PASSWORD = "correct horse battery"
PUBLIC = {"Host": "tools.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"}


class Visitor:
    """A browser on the internet, coming through the reverse proxy. Keeps cookies itself, as they are HTTPS-only."""

    def __init__(self, url, http):
        self.url, self.http, self.cookies = url, http, {}

    async def get(self, path, method="GET", **kw):
        headers = {**PUBLIC, "X-Device-Tools": "admin", "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        r = await self.http.request(method, self.url + path, headers=headers, **kw)
        for line in r.headers.get_list("set-cookie"):
            name, _, value = line.split(";")[0].partition("=")
            self.cookies.pop(name, None)
            if value.strip('"'):
                self.cookies[name] = value
        return r

    async def to_provider(self):
        r = await self.get("/admin/sso/login")
        assert r.status_code == 303, r.text
        return r.headers["location"]

    async def back_from(self, address):
        """Follow the provider's redirect; returns the callback's path."""
        back = urlsplit((await self.http.get(address)).headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == "https://tools.test/admin/sso/callback"
        return f"{back.path}?{back.query}"

    async def sign_in(self):
        """Returns the problem the page is told about, or None."""
        r = await self.get(await self.back_from(await self.to_provider()))
        assert r.status_code == 303 and "__Host-device-tools-sso" not in self.cookies
        return parse_qs(urlsplit(r.headers["location"]).query).get("problem", [None])[0]

    async def inside(self):
        return (await self.get("/admin/api/state")).status_code == 200


@pytest.fixture
def site(rig):
    @contextlib.asynccontextmanager
    async def start(**settings):
        async with Provider().running() as provider, httpx.AsyncClient(timeout=10) as http:
            async with rig(**{**dict(
                    admin_hosts=["127.0.0.1", "tools.test"], trusted_proxies="127.0.0.1", admin_url="https://tools.test",
                    oidc_issuer=provider.issuer, oidc_client_id=CLIENT, oidc_client_secret=SECRET,
                    oidc_admin_group="phone-admins", oidc_name="Authentik"), **settings}) as r:
                yield r, provider, lambda: Visitor(r.admin_url, http)
    return start


async def test_a_member_of_the_group_gets_in(site):
    async with site() as (r, provider, visitor):
        v = visitor()
        first = (await v.get("/admin/api/session")).json()
        assert first == {"signed_in": False, "name": None, "sso": {"name": "Authentik", "ready": True}, "password": "off"}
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
        assert await v.sign_in() == "not_admin"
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


async def test_password_works_only_on_localhost(site):
    async with site() as (r, _, visitor):
        r.hub.store.set_admin_password(PASSWORD)
        v = visitor()
        assert (await v.get("/admin/api/session", "POST", json={"password": PASSWORD})).status_code == 403
        assert not await v.inside()
        async with httpx.AsyncClient(base_url=r.admin_url + "/admin", headers={"X-Device-Tools": "admin"}) as local:
            pretending = {"X-Forwarded-For": "127.0.0.1"}  # through the proxy, even if it passed on "localhost"
            assert (await local.post("/api/session", json={"password": PASSWORD}, headers=pretending)).status_code == 403
            assert (await local.get("/api/session")).json()["password"] == "set"
            assert (await local.post("/api/session", json={"password": PASSWORD})).status_code == 200
            assert (await local.get("/api/state")).status_code == 200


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
        assert "Eric signed in" in ours and "isn't in the group" in ours
        assert not any(x in ours for x in (SECRET, code, *v.cookies.values()))
