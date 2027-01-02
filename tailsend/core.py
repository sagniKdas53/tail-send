"""Everything that talks to the `tailscale` command or the disk. No GUI code here."""
import configparser
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone

from . import local, progress

APP = "tail-send"
# Taildrop refuses these in a file name, on every platform.
_BAD_CHARS = re.compile(r'[\\/:*"<>|]')
# The receiver appends ".<device id>.partial" while a file is in flight, so stay
# well below the 255-byte limit of most filesystems.
_MAX_NAME_BYTES = 200
SLOW_ANSWER = 12   # seconds without movement before saying that the device isn't responding
NO_ANSWER = 60     # ... and before giving up, if it never took a single byte
# Without real progress, what the command has read from disk is a fair guess for big files only:
# the first few hundred KB disappear into buffers at once, whether or not the device is there.
_GUESS_FROM = 20_000_000


class TailscaleError(Exception):
    """A failure with a message that is fit to show to the user."""


def xdg(var, default):
    return os.environ.get(var) or os.path.join(os.path.expanduser("~"), default)


def config_path():
    return os.path.join(xdg("XDG_CONFIG_HOME", ".config"), APP, "config.ini")


def cache_dir():
    path = os.path.join(xdg("XDG_CACHE_HOME", ".cache"), APP)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def load_config():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict({"receive": {"folder": ""}, "send": {"last_device": ""}})
    try:
        parser.read(config_path(), encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError) as err:
        print(f"ignoring unreadable config: {err}")
    return parser


def save_setting(section, key, value):
    parser = load_config()
    if not parser.has_section(section):
        parser.add_section(section)
    parser[section][key] = value
    path = config_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            parser.write(handle)
    except OSError as err:
        print(f"could not save a setting: {err}")


def remember_device(name):
    save_setting("send", "last_device", name)


def download_dir():
    """Where received files go: the config setting, else the desktop's Downloads."""
    chosen = load_config()["receive"]["folder"].strip()
    if chosen:
        return os.path.abspath(os.path.expanduser(chosen))
    home = os.path.expanduser("~")
    try:
        out = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    # xdg-user-dir answers with $HOME when Downloads isn't configured.
    return out if out and out != home else os.path.join(home, "Downloads")


def tailscale_bin():
    found = shutil.which("tailscale") or shutil.which("tailscale", path="/usr/bin:/usr/sbin:/usr/local/bin")
    if not found:
        raise TailscaleError("Tailscale isn't installed.")
    return found


def explain(stderr):
    """Turn the CLI's stderr into one sentence worth reading."""
    stderr = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", stderr)
    text = " ".join(line.strip() for line in stderr.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")).strip()
    low = text.lower()
    if "access denied" in low or "permission denied" in low:
        return ("Tailscale won't let this user send or receive files. Run: "
                "sudo tailscale set --operator=$USER")
    if "failed to connect to local" in low or "is tailscaled running" in low:
        return "The Tailscale service isn't running."
    if low.startswith("502") or "502 bad gateway" in low or "i/o timeout" in low or "deadline exceeded" in low:
        return "The other device didn't answer. Wake it up and check that Tailscale is connected on it."
    return text or "Tailscale stopped without saying why."


def run(args, timeout=15):
    try:
        done = subprocess.run([tailscale_bin(), *args], capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TailscaleError("Tailscale didn't answer in time.") from None
    if done.returncode:
        raise TailscaleError(explain(done.stderr or done.stdout))
    return done.stdout


def _refused(err):
    return TailscaleError(explain(str(err)))


# ---------------------------------------------------------------- devices

@dataclass
class Device:
    ip: str
    name: str
    online: bool
    detail: str = ""
    os: str = ""
    id: str = ""  # only known through the socket


def parse_targets(text):
    """Parse `tailscale file cp --targets`: ip, name and an optional note, tab separated."""
    devices = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 2 or not cols[0].strip():
            continue
        note = cols[2].strip() if len(cols) > 2 else ""
        devices.append(Device(cols[0].strip(), cols[1].strip(),
                              not note.startswith("offline"), note))
    return devices


def _devices_by_command():
    devices = parse_targets(run(["file", "cp", "--targets"]))
    try:
        peers = (json.loads(run(["status", "--json"])).get("Peer") or {}).values()
    except (TailscaleError, ValueError):
        peers = []  # only used for icons
    by_ip = {ip: peer for peer in peers for ip in peer.get("TailscaleIPs") or []}
    for device in devices:
        device.os = (by_ip.get(device.ip, {}).get("OS") or "").lower()
    return devices


def _devices_by_socket():
    peers = {peer.get("ID"): peer for peer in (local.ask_json("GET", "status").get("Peer") or {}).values()}
    devices = []
    for target in local.ask_json("GET", "file-targets"):
        node = target["Node"]
        peer = peers.get(node["StableID"], {})
        ips = peer.get("TailscaleIPs") or [a.split("/")[0] for a in node["Addresses"]]
        seen = ago(peer.get("LastSeen") or "")
        devices.append(Device(ips[0], node.get("ComputedName") or node["Name"].split(".")[0],
                              bool(peer.get("Online", node.get("Online"))),
                              f"Last seen {seen}" if seen else "", (peer.get("OS") or "").lower(),
                              node["StableID"]))
    return devices


def list_devices():
    try:
        devices = _devices_by_socket()
    except local.Refused as err:
        raise _refused(err) from err
    except (local.Unavailable, KeyError, TypeError, AttributeError, IndexError):
        devices = _devices_by_command()
    return sorted(devices, key=lambda d: (not d.online, d.name.lower()))


# ---------------------------------------------------------------- the tailnet

@dataclass
class Machine:
    name: str
    ip: str
    dns: str
    online: bool
    os: str = ""
    last_seen: str = ""
    can_receive: bool = True


@dataclass
class Tailnet:
    state: str  # Running, Stopped, NeedsLogin, ...
    me: Machine
    machines: list

    @property
    def running(self):
        return self.state == "Running"


def _machine(peer):
    dns = (peer.get("DNSName") or "").rstrip(".")
    ips = peer.get("TailscaleIPs") or [""]
    return Machine(dns.split(".")[0] or peer.get("HostName") or ips[0], ips[0], dns,
                   bool(peer.get("Online")), (peer.get("OS") or "").lower(), peer.get("LastSeen") or "",
                   # 0 unknown, 1 available, 5 only offline right now. The rest are reasons why not.
                   peer.get("TaildropTarget", 0) in (0, 1, 5))


def parse_status(text):
    data = json.loads(text)
    machines = [_machine(peer) for peer in (data.get("Peer") or {}).values()
                if not peer.get("ShareeNode") and "tag:mullvad-exit-node" not in (peer.get("Tags") or [])]
    return Tailnet(data.get("BackendState") or "", _machine(data.get("Self") or {}),
                   sorted(machines, key=lambda m: m.name.lower()))


def tailnet():
    try:
        try:
            text = local.ask("GET", "status")
        except local.Unavailable:
            text = run(["status", "--json"])
        return parse_status(text)
    except local.Refused as err:
        raise _refused(err) from err
    except (ValueError, AttributeError) as err:
        raise TailscaleError("Tailscale gave an answer that Tail Send doesn't understand.") from err


def ago(stamp, now=None):
    """"3 days ago" for a time like 2027-01-01T08:00:00.123Z, or nothing if it isn't known."""
    try:
        then = datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    if then.year < 2000:
        return ""
    seconds = ((now or datetime.now(timezone.utc)) - then).total_seconds()
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'s' if count > 1 else ''} ago"
    return "just now"


_PONG = re.compile(r"^pong from .* via (?P<via>\S+) in (?P<time>\S+)$", re.M)


def parse_ping(text):
    """The last pong, as "12ms, direct" or "85ms, relayed through blr". None without one."""
    pongs = list(_PONG.finditer(text))
    if not pongs:
        return None
    via, took = pongs[-1]["via"], pongs[-1]["time"]
    if via.startswith("DERP("):
        return f"{took}, relayed through {via[5:-1]}"
    return f"{took}, relayed by a device" if via.startswith("peer-relay(") else f"{took}, direct"


def describe_ping(result):
    took = f"{result['LatencySeconds'] * 1000:.0f}ms"
    if result.get("Endpoint"):
        return f"{took}, direct"
    if result.get("PeerRelay"):
        return f"{took}, relayed by a device"
    return f"{took}, relayed through {result.get('DERPRegionCode') or 'Tailscale'}"


def ping(ip):
    """None means no answer. The first replies often take a detour, so give a direct path a chance."""
    best = None
    for attempt in range(4):
        try:
            result = local.ask_json("POST", f"ping?ip={ip}&type=disco", timeout=3)
            if result.get("Err"):
                return best
            best = describe_ping(result)
            if result.get("Endpoint"):
                return best
        except local.Refused:  # includes running out of time
            continue
        except (local.Unavailable, KeyError, TypeError, AttributeError):
            return best or _ping_by_command(ip)
        if attempt < 3:
            time.sleep(0.5)
    return best


def _ping_by_command(ip):
    """The exit code says "not direct", which isn't a failure here."""
    try:
        done = subprocess.run([tailscale_bin(), "ping", "-c", "4", "--timeout", "3s", ip],
                              capture_output=True, text=True, errors="replace", timeout=20)
    except subprocess.TimeoutExpired:
        return None
    return parse_ping(done.stdout)


# ---------------------------------------------------------------- sending

def safe_name(name):
    """A name Taildrop will accept. Screenshots called 13:21:35.png are the usual victims."""
    name = name.encode("utf-8", "replace").decode("utf-8")
    name = _BAD_CHARS.sub("-", name)
    name = "".join(c if c == " " or c.isprintable() else "-" for c in name).strip()
    if name.endswith((".partial", ".deleted")):
        name += ".file"
    if len(name.encode()) > _MAX_NAME_BYTES:
        stem, ext = os.path.splitext(name)
        if len(ext.encode()) > 20:
            stem, ext = name, ""
        room = _MAX_NAME_BYTES - len(ext.encode())
        name = stem.encode()[:room].decode("utf-8", "ignore").rstrip() + ext
    return name if name not in ("", ".", "..") else "file"


def _walk_files(folder):
    """Regular files below folder. Skips sockets, pipes and dangling links."""
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        if not dirs and not files:
            yield root, None
        for name in sorted(files):
            path = os.path.join(root, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield path, info.st_size


def path_size(path):
    if os.path.isdir(path):
        return sum(size or 0 for _, size in _walk_files(path))
    return os.path.getsize(path)


def human_size(count):
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1000 or unit == "GB":
            return f"{count:.0f} {unit}" if unit in ("B", "KB") else f"{count:.1f} {unit}"
        count /= 1000
    return ""


class Cancelled(Exception):
    pass


class _CommandUpload:
    """`tailscale file cp`, with the same methods as local.Upload."""
    unavailable = False

    def __init__(self, ip, name, path):
        self.path = path
        host = f"[{ip}]" if ":" in ip else ip
        # pylint: disable=consider-using-with
        self._err = tempfile.TemporaryFile()
        self._proc = subprocess.Popen(
            [tailscale_bin(), "file", "cp", f"--name={name}", "--", path, host + ":"],
            stdin=subprocess.DEVNULL, stdout=self._err, stderr=self._err)
        self.problem = None

    def wait(self, timeout):
        try:
            code = self._proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return False
        if not self._err.closed:
            self._err.seek(0)
            self.problem = self._err.read().decode("utf-8", "replace") if code else None
            self._err.close()
        return True

    def offset(self):
        return _read_offset(self._proc.pid, self.path)

    def stop(self):
        self._proc.terminate()
        self.wait(5)


class Transfer:
    """Sends files one after another and reports progress through a callback.

    on_progress(index, total, label, fraction) is called from the calling thread. A fraction of
    None means that something is happening, but not how far along it is.
    """

    def __init__(self, paths, device, on_progress=lambda *a: None):
        self.paths = paths
        self.device = device
        self.on_progress = on_progress
        self.cancelled = False
        self._upload = None
        self._watcher = progress.Watcher()

    def cancel(self):
        self.cancelled = True
        if self._upload:
            self._upload.stop()

    def run(self):
        self._watcher.start()
        try:
            self._run()
        finally:
            self._watcher.stop()

    def _run(self):
        for index, path in enumerate(self.paths):
            name = os.path.basename(path.rstrip("/")) or "folder"
            if self.cancelled:
                raise Cancelled
            if os.path.isdir(path):
                with tempfile.TemporaryDirectory(prefix="zip-", dir=cache_dir()) as tmp:
                    archive = os.path.join(tmp, "folder.zip")
                    self._zip(path, archive, index, name)
                    self._send(archive, safe_name(name + ".zip"), index)
            elif os.path.isfile(path):
                self._send(path, safe_name(name), index)
            else:
                raise TailscaleError(f"{name} isn't a file or folder that can be sent.")

    def _zip(self, folder, archive, index, name):
        total = path_size(folder)
        free = shutil.disk_usage(os.path.dirname(archive)).free
        if total > free:
            raise TailscaleError(f"Not enough free space to zip {name}: it needs {human_size(total)}.")
        parent = os.path.dirname(folder.rstrip("/"))
        done = 0
        # Level 1: most big folders are photos and video, which barely compress.
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, allowZip64=True,
                             compresslevel=1, strict_timestamps=False) as out:
            for path, size in _walk_files(folder):
                arc = os.path.relpath(path, parent)
                if size is None:
                    out.write(path, arc)
                    continue
                info = zipfile.ZipInfo.from_file(path, arc, strict_timestamps=False)
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(path, "rb") as src, out.open(info, "w") as dst:
                    while chunk := src.read(1 << 20):
                        if self.cancelled:
                            raise Cancelled
                        dst.write(chunk)
                        done += len(chunk)
                        self.on_progress(index, len(self.paths), f"Zipping {name}",
                                         done / total if total else 1)

    def _send(self, path, name, index):
        size = os.path.getsize(path)
        self.on_progress(index, len(self.paths), f"Waiting for {self.device.name}", None)
        if self.device.id:
            self._upload = local.Upload(self.device.id, name, path)
            self._follow(name, size, index)
        if not self.device.id or self._upload.unavailable:
            self._upload = _CommandUpload(self.device.ip, name, path)
            self._follow(name, size, index)
        if self.cancelled:
            raise Cancelled
        if self._upload.problem:
            raise TailscaleError(explain(self._upload.problem))
        self.on_progress(index, len(self.paths), f"Sent {name}", 1)

    def _follow(self, name, size, index):
        """Report progress until the upload ends, one way or the other."""
        best, moved = 0, time.monotonic()
        while not self._upload.wait(0.25):
            if self.cancelled:  # pressed just before the upload started
                self._upload.stop()
                return
            sent = self._sent(name, size)
            if sent is not None and sent > best:
                best, moved = sent, time.monotonic()
            still = time.monotonic() - moved
            if self._watcher.reports_sent and not best and still > NO_ANSWER:
                self._upload.stop()
                raise TailscaleError(f"{self.device.name} didn't answer. Wake it up and check that "
                                     "Tailscale is connected on it.")
            self.on_progress(index, len(self.paths), *self._describe(name, best, size, still, sent is not None))

    def _sent(self, name, size):
        """Bytes the device has taken, or None if there's no way to know."""
        if self._watcher.reports_sent:
            return self._watcher.sent.get(name, 0)
        return self._upload.offset() if size >= _GUESS_FROM else None

    def _describe(self, name, sent, size, still, known):
        device = self.device.name
        if known and still > SLOW_ANSWER:
            return f"{device} isn't responding. Is it awake, with Tailscale connected?", None
        if not known:
            return f"Sending {name}", None
        if not sent:
            return f"Waiting for {device}", None
        if sent >= size:
            return f"Waiting for {device} to confirm", None
        return f"Sending {name}", sent / size


def _read_offset(pid, path):
    """How far process pid has read into path.

    `tailscale file cp` only prints progress on a terminal, and the kernel knows anyway.
    """
    real = os.path.realpath(path)
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            if os.readlink(f"/proc/{pid}/fd/{fd}") == real:
                with open(f"/proc/{pid}/fdinfo/{fd}", encoding="ascii") as info:
                    return int(info.readline().split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


# ---------------------------------------------------------------- receiving

def deliver(src, folder):
    """Move src into folder without ever replacing a file that is already there."""
    stem, ext = os.path.splitext(os.path.basename(src))
    number = 0
    while True:
        name = f"{stem} ({number}){ext}" if number else stem + ext
        target = os.path.join(folder, name)
        try:
            os.link(src, target)  # fails if target exists, with no gap for a race
        except FileExistsError:
            number += 1
            continue
        except OSError:  # FAT, exFAT and some network mounts have no hard links
            if os.path.lexists(target):
                number += 1
                continue
            os.rename(src, target)
            return target
        os.unlink(src)
        return target
