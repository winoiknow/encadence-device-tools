import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))
import server
from copy_test import calls_for, judge

KEY = "k" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture(scope="module")
def client():
    # base_url sets the Host header, which the server checks.
    with TestClient(server.build_app(KEY, ["localhost"]), base_url="http://localhost:8770") as c:
        yield c


def rpc(client, method, params, headers=AUTH):
    return client.post("/mcp", headers={**headers, "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def show_map(client, code):
    r = rpc(client, "tools/call", {"name": "show_map", "arguments": {"session_code": code, "query": "park"}})
    assert r.status_code == 200, r.text
    return r.json()["result"]["structuredContent"]


def new_code(client, outcome="opened"):
    return client.post(f"/sessions?outcome={outcome}", headers=AUTH).json()["session_code"]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": KEY}])
def test_key_required_everywhere_but_health(client, headers):
    assert rpc(client, "tools/list", {}, headers).status_code == 401
    assert client.post("/sessions", headers=headers).status_code == 401
    assert client.get("/calls", headers=headers).status_code == 401
    assert client.get("/health", headers=headers).status_code == 200


def test_other_host_names_refused(client):
    assert rpc(client, "tools/list", {}, {**AUTH, "Host": "evil.example"}).status_code == 421


def test_tool_lists_required_session_code(client):
    tool, = rpc(client, "tools/list", {}).json()["result"]["tools"]
    assert tool["name"] == "show_map"
    assert "session_code" in tool["inputSchema"]["required"]


def test_outcomes_reach_the_caller(client):
    assert show_map(client, new_code(client)) == {"ok": True, "status": "opened"}
    assert show_map(client, new_code(client, "cancelled")) == {"ok": False, "error": "cancelled by user"}


def test_wrong_code_never_falls_back_to_the_only_live_session(client):
    code = new_code(client)
    for bad in ("", code[:-1], code.upper(), "amber-fox-0000"):
        assert show_map(client, bad)["ok"] is False
    assert client.get("/calls", headers=AUTH).json()[-1]["accepted"] is False


def test_codes_expire():
    now = [0.0]
    s = server.Sessions(clock=lambda: now[0])
    code = s.create(ttl=10)
    assert s.find(code)
    now[0] = 10
    assert s.find(code) is None


def test_short_key_refused():
    with pytest.raises(SystemExit):
        server.build_app("short", ["localhost"])


def test_judge():
    right, wrong = {"session_code": "a"}, {"session_code": "b"}
    assert judge("a", []) == "NO CALL"
    assert judge("a", [right]) == "ok"
    assert judge("a", [wrong, right]) == "WRONG CODE"


def test_calls_matched_to_their_try():
    calls = [{"query": "1001 Main Street"}, {"query": "11001 Main Street"}]
    assert calls_for(1001, calls) == calls[:1]
