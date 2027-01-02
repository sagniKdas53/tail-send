#!/usr/bin/python3
"""Stands in for the tailscale CLI, following the rules in Tailscale's own source.

FAKE_TS points at a folder: inbox/ holds arriving files, sent/ what was sent.
"""
import json
import os
import re
import shutil
import sys
import time

ROOT = os.environ["FAKE_TS"]
INBOX, SENT = os.path.join(ROOT, "inbox"), os.path.join(ROOT, "sent")
BAD = re.compile(r'[\\/:*"<>|]')
args = sys.argv[1:]
with open(os.path.join(ROOT, "commands"), "a", encoding="utf-8") as record:
    record.write(" ".join(args) + "\n")


def fail(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def waiting():
    return sorted(n for n in os.listdir(INBOX) if not n.endswith((".partial", ".deleted")))


if os.path.exists(os.path.join(ROOT, "denied")) and args[:1] == ["file"] and "--targets" not in args:
    fail("Access denied: file access denied\n\nUse 'sudo tailscale file ...'.")

if args[:3] == ["file", "cp", "--targets"]:
    print("100.64.0.2\ttab\n100.64.0.3\tpi5\n100.64.0.4\told-phone\toffline; last seen 72h0m0s ago")
elif args[:2] == ["status", "--json"]:
    def peer(name, ip, system, online=True, **more):
        return {"DNSName": f"{name}.tail1234.ts.net.", "HostName": name, "TailscaleIPs": [ip, "fd7a::1"],
                "OS": system, "Online": online, **more}
    peers = [peer("tab", "100.64.0.2", "android", not os.path.exists(os.path.join(ROOT, "tab-off"))),
             peer("pi5", "100.64.0.3", "linux", TaildropTarget=1),
             peer("old-phone", "100.64.0.4", "iOS", False, LastSeen="2026-12-20T08:00:00.1Z"),
             peer("tagged", "100.64.0.5", "linux", Tags=["tag:server"], TaildropTarget=9),
             peer("se-got-wg-001", "100.64.0.6", "", Tags=["tag:mullvad-exit-node"])]
    print(json.dumps({"BackendState": "Stopped" if os.path.exists(os.path.join(ROOT, "down")) else "Running",
                      "Self": {**peer("laptop", "100.64.0.1", "linux"), "UserID": 42},
                      "User": {"42": {"LoginName": "me@example.com"}}, "Peer": dict(enumerate(peers))}))
elif args[:1] == ["ping"]:
    ip = args[-1]
    if ip == "100.64.0.2":
        print("pong from tab (100.64.0.2) via DERP(blr) in 85ms\npong from tab (100.64.0.2) via DERP(blr) in 61ms")
        fail("direct connection not established")
    if ip == "100.64.0.5":
        fail(f'ping "{ip}" timed out\nno reply')
    print(f"pong from pi5 ({ip}) via DERP(blr) in 90ms\npong from pi5 ({ip}) via 192.168.1.5:41641 in 4ms")
elif args == ["down"]:
    with open(os.path.join(ROOT, "down"), "w", encoding="utf-8"):
        pass
elif args == ["up"]:
    os.unlink(os.path.join(ROOT, "down"))
elif args[:1] == ["status"]:
    print("fine")
elif args[:2] == ["file", "cp"]:
    name = next(a[7:] for a in args if a.startswith("--name="))
    path, target = args[args.index("--") + 1:]
    if not target.endswith(":"):
        fail("final argument to 'tailscale file cp' must end in colon")
    if os.path.isdir(path):
        fail("directories not supported")
    if BAD.search(name) or name.strip() != name or len(name.encode()) > 255:
        fail("400 Bad Request: invalid filename")
    if os.path.exists(os.path.join(ROOT, "asleep")):  # the device never answers
        with open(path, "rb") as src:
            src.read()
            print("\r\x1b[K# warning: tab is not replying; trying anyway", file=sys.stderr, flush=True)
            time.sleep(float(os.environ.get("FAKE_DIAL", "600")))
        fail("502 Bad Gateway: ")
    rate = float(os.environ.get("FAKE_RATE", "0"))
    with open(path, "rb") as src, open(os.path.join(SENT, name), "wb") as dst:
        while chunk := src.read(1 << 20):
            dst.write(chunk)
            if rate:
                time.sleep(len(chunk) / rate)
elif args[:2] == ["file", "get"]:
    folder = args[-1]
    while "--wait" in args and not waiting():
        time.sleep(0.05)
    moved = 0
    for name in waiting():
        stem, ext = os.path.splitext(name)
        target, n = os.path.join(folder, name), 0
        while os.path.exists(target):
            n += 1
            target = os.path.join(folder, f"{stem} ({n}){ext}")
        shutil.copyfile(os.path.join(INBOX, name), target)
        if os.path.exists(os.path.join(ROOT, "fail-after-one")) and moved == 1:
            with open(target, "r+b") as half:
                half.truncate(3)
            fail("failed to write: no space left on device")
        print(f"wrote {name} as {target} ({os.path.getsize(target)} bytes)")
        os.unlink(os.path.join(INBOX, name))
        moved += 1
    print(f"moved {moved}/{moved} files")
elif args[:1] == ["set"]:
    with open(os.path.join(ROOT, "set"), "a", encoding="utf-8") as log:
        log.write(" ".join(args) + "\n")
elif args[:2] == ["debug", "prefs"]:
    print('{\n\t"OperatorUser": "",\n}')
else:
    fail(f"fake tailscale doesn't know {args}")
