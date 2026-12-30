"""Each assistant has its own key, and reaches only the phones an admin chose for it."""

import asyncio
import contextlib

import httpx
import pytest

from device_tools.fake_phone import answer

from conftest import KEY
from test_admin import browser, signed_in
from test_people import people, ADMINS  # noqa: F401

pytestmark = pytest.mark.anyio


def device(r, token):
    return r.hub.store.device_for_token(token).id


@contextlib.asynccontextmanager
async def two(rig, **settings):
    """Two phones in conversations, each with its own assistant, and no shared key."""
    async with rig(**{"mcp_key": "", **settings}) as r:
        tokens = r.paired("A"), r.paired("B")
        made = [r.hub.store.add_assistant(f"Assistant {i}", [device(r, t)]) for i, t in enumerate(tokens)]
        async with r.phone(tokens[0]) as a, r.phone(tokens[1]) as b:
            yield r, (a, b), [m[0] for m in made], [m[1] for m in made]


async def status(r, key):
    async with httpx.AsyncClient() as http:
        return (await http.post(f"{r.mcp_url}/mcp", headers={"Authorization": f"Bearer {key}"}, json={})).status_code


async def test_an_assistant_reaches_only_its_own_phones(rig):
    async with two(rig) as (r, phones, assistants, keys):
        # All at once, so that a mix-up between simultaneous requests would show.
        async def attempt(i, j):
            return i, j, await r.call("show_map", phones[j].code, key=keys[i], query=f"from {i}")
        for i, j, result in await asyncio.gather(*(attempt(i, j) for i in (0, 1) for j in (0, 1) for _ in range(5))):
            assert result["ok"] == (i == j), (i, j, result)
            assert i == j or "allowed" in result["error"]
        rows = r.hub.store.recent_audit()
        assert {(a["name"], a["assistant_name"], a["outcome"]) for a in rows} == {
            ("A", "Assistant 0", "ok"), ("B", "Assistant 1", "ok"),
            ("B", "Assistant 0", "not_its_phone"), ("A", "Assistant 1", "not_its_phone")}


async def test_changes_apply_to_the_next_call(rig):
    async with two(rig) as (r, phones, (one, _), (key, _)):
        store, a, b = r.hub.store, phones[0], phones[1]
        store.update_assistant(one.id, "One", [])
        assert not (await r.call("show_map", a.code, key=key, query="x"))["ok"]
        store.update_assistant(one.id, "One", store.assistants()[0].phones | {d.id for d in store.devices()})
        for phone in (a, b):
            assert (await r.call("show_map", phone.code, key=key, query="x"))["ok"]
        newer = store.new_assistant_key(one.id)
        assert await status(r, key) == 401
        assert (await r.call("show_map", a.code, key=newer, query="x"))["ok"]
        assert store.remove_assistant(one.id) and not store.remove_assistant(one.id)
        assert await status(r, newer) == 401


async def test_losing_access_while_waiting_for_the_phone(rig):
    async with rig(mcp_key="", offline_wait=2) as r:
        token = r.paired()
        assistant, key = r.hub.store.add_assistant("One", [device(r, token)])
        async with r.phone(token) as phone:
            code = phone.code
        waiting = asyncio.create_task(r.call("show_map", code, key=key, query="x"))
        await asyncio.sleep(0.7)
        r.hub.store.update_assistant(assistant.id, "One", [])
        asked = []
        async with r.phone(token, lambda *a: asked.append(a) or answer(*a)):
            assert "allowed" in (await waiting)["error"]
        assert not asked


async def test_the_shared_key_reaches_every_phone_and_can_be_turned_off(rig):
    async with two(rig, mcp_key=KEY) as (r, phones, *_):
        for phone in phones:
            assert (await r.call("show_map", phone.code, query="x"))["ok"]
        assert r.hub.store.recent_audit(1)[0]["assistant_name"] is None
    async with rig(mcp_key="") as r, httpx.AsyncClient() as http:
        for header in (f"Bearer {KEY}", "Bearer", "", "Bearer \xff"):
            answered = await http.post(f"{r.mcp_url}/mcp", headers={"Authorization": header.encode("latin-1")})
            assert answered.status_code == 401, header


async def test_a_phones_token_or_an_assistants_key_doesnt_open_the_other_door(rig):
    async with rig(mcp_key="") as r:
        token = r.paired()
        _, key = r.hub.store.add_assistant("One", [device(r, token)])
        assert await status(r, token) == 401
        with pytest.raises(Exception, match="401|403"):
            async with r.phone(key):
                pass


async def test_admins_manage_assistants_on_the_page(rig, caplog, tmp_path):
    caplog.set_level("INFO")
    async with rig(mcp_key="") as r, browser(r) as http:
        await signed_in(r, http)
        phone = device(r, r.paired("Mine"))
        for body, expected in [({}, 400), ({"name": " ", "phones": []}, 400), ({"name": "S", "phones": "x"}, 400),
                               ({"name": "S", "phones": [1]}, 400), ({"name": "S", "phones": ["gone"]}, 409)]:
            assert (await http.post("/api/assistants", json=body)).status_code == expected, body
        made = (await http.post("/api/assistants", json={"name": " Skylar ", "phones": [phone, phone]})).json()
        state = (await http.get("/api/state")).json()
        assert state["shared_key"] is False
        assert state["assistants"] == [{"id": made["id"], "name": "Skylar", "phones": [phone], "used_s_ago": None}]
        assert state["phones"][0]["assistants"] == ["Skylar"]
        assert await status(r, made["key"]) != 401
        assert (await http.get("/api/state")).json()["assistants"][0]["used_s_ago"] == 0

        path = f"/api/assistants/{made['id']}"
        newer = (await http.post(path + "/key")).json()["key"]
        assert await status(r, made["key"]) == 401 and await status(r, newer) != 401
        assert (await http.put(path, json={"name": "Sky", "phones": []})).status_code == 200
        assert (await http.get("/api/state")).json()["phones"][0]["assistants"] == []
        assert (await http.delete(path)).status_code == 200
        for method, end in [("PUT", ""), ("DELETE", ""), ("POST", "/key")]:
            gone = await http.request(method, path + end, json={"name": "S", "phones": []})
            assert gone.status_code == 404
        stored = b"".join(p.read_bytes() for p in tmp_path.glob("test.db*"))
        for key in (made["key"], newer):
            assert key not in caplog.text and key.encode() not in stored


async def test_users_see_only_who_uses_their_own_phone(people):  # noqa: F811
    async with people() as p:
        admin, kim = await p.sign_in("Eric", ADMINS), await p.approved("Kim")
        mine, other = p.phone("Kim's", "Kim"), p.phone("Eric's", "Eric")
        assistant, _ = p.store.add_assistant("Skylar", [mine, other])
        state = (await kim.get("/admin/api/state")).json()
        assert state["assistants"] is None and [x["assistants"] for x in state["phones"]] == [["Skylar"]]
        for method, path in [("POST", ""), ("PUT", "/" + assistant.id), ("DELETE", "/" + assistant.id), ("POST", f"/{assistant.id}/key")]:
            answered = await kim.get("/admin/api/assistants" + path, method, json={"name": "S", "phones": []})
            assert answered.status_code == 403
        assert p.store.assistants() == [assistant]
        assert len((await admin.get("/admin/api/state")).json()["assistants"][0]["phones"]) == 2


async def test_a_removed_phone_leaves_its_assistants(rig):
    async with rig() as r:
        phone = device(r, r.paired())
        assistant, _ = r.hub.store.add_assistant("One", [phone])
        r.hub.store.revoke(phone)
        assert r.hub.store.assistant(assistant.id).phones == frozenset()
