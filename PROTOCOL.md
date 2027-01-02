# Phone protocol

What the phone app must do to work with this server. Everything here is on the phone port, which is
published over HTTPS. `device_tools/fake_phone.py` is a small working example.

## Pairing

The admin makes a one-time code, shown as a QR code containing
`voiceassistant://pair?server=<https address, URL-encoded>&code=<code>`. Scan it inside the app rather
than handling the link system-wide, since any app can claim a link scheme.

`POST /pair` with `{"code": "ABCD-EFGH-JKMN"}` (case, spaces and dashes don't matter):

| Status | Meaning |
|---|---|
| 200 | `{"device_id", "name", "token"}`. Store the token securely; it can't be fetched again. |
| 403 | Wrong, used or expired code |
| 429 | Too many attempts; wait a minute |

## Certificates

If the server uses phone certificates (mTLS), `ready` says `"request_certificate": true` when this phone should
get one: it has none, or its own has less than 30 days left. Then, or after a `certificate_required` refusal:

1. Make a new P-256 key in the phone's secure hardware. It must work while the phone is locked.
2. `POST /certificate` with the bearer token and `{"csr": "<PEM>"}`, a PKCS #10 request with an **empty name and no
   extensions**; the server decides the name. When renewing, present the current certificate on this request.
3. Store the answer with the key, then reconnect using it; `ready` then says `client_verified` is true. The old
   certificate keeps working until the new one is used, so nothing is lost if the answer never arrives.

| Status | Meaning |
|---|---|
| 200 | `{"certificate", "expires_at"}`: the certificate and its intermediate as PEM, and the expiry in Unix seconds |
| 400 | The request isn't a plain P-256 or P-384 one |
| 401 | The phone was removed |
| 403 | `certificate_mismatch`: this phone has a certificate and must present it. `certificate_revoked`: an admin has to reset it first. `blocked`: an admin has stopped this phone for now |
| 404 | The server doesn't use certificates |
| 429, 503 | Try again later. Carry on without one if the server allows it. |

Once a phone has used a certificate, its token alone no longer works. **Never present an expired certificate**: the
proxy then answers every request, even pairing, with 400. Drop it, and ask the user to pair again or
to have the certificate reset on the admin page.

## Connection

Open `wss://<server>/device` with `Authorization: Bearer <token>` and keep it open. Send pings about
every 20 seconds so NAT doesn't close it; the server does the same. Reconnect whenever it drops or the
network changes, waiting longer after each failure.

- **401** when connecting, or close code **4401**: the phone was removed. Stop and ask the user to pair again.
- **403** when connecting: `certificate_required` means get a certificate first (above). `certificate_mismatch` means the
  phone didn't present its own, and `certificate_revoked` that the CA revoked it: ask the user to pair again or have it reset. Don't delete the pairing.
  `blocked` means an admin has stopped this phone for now: keep the pairing and keep trying, at most once a minute.
- **4403**: the phone was just blocked. Do the same.
- **4000**: a newer connection from this phone replaced this one. Don't reconnect.
- **1008**: the server didn't understand a message. Messages over 64 KB close with **1009**, or over 2 MB if the server has a model for autopilot.

Messages are JSON text. Ignore types you don't know.

| Direction | Message | Notes |
|---|---|---|
| Phone | `{"type":"hello","app_version","model","tools":[...]}` | First, within 10 seconds. The tools this app supports. `model` is shown to the admin, for example "Google Pixel 8 Pro"; older apps leave it out. |
| Server | `{"type":"ready","device_id","name","clock_ms","tools":[...],"security":{"mtls","client_verified","request_certificate"}}` | The tools allowed on this phone. Show the green badge only if `client_verified` is true. |
| Phone | `{"type":"conversation.start","code"}` | At the start of each conversation, and again after reconnecting during one |
| Server | `{"type":"conversation.ready","code"}` or `{"type":"conversation.refused","code","error"}` | If refused, make a new code |
| Phone | `{"type":"conversation.end","code"}` | Calls are still accepted for a minute afterwards |
| Server | `{"type":"tool.call","id","tool","args","clock_ms","start_within_ms"}` | See below |
| Phone | `{"type":"tool.result","id","result":{"ok":true,...}}` | What `ToolRouter.handle` returns; `ok` is required |

## Autopilot (experimental)

If the server has a model that does whole tasks, it sends `control_screen` calls that the assistant can't make itself:

- `{"action":"look","task":"..."}`: answer `{"ok":true,"app","picture","can_tap":[...]}`. `picture` is a JPEG in base64, of at most
  1008 x 2240 pixels, that shows only the allowed app. Refuse it unless the user turned on autopilot.
- `tap` with `x` and `y` from 0 to 1000 across the whole screen, and `hold` for a long press.
- All calls of one task have the same `task`. Once the user starts talking, refuse the rest of them.
- `"stop": true` in a refusal ends the task, for example because the user said no. Without it the model may try something else.
- `"needs_spoken_yes": true` ends it too, and `button` names what the assistant taps after the yes.

## Session codes

The phone makes a new random code for each conversation, using a secure random generator: two lowercase
words of 3 to 10 letters and four digits, like `amber-fox-4821`. Put it in the opening context as
`Phone session code for this conversation: amber-fox-4821`.

## Handling a tool call

1. If its `id` was already handled, don't run it again; send the same result again.
2. If more than `start_within_ms` has passed since it was sent, don't run it; answer
   `{"ok": false, "error": ...}`. A bad network can deliver a call long after the server gave up on it.
   To measure that, compare how far `clock_ms` moved since `ready` with how far the phone's own clock
   (one that keeps running during sleep) moved. The value is meaningless across connections.
3. Run it, including the countdown the user can cancel, and answer within 45 seconds.
4. After reconnecting, send the results of the last 45 seconds again; duplicates are ignored. The
   server waits 8 seconds for the phone to return; after that it tells Hermes the outcome is unknown. It never sends a call twice.
