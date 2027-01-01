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

from . import core, history
from .notify import Notifier
from .progress import IncomingWatcher

WROTE = re.compile(r"^wrote .* as (?P<path>/.*) \((?P<size>\d+) bytes\)$")
SLOW_AFTER = 3          # seconds before saying that a file is on its way
GIVE_UP_AFTER = 15 * 60  # an abandoned upload; systemd starts us again if it's still there
LINGER = 10             # keep collecting this long after the last file
MAX_LINGER = 60         # ... or this long while the notification is still on screen
RETRY = 30


class Receiver:
    def __init__(self, folder=None):
        self.folder = folder or core.download_dir()
        self.staging = os.path.join(self.folder, ".tail-send-incoming")
        self.notifier = Notifier()
        self.watcher = IncomingWatcher()
        self.received = []
        self.shown = None  # the last progress shown, as (time, name, percent)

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
            started = time.monotonic()
            while proc.poll() is None:
                self.notifier.pause(0.1 if time.monotonic() - started < 1 else 0.5)
                waited = time.monotonic() - started
                if wait and waited > SLOW_AFTER:
                    self._show_progress()
                # Only stop while nothing is being copied out of the inbox.
                if wait and waited > GIVE_UP_AFTER and not self._staged() and not self.watcher.files:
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

    def _show_progress(self):
        """Say what is arriving. Without details from Tailscale, just say that something is."""
        current = self.watcher.files[0] if self.watcher.files else None
        percent = current.percent if current else None
        before = self.shown
        now = time.monotonic()
        if before and now - before[0] < 2:
            return
        name = current.name if current else None
        self.shown = (now, name, percent)
        history.set_incoming(name or "a file", percent)
        if before and (self.notifier.dismissed or before[1:] == (name, percent)):
            return
        folder = os.path.basename(self.folder)
        if not current:
            self.notifier.show("Receiving a file…", f"It will appear in {folder} when it's complete.")
            return
        body = core.human_size(current.received)
        if current.size > 0:
            body += f" of {core.human_size(current.size)}"
        if len(self.watcher.files) > 1:
            body += f", and {len(self.watcher.files) - 1} more arriving"
        title = f"Receiving {name}" + (f", {percent}%" if percent is not None else "")
        self.notifier.show(title, body, passing=True)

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
        new = []
        for path in self._staged():
            if clean_exit or written.get(path) == os.path.getsize(path):
                new.append(core.deliver(path, self.folder))
            else:
                os.unlink(path)
        if new:
            self.received += new
            self.shown = None
            history.add_received(new)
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
            self.watcher.start()
            try:
                while True:
                    code = self._wait_for_file()
                    if code is not None:
                        return code
                    if not self._linger():
                        return 0
            finally:
                history.clear_incoming()

    def _wait_for_file(self):
        """Returns None once something has been saved, or an exit code to stop with."""
        started, complained = time.monotonic(), False
        while True:
            finished, error = self._get(wait=True)
            if not finished:
                return 0
            if not error:
                return None
            if not complained:
                complained = True
                self.notifier.show("Couldn't receive a file", error, icon="dialog-error")
            if time.monotonic() - started > GIVE_UP_AFTER:
                return 1
            self.notifier.pause(RETRY)

    def _linger(self):
        """More files often follow the first one. Collect them under the same notification.

        Returns True when another one is already on its way.
        """
        history.clear_incoming()
        last, count = time.monotonic(), len(self.received)
        while True:
            self.notifier.pause(2)
            _, error = self._get(wait=False)
            if len(self.received) != count:
                last, count = time.monotonic(), len(self.received)
            if self.watcher.files and not error:
                return True
            quiet = time.monotonic() - last
            if error or quiet > MAX_LINGER or (quiet > LINGER and not self.notifier.ident):
                return False


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.stdout.reconfigure(line_buffering=True)
    try:
        return Receiver().run()
    except (core.TailscaleError, OSError) as err:
        print(f"tail-receive: {err}", file=sys.stderr)
        time.sleep(RETRY)  # systemd restarts us at once while the inbox isn't empty
        return 1
