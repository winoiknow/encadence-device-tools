# Device Tools Server

Lets a [Hermes](https://hermes-agent.nousresearch.com/) agent use tools on phones running the
[GrapheneOS voice assistant](https://github.com/winoiknow/android-assistant-grapheneos), without a VPN.
Phones connect out to this server; Hermes reaches it through MCP.

**Status: works with the Android app from v0.10.0, tested with one phone at home and over 5G.**
[USER_GUIDE.md](USER_GUIDE.md) walks people through setting up their phone. [PLAN.md](PLAN.md) has the
design and phases, and [PROTOCOL.md](PROTOCOL.md) what the app must do.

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
| 8772 | Admin page | Only with single sign-on, through NPMPlus with HTTPS |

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

Changes under People apply at once. Phones keep working when their owner loses access, until they are
removed. Taking someone out of a group at the provider counts from their next sign-in; to end a session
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
| `set-admin-password` | Sets or changes the built-in admin's password |
| `audit` | Shows recent calls: phone, tool, outcome and time taken |

The audit log and server log never hold contacts, numbers, messages or places. Audit records are kept
for 90 days.

## Limits

- 30 calls a minute for each phone, of which 5 phone calls and 5 texts.
- A call is refused if the phone is offline; nothing is saved for later.
- If a phone drops out mid-call, Hermes is told the outcome is unknown and not to try again.
- Phone certificates (mTLS) are off unless you set them up. They need an app newer than v0.10.0.

## Phone certificates

Optional. With `MTLS=optional` or `required`, each phone gets its own 90-day certificate from a
[step-ca](https://smallstep.com/docs/step-ca/) server and renews it by itself. After that, a stolen token is useless
without the phone. NPMPlus checks the certificate, and this server checks that it's the one issued to that phone. Nothing has
to be installed on the phone, and phones never contact the CA.

1. **Key.** `python -m device_tools new-ca-key ca-key.json` saves this server's key for the CA and prints a provisioner.
2. **CA.** Copy `step-ca/phone.tpl` to `config/templates/certs/x509/` on the CA, add the provisioner to
   `authority.provisioners` in its `ca.json`, and restart it. It can only issue phone certificates.
3. **NPMPlus.** On the phones' host, ask for client certificates but keep them **optional**, or new phones can't pair. Trust
   the CA's root **and** intermediate certificates (add them as an mTLS certificate). Then add the lines below to the main
   location (`/`): the unlabeled gear next to the forwarding address opens its box. The box for the whole server doesn't work,
   because nginx ignores these lines there.

   ```nginx
   proxy_set_header X-Client-Proxy  <MTLS_PROXY_SECRET>;
   proxy_set_header X-Client-Verify $ssl_client_verify;
   proxy_set_header X-Client-Cert   $ssl_client_escaped_cert;
   ```
4. **This server.** Fill in `MTLS_PROXY_SECRET`, `CA_URL`, `CA_ROOTS` and `CA_KEY_FILE`, set `MTLS=optional` and restart. Move
   to `required` once every phone shows "Verified by its certificate" on the admin page.

A phone that was off for so long that its certificate expired can't connect. Choose **Edit → Reset certificate** on the admin page
(or `reset-certificate <id>`), or pair it again. Removing a phone stops its certificate here at once, but doesn't revoke it at the
CA: anything else that trusts the same CA must check whose certificate it is.

## Development

```sh
pip install -r requirements-dev.txt
python -m pytest -n 4
```

To try it without a phone, pair the simulated one. It prints a session code and each call it gets:

```sh
python -m device_tools.fake_phone http://127.0.0.1:8771 <pairing code>
```
