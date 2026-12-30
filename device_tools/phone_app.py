"""The phone-facing port: pairing, certificates and the phone's WebSocket. This is the only part to publish.

PROTOCOL.md describes the messages.
"""

import asyncio
import json
import logging
import re

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .certificates import BadRequest, CaProblem, Refused, read_request
from .config import TOOLS
from .hub import Connection, Hub, clock_ms
from .limits import RateLimiter

log = logging.getLogger("device-tools.phone")

SESSION_CODE = re.compile(r"[a-z]{3,10}-[a-z]{3,10}-[0-9]{4}")
HELLO_TIMEOUT_S = 10
PAIR_ATTEMPTS_PER_MINUTE = 10
CERTIFICATES_PER_MINUTE = 3
MAX_BODY = 4096


class BadMessage(Exception):
    pass


async def receive(ws: WebSocket) -> dict:
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1005))
    try:
        data = json.loads(message.get("text") or "")
    except (ValueError, RecursionError):
        raise BadMessage("not JSON text") from None
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        raise BadMessage("not an object with a type")
    return data


def label(value) -> str | None:
    """Something the phone says about itself, made safe to show."""
    text = " ".join(value.split())[:60] if isinstance(value, str) else ""
    return text if text and text.isprintable() else None


async def field(request: Request, name: str) -> str | None:
    """One text from the JSON body, or None. Raises BadMessage if the body is too large."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise BadMessage("too large")
    try:
        value = json.loads(body)[name]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return value if isinstance(value, str) else None


def build_phone_app(hub: Hub) -> Starlette:
    settings, store, certificates = hub.settings, hub.store, hub.certificates
    limiter = RateLimiter()

    async def health(request: Request):
        certificates.arrived(request.headers)
        return JSONResponse({"ok": True})

    async def pair(request: Request):
        address = request.client.host if request.client else "?"
        if not limiter.allow(address, PAIR_ATTEMPTS_PER_MINUTE):
            return JSONResponse({"error": "too many attempts; wait a minute"}, 429)
        try:
            code = await field(request, "code")
        except BadMessage as e:
            return JSONResponse({"error": str(e)}, 413)
        if code is None:
            return JSONResponse({"error": "send JSON with a 'code'"}, 400)
        paired = store.redeem_pairing(code)
        if paired is None:
            log.warning("pairing refused for %s: wrong, used or expired code", address)
            return JSONResponse({"error": "wrong, used or expired pairing code"}, 403)
        device, token = paired
        log.info("paired %s (%s)", device.name, device.id)
        return JSONResponse({"device_id": device.id, "name": device.name, "token": token},
                            headers={"Cache-Control": "no-store"})

    def paired_phone(headers):
        scheme, _, token = headers.get("authorization", "").partition(" ")
        return store.device_for_token(token.strip()) if scheme.lower() == "bearer" else None

    async def certificate(request: Request):
        """A phone's first certificate, or the next one. To get the next, it must use the one it has."""
        device = paired_phone(request.headers)
        if device is None:
            return JSONResponse({"error": "unauthorized"}, 401)
        if device.blocked:
            return JSONResponse({"error": "blocked"}, 403)
        if not certificates.on:
            return JSONResponse({"error": "certificates are turned off"}, 404)
        if not limiter.allow(("certificate", device.id), CERTIFICATES_PER_MINUTE):
            return JSONResponse({"error": "too many requests; wait a minute"}, 429)
        try:
            certificates.check(device, request.headers)
            csr = read_request(await field(request, "csr"))
            issued = await certificates.issue(device, csr)
        except BadMessage as e:
            return JSONResponse({"error": str(e)}, 413)
        except BadRequest as e:
            return JSONResponse({"error": str(e)}, 400)
        except Refused as e:
            log.warning("no certificate for %s: %s", device.id, e)
            return JSONResponse({"error": str(e)}, 403)
        except CaProblem as e:
            log.error("no certificate for %s: %s", device.id, e)
            return JSONResponse({"error": "certificates aren't available right now; try again later"}, 503)
        if not store.offer_certificate(device.id, issued.fingerprint, issued.expires):  # removed meanwhile
            return JSONResponse({"error": "unauthorized"}, 401)
        log.info("issued a certificate to %s (%s)", device.name, device.id)
        return JSONResponse({"certificate": issued.chain, "expires_at": int(issued.expires)}, headers={"Cache-Control": "no-store"})

    async def device_socket(ws: WebSocket):
        device = paired_phone(ws.headers)
        if device is None:
            log.warning("connection refused: missing, wrong or revoked token")
            await ws.send_denial_response(JSONResponse({"error": "unauthorized"}, 401))
            return
        try:
            if device.blocked:
                raise Refused("blocked")
            verified = certificates.check(device, ws.headers)
            if settings.mtls == "required" and not verified:
                raise Refused("certificate_required")
        except Refused as e:
            log.warning("connection refused for %s: %s", device.id, e)
            await ws.send_denial_response(JSONResponse({"error": str(e)}, 403))
            return
        device = store.device(device.id) or device  # using a new certificate may just have changed it
        await ws.accept()

        async def close(code, reason):
            await ws.close(code, reason)

        conn = Connection(device.id, ws.send_json, close, verified=verified,
                          certificate=device.cert_fingerprint if verified else None)
        try:
            hello = await asyncio.wait_for(receive(ws), HELLO_TIMEOUT_S)
            offered = hello.get("tools")
            if hello["type"] != "hello" or not isinstance(offered, list):
                raise BadMessage("expected hello with tools")
            conn.tools = frozenset(t for t in offered if isinstance(t, str) and t in TOOLS)
            await ws.send_json({"type": "ready", "device_id": device.id, "name": device.name, "clock_ms": clock_ms(),
                                "tools": [t for t in device.tools if t in conn.tools],
                                "security": {"mtls": settings.mtls, "client_verified": verified,
                                             "request_certificate": certificates.wanted(device, verified)}})
            store.describe(device.id, label(hello.get("model")), label(hello.get("app_version")))
            await hub.connect(conn)
            log.info("%s (%s) connected", device.name, device.id)
            while True:
                await handle(ws, conn, await receive(ws))
        except WebSocketDisconnect:
            pass
        except (BadMessage, TimeoutError) as e:
            log.warning("closing %s: %s", device.id, str(e) or "no hello")
            await hub._close(conn, 1008, str(e) or "no hello")
        finally:
            hub.disconnect(conn)
            log.info("%s disconnected", device.id)

    async def handle(ws: WebSocket, conn: Connection, m: dict):
        match m["type"]:
            case "tool.result":
                result = m.get("result")
                if not (isinstance(m.get("id"), str) and isinstance(result, dict) and isinstance(result.get("ok"), bool)):
                    raise BadMessage("bad tool.result")
                hub.result(conn.device_id, m["id"], result)
            case "conversation.start" | "conversation.end":
                code = m.get("code")
                if not (isinstance(code, str) and SESSION_CODE.fullmatch(code)):
                    raise BadMessage("bad session code")
                if m["type"] == "conversation.end":
                    hub.end_conversation(conn.device_id, code)
                elif hub.start_conversation(conn.device_id, code):
                    await ws.send_json({"type": "conversation.ready", "code": code})
                else:
                    await ws.send_json({"type": "conversation.refused", "code": code, "error": "code in use"})
            case _:
                pass  # a newer app may send more; ignore it

    return Starlette(routes=[
        Route("/health", health),
        Route("/pair", pair, methods=["POST"]),
        Route("/certificate", certificate, methods=["POST"]),
        WebSocketRoute("/device", device_socket),
    ])
