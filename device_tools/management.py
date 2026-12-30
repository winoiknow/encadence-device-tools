"""The management API, on its own internal port. The enCadence console uses it.

It trusts the console: whoever has MANAGEMENT_API_KEY can do everything here, for everyone. MANAGEMENT.md describes it.
"""

import datetime as dt
import hmac
import json
import logging
import re

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from . import __version__
from .config import TOOLS
from .hub import Hub
from .pairing import pairing_link
from .store import Assistant, Device

log = logging.getLogger("device-tools.management")

BASE = "/manage/v1"
SUPPORTS = ("phones", "pairings", "assistants", "activity", "ca", "people")
PERSON = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
MAX_BODY = 64 * 1024
MAX_NAME = 40
MAX_PAGE = 200

CA_STATUS = {
    "checking": "Being checked", "problem": "Something doesn't work", "untested": "Connected, but never fully tested",
    "limited": "Works, with remarks", "working": "Everything works"}


class Problem(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None, items=()):
        self.answer = JSONResponse({"error": {"code": code, "message": message, "field": field, "items": list(items)}}, status)


def invalid(field: str | None, message: str) -> Problem:
    return Problem(400, "invalid", message, field)


def gone() -> Problem:
    return Problem(404, "not_found", "That doesn't exist, or was removed.")


def _time(at: float | None, exact: bool = False) -> str | None:
    if at is None:
        return None
    # Cut off, not rounded: "before" this time must never include the moment itself.
    moment = dt.datetime.fromtimestamp(int(at), dt.timezone.utc).replace(microsecond=int(at * 1_000_000) % 1_000_000 if exact else 0)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if exact else "%Y-%m-%dT%H:%M:%SZ")


class _RequireKey:
    """Refuses everything but /health without the key, before reading what was sent."""

    def __init__(self, app, key: str):
        self.app, self.key = app, key.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != f"{BASE}/health":
            headers = dict(scope["headers"])
            scheme, _, given = headers.get(b"authorization", b"").partition(b" ")
            person = headers.get(b"acting-person", b"").decode("latin-1")
            problem = None
            if scheme.lower() != b"bearer" or not hmac.compare_digest(given.strip(), self.key):
                log.warning("refused %s %s: wrong or missing key", scope["method"], scope["path"])
                problem = Problem(401, "unauthorized", "Wrong or missing management key.")
            elif not PERSON.fullmatch(person):
                problem = invalid("Acting-Person", "Say who is asking, in the Acting-Person header.")
            if problem:
                return await problem.answer(scope, receive, send)
            scope = {**scope, "state": {**scope.get("state", {}), "person": person}}
        await self.app(scope, receive, send)


async def _body(request: Request, *known: str) -> dict:
    """The fields that were sent. An unknown one is a mistake, not something to ignore."""
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise invalid(None, "That's too large.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise invalid(None, "Send a JSON object.")
    for field in data:
        if field not in known:
            raise invalid(field, "There's no such setting, or it can't be changed.")
    return data


def _name(value) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise invalid("name", f"Give it a name of up to {MAX_NAME} characters.")
    return name


def _tools(value) -> list[str]:
    if not isinstance(value, list) or any(t not in TOOLS for t in value):
        raise invalid("tools", f"Send a list with any of: {', '.join(TOOLS)}.")
    return [t for t in TOOLS if t in value]


def _owner(value) -> str | None:
    if value is None or (isinstance(value, str) and PERSON.fullmatch(value)):
        return value
    raise invalid("owner", "That isn't a person's ID.")


def _revision(data: dict) -> int:
    revision = data.get("revision")
    if type(revision) is not int:
        raise invalid("revision", "Send the revision you read.")
    return revision


def build_management_app(hub: Hub) -> Starlette:
    settings, store = hub.settings, hub.store

    def note(request: Request, what: str, *args):
        log.info("%s " + what, request.state.person, *args)

    # What the console sees

    def certificate(d: Device) -> dict | None:
        """None while certificates are turned off."""
        if not hub.certificates.on:
            return None
        conn = hub.connections.get(d.id)
        return {"name": d.id, "serial": d.cert_serial, "revoked": bool(d.cert_revoked),
                "in_use": bool(conn and conn.verified), "expires_at": _time(d.cert_expires)}

    def phone_view(d: Device, assistants: list[Assistant]) -> dict:
        return {"id": d.id, "revision": d.revision, "name": d.name, "owner": d.owner, "tools": d.tools, "blocked": d.blocked,
                "online": d.id in hub.connections, "last_seen": _time(d.last_seen), "model": d.model, "app_version": d.app_version,
                "assistants": [a.id for a in assistants if d.id in a.phones], "certificate": certificate(d)}

    def assistant_view(a: Assistant) -> dict:
        return {"id": a.id, "revision": a.revision, "name": a.name, "phones": sorted(a.phones), "last_used": _time(a.last_used)}

    def the_phone(request: Request) -> Device:
        if device := store.device(request.path_params["id"]):
            return device
        raise gone()

    def the_assistant(request: Request) -> Assistant:
        if assistant := store.assistant(request.path_params["id"]):
            return assistant
        raise gone()

    def changed(is_there) -> Problem:
        return Problem(409, "changed", "Someone changed this in the meantime. Look at it again first.") if is_there else gone()

    # This server

    async def health(_: Request):
        return JSONResponse({"ok": True})

    async def about(_: Request):
        return JSONResponse({"part": "device-tools-server", "version": __version__, "supports": SUPPORTS, "tools": TOOLS})

    async def status(_: Request):
        phones = store.devices()
        checks = [{"name": "Phones", "ok": True, "detail": f"{sum(d.id in hub.connections for d in phones)} of {len(phones)} connected"}]
        if hub.certificates.on:
            ca = hub.ca_check.state()["status"]
            checks.append({"name": "Phone certificates", "ok": ca != "problem", "detail": CA_STATUS[ca]})
        return JSONResponse({"ok": all(c["ok"] for c in checks), "checks": checks})

    # Phones

    async def phones(_: Request):
        assistants = store.assistants()
        return JSONResponse({"items": [phone_view(d, assistants) for d in store.devices()]})

    async def phone(request: Request):
        return JSONResponse(phone_view(the_phone(request), store.assistants()))

    async def change_phone(request: Request):
        data = await _body(request, "revision", "name", "owner", "tools")
        d, revision = the_phone(request), _revision(data)
        name, tools, owner = _name(data.get("name", d.name)), _tools(data.get("tools", list(d.tools))), _owner(data.get("owner", d.owner))
        if not store.update(d.id, name, tools, owner, revision):
            raise changed(store.device(d.id))
        note(request, "changed the phone %s (%s): %s", name, d.id, ", ".join(sorted(set(data) - {"revision"})))
        await hub.drop_revoked()  # the new owner may be blocked
        return JSONResponse(phone_view(the_phone(request), store.assistants()))

    async def remove_phone(request: Request):
        d = the_phone(request)
        store.revoke(d.id)
        note(request, "removed the phone %s (%s)", d.name, d.id)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def reset_certificate(request: Request):
        d = the_phone(request)
        store.reset_certificate(d.id)
        note(request, "reset the certificate of %s (%s)", d.name, d.id)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    # Pairing codes

    async def pairings(_: Request):
        return JSONResponse({"items": [
            {"id": p["id"], "name": p["name"], "owner": p["owner"], "tools": p["tools"], "expires_at": _time(p["expires"])}
            for p in store.pairings()]})

    async def add_pairing(request: Request):
        data = await _body(request, "name", "owner", "tools")
        name, tools, owner = _name(data.get("name")), _tools(data.get("tools")), _owner(data.get("owner"))
        if owner and store.is_blocked(owner):
            raise invalid("owner", "This person is blocked.")
        expires = store.clock() + settings.pairing_lifetime
        code = store.create_pairing(name, tools, settings.pairing_lifetime, owner)
        note(request, "made a pairing code for %s", name)
        link = qr = None
        if settings.public_url:
            import segno
            link = pairing_link(settings.public_url, code)
            qr = segno.make(link, error="m").svg_data_uri(scale=5, border=3, light="#fff")
        return JSONResponse({"id": store.pairing_id(code), "name": name, "owner": owner, "tools": tools, "expires_at": _time(expires),
                             "code": code, "server": settings.public_url or None, "link": link, "qr": qr}, 201)

    async def cancel_pairing(request: Request):
        if not store.cancel_pairing(request.path_params["id"]):
            raise gone()
        note(request, "cancelled a pairing code")
        return JSONResponse({"ok": True})

    # Assistants

    def checked_phones(value) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
            raise invalid("phones", "Send a list of phone IDs.")
        if unknown := set(value) - {d.id for d in store.devices()}:
            raise invalid("phones", f"There's no phone {', '.join(sorted(unknown))}.")
        return value

    def free_name(name: str, assistant_id: str | None = None) -> str:
        if taken := [a.id for a in store.assistants() if a.name == name and a.id != assistant_id]:
            raise Problem(409, "name_taken", f"There already is one named {name}.", items=taken)
        return name

    async def assistants(_: Request):
        return JSONResponse({"items": [assistant_view(a) for a in store.assistants()]})

    async def assistant(request: Request):
        return JSONResponse(assistant_view(the_assistant(request)))

    async def add_assistant(request: Request):
        data = await _body(request, "name", "phones")
        made, key = store.add_assistant(free_name(_name(data.get("name"))), checked_phones(data.get("phones")))
        note(request, "added the assistant %s (%s)", made.name, made.id)
        return JSONResponse({**assistant_view(made), "key": key}, 201)

    async def change_assistant(request: Request):
        data = await _body(request, "revision", "name", "phones")
        a, revision = the_assistant(request), _revision(data)
        name = free_name(_name(data["name"]), a.id) if "name" in data else a.name
        if not store.update_assistant(a.id, name, checked_phones(data.get("phones", list(a.phones))), revision):
            raise changed(store.assistant(a.id))
        note(request, "changed the assistant %s (%s): %s", name, a.id, ", ".join(sorted(set(data) - {"revision"})))
        return JSONResponse(assistant_view(the_assistant(request)))

    async def remove_assistant(request: Request):
        a = the_assistant(request)
        store.remove_assistant(a.id)
        note(request, "removed the assistant %s (%s)", a.name, a.id)
        return JSONResponse({"ok": True})

    async def replace_key(request: Request):
        a = the_assistant(request)
        key = store.new_assistant_key(a.id)
        note(request, "made a new key for the assistant %s (%s)", a.name, a.id)
        return JSONResponse({**assistant_view(the_assistant(request)), "key": key}, 201)

    # Activity

    async def activity(request: Request):
        q, before = request.query_params, None
        try:
            limit = int(q.get("limit", 50))
        except ValueError:
            limit = 0
        if not 1 <= limit <= MAX_PAGE:
            raise invalid("limit", f"Send a number from 1 to {MAX_PAGE}.")
        if "before" in q:
            try:
                moment = dt.datetime.fromisoformat(q["before"])
                before = moment.timestamp() if moment.tzinfo else None
            except (ValueError, OverflowError, OSError):
                pass
            if before is None:
                raise invalid("before", "Send a time like 2026-12-30T03:14:51Z.")
        rows = store.recent_audit(limit + 1, q.get("phone") or None, before, q.get("owner") or None)
        return JSONResponse({"more": len(rows) > limit, "items": [
            {"id": r["call_id"], "at": _time(r["at"], exact=True), "tool": r["tool"], "outcome": r["outcome"], "ms": r["ms"],
             "phone": r["device_id"], "phone_name": r["name"], "assistant": r["assistant"], "assistant_name": r["assistant_name"]}
            for r in rows[:limit]]})

    # Certificates

    def ca_view() -> dict:
        state = hub.ca_check.state()
        state.pop("tested_s_ago", None)
        return {**state, "tested_at": _time(hub.ca_check.tested_at())}

    async def ca(_: Request):
        return JSONResponse(ca_view())

    async def test_ca(request: Request):
        if not hub.certificates.on:
            raise invalid(None, "Phone certificates are turned off.")
        if hub.ca_check.testing:
            raise Problem(429, "too_many", "Another test is running. Try again when it's done.")
        note(request, "started the certificate test")
        await hub.ca_check.test()
        return JSONResponse(ca_view())

    # People

    async def people(_: Request):
        return JSONResponse({"items": [
            {"id": a.id, "name": a.name, "email": a.email, "role": a.role, "in_admin_group": a.in_admin_group,
             "issuer": a.issuer, "subject": a.subject, "last_sign_in": _time(a.last_sign_in)} for a in store.accounts()]})

    def person_id(request: Request) -> str:
        if not PERSON.fullmatch(request.path_params["id"]):
            raise invalid(None, "That isn't a person's ID.")
        return request.path_params["id"]

    async def set_person(request: Request):
        person, blocked = person_id(request), (await _body(request, "blocked")).get("blocked")
        if not isinstance(blocked, bool):
            raise invalid("blocked", "Send true or false.")
        store.block(person, blocked)
        note(request, "%s the person %s", "blocked" if blocked else "unblocked", person)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def delete_person(request: Request):
        person = person_id(request)
        store.delete_person(person)
        note(request, "deleted what the person %s owned", person)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def on_problem(_: Request, e: Problem):
        return e.answer

    async def on_http(_: Request, e: HTTPException):
        return (gone() if e.status_code == 404 else Problem(e.status_code, "invalid", str(e.detail))).answer

    return Starlette(
        middleware=[Middleware(_RequireKey, key=settings.management_key)],
        exception_handlers={Problem: on_problem, HTTPException: on_http},
        routes=[Mount(BASE, routes=[
            Route("/health", health),
            Route("/about", about),
            Route("/status", status),
            Route("/phones", phones),
            Route("/phones/{id}", phone),
            Route("/phones/{id}", change_phone, methods=["PATCH"]),
            Route("/phones/{id}", remove_phone, methods=["DELETE"]),
            Route("/phones/{id}/certificate", reset_certificate, methods=["DELETE"]),
            Route("/pairings", pairings),
            Route("/pairings", add_pairing, methods=["POST"]),
            Route("/pairings/{id}", cancel_pairing, methods=["DELETE"]),
            Route("/assistants", assistants),
            Route("/assistants", add_assistant, methods=["POST"]),
            Route("/assistants/{id}", assistant),
            Route("/assistants/{id}", change_assistant, methods=["PATCH"]),
            Route("/assistants/{id}", remove_assistant, methods=["DELETE"]),
            Route("/assistants/{id}/replace", replace_key, methods=["POST"]),
            Route("/activity", activity),
            Route("/ca", ca),
            Route("/ca/test", test_ca, methods=["POST"]),
            Route("/people", people),
            Route("/people/{id}", set_person, methods=["PUT"]),
            Route("/people/{id}", delete_person, methods=["DELETE"]),
        ])])
