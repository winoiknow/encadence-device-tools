"""Delivers tool calls to connected phones and waits for their results.

The rule behind the error handling: once a call may have reached the phone, its outcome is unknown
until the phone says otherwise. Such a call is never sent again, because it could place a second phone
call or send a second text.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from .ca_check import CaCheck
from .certificates import Certificates
from .config import Settings
from .limits import RateLimiter
from .store import Assistant, Store

log = logging.getLogger("device-tools.hub")

READ_ONLY = {"lookup_contact", "calendar_events", "read_notifications", "read_screen"}
PER_MINUTE = {"place_call": 5, "send_sms": 5, "reply_to_notification": 5, "add_calendar_event": 5}
ALL_TOOLS_PER_MINUTE = 30

NO_CODE = "no phone is connected to this conversation"
UNKNOWN_CODE = "unknown or expired session code; use the one given in this conversation, and don't guess"
BLOCKED = "this phone is blocked; an admin can unblock it"
NOT_ITS_PHONE = "you aren't allowed to use this phone; an admin can allow it"


def clock_ms() -> int:
    """Sent in "ready" and with each call, so a phone can tell when a call was held up on the way."""
    return int(time.monotonic() * 1000)


@dataclass(eq=False)
class Connection:
    device_id: str
    send: object   # async (dict) -> None
    close: object  # async (code, reason) -> None
    tools: frozenset[str] = frozenset()
    verified: bool = False  # with its certificate
    certificate: str | None = None  # the fingerprint of the one it used


@dataclass
class Pending:
    device_id: str
    future: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class Hub:
    def __init__(self, settings: Settings, store: Store):
        self.settings, self.store = settings, store
        self.certificates = Certificates(settings, store)
        self.ca_check = CaCheck(self.certificates)
        self.connections: dict[str, Connection] = {}
        self._pending: dict[str, Pending] = {}
        self._open: dict[str, str] = {}            # device -> code of the conversation it has open
        self._grace_until: dict[str, float] = {}   # device -> when a just-ended conversation stops counting
        self._limits = RateLimiter()
        self._tasks: set[asyncio.Task] = set()

    # Phone side

    async def connect(self, conn: Connection):
        old = self.connections.get(conn.device_id)
        self.connections[conn.device_id] = conn
        self.store.seen(conn.device_id)
        if old:
            await self._close(old, 4000, "replaced by a newer connection")

    def disconnect(self, conn: Connection):
        if self.connections.get(conn.device_id) is not conn:
            return  # already replaced
        del self.connections[conn.device_id]
        self.store.seen(conn.device_id)
        self._end(conn.device_id)
        task = asyncio.create_task(self._give_up_after_drop(conn.device_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _give_up_after_drop(self, device_id: str):
        await asyncio.sleep(self.settings.drop_grace)
        if device_id not in self.connections:
            for p in self._pending.values():
                if p.device_id == device_id and not p.future.done():
                    p.future.set_result(None)

    def start_conversation(self, device_id: str, code: str) -> bool:
        if not self.store.register_code(code, device_id, self.settings.code_lifetime):
            return False
        self._open[device_id] = code
        return True

    def end_conversation(self, device_id: str, code: str):
        if self._open.get(device_id) == code:  # ignore a late "end" for an earlier conversation
            self._end(device_id)

    def _end(self, device_id: str):
        if self._open.pop(device_id, None):
            self._grace_until[device_id] = time.monotonic() + self.settings.conversation_grace

    def in_conversation(self, device_id: str) -> bool:
        return device_id in self._open or time.monotonic() < self._grace_until.get(device_id, 0)

    def result(self, device_id: str, call_id: str, result: dict):
        """Results may arrive on a new connection if the phone reconnected mid-call."""
        p = self._pending.get(call_id)
        if p and p.device_id == device_id and not p.future.done():
            p.future.set_result(result)
        else:
            log.info("ignored a late or unknown result from %s", device_id)

    # Hermes side

    async def call(self, assistant: Assistant | None, code: str, tool: str, args: dict, step: bool = False) -> dict:
        """Without an assistant it's the shared key, which may use every phone. A [step] belongs to a whole task (tasks.py)."""
        call_id, started = uuid.uuid4().hex, time.monotonic()
        device_id, outcome = None, "abandoned"
        try:
            device_id, outcome, result = await self._call(call_id, assistant, code, tool, args, step)
            return result
        finally:
            ms = round((time.monotonic() - started) * 1000)
            if not (step and outcome == "ok" and args.get("action") == "look"):  # one for every step would be too many
                self.store.audit(call_id, device_id, tool, outcome, ms, assistant and assistant.id)
            log.info("%s by %s on %s: %s (%d ms)", tool, assistant.name if assistant else "the shared key",
                     device_id or "no phone", outcome, ms)

    async def _call(self, call_id, assistant, code, tool, args, step) -> tuple[str | None, str, dict]:
        def refuse(outcome, message):
            return device.id if device else None, outcome, {"ok": False, "error": message}

        # Never fall back to another phone, even if only one is paired.
        device = None
        if not code:
            return refuse("no_code", NO_CODE)
        device = self.store.device_for_code(code, self.settings.code_lifetime)
        if device is None:
            return refuse("unknown_code", UNKNOWN_CODE)
        if not self._may_use(assistant, device.id):
            return refuse("not_its_phone", NOT_ITS_PHONE)
        if device.blocked:
            return refuse("blocked", BLOCKED)
        if not self.in_conversation(device.id):
            return refuse("no_conversation", "that phone has no conversation open")
        if tool not in device.tools:
            return refuse("not_allowed", f"{tool} isn't allowed on this phone")
        if not step and not (self._limits.allow(device.id, ALL_TOOLS_PER_MINUTE)
                and self._limits.allow((device.id, tool), PER_MINUTE.get(tool, ALL_TOOLS_PER_MINUTE))):
            return refuse("rate_limited", "too many requests to this phone; wait a minute")

        conn = await self._connection(device.id)
        if conn is None:
            return refuse("offline", "the phone is offline; nothing was done")
        now = self.store.device(device.id)
        if now is None:  # revoked while we waited
            return refuse("unknown_code", UNKNOWN_CODE)
        if now.blocked:
            return refuse("blocked", BLOCKED)
        if not self._may_use(assistant, device.id):  # the same for its assistant
            return refuse("not_its_phone", NOT_ITS_PHONE)
        if tool not in conn.tools:
            return refuse("unsupported", f"the app on this phone doesn't support {tool}")

        pending = self._pending[call_id] = Pending(device.id)
        try:
            try:
                await conn.send({"type": "tool.call", "id": call_id, "tool": tool, "args": args,
                                 "clock_ms": clock_ms(),
                                 "start_within_ms": int(self.settings.start_within * 1000)})
            except Exception as e:  # it may or may not have arrived; the drop is handled below
                log.warning("sending to %s failed: %s", device.id, type(e).__name__)
            try:
                result = await asyncio.wait_for(pending.future, self.settings.result_timeout)
            except TimeoutError:
                result = None
        finally:
            del self._pending[call_id]

        if result is None:
            if tool in READ_ONLY:
                return refuse("no_answer", "the phone didn't answer")
            return refuse("unknown", "the phone didn't report back, so this may or may not have happened. "
                                     "Don't try again; ask the user to check their phone")
        return device.id, "ok" if result["ok"] else "phone_error", result

    def _may_use(self, assistant: Assistant | None, device_id: str) -> bool:
        if assistant is None:
            return True
        now = self.store.assistant(assistant.id)
        return now is not None and device_id in now.phones

    async def _connection(self, device_id: str) -> Connection | None:
        deadline = time.monotonic() + self.settings.offline_wait
        while (conn := self.connections.get(device_id)) is None and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return conn

    # Upkeep

    async def sweep_forever(self):
        """Drop removed and blocked phones and reset certificates (the admin commands run in another process) and tidy old records."""
        next_prune = 0.0
        while True:
            try:
                await self.drop_revoked()
                for device_id in list(self.connections):
                    self.store.seen(device_id)
                if time.monotonic() >= next_prune:
                    self.store.prune(self.settings.audit_lifetime)
                    next_prune = time.monotonic() + 3600
            except Exception:
                log.exception("upkeep failed; will retry")
            await asyncio.sleep(self.settings.sweep_every)

    async def drop_revoked(self):
        for conn in list(self.connections.values()):
            device = self.store.device(conn.device_id)
            if device is None:
                self.disconnect(conn)  # at once, however long closing takes
                await self._close(conn, 4401, "revoked")
            elif device.blocked:
                self.disconnect(conn)
                await self._close(conn, 4403, "blocked")  # it keeps trying, and gets in once it's unblocked
            elif conn.verified and (device.cert_revoked or device.cert_fingerprint != conn.certificate):
                # After a reset it comes back for a new one; if revoked, it's refused from now on.
                await self._close(conn, 1012, "certificate changed")

    @staticmethod
    async def _close(conn: Connection, code: int, reason: str):
        try:
            await asyncio.wait_for(conn.close(code, reason), 5)
        except Exception as e:
            log.info("closing %s: %s", conn.device_id, type(e).__name__)
