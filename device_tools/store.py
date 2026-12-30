"""What must survive a restart: phones, people, assistants, pairing codes, session codes, the admin password and the audit log.

Tokens, assistants' keys and pairing codes are stored only as SHA-256 hashes. All are long and random, so a fast hash
is enough. The admin password is chosen by a person, so it gets a slow one. The admin commands open the same file from another process, hence WAL mode.
"""

import contextlib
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
  cert_fingerprint TEXT, cert_expires REAL,            -- the certificate the phone uses
  cert_serial TEXT, cert_revoked REAL,                 -- known from its first use; when we heard that the CA revoked it
  next_cert_fingerprint TEXT, next_cert_expires REAL,  -- issued, but not used yet: the phone may never have got it
  model TEXT, app_version TEXT,  -- as the phone reports them
  owner TEXT, owner_since REAL,  -- a person's ID, or NULL if only admins manage it
  revision INTEGER NOT NULL DEFAULT 1  -- goes up with each change to its name, tools or owner
);
CREATE TABLE IF NOT EXISTS pairings (
  code_hash TEXT PRIMARY KEY, name TEXT NOT NULL, tools TEXT NOT NULL, expires REAL NOT NULL, owner TEXT
);
CREATE TABLE IF NOT EXISTS session_codes (
  code TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id), created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  at REAL NOT NULL, call_id TEXT NOT NULL, device_id TEXT, tool TEXT NOT NULL, outcome TEXT NOT NULL, ms INTEGER NOT NULL,
  assistant TEXT  -- assistants.id, or NULL for the shared key
);
CREATE TABLE IF NOT EXISTS people (  -- who has signed in with single sign-on
  issuer TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL, email TEXT, last_sign_in REAL NOT NULL,
  id TEXT, role TEXT NOT NULL DEFAULT 'pending',  -- the role an admin gave them here
  in_admin_group INTEGER NOT NULL DEFAULT 0,      -- at their last sign-in; makes them an admin whatever the role
  PRIMARY KEY (issuer, subject)
);
CREATE TABLE IF NOT EXISTS assistants (  -- MCP clients with their own key, such as one Hermes profile each
  id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, last_used REAL, revoked REAL,
  revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS assistant_phones (  -- which phones each may use
  assistant TEXT NOT NULL REFERENCES assistants(id), device_id TEXT NOT NULL REFERENCES devices(id),
  PRIMARY KEY (assistant, device_id)
);
-- People whose phones are stopped. They need not be in people: the enCadence console has its own.
CREATE TABLE IF NOT EXISTS blocked (person TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_at ON audit(at);
"""

# Columns that older databases lack.
ADDED = {
    "devices": {"model": "TEXT", "app_version": "TEXT", "owner": "TEXT", "owner_since": "REAL",
                "cert_fingerprint": "TEXT", "cert_expires": "REAL", "next_cert_fingerprint": "TEXT", "next_cert_expires": "REAL",
                "cert_serial": "TEXT", "cert_revoked": "REAL", "revision": "INTEGER NOT NULL DEFAULT 1"},
    "assistants": {"revision": "INTEGER NOT NULL DEFAULT 1"},
    "pairings": {"owner": "TEXT"},
    "audit": {"assistant": "TEXT"},
    # Before roles, only members of the admin group could sign in.
    "people": {"id": "TEXT", "role": "TEXT NOT NULL DEFAULT 'pending'", "in_admin_group": "INTEGER NOT NULL DEFAULT 1"},
}

PENDING, USER, ADMIN, BLOCKED = "pending", "user", "admin", "blocked"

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
    owner: str | None = None
    cert_fingerprint: str | None = None
    cert_expires: float | None = None
    cert_serial: str | None = None
    cert_revoked: float | None = None
    revision: int = 1
    blocked: bool = False  # because its owner is


@dataclass(frozen=True)
class Assistant:
    id: str
    name: str
    phones: frozenset[str]  # devices.id
    last_used: float | None
    revision: int = 1


@dataclass(frozen=True)
class Account:
    """Someone who has signed in with single sign-on."""
    id: str
    name: str
    email: str | None
    given_role: str
    in_admin_group: bool
    last_sign_in: float
    blocked: bool = False
    issuer: str = ""
    subject: str = ""  # the provider's permanent ID for this person

    @property
    def role(self) -> str:
        return BLOCKED if self.blocked else ADMIN if self.in_admin_group else self.given_role

    @property
    def approved(self) -> bool:
        return self.role in (USER, ADMIN)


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
        for table, columns in ADDED.items():
            have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns.items():
                if column not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self._db.execute("UPDATE people SET id=lower(hex(randomblob(8))) WHERE id IS NULL")
        self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS people_id ON people(id)")
        self._db.execute("INSERT OR IGNORE INTO blocked SELECT id FROM people WHERE role=?", (BLOCKED,))

    def close(self):
        self._db.close()

    # Pairing

    def create_pairing(self, name: str, tools, lifetime: float, owner: str | None = None) -> str:
        code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(12))
        self._db.execute("INSERT INTO pairings (code_hash,name,tools,expires,owner) VALUES (?,?,?,?,?)",
                         (_hash(code), name, json.dumps(list(tools)), self.clock() + lifetime, owner))
        return "-".join(code[i:i + 4] for i in range(0, 12, 4))

    def redeem_pairing(self, code: str) -> tuple[Device, str] | None:
        """Use up a pairing code; returns the new phone and its token, which can't be read again."""
        row = self._db.execute("DELETE FROM pairings WHERE code_hash=? RETURNING *", (_hash(_tidy(code)),)).fetchone()
        if row is None or row["expires"] <= self.clock():
            return None
        device_id, token = secrets.token_hex(8), secrets.token_urlsafe(32)
        now = self.clock()
        self._db.execute(
            "INSERT INTO devices (id,name,token_hash,tools,created,owner,owner_since) VALUES (?,?,?,?,?,?,?)",
            (device_id, row["name"], _hash(token), row["tools"], now, row["owner"], now))
        return self.device(device_id), token

    @staticmethod
    def pairing_id(code: str) -> str:
        """Names a pairing code without giving it away."""
        return _hash(_tidy(code))[:16]

    def pairings(self) -> list[dict]:
        """Codes still waiting to be used."""
        return [{"id": r["code_hash"][:16], "name": r["name"], "tools": json.loads(r["tools"]), "expires": r["expires"], "owner": r["owner"]} for r in self._db.execute(
            "SELECT * FROM pairings WHERE expires>? ORDER BY expires", (self.clock(),))]

    def cancel_pairing(self, pairing_id: str) -> bool:
        return self._db.execute("DELETE FROM pairings WHERE substr(code_hash,1,16)=? AND expires>?",
                                (pairing_id, self.clock())).rowcount == 1

    # Phones

    _DEVICES = "SELECT *, owner IN (SELECT person FROM blocked) AS blocked FROM devices WHERE revoked IS NULL"

    @staticmethod
    def _device(row) -> Device | None:
        return row and Device(row["id"], row["name"], tuple(json.loads(row["tools"])), row["last_seen"],
                             row["model"], row["app_version"], row["owner"],
                             row["cert_fingerprint"], row["cert_expires"], row["cert_serial"], row["cert_revoked"],
                             row["revision"], bool(row["blocked"]))

    def device(self, device_id: str) -> Device | None:
        return self._device(self._db.execute(self._DEVICES + " AND id=?", (device_id,)).fetchone())

    def device_for_token(self, token: str) -> Device | None:
        return self._device(self._db.execute(self._DEVICES + " AND token_hash=?", (_hash(token),)).fetchone())

    def devices(self) -> list[Device]:
        return [self._device(r) for r in self._db.execute(self._DEVICES + " ORDER BY created")]

    def seen(self, device_id: str):
        self._db.execute("UPDATE devices SET last_seen=? WHERE id=?", (self.clock(), device_id))

    def describe(self, device_id: str, model: str | None, app_version: str | None):
        self._db.execute("UPDATE devices SET model=?, app_version=? WHERE id=?", (model, app_version, device_id))

    def set_tools(self, device_id: str, tools) -> bool:
        return self._db.execute("UPDATE devices SET tools=?, revision=revision+1 WHERE id=? AND revoked IS NULL",
                                (json.dumps(list(tools)), device_id)).rowcount == 1

    def update(self, device_id: str, name: str, tools, owner: str | None, revision: int | None = None) -> bool:
        """False if it's gone, or no longer at that revision. A new owner sees only what happens from now on, not the
        last owner's activity."""
        return self._db.execute(
            "UPDATE devices SET name=?1, tools=?2, owner=?3, owner_since=CASE WHEN owner IS ?3 THEN owner_since ELSE ?4 END, "
            "revision=revision+1 WHERE id=?5 AND revoked IS NULL AND (?6 IS NULL OR revision=?6)",
            (name, json.dumps(list(tools)), owner, self.clock(), device_id, revision)).rowcount == 1

    def revoke(self, device_id: str) -> bool:
        return self._db.execute("UPDATE devices SET revoked=? WHERE id=? AND revoked IS NULL",
                                (self.clock(), device_id)).rowcount == 1

    # Phone certificates

    def offer_certificate(self, device_id: str, fingerprint: str, expires: float) -> bool:
        """A new certificate counts from its first use. Until then the old one works too."""
        return self._db.execute("UPDATE devices SET next_cert_fingerprint=?, next_cert_expires=? WHERE id=? AND revoked IS NULL",
                                (fingerprint, expires, device_id)).rowcount == 1

    def use_certificate(self, device_id: str, fingerprint: str, serial: str) -> bool:
        """Whether this is the phone's certificate, and not revoked. The first use of a new one retires the old one."""
        self._db.execute(
            "UPDATE devices SET cert_fingerprint=next_cert_fingerprint, cert_expires=next_cert_expires, "
            "next_cert_fingerprint=NULL, next_cert_expires=NULL WHERE id=? AND next_cert_fingerprint=? AND revoked IS NULL",
            (device_id, fingerprint))
        return self._db.execute(
            "UPDATE devices SET cert_serial=? WHERE id=? AND cert_fingerprint=? AND cert_revoked IS NULL AND revoked IS NULL",
            (serial, device_id, fingerprint)).rowcount == 1

    def revoke_certificates(self, serials: set[str]) -> list[Device]:
        """The CA revoked these. Returns the phones that lose their certificate now; they need a reset to get another."""
        hit = [d for d in self.devices() if d.cert_serial in serials and not d.cert_revoked]
        for d in hit:
            self._db.execute("UPDATE devices SET cert_revoked=?, next_cert_fingerprint=NULL, next_cert_expires=NULL "
                             "WHERE id=? AND cert_serial=?", (self.clock(), d.id, d.cert_serial))
        return hit

    def reset_certificate(self, device_id: str) -> bool:
        """Lets the phone in with its token once more, so it can get a new certificate."""
        return self._db.execute(
            "UPDATE devices SET cert_fingerprint=NULL, cert_expires=NULL, cert_serial=NULL, cert_revoked=NULL, "
            "next_cert_fingerprint=NULL, next_cert_expires=NULL "
            "WHERE id=? AND revoked IS NULL", (device_id,)).rowcount == 1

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

    # Assistants

    def add_assistant(self, name: str, phones) -> tuple[Assistant, str]:
        """Returns the new assistant and its key, which can't be read again."""
        assistant_id, key = secrets.token_hex(8), secrets.token_urlsafe(32)
        self._db.execute("INSERT INTO assistants (id,name,key_hash,created) VALUES (?,?,?,?)",
                         (assistant_id, name, _hash(key), self.clock()))
        with self._together():
            self._set_phones(assistant_id, phones)
        return self.assistant(assistant_id), key

    @contextlib.contextmanager
    def _together(self):
        """All of it or none."""
        self._db.execute("BEGIN IMMEDIATE")
        with self._db:
            yield

    def _set_phones(self, assistant_id: str, phones):
        self._db.execute("DELETE FROM assistant_phones WHERE assistant=?", (assistant_id,))
        self._db.executemany("INSERT INTO assistant_phones VALUES (?,?)", [(assistant_id, p) for p in set(phones)])

    def _assistants(self, where: str, *values) -> list[Assistant]:
        return [Assistant(r["id"], r["name"], frozenset(p[0] for p in self._db.execute(
                    "SELECT p.device_id FROM assistant_phones p JOIN devices d ON d.id=p.device_id "
                    "WHERE p.assistant=? AND d.revoked IS NULL", (r["id"],))), r["last_used"], r["revision"])
                for r in self._db.execute(f"SELECT * FROM assistants WHERE revoked IS NULL AND {where} "
                                          "ORDER BY name COLLATE NOCASE, id", values).fetchall()]

    def assistants(self) -> list[Assistant]:
        return self._assistants("1")

    def assistant(self, assistant_id: str) -> Assistant | None:
        return next(iter(self._assistants("id=?", assistant_id)), None)

    def assistant_for_key(self, key: str) -> Assistant | None:
        return next(iter(self._assistants("key_hash=?", _hash(key))), None)

    def assistant_seen(self, assistant: Assistant):
        """Precise to a minute, so that not every request writes to the disk."""
        if assistant.last_used is None or self.clock() - assistant.last_used >= 60:
            self._db.execute("UPDATE assistants SET last_used=? WHERE id=?", (self.clock(), assistant.id))

    def update_assistant(self, assistant_id: str, name: str, phones, revision: int | None = None) -> bool:
        """False if it's gone, or no longer at that revision."""
        with self._together():
            found = self._db.execute(
                "UPDATE assistants SET name=?1, revision=revision+1 WHERE id=?2 AND revoked IS NULL AND (?3 IS NULL OR revision=?3)",
                (name, assistant_id, revision)).rowcount == 1
            if found:
                self._set_phones(assistant_id, phones)
        return found

    def new_assistant_key(self, assistant_id: str) -> str:
        """The old key stops working at once."""
        key = secrets.token_urlsafe(32)
        self._db.execute("UPDATE assistants SET key_hash=?, last_used=NULL, revision=revision+1 WHERE id=?", (_hash(key), assistant_id))
        return key

    def remove_assistant(self, assistant_id: str) -> bool:
        return self._db.execute("UPDATE assistants SET revoked=? WHERE id=? AND revoked IS NULL",
                                (self.clock(), assistant_id)).rowcount == 1

    # Audit log: what happened, never names, numbers, messages or places

    def audit(self, call_id: str, device_id: str | None, tool: str, outcome: str, ms: int,
              assistant: str | None = None):
        self._db.execute("INSERT INTO audit (at,call_id,device_id,tool,outcome,ms,assistant) VALUES (?,?,?,?,?,?,?)",
                         (self.clock(), call_id, device_id, tool, outcome, ms, assistant))

    def recent_audit(self, limit: int = 50, device_id: str | None = None, before: float | None = None,
                     owner: str | None = None) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT a.*, d.name, s.name AS assistant_name FROM audit a LEFT JOIN devices d ON d.id=a.device_id "
            "LEFT JOIN assistants s ON s.id=a.assistant "
            "WHERE (?1 IS NULL OR a.device_id=?1) AND (?2 IS NULL OR a.at<?2) "
            "AND (?4 IS NULL OR (d.owner=?4 AND a.at>=d.owner_since)) ORDER BY a.at DESC LIMIT ?3",
            (device_id, before, limit, owner))]

    # People

    def signed_in(self, person) -> Account:
        """Record a sign-in. Newcomers are pending; a role given earlier is kept."""
        return self._account(self._db.execute(
            "INSERT INTO people (issuer,subject,name,email,last_sign_in,id,role,in_admin_group) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT (issuer,subject) DO UPDATE SET name=excluded.name, email=excluded.email, "
            "last_sign_in=excluded.last_sign_in, in_admin_group=excluded.in_admin_group RETURNING *",
            (person.issuer, person.subject, person.name, person.email, self.clock(), secrets.token_hex(8), PENDING,
             int(person.in_admin_group))).fetchone())

    def left_groups(self, person) -> str | None:
        """The provider no longer lets this person in; returns their ID if they had been here."""
        row = self._db.execute("UPDATE people SET in_admin_group=0 WHERE issuer=? AND subject=? RETURNING id",
                               (person.issuer, person.subject)).fetchone()
        return row and row[0]

    def _account(self, row) -> Account | None:
        return row and Account(row["id"], row["name"], row["email"], row["role"], bool(row["in_admin_group"]),
                               row["last_sign_in"], self.is_blocked(row["id"]), row["issuer"], row["subject"])

    def account(self, account_id: str) -> Account | None:
        return self._account(self._db.execute("SELECT * FROM people WHERE id=?", (account_id,)).fetchone())

    def accounts(self) -> list[Account]:
        return [self._account(r) for r in self._db.execute("SELECT * FROM people ORDER BY name COLLATE NOCASE, id")]

    def set_role(self, account_id: str, role: str):
        self._db.execute("UPDATE people SET role=? WHERE id=?", (role, account_id))
        self.block(account_id, role == BLOCKED)

    def is_blocked(self, person: str) -> bool:
        return self._db.execute("SELECT 1 FROM blocked WHERE person=?", (person,)).fetchone() is not None

    def block(self, person: str, blocked: bool):
        """Stops their phones until they're unblocked. Hub.drop_revoked() disconnects them."""
        with self._together():
            if blocked:
                self._db.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (person,))
                self._db.execute("DELETE FROM pairings WHERE owner=?", (person,))
            else:
                self._db.execute("DELETE FROM blocked WHERE person=?", (person,))
                # Blocked on the admin page: an admin there decides again whether they may sign in.
                self._db.execute("UPDATE people SET role=? WHERE id=? AND role=?", (PENDING, person, BLOCKED))

    def delete_person(self, person: str):
        """Removes their phones, their pairing codes and their account here."""
        with self._together():
            self._db.execute("UPDATE devices SET revoked=? WHERE owner=? AND revoked IS NULL", (self.clock(), person))
            self._db.execute("DELETE FROM pairings WHERE owner=?", (person,))
            self._db.execute("DELETE FROM people WHERE id=?", (person,))
            self._db.execute("DELETE FROM blocked WHERE person=?", (person,))

    def setting(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row and row[0]

    def set_setting(self, key: str, value: str):
        self._db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))

    # The admin password

    def set_admin_password(self, password: str):
        salt = secrets.token_bytes(16)
        self.set_setting("admin_password", f"{salt.hex()}:{_slow_hash(password, salt)}")

    def admin_password_hash(self) -> str | None:
        return self.setting("admin_password")

    @staticmethod
    def password_matches(password: str, stored: str) -> bool:
        salt, expected = stored.split(":")
        return hmac.compare_digest(_slow_hash(password, bytes.fromhex(salt)), expected)

    def prune(self, audit_lifetime: float):
        now = self.clock()
        self._db.execute("DELETE FROM audit WHERE at<=?", (now - audit_lifetime,))
        self._db.execute("DELETE FROM pairings WHERE expires<=?", (now,))
