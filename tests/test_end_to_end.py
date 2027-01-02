import asyncio
import json
import urllib.error

import httpx
import pytest
import websockets

from device_tools.config import TOOLS
from device_tools.fake_phone import FakePhone, answer

from conftest import KEY

pytestmark = pytest.mark.anyio

CALLS = {
    "lookup_contact": {"query": "mom"},
    "place_call": {"name": "Mom"},
    "send_sms": {"to": "Mom", "body": "On my way"},
    "music_control": {"action": "seek", "skip_seconds": -30, "app": "AntennaPod"},
    "navigate": {"destination": "123 Main St"},
    "show_map": {"latitude": 47.62, "longitude": -122.35, "query": "Space Needle"},
    "open_url": {"url": "https://grapheneos.org"},
    "open_app": {"name": "Camera"},
    "set_alarm": {"time": "07:30", "days": ["mon", "fri"], "label": "Work"},
    "set_timer": {"seconds": 600},
    "set_volume": {"sound": "media", "percent": 40},
    "flashlight": {"on": True},
    "calendar_events": {"start": "2027-01-02", "days": 2},
    "add_calendar_event": {"title": "Dentist", "start": "2027-01-05T15:00", "minutes": 30},
    "read_notifications": {"app": "Signal"},
    "reply_to_notification": {"id": "0123456789ab", "text": "On my way"},
    "read_screen": {},
    "control_screen": {"action": "tap", "target": "New contact"},
}


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


def silent(tool, args):
    return None


async def test_every_tool_reaches_the_phone_and_returns_its_result(rig):
    async with rig() as r, r.phone() as phone:
        results = await asyncio.gather(*(r.call(t, phone.code, **a) for t, a in CALLS.items()))
        for (tool, args), result in zip(CALLS.items(), results):
            assert result == answer(tool, args)
        assert {c["tool"]: c["args"] for c in phone.calls} == CALLS
        assert len(phone.calls) == len(CALLS)
        assert all(0 <= c["clock_ms"] - phone.ready["clock_ms"] < 5000 for c in phone.calls)


async def test_every_tool_is_tried():
    assert set(CALLS) == set(TOOLS)


async def test_half_a_control_request_never_reaches_the_phone(rig):
    async with rig() as r, r.phone() as phone:
        for args in ({"action": "tap"}, {"action": "type"}):
            assert not (await r.call("control_screen", phone.code, **args))["ok"]
        assert phone.calls == []


async def test_phone_errors_reach_hermes(rig):
    cancelled = {"ok": False, "error": "cancelled by user"}
    async with rig() as r, r.phone(respond=lambda *_: cancelled) as phone:
        assert await r.call("place_call", phone.code, name="Mom") == cancelled


async def test_calls_never_cross_between_phones(rig):
    async with rig() as r, r.phone() as a, r.phone() as b:
        for phone, other in ((a, b), (b, a)):
            before = len(other.calls)
            assert (await r.call("show_map", phone.code, query="park"))["ok"]
            assert len(other.calls) == before
        assert len(a.calls) == len(b.calls) == 1


async def test_wrong_code_never_falls_back_to_the_only_phone(rig):
    async with rig() as r, r.phone() as phone:
        for bad in ("", phone.code.upper(), phone.code[:-1], "amber-fox-0000"):
            error = (await r.call("show_map", bad, query="park"))["error"]
            assert ("session code" if bad else "no phone is connected") in error
        assert phone.calls == []


async def test_a_code_belongs_to_one_phone(rig):
    async with rig() as r, r.phone() as a:
        b = r.phone()
        b.code = a.code
        async with b:
            assert b.started["type"] == "conversation.refused"
            await r.call("show_map", a.code, query="park")
            assert (len(a.calls), len(b.calls)) == (1, 0)


async def test_older_code_works_only_while_its_phone_has_a_conversation(rig):
    async with rig(conversation_grace=0) as r, r.phone() as phone:
        older = phone.code
        await phone.send(type="conversation.end", code=older)
        await until(lambda: not r.hub.in_conversation(phone.ready["device_id"]))
        assert "no conversation" in (await r.call("show_map", older, query="park"))["error"]
        await phone.send(type="conversation.start", code="new-code-1234")
        await until(lambda: r.hub.in_conversation(phone.ready["device_id"]))
        await phone.send(type="conversation.end", code=older)  # late, for the earlier one
        assert (await r.call("show_map", older, query="park"))["ok"]


async def test_call_just_after_the_conversation_still_works(rig):
    async with rig() as r, r.phone() as phone:
        await phone.send(type="conversation.end", code=phone.code)
        await until(lambda: not r.hub._open)
        assert (await r.call("show_map", phone.code, query="park"))["ok"]


async def test_offline_phone_gets_nothing_later(rig):
    async with rig() as r:
        token = r.paired()
        async with r.phone(token) as phone:
            code = phone.code
        await until(lambda: not r.hub.connections)
        assert "nothing was done" in (await r.call("place_call", code, name="Mom"))["error"]
        async with r.phone(token) as again:
            await asyncio.sleep(0.2)
            assert again.calls == []


async def test_drop_mid_call_is_unknown_and_not_resent(rig):
    async with rig() as r:
        token = r.paired()
        phone = r.phone(token, silent)
        async with phone:
            call = asyncio.create_task(r.call("send_sms", phone.code, to="Mom", body="hi"))
            await until(lambda: phone.calls)
        async with asyncio.timeout(2.5):  # sooner than the result timeout
            assert "may or may not have happened" in (await call)["error"]
        async with r.phone(token) as again:
            await asyncio.sleep(0.2)
            assert again.calls == []
        assert r.hub.store.recent_audit(1)[0]["outcome"] == "unknown"


async def test_result_can_arrive_after_reconnecting(rig):
    async with rig(drop_grace=2) as r:
        token = r.paired()
        phone = r.phone(token, silent)
        async with phone:
            call = asyncio.create_task(r.call("send_sms", phone.code, to="Mom", body="hi"))
            await until(lambda: phone.calls)
        async with r.phone(token) as again:
            await again.send(type="tool.result", id=phone.calls[0]["id"], result={"ok": True, "to": "+15550100"})
            assert await call == {"ok": True, "to": "+15550100"}


async def test_another_phone_cannot_answer(rig):
    async with rig(result_timeout=0.6) as r, r.phone(respond=silent) as a, r.phone() as b:
        call = asyncio.create_task(r.call("lookup_contact", a.code, query="mom"))
        await until(lambda: a.calls)
        await b.send(type="tool.result", id=a.calls[0]["id"], result={"ok": True, "matches": []})
        assert (await call)["error"] == "the phone didn't answer"


async def test_newer_connection_replaces_the_old(rig):
    async with rig() as r:
        token = r.paired()
        async with r.phone(token) as old, r.phone(token) as new:
            await old.task
            assert old.ws.close_code == 4000
            assert (await r.call("show_map", new.code, query="park"))["ok"]
            assert len(new.calls) == 1


async def test_permissions(rig):
    async with rig() as r, r.phone(r.paired(tools=["show_map", "navigate"]), tools=["show_map", "send_sms", "bogus"]) as phone:
        assert phone.ready["tools"] == ["show_map"]
        assert "isn't allowed" in (await r.call("send_sms", phone.code, to="Mom", body="hi"))["error"]
        assert "doesn't support" in (await r.call("navigate", phone.code, destination="x"))["error"]
        assert phone.calls == []
        r.hub.store.set_tools(phone.ready["device_id"], [])  # takes effect without reconnecting
        assert "isn't allowed" in (await r.call("show_map", phone.code, query="x"))["error"]


async def test_revoked_phone_is_cut_off(rig):
    async with rig() as r:
        token = r.paired()
        async with r.phone(token) as phone:
            r.hub.store.revoke(phone.ready["device_id"])
            assert "session code" in (await r.call("show_map", phone.code, query="x"))["error"]
            async with asyncio.timeout(3):
                await phone.task
            assert phone.ws.close_code == 4401
        with pytest.raises(websockets.InvalidStatus) as e:
            await r.phone(token).__aenter__()
        assert e.value.response.status_code == 401


async def test_rate_limit(rig):
    async with rig() as r, r.phone() as phone:
        results = [await r.call("place_call", phone.code, name="Mom") for _ in range(6)]
        assert [x["ok"] for x in results] == [True] * 5 + [False]
        assert len(phone.calls) == 5
        assert (await r.call("show_map", phone.code, query="x"))["ok"]


async def test_bad_arguments_never_reach_the_phone(rig):
    async with rig() as r, r.phone() as phone:
        bad = [("open_url", {"url": "intent://x"}), ("open_url", {"url": "file:///etc"}), ("place_call", {}),
               ("show_map", {}), ("show_map", {"latitude": 1.0}), ("show_map", {"latitude": 95.0, "longitude": 0.0}),
               ("music_control", {"action": "explode"}), ("music_control", {"action": "seek"}),
               ("music_control", {"action": "seek", "position_seconds": 5, "skip_seconds": 5}), ("music_control", {"action": "pause", "skip_seconds": 5}),
               ("music_control", {"action": "seek", "position_seconds": -5}), ("send_sms", {"to": "Mom", "body": "x" * 1601}),
               ("set_alarm", {"time": "24:00"}), ("set_alarm", {"time": "7pm"}), ("set_alarm", {"time": "07:30", "days": ["someday"]}),
               ("set_timer", {"seconds": 0}), ("set_volume", {}), ("set_volume", {"percent": 50, "change": "up"}), ("set_volume", {"percent": 101}),
               ("calendar_events", {"start": "tomorrow"}), ("calendar_events", {"days": 400}),
               ("add_calendar_event", {"title": "x", "start": "2027-01-05 3pm"}), ("reply_to_notification", {"id": "../x", "text": "hi"})]
        for tool, args in bad:
            result = await r.call(tool, phone.code, **args)
            assert "invalid" in result or result["ok"] is False, (tool, args)
        assert phone.calls == []


async def test_masked_numbers_are_never_dialed(rig):
    async with rig() as r, r.phone() as phone:
        for bad in ("+1555…0100", "+1555...0100", "+1555****100"):
            assert "incomplete" in (await r.call("place_call", phone.code, number=bad))["error"]
            assert "incomplete" in (await r.call("place_call", phone.code, name=bad))["error"]
            assert "incomplete" in (await r.call("send_sms", phone.code, to=bad, body="hi"))["error"]
        assert phone.calls == []
        for good in ("+1 (555) 010-0123", "555.010.0123"):
            assert (await r.call("place_call", phone.code, number=good))["ok"]
        await r.call("place_call", phone.code, name="863-555-0142")  # a dictated number in the wrong field
        assert phone.calls[-1]["args"] == {"number": "863-555-0142"}
        assert (await r.call("send_sms", phone.code, to="Dr. Smith Jr.", body="hi"))["ok"]


async def test_pairing_works_once(rig):
    async with rig() as r:
        code = r.hub.store.create_pairing("Pixel", ["show_map"], 60)
        paired = await asyncio.to_thread(FakePhone.pair, r.phone_url, f" {code.lower()} ")
        assert paired["name"] == "Pixel"
        async with r.phone(paired["token"]) as phone:
            assert phone.ready["device_id"] == paired["device_id"]
        with pytest.raises(urllib.error.HTTPError) as e:
            await asyncio.to_thread(FakePhone.pair, r.phone_url, code)
        assert e.value.code == 403


async def test_pairing_attempts_are_limited(rig):
    async with rig() as r, httpx.AsyncClient() as http:
        async def attempt(content):
            return (await http.post(f"{r.phone_url}/pair", content=content)).status_code
        assert await attempt("[]") == 400
        assert await attempt("x" * 5000) == 413
        assert [await attempt('{"code":"nope"}') for _ in range(9)] == [403] * 8 + [429]


async def test_ports_are_separate_and_locked(rig):
    async with rig() as r, httpx.AsyncClient() as http:
        assert (await http.post(f"{r.phone_url}/mcp", headers={"Authorization": f"Bearer {KEY}"})).status_code == 404
        assert (await http.post(f"{r.mcp_url}/pair")).status_code == 401
        assert (await http.post(f"{r.mcp_url}/mcp")).status_code == 401
        assert (await http.post(f"{r.mcp_url}/mcp", headers={"Authorization": "Bearer no"})).status_code == 401
        assert (await http.post(f"{r.mcp_url}/mcp", headers={"Authorization": f"Bearer {KEY}", "Host": "evil.example"},
                                json={})).status_code == 421
        for url in (r.mcp_url, r.phone_url):
            assert (await http.get(f"{url}/health")).status_code == 200


@pytest.mark.parametrize("message", ["not json", "[]", "[" * 50_000, '{"type":"tool.result","id":"x","result":{}}',
                                     '{"type":"conversation.start","code":"DROP TABLE"}', "x" * 70_000])
async def test_bad_messages_close_only_that_phone(rig, message):
    async with rig() as r, r.phone() as good, r.phone() as bad:
        await bad.ws.send(message)
        async with asyncio.timeout(3):
            await asyncio.gather(bad.task, return_exceptions=True)
        assert bad.ws.close_code in (1008, 1009)
        assert (await r.call("show_map", good.code, query="x"))["ok"]


async def test_audit_and_logs_hold_no_personal_content(rig, caplog, tmp_path):
    caplog.set_level("INFO")
    async with rig() as r:
        token = r.paired()
        async with r.phone(token, lambda *_: {"ok": False, "error": "no contact match for 'Zaprzalka'"}) as phone:
            await r.call("send_sms", phone.code, to="Zaprzalka", body="secret plans")
        assert [a["outcome"] for a in r.hub.store.recent_audit()] == ["phone_error"]
        stored = b"".join(p.read_bytes() for p in tmp_path.glob("test.db*"))
        for private in ("Zaprzalka", "secret plans", token, KEY):
            assert private.encode() not in stored
            assert private not in caplog.text


async def test_state_survives_a_restart(rig):
    async with rig() as r:
        token = r.paired()
        async with r.phone(token) as phone:
            older = phone.code
    async with rig() as r, r.phone(token) as phone:
        assert (await r.call("show_map", older, query="x"))["ok"]


async def test_shutdown_does_not_wait_for_dropped_phones(rig):
    async with asyncio.timeout(3):
        async with rig(drop_grace=30) as r:
            async with r.phone():
                pass
            await until(lambda: not r.hub.connections)
