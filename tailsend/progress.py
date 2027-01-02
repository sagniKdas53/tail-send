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

from . import local


@dataclass
class Incoming:
    name: str
    received: int
    size: int  # -1 when the sender didn't say

    @property
    def percent(self):
        return min(99, self.received * 100 // self.size) if self.size > 0 else None


def parse_incoming(data):
    return [Incoming(f.get("Name", ""), f.get("Received", 0), f.get("DeclaredSize", -1))
            for f in data if not f.get("Done")]


def parse_outgoing(data):
    """Bytes the other device has taken so far, by file name."""
    return {urllib.parse.unquote(f.get("Name", "")): f.get("Sent", 0)
            for f in data if not f.get("Finished")}


class Watcher(threading.Thread):
    """files is what is arriving and sent is what is leaving.

    reports_sent is only true once Tailscale has said something about outgoing files. Versions
    that never do must not look like a device that isn't answering.
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.files = []
        self.sent = {}
        self.reports_sent = False
        self._link = None

    def stop(self):
        try:
            self._link.sock.shutdown(socket.SHUT_RDWR)  # wakes the thread up, which then tidies
        except (OSError, AttributeError):
            pass

    def run(self):
        link = self._link = local.Connection()
        reply = None
        try:
            link.request("GET", local.API + "watch-ipn-bus?mask=0")
            sock = link.sock  # http.client lets go of it once the reply starts
            reply = link.getresponse()
            link.sock = sock
            if reply.status != 200:
                print(f"no progress details: Tailscale answered {reply.status}")
                return
            while line := reply.readline():
                data = json.loads(line)
                if data.get("IncomingFiles") is not None:
                    self.files = parse_incoming(data["IncomingFiles"])
                if data.get("OutgoingFiles") is not None:
                    self.sent = parse_outgoing(data["OutgoingFiles"])
                    self.reports_sent = True
        except (local.Unavailable, OSError, http.client.HTTPException, ValueError, AttributeError, TypeError) as err:
            print(f"no progress details: {err}")
        finally:
            self.reports_sent = False
            self.files = []
            self.sent = {}
            if reply:
                reply.close()
            link.close()
