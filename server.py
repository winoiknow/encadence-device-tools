"""Phase 0 probe: a dummy device-tools MCP server.

Answers two questions before the real server is built:
  1. Does Hermes call MCP tools and speak their results?
  2. Does it copy the per-conversation session code exactly?

It has one fake tool, show_map, and never contacts a phone. State is in memory only.
"""

import hmac
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass

import uvicorn
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

log = logging.getLogger("device-tools")

PORT = 8770
SESSION_TTL_S = 30 * 60
WORDS_A = "amber brisk calm coral dusty eager fern gentle hazel ivory jolly lunar mellow noble olive quiet".split()
WORDS_B = "badger comet dolphin falcon fox harbor island lantern maple otter pebble raven river tiger walnut willow".split()
OUTCOMES = {
    "opened": {"ok": True, "status": "opened"},
    "cancelled": {"ok": False, "error": "cancelled by user"},
    "locked": {"ok": True, "status": "waiting_for_unlock"},
}


@dataclass
class Session:
    expires: float
    outcome: str


class Sessions:
    """Live session codes. The real server will map each one to the phone that registered it."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._live: dict[str, Session] = {}

    def create(self, outcome: str = "opened", ttl: float = SESSION_TTL_S) -> str:
        now = self._clock()
        self._live = {c: s for c, s in self._live.items() if s.expires > now}
        while True:
            code = f"{secrets.choice(WORDS_A)}-{secrets.choice(WORDS_B)}-{secrets.randbelow(9000) + 1000}"
            if code not in self._live:
                break
        self._live[code] = Session(now + ttl, outcome)
        return code

    def find(self, code: str) -> Session | None:
        session = self._live.get(code)
        return session if session and session.expires > self._clock() else None


sessions = Sessions()
calls: deque[dict] = deque(maxlen=5000)
mcp = MCPServer("phone")


@mcp.tool()
def show_map(session_code: str, query: str) -> dict[str, object]:
    """Show a place, address or search on the user's phone in their maps app.

    session_code: the phone session code given at the start of this conversation, copied exactly.
    query: the place, address or search to show.
    """
    session = sessions.find(session_code)
    calls.append({"tool": "show_map", "session_code": session_code, "query": query, "accepted": session is not None})
    if session is None:
        # No fallback to another phone, ever. Codes aren't secrets on their own, so log what was sent.
        log.warning("show_map REFUSED: unknown or expired session code %r", session_code)
        return {"ok": False, "error": "unknown or expired session code"}
    log.info("show_map accepted: code %s, query %r -> %s", session_code, query, session.outcome)
    return OUTCOMES[session.outcome]


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> Response:
    return JSONResponse({"ok": True})


@mcp.custom_route("/sessions", methods=["POST"])
async def new_session(request: Request) -> Response:
    """Stand-in for the phone registering a code when a conversation starts."""
    outcome = request.query_params.get("outcome", "opened")
    if outcome not in OUTCOMES:
        return JSONResponse({"error": f"outcome must be one of {', '.join(OUTCOMES)}"}, 400)
    return JSONResponse({"session_code": sessions.create(outcome), "expires_in": SESSION_TTL_S})


@mcp.custom_route("/calls", methods=["GET"])
async def recent_calls(_: Request) -> Response:
    return JSONResponse(list(calls))


class RequireKey:
    """Every path except /health needs the key. Never logs the key that was sent."""

    def __init__(self, app, key: str):
        self.app, self.key = app, key.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            header = dict(scope["headers"]).get(b"authorization", b"")
            scheme, _, given = header.partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(given.strip(), self.key):
                log.warning("rejected %s %s: %s", scope["method"], scope["path"],
                            "wrong key" if header else "no Authorization header")
                await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_app(key: str, allowed_hosts: list[str]):
    if len(key) < 32:
        raise SystemExit("DEVICE_TOOLS_KEY must be at least 32 characters (try: openssl rand -hex 32)")
    hosts = [h for name in allowed_hosts for h in (name, f"{name}:*")]
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )
    return RequireKey(app, key)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    names = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",") if h.strip()]
    # Localhost unless told otherwise; the Docker image sets 0.0.0.0 and compose.yaml picks the address.
    host = os.environ.get("LISTEN_HOST", "127.0.0.1")
    uvicorn.run(build_app(os.environ.get("DEVICE_TOOLS_KEY", ""), names), host=host, port=PORT, access_log=False)
