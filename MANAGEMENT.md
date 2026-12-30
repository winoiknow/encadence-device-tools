# Management API

Lets the enCadence console manage this server: phones, pairing codes, assistants, activity and certificates. It's off by default,
and without it everything works through the [admin page](README.md#admin-page) as before.

## Turn it on

In `.env`, set `UNIFIED_SYSTEM_ACCESS=True` and `MANAGEMENT_API_KEY` (`openssl rand -hex 32`), then restart.

- **People then sign in to the console.** Single sign-on on the admin page is closed, so do this only once the console works. The
  built-in admin's password still works there if `LOCAL_ADMIN_LOGON=True`, for emergencies.
- **The key gives full control** of every phone. Never publish port 8773. It uses plain HTTP, so from another machine reach it through
  a reverse proxy with HTTPS, on a name that only your internal network can open.
- Turning it off again closes the port and opens single sign-on. All data stays, including who is blocked.

## Rules

Everything is under `http://<server>:8773/manage/v1` and speaks JSON. Every request except `/health` needs:

```
Authorization: Bearer <MANAGEMENT_API_KEY>
Acting-Person: <ID of who is asking, for the log>
```

- `PATCH` changes only the fields it contains. It must send the `revision` it read, or it gets `409 changed`.
- `owner` is a person's ID, or `null` if only admins manage the phone. The console's IDs may be new to this server.
- Times are UTC, like `2026-12-30T03:14:51Z`.

```json
{"error": {"code": "name_taken", "message": "There already is one named Skylar.", "field": null, "items": ["be76…"]}}
```

The codes are `invalid` (400, `field` says what), `unauthorized` (401), `not_found` (404), `changed` and `name_taken` (409), and `too_many`
(429, a certificate test is already running).

## Requests

| Address | Methods | What for |
|---|---|---|
| `/health`, `/about`, `/status` | GET | Whether it runs; its version and the tools a phone can have; whether everything works |
| `/phones`, `/phones/{id}` | GET | Phones, with owner, tools, certificate and assistants |
| `/phones/{id}` | PATCH, DELETE | Change `name`, `owner` or `tools`; remove and disconnect |
| `/phones/{id}/certificate` | DELETE | Let it get a new certificate |
| `/pairings` | GET, POST | Codes waiting to be used; make one from `name`, `tools` and `owner` |
| `/pairings/{id}` | DELETE | Cancel a code |
| `/assistants`, `/assistants/{id}` | GET, POST, PATCH, DELETE | `name` and `phones`. The answer to POST has the `key`, once |
| `/assistants/{id}/replace` | POST | A new key; the old one stops at once |
| `/activity` | GET | Recent calls, newest first |
| `/ca`, `/ca/test` | GET, POST | State of the certificate setup; the full test |
| `/people` | GET | Who has signed in to the admin page, for the console to take over |
| `/people/{id}` | PUT, DELETE | Block or unblock with `{"blocked": true}`; delete everything they own |

**Phones.** Two phones may have the same name. `certificate` is `null` while certificates are turned off.

```json
{
  "id": "af22…", "revision": 3, "name": "Pixel 8 Pro", "owner": null, "tools": ["navigate", "show_map"], "blocked": false,
  "online": true, "last_seen": "2026-12-30T11:09:20Z", "model": "Google Pixel 8 Pro", "app_version": "0.11.0", "assistants": ["be76…"],
  "certificate": {"name": "af22…", "serial": "1A:2B…", "revoked": false, "in_use": true, "expires_at": "2027-03-29T14:02:11Z"}
}
```

**Pairing codes.** The answer to POST has the `code`, once, and with `PUBLIC_URL` also the `link` and its `qr` code as an image. If that answer gets
lost, make another; the lost one expires after 10 minutes.

**Activity.** `?limit=` takes 1 to 200, normally 50. If `more` is true, ask again with `?before=` and the last `at`. `?phone=` and `?owner=` narrow
it down; with an owner you see only what happened since the phone became theirs.

**Blocking** disconnects the person's phones at once, refuses their calls and cancels their pairing codes. The phones stay paired, and reconnect
within about a minute of being unblocked. **Deleting** removes the phones for good; they have to be paired again.
