"""The admin page and its API: add, change and remove phones, and see recent calls.

It lives under /admin, so it can share a hostname with the phones. Beyond this machine it insists on
HTTPS. Changes need a custom header, which other websites can't make a browser send.

People sign in with single sign-on, or with one shared password. With single sign-on set up, the password
works only on localhost, as a way in when the provider is down.
"""

import asyncio
import json
import logging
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

log = logging.getLogger("device-tools.admin")

BASE = "/admin"
COOKIE = "device_tools_admin"
SSO_COOKIE = "__Host-device-tools-sso"
SSO_WITHIN = 10 * 60
SIGNED_IN_FOR = 12 * 3600
SIGN_INS_PER_MINUTE = 5
MAX_BODY = 4096
MAX_NAME = 40
PAGE_SIZE = 50
LOCAL = {"127.0.0.1", "localhost"}

FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}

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
    name: str | None = None           # with single sign-on
    password_hash: str | None = None  # with the password: changing it ends the session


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


def _name(value) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise Refused(400, f"Give the phone a name of up to {MAX_NAME} characters.")
    return name


def _tools(value) -> list[str]:
    if not isinstance(value, list) or any(t not in TOOLS for t in value):
        raise Refused(400, "That list of actions isn't valid.")
    return [t for t in TOOLS if t in value]


def build_admin_app(hub: Hub) -> Starlette:
    settings, store = hub.settings, hub.store
    limiter = RateLimiter()
    sessions: dict[str, Session] = {}
    sso = SingleSignOn(settings, f"{settings.admin_url}{BASE}/sso/callback") if settings.oidc_issuer else None
    pages = {path: (Path(__file__).with_name("admin") / name).read_bytes() for path, (name, _) in FILES.items()}

    def session_of(request: Request) -> Session | None:
        session = sessions.get(request.cookies.get(COOKIE, ""))
        if session is None or time.monotonic() >= session.expires:
            return None
        if session.password_hash and session.password_hash != store.admin_password_hash():
            return None
        return session

    def open_session(request: Request, response: Response, **who):
        now = time.monotonic()
        for old in [k for k, s in sessions.items() if s.expires <= now]:
            del sessions[old]
        token = secrets.token_urlsafe(32)
        sessions[token] = Session(now + SIGNED_IN_FOR, **who)
        response.set_cookie(COOKIE, token, max_age=SIGNED_IN_FOR, httponly=True, samesite="strict", path=BASE,
                            secure=request.url.scheme == "https")
        return response

    def api(handler, public=False):
        async def run(request: Request):
            try:
                if request.method != "GET" and request.headers.get("x-device-tools") != "admin":
                    raise Refused(403, "Use the admin page for this.")
                if not public and session_of(request) is None:
                    raise Refused(401, "Please sign in.")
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
        current = session_of(request)
        return JSONResponse({
            "signed_in": current is not None, "name": current and current.name,
            "sso": sso and {"name": settings.oidc_name, "ready": sso.ready},
            "password": "off" if sso and not _local(request) else "set" if store.admin_password_hash() else "unset",
        })

    async def sign_in(request: Request):
        if sso and not _local(request):
            raise Refused(403, "Use single sign-on.")
        address = request.client.host if request.client else "?"
        if not limiter.allow(address, SIGN_INS_PER_MINUTE):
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
        store.signed_in(person)
        log.info("%s signed in with single sign-on", person.name)
        return open_session(request, back(), name=person.name)

    async def sign_out(request: Request):
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path=BASE)
        return response

    # Phones

    async def state(_: Request):
        now = store.clock()
        return JSONResponse({
            "tools": TOOLS,
            "phones": [{"id": d.id, "name": d.name, "tools": d.tools, "online": d.id in hub.connections,
                        "model": d.model, "app_version": d.app_version,
                        "seen_s_ago": None if d.last_seen is None else max(0, round(now - d.last_seen))}
                       for d in store.devices()],
            "pairings": [{**p, "expires_in_s": round(p["expires"] - now)} for p in store.pairings()],
        })

    async def add(request: Request):
        data = await _body(request)
        name, tools = _name(data.get("name")), _tools(data.get("tools"))
        code = store.create_pairing(name, tools, settings.pairing_lifetime)
        log.info("made a pairing code for %s", name)
        qr = None
        if settings.public_url:
            import segno
            qr = segno.make(pairing_link(settings.public_url, code), error="m").svg_data_uri(scale=5, border=3, light="#fff")
        return JSONResponse({"id": store.pairing_id(code), "code": code, "server": settings.public_url, "qr": qr,
                             "expires_in_s": settings.pairing_lifetime}, 201)

    async def cancel_pairing(request: Request):
        if not store.cancel_pairing(request.path_params["id"]):
            raise Refused(404, "That code was already used or has expired.")
        return JSONResponse({"ok": True})

    async def change(request: Request):
        device_id, data = request.path_params["id"], await _body(request)
        name, tools = _name(data.get("name")), _tools(data.get("tools"))
        if not store.update(device_id, name, tools):
            raise Refused(404, "That phone has been removed.")
        log.info("changed %s (%s)", name, device_id)
        return JSONResponse({"ok": True})

    async def remove(request: Request):
        device_id = request.path_params["id"]
        if not store.revoke(device_id):
            raise Refused(404, "That phone has already been removed.")
        log.info("removed %s", device_id)
        await hub.drop_revoked()
        return JSONResponse({"ok": True})

    async def activity(request: Request):
        phone = request.query_params.get("phone") or None
        try:
            before = float(request.query_params["before"]) if "before" in request.query_params else None
        except ValueError:
            raise Refused(400, "That isn't a valid time.") from None
        rows = store.recent_audit(PAGE_SIZE + 1, phone, before)
        return JSONResponse({"more": len(rows) > PAGE_SIZE, "calls": [
            {"at": r["at"], "phone": r["name"], "tool": r["tool"], "outcome": r["outcome"], "ms": r["ms"]}
            for r in rows[:PAGE_SIZE]]})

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
            ]),
        ])
