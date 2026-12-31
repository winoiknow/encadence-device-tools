# Setup guide for admins

This takes you from nothing to a phone that proves its identity with its own certificate (mTLS), and shows how to check that it
really does. People setting up their own phone need the [user guide](USER_GUIDE.md) instead.

**You need:**

- A Linux server with Docker and its Compose plugin
- NPMPlus, with a hostname for the phones (here `tools.example.com`) and a certificate that phones trust, such as Let's Encrypt
- Hermes, on this server or in the same network
- A working [step-ca](https://smallstep.com/docs/step-ca/) server (here `https://ca.example.com`). Setting one up isn't covered here
- For the phones, [Voice Assistant](https://github.com/winoiknow/encadence-mobile-assistant/releases) v0.11.0 or later. v0.10.0 works too, but without a certificate

**How the parts connect:**

```mermaid
flowchart LR
  phone[Phone] -- "HTTPS + its certificate" --> npm[NPMPlus]
  npm -- "certificate, checked" --> server[Device Tools Server]
  hermes[Hermes] -- "MCP, internal only" --> server
  server -- "gets certificates, reads revocations" --> ca[step-ca]
```

Phones never contact the CA. The CA only has to be reachable from this server, so keep it off the internet.

| Part | What it does |
|---|---|
| 1. [Run the server](#1-run-the-server) | Build the image and start it |
| 2. [Publish it](#2-publish-it-through-npmplus) | Phones and the admin page through NPMPlus |
| 3. [Set up admins](#3-set-up-the-admin-page) | A password, or single sign-on |
| 4. [Connect the CA](#4-connect-the-ca) | step-ca, NPMPlus and this server |
| 5. [Prove it](#5-prove-that-it-works) | The full test, then a real phone |

Parts 1 to 3 work without a CA. You can add part 4 later.

## 1. Run the server

```sh
git clone https://github.com/winoiknow/encadence-device-tools.git
cd encadence-device-tools
cp .env.example .env
chmod 600 .env
```

Fill in these settings in `.env`:

| Setting | Value |
|---|---|
| `PUBLIC_URL` | `https://tools.example.com` |
| `PHONE_BIND`, `ADMIN_BIND` | This server's LAN address, so NPMPlus can reach it |
| `ADMIN_HOSTS` | `tools.example.com` |
| `TRUSTED_PROXIES` | NPMPlus' address, as this server sees it |
| `MCP_BIND` | `127.0.0.1` if Hermes runs on this server, otherwise its LAN address |
| `ALLOWED_HOSTS` | The name or address Hermes uses for this server, without the port |

Build the image and start it:

```sh
docker compose build
docker compose up -d
docker compose ps
```

After a few seconds, `ps` should say `healthy`. If not, `docker compose logs` says why.

**To update later:** `git pull`, then `docker compose up -d --build`. Phones reconnect by themselves. Phones, people and the
activity log are in the `data` volume and stay.

## 2. Publish it through NPMPlus

Create a proxy host for `tools.example.com`:

1. Forward it to `http://<this server>:8771`, and turn on WebSockets if there's a switch for it.
2. On the **TLS** tab, choose the hostname's certificate and turn on **Force HTTPS**.
3. Under **Custom Locations**, add `/admin`, going to `http://<this server>:8772`.

Never publish port 8770. It's for Hermes only and uses plain HTTP.

**Check:** `https://tools.example.com/health` shows `{"ok":true}`, and `https://tools.example.com/admin` shows a sign-in page.

## 3. Set up the admin page

**With a password.** This is enough at home. Set one of at least 12 characters:

```sh
docker compose exec device-tools python -m device_tools set-admin-password
```

**With single sign-on.** Do this if the page is on the internet, or if people should manage their own phones. In your provider,
such as Authentik, create an OAuth2/OpenID application:

- Redirect address: `https://tools.example.com/admin/sso/callback`
- A signing key, and a `groups` claim (Authentik sends it by default)
- Access for two groups, one for admins and one for users

Then fill in the `OIDC_` settings in `.env` and run `docker compose up -d`. The password now stops working. If the provider ever
breaks, set `LOCAL_ADMIN_LOGON=True` and run `docker compose up -d` again to get back in with it.

Admins see five pages:

| Page | What it's for |
|---|---|
| **Phones** | Add, change and remove phones, choose what the assistant may do on each, and see their certificates |
| **Activity** | What the assistant did, without names, numbers, messages or places |
| **Assistants** | Make a key for each assistant, and choose which phones it may use |
| **People** | Approve people, make them admins, or take their access away |
| **Certificates** | Which CA is in use, and whether everything around it works. The dot in the menu shows the same at a glance |

**Connect Hermes.** Under **Assistants**, make a key for each Hermes profile, then follow the
[README](README.md#connect-hermes). When you add a phone later, come back here to choose which assistants may use it.

## 4. Connect the CA

With this, every phone gets its own 90-day certificate and renews it by itself. After that, a stolen token is useless without
the phone.

### On the Device Tools Server: make its key

The server uses this key to ask the CA for certificates:

```sh
docker compose run --rm device-tools new-ca-key /data/ca-key.json
```

It saves the private key in the `data` volume and prints a **provisioner**, a block of JSON. Copy that block. It holds no secrets.

### On the CA: allow that key

1. Copy [`step-ca/phone.tpl`](step-ca/phone.tpl) from this project to `config/templates/certs/x509/phone.tpl` in the CA's folder.
2. Make a backup of `config/ca.json`, then add the block to the list in `authority.provisioners`:

   ```json
   "authority": {
     "provisioners": [
       { "type": "JWK", "name": "the ones you already have" },
       { "type": "JWK", "name": "device-tools", "...": "the block you copied" }
     ]
   }
   ```

3. To make revoking work, turn on the revocation list in the same file. If there's already a `crl` block, only check these two:

   ```json
   "crl": { "enabled": true, "generateOnRevoke": true }
   ```

4. Restart step-ca.

The provisioner can only issue certificates for phones, for 90 days at most. It can't make one for a website.

If your CA keeps its provisioners in its database (`enableAdmin` is `true`), changes to that list in `ca.json` don't count. Add the
provisioner with `step ca provisioner add` instead, with the same name, public key, template and `claims`. This guide hasn't been tried with such a CA.

### In NPMPlus: check the certificates

1. Put the CA's **root and intermediate** certificates in one file, one after the other. With several roots or intermediates,
   include them all.
2. Under **Certificates**, add an **mTLS Certificate** and upload that file.
3. Edit the proxy host for `tools.example.com`. On the **TLS** tab, choose that mTLS certificate **and** turn on **Make mTLS
   Optional**. Without "optional", new phones can't pair and nobody can open the admin page.
4. Make the shared secret with `openssl rand -hex 32`. It proves that these lines come from NPMPlus.
5. Click the **unlabeled gear next to the forwarding address** and add these lines, with your secret:

   ```nginx
   proxy_set_header X-Client-Proxy  <the secret>;
   proxy_set_header X-Client-Verify $ssl_client_verify;
   proxy_set_header X-Client-Cert   $ssl_client_escaped_cert;
   ```

Use that gear, not the **Custom Nginx Configuration** box for the whole server, where nginx ignores these lines. The `/admin`
location doesn't need them. Another nginx works the same way, with `ssl_verify_client optional` and `ssl_verify_depth 2` or more.
For Caddy and Traefik, see [enCadence's proxy settings](https://github.com/winoiknow/enCadence-voice/tree/main/suite/proxy).

### On the Device Tools Server: turn it on

1. Put the CA's **root** certificate in the `data` volume, all of them in one file if there are several:

   ```sh
   docker compose run --rm -T --entrypoint sh device-tools -c 'cat > /data/ca-roots.pem' < roots.pem
   ```

2. Fill in `.env`:

   ```sh
   MTLS=optional
   MTLS_PROXY_SECRET=<the same secret as in NPMPlus>
   CA_URL=https://ca.example.com
   CA_ROOTS=/data/ca-roots.pem
   CA_KEY_FILE=/data/ca-key.json
   ```

   `CA_URL` must use a name that's in the CA's own certificate (`dnsNames` in `ca.json`). Add the port if it isn't 443.

3. Run `docker compose up -d`.

Phones that are already paired get their certificate by themselves within seconds. Nobody has to pair again.

## 5. Prove that it works

### The setup

On the admin page, open **Certificates**. It names the CA, the roots it's trusted through and the provisioner. Choose **Run full
test**. The server then gets a real certificate, shows it to NPMPlus as a phone would, and revokes it again.

You want to see **Working** and five green checks:

| Check | What it proves |
|---|---|
| Connected to the CA | The CA is reachable, trusted, and has this server's key |
| Follows the CA's revocations | Revoking at the CA stops a phone here |
| Issues phone certificates | The CA signs, and only for phones |
| The reverse proxy checks certificates | NPMPlus passes on a real certificate, and not a made-up one |
| Revoking works | The test certificate is on the CA's revocation list |

<img src="docs/images/admin-certificates.png" alt="The Certificates page after a full test: Working, with five green checks" width="600">

If one isn't green, the text next to it says what to change. The first two are checked every minute. The others only change when you
run the test, so run it again after changing the CA or NPMPlus.

### A real phone

1. Choose **Add phone**, then scan the code in the app under **Settings → Device tools → Tools server**. The
   [user guide](USER_GUIDE.md) shows each step.
2. **On the admin page**, the phone shows **Verified by its certificate**, with its CN and serial number.

   <img src="docs/images/admin-phones.png" alt="The Phones page, with each phone's certificate, CN and serial number" width="600">

3. **On the phone**, under **Device tools**, it says **verified by this phone's certificate** and shows the same CN and serial number.

   <img src="docs/images/app-paired.png" alt="Device tools in the app, with the certificate's CN, serial number, issuer and expiry" width="320">

4. **At the CA**, look up that CN or serial number, for example in its dashboard. The certificate there is the one the phone uses.
5. **Try it:** ask the assistant to show a place on the map, once on Wi-Fi and once on mobile data.

The badge in the app stays **yellow** even so. It's green only when the conversation server checks certificates too, which it can't yet.
Tap the badge to see that the phone's actions are verified.

<img src="docs/images/app-badge.png" alt="The badge's explanation: the conversation uses a token, phone actions use certificates on both sides" width="320">

### That others are kept out

For a stricter check, revoke the phone's certificate at the CA, in its dashboard or with `step ca revoke <serial>`. The app and the
admin page show the serial number in hexadecimal, as dashboards do, but `step` needs it in decimal:

```sh
python3 -c 'print(0x8f3a…)'   # 0x, then the serial number
```

Within about a minute:

- the phone is disconnected, and shows that its certificate wasn't accepted
- the admin page shows **Certificate revoked at the CA**

Then choose **Edit → Reset certificate**. The phone gets a new one by itself, which can take a minute.

### Then require it

Once every phone shows **Verified by its certificate**, set `MTLS=required` and run `docker compose up -d`. Phones without a
certificate can then still pair and get one, but can't do anything else.

## Everyday use

| When | Do this |
|---|---|
| A phone is lost | **Edit → Remove phone**. It's cut off at once. If anything else trusts your CA, revoke its certificate there too: the page shows the CN and serial number before you confirm |
| You only want to block its certificate | Revoke it at the CA. To let the phone back in, choose **Reset certificate** |
| A phone was off for months and its certificate expired | **Edit → Reset certificate** |
| The dot next to **Certificates** isn't green | Open that page. Connected phones keep working while the CA is down, but can't get or renew certificates |

Certificates renew in their last 30 days. If a phone shows clearly fewer than 30 days, check the **Certificates** page.

**Back up** the `data` volume and `.env`, and encrypt the backups. They hold the key that gets phone certificates from your CA.

## If something doesn't work

| Problem | Likely cause |
|---|---|
| The server doesn't start | `docker compose logs` names the setting. With `MTLS` on, all four CA settings are needed |
| "Its certificate isn't trusted" | `CA_ROOTS` has the intermediate instead of the root, or `CA_URL` uses an address that's not in the CA's `dnsNames` |
| "It has no JWK provisioner named…" | step-ca wasn't restarted, or keeps its provisioners in its database |
| "No test certificate: the CA answered 500" or similar | `phone.tpl` isn't where the provisioner looks for it. The CA's log says more |
| "It doesn't send X-Client-Proxy…" | The lines are in the wrong box in NPMPlus, or the secrets differ |
| "Not tested: this server can't open…" | This server can't reach its own public address, for example without a local DNS entry. Phones may still be fine |
| The phone says its certificate wasn't accepted | It was revoked, or belongs to an earlier pairing. Choose **Reset certificate** |
| The phone stays at "No certificate yet" | The app is v0.10.0 or older |
