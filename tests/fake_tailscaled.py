"""Stands in for tailscaled's local socket, following the handlers in Tailscale's own source.

It shares its folders with fake_tailscale.py: inbox/ holds arriving files and sent/ what was sent.
"""
import json
import os
import re
import socketserver
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

BAD = re.compile(r'[\\/:*"<>|]')
PEERS = [("tab", "100.64.0.2", "android", True), ("pi5", "100.64.0.3", "linux", True),
         ("old-phone", "100.64.0.4", "iOS", False)]


class Daemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, root, sock):
        self.root = root
        self.unknown = ()           # requests that this version doesn't have
        self.messages = []          # what the notification stream says
        self.fetch_short = False    # the connection drops halfway through a file
        self.keep_files = False     # deleting from the inbox fails
        self.calls = []
        super().__init__(sock, Handler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # a cancelled upload hangs up on us

    def flag(self, name):
        """The same switches as the fake command: "denied" and "asleep"."""
        return os.path.exists(os.path.join(self.root, name))

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def address_string(self):
        return "local"

    def say(self, status, body=b"", kind="text/plain"):
        if not isinstance(body, bytes):
            body, kind = json.dumps(body).encode(), "application/json"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def handle_any(self):
        server = self.server
        path, _, query = self.path.partition("?")
        query = dict(urllib.parse.parse_qsl(query))
        route, _, rest = path.removeprefix("/localapi/v0/").partition("/")
        server.calls.append((self.command, route))
        if self.headers.get("Host") != "local-tailscaled.sock":
            return self.say(403, b"invalid localapi request\n")
        if route in server.unknown:
            return self.say(404, b"404 page not found\n")
        if server.flag("denied") and route in ("files", "file-put"):
            return self.say(403, b"file access denied\n")
        return getattr(self, "do_" + route.replace("-", "_"), lambda *_: self.say(404, b"?"))(rest, query)

    do_GET = do_PUT = do_POST = do_DELETE = handle_any

    def do_status(self, _rest, _query):
        def peer(name, ip, system, online):
            return {"ID": "n" + name, "DNSName": f"{name}.tail1234.ts.net.", "HostName": name, "OS": system,
                    "TailscaleIPs": [ip, "fd7a::1"], "Online": online, "LastSeen": "2026-12-20T08:00:00.1Z"}
        self.say(200, {"BackendState": "Running", "Self": {**peer("laptop", "100.64.0.1", "linux", True)},
                       "Peer": {p[0]: peer(*p) for p in PEERS}})

    def do_file_targets(self, _rest, _query):
        self.say(200, [{"Node": {"StableID": "n" + name, "Name": f"{name}.tail1234.ts.net.", "ComputedName": name,
                                 "Addresses": [ip + "/32"]}, "PeerAPIURL": f"http://{ip}:1"}
                       for name, ip, _, _ in PEERS])

    def do_ping(self, _rest, query):
        result = {"IP": query["ip"], "Err": "", "LatencySeconds": 0.0612, "Endpoint": "", "DERPRegionCode": "blr"}
        if query["ip"] == "100.64.0.3" and self.server.calls.count(("POST", "ping")) > 1:
            result.update(LatencySeconds=0.0041, Endpoint="192.168.1.5:41641")
        if query["ip"] == "100.64.0.5":
            result["Err"] = "no matching peer"
        self.say(200, result)

    def do_files(self, rest, _query):
        inbox = os.path.join(self.server.root, "inbox")
        name = urllib.parse.unquote(rest)
        path = os.path.join(inbox, name)
        if not rest:
            names = sorted(n for n in os.listdir(inbox) if not n.endswith((".partial", ".deleted")))
            return self.say(200, [{"Name": n, "Size": os.path.getsize(os.path.join(inbox, n))} for n in names] or None)
        if self.command == "DELETE":
            if self.server.keep_files:
                return self.say(500, b"permission denied\n")
            os.unlink(path)
            return self.say(204)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        self.close_connection = True
        left = size // 2 if self.server.fetch_short else size
        with open(path, "rb") as handle:
            while left and (chunk := handle.read(min(1 << 20, left))):
                self.wfile.write(chunk)
                left -= len(chunk)
        return None

    def do_file_put(self, rest, _query):
        device, _, name = rest.partition("/")
        name = urllib.parse.unquote(name)
        if device not in ["n" + p[0] for p in PEERS]:
            return self.say(404, b"node not found\n")
        if BAD.search(name) or name.strip() != name:
            return self.say(400, b"invalid filename\n")
        rate, left = float(os.environ.get("FAKE_RATE", "0")), int(self.headers["Content-Length"])
        if self.server.flag("asleep"):
            self.rfile.read(min(left, 200_000))
            time.sleep(float(os.environ.get("FAKE_DIAL", "600")))
            return self.say(502, b"")
        with open(os.path.join(self.server.root, "sent", name), "wb") as handle:
            while left and (chunk := self.rfile.read(min(1 << 18, left))):
                handle.write(chunk)
                left -= len(chunk)
                if rate:
                    time.sleep(len(chunk) / rate)
        return self.say(200, b"{}\n")

    def do_watch_ipn_bus(self, _rest, _query):
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for message in self.server.messages:
            body = json.dumps(message).encode() + b"\n"
            self.wfile.write(b"%x\r\n%s\r\n" % (len(body), body))
            time.sleep(0.1)
        try:
            self.connection.recv(1)  # until the other side goes away
        except OSError:
            pass
        self.close_connection = True
