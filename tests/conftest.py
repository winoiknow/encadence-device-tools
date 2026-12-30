import contextlib
import json
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from device_tools.config import TOOLS, Settings
from device_tools.fake_phone import FakePhone, answer
from device_tools.hub import Hub
from device_tools.server import running
from fake_provider import CLIENT, SECRET, Provider

KEY = "k" * 40
PUBLIC = {"Host": "tools.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@dataclass
class Rig:
    hub: Hub
    mcp_url: str
    phone_url: str
    admin_url: str
    management_url: str = ""

    def paired(self, name="Phone", tools=TOOLS) -> str:
        """Pair a phone directly in the database; returns its token."""
        store = self.hub.store
        return store.redeem_pairing(store.create_pairing(name, tools, 60))[1]

    def phone(self, token=None, respond=answer, **kw) -> FakePhone:
        return FakePhone(self.phone_url, token or self.paired(), respond, **kw)

    async def call(self, tool, code, key=KEY, **args) -> dict:
        """Call a tool the way Hermes does: a real MCP client over HTTP."""
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=30) as http:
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
        base = Settings(mcp_key=KEY, db_path=str(tmp_path / "test.db"), mcp_port=0, phone_port=0, admin_port=0, management_port=0,
                        offline_wait=0.3, drop_grace=0.4, result_timeout=3, sweep_every=0.1)
        async with running(replace(base, **settings)) as (hub, *ports):
            yield Rig(hub, *(f"http://127.0.0.1:{port}" for port in ports))
    return start


class Visitor:
    """A browser on the internet, coming through the reverse proxy. Keeps cookies itself, as they are HTTPS-only."""

    def __init__(self, url, http):
        self.url, self.http, self.cookies = url, http, {}

    async def get(self, path, method="GET", **kw):
        headers = {**PUBLIC, "X-Device-Tools": "admin", "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        r = await self.http.request(method, self.url + path, headers=headers, **kw)
        for line in r.headers.get_list("set-cookie"):
            name, _, value = line.split(";")[0].partition("=")
            self.cookies.pop(name, None)
            if value.strip('"'):
                self.cookies[name] = value
        return r

    async def to_provider(self):
        r = await self.get("/admin/sso/login")
        assert r.status_code == 303, r.text
        return r.headers["location"]

    async def back_from(self, address):
        """Follow the provider's redirect; returns the callback's path."""
        back = urlsplit((await self.http.get(address)).headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == "https://tools.test/admin/sso/callback"
        return f"{back.path}?{back.query}"

    async def sign_in(self):
        """Returns the problem the page is told about, or None."""
        r = await self.get(await self.back_from(await self.to_provider()))
        assert r.status_code == 303 and "__Host-device-tools-sso" not in self.cookies
        return parse_qs(urlsplit(r.headers["location"]).query).get("problem", [None])[0]

    async def inside(self):
        return (await self.get("/admin/api/state")).status_code == 200


@pytest.fixture
def site(rig):
    @contextlib.asynccontextmanager
    async def start(**settings):
        async with Provider().running() as provider, httpx.AsyncClient(timeout=10) as http:
            async with rig(**{**dict(
                    admin_hosts=["127.0.0.1", "tools.test"], trusted_proxies="127.0.0.1", admin_url="https://tools.test",
                    oidc_issuer=provider.issuer, local_admin=False, oidc_client_id=CLIENT, oidc_client_secret=SECRET,
                    oidc_admin_group="phone-admins", oidc_name="Authentik"), **settings}) as r:
                yield r, provider, lambda: Visitor(r.admin_url, http)
    return start
