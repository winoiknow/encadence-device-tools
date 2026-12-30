"""The management API, and blocking people, which stops their phones."""

import asyncio
import contextlib
import sqlite3

import httpx
import pytest

from device_tools.config import TOOLS, Settings, from_env
from device_tools.fake_phone import FakePhone, answer
from device_tools.store import Store

from conftest import KEY
from test_ca_check import a_proxy, until
from test_certificates import certs, security  # noqa: F401
from test_people import ADMINS, people  # noqa: F401

pytestmark = pytest.mark.anyio

MANAGE = "m" * 40
ON = {"unified": True, "management_key": MANAGE}


def client(r, key=MANAGE, person="eric"):
    return httpx.AsyncClient(base_url=r.management_url + "/manage/v1", timeout=20,
                             headers={"Authorization": f"Bearer {key}", "Acting-Person": person})


@pytest.fixture
def managed(rig):
    @contextlib.asynccontextmanager
    async def start(**settings):
        async with rig(**{**ON, **settings}) as r, client(r) as http:
            yield r, http
    return start


def problem(response):
    error = response.json()["error"]
    return response.status_code, error["code"], error["field"]


def phone_id(r, token):
    return r.hub.store.device_for_token(token).id


async def refused(phone):
    with pytest.raises(Exception, match="403"):
        async with phone:
            pass


async def test_closed_without_the_switch_and_strict_about_its_key(rig, monkeypatch):
    async with rig() as r:
        assert r.management_url == ""
    for key in ("", "short"):
        with pytest.raises(SystemExit, match="MANAGEMENT_API_KEY"):
            Settings(unified=True, management_key=key)
    assert MANAGE not in repr(Settings(**ON))
    monkeypatch.setenv("UNIFIED_SYSTEM_ACCESS", "maybe")
    with pytest.raises(SystemExit, match="True or False"):
        from_env()
    monkeypatch.setenv("UNIFIED_SYSTEM_ACCESS", "true")
    monkeypatch.setenv("MANAGEMENT_API_KEY", MANAGE)
    monkeypatch.setenv("LISTEN_HOST", "0.0.0.0")
    assert (from_env().unified, from_env().management_listen_host) == (True, "127.0.0.1")  # never opened by accident


async def test_every_address_needs_the_key_and_a_person(managed):
    async with managed(mcp_key=KEY) as (r, http):
        token = r.paired()
        phone = phone_id(r, token)
        _, assistants_key = r.hub.store.add_assistant("One", [phone])
        assert (await http.get("/health", headers={"Authorization": ""})).json() == {"ok": True}
        paths = [("GET", p) for p in ("about", "status", "phones", f"phones/{phone}", "pairings", "assistants", "activity", "ca", "people")]
        paths += [("PATCH", f"phones/{phone}"), ("DELETE", f"phones/{phone}"), ("DELETE", f"phones/{phone}/certificate"), ("POST", "pairings"),
                  ("POST", "assistants"), ("POST", "ca/test"), ("PUT", "people/kim"), ("DELETE", "people/kim"), ("GET", "nonsense")]
        for method, path in paths:
            for wrong in ("", "Bearer", "Bearer wrong", f"Basic {MANAGE}", f"Bearer {KEY}", f"Bearer {token}", f"Bearer {assistants_key}"):
                assert problem(await http.request(method, path, headers={"Authorization": wrong})) == (401, "unauthorized", None), path
        assert problem(await http.get("phones", headers={"Acting-Person": "two words"})) == (400, "invalid", "Acting-Person")
        assert r.hub.store.device(phone)
        # And this key opens no other door.
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {MANAGE}"}) as other:
            assert (await other.post(f"{r.mcp_url}/mcp", json={})).status_code == 401
            assert (await other.get(f"{r.admin_url}/admin/api/state")).status_code == 401
            assert (await other.post(f"{r.phone_url}/certificate", json={})).status_code == 401


async def test_about_status_and_unknown_addresses(managed):
    async with managed() as (r, http):
        about = (await http.get("about")).json()
        assert about["part"] == "device-tools-server" and about["tools"] == list(TOOLS) and about["version"]
        async with r.phone():
            assert (await http.get("status")).json() == {"ok": True, "checks": [{"name": "Phones", "ok": True, "detail": "1 of 1 connected"}]}
        for method, path in [("GET", "nonsense"), ("GET", "phones/x"), ("PATCH", "phones/x"), ("DELETE", "phones/x"), ("DELETE", "phones/x/certificate"),
                             ("DELETE", "pairings/x"), ("GET", "assistants/x"), ("DELETE", "assistants/x"), ("POST", "assistants/x/replace")]:
            assert problem(await http.request(method, path, **({"json": {}} if method == "PATCH" else {}))) == (404, "not_found", None), path


async def test_a_phone_from_pairing_to_removal(managed):
    async with managed(public_url="https://tools.test") as (r, http):
        made = (await http.post("pairings", json={"name": "Kim's  phone", "owner": "kim", "tools": ["show_map", "navigate"]})).json()
        assert made["link"].endswith(f"code={made['code']}") and made["qr"].startswith("data:image/svg+xml")
        listed = (await http.get("pairings")).json()["items"]
        assert listed == [{k: made[k] for k in ("id", "name", "owner", "tools", "expires_at")}]
        paired = await asyncio.to_thread(FakePhone.pair, r.phone_url, made["code"])
        assert (await http.get("pairings")).json()["items"] == []
        path = "phones/" + paired["device_id"]
        phone = (await http.get(path)).json()
        assert (phone["name"], phone["owner"], phone["tools"], phone["revision"], phone["online"], phone["certificate"]) == (
            "Kim's phone", "kim", ["navigate", "show_map"], 1, False, None)

        async with r.phone(paired["token"]) as connected:
            changed = (await http.patch(path, json={"revision": 1, "tools": ["show_map"]})).json()
            assert changed["online"] and (changed["name"], changed["owner"], changed["tools"], changed["revision"]) == ("Kim's phone", "kim", ["show_map"], 2)
            assert "allowed" in (await r.call("navigate", connected.code, destination="x"))["error"]  # at once
            assert (await http.get("phones")).json()["items"] == [(await http.get(path)).json()]
            assert (await http.delete(path)).status_code == 200
            await until(lambda: not r.hub.connections)
        assert problem(await http.delete(path)) == (404, "not_found", None)

        code = (await http.post("pairings", json={"name": "Other", "tools": []})).json()
        assert (await http.delete("pairings/" + code["id"])).status_code == 200
        assert r.hub.store.redeem_pairing(code["code"]) is None


async def test_mistakes_name_the_field_and_change_nothing(managed):
    async with managed() as (r, http):
        phone = phone_id(r, r.paired("Phone"))
        assistant, _ = r.hub.store.add_assistant("Skylar", [phone])
        before = r.hub.store.devices(), r.hub.store.assistants()
        p, a = f"phones/{phone}", f"assistants/{assistant.id}"
        for method, path, body, field in [
            ("PATCH", p, {"name": "x"}, "revision"), ("PATCH", p, {"revision": True, "name": "x"}, "revision"),
            ("PATCH", p, {"revision": 1, "name": ""}, "name"), ("PATCH", p, {"revision": 1, "name": "x" * 41}, "name"),
            ("PATCH", p, {"revision": 1, "name": None}, "name"), ("PATCH", p, {"revision": 1, "tools": ["fly"]}, "tools"),
            ("PATCH", p, {"revision": 1, "tools": [["x"]]}, "tools"), ("PATCH", p, {"revision": 1, "tools": None}, "tools"),
            ("PATCH", p, {"revision": 1, "owner": "a b"}, "owner"), ("PATCH", p, {"revision": 1, "blocked": True}, "blocked"),
            ("POST", "pairings", {"tools": []}, "name"), ("POST", "pairings", {"name": "x"}, "tools"),
            ("POST", "assistants", {"name": "x"}, "phones"), ("POST", "assistants", {"name": "x", "phones": ["gone"]}, "phones"),
            ("POST", "assistants", {"name": "x", "phones": [1]}, "phones"), ("POST", "assistants", {"name": "x", "phones": [], "key": "mine"}, "key"),
            ("PATCH", a, {"revision": 1, "phones": ["gone"]}, "phones"), ("PATCH", a, {"phones": []}, "revision"),
            ("PUT", "people/kim", {"blocked": "yes"}, "blocked"), ("PUT", "people/kim", {}, "blocked"),
        ]:
            assert problem(await http.request(method, path, json=body)) == (400, "invalid", field), body
        for raw in (b"", b"[]", b"{", b"[" * 60_000, b'{"name":"' + b"x" * 70_000 + b'"}'):
            assert problem(await http.post("pairings", content=raw)) == (400, "invalid", None)
        for query in ("limit=0", "limit=201", "limit=x", "before=yesterday", "before=2026-12-30T03:14:51", "before=5"):
            assert problem(await http.get("activity?" + query))[:2] == (400, "invalid"), query
        assert (r.hub.store.devices(), r.hub.store.assistants()) == before and r.hub.store.pairings() == []


async def test_two_admins_at_once(managed):
    async with managed() as (r, http):
        phone = phone_id(r, r.paired("Phone"))
        answers = await asyncio.gather(*(http.patch(f"phones/{phone}", json={"revision": 1, "name": f"Name {i}"}) for i in range(8)))
        assert sorted(x.status_code for x in answers) == [200] + [409] * 7
        assert {problem(x)[1] for x in answers if x.status_code == 409} == {"changed"}
        won = next(x.json() for x in answers if x.status_code == 200)
        assert r.hub.store.device(phone).name == won["name"] and won["revision"] == 2
        r.hub.store.set_tools(phone, [])  # changes from the command line count too
        assert problem(await http.patch(f"phones/{phone}", json={"revision": 2, "name": "x"}))[1] == "changed"


async def test_assistants(managed, caplog, tmp_path):
    caplog.set_level("INFO")
    async with managed(mcp_key="") as (r, http):
        token = r.paired("Phone")
        phone = phone_id(r, token)
        answered = await http.post("assistants", json={"name": " Skylar ", "phones": [phone]})
        made = answered.json()
        key, path = made.pop("key"), f"assistants/{made['id']}"
        assert answered.status_code == 201 and made == {"id": made["id"], "revision": 1, "name": "Skylar", "phones": [phone], "last_used": None}
        assert problem(await http.post("assistants", json={"name": "Skylar", "phones": []})) == (409, "name_taken", None)
        async with r.phone(token) as connected:
            assert (await r.call("show_map", connected.code, key=key, query="x"))["ok"]
            assert (await http.get(path)).json()["last_used"] and (await http.get(f"phones/{phone}")).json()["assistants"] == [made["id"]]
            newer = (await http.post(path + "/replace")).json()
            assert newer["revision"] == 2 and newer["last_used"] is None
            assert (await r.call("show_map", connected.code, key=newer["key"], query="x"))["ok"]
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as old:
                assert (await old.post(f"{r.mcp_url}/mcp", json={})).status_code == 401
            assert problem(await http.patch(path, json={"revision": 1, "phones": []}))[1] == "changed"
            changed = (await http.patch(path, json={"revision": 2, "phones": []})).json()
            assert (changed["name"], changed["phones"]) == ("Skylar", [])
            assert "allowed" in (await r.call("show_map", connected.code, key=newer["key"], query="x"))["error"]
        listed = await http.get("assistants")
        assert (await http.delete(path)).status_code == 200 and (await http.get("assistants")).json() == {"items": []}
        stored = b"".join(p.read_bytes() for p in tmp_path.glob("test.db*"))
        for secret in (key, newer["key"], MANAGE):
            assert secret not in caplog.text + listed.text and secret.encode() not in stored
        assert "eric added the assistant Skylar" in caplog.text


async def test_activity_in_pages(managed):
    async with managed() as (r, http):
        store = r.hub.store
        phone, other = phone_id(r, r.paired("Phone")), phone_id(r, r.paired("Other"))
        now = 1_800_000_000.0000007
        store.clock = lambda: now
        for i in range(7):
            now += 0.1234567  # several in one second
            store.audit(f"c{i}", (phone, other)[i == 3], "show_map", "ok", i)
        seen, query = [], "limit=2"
        while True:
            page = (await http.get("activity?" + query)).json()
            seen += page["items"]
            if not page["more"]:
                break
            query = f"limit=2&before={page['items'][-1]['at']}"
        assert [x["id"] for x in seen] == [f"c{i}" for i in reversed(range(7))]
        assert [x["id"] for x in (await http.get(f"activity?phone={other}")).json()["items"]] == ["c3"]
        # A new owner doesn't see what happened before.
        revision = store.device(phone).revision
        now += 1
        await http.patch(f"phones/{phone}", json={"revision": revision, "owner": "kim"})
        now += 1
        store.audit("later", phone, "navigate", "ok", 1)
        await http.patch(f"phones/{phone}", json={"revision": revision + 1, "name": "Renamed"})  # not a new owner
        assert [x["id"] for x in (await http.get("activity?owner=kim")).json()["items"]] == ["later"]


async def test_blocking_someone_stops_their_phones_until_unblocked(managed):
    asked = []
    async with managed() as (r, http):
        store = r.hub.store
        kims, sams = r.paired("Kim's"), r.paired("Sam's")
        for token, owner in ((kims, "kim"), (sams, "sam")):
            await http.patch(f"phones/{phone_id(r, token)}", json={"revision": 1, "owner": owner})
        code = store.create_pairing("Another", TOOLS, 60, "kim")
        async with r.phone(kims, lambda *a: asked.append(a) or answer(*a)) as hers, r.phone(sams) as his:
            assert (await r.call("show_map", hers.code, query="x"))["ok"] and asked.pop()
            for _ in range(2):  # repeating does no harm
                assert (await http.put("people/kim", json={"blocked": True})).status_code == 200
            assert [d for d in r.hub.connections] == [phone_id(r, sams)]
            assert "blocked" in (await r.call("show_map", hers.code, query="x"))["error"] and not asked
            assert (await r.call("show_map", his.code, query="x"))["ok"]
        assert store.recent_audit(2)[1]["outcome"] == "blocked"
        assert store.redeem_pairing(code) is None
        await refused(r.phone(kims))
        assert (await http.get(f"phones/{phone_id(r, kims)}")).json()["blocked"]
        assert problem(await http.post("pairings", json={"name": "x", "tools": [], "owner": "kim"})) == (400, "invalid", "owner")

        await http.put("people/kim", json={"blocked": False})
        async with r.phone(kims) as hers:  # still paired
            assert (await r.call("show_map", hers.code, query="x"))["ok"]


async def test_blocked_while_a_call_waits_for_the_phone(managed):
    async with managed(offline_wait=2, sweep_every=60) as (r, http):
        token = r.paired()
        await http.patch(f"phones/{phone_id(r, token)}", json={"revision": 1, "owner": "kim"})
        async with r.phone(token) as phone:
            code = phone.code
        waiting = asyncio.create_task(r.call("show_map", code, query="x"))
        await asyncio.sleep(0.5)
        r.hub.store.block("kim", True)
        # Even if it slips in, as when it was already signing in.
        r.hub.connections[phone_id(r, token)] = type("C", (), {"tools": frozenset(TOOLS), "device_id": phone_id(r, token), "send": None,
                                                              "close": None, "verified": False})()
        assert "blocked" in (await waiting)["error"]
        r.hub.connections.clear()


async def test_giving_a_phone_to_someone_blocked_stops_it(managed):
    async with managed() as (r, http):
        token = r.paired()
        await http.put("people/kim", json={"blocked": True})
        async with r.phone(token):
            changed = await http.patch(f"phones/{phone_id(r, token)}", json={"revision": 1, "owner": "kim"})
            assert changed.json()["blocked"] and not changed.json()["online"]


async def test_deleting_a_person(managed):
    async with managed() as (r, http):
        store, hers, other = r.hub.store, r.paired("Kim's"), r.paired("Other")
        await http.patch(f"phones/{phone_id(r, hers)}", json={"revision": 1, "owner": "kim"})
        code = store.create_pairing("Another", TOOLS, 60, "kim")
        assistant, _ = store.add_assistant("One", [phone_id(r, hers), phone_id(r, other)])
        async with r.phone(hers):
            for _ in range(2):
                assert (await http.delete("people/kim")).status_code == 200
            await until(lambda: not r.hub.connections)
        assert [d.name for d in store.devices()] == ["Other"] and store.redeem_pairing(code) is None
        assert store.assistant(assistant.id).phones == {phone_id(r, other)}


async def test_people_known_from_the_admin_page(people):  # noqa: F811
    async with people(**ON) as p:
        # Sign-ins from before the console; now the page only knows the password.
        import types
        for name, admins in (("Eric", True), ("Kim", False)):
            p.store.signed_in(types.SimpleNamespace(issuer="i", subject=name, name=name, email=None, in_admin_group=admins))
        p.store.set_role(p.id("Kim"), "user")
        v = p.visitor()
        session = (await v.get("/admin/api/session")).json()
        assert (session["sso"], session["console"], session["password"]) == (None, True, "off")
        assert (await v.get("/admin/sso/login")).headers["location"] == "/admin/?problem=setup"
        async with client(p.r) as http:
            assert all(x["issuer"] and x["subject"] and x["in_admin_group"] in (True, False) for x in (await http.get("people")).json()["items"])
            assert [(x["id"], x["name"], x["role"]) for x in (await http.get("people")).json()["items"]] == [
                (p.id("Eric"), "Eric", "admin"), (p.id("Kim"), "Kim", "user")]
            for name, role in (("Eric", "admin"), ("Kim", "user")):
                who = p.id(name)
                await http.put(f"people/{who}", json={"blocked": True})
                assert p.store.account(who).role == "blocked" and not p.store.account(who).approved
                await http.put(f"people/{who}", json={"blocked": False})
                assert p.store.account(who).role == role


async def test_someone_blocked_in_the_console_cant_use_the_admin_page_later(people):  # noqa: F811
    async with people() as p:
        eric, kim = await p.sign_in("Eric", ADMINS), await p.sign_in("Kim", ADMINS)
        p.store.block(p.id("Kim"), True)
        assert not await kim.inside() and not await (await p.sign_in("Kim", ADMINS)).inside()
        assert (await eric.get("/admin/api/people/" + p.id("Kim"), "PUT", json={"role": "user"})).status_code == 200
        assert await kim.inside()


async def test_certificates_through_the_api(certs, monkeypatch):  # noqa: F811
    async with certs(public_url="https://tools.test", **ON) as r, client(r) as http:
        await until(lambda: r.hub.ca_check.state()["status"] == "untested")
        assert (await http.get("ca")).json()["tested_at"] is None
        a_proxy(r, monkeypatch)
        answers = await asyncio.gather(*(http.post("ca/test") for _ in range(3)))
        assert sorted(x.status_code for x in answers) == [200, 429, 429]
        state = (await http.get("ca")).json()
        assert state["status"] == "working" and state["tested_at"].endswith("Z") and "tested_s_ago" not in state
        assert {"name": "Phone certificates", "ok": True, "detail": "Everything works"} in (await http.get("status")).json()["checks"]


async def test_certificates_turned_off(managed):
    async with managed() as (_, http):
        assert (await http.get("ca")).json() == {"mtls": "off", "status": "off", "tested_at": None}
        assert problem(await http.post("ca/test")) == (400, "invalid", None)


async def test_a_database_from_before_blocking(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, tools TEXT NOT NULL,
          created REAL NOT NULL, last_seen REAL, revoked REAL, owner TEXT, owner_since REAL);
        CREATE TABLE people (issuer TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL, email TEXT, last_sign_in REAL NOT NULL,
          id TEXT, role TEXT NOT NULL DEFAULT 'pending', in_admin_group INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (issuer, subject));
        CREATE TABLE assistants (id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL,
          last_used REAL, revoked REAL);
        INSERT INTO devices VALUES ('d1','Kims','h','[]',1,2,NULL,'k1',1);
        INSERT INTO people VALUES ('i','s','Kim',NULL,1,'k1','blocked',0);
        INSERT INTO assistants VALUES ('a1','Skylar','h',1,NULL,NULL);
    """)
    db.close()
    for _ in range(2):
        store = Store(path)
        assert store.device("d1").blocked and store.device("d1").revision == store.assistant("a1").revision == 1
        store.close()
    store = Store(path)
    store.block("k1", False)
    store.close()
    store = Store(path)
    assert not store.device("d1").blocked and store.account("k1").role == "pending"
    store.close()
