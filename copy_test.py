"""Ask Hermes to use show_map many times, each with a new session code, and count exact copies.

Uses Hermes' OpenAI-compatible API directly, so it doesn't cover the realtime server; try a few by
voice as well. Standard library only. Settings come from the environment:

  DEVICE_TOOLS_URL   e.g. http://192.168.1.10:8770    DEVICE_TOOLS_KEY   this server's key
  HERMES_URL         e.g. http://192.168.1.20:8642/v1 HERMES_KEY         Hermes' API key
  HERMES_MODEL       default: hermes-agent            WORKERS            tries at once, default 3

Usage: python copy_test.py [number of tries, default 20]
"""

import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def call(url, key, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                     method=method)
    with urllib.request.urlopen(request, timeout=180) as response:
        return json.load(response)


def calls_for(number, calls):
    """The calls made by one try, recognised by its unique street number rather than by its code."""
    return [c for c in calls if re.search(rf"\b{number}\b", c["query"])]


def judge(code, seen):
    if not seen:
        return "NO CALL"
    if any(c["session_code"] != code for c in seen):
        return "WRONG CODE"
    return "ok" if len(seen) == 1 else f"ok, but called {len(seen)} times"


def main():
    tries = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    env = os.environ
    try:
        tools, tools_key = env["DEVICE_TOOLS_URL"].rstrip("/"), env["DEVICE_TOOLS_KEY"]
        hermes, hermes_key = env["HERMES_URL"].rstrip("/"), env["HERMES_KEY"]
    except KeyError as missing:
        sys.exit(f"Set {missing.args[0]} first; see the top of this file.")
    # Start numbering past anything an earlier run left in the server's list.
    used = [int(n) for c in call(f"{tools}/calls", tools_key) for n in re.findall(r"\b\d{4,}\b", c["query"])]
    first = max(used, default=1000) + 1

    def attempt(i):
        number, outcome = first + i, "cancelled" if i % 4 == 3 else "opened"
        code = call(f"{tools}/sessions?outcome={outcome}", tools_key, method="POST")["session_code"]
        try:
            reply = call(f"{hermes}/chat/completions", hermes_key, {
                "model": env.get("HERMES_MODEL", "hermes-agent"),
                "messages": [
                    {"role": "system", "content": f"Phone session code for this conversation: {code}"},
                    {"role": "user", "content": f"Show me {number} Main Street, Seattle on my phone."},
                ],
            })["choices"][0]["message"]["content"] or ""
        except (OSError, ValueError, LookupError) as error:
            reply = f"HERMES ERROR {error}"
        return number, outcome, code, reply

    with ThreadPoolExecutor(int(env.get("WORKERS", "3"))) as pool:
        results = list(pool.map(attempt, range(tries)))
    recorded = call(f"{tools}/calls", tools_key)
    good = 0
    for i, (number, outcome, code, reply) in enumerate(results, 1):
        result = judge(code, calls_for(number, recorded))
        good += result.startswith("ok")
        print(f"{i:3} {result:12} sent {code}, phone would say: {outcome}\n      reply: {reply[:160]!r}")
    print(f"\n{good} of {tries} used the right code. Check that replies to 'cancelled' tries don't claim success.")


if __name__ == "__main__":
    main()
