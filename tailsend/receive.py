"""Collects waiting Taildrop files, then exits.

systemd starts this when Tailscale's inbox stops being empty, which happens as soon as
the first byte of a file arrives. `tailscale file get --wait` then returns once the file is
complete. Nothing here runs while no file is on its way.
"""
import fcntl
import os
import re
import signal
import subprocess
import sys
import time

from . import core

WROTE = re.compile(r"^wrote .* as (?P<path>/.*) \((?P<size>\d+) bytes\)$")
SLOW_AFTER = 3          # seconds before saying that a file is on its way
GIVE_UP_AFTER = 15 * 60  # an abandoned upload; systemd starts us again if it's still there
LINGER = 10             # keep collecting this long after the last file
MAX_LINGER = 60         # ... or this long while the notification is still on screen
RETRY = 30

try:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None  # a headless machine: files still arrive, just silently


class Notifier:
    """One desktop notification that is updated in place, with buttons."""

    def __init__(self):
        self.ident = 0
        self.files = []
        self.bus = None
        if Gio is None:
            return
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.bus.signal_subscribe(
                "org.freedesktop.Notifications", "org.freedesktop.Notifications", None,
                "/org/freedesktop/Notifications", None, Gio.DBusSignalFlags.NONE, self._signal)
        except GLib.Error as err:
            print(f"no desktop session, so no notifications: {err.message}")
            self.bus = None

    def _call(self, dest, path, iface, method, args):
        return self.bus.call_sync(dest, path, iface, method, args, None,
                                  Gio.DBusCallFlags.NONE, 5000, None)

    def show(self, title, body="", files=(), icon="folder-download"):
        print(f"{title} {body}".strip())
        self.files = list(files)
        if not self.bus:
            return
        actions = []
        if self.files:
            # XFCE draws "default" as a button; GNOME and KDE use it for a click on the body.
            actions = ["default", "Show in folder"]
            if len(self.files) == 1:
                actions += ["open", "Open"]
        body = GLib.markup_escape_text(body)
        try:
            reply = self._call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                               "org.freedesktop.Notifications", "Notify",
                               GLib.Variant("(susssasa{sv}i)", ("Tail Send", self.ident, icon, title,
                                                                body, actions, {}, -1)))
            self.ident = reply.unpack()[0]
        except GLib.Error as err:
            print(f"notification failed: {err.message}")

    def close(self):
        if self.bus and self.ident:
            try:
                self._call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                           "org.freedesktop.Notifications", "CloseNotification",
                           GLib.Variant("(u)", (self.ident,)))
            except GLib.Error:
                pass
            self.ident = 0

    def _signal(self, _bus, _sender, _path, _iface, name, args):
        ident, value = args.unpack()[:2] if args.n_children() >= 2 else (0, None)
        if ident != self.ident:
            return
        if name == "NotificationClosed":
            self.ident = 0
        elif name == "ActionInvoked":
            self._open(value)

    def _open(self, action):
        if not self.files:
            return
        if action == "open":
            self._launch(self.files[0])
            return
        try:
            uris = [GLib.filename_to_uri(path, None) for path in self.files]
            self._call("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                       "org.freedesktop.FileManager1", "ShowItems", GLib.Variant("(ass)", (uris, "")))
        except GLib.Error:
            self._launch(os.path.dirname(self.files[0]))

    @staticmethod
    def _launch(path):
        # Started through the user's own systemd so that it has a display and outlives us.
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "xdg-open", path], check=False)

    def pause(self, seconds):
        """Sleep, but keep reacting to clicks."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.bus:
                while GLib.MainContext.default().iteration(False):
                    pass
            time.sleep(min(left, 0.1))


class Receiver:
    def __init__(self, folder=None):
        self.folder = folder or core.download_dir()
        self.staging = os.path.join(self.folder, ".tail-send-incoming")
        self.notifier = Notifier()
        self.received = []

    def prepare(self):
        os.makedirs(self.staging, mode=0o700, exist_ok=True)
        # pylint: disable=consider-using-with
        self.lock = open(os.path.join(self.staging, ".lock"), "w", encoding="ascii")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            return False
        # Left behind by a crash or power cut. Possibly half a file, so label it as such.
        for path in self._staged():
            os.rename(path, path + ".incomplete")
            print(f"recovered {core.deliver(path + '.incomplete', self.folder)}")
        return True

    def _staged(self):
        return [os.path.join(self.staging, name) for name in sorted(os.listdir(self.staging))
                if name != ".lock"]

    def _get(self, wait):
        """One `tailscale file get`. Returns (finished, error message or None)."""
        cmd = [core.tailscale_bin(), "file", "get", "--verbose", "--conflict=rename"]
        if wait:
            cmd.append("--wait")
        # pylint: disable=consider-using-with
        log_path = os.path.join(core.cache_dir(), "receive.log")
        with open(log_path, "w+", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen([*cmd, self.staging], stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT)
            started, announced = time.monotonic(), False
            while proc.poll() is None:
                self.notifier.pause(0.1 if time.monotonic() - started < 1 else 0.5)
                waited = time.monotonic() - started
                if wait and not announced and waited > SLOW_AFTER:
                    announced = True
                    self.notifier.show("Receiving a file…", "It will appear in " +
                                       os.path.basename(self.folder) + " when it's complete.")
                # Only stop while nothing is being copied out of the inbox.
                if wait and waited > GIVE_UP_AFTER and not self._staged():
                    proc.terminate()
                    proc.wait()
                    self.notifier.close()
                    return False, None
            log.seek(0)
            output = log.read()
        self._deliver(output, proc.returncode == 0)
        if proc.returncode == 0:
            return True, None
        # Drop the progress chatter of --verbose, leaving the actual complaint.
        return True, core.explain("\n".join(
            line for line in output.replace("waiting for file...", "").splitlines()
            if not line.startswith(("wrote ", "moved "))))

    def _deliver(self, output, clean_exit):
        """Move finished files out of staging.

        After a failure only files that Tailscale reported as written are complete. The
        others are still in its inbox, so the partial copy can go.
        """
        written = {}
        for line in output.splitlines():
            # "waiting for file..." is printed without a newline, so it can prefix a line.
            match = WROTE.match(line[line.find("wrote "):] if "wrote " in line else line)
            if match:
                written[match["path"]] = int(match["size"])
        new = 0
        for path in self._staged():
            if clean_exit or written.get(path) == os.path.getsize(path):
                self.received.append(core.deliver(path, self.folder))
                new += 1
            else:
                os.unlink(path)
        if new:
            self._announce()

    def _announce(self):
        names = [os.path.basename(path) for path in self.received]
        if len(names) == 1:
            size = core.human_size(os.path.getsize(self.received[0]))
            self.notifier.show(f"Received {names[0]}", f"{size}, saved in {os.path.basename(self.folder)}",
                               self.received)
        else:
            more = f" and {len(names) - 3} more" if len(names) > 3 else ""
            self.notifier.show(f"Received {len(names)} files", ", ".join(names[-3:]) + more, self.received)

    def run(self):
        if not self.prepare():
            print("another receiver is already running")
            return 0
        with self.lock:
            return self._run()

    def _run(self):
        started, complained = time.monotonic(), False
        while True:
            finished, error = self._get(wait=True)
            if not finished:
                return 0
            if not error:
                break
            if not complained:
                complained = True
                self.notifier.show("Couldn't receive a file", error, icon="dialog-error")
            if time.monotonic() - started > GIVE_UP_AFTER:
                return 1
            self.notifier.pause(RETRY)
        # More files often follow the first one. Collect them under the same notification.
        last, count = time.monotonic(), len(self.received)
        while True:
            self.notifier.pause(2)
            _, error = self._get(wait=False)
            if len(self.received) != count:
                last, count = time.monotonic(), len(self.received)
            quiet = time.monotonic() - last
            if error or quiet > MAX_LINGER or (quiet > LINGER and not self.notifier.ident):
                return 0


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.stdout.reconfigure(line_buffering=True)
    try:
        return Receiver().run()
    except (core.TailscaleError, OSError) as err:
        print(f"tail-receive: {err}", file=sys.stderr)
        time.sleep(RETRY)  # systemd restarts us at once while the inbox isn't empty
        return 1
