"""What must survive a restart: phones, pairing codes, session codes, the admin password and the audit log.

Tokens and pairing codes are stored only as SHA-256 hashes. Both are long and random, so a fast hash
is enough. The admin password is chosen by a person, so it gets a slow one. The admin commands open the same file from another process, hence WAL mode.
"""

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, tools TEXT NOT NULL,
  created REAL NOT NULL, last_seen REAL, revoked REAL,
  cert_fingerprint TEXT,  -- for mTLS (Phase 6)
  model TEXT, app_version TEXT  -- as the phone reports them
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
CREATE TABLE IF NOT EXISTS people (  -- who has signed in with single sign-on
  issuer TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL, email TEXT, last_sign_in REAL NOT NULL,
  PRIMARY KEY (issuer, subject)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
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
    model: str | None = None
    app_version: str | None = None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _slow_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024).hex()


def _tidy(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


class Store:
    def __init__(self, path: str, clock=time.time):
        self.clock = clock
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        have = {r["name"] for r in self._db.execute("PRAGMA table_info(devices)")}
        for column in ("model", "app_version"):  # databases from before these existed
            if column not in have:
                self._db.execute(f"ALTER TABLE devices ADD COLUMN {column} TEXT")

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

    @staticmethod
    def pairing_id(code: str) -> str:
        """Names a pairing code without giving it away."""
        return _hash(_tidy(code))[:16]

    def pairings(self) -> list[dict]:
        """Codes still waiting to be used."""
        return [{"id": r["code_hash"][:16], "name": r["name"], "expires": r["expires"]} for r in self._db.execute(
            "SELECT * FROM pairings WHERE expires>? ORDER BY expires", (self.clock(),))]

    def cancel_pairing(self, pairing_id: str) -> bool:
        return self._db.execute("DELETE FROM pairings WHERE substr(code_hash,1,16)=? AND expires>?",
                                (pairing_id, self.clock())).rowcount == 1

    # Phones

    @staticmethod
    def _device(row) -> Device | None:
        return row and Device(row["id"], row["name"], tuple(json.loads(row["tools"])), row["last_seen"],
                             row["model"], row["app_version"])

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

    def describe(self, device_id: str, model: str | None, app_version: str | None):
        self._db.execute("UPDATE devices SET model=?, app_version=? WHERE id=?", (model, app_version, device_id))

    def set_tools(self, device_id: str, tools) -> bool:
        return self._db.execute("UPDATE devices SET tools=? WHERE id=? AND revoked IS NULL",
                                (json.dumps(list(tools)), device_id)).rowcount == 1

    def update(self, device_id: str, name: str, tools) -> bool:
        return self._db.execute("UPDATE devices SET name=?, tools=? WHERE id=? AND revoked IS NULL",
                                (name, json.dumps(list(tools)), device_id)).rowcount == 1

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

    def recent_audit(self, limit: int = 50, device_id: str | None = None, before: float | None = None) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT a.*, d.name FROM audit a LEFT JOIN devices d ON d.id=a.device_id "
            "WHERE (?1 IS NULL OR a.device_id=?1) AND (?2 IS NULL OR a.at<?2) ORDER BY a.at DESC LIMIT ?3",
            (device_id, before, limit))]

    # Admins

    def signed_in(self, person):
        self._db.execute("INSERT OR REPLACE INTO people VALUES (?,?,?,?,?)",
                         (person.issuer, person.subject, person.name, person.email, self.clock()))

    def set_admin_password(self, password: str):
        salt = secrets.token_bytes(16)
        self._db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_password', ?)",
                         (f"{salt.hex()}:{_slow_hash(password, salt)}",))

    def admin_password_hash(self) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key='admin_password'").fetchone()
        return row and row[0]

    @staticmethod
    def password_matches(password: str, stored: str) -> bool:
        salt, expected = stored.split(":")
        return hmac.compare_digest(_slow_hash(password, bytes.fromhex(salt)), expected)

    def prune(self, audit_lifetime: float):
        now = self.clock()
        self._db.execute("DELETE FROM audit WHERE at<=?", (now - audit_lifetime,))
        self._db.execute("DELETE FROM pairings WHERE expires<=?", (now,))
