"""The internal port: the MCP server Hermes uses. Never publish it."""

import hmac
import logging
import re
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from .hub import Hub
from .store import Assistant

log = logging.getLogger("device-tools.mcp")

# Optional so that a model can just make the call: Hermes' phone-session plugin fills the code in.
Code = Annotated[str, Field(max_length=64, description=(
    "Leave this out; it is filled in for you. Only if your instructions give a phone session code, copy the "
    "latest one exactly."))]
Text = Annotated[str, Field(min_length=1, max_length=500)]
Result = dict[str, object]

# Hermes can mask phone numbers ("+1555…0100"). Dialing what's left could reach a stranger.
NUMBER = re.compile(r"(?!.*\.\.)\+?[0-9 ().-]*[0-9][0-9 ().-]*")
MASKED = re.compile(r"[0-9].*(\u2026|\.\.|\*)|(\u2026|\.\.|\*).*[0-9]")
BAD_NUMBER = {"ok": False, "error": "that number is incomplete or not a number; use the contact's name instead"}

LOOKUP = ToolAnnotations(read_only_hint=True)
ACTION = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)


def build_mcp(hub: Hub) -> MCPServer:
    mcp = MCPServer("phone", instructions=(
        "Tools that act on the user's own phone. Report what the result says: only say something was done if "
        "'ok' is true, and give the reason if it is false."))

    async def call(ctx: Context, code: str, tool: str, args: dict) -> Result:
        return await hub.call(ctx.request_context.request.state.assistant, code, tool, args)

    @mcp.tool(annotations=LOOKUP)
    async def lookup_contact(ctx: Context, query: Text, session_code: Code = "") -> Result:
        """Find people in the phone's contacts. Use it when a name could mean several people; place_call and
        send_sms can look up a clear name by themselves."""
        return await call(ctx, session_code, "lookup_contact", {"query": query})

    @mcp.tool(annotations=ACTION)
    async def place_call(ctx: Context, name: Text | None = None, number: Text | None = None, session_code: Code = "") -> Result:
        """Call someone from the user's phone. Give the contact's name as the user said it, or a number only if
        the user or lookup_contact gave it. The phone shows a short countdown so the user can cancel; no need
        to ask for confirmation first."""
        if not (name or number):
            return {"ok": False, "error": "give a name or a number"}
        if name and not number and NUMBER.fullmatch(name):
            name, number = None, name  # dictated numbers sometimes arrive as the name
        if (number and not NUMBER.fullmatch(number)) or (name and MASKED.search(name)):
            return BAD_NUMBER
        return await call(ctx, session_code, "place_call", _given(name=name, number=number))

    @mcp.tool(annotations=ACTION)
    async def send_sms(ctx: Context, to: Text, body: Annotated[str, Field(min_length=1, max_length=1600)],
                       session_code: Code = "") -> Result:
        """Send a text message from the user's phone. 'to' is a contact's name as the user said it, or a number.
        'body' must be what the user told you to say. If they haven't told you, don't call this and don't make up
        a message. Reply to the user with "What should it say?" instead, and wait for their answer.
        The phone shows a short countdown so the user can cancel."""
        if MASKED.search(to):
            return BAD_NUMBER
        return await call(ctx, session_code, "send_sms", {"to": to, "body": body})

    @mcp.tool(annotations=ACTION)
    async def music_control(ctx: Context, action: Literal["play", "pause", "next", "previous"], session_code: Code = "") -> Result:
        """Control whatever is playing on the user's phone."""
        return await call(ctx, session_code, "music_control", {"action": action})

    @mcp.tool(annotations=ACTION)
    async def navigate(ctx: Context, destination: Text, session_code: Code = "") -> Result:
        """Start directions to a place or address on the user's phone."""
        return await call(ctx, session_code, "navigate", {"destination": destination})

    @mcp.tool(annotations=ACTION)
    async def show_map(ctx: Context, query: Text | None = None,
                       latitude: Annotated[float, Field(ge=-90, le=90)] | None = None,
                       longitude: Annotated[float, Field(ge=-180, le=180)] | None = None,
                       session_code: Code = "") -> Result:
        """Show a place, address or search on the user's phone in their maps app, without starting directions.
        For nearby places, find the place first and pass its coordinates, with its name as the query."""
        if (latitude is None) != (longitude is None) or (latitude is None and not query):
            return {"ok": False, "error": "give a query, or both latitude and longitude"}
        return await call(ctx, session_code, "show_map", _given(query=query, latitude=latitude, longitude=longitude))

    @mcp.tool(annotations=ACTION)
    async def open_url(ctx: Context, url: Annotated[str, Field(max_length=2000, pattern=r"^[Hh][Tt][Tt][Pp][Ss]?://")],
                       session_code: Code = "") -> Result:
        """Open a web page in the browser on the user's phone. Use it when the user asks to see or open a page,
        not to look something up yourself."""
        return await call(ctx, session_code, "open_url", {"url": url})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request):
        return JSONResponse({"ok": True})

    return mcp


def _given(**args) -> dict:
    return {k: v for k, v in args.items() if v is not None}


class RequireKey:
    """Every path except /health needs an assistant's own key or the shared one. Never logs the key that was sent."""

    def __init__(self, app, hub: Hub):
        self.app, self.store, self.shared = app, hub.store, hub.settings.mcp_key.encode()

    def _allowed(self, scheme: bytes, key: bytes) -> tuple[bool, Assistant | None]:
        if scheme.lower() != b"bearer" or not key:
            return False, None
        if self.shared and hmac.compare_digest(key, self.shared):
            return True, None
        assistant = self.store.assistant_for_key(key.decode("latin-1"))
        if assistant:
            self.store.assistant_seen(assistant)
        return assistant is not None, assistant

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            header = dict(scope["headers"]).get(b"authorization", b"")
            scheme, _, given = header.partition(b" ")
            allowed, assistant = self._allowed(scheme, given.strip())
            if not allowed:
                log.warning("refused %s %s: %s", scope["method"], scope["path"],
                            "wrong key" if header else "no Authorization header")
                await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                return
            scope = {**scope, "state": {**scope.get("state", {}), "assistant": assistant}}
        await self.app(scope, receive, send)


def build_mcp_app(hub: Hub):
    hosts = [h for name in hub.settings.allowed_hosts for h in (name, f"{name}:*")]
    app = build_mcp(hub).streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts))
    return RequireKey(app, hub)
