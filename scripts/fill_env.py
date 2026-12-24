#!/usr/bin/env python3
"""Fill empty settings in a .env file from Bitwarden. Never prints a secret value.

Usage: python3 fill_env.py PATH_TO_ENV"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# setting -> (what it is, suggested search)
SETTINGS = {
    "YNAB_API_KEY": ("YNAB personal access token", "ynab"),
    "ANTHROPIC_API_KEY": ("Anthropic API key, for AI categorization with Claude", "anthropic"),
    "GEMINI_API_KEY": ("Google Gemini API key, for AI categorization with Gemini", "gemini"),
    "SMTP_USER": ("optional: email login that sends the digests", "gmail"),
    "SMTP_PASSWORD": ("optional: app password for that login", "gmail"),
    "NOTIFY_EMAIL_TO": ("optional: who gets the digests, comma-separated", None),
    "YNAB_BUDGET_ID": ("optional: blank means your last-used budget", None),
}


def bw(*args, session=None):
    env = {**os.environ, **({"BW_SESSION": session} if session else {})}
    # stderr stays on the terminal so Bitwarden can prompt and explain errors.
    done = subprocess.run(["bw", *args], stdout=subprocess.PIPE, text=True, env=env)
    if done.returncode:
        sys.exit(f"bw {args[0]} failed; .env was not changed.")
    return done.stdout.strip()


def choose(prompt, labels):
    for i, label in enumerate(labels, 1):
        print(f"    {i}. {label}")
    while True:
        answer = input(f"  {prompt} (number, Enter to go back): ").strip()
        if not answer:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(labels):
            return int(answer) - 1


def fields(item):
    login = item.get("login") or {}
    found = [("username", login.get("username")), ("password", login.get("password"))]
    found += [(f"field: {f.get('name')}", f.get("value")) for f in item.get("fields") or []]
    found.append(("notes (whole text)", item.get("notes")))
    return [(name, value) for name, value in found if value]


def from_vault(suggested, session):
    while True:
        prompt = f"  Search Bitwarden for [{suggested}], * to list everything, - to skip: "
        term = input(prompt).strip() or suggested
        if term == "-":
            return None
        search = [] if term == "*" else ["--search", term]
        items = json.loads(bw("list", "items", *search, session=session))
        if not items:
            print("    No items found. Try part of the item's name, or * to list everything.")
            for place in ("archived", "trash"):
                hidden = json.loads(bw("list", "items", f"--{place}", *search, session=session))
                if hidden:
                    names = ", ".join(i["name"] for i in hidden)
                    print(f"    Found in {place}; restore it in Bitwarden to use it: {names}")
            continue
        items.sort(key=lambda i: i["name"].lower())
        labels = [
            i["name"] + (f" ({u})" if (u := (i.get("login") or {}).get("username")) else "")
            for i in items
        ]
        picked = choose("Which item?", labels)
        if picked is None:
            continue
        options = fields(items[picked])
        if not options:
            print("    That item has no values.")
            continue
        part = choose("Which part of it?", [name for name, _ in options])
        if part is not None:
            return options[part][1].strip()


def quote(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = Path(sys.argv[1])
    text = path.read_text() if path.exists() else ""
    empty = re.compile(rf"^({'|'.join(SETTINGS)})=[ \t]*(?:''|\"\")?[ \t]*$", re.M)
    present = set(re.findall(r"^([A-Z_]+)=", text, re.M))
    todo = [k for k in SETTINGS if k not in present or k in empty.findall(text)]
    for key in SETTINGS:
        if key not in todo:
            print(f"{key}: already set, leaving it alone")
    if not todo:
        return

    session = bw("unlock", "--raw")
    try:
        bw("sync", session=session)
        values = {}
        for key in todo:
            about, suggested = SETTINGS[key]
            print(f"\n{key}: {about}")
            value = (
                from_vault(suggested, session)
                if suggested
                else input("  Type a value, or Enter to skip: ").strip()
            )
            if value:
                values[key] = value
    finally:
        subprocess.run(["bw", "lock"], stdout=subprocess.DEVNULL)

    for key, value in values.items():
        line = f"{key}={quote(value)}"
        text, n = re.subn(rf"^{key}=.*$", lambda _, line=line: line, text, flags=re.M)
        if not n:
            text = text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    # Private from the start (0600), and swapped in whole.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    print(f"\nWrote {', '.join(values) or 'nothing new'} to {path} (readable only by you).")
    print("Bitwarden is locked again.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt, EOFError:
        sys.exit("\nCancelled; .env was not changed.")
