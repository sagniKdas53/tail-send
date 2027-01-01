"""Live progress of incoming files, read from tailscaled's local socket.

This is an extra. Tailscale doesn't promise to keep this interface stable, so any problem
here just means that files arrive without a percentage.
"""
import http.client
import json
import socket
import threading
from dataclasses import dataclass

SOCKETS = ("/run/tailscale/tailscaled.sock", "/var/run/tailscale/tailscaled.sock")


@dataclass
class Incoming:
    name: str
    received: int
    size: int  # -1 when the sender didn't say

    @property
    def percent(self):
        return min(99, self.received * 100 // self.size) if self.size > 0 else None


class _Local(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("local-tailscaled.sock")  # the only host name tailscaled accepts

    def connect(self):
        error = None
        for path in SOCKETS:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.sock.connect(path)
                return
            except OSError as err:
                self.sock.close()
                error = err
        raise error


def parse(line):
    """The files in one notification, or None if it was about something else."""
    found = json.loads(line).get("IncomingFiles")
    if found is None:
        return None
    return [Incoming(f.get("Name", ""), f.get("Received", 0), f.get("DeclaredSize", -1))
            for f in found if not f.get("Done")]


class IncomingWatcher(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.files = []

    def run(self):
        link = _Local()
        reply = None
        try:
            link.request("GET", "/localapi/v0/watch-ipn-bus?mask=0")
            reply = link.getresponse()
            if reply.status != 200:
                print(f"no progress details: Tailscale answered {reply.status}")
                return
            while line := reply.readline():
                files = parse(line)
                if files is not None:
                    self.files = files
        except (OSError, http.client.HTTPException, ValueError, AttributeError, TypeError) as err:
            print(f"no progress details: {err}")
        finally:
            self.files = []
            if reply:
                reply.close()
            link.close()
