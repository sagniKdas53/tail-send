"""Collects waiting Taildrop files, then exits.

systemd starts this when Tailscale's inbox stops being empty, which happens as soon as
the first byte of a file arrives. We then ask tailscaled for complete files until there is one.
Nothing here runs while no file is on its way.

If tailscaled's socket can't be used, `tailscale file get` does the same job.
"""
import fcntl
import os
import re
import signal
import subprocess
import sys
import time

from . import core, history, local
from .notify import Notifier
from .progress import Watcher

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
        self.part = os.path.join(self.staging, ".part")    # being copied out of the inbox
        self.ready = os.path.join(self.staging, ".ready")  # complete, about to be moved
        self.use_socket = True
        self.notifier = Notifier()
        self.watcher = Watcher()
        self.received = []
        self.shown = None  # the last progress shown, as (time, name, percent)
        self.beat = 0

    def prepare(self):
        os.makedirs(self.staging, mode=0o700, exist_ok=True)
        # pylint: disable=consider-using-with
        self.lock = open(os.path.join(self.staging, ".lock"), "w", encoding="ascii")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            return False
        # What a crash or power cut left behind. An unfinished copy is still whole in the inbox.
        os.makedirs(self.ready, mode=0o700, exist_ok=True)
        if os.path.exists(self.part):
            os.unlink(self.part)
        for name in sorted(os.listdir(self.ready)):
            print(f"recovered {core.deliver(os.path.join(self.ready, name), self.folder)}")
        # The command doesn't say how far it got, so its leftovers may be half a file.
        for path in self._staged():
            os.rename(path, path + ".incomplete")
            print(f"recovered {core.deliver(path + '.incomplete', self.folder)}")
        return True

    def _staged(self):
        return [os.path.join(self.staging, name) for name in sorted(os.listdir(self.staging))
                if name not in (".lock", ".part", ".ready")]

    def _get(self, wait):
        """Save what is complete. With wait, until there is something.

        Returns (finished, error message or None). Not finished means that it gave up waiting.
        """
        if self.use_socket:
            try:
                return self._get_by_socket(wait)
            except local.Unavailable as err:
                print(f"using the tailscale command: {err}")
                self.use_socket = False
        return self._get_by_command(wait)

    def _get_by_socket(self, wait):
        started = time.monotonic()
        while True:
            try:
                files = local.waiting()
            except local.Refused as err:
                return True, core.explain(str(err))
            if files:
                return True, self._collect(files)
            if not wait:
                return True, None
            waited = time.monotonic() - started
            if waited > SLOW_AFTER:
                self._show_progress()
            if waited > GIVE_UP_AFTER and not self.watcher.files:
                self.notifier.close()
                return False, None
            self.notifier.pause(0.1 if waited < 1 else 0.5)

    def _collect(self, files):
        """Move files from the inbox to the folder. Returns an error message or None.

        The inbox copy is deleted only when ours is on the disk, and nothing is shown in the
        folder before that worked. So a failure at any point leaves one good copy somewhere.
        """
        new, problem = [], None
        for name, _ in files:
            ready = os.path.join(self.ready, os.path.basename(name))
            try:
                local.fetch(name, self.part, lambda name=name: self._heartbeat(name))
                os.rename(self.part, ready)
                try:
                    local.delete(name)
                except local.Refused:
                    os.unlink(ready)  # still in the inbox, and it would come back every time
                    raise
                new.append(core.deliver(ready, self.folder))
            except local.Refused as err:
                problem = core.explain(str(err))
                break
            except OSError as err:
                problem = f"{err.strerror or err}: {name}"
                break
        if problem and os.path.exists(self.part):
            os.unlink(self.part)
        self._arrived(new)
        return problem

    def _heartbeat(self, name):
        """Copying a large file takes a while, and the tray should know that we're alive."""
        now = time.monotonic()
        if now - self.beat > 2:
            self.beat = now
            history.set_incoming(name, 99)

    def _get_by_command(self, wait):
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
        self._arrived(new)

    def _arrived(self, new):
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
