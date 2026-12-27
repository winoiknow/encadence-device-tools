# Device Tools Server

**Status: Phase 0 is done; Phase 1 is next.** This is a dummy server that checks whether Hermes can call phone tools through MCP
and copy a session code correctly. It has one fake tool, `show_map`, and never contacts a phone.
See [PLAN.md](PLAN.md) for where this is going.

## 1. Start the server

On a Docker host that Hermes can reach:

```sh
cp .env.example .env     # then set DEVICE_TOOLS_KEY, BIND_ADDR and ALLOWED_HOSTS
docker compose up -d --build
curl http://<server>:8770/health
```

Keep it on the internal network; don't add it to NPMPlus. This version uses plain HTTP, so the key
isn't encrypted on the wire.

## 2. Connect Hermes

Add `DEVICE_TOOLS_KEY=<the same key>` to `~/.hermes/.env`, and this to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  phone:
    url: "http://<server>:8770/mcp"
    headers:
      Authorization: "Bearer ${DEVICE_TOOLS_KEY}"
    timeout: 60
```

Check it with `hermes mcp test phone`, which should list `show_map`. Then restart Hermes or use
`/reload mcp`. If the tool shows there but not in conversations, look at `platform_toolsets` in the
config: the platform your realtime server uses must not have `no_mcp`, and if its list names any MCP
servers, `phone` must be one of them.

## 3. Test many codes automatically

`copy_test.py` talks to Hermes' API directly, gives it a new code each time, and counts exact copies.
Settings are listed at the top of the file. It needs only Python.

```sh
python copy_test.py 20
```

Each try is a real Hermes conversation, so it uses model time, and Hermes may remember them. If Hermes
still has the old phone skill, it can't reach the phone from here because no webhook address is given.

## 4. Test by voice

1. Get a code (it lasts 30 minutes):
   ```sh
   curl -X POST -H "Authorization: Bearer $DEVICE_TOOLS_KEY" http://<server>:8770/sessions
   ```
2. In the voice assistant's settings, turn off **Device tools server** so Hermes can't use the old webhook,
   and add this line to **Standing instructions**, then save:
   `Phone session code for this conversation: <code>`
3. Ask Skylar to show you a place on the map. No map will open, but Skylar should say it did.
4. Watch `docker compose logs -f` for `accepted` or `REFUSED`.
5. Get another code with `/sessions?outcome=cancelled`, swap it in and ask again. Skylar should say it
   was cancelled.
6. Afterwards, remove the line and turn **Device tools server** back on.

## What the results mean

| Result | Next step |
|---|---|
| Right code nearly every time | Go on to Phase 1 as planned |
| `WRONG CODE` | Try a simpler code format, or have Hermes attach the conversation ID itself |
| `NO CALL` | Hermes isn't seeing the tool, is using the old skill, or is claiming success without acting |

## Development

```sh
pip install -r requirements-dev.txt
python -m pytest
```
