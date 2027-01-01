"""What has arrived and what is arriving now. The receiver writes it, the tray reads it."""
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


def _write(data):
    """Only for display, so a full disk here must never stop a file from being saved."""
    temp = path() + ".new"
    try:
        os.makedirs(os.path.dirname(path()), mode=0o700, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temp, path())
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
