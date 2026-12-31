"""The admin page and its API: add, change and remove phones, see recent calls, and decide who may.

Admins manage every phone and every person. Users manage only the phones they own, once an admin has
approved them. A person's role is looked up for each request, so changes apply at once.

It lives under /admin, so it can share a hostname with the phones. Beyond this machine it insists on
HTTPS. Changes need a custom header, which other websites can't make a browser send.

People sign in with single sign-on, or as the built-in admin with a password. LOCAL_ADMIN_LOGON turns the
password on, as a way in when the provider is down. With UNIFIED_SYSTEM_ACCESS people sign in to the enCadence
console instead, and only the password works here.
"""

import asyncio
import json
import logging
import math
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from .config import TOOLS
from .hub import Hub
from .limits import RateLimiter
from .pairing import pairing_link
from .sso import SignInFailed, SingleSignOn
from .store import ADMIN, BLOCKED, USER, Account, Assistant, Device

log = logging.getLogger("device-tools.admin")

BASE = "/admin"
COOKIE = "device_tools_admin"
SSO_COOKIE = "__Host-device-tools-sso"
SSO_WITHIN = 10 * 60
SIGNED_IN_FOR = 12 * 3600
SIGN_INS_PER_MINUTE = 5
REMOTE_SIGN_INS_PER_MINUTE = 20  # from all addresses together, as a visitor may be able to fake theirs
CA_TESTS_PER_MINUTE = 3
MAX_BODY = 4096
MAX_NAME = 40
PAGE_SIZE = 50
LOCAL = {"127.0.0.1", "localhost"}

FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css"),
         "/favicon.svg": ("favicon.svg", "image/svg+xml"), "/mark.svg": ("mark.svg", "image/svg+xml"),
         "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png")}

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Refused(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


@dataclass(frozen=True)
class Session:
    expires: float
    person: str | None = None         # with single sign-on: their account's ID
    password_hash: str | None = None  # with the password: changing it ends the session


@dataclass(frozen=True)
class Visitor:
    """Who is asking. Without an account, it's whoever knows the admin password."""
    account: Account | None = None

    @property
    def id(self) -> str | None:
        return self.account and self.account.id

    @property
    def name(self) -> str | None:
        return self.account and self.account.name

    @property
    def role(self) -> str:
        return self.account.role if self.account else ADMIN

    @property
    def admin(self) -> bool:
        return self.role == ADMIN

    @property
    def only(self) -> str | None:
        """Whose phones they see: their own, or None for everyone's."""
        return None if self.admin else self.id

    def may_manage(self, owner: str | None) -> bool:
        return self.admin or owner == self.id

    def __str__(self):
        return f"{self.name} ({self.id})" if self.account else "the admin password"


def _local(request: Request) -> bool:
    """Opened as localhost, not through a proxy: on the server itself, or over an SSH tunnel to it."""
    return request.url.hostname in LOCAL and "x-forwarded-for" not in request.headers


class _Guard:
    """Adds the security headers and refuses plain HTTP from other machines."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []),
                                      *((k.lower().encode(), v.encode()) for k, v in HEADERS.items())]
            await send(message)

        request = Request(scope)
        app = self.app
        if request.url.scheme != "https" and request.url.hostname not in LOCAL:
            app = PlainTextResponse("The admin page needs HTTPS. Open it through your reverse proxy, "
                                    "or as http://localhost on the server itself.", 403)
        await app(scope, receive, send_with_headers)


async def _body(request: Request) -> dict:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise Refused(413, "That's too large.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise Refused(400, "Send a JSON object.")
    return data


def _name(value, what: str = "phone") -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise Refused(400, f"Give the {what} a name of up to {MAX_NAME} characters.")
    return name


def _tools(value) -> list[str]:
    if not isinstance(value, list) or any(t not in TOOLS for t in value):
        raise Refused(400, "That list of actions isn't valid.")
    return [t for t in TOOLS if t in value]


def build_admin_app(hub: Hub) -> Starlette:
    settings, store = hub.settings, hub.store
    limiter = RateLimiter()
    sessions: dict[str, Session] = {}
    sso = SingleSignOn(settings, f"{settings.admin_url}{BASE}/sso/callback") if settings.oidc_issuer and not settings.unified else None
    pages = {path: (Path(__file__).with_name("admin") / name).read_bytes() for path, (name, _) in FILES.items()}

    def visitor(request: Request) -> Visitor | None:
        session = sessions.get(request.cookies.get(COOKIE, ""))
        if session is None or time.monotonic() >= session.expires:
            return None
        if session.person:
            account = store.account(session.person)
            return account and Visitor(account)
        return Visitor() if session.password_hash == store.admin_password_hash() else None

    def open_session(request: Request, response: Response, **who):
        now = time.monotonic()
        for old in [k for k, s in sessions.items() if s.expires <= now]:
            del sessions[old]
        token = secrets.token_urlsafe(32)
        sessions[token] = Session(now + SIGNED_IN_FOR, **who)
        response.set_cookie(COOKIE, token, max_age=SIGNED_IN_FOR, httponly=True, samesite="strict", path=BASE,
                            secure=request.url.scheme == "https")
        return response

    def api(handler, public=False, admin=False):
        async def run(request: Request):
            try:
                if request.method != "GET" and request.headers.get("x-device-tools") != "admin":
                    raise Refused(403, "Use the admin page for this.")
                if not public:
                    who = visitor(request)
                    if who is None or not (who.account is None or who.account.approved):
                        raise Refused(401, "Please sign in.")  # the page then finds out why
                    if admin and not who.admin:
                        raise Refused(403, "Only admins can do this.")
                    request.state.who = who
                return await handler(request)
            except Refused as e:
                return JSONResponse({"error": e.message}, e.status)
        return run

    async def page(request: Request):
        path = request.url.path.removeprefix(BASE)
        return Response(pages[path], media_type=FILES[path][1])

    async def to_page(_: Request):
        return RedirectResponse(BASE + "/")

    async def health(_: Request):
        return JSONResponse({"ok": True})

    # Signing in

    async def session(request: Request):
        who = visitor(request)
        return JSONResponse({
            "signed_in": who is not None, "name": who and who.name, "role": who and who.role,
            "sso": sso and {"name": settings.oidc_name, "ready": sso.ready},
            "console": settings.unified,
            "password": "off" if not settings.local_admin else "set" if store.admin_password_hash() else "unset",
        })

    async def sign_in(request: Request):
        if not settings.local_admin:
            raise Refused(403, "Signing in with a password is turned off.")
        address = request.client.host if request.client else "?"
        if not (limiter.allow(address, SIGN_INS_PER_MINUTE)
                and (_local(request) or limiter.allow("remote", REMOTE_SIGN_INS_PER_MINUTE))):
            raise Refused(429, "Too many attempts. Wait a minute, then try again.")
        password, stored = (await _body(request)).get("password"), store.admin_password_hash()
        if stored is None:
            raise Refused(409, "No admin password has been set yet.")
        # Slow on purpose, so not on the event loop.
        if not isinstance(password, str) or not await asyncio.to_thread(store.password_matches, password, stored):
            log.warning("sign-in refused for %s: wrong password", address)
            raise Refused(403, "That password isn't right.")
        log.info("signed in with the password from %s", address)
        return open_session(request, JSONResponse({"ok": True}), password_hash=stored)

    def back(problem: str = ""):
        response = RedirectResponse(f"{BASE}/" + (f"?problem={problem}" if problem else ""), 303)
        response.delete_cookie(SSO_COOKIE, secure=True, httponly=True)
        return response

    async def sso_start(_: Request):
        if not (sso and sso.ready):
            return back("setup")
        try:
            address, keep = await sso.start()
        except SignInFailed as e:
            log.warning("single sign-on couldn't start: %s", e)
            return back(e.reason)
        response = RedirectResponse(address, 303)
        response.set_cookie(SSO_COOKIE, keep, max_age=SSO_WITHIN, httponly=True, samesite="lax", secure=True)
        return response

    async def sso_callback(request: Request):
        if not (sso and sso.ready):
            return back("setup")
        try:
            person = await sso.finish(request.query_params, request.cookies.get(SSO_COOKIE, ""))
        except SignInFailed as e:
            log.warning("single sign-on refused: %s", e)
            return back(e.reason)
        if not (person.in_admin_group or person.in_user_group):
            log.warning("single sign-on refused: %s isn't in the group for admins or users", person.name)
            gone = store.left_groups(person)
            for token in [k for k, s in sessions.items() if gone and s.person == gone]:
                del sessions[token]
            return back("not_member")
        account = store.signed_in(person)
        log.info("%s signed in with single sign-on (%s)", Visitor(account), account.role)
        return open_session(request, back(), person=account.id)

    async def sign_out(request: Request):
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path=BASE)
        return response

    # Phones

    def owned(who: Visitor, device_id: str) -> Device:
        device = store.device(device_id)
        if device is None or not who.may_manage(device.owner):  # don't tell users which other phones exist
            raise Refused(404, "That phone has been removed.")
        return device

    def new_owner(who: Visitor, data: dict, now: str | None) -> str | None:
        """Admins can choose any approved person, or nobody. Without a choice it stays as it is."""
        owner = data.get("owner", now)
        if owner == now:
            return now
        if not who.admin:
            raise Refused(403, "Only admins can choose whose phone it is.")
        account = store.account(owner) if isinstance(owner, str) else None
        if owner is not None and not (account and account.approved):
            raise Refused(400, "That person can't have phones yet. Approve them first.")
        return owner

    def certificate(device: Device) -> dict | None:
        """None while certificates are turned off."""
        if not hub.certificates.on:
            return None
        conn = hub.connections.get(device.id)
        return {"name": device.id, "serial": device.cert_serial, "revoked": bool(device.cert_revoked),
                "in_use": bool(conn and conn.verified),
                "days_left": device.cert_expires and math.floor((device.cert_expires - store.clock()) / 86400)}

    async def reset_certificate(request: Request):
        who, device = request.state.who, owned(request.state.who, request.path_params["id"])
        store.reset_certificate(device.id)
        log.info("%s reset the certificate of %s (%s)", who, device.name, device.id)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def test_ca(_: Request):
        if not hub.certificates.on:
            raise Refused(409, "Phone certificates are turned off.")
        if not limiter.allow("ca test", CA_TESTS_PER_MINUTE):
            raise Refused(429, "Too many tests. Wait a minute, then try again.")
        await hub.ca_check.test()
        return JSONResponse(hub.ca_check.state())

    async def state(request: Request):
        now, who = store.clock(), request.state.who
        phones = [d for d in store.devices() if who.may_manage(d.owner)]
        assistants = store.assistants()
        return JSONResponse({
            "me": who.id, "role": who.role,
            "people": [{"id": a.id, "name": a.name, "email": a.email, "role": a.role, "in_admin_group": a.in_admin_group,
                        "signed_in_s_ago": max(0, round(now - a.last_sign_in))}
                       for a in store.accounts()] if who.admin else None,
            "assistants": [{"id": a.id, "name": a.name, "phones": sorted(a.phones),
                            "used_s_ago": None if a.last_used is None else max(0, round(now - a.last_used))}
                           for a in assistants] if who.admin else None,
            "shared_key": bool(settings.mcp_key),
            "ca": hub.ca_check.state() if who.admin else None,
            "tools": TOOLS,
            "phones": [{"id": d.id, "name": d.name, "tools": d.tools, "online": d.id in hub.connections,
                        "blocked": d.blocked,
                        "model": d.model, "app_version": d.app_version, "owner": d.owner,
                        "seen_s_ago": None if d.last_seen is None else max(0, round(now - d.last_seen)),
                        "assistants": [a.name for a in assistants if d.id in a.phones],
                        "certificate": certificate(d)}
                       for d in phones],
            "pairings": [{**p, "expires_in_s": round(p["expires"] - now)} for p in store.pairings()
                         if who.may_manage(p["owner"])],
        })

    async def add(request: Request):
        who, data = request.state.who, await _body(request)
        name, tools, owner = _name(data.get("name")), _tools(data.get("tools")), new_owner(who, data, who.id)
        code = store.create_pairing(name, tools, settings.pairing_lifetime, owner)
        log.info("%s made a pairing code for %s", who, name)
        qr = None
        if settings.public_url:
            import segno
            qr = segno.make(pairing_link(settings.public_url, code), error="m").svg_data_uri(scale=5, border=3, light="#fff")
        return JSONResponse({"id": store.pairing_id(code), "code": code, "server": settings.public_url, "qr": qr,
                             "expires_in_s": settings.pairing_lifetime}, 201)

    async def cancel_pairing(request: Request):
        pairing = next((p for p in store.pairings() if p["id"] == request.path_params["id"]), None)
        if not (pairing and request.state.who.may_manage(pairing["owner"]) and store.cancel_pairing(pairing["id"])):
            raise Refused(404, "That code was already used or has expired.")
        return JSONResponse({"ok": True})

    async def change(request: Request):
        who, data = request.state.who, await _body(request)
        device = owned(who, request.path_params["id"])
        name, tools, owner = _name(data.get("name")), _tools(data.get("tools")), new_owner(who, data, device.owner)
        store.update(device.id, name, tools, owner)
        log.info("%s changed %s (%s)", who, name, device.id)
        await hub.drop_revoked()  # the new owner may be blocked
        return JSONResponse({"ok": True})

    async def remove(request: Request):
        who, device = request.state.who, owned(request.state.who, request.path_params["id"])
        store.revoke(device.id)
        log.info("%s removed %s (%s)", who, device.name, device.id)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def activity(request: Request):
        phone = request.query_params.get("phone") or None
        try:
            before = float(request.query_params["before"]) if "before" in request.query_params else None
        except ValueError:
            raise Refused(400, "That isn't a valid time.") from None
        rows = store.recent_audit(PAGE_SIZE + 1, phone, before, request.state.who.only)
        return JSONResponse({"more": len(rows) > PAGE_SIZE, "calls": [
            {"at": r["at"], "phone": r["name"], "tool": r["tool"], "outcome": r["outcome"], "ms": r["ms"],
             "assistant": r["assistant_name"]}
            for r in rows[:PAGE_SIZE]]})

    # Assistants

    def known(request: Request) -> Assistant:
        assistant = store.assistant(request.path_params["id"])
        if assistant is None:
            raise Refused(404, "That assistant has been removed.")
        return assistant

    async def assistant_settings(request: Request) -> tuple[str, list[str]]:
        data = await _body(request)
        phones, existing = data.get("phones"), {d.id for d in store.devices()}
        if not isinstance(phones, list) or not all(isinstance(p, str) for p in phones):
            raise Refused(400, "That list of phones isn't valid.")
        if not existing.issuperset(phones):
            raise Refused(409, "One of those phones was just removed. Please try again.")
        return _name(data.get("name"), "assistant"), phones

    async def add_assistant(request: Request):
        assistant, key = store.add_assistant(*await assistant_settings(request))
        log.info("%s added the assistant %s (%s)", request.state.who, assistant.name, assistant.id)
        return JSONResponse({"id": assistant.id, "key": key}, 201)

    async def change_assistant(request: Request):
        name, phones = await assistant_settings(request)
        assistant = known(request)
        store.update_assistant(assistant.id, name, phones)
        log.info("%s changed the assistant %s (%s)", request.state.who, name, assistant.id)
        return JSONResponse({"ok": True})

    async def new_key(request: Request):
        assistant = known(request)
        key = store.new_assistant_key(assistant.id)
        log.info("%s made a new key for the assistant %s (%s)", request.state.who, assistant.name, assistant.id)
        return JSONResponse({"id": assistant.id, "key": key}, 201)

    async def remove_assistant(request: Request):
        assistant = known(request)
        store.remove_assistant(assistant.id)
        log.info("%s removed the assistant %s (%s)", request.state.who, assistant.name, assistant.id)
        return JSONResponse({"ok": True})

    # People

    async def set_role(request: Request):
        who, role = request.state.who, (await _body(request)).get("role")
        account = store.account(request.path_params["id"])
        if role not in (USER, ADMIN, BLOCKED):
            raise Refused(400, "That isn't a valid role.")
        if account is None:
            raise Refused(404, "That person isn't known here.")
        if account.id == who.id:
            raise Refused(409, "You can't change your own access. Ask another admin.")
        if account.in_admin_group and not account.blocked:
            raise Refused(409, f"{account.name} is an admin through {settings.oidc_name}. Change it there.")
        store.set_role(account.id, role)
        log.info("%s changed %s (%s) from %s to %s", who, account.name, account.id, account.role, role)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    return Starlette(
        middleware=[Middleware(_Guard), Middleware(TrustedHostMiddleware, allowed_hosts=settings.admin_hosts, www_redirect=False)],
        routes=[
            Route("/", to_page),
            Route(BASE, to_page),
            Route("/health", health),
            Mount(BASE, routes=[
                *(Route(path, page) for path in FILES),
                Route("/sso/login", sso_start),
                Route("/sso/callback", sso_callback),
                Route("/api/session", api(session, public=True)),
                Route("/api/session", api(sign_in, public=True), methods=["POST"]),
                Route("/api/session", api(sign_out, public=True), methods=["DELETE"]),
                Route("/api/state", api(state)),
                Route("/api/activity", api(activity)),
                Route("/api/pairings", api(add), methods=["POST"]),
                Route("/api/pairings/{id}", api(cancel_pairing), methods=["DELETE"]),
                Route("/api/phones/{id}", api(change), methods=["PUT"]),
                Route("/api/phones/{id}", api(remove), methods=["DELETE"]),
                Route("/api/phones/{id}/certificate", api(reset_certificate), methods=["DELETE"]),
                Route("/api/assistants", api(add_assistant, admin=True), methods=["POST"]),
                Route("/api/assistants/{id}", api(change_assistant, admin=True), methods=["PUT"]),
                Route("/api/assistants/{id}", api(remove_assistant, admin=True), methods=["DELETE"]),
                Route("/api/assistants/{id}/key", api(new_key, admin=True), methods=["POST"]),
                Route("/api/ca/test", api(test_ca, admin=True), methods=["POST"]),
                Route("/api/people/{id}", api(set_role, admin=True), methods=["PUT"]),
            ]),
        ])
