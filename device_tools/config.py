"""Settings, read from the environment (see .env.example)."""

import os
from dataclasses import dataclass, field

# Every tool the phone app offers. The names match the app's ToolRouter.
TOOLS = ("lookup_contact", "place_call", "send_sms", "music_control", "navigate", "show_map", "open_url",
         "open_app", "set_alarm", "set_timer", "set_volume", "flashlight", "calendar_events", "add_calendar_event",
         "read_notifications", "reply_to_notification", "read_screen", "control_screen")


@dataclass(frozen=True)
class Settings:
    mcp_key: str = field(default="", repr=False)  # shared by every assistant without its own, and may use every phone
    db_path: str = "/data/device-tools.db"
    listen_host: str = "127.0.0.1"        # MCP port
    phone_listen_host: str = "127.0.0.1"  # phone port
    admin_listen_host: str = "127.0.0.1"  # admin page port
    mcp_port: int = 8770
    phone_port: int = 8771
    admin_port: int = 8772
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    admin_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    trusted_proxies: str = ""
    public_url: str = ""

    # Phone certificates.
    mtls: str = "off"           # "optional" also lets in phones without one, "required" doesn't
    proxy_secret: str = field(default="", repr=False)  # the reverse proxy proves itself with it
    ca_url: str = ""            # step-ca
    ca_roots: str = ""          # file with the root certificates to trust it by
    ca_provisioner: str = "device-tools"
    ca_key_file: str = ""       # the provisioner's private key

    # The enCadence console manages this server through its own port, and people sign in there instead of here.
    unified: bool = False
    management_key: str = field(default="", repr=False)
    management_listen_host: str = "127.0.0.1"
    management_port: int = 8773

    # Autopilot: whole tasks on the phone, done by a small model at home. Experimental, and off without an address.
    gui_model_url: str = ""
    gui_model_key: str = field(default="", repr=False)

    local_admin: bool = True    # whether the built-in admin's password works

    # Single sign-on for the admin page.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = field(default="", repr=False)
    oidc_admin_group: str = ""  # its members are admins
    oidc_user_group: str = ""   # its members may ask an admin for access
    oidc_name: str = "single sign-on"  # for the button
    admin_url: str = ""         # the admin page's address without /admin, for the redirect

    # Timings, in seconds.
    start_within: float = 10       # the phone must start a call within this, or drop it
    result_timeout: float = 45     # keep below the MCP client's own timeout (60 in the README)
    task_answer_within: float = 45  # a task that takes longer is waited for again; keep below the MCP client's timeout too
    task_limit: float = 240
    task_abandoned_after: float = 20  # the assistant needs a moment before it waits again
    task_pause: float = 1.5
    gui_model_timeout: float = 60
    offline_wait: float = 5        # a phone changing networks gets this long to come back
    drop_grace: float = 8          # after a drop mid-call, time to reconnect and report the result
    conversation_grace: float = 60  # a slow call may arrive just after the conversation ends
    code_lifetime: float = 24 * 3600
    pairing_lifetime: float = 10 * 60
    audit_lifetime: float = 90 * 24 * 3600
    sweep_every: float = 5
    check_ca_every: float = 60     # also how soon a certificate revoked at the CA stops working
    renew_before: float = 30 * 24 * 3600  # a phone gets a new certificate this long before the old one expires

    def __post_init__(self):
        if self.mcp_key and len(self.mcp_key) < 32:
            raise SystemExit("DEVICE_TOOLS_KEY must be empty or at least 32 characters (try: openssl rand -hex 32)")
        if self.gui_model_url and not self.gui_model_url.startswith(("http://", "https://")):
            raise SystemExit("GUI_MODEL_URL must start with http:// or https://")
        if self.unified and len(self.management_key) < 32:
            raise SystemExit("UNIFIED_SYSTEM_ACCESS needs MANAGEMENT_API_KEY, at least 32 characters (try: openssl rand -hex 32)")
        if self.oidc_issuer and not self.oidc_issuer.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise SystemExit("OIDC_ISSUER must start with https://")
        if self.mtls not in ("off", "optional", "required"):
            raise SystemExit("MTLS must be off, optional or required")
        if self.mtls != "off":
            if len(self.proxy_secret) < 32:
                raise SystemExit("MTLS needs MTLS_PROXY_SECRET, at least 32 characters (try: openssl rand -hex 32)")
            if not self.ca_url.startswith(("https://", "http://127.0.0.1:")):
                raise SystemExit("MTLS needs CA_URL, starting with https://")
            if not (self.ca_roots and self.ca_key_file):
                raise SystemExit("MTLS needs CA_ROOTS and CA_KEY_FILE")


def db_path() -> str:
    return os.environ.get("DB_PATH", Settings.db_path)


def _hosts(text: str) -> list[str]:
    return [h.strip() for h in text.split(",") if h.strip()]


def _switch(name: str, default: bool) -> bool:
    text = os.environ.get(name, "").strip().lower()
    if text in ("", "true", "false"):
        return text == "true" if text else default
    raise SystemExit(f"{name} must be True or False")


def _port(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        raise SystemExit(f"{name} must be a port number") from None


def from_env() -> Settings:
    env = os.environ.get
    return Settings(
        mcp_key=env("DEVICE_TOOLS_KEY", "").strip(),
        db_path=db_path(),
        listen_host=env("LISTEN_HOST", "127.0.0.1"),
        phone_listen_host=env("PHONE_LISTEN_HOST") or env("LISTEN_HOST", "127.0.0.1"),
        admin_listen_host=env("ADMIN_LISTEN_HOST") or env("LISTEN_HOST", "127.0.0.1"),
        allowed_hosts=_hosts(env("ALLOWED_HOSTS", "127.0.0.1,localhost")),
        admin_hosts=["127.0.0.1", "localhost", *_hosts(env("ADMIN_HOSTS", ""))],
        trusted_proxies=env("TRUSTED_PROXIES", "").strip(),
        public_url=env("PUBLIC_URL", "").rstrip("/"),
        admin_url=(env("ADMIN_URL") or env("PUBLIC_URL", "")).rstrip("/"),
        unified=_switch("UNIFIED_SYSTEM_ACCESS", default=False),
        management_key=env("MANAGEMENT_API_KEY", "").strip(),
        management_listen_host=env("MANAGEMENT_LISTEN_HOST", "").strip() or "127.0.0.1",
        management_port=_port("MANAGEMENT_PORT", Settings.management_port),
        gui_model_url=env("GUI_MODEL_URL", "").strip().rstrip("/").removesuffix("/v1"),
        gui_model_key=env("GUI_MODEL_KEY", "").strip(),
        # Without single sign-on it's the only way in, so on unless turned off.
        local_admin=_switch("LOCAL_ADMIN_LOGON", default=not env("OIDC_ISSUER", "").strip()),
        oidc_issuer=env("OIDC_ISSUER", "").strip(),
        oidc_client_id=env("OIDC_CLIENT_ID", "").strip(),
        oidc_client_secret=env("OIDC_CLIENT_SECRET", "").strip(),
        oidc_admin_group=env("OIDC_ADMIN_GROUP", "").strip(),
        oidc_user_group=env("OIDC_USER_GROUP", "").strip(),
        oidc_name=env("OIDC_NAME", "").strip() or "single sign-on",
        mtls=env("MTLS", "off").strip().lower() or "off",
        proxy_secret=env("MTLS_PROXY_SECRET", "").strip(),
        ca_url=env("CA_URL", "").strip().rstrip("/"),
        ca_roots=env("CA_ROOTS", "").strip(),
        ca_provisioner=env("CA_PROVISIONER", "").strip() or Settings.ca_provisioner,
        ca_key_file=env("CA_KEY_FILE", "").strip(),
    )
