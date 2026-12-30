"""Command line: runs the server, and manages phones while it runs."""

import argparse
import asyncio
import getpass
import json
import logging
import os
import time

from .config import TOOLS, Settings, db_path, from_env
from .pairing import pairing_link
from .store import Store

MIN_PASSWORD = 12


def tool_list(text: str) -> list[str]:
    if text == "all":
        return list(TOOLS)
    if text == "none":
        return []
    names = [t.strip() for t in text.split(",") if t.strip()]
    if unknown := set(names) - set(TOOLS):
        raise argparse.ArgumentTypeError(f"unknown: {', '.join(sorted(unknown))}. Choose from {', '.join(TOOLS)}")
    return names


def ago(then: float | None) -> str:
    if then is None:
        return "never"
    s = time.time() - then
    return "online" if s < 15 else f"{s / 60:.0f} min ago" if s < 5400 else f"{s / 3600:.0f} h ago" if s < 172800 else f"{s / 86400:.0f} days ago"


def main():
    parser = argparse.ArgumentParser(prog="device-tools")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the server")
    add = commands.add_parser("add-phone", help="make a one-time pairing code")
    add.add_argument("name")
    add.add_argument("--tools", type=tool_list, default=list(TOOLS), help="comma-separated, or 'all' (default)")
    commands.add_parser("phones", help="list phones")
    allow = commands.add_parser("allow", help="set which tools a phone may use")
    allow.add_argument("id")
    allow.add_argument("tools", type=tool_list, help="comma-separated, 'all' or 'none'")
    commands.add_parser("revoke", help="remove a phone").add_argument("id")
    commands.add_parser("reset-certificate", help="let a phone get a new certificate, for example after it expired").add_argument("id")
    commands.add_parser("new-ca-key", help="make the key for getting certificates from step-ca").add_argument("file")
    assistant = commands.add_parser("add-assistant", help="make a key for one assistant, such as a Hermes profile")
    assistant.add_argument("name")
    assistant.add_argument("--phones", default="", help="IDs of the phones it may use, comma-separated (default: none)")
    commands.add_parser("assistants", help="list assistants")
    commands.add_parser("remove-assistant", help="remove an assistant; its key stops working").add_argument("id")
    commands.add_parser("audit", help="show recent calls").add_argument("-n", type=int, default=30)
    commands.add_parser("set-admin-password", help="set or change the admin page's password")
    args = parser.parse_args()

    if args.command == "serve":
        from .server import run
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        for noisy in ("mcp", "httpx"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        asyncio.run(run(from_env()))
        return

    if args.command == "new-ca-key":
        return new_ca_key(args.file)

    store = Store(db_path())
    match args.command:
        case "add-phone":
            add_phone(store, args.name, args.tools)
        case "phones":
            for d in store.devices():
                tools = "all tools" if set(d.tools) == set(TOOLS) else ", ".join(d.tools) or "no tools"
                print(f"{d.id}  {d.name}  [{d.model or 'model unknown'}]  ({'blocked' if d.blocked else ago(d.last_seen)})  {tools}")
        case "allow":
            print("Updated." if store.set_tools(args.id, args.tools) else "No such phone.")
        case "revoke":
            print("Revoked; it is disconnected within a few seconds." if store.revoke(args.id) else "No such phone.")
        case "reset-certificate":
            print("Done; it gets a new certificate when it connects." if store.reset_certificate(args.id) else "No such phone.")
        case "add-assistant":
            phones = [p.strip() for p in args.phones.split(",") if p.strip()]
            if unknown := set(phones) - {d.id for d in store.devices()}:
                raise SystemExit(f"No such phone: {', '.join(sorted(unknown))}. Nothing was made.")
            print(store.add_assistant(args.name, phones)[1])  # only the key, so it can be piped into a file
        case "assistants":
            names = {d.id: d.name for d in store.devices()}
            for a in store.assistants():
                print(f"{a.id}  {a.name}  (last used: {'just now' if ago(a.last_used) == 'online' else ago(a.last_used)})  {', '.join(sorted(names[p] for p in a.phones)) or 'no phones'}")
        case "remove-assistant":
            print("Removed; its key no longer works." if store.remove_assistant(args.id) else "No such assistant.")
        case "set-admin-password":
            set_admin_password(store)
        case "audit":
            for a in reversed(store.recent_audit(args.n)):
                when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(a["at"]))
                print(f"{when}  {a['name'] or '-'}  {a['tool']}  {a['outcome']}  by {a['assistant_name'] or '-'}  {a['ms']} ms")


def new_ca_key(path: str):
    from . import certificates
    private, provisioner = certificates.new_ca_key(os.environ.get("CA_PROVISIONER", "").strip() or Settings.ca_provisioner)
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(private, f)
    except OSError as e:
        raise SystemExit(f"Nothing was made: {e}") from None
    print(f"Saved the private key in {path}. Keep it on this server.\n"
          "Copy step-ca/phone.tpl to the CA's templates and add this to authority.provisioners in its ca.json:\n")
    print(json.dumps(provisioner, indent=2))


def set_admin_password(store: Store):
    password = getpass.getpass(f"New admin password (at least {MIN_PASSWORD} characters): ")
    if len(password) < MIN_PASSWORD:
        raise SystemExit("Too short; nothing was changed.")
    if getpass.getpass("Again: ") != password:
        raise SystemExit("They don't match; nothing was changed.")
    store.set_admin_password(password)
    print("Saved. Anyone signed in to the admin page must sign in again.")


def add_phone(store: Store, name: str, tools: list[str]):
    url = os.environ.get("PUBLIC_URL", "").rstrip("/")
    code = store.create_pairing(name, tools, Settings.pairing_lifetime)
    print(f"Pairing code for {name}: {code}\nWorks once, for {Settings.pairing_lifetime // 60} minutes.")
    if not url:
        print("Set PUBLIC_URL to also get a QR code.")
        return
    import segno
    print(f"Server: {url}\n")
    segno.make(pairing_link(url, code), error="m").terminal(compact=True)


if __name__ == "__main__":
    main()
