#!/usr/bin/env python3
"""CentienC license key admin — run from any machine with python3.

Manages keys on the license server: look up, generate, revoke,
un-revoke, reset (revoke+reissue), and clear activation seats.

Usage:
    python3 license_admin.py            # interactive menu
    ADMIN_TOKEN=... python3 license_admin.py keys customer@example.com

The admin token is read from $ADMIN_TOKEN or prompted for (input hidden).
Server URL defaults to https://centienc.joshuagoth.com/license — override
with $LICENSE_SERVER.
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.request

SERVER = os.environ.get("LICENSE_SERVER", "https://centienc.joshuagoth.com/license").rstrip("/")


def _token() -> str:
    tok = os.environ.get("ADMIN_TOKEN", "").strip()
    if tok:
        return tok
    return getpass.getpass("Admin token: ").strip()


def api(method: str, path: str, token: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{SERVER}{path}", method=method, data=data,
        headers={"X-Admin-Token": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {"detail": str(e)}


def show(resp):
    print(json.dumps(resp, indent=2) if isinstance(resp, dict) else resp)


def lookup(token):
    q = input("Key or email to look up: ").strip()
    if not q:
        return
    code, data = api("GET", f"/admin/keys?q={urllib.parse.quote(q)}", token)
    if code != 200:
        print(f"Error {code}:", data)
        return
    keys = data.get("keys", [])
    if not keys:
        print("No licenses found.")
        return
    for k in keys:
        status = "REVOKED" if k.get("revoked") else "active"
        exp = k.get("expires") or "never"
        print(f"\n{status.upper()}  {k['key_text']}")
        print(f"  email={k['email']}  tier={k['tier']}  expires={exp}")
        print(f"  seats={k.get('seats', 0)}/{2}  stripe={k.get('stripe_id') or '-'}  created={k.get('created_at')}")


def generate(token):
    email = input("Customer email: ").strip()
    tier = input("Tier [pro]: ").strip() or "pro"
    days = input("Expires in days [365]: ").strip() or "365"
    code, data = api("POST", "/generate", token,
                     {"email": email, "tier": tier, "expires_days": int(days)})
    show(data)


def _pick_key(prompt="License key (CENT-…): "):
    return input(prompt).strip()


def revoke(token, unrevoke=False):
    key = _pick_key()
    if not key:
        return
    path = "/admin/unrevoke" if unrevoke else "/admin/revoke"
    code, data = api("POST", path, token, {"key": key})
    show(data)


def reset(token):
    print("Reset = revoke old key + issue a fresh one (emailed to customer).")
    key = _pick_key("Old key or leave blank + give email below: ")
    email = ""
    if not key:
        email = input("Customer email: ").strip()
    code, data = api("POST", "/admin/reset", token,
                     {"key": key, "email": email})
    show(data)


def seats(token):
    key = _pick_key()
    if not key:
        return
    code, data = api("POST", "/admin/seats/reset", token, {"key": key})
    show(data)


MENU = [
    ("Look up a license (key/email)", lookup),
    ("Generate a new key", generate),
    ("Revoke a key", lambda t: revoke(t, False)),
    ("Un-revoke a key", lambda t: revoke(t, True)),
    ("Reset key (revoke + reissue, emails customer)", reset),
    ("Clear activation seats for a key", seats),
    ("Quit", None),
]


def main():
    args = sys.argv[1:]
    token = _token()
    if args and args[0] == "keys":
        lookup(token) if len(args) < 2 else api("GET", f"/admin/keys?q={urllib.parse.quote(args[1])}", token)
        return
    while True:
        print("\n=== CentienC License Admin ===")
        for i, (label, _) in enumerate(MENU, 1):
            print(f"  {i}. {label}")
        try:
            choice = input("\nChoice: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice == "7" or choice.lower() in ("q", "quit"):
            return
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(MENU) - 1:
                MENU[idx][1](token)
        except ValueError:
            print("Invalid choice")


if __name__ == "__main__":
    main()
