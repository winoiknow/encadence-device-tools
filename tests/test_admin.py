import asyncio

import httpx
import pytest

from device_tools.config import TOOLS, networks
from device_tools.fake_phone import FakePhone

pytestmark = pytest.mark.anyio

PASSWORD = "correct horse battery"
HEADER = {"X-Device-Tools": "admin"}


def browser(r, **kw):
    return httpx.AsyncClient(base_url=r.admin_url + "/admin", headers=HEADER, timeout=10, **kw)


async def signed_in(r, http):
    r.hub.store.set_admin_password(PASSWORD)
    assert (await http.post("/api/session", json={"password": PASSWORD})).status_code == 200


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


async def test_nothing_is_readable_or_changeable_without_signing_in(rig):
    async with rig() as r, browser(r) as http:
        r.paired()
        phone = r.hub.store.devices()[0]
        assert (await http.get("/api/session")).json() == {"signed_in": False, "password_set": False}
        assert (await http.post("/api/session", json={"password": ""})).status_code == 409  # no password yet
        for method, path in [("GET", "state"), ("GET", "activity"), ("POST", "pairings"), ("DELETE", "pairings/x"),
                             ("PUT", f"phones/{phone.id}"), ("DELETE", f"phones/{phone.id}")]:
            assert (await http.request(method, f"/api/{path}")).status_code == 401, path
        assert r.hub.store.devices() == [phone]


async def test_sign_in_and_out(rig):
    async with rig() as r, browser(r) as http:
        r.hub.store.set_admin_password(PASSWORD)
        assert PASSWORD not in r.hub.store.admin_password_hash()
        assert (await http.post("/api/session", json={"password": PASSWORD + "x"})).status_code == 403
        answer = await http.post("/api/session", json={"password": PASSWORD})
        cookie = answer.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "secure" not in cookie
        stolen = dict(http.cookies)
        assert (await http.get("/api/state")).status_code == 200
        await http.delete("/api/session")
        async with browser(r, cookies=stolen) as other:  # signing out ends it on the server too
            assert (await other.get("/api/state")).status_code == 401


async def test_changing_the_password_signs_everyone_out(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        r.hub.store.set_admin_password("another long password")
        assert (await http.get("/api/state")).status_code == 401


async def test_password_guessing_is_limited(rig):
    async with rig() as r, browser(r) as http:
        r.hub.store.set_admin_password(PASSWORD)
        codes = [(await http.post("/api/session", json={"password": "wrong"})).status_code for _ in range(6)]
        assert codes == [403] * 5 + [429]
        assert (await http.post("/api/session", json={"password": PASSWORD})).status_code == 429


async def test_other_websites_cant_make_changes(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        r.paired()
        phone = r.hub.store.devices()[0]
        del http.headers["X-Device-Tools"]
        assert (await http.delete(f"/api/phones/{phone.id}")).status_code == 403
        assert r.hub.store.devices() == [phone]


async def test_https_and_host_rules(rig):
    async with rig(admin_hosts=["127.0.0.1", "admin.test"], trusted_proxies="127.0.0.1") as r, browser(r) as http:
        r.hub.store.set_admin_password(PASSWORD)
        plain = await http.get("/", headers={"Host": "admin.test"})
        assert plain.status_code == 403 and "HTTPS" in plain.text
        proxied = {"Host": "admin.test", "X-Forwarded-Proto": "https"}
        page = await http.get("/", headers=proxied)
        assert page.status_code == 200 and "frame-ancestors 'none'" in page.headers["content-security-policy"]
        answer = await http.post("/api/session", json={"password": PASSWORD}, headers=proxied)
        assert "secure" in answer.headers["set-cookie"].lower()
        assert (await http.get("/", headers={"Host": "evil.test", "X-Forwarded-Proto": "https"})).status_code == 400


async def test_admin_is_only_on_its_own_port(rig):
    async with rig() as r, httpx.AsyncClient() as http:
        for url in (r.phone_url, r.mcp_url):
            assert (await http.get(f"{url}/admin/api/session")).status_code in (401, 404)


async def test_add_a_phone_from_the_page(rig):
    async with rig(public_url="https://tools.test") as r, browser(r) as http:
        await signed_in(r, http)
        made = (await http.post("/api/pairings", json={"name": "  Mom's   Pixel ", "tools": ["show_map", "navigate"]})).json()
        assert made["qr"].startswith("data:image/svg+xml") and made["server"] == "https://tools.test"
        waiting = (await http.get("/api/state")).json()
        assert [(p["id"], p["name"]) for p in waiting["pairings"]] == [(made["id"], "Mom's Pixel")]
        assert made["code"] not in str(waiting)

        paired = await asyncio.to_thread(FakePhone.pair, r.phone_url, made["code"])
        async with r.phone(paired["token"]):
            now = (await http.get("/api/state")).json()
            assert now["pairings"] == []
            phone, = now["phones"]
            assert (phone["name"], phone["tools"], phone["online"]) == ("Mom's Pixel", ["navigate", "show_map"], True)
        await until(lambda: not r.hub.connections)
        assert (await http.get("/api/state")).json()["phones"][0]["online"] is False


async def test_a_cancelled_code_stops_working(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        made = (await http.post("/api/pairings", json={"name": "Phone", "tools": []})).json()
        assert made["qr"] is None  # no PUBLIC_URL
        assert (await http.delete(f"/api/pairings/{made['id']}")).status_code == 200
        assert (await http.delete(f"/api/pairings/{made['id']}")).status_code == 404
        assert r.hub.store.redeem_pairing(made["code"]) is None


async def test_changes_apply_to_a_connected_phone_at_once(rig):
    async with rig() as r, browser(r) as http, r.phone() as phone, r.phone() as other:
        await signed_in(r, http)
        path = f"/api/phones/{phone.ready['device_id']}"
        assert (await http.put(path, json={"name": "Kid", "tools": ["show_map"]})).status_code == 200
        assert "isn't allowed" in (await r.call("place_call", phone.code, name="Mom"))["error"]
        assert (await r.call("show_map", phone.code, query="park"))["ok"]
        assert (await r.call("place_call", other.code, name="Mom"))["ok"]

        assert (await http.delete(path)).status_code == 200
        await asyncio.wait_for(phone.task, 2)
        assert phone.ws.close_code == 4401
        assert (await http.put(path, json={"name": "Kid", "tools": []})).status_code == 404
        assert (await r.call("show_map", other.code, query="park"))["ok"]


async def test_bad_input_is_refused(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        for body in ({"name": "", "tools": []}, {"name": "x" * 41, "tools": []}, {"name": "a\u0000b", "tools": []},
                     {"name": 5, "tools": []}, {"name": "ok", "tools": ["format_phone"]}, {"name": "ok", "tools": "all"},
                     {"name": "ok", "tools": [[]]}, {"name": "ok"}, []):
            assert (await http.post("/api/pairings", json=body)).status_code == 400, body
        assert (await http.post("/api/pairings", content=b"x" * 5000)).status_code == 413
        assert (await http.get("/api/activity?before=soon")).status_code == 400
        assert r.hub.store.pairings() == []


async def test_activity_pages_and_filters(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        r.paired("A"), r.paired("B")
        store, (a, b) = r.hub.store, r.hub.store.devices()
        now, start = [store.clock()], store.clock()
        store.clock = lambda: now[0]
        for i in range(70):
            now[0] = start + i
            store.audit(str(i), (a if i % 7 else b).id, TOOLS[i % 7], "ok", i)
        first = (await http.get("/api/activity")).json()
        assert first["more"] and [c["ms"] for c in first["calls"]] == list(range(69, 19, -1))
        rest = (await http.get("/api/activity", params={"before": first["calls"][-1]["at"]})).json()
        assert not rest["more"] and [c["ms"] for c in rest["calls"]] == list(range(19, -1, -1))
        only_b = (await http.get("/api/activity", params={"phone": b.id})).json()["calls"]
        assert len(only_b) == 10 and {c["phone"] for c in only_b} == {"B"}


async def test_only_allowed_networks_see_anything(rig):
    nets = lambda *n: networks("ADMIN_ALLOW", ",".join(n))
    async with rig(admin_allow=nets("192.168.1.0/24"), admin_deny=nets("192.168.1.1"), trusted_proxies="127.0.0.1",
                   admin_hosts=["tools.test"]) as r, browser(r) as http:
        r.hub.store.set_admin_password(PASSWORD)

        async def visit(*addresses, path="/"):
            forwarded = {"Host": "tools.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": ", ".join(addresses)}
            return (await http.get(path, headers=forwarded)).status_code

        assert await visit("192.168.1.50") == 200
        for path in ("/", "/app.js", "/api/session"):
            assert await visit("192.168.1.1", path=path) == 404      # the internet, as the outer proxy shows it
        assert await visit("203.0.113.9") == 404
        assert await visit("192.168.1.50", "192.168.1.1") == 404     # a visitor can't claim another address
        assert await visit("nonsense") == 404


async def test_addresses_without_the_page_name_lead_to_it(rig):
    async with rig() as r, httpx.AsyncClient(follow_redirects=True) as http:
        for path in ("", "/", "/admin"):
            page = await http.get(r.admin_url + path)
            assert page.status_code == 200 and page.url.path == "/admin/"


async def test_the_page_shows_what_the_phone_says_it_is(rig):
    async with rig() as r, browser(r) as http:
        await signed_in(r, http)
        token = r.paired("Mom's phone")

        async def shown(model):
            async with FakePhone(r.phone_url, token, model=model):
                phone, = (await http.get("/api/state")).json()["phones"]
                return phone["model"], phone["app_version"]

        assert await shown("Google Pixel 8 Pro") == ("Google Pixel 8 Pro", "fake")
        for odd in (None, "", 5, ["x"], "a\u202eb"):  # missing in older apps
            assert (await shown(odd))[0] is None
        assert len((await shown("x" * 5000))[0]) == 60
