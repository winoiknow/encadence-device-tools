"""Settings, read from the environment (see .env.example)."""

import os
from dataclasses import dataclass, field

# Every tool the phone app offers. The names match the app's ToolRouter.
TOOLS = ("lookup_contact", "place_call", "send_sms", "music_control", "navigate", "show_map", "open_url")


@dataclass(frozen=True)
class Settings:
    mcp_key: str
    db_path: str = "/data/device-tools.db"
    listen_host: str = "127.0.0.1"        # MCP port
    phone_listen_host: str = "127.0.0.1"  # phone port
    mcp_port: int = 8770
    phone_port: int = 8771
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    trusted_proxies: str = ""
    public_url: str = ""
    mtls: str = "off"

    # Timings, in seconds.
    start_within: float = 10       # the phone must start a call within this, or drop it
    result_timeout: float = 45     # keep below the MCP client's own timeout (60 in the README)
    offline_wait: float = 5        # a phone changing networks gets this long to come back
    drop_grace: float = 8          # after a drop mid-call, time to reconnect and report the result
    conversation_grace: float = 60  # a slow call may arrive just after the conversation ends
    code_lifetime: float = 24 * 3600
    pairing_lifetime: float = 10 * 60
    audit_lifetime: float = 90 * 24 * 3600
    sweep_every: float = 5

    def __post_init__(self):
        if len(self.mcp_key) < 32:
            raise SystemExit("DEVICE_TOOLS_KEY must be at least 32 characters (try: openssl rand -hex 32)")
        if self.mtls != "off":
            # Refuse rather than pretend: nothing checks phone certificates until Phase 6.
            raise SystemExit(f"MTLS={self.mtls} isn't available yet; only 'off' is")


def db_path() -> str:
    return os.environ.get("DB_PATH", Settings.db_path)


def from_env() -> Settings:
    env = os.environ.get
    return Settings(
        mcp_key=env("DEVICE_TOOLS_KEY", ""),
        db_path=db_path(),
        listen_host=env("LISTEN_HOST", "127.0.0.1"),
        phone_listen_host=env("PHONE_LISTEN_HOST") or env("LISTEN_HOST", "127.0.0.1"),
        allowed_hosts=[h.strip() for h in env("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",") if h.strip()],
        trusted_proxies=env("TRUSTED_PROXIES", "").strip(),
        public_url=env("PUBLIC_URL", "").rstrip("/"),
        mtls=env("MTLS", "off").strip().lower() or "off",
    )
