"""The link inside a pairing QR code. PROTOCOL.md describes it."""

from urllib.parse import quote


def pairing_link(server: str, code: str) -> str:
    return f"voiceassistant://pair?server={quote(server, safe='')}&code={code}"
