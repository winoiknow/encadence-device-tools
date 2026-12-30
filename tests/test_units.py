import sqlite3

import pytest

from device_tools.__main__ import tool_list
from device_tools.config import Settings
from device_tools.limits import RateLimiter
from device_tools.store import Store


def test_expiry(tmp_path):
    now = [1000.0]
    s = Store(str(tmp_path / "a.db"), clock=lambda: now[0])
    late, code = s.create_pairing("late", [], 60), s.create_pairing("Phone", ["navigate"], 60)
    device, _ = s.redeem_pairing(code)
    assert device.tools == ("navigate",)
    assert s.register_code("a-b-1", device.id, 100)
    now[0] += 60
    assert s.redeem_pairing(late) is None
    assert s.device_for_code("a-b-1", 100) == device
    now[0] += 40
    assert s.device_for_code("a-b-1", 100) is None
    s.audit("1", device.id, "navigate", "ok", 5)
    now[0] += 10
    s.prune(10)
    assert s.recent_audit() == []


def test_rate_limit_window_slides():
    now = [0.0]
    limit = RateLimiter(clock=lambda: now[0])
    assert [limit.allow("a", 2) for _ in range(3)] == [True, True, False]
    assert limit.allow("b", 2)
    now[0] = 60
    assert limit.allow("a", 2)


def test_unsafe_settings_refused():
    with pytest.raises(SystemExit):
        Settings(mcp_key="short")
    with pytest.raises(SystemExit):
        Settings(mcp_key="k" * 40, mtls="required")


def test_tool_list():
    assert tool_list("navigate, show_map") == ["navigate", "show_map"]
    assert tool_list("none") == []
    with pytest.raises(Exception, match="bogus"):
        tool_list("bogus")


def test_a_database_from_an_older_version_still_works(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, "
               "tools TEXT NOT NULL, created REAL NOT NULL, last_seen REAL, revoked REAL, cert_fingerprint TEXT)")
    db.execute("INSERT INTO devices VALUES ('a', 'Phone', 'h', '[]', 1, NULL, NULL, NULL)")
    db.execute("CREATE TABLE audit (at REAL NOT NULL, call_id TEXT NOT NULL, device_id TEXT, tool TEXT NOT NULL, "
               "outcome TEXT NOT NULL, ms INTEGER NOT NULL)")
    db.execute("INSERT INTO audit VALUES (1, '0', 'a', 'show_map', 'ok', 5)")
    db.commit(), db.close()
    s = Store(path)
    assert s.device("a").model is None
    s.describe("a", "Pixel", "1.0")
    s.close()
    s = Store(path)
    assert s.device("a").model == "Pixel"
    s.audit("1", "a", "navigate", "ok", 5, s.add_assistant("Skylar", ["a"])[0].id)
    assert [(a["outcome"], a["assistant_name"]) for a in s.recent_audit()] == [("ok", "Skylar"), ("ok", None)]
