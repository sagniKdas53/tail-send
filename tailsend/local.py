"""Talks to tailscaled through its local socket, the way the `tailscale` command does.

That saves starting a program for every question, and it tells us more. Tailscale doesn't promise
to keep this interface the same, so callers treat Unavailable as "use the command instead".
"""
import http.client
import json
import os
import socket
import threading
import urllib.parse

SOCKETS = ("/run/tailscale/tailscaled.sock", "/var/run/tailscale/tailscaled.sock")
API = "/localapi/v0/"
CHUNK = 1 << 20


class Unavailable(Exception):
    """There's no socket, or it doesn't know this request."""


class Refused(Exception):
    """tailscaled understood, and said no. The message is its own."""


class Connection(http.client.HTTPConnection):
    def __init__(self, timeout=None):
        super().__init__("local-tailscaled.sock", timeout=timeout)  # the only host name it accepts

    def connect(self):
        error = None
        for path in SOCKETS:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            try:
                self.sock.connect(path)
                return
            except OSError as err:
                self.sock.close()
                self.sock = None
                error = err
        raise Unavailable(str(error))


def _complaint(status, body):
    text = body.decode("utf-8", "replace").strip()
    try:
        text = json.loads(text)["error"]
    except (ValueError, KeyError, TypeError):
        pass
    return f"{status}: {text}"


def _open(link, method, path):
    """Send a request without a body, and return the reply if it's a good one."""
    try:
        link.request(method, API + path)
        reply = link.getresponse()
        if reply.status in (404, 405, 501):
            raise Unavailable(f"tailscaled doesn't know {path.split('?')[0]}")
        if reply.status not in (200, 204):
            raise Refused(_complaint(reply.status, reply.read()))
        return reply
    except (OSError, http.client.HTTPException) as err:
        raise Refused(f"tailscaled stopped answering: {err}") from err


def ask(method, path, timeout=10):
    link = Connection(timeout)
    try:
        return _open(link, method, path).read()
    except (OSError, http.client.HTTPException) as err:
        raise Refused(f"tailscaled stopped answering: {err}") from err
    finally:
        link.close()


def ask_json(method, path, timeout=10):
    try:
        return json.loads(ask(method, path, timeout))
    except ValueError as err:
        raise Unavailable(f"tailscaled answered {path.split('?')[0]} with something else") from err


# ---------------------------------------------------------------- the inbox

def waiting():
    """Complete files in the inbox, as (name, size). Files still arriving aren't listed."""
    try:
        return [(f["Name"], f["Size"]) for f in ask_json("GET", "files/") or []]
    except (KeyError, TypeError) as err:
        raise Unavailable("tailscaled lists files in a new way") from err


def fetch(name, target, tick=lambda: None):
    """Copy a file out of the inbox, and make sure that it's on the disk."""
    link = Connection(60)
    try:
        reply = _open(link, "GET", "files/" + urllib.parse.quote(name, safe=""))
        expected, got = reply.length, 0  # length counts down while reading
        with open(target, "wb") as handle:
            while True:
                try:
                    chunk = reply.read(CHUNK)
                except (OSError, http.client.HTTPException) as err:
                    raise Refused(f"tailscaled stopped answering: {err}") from err
                if not chunk:
                    break
                handle.write(chunk)
                got += len(chunk)
                tick()
            handle.flush()
            os.fsync(handle.fileno())
        if expected is not None and got != expected:
            raise Refused(f"only {got} of {expected} bytes arrived")
    finally:
        link.close()


def delete(name):
    ask("DELETE", "files/" + urllib.parse.quote(name, safe=""))


# ---------------------------------------------------------------- sending

class Upload:
    """Hands one file to tailscaled in the background."""

    def __init__(self, device, name, path):
        self.device, self.name, self.path = device, name, path
        self.pushed = 0
        self.problem = None      # what went wrong, in tailscaled's words
        self.unavailable = False
        self._link = Connection()
        self._sock = None
        self._done = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def wait(self, timeout):
        return self._done.wait(timeout)

    def offset(self):
        return self.pushed

    def stop(self):
        if self._sock:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._done.wait(5)

    def _run(self):
        try:
            with open(self.path, "rb") as source:
                self._send(source, os.fstat(source.fileno()).st_size)
        except Unavailable:
            self.unavailable = True
        except (OSError, http.client.HTTPException) as err:
            self.problem = self.problem or str(err) or type(err).__name__
        finally:
            self._link.close()
            self._done.set()

    def _send(self, source, size):
        link = self._link
        link.putrequest("PUT", f"{API}file-put/{urllib.parse.quote(self.device, safe='')}/"
                               f"{urllib.parse.quote(self.name, safe='')}")
        link.putheader("Content-Length", str(size))
        link.endheaders()
        sock = self._sock = link.sock
        try:
            while self.pushed < size:
                chunk = source.read(min(CHUNK // 4, size - self.pushed))
                if not chunk:
                    self.problem = "The file got shorter while it was being sent."
                    return
                sock.sendall(chunk)
                self.pushed += len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # it stopped listening, and its answer says why
        reply = link.getresponse()
        body = reply.read()
        if reply.status == 404 and b"page not found" in body:  # as opposed to "node not found"
            raise Unavailable("tailscaled doesn't know file-put")
        if reply.status != 200:
            self.problem = _complaint(reply.status, body)
