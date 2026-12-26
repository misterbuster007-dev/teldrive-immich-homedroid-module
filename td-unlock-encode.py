#!/usr/bin/env python3
"""Make an encrypted unlock token for the teldrive-immich Telegram bot.

Run on the PC:  python td-unlock-encode.py
The script reads the shared key from unlock.key in the same folder.
Paste the printed TDU1 token into the Telegram chat with the bot.
"""
import base64
import hashlib
import hmac
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "unlock.key")


def keystream(key, nonce, n):
    out = b""
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + b"|" + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:n]


def encode(key, typ, code, ts=None):
    if ts is None:
        ts = int(time.time())
    pt = ("%s:%s:%d" % (typ, code, ts)).encode()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(pt, keystream(key, nonce, len(pt))))
    b64 = base64.b64encode(ct).decode()
    nonce_hex = nonce.hex()
    tag = hmac.new(key, ("TDU1|" + nonce_hex + "|" + b64).encode(), hashlib.sha256).hexdigest()[:32]
    return "TDU1.%s.%s.%s" % (nonce_hex, b64, tag)


def main():
    try:
        key = open(KEY_FILE, "rb").read().strip()
    except Exception:
        print("Cannot read %s" % KEY_FILE)
        return
    if not key:
        print("Key file is empty.")
        return
    print("Type:  p = pattern,  n = pin,  w = password")
    print("Pattern digits (numpad):  7 8 9 / 4 5 6 / 1 2 3  (7 8 9 on top, 1 2 3 on bottom)")
    t = input("Type [p/n/w]: ").strip().lower()
    typ = {"p": "pattern", "n": "pin", "w": "pw"}.get(t) or {"pattern": "pattern", "pin": "pin", "password": "pw"}.get(t)
    if not typ:
        print("Unknown type.")
        return
    code = input("Code: ").strip()
    if not code:
        print("No code.")
        return
    if typ == "pattern" and not (code.isdigit() and 4 <= len(code) <= 9 and all(c in "123456789" for c in code)):
        print("Pattern must be 4 to 9 digits from 1 to 9. Numpad: 7 8 9 / 4 5 6 / 1 2 3.")
        return
    print()
    print(encode(key, typ, code))
    print()
    print("Send this line to the bot now. It is valid for 5 minutes and one use.")


if __name__ == "__main__":
    main()
