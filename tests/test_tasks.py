import asyncio
import contextlib
import json

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from device_tools.fake_phone import answer
from device_tools.tasks import _hide_codes, _stuck, parse

from conftest import KEY

pytestmark = pytest.mark.anyio

GOAL = {"app": "Contacts", "goal": "Create a contact named Mary Poole"}
TAP = {"action_type": "click", "coordinate": [900, 900]}
DONE = {"action_type": "status", "goal_status": "complete"}


def says(action, summary="Next step."):
    return f"<think></think><summary>{summary}</summary><tool_call>{json.dumps(action)}</tool_call>"


class Model:
    """Stands in for the small model: gives [answers] one by one, the last one for ever."""

    def __init__(self, answers, delay=0.0, status=200):
        self.answers, self.delay, self.status, self.asked, self.keys = list(answers), delay, status, [], []

    async def chat(self, request):
        self.keys.append(request.headers.get("authorization"))
        self.asked.append(await request.json())
        await asyncio.sleep(self.delay)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return JSONResponse({"choices": [{"message": {"content": a if isinstance(a, str) else says(a)}}]}, self.status)

    def history(self, n=-1):
        return self.asked[n]["messages"][1]["content"][0]["text"]


@pytest.fixture
def helped(rig):
    @contextlib.asynccontextmanager
    async def start(*answers, respond=answer, delay=0.0, status=200, **settings):
        model = Model(answers, delay, status)
        server = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/v1/chat/completions", model.chat, methods=["POST"])]),
                                               host="127.0.0.1", port=0, log_config=None))
        server.capture_signals = contextlib.nullcontext
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        try:
            async with rig(**{"gui_model_url": url, "gui_model_key": "secret", "task_pause": 0, **settings}) as r, r.phone(respond=respond) as phone:
                yield r, phone, model
        finally:
            server.should_exit = True
            await task
    return start


def steps(phone):
    return [c["args"] for c in phone.calls if c["tool"] == "control_screen" and c["args"]["action"] != "look"]


async def tools_of(r):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {KEY}", "Accept": "application/json, text/event-stream"}) as http:
        listed = await http.post(f"{r.mcp_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {t["name"] for t in listed.json()["result"]["tools"]}


async def test_without_a_model_the_tools_are_not_there(rig, helped):
    async with rig() as r:
        assert not {"do_phone_task", "wait_for_phone_task"} & await tools_of(r)
    async with helped(DONE) as (r, _, _):
        assert {"do_phone_task", "wait_for_phone_task"} <= await tools_of(r)


async def test_a_task_from_start_to_end(helped):
    async with helped(TAP, {"action_type": "input_text", "text": "Mary Poole"}, {"action_type": "scroll", "direction": "down"}, DONE) as (r, phone, model):
        result = await r.call("do_phone_task", phone.code, **GOAL)
        assert result["ok"] and result["done"] and result["on_screen"] == ["Search", "New contact"]
        assert "picture" not in json.dumps(result)
        assert phone.calls[0]["tool"] == "open_app" and phone.calls[0]["args"] == {"name": "Contacts"}
        assert [{k: v for k, v in s.items() if k != "task"} for s in steps(phone)] == [
            {"action": "tap", "x": 900, "y": 900}, {"action": "type", "text": "Mary Poole"}, {"action": "scroll", "direction": "down"}]
        assert len({c["args"]["task"] for c in phone.calls[1:]}) == 1
        assert set(model.keys) == {"Bearer secret"}
        assert model.history().startswith("Task:\nCreate a contact named Mary Poole") and "3. Next step." in model.history()
        assert model.asked[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,/9j")


async def test_an_answer_comes_back_but_no_sign_in_code(helped):
    async with helped({"action_type": "answer", "text": "40 minutes"}) as (r, phone, _):
        assert (await r.call("do_phone_task", phone.code, **GOAL))["answer"] == "40 minutes"
    async with helped({"action_type": "answer", "text": "Your code is 481516"}) as (r, phone, _):
        assert "481516" not in json.dumps(await r.call("do_phone_task", phone.code, **GOAL))


async def test_a_long_task_is_waited_for_again(helped):
    async with helped(TAP, DONE, delay=0.4, task_answer_within=0.3) as (r, phone, _):
        result = await r.call("do_phone_task", phone.code, **GOAL)
        assert result["done"] is False
        assert "still running" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
        while result.get("done") is False:
            result = await r.call("wait_for_phone_task", phone.code)
        assert result["ok"] and result["done"]
        assert not (await r.call("wait_for_phone_task", phone.code))["ok"]


async def test_it_stops_when_nobody_waits(helped):
    async with helped({"action_type": "wait"}, delay=0.1, task_answer_within=0.2, task_abandoned_after=0.2) as (r, phone, model):
        await r.call("do_phone_task", phone.code, **GOAL)
        await asyncio.sleep(0.6)
        before = len(model.asked)
        await asyncio.sleep(0.4)
        assert len(model.asked) == before
        assert not (await r.call("wait_for_phone_task", phone.code))["ok"]


async def test_another_conversation_cannot_see_it(helped):
    async with helped(TAP, DONE, delay=0.3, task_answer_within=0.1) as (r, phone, _), r.phone() as other:
        await r.call("do_phone_task", phone.code, **GOAL)
        assert "no task" in (await r.call("wait_for_phone_task", other.code))["error"]


async def test_the_same_step_again_and_again_is_stopped(helped):
    async with helped(TAP) as (r, phone, _):
        assert "stuck" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
        assert len(steps(phone)) == 3


async def test_it_never_goes_on_for_ever(helped):
    many = [{"action_type": "click", "coordinate": [n * 50, n * 50]} for n in range(1, 30)]
    async with helped(*many) as (r, phone, _):
        assert "20 steps" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
        assert len(steps(phone)) == 20
    async with helped({"action_type": "wait"}, task_limit=0) as (r, phone, _):
        assert "too long" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]


@pytest.mark.parametrize("refusal", [
    {"ok": False, "stop": True, "error": "the user didn't agree"},
    {"ok": False, "needs_spoken_yes": True, "message": "Running late", "button": "Send message", "error": "It was NOT sent."}])
async def test_what_needs_the_user_ends_it(helped, refusal):
    def respond(tool, args):
        return refusal if args.get("action") == "tap" else answer(tool, args)
    async with helped(TAP, {"action_type": "click", "coordinate": [1, 1]}, respond=respond) as (r, phone, _):
        result = await r.call("do_phone_task", phone.code, **GOAL)
        assert not result["ok"] and len(steps(phone)) == 1
        assert ("on_screen" in result) is ("message" not in refusal)
        if "message" in refusal:
            assert result["needs_spoken_yes"] and result["message"] == "Running late" and 'target "Send message"' in result["error"]


async def test_the_model_hears_what_did_not_work(helped):
    def respond(tool, args):
        return {"ok": False, "error": "that place isn't in Contacts"} if args.get("action") == "tap" else answer(tool, args)
    async with helped(TAP, {"action_type": "navigate_home"}, {"action_type": "drag"}, DONE, respond=respond) as (r, phone, model):
        assert (await r.call("do_phone_task", phone.code, **GOAL))["ok"]
        assert "that place isn't in Contacts" in model.history() and "stay in this app" in model.history()
        assert [s["action"] for s in steps(phone)] == ["tap"]


async def test_leaving_the_app_is_repaired_once(helped):
    looks = iter([False, True, False])

    def respond(tool, args):
        if args.get("action") == "look" and not next(looks):
            return {"ok": False, "error": "the user hasn't allowed you to control Launcher"}
        return answer(tool, args)
    async with helped(TAP, respond=respond) as (r, phone, _):
        assert "Launcher" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
        assert [c["tool"] for c in phone.calls].count("open_app") == 2


async def test_without_an_answer_it_says_so(helped):
    async with helped("nonsense") as (r, phone, model):
        assert "no usable answer" in (await r.call("do_phone_task", phone.code, **GOAL))["error"] and len(model.asked) == 2
    async with helped(DONE, status=500) as (r, phone, _):
        assert "control_screen" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
    async with helped(DONE, gui_model_url="http://127.0.0.1:9") as (r, phone, _):
        assert "doesn't answer" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
    async with helped(DONE, respond=lambda t, a: {"ok": True}) as (r, phone, _):
        assert "no picture" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]


async def test_a_phone_that_may_not_be_controlled_stays_that_way(helped):
    async with helped(DONE) as (r, _, model), r.phone(token=r.paired(tools=("open_app",))) as phone:
        assert "isn't allowed" in (await r.call("do_phone_task", phone.code, **GOAL))["error"]
        assert [c["tool"] for c in phone.calls] == ["open_app", "open_app"] and model.asked == []


async def test_a_real_picture_fits(helped):
    def respond(tool, args):
        return {"ok": True, "picture": "A" * 900_000} if args.get("action") == "look" else answer(tool, args)
    async with helped(DONE, respond=respond) as (r, phone, _):
        assert (await r.call("do_phone_task", phone.code, **GOAL))["ok"]


def test_reading_the_answers():
    assert parse(says({"action_type": "click", "coordinate": [1200, -3]}))[1]["coordinate"] == [1000, 0]
    assert parse("<think>x</think>" + says(DONE, " All\n set. ")) == ("All set.", DONE)
    for bad in ("", "<tool_call>{</tool_call>", "<tool_call>[]</tool_call>", says({}), says({"action_type": "click"}), says({"action_type": 5}),
                says({"action_type": "click", "coordinate": [1]}), says({"action_type": "click", "coordinate": ["a", 1]}),
                says({"action_type": "scroll"}), says({"action_type": "input_text", "text": " "})):
        assert parse(bad) is None, bad


def test_codes_and_loops():
    assert _hide_codes("5550177") == "5550177" and _hide_codes("It bakes for 40 minutes") == "It bakes for 40 minutes"
    assert "hidden" in _hide_codes("481 516") and "hidden" in _hide_codes("Log in with 4815")
    a, b, down = ("click", None, None, (1, 1)), ("navigate_back", None, None, None), ("scroll", None, "down", None)
    assert not _stuck([a, a, a]) and _stuck([a, a, a, a]) and not _stuck([down] * 8) and _stuck([down] * 9)
    assert _stuck([a, b] * 4) and not _stuck([a, b] * 3) and not _stuck([a, a, b, a])
