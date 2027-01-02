"""Runs all ports in one process."""

import asyncio
import contextlib
import logging
import signal

import uvicorn

from .admin_app import build_admin_app
from .config import Settings
from .hub import Hub
from .management import build_management_app
from .mcp_app import build_mcp_app
from .phone_app import build_phone_app
from .store import Store

log = logging.getLogger("device-tools")

MAX_PHONE_MESSAGE = 64 * 1024
MAX_PICTURE_MESSAGE = 2 * 1024 * 1024  # only needed for whole tasks


class _Server(uvicorn.Server):
    """Signals are handled once for all servers, in run()."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


@contextlib.asynccontextmanager
async def running(settings: Settings):
    """Start everything; yields (hub, mcp port, phone port, admin port), and the management port if it's on. Port 0 picks a free one, for tests."""
    store = Store(settings.db_path)
    hub = Hub(settings, store)
    common = dict(access_log=False, log_config=None, timeout_graceful_shutdown=5)
    proxied = dict(proxy_headers=bool(settings.trusted_proxies), forwarded_allow_ips=settings.trusted_proxies or None)
    servers = [
        _Server(uvicorn.Config(build_mcp_app(hub), host=settings.listen_host, port=settings.mcp_port, **common)),
        _Server(uvicorn.Config(
            build_phone_app(hub), host=settings.phone_listen_host, port=settings.phone_port, ws="websockets-sansio",
            ws_max_size=MAX_PICTURE_MESSAGE if settings.gui_model_url else MAX_PHONE_MESSAGE,
            ws_ping_interval=20, ws_ping_timeout=20,
            **proxied, **common)),
        _Server(uvicorn.Config(build_admin_app(hub), host=settings.admin_listen_host, port=settings.admin_port,
                               **proxied, **common)),
    ]
    if settings.unified:
        servers.append(_Server(uvicorn.Config(build_management_app(hub), host=settings.management_listen_host,
                                              port=settings.management_port, **common)))
    upkeep = [asyncio.create_task(hub.sweep_forever()), asyncio.create_task(hub.ca_check.forever())]
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    try:
        while not all(s.started for s in servers):
            if any(t.done() for t in tasks):
                raise SystemExit("couldn't start; is a port already in use?")
            await asyncio.sleep(0.02)
        yield hub, *(s.servers[0].sockets[0].getsockname()[1] for s in servers)
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        background = [*upkeep, *hub._tasks]
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        store.close()


async def run(settings: Settings):
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: loop.call_soon_threadsafe(stop.set))
    async with running(settings) as (_, mcp_port, phone_port, admin_port, *management):
        log.info("ready: MCP on %s:%d, phones on %s:%d, admin page on %s:%d", settings.listen_host, mcp_port,
                 settings.phone_listen_host, phone_port, settings.admin_listen_host, admin_port)
        if management:
            log.info("management API on %s:%d", settings.management_listen_host, management[0])
        await stop.wait()
