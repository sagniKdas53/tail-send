"""What is being sent or received, and what has arrived.

The receiver and each send window write this, and the tray reads it.
"""
import glob
import json
import os
import time

from . import core

KEEP = 10
STALE = 20  # seconds without an update before "arriving now" is no longer believed


def path():
    return os.path.join(core.xdg("XDG_STATE_HOME", ".local/state"), core.APP, "received.json")


def read():
    try:
        with open(path(), encoding="utf-8") as handle:
            data = json.load(handle)
        incoming, received = data["incoming"], data["received"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"incoming": None, "received": []}
    if incoming and time.time() - incoming["time"] > STALE:
        incoming = None
    return {"incoming": incoming, "received": received}


def _write(data, target=None):
    """Only for display, so a full disk here must never stop a file from being saved."""
    target = target or path()
    temp = target + ".new"
    try:
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temp, target)
    except (OSError, UnicodeEncodeError) as err:
        print(f"could not update the history: {err}")


def set_incoming(name, percent):
    _write({**read(), "incoming": {"name": name, "percent": percent, "time": time.time()}})


def clear_incoming():
    data = read()
    _write({**data, "incoming": None})


def add_received(paths):
    data = read()
    new = [{"path": p, "time": time.time()} for p in reversed(paths)]
    _write({"incoming": None, "received": (new + data["received"])[:KEEP]})


def _sending_path(ident):
    return os.path.join(os.path.dirname(path()), f"sending-{ident}.json")


def set_sending(ident, device, percent):
    """ident tells transfers apart, since several windows can be sending at once."""
    _write({"device": device, "percent": percent, "time": time.time()}, _sending_path(ident))


def clear_sending(ident):
    try:
        os.unlink(_sending_path(ident))
    except OSError:
        pass


def read_sending():
    found = []
    for name in sorted(glob.glob(glob.escape(os.path.dirname(path())) + "/sending-*.json")):
        try:
            with open(name, encoding="utf-8") as handle:
                data = json.load(handle)
            if time.time() - data["time"] <= STALE:
                found.append(data)
            elif time.time() - data["time"] > 3600:  # left by a window that crashed
                os.unlink(name)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found
