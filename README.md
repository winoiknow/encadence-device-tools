<p align="center"><img src="docs/images/banner.png" alt="enCadence Device Tools Server" width="100%"></p>

# Device Tools Server

Lets a [Hermes](https://hermes-agent.nousresearch.com/) agent use tools on phones running the
[GrapheneOS voice assistant](https://github.com/winoiknow/encadence-mobile-assistant), without a VPN.
Phones connect out to this server; Hermes reaches it through MCP.

> 📖 **Part of enCadence.** To install it together with the console, conversations and voice recognition, start with the
> **[enCadence wiki](https://github.com/winoiknow/enCadence-voice/wiki)**. It covers [phone actions](https://github.com/winoiknow/enCadence-voice/wiki/Phone-actions), [connecting Hermes](https://github.com/winoiknow/enCadence-voice/wiki/Connect-Hermes),
> [device certificates](https://github.com/winoiknow/enCadence-voice/wiki/Device-certificates) and [troubleshooting](https://github.com/winoiknow/enCadence-voice/wiki/Troubleshooting). This page is for running the server alone.

**Status: works with the Android app from v0.10.0, tested with one phone at home and over 5G.**
[SETUP_GUIDE.md](SETUP_GUIDE.md) is for admins: building the image, connecting a CA and checking that it all works.
[USER_GUIDE.md](USER_GUIDE.md) walks people through setting up their phone. [PLAN.md](PLAN.md) has the
design and phases, and [PROTOCOL.md](PROTOCOL.md) what the app must do.

Tools: `lookup_contact`, `place_call`, `send_sms`, `music_control`, `navigate`, `show_map`, `open_url`. App versions after
0.12.2 add `open_app`, `set_alarm`, `set_timer`, `set_volume`, `flashlight`, `calendar_events`, `add_calendar_event`,
`read_notifications`, `reply_to_notification`, `read_screen` and `control_screen`. Phones that were already paired get them when you allow them.
`control_screen` is experimental: use it at your own risk. So are `do_phone_task` and `wait_for_phone_task`, which need [a model of your own](#whole-tasks-on-the-phone-experimental).

## Run it

The [setup guide](SETUP_GUIDE.md) has every step. In short:

```sh
cp .env.example .env     # then fill it in
docker compose up -d --build
```

| Port | For | Publish it? |
|---|---|---|
| 8770 | Hermes (MCP) | **Never.** Internal network only; it uses plain HTTP. |
| 8771 | Phones | Yes, through NPMPlus with HTTPS and WebSockets on |
| 8772 | Admin page | Only with single sign-on, through NPMPlus with HTTPS |
| 8773 | Management API for the enCadence console, off by default | **Never.** See [MANAGEMENT.md](MANAGEMENT.md) |

Phones, session codes and the audit log are in the `data` volume.

## Connect Hermes

Each Hermes profile gets its own key, which reaches only the phones you choose. On the admin page, open
**Assistants**, choose **Add assistant**, tick its phones and copy the key.

Add `DEVICE_TOOLS_KEY=<that key>` to the profile's `.env`, and this to its `config.yaml`, then
restart the Hermes gateway:

```yaml
mcp_servers:
  phone:
    url: "http://<server>:8770/mcp"
    headers:
      Authorization: "Bearer ${DEVICE_TOOLS_KEY}"
    timeout: 60
```

`hermes -p <profile> mcp test phone` should list the phone tools.

Then add the [phone-session](https://github.com/winoiknow/hermes-phone-session) plugin to the same profile. It
fills in each conversation's session code. Without it the model has to copy the code itself, and sometimes
says the phone isn't connected when it is.

**The shared key.** `DEVICE_TOOLS_KEY` in this server's own `.env` is a key that reaches every phone. It isn't needed.
If you use it from an earlier version, it keeps working. To stop using it, give each profile its own key, check
that each says "Last connected" under **Assistants**, then clear the setting and restart this server.

## Whole tasks on the phone (experimental)

**Use it at your own risk.** Optional, off by default, and only for NVIDIA cards. With `control_screen` the assistant does
every tap itself, which takes time and many tokens. With `do_phone_task` it passes on a goal, such as "Create a contact named
Mary Poole with the phone number 5550177". A small model on your own machine looks at pictures of the app and does the steps,
and the assistant gets only the result.

It needs a card with about 4 GB of free memory and a 3 GB download. On the machine with the card, put a key from
`openssl rand -hex 32` in `.env` as `GUI_MODEL_KEY`, and its address in your network as `HELPER_BIND`. Then:

```sh
docker compose -f compose.phone-helper.yaml up -d
```

Give the tools server the same `GUI_MODEL_KEY`, and `GUI_MODEL_URL=http://<that address>:8774`. Restart it, and then Hermes, so
it finds the two new tools. Each person turns on **Whole tasks** in the app, and it works only in the apps they chose there.

- The phone checks every step as it does for `control_screen`: it asks before anything is bought or deleted, and a message
  needs a spoken yes.
- Pictures show only that app, without notifications. They go from the phone to this server and the model. They aren't stored,
  and the assistant never gets them. Its answer does go to the assistant.
- It stops when the user starts talking or holds the orb, after 20 steps or 4 minutes, and when it repeats itself.
- It can tap the wrong thing or misread the screen. In our test [Sico-GUI 4B](https://huggingface.co/microsoft/Sico-GUI-4B)
  finished 24 of 27 simple tasks, taking about half a minute each.

Sico-GUI and the instructions in `device_tools/phone_helper.txt` are by Microsoft, under the MIT License; see
`device_tools/phone_helper.LICENSE`.

## Admin page

Add phones with a QR code, choose what the assistant may do on each, rename or remove them, and see
recent calls. On the server itself it's at `http://localhost:8772`. To open it from elsewhere, set
`ADMIN_BIND`, `ADMIN_HOSTS` and `TRUSTED_PROXIES` in `.env`, and in NPMPlus add a custom location `/admin`
to the phones' hostname, going to port 8772. It refuses plain HTTP from other machines.

**Single sign-on** (needed if that hostname is on the internet). In your provider, such as Authentik,
create an OAuth2/OpenID application with the redirect address `<PUBLIC_URL>/admin/sso/callback` and a
signing key, then fill in the `OIDC_` settings in `.env` and restart. The provider must send a `groups` claim, as
Authentik does, and let both groups below use the application.

| Who | What they can do |
|---|---|
| Members of `OIDC_ADMIN_GROUP` | Admins at once. Only the provider can change that |
| Members of `OIDC_USER_GROUP` | Wait for an admin's approval, then add and manage their own phones |
| People an admin makes an admin | Manage every phone and person, and can make others admins |
| Anyone else | Can't sign in |

Admins approve people under **People**, and choose who manages each phone. Whoever manages a phone can
also change what the assistant may do on it, so leave a phone to admins if its user shouldn't decide that.
Leave `OIDC_USER_GROUP` empty to let only admins in.

Changes under People apply at once. **No access** also stops the person's phones until you give access
back; the phones stay paired. Taking someone out of a group at the provider counts from their next sign-in; to end a session
they already have, restart the server.

**The built-in admin** signs in with a password. Set one of at least 12 characters:

```sh
docker compose exec device-tools python -m device_tools set-admin-password
```

`LOCAL_ADMIN_LOGON` in `.env` turns this on (`True`) or off (`False`) everywhere. Left empty, it's on only
without single sign-on. With single sign-on, keep it `False`. If the provider breaks, set it to `True`,
restart the server, and sign in with the password on the same page. Set it back when the provider works.

If the page itself can't be reached, use an SSH tunnel:
`ssh -L 8772:<admin address>:8772 <server>`, then `http://localhost:8772`.

A sign-in lasts 12 hours, or until the server restarts.

## Manage phones from the command line

These work while the server runs. Put `docker compose exec device-tools python -m device_tools` before each:

| Command | What it does |
|---|---|
| `add-phone "Eric's Pixel"` | Makes a one-time pairing code, and a QR code if `PUBLIC_URL` is set |
| `add-phone "Kid's phone" --tools navigate,show_map` | The same, with only some tools |
| `phones` | Lists phones: ID, name, online or last seen, tools |
| `allow <id> navigate,show_map` | Changes a phone's tools at once; also `all` or `none` |
| `revoke <id>` | Removes a phone and disconnects it |
| `add-assistant "Skylar" --phones <id>,<id>` | Makes an assistant's key and shows it once |
| `assistants` | Lists assistants: ID, name, last use, phones |
| `remove-assistant <id>` | Removes an assistant; its key stops working at once |
| `set-admin-password` | Sets or changes the built-in admin's password |
| `audit` | Shows recent calls: phone, tool, outcome, time taken and assistant |

The audit log and server log never hold contacts, numbers, messages or places. Audit records are kept
for 90 days.

## Limits

- 30 calls a minute for each phone, of which 5 phone calls, 5 texts, 5 replies and 5 new calendar events.
- A call is refused if the phone is offline; nothing is saved for later.
- If a phone drops out mid-call, Hermes is told the outcome is unknown and not to try again.
- Phone certificates (mTLS) are off unless you set them up. They need app v0.11.0 or later.

## Phone certificates

Optional. With `MTLS=optional` or `required`, each phone gets its own 90-day certificate from a
[step-ca](https://smallstep.com/docs/step-ca/) server and renews it by itself. After that, a stolen token is useless
without the phone. NPMPlus checks the certificate, and this server checks that it's the one issued to that phone. Nothing has
to be installed on the phone, and phones never contact the CA.

[SETUP_GUIDE.md](SETUP_GUIDE.md#4-connect-the-ca) shows how to set up step-ca, NPMPlus and this server, and how to prove that it works.

- **Status.** Admins see which CA is in use on the **Certificates** page, and whether each part works. **Run full test** gets a real
  certificate, shows it to NPMPlus as a phone would, and revokes it again.
- **Finding a certificate.** The admin page and the app show its CN, which is the phone's ID, and its serial number.
- **Revoking.** This server reads the CA's revocation list every minute, and disconnects a phone whose certificate is on it. The phone
  stays out until an admin chooses **Edit → Reset certificate** (or `reset-certificate <id>`). The same helps a phone that was off
  for so long that its certificate expired.
- **Removing a phone** stops its certificate here at once, but doesn't revoke it at the CA. Anything else that trusts the same CA must
  check whose certificate it is.

## Development

```sh
pip install -r requirements-dev.txt
python -m pytest -n 4
```

To try it without a phone, pair the simulated one. It prints a session code and each call it gets:

```sh
python -m device_tools.fake_phone http://127.0.0.1:8771 <pairing code>
```

## License

Apache 2.0, see [LICENSE](LICENSE). © 2026 winoiknow (Eric Alborn, Anteon Group).
