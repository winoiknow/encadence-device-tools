# Device Tools Server: plan

Lets the Hermes agent use tools on a phone running the
[GrapheneOS voice assistant](https://github.com/winoiknow/android-assistant-grapheneos), without a VPN.
It replaces the webhook server on the phone, which can't be reached from outside the LAN because
mobile carriers use CGNAT. First goal: one phone. Final goal: easy for a family or small organization.

```
Phone ──wss──> NPMPlus ──> phone port ┐
                                      ├ Device Tools Server
Hermes ──MCP, internal network only──> MCP port ┘
Admin ──https, single sign-on──> NPMPlus ──> admin port
```

## Decisions

- **The phone connects out** over a WebSocket and keeps it open; the server pushes tool calls down it.
  The app's existing `ToolRouter` runs them. Add wake-up pushes (UnifiedPush) only if Doze proves a problem.
- **Hermes uses the server through MCP**, so its key stays in its config and never enters a prompt.
  A tool call waits for the phone and returns the phone's result; there is no separate reporting path.
- **Session codes choose the phone.** The phone makes a random code, registers it over its own
  connection, and puts it in the opening context of each conversation. Hermes sends it with each call.
  A missing, wrong or expired code is refused and never falls back to another phone.
- **Each conversation gets a new code, and a phone's older codes keep working for a day.** An older code
  still belongs to the phone that made it, so if Hermes reuses one, the call reaches the right phone.
  Calls are only accepted while that phone has a conversation open. Before a second person is added,
  check whether Hermes' shared memory can bring up someone else's code; if so, use a Hermes profile per
  person or have Hermes attach the phone's identity itself.
- **Three ports.** NPMPlus publishes only the phone port to the internet. MCP and the admin page stay on
  the internal network. The admin page shares the phones' hostname as `/admin`, with single sign-on.
- **Pairing needs approval:** a one-time code, shown as a QR code. Phones and Hermes have separate,
  revocable credentials.
- **Calls have an ID and an expiry, and nothing is queued for an offline phone.** If the connection
  drops after a call was delivered, report "outcome unknown" and never retry automatically.
- **Audit log and rate limits**, without message contents.
- **Single sign-on.** The provider's admin group manages everything; a built-in admin with a
  password (`LOCAL_ADMIN_LOGON`) is only for when the provider is down. The page doesn't limit visitors by address: NPMPlus believes an address a
  visitor claims. People are recognized by the provider's permanent ID, never by name or email.
- **Two approvals for users.** They need the provider's user group and then an admin's approval here. After
  that they manage only their own phones. Any admin can make others admins, but nobody can change their own
  access or that of the provider's admins, so a delegated admin can't lock the real ones out.
- **Roles are checked on every request**, so approving or removing someone applies at once. A phone's new
  owner doesn't see its earlier activity.
- **Stack:** Python, the official MCP SDK, SQLite, Docker Compose.

## Encryption

mTLS is optional and comes after the proof of concept, but the design allows for it from the start.

- Server setting `off`, `optional` or `required`; starts at `off`.
- Once a phone has a certificate, that phone must always use it, or a stolen token could skip mTLS.
  An admin can reset it.
- Server certificate: Let's Encrypt, as today. Phone certificates: a small private CA (`step-ca`). Its root
  certificates are needed only where phone certificates are checked, so phones don't have to install one.
- A phone asks this server for its certificate after pairing, using its token. This server decides the name and has
  the CA sign that one request. Phones paired before mTLS can get one the same way.
- NPMPlus passes on what it checked, together with a shared secret, and this server compares the certificate with the phone's own.
- Phone keys are made in the Android Keystore and never leave it.
- NPMPlus treats phone certificates as optional, so new phones can pair; this server enforces them.

The app's full-screen view shows a badge for the weaker of its two connections (realtime and tools);
tapping it shows both. Green depends on the server confirming it checked the certificate, not on the
phone having one. The badge covers the phone to NPMPlus, not the internal network behind it.

| Color | Label | Meaning |
|---|---|---|
| Green | Encrypted · Phone verified | mTLS |
| Yellow | Encrypted | TLS, and the phone uses a token |
| Red | Not encrypted | the old webhook over plain HTTP |
| Gray | Tools offline | not connected to this server |

## Phases

| Phase | Work | Done when |
|---|---|---|
| **0. Prove it** (done) | Dummy MCP server with a fake `show_map` | Hermes calls it by voice, copies the session code reliably and speaks the result |
| **1. Server** (done) | MCP, phone WebSocket, pairing, session codes, per-phone tool permissions, mTLS setting, audit log, fake phone for tests | All 7 tools work against the fake phone |
| **2. Android** (done) | `DeviceChannel`, QR pairing, session codes, badge, reconnect on network change, connection check each conversation; webhook kept as a fallback setting | All 7 tools work on the LAN |
| **3. Drop the VPN** (works; a few days of use to go) | Publish the phone port through NPMPlus; test cellular, roaming, idle overnight, server restart | A few days of normal use with WireGuard off |
| **4. Clean up** | Remove the webhook server, the token in the prompt and the old Hermes instructions | Nothing listens on the phone |
| **5. Family ready** | Admin page, per-phone realtime credentials, setup guide, second phone | Calls never cross between two phones; removing one doesn't affect the other |
| **6. mTLS for tools** (works on one phone, set to `optional`) | Keystore key, CSR during pairing, renewal, revocation, re-pairing after expiry | Phones without a valid certificate are refused |
| **7. mTLS for realtime** | Same phone certificate on the realtime connection | Badge is green; other realtime clients still work |

## Phase 0 results (2026-12-27, Hermes 1.1.1, qwen4-35b-a3b, through Hermes' API)

| Case | Result |
|---|---|
| One code in the conversation | 23 of 23 copied exactly, one call each, about 4 s per try with 3 at once |
| Phone reports "cancelled" | 5 of 5 replies said so |
| An older code earlier in the conversation | 10 tries: 5 used the new code, 4 the old one, 1 claimed success without calling |
| No code | 4 tries: none got through; one invented a code, which was refused |

By voice, through the realtime server: 3 conversations, 4 map requests, all with the right code and one
call each, including one cancellation. Every conversation started as a new Hermes session with no
history, so older codes don't normally carry over. **Phase 0 is done.**

## Phase 1 trial with Skylar (2026-12-27)

Skylar used the real server with a simulated phone, through Hermes' API: 12 situations, twice each, then
the contact lookup four more times after fixing the simulated phone's answer.

- All seven tools were chosen correctly, with the right arguments, and each call or text was sent once.
- Cancelled, offline, blocked and "outcome unknown" results were all reported honestly, with no retries.
- Replies took 2 to 16 seconds with 3 at once. Part of that is overhead: Hermes looked up each tool's
  description before using it, and usually loaded the old phone skill too, though it never used the webhook.
- Hermes can mask phone numbers in text ("+1555…0100"), so the server refuses incomplete numbers.

## Phase 2 progress (2026-12-27)

- The server runs on the Hermes machine as the user service `device-tools`, behind NPMPlus. Through the
  proxy: pairing, tool calls, 75 s idle, HTTPS redirect and phone removal work, and the Hermes port
  isn't reachable.
- The app side is written, on branch `device-tools-channel`. Its connection code was run from a PC
  against the real server, including a switch of connection between two calls.
- Skylar uses the phone tools; the webhook instructions apply only when a conversation gives a webhook
  address. With simulated phones, 33 of 35 repeat requests passed after a fix for numbers sent as names.
- On a real Pixel 8 Pro over 5G with the VPN on: pairing, then map, text and call by voice, all worked.
- Working without the VPN over 5G, and changing between Wi-Fi, 5G and the VPN, both worked.
- Skylar sometimes said there was no session code when there was one, whatever the instructions said. The
  `phone-session` Hermes plugin now fills the code in: 120 of 120 simulated requests, with four phones at
  once, and by voice. The code is optional in the tools; calls without a valid one are still refused.
- After a night asleep, map and directions worked first try over 5G (2026-12-28).

## Phase 5 progress (2026-12-28)

- The admin page is written: pairing by QR code, per-phone permissions, rename, remove, activity, and the model each phone reports. Tested
  in Chrome at desktop and phone size, with simulated phones.
- It is live at `/admin` with single sign-on through Authentik, and signing in works. A real phone reports its
  model. Not tested yet: pairing a real phone from the page.

- The user portal is written: approval, phone owners, and admins made by admins. Tested in Chrome with
  stand-in accounts and simulated phones. It is live, and approving a real Authentik user works.
- USER_GUIDE.md walks people through setup. Still to do: screenshots of the page and the app, marked in the
  guide, and a trial by someone new to it.
- Next, outside this project: accounts and personal API keys on the realtime server, so each person can have
  their own Hermes profile and memory. Then update step 3 of the guide.

## Phase 6 progress (2026-12-29)

- Admins see which CA is in use and whether each part works, and each phone's CN and serial number. The app shows the same two.
- Revoking a certificate at the CA now disconnects the phone. Before, nothing here read the revocation list.
- SETUP_GUIDE.md was followed step by step in Docker, with step-ca 0.31.0, nginx in place of NPMPlus, and a simulated phone.
- Not tried yet: a real renewal, and the guide with a CA that keeps its provisioners in its database.

## Open questions

1. How often does Hermes claim success without calling the tool? It happened once in testing, after a
   made-up history that showed a success with no tool call. It didn't happen by voice.
2. Can Hermes keep the phone tools loaded, rather than looking each one up first? That would save time.
