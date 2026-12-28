# Device Tools Server

Lets a [Hermes](https://hermes-agent.nousresearch.com/) agent use tools on phones running the
[GrapheneOS voice assistant](https://github.com/winoiknow/android-assistant-grapheneos), without a VPN.
Phones connect out to this server; Hermes reaches it through MCP.

**Status: the server works with a simulated phone (Phase 1). The Android app can't use it yet.**
[PLAN.md](PLAN.md) has the design and phases, and [PROTOCOL.md](PROTOCOL.md) what the app must do.

Tools: `lookup_contact`, `place_call`, `send_sms`, `music_control`, `navigate`, `show_map`, `open_url`.

## Run it

```sh
cp .env.example .env     # then fill it in
docker compose up -d --build
```

| Port | For | Publish it? |
|---|---|---|
| 8770 | Hermes (MCP) | **Never.** Internal network only; it uses plain HTTP. |
| 8771 | Phones | Yes, through NPMPlus with HTTPS and WebSockets on |

Phones, session codes and the audit log are in the `data` volume.

## Connect Hermes

Add `DEVICE_TOOLS_KEY=<the same key>` to the profile's `.env`, and this to its `config.yaml`, then
restart the Hermes gateway:

```yaml
mcp_servers:
  phone:
    url: "http://<server>:8770/mcp"
    headers:
      Authorization: "Bearer ${DEVICE_TOOLS_KEY}"
    timeout: 60
```

`hermes -p <profile> mcp test phone` should list the seven tools.

Then add the [phone-session](https://github.com/winoiknow/hermes-phone-session) plugin to the same profile. It
fills in each conversation's session code. Without it the model has to copy the code itself, and sometimes
says the phone isn't connected when it is.

## Manage phones

These work while the server runs. Put `docker compose exec device-tools python -m device_tools` before each:

| Command | What it does |
|---|---|
| `add-phone "Eric's Pixel"` | Makes a one-time pairing code, and a QR code if `PUBLIC_URL` is set |
| `add-phone "Kid's phone" --tools navigate,show_map` | The same, with only some tools |
| `phones` | Lists phones: ID, name, online or last seen, tools |
| `allow <id> navigate,show_map` | Changes a phone's tools at once; also `all` or `none` |
| `revoke <id>` | Removes a phone and disconnects it |
| `audit` | Shows recent calls: phone, tool, outcome and time taken |

The audit log and server log never hold contacts, numbers, messages or places. Audit records are kept
for 90 days.

## Limits

- 30 calls a minute for each phone, of which 5 phone calls and 5 texts.
- A call is refused if the phone is offline; nothing is saved for later.
- If a phone drops out mid-call, Hermes is told the outcome is unknown and not to try again.
- mTLS (checking phone certificates) isn't built yet. The server refuses to start if it's turned on.

## Development

```sh
pip install -r requirements-dev.txt
python -m pytest -n 4
```

To try it without a phone, pair the simulated one. It prints a session code and each call it gets:

```sh
python -m device_tools.fake_phone http://127.0.0.1:8771 <pairing code>
```
