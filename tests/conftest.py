import contextlib
import json
from dataclasses import dataclass, replace

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from device_tools.config import TOOLS, Settings
from device_tools.fake_phone import FakePhone, answer
from device_tools.hub import Hub
from device_tools.server import running

KEY = "k" * 40


@pytest.fixture
def anyio_backend():
    return "asyncio"


@dataclass
class Rig:
    hub: Hub
    mcp_url: str
    phone_url: str
    admin_url: str

    def paired(self, name="Phone", tools=TOOLS) -> str:
        """Pair a phone directly in the database; returns its token."""
        store = self.hub.store
        return store.redeem_pairing(store.create_pairing(name, tools, 60))[1]

    def phone(self, token=None, respond=answer, **kw) -> FakePhone:
        return FakePhone(self.phone_url, token or self.paired(), respond, **kw)

    async def call(self, tool, code, **args) -> dict:
        """Call a tool the way Hermes does: a real MCP client over HTTP."""
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}, timeout=30) as http:
            async with streamable_http_client(f"{self.mcp_url}/mcp", http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, {"session_code": code, **args})
                    text = result.content[0].text
                    return {"invalid": text} if result.is_error else json.loads(text)


@pytest.fixture
def rig(tmp_path):
    @contextlib.asynccontextmanager
    async def start(**settings):
        base = Settings(mcp_key=KEY, db_path=str(tmp_path / "test.db"), mcp_port=0, phone_port=0, admin_port=0,
                        offline_wait=0.3, drop_grace=0.4, result_timeout=3, sweep_every=0.1)
        async with running(replace(base, **settings)) as (hub, *ports):
            yield Rig(hub, *(f"http://127.0.0.1:{port}" for port in ports))
    return start
