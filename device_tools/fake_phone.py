"""A pretend phone for testing: pairs, opens a conversation, prints tool calls and answers them.

  python -m device_tools.fake_phone http://127.0.0.1:8771 PAIRING-CODE
"""

import asyncio
import json
import secrets
import sys
import urllib.request

import websockets

from .config import TOOLS

WORDS = "amber brisk calm coral fern hazel ivory lunar maple noble olive otter raven river tiger willow".split()


def new_code() -> str:
    return f"{secrets.choice(WORDS)}-{secrets.choice(WORDS)}-{secrets.randbelow(9000) + 1000}"


def answer(tool: str, args: dict) -> dict:
    """The same shapes the app's ToolRouter returns."""
    match tool:
        case "lookup_contact":
            return {"ok": True, "matches": [{"name": args["query"], "number": "+15550100", "type": "Mobile"}]}
        case "place_call":
            return {"ok": True, "dialed": args.get("number", "+15550100")}
        case "send_sms":
            return {"ok": True, "to": args["to"]}
        case "calendar_events":
            return {"ok": True, "now": "2027-01-01T12:00 Fri", "events": [{"title": "Dentist", "start": "2027-01-01T15:00 Fri", "end": "2027-01-01T15:30 Fri"}]}
        case "read_notifications":
            return {"ok": True, "notifications": [{"id": "0123456789ab", "app": "Messages", "title": "Mom", "text": "Dinner at 7?", "can_reply": True}]}
        case "read_screen":
            return {"ok": True, "screens": [{"app": "Browser", "address": "example.org/bread", "text": "Bake for 40 minutes"}]}
        case "control_screen" if args["action"] == "look":
            return {"ok": True, "app": "Contacts", "can_tap": ["Search", "New contact"], "picture": "/9j/2Q=="}
        case "control_screen":
            return {"ok": True, "app": "Contacts", "can_tap": ["Search", "New contact"]}
        case "navigate" | "show_map" | "open_url" | "open_app":
            return {"ok": True, "status": "opened"}
        case _:
            return {"ok": True}


class FakePhone:
    def __init__(self, url: str, token: str, respond=answer, tools=TOOLS, model="Simulated phone", headers=None):
        self.url, self.token, self.respond, self.tools, self.model = url, token, respond, tools, model
        self.headers = headers or {}
        self.calls: list[dict] = []
        self.code = new_code()

    @staticmethod
    def pair(url: str, code: str) -> dict:
        request = urllib.request.Request(f"{url}/pair", json.dumps({"code": code}).encode(),
                                         {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as r:
            return json.load(r)

    async def __aenter__(self):
        self.ws = await websockets.connect(self.url.replace("http", "ws", 1) + "/device",
                                           additional_headers={**self.headers, "Authorization": f"Bearer {self.token}"})
        await self.send(type="hello", app_version="fake", model=self.model, tools=list(self.tools))
        self.ready = json.loads(await self.ws.recv())
        await self.send(type="conversation.start", code=self.code)
        self.started = json.loads(await self.ws.recv())
        self.task = asyncio.create_task(self._listen())
        return self

    async def __aexit__(self, *_):
        await self.ws.close()
        await asyncio.gather(self.task, return_exceptions=True)

    async def send(self, **message):
        await self.ws.send(json.dumps(message))

    async def _listen(self):
        """Runs until the connection closes, for whatever reason."""
        try:
            async for text in self.ws:
                m = json.loads(text)
                if m["type"] == "tool.call":
                    self.calls.append(m)
                    result = self.respond(m["tool"], m["args"])
                    if result is not None:
                        await self.send(type="tool.result", id=m["id"], result=result)
        except websockets.ConnectionClosed:
            pass


async def main(url: str, pairing_code: str):
    paired = await asyncio.to_thread(FakePhone.pair, url, pairing_code)

    def show(tool, args):
        print(f"{tool} {args}", flush=True)
        return answer(tool, args)

    async with FakePhone(url, paired["token"], show) as phone:
        print(f"Connected as {paired['name']}.\nPhone session code for this conversation: {phone.code}", flush=True)
        await phone.task
        print(f"Disconnected: {phone.ws.close_code} {phone.ws.close_reason}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    try:
        asyncio.run(main(sys.argv[1].rstrip("/"), sys.argv[2]))
    except KeyboardInterrupt:
        pass
