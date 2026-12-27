"""What must survive a restart: phones, pairing codes, session codes and the audit log.

Tokens and pairing codes are stored only as SHA-256 hashes. Both are long and random, so a fast hash
is enough. The admin commands open the same file from another process, hence WAL mode.
"""

import hashlib
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, tools TEXT NOT NULL,
  created REAL NOT NULL, last_seen REAL, revoked REAL,
  cert_fingerprint TEXT  -- for mTLS (Phase 6)
);
CREATE TABLE IF NOT EXISTS pairings (
  code_hash TEXT PRIMARY KEY, name TEXT NOT NULL, tools TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_codes (
  code TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id), created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  at REAL NOT NULL, call_id TEXT NOT NULL, device_id TEXT, tool TEXT NOT NULL, outcome TEXT NOT NULL, ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_at ON audit(at);
"""

# No 0/O, 1/I/L or U, so codes are easy to read out and type.
PAIRING_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    tools: tuple[str, ...]
    last_seen: float | None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _tidy(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


class Store:
    def __init__(self, path: str, clock=time.time):
        self.clock = clock
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self):
        self._db.close()

    # Pairing

    def create_pairing(self, name: str, tools, lifetime: float) -> str:
        code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(12))
        self._db.execute("INSERT INTO pairings VALUES (?,?,?,?)",
                         (_hash(code), name, json.dumps(list(tools)), self.clock() + lifetime))
        return "-".join(code[i:i + 4] for i in range(0, 12, 4))

    def redeem_pairing(self, code: str) -> tuple[Device, str] | None:
        """Use up a pairing code; returns the new phone and its token, which can't be read again."""
        row = self._db.execute("DELETE FROM pairings WHERE code_hash=? RETURNING *", (_hash(_tidy(code)),)).fetchone()
        if row is None or row["expires"] <= self.clock():
            return None
        device_id, token = secrets.token_hex(8), secrets.token_urlsafe(32)
        self._db.execute("INSERT INTO devices (id,name,token_hash,tools,created) VALUES (?,?,?,?,?)",
                         (device_id, row["name"], _hash(token), row["tools"], self.clock()))
        return self.device(device_id), token

    # Phones

    @staticmethod
    def _device(row) -> Device | None:
        return row and Device(row["id"], row["name"], tuple(json.loads(row["tools"])), row["last_seen"])

    def device(self, device_id: str) -> Device | None:
        return self._device(self._db.execute(
            "SELECT * FROM devices WHERE id=? AND revoked IS NULL", (device_id,)).fetchone())

    def device_for_token(self, token: str) -> Device | None:
        return self._device(self._db.execute(
            "SELECT * FROM devices WHERE token_hash=? AND revoked IS NULL", (_hash(token),)).fetchone())

    def devices(self) -> list[Device]:
        return [self._device(r) for r in self._db.execute(
            "SELECT * FROM devices WHERE revoked IS NULL ORDER BY created")]

    def seen(self, device_id: str):
        self._db.execute("UPDATE devices SET last_seen=? WHERE id=?", (self.clock(), device_id))

    def set_tools(self, device_id: str, tools) -> bool:
        return self._db.execute("UPDATE devices SET tools=? WHERE id=? AND revoked IS NULL",
                                (json.dumps(list(tools)), device_id)).rowcount == 1

    def revoke(self, device_id: str) -> bool:
        return self._db.execute("UPDATE devices SET revoked=? WHERE id=? AND revoked IS NULL",
                                (self.clock(), device_id)).rowcount == 1

    # Session codes

    def register_code(self, code: str, device_id: str, lifetime: float) -> bool:
        """False if another phone holds this code. A phone may register its own code again."""
        now = self.clock()
        self._db.execute("DELETE FROM session_codes WHERE created<=?", (now - lifetime,))
        self._db.execute("INSERT OR IGNORE INTO session_codes VALUES (?,?,?)", (code, device_id, now))
        return self._db.execute("SELECT device_id FROM session_codes WHERE code=?", (code,)).fetchone()[0] == device_id

    def device_for_code(self, code: str, lifetime: float) -> Device | None:
        row = self._db.execute("SELECT device_id FROM session_codes WHERE code=? AND created>?",
                               (code, self.clock() - lifetime)).fetchone()
        return self.device(row[0]) if row else None

    # Audit log: what happened, never names, numbers, messages or places

    def audit(self, call_id: str, device_id: str | None, tool: str, outcome: str, ms: int):
        self._db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?)", (self.clock(), call_id, device_id, tool, outcome, ms))

    def recent_audit(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT a.*, d.name FROM audit a LEFT JOIN devices d ON d.id=a.device_id ORDER BY a.at DESC LIMIT ?", (limit,))]

    def prune(self, audit_lifetime: float):
        now = self.clock()
        self._db.execute("DELETE FROM audit WHERE at<=?", (now - audit_lifetime,))
        self._db.execute("DELETE FROM pairings WHERE expires<=?", (now,))
