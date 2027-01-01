"""Live progress of files in both directions, read from tailscaled's local socket.

This is an extra. Tailscale doesn't promise to keep this interface stable, so any problem
here just means that files travel without a percentage.
"""
import http.client
import json
import socket
import threading
import urllib.parse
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


def parse_incoming(data):
    return [Incoming(f.get("Name", ""), f.get("Received", 0), f.get("DeclaredSize", -1))
            for f in data if not f.get("Done")]


def parse_outgoing(data):
    """Bytes the other device has taken so far, by file name."""
    return {urllib.parse.unquote(f.get("Name", "")): f.get("Sent", 0)
            for f in data if not f.get("Finished")}


class Watcher(threading.Thread):
    """files is what is arriving and sent is what is leaving. connected says if they're known."""

    def __init__(self):
        super().__init__(daemon=True)
        self.files = []
        self.sent = {}
        self.connected = False
        self._link = None

    def stop(self):
        try:
            self._link.sock.shutdown(socket.SHUT_RDWR)  # wakes the thread up, which then tidies
        except (OSError, AttributeError):
            pass

    def run(self):
        link = self._link = _Local()
        reply = None
        try:
            link.request("GET", "/localapi/v0/watch-ipn-bus?mask=0")
            sock = link.sock  # http.client lets go of it once the reply starts
            reply = link.getresponse()
            link.sock = sock
            if reply.status != 200:
                print(f"no progress details: Tailscale answered {reply.status}")
                return
            self.connected = True
            while line := reply.readline():
                data = json.loads(line)
                if data.get("IncomingFiles") is not None:
                    self.files = parse_incoming(data["IncomingFiles"])
                if data.get("OutgoingFiles") is not None:
                    self.sent = parse_outgoing(data["OutgoingFiles"])
        except (OSError, http.client.HTTPException, ValueError, AttributeError, TypeError) as err:
            print(f"no progress details: {err}")
        finally:
            self.connected = False
            self.files = []
            self.sent = {}
            if reply:
                reply.close()
            link.close()
