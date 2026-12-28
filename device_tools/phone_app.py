"""The phone-facing port: pairing and the phone's WebSocket. This is the only part to publish.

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

from .config import TOOLS
from .hub import Connection, Hub, clock_ms
from .limits import RateLimiter

log = logging.getLogger("device-tools.phone")

SESSION_CODE = re.compile(r"[a-z]{3,10}-[a-z]{3,10}-[0-9]{4}")
HELLO_TIMEOUT_S = 10
PAIR_ATTEMPTS_PER_MINUTE = 10
MAX_PAIR_BODY = 4096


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


def build_phone_app(hub: Hub) -> Starlette:
    settings, store = hub.settings, hub.store
    limiter = RateLimiter()

    async def health(_: Request):
        return JSONResponse({"ok": True})

    async def pair(request: Request):
        address = request.client.host if request.client else "?"
        if not limiter.allow(address, PAIR_ATTEMPTS_PER_MINUTE):
            return JSONResponse({"error": "too many attempts; wait a minute"}, 429)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_PAIR_BODY:
                return JSONResponse({"error": "too large"}, 413)
        try:
            code = json.loads(body)["code"]
        except (ValueError, KeyError, TypeError, RecursionError):
            code = None
        if not isinstance(code, str):
            return JSONResponse({"error": "send JSON with a 'code'"}, 400)
        paired = store.redeem_pairing(code)
        if paired is None:
            log.warning("pairing refused for %s: wrong, used or expired code", address)
            return JSONResponse({"error": "wrong, used or expired pairing code"}, 403)
        device, token = paired
        log.info("paired %s (%s)", device.name, device.id)
        return JSONResponse({"device_id": device.id, "name": device.name, "token": token},
                            headers={"Cache-Control": "no-store"})

    async def device_socket(ws: WebSocket):
        scheme, _, token = ws.headers.get("authorization", "").partition(" ")
        device = store.device_for_token(token.strip()) if scheme.lower() == "bearer" else None
        if device is None:
            log.warning("connection refused: missing, wrong or revoked token")
            await ws.send_denial_response(JSONResponse({"error": "unauthorized"}, 401))
            return
        await ws.accept()

        async def close(code, reason):
            await ws.close(code, reason)

        conn = Connection(device.id, ws.send_json, close)
        try:
            hello = await asyncio.wait_for(receive(ws), HELLO_TIMEOUT_S)
            offered = hello.get("tools")
            if hello["type"] != "hello" or not isinstance(offered, list):
                raise BadMessage("expected hello with tools")
            conn.tools = frozenset(t for t in offered if isinstance(t, str) and t in TOOLS)
            await ws.send_json({"type": "ready", "device_id": device.id, "name": device.name, "clock_ms": clock_ms(),
                                "tools": [t for t in device.tools if t in conn.tools],
                                "security": {"mtls": settings.mtls, "client_verified": False}})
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
        WebSocketRoute("/device", device_socket),
    ])
