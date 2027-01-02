"""Run with: /usr/bin/python3 -m unittest discover tests"""
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timezone
from unittest import mock
from xml.etree import ElementTree

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from tests.fake_tailscaled import Daemon  # noqa: E402
from tailsend import core, history, icons, local, receive  # noqa: E402


def write(path, data=b"hello"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def digest(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
            else hashlib.sha256(handle.read()).hexdigest()


class Base(unittest.TestCase):
    OVER_SOCKET = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        for name in ("inbox", "sent", "bin", "home/Downloads"):
            os.makedirs(os.path.join(self.root, name))
        os.symlink(os.path.join(HERE, "fake_tailscale.py"), os.path.join(self.root, "bin", "tailscale"))
        env = {"FAKE_TS": self.root, "HOME": self.p("home"), "FAKE_RATE": "0",
               "PATH": self.p("bin") + ":" + os.environ["PATH"], "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            os.environ.pop(name, None)
        self.downloads = self.p("home/Downloads")
        self.server = None
        self.socket = self.p("tailscaled.sock")
        patch = mock.patch.object(local, "SOCKETS", (self.socket,))
        patch.start()
        self.addCleanup(patch.stop)
        if self.OVER_SOCKET:
            self.serve()
            self.addCleanup(lambda: self.assertEqual(self.commands(), [], "used the command"))

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def saved(self):
        return sorted(n for n in os.listdir(self.downloads) if not n.startswith("."))


    def serve(self, *messages, unknown=()):
        """Start a tailscaled. Unless OVER_SOCKET, all it knows is how to report progress."""
        if not self.server:
            self.server = Daemon(self.root, self.socket)
            self.addCleanup(self.server.stop)
        self.server.messages = messages
        self.server.unknown = unknown or (() if self.OVER_SOCKET else
                                          ("files", "file-targets", "file-put", "status", "ping"))
        return self.server

    def commands(self):
        """What the tailscale command was asked to do."""
        try:
            with open(self.p("commands"), encoding="utf-8") as handle:
                return handle.read().splitlines()
        except FileNotFoundError:
            return []


class Names(unittest.TestCase):
    def test_screenshot_with_colons(self):
        self.assertEqual(core.safe_name("Screenshot_2027-01-01_13:21:35:233.png"),
                         "Screenshot_2027-01-01_13-21-35-233.png")

    def test_ordinary_names_are_untouched(self):
        for name in ("a.txt", "সূর্যাস্ত.mp4", "my file (1).zip", "-rf.txt", ".bashrc"):
            self.assertEqual(core.safe_name(name), name)

    def test_long_names_keep_their_extension(self):
        name = core.safe_name("ছ" * 120 + ".mp4")
        self.assertLessEqual(len(name.encode()), 200)
        self.assertTrue(name.endswith(".mp4"))

    def test_odd_names(self):
        for name in (" x ", "a\nb", "x.partial", "\udcff.txt"):
            out = core.safe_name(name)
            self.assertEqual(out, out.strip())
            self.assertFalse(out.endswith(".partial"))
            out.encode()


class Sending(Base):
    def device(self):
        return core.list_devices()[1]

    def test_devices(self):
        found = core.list_devices()
        self.assertEqual([(d.name, d.online, d.os) for d in found],
                         [("pi5", True, "linux"), ("tab", True, "android"), ("old-phone", False, "ios")])

    def test_several_files(self):
        paths = [write(self.p("src", n), n.encode()) for n in ("a.txt", "shot_13:21:35.png", "-dash.txt")]
        core.Transfer(paths, self.device()).run()
        self.assertEqual(sorted(os.listdir(self.p("sent"))), ["-dash.txt", "a.txt", "shot_13-21-35.png"])

    def test_folder_arrives_as_zip(self):
        write(self.p("src/Trip/day 1/a.txt"), b"one")
        os.makedirs(self.p("src/Trip/empty"))
        os.symlink("/nonexistent", self.p("src/Trip/dangling"))
        os.mkfifo(self.p("src/Trip/pipe"))
        core.Transfer([self.p("src/Trip")], self.device()).run()
        with zipfile.ZipFile(self.p("sent/Trip.zip")) as made:
            self.assertEqual(sorted(made.namelist()), ["Trip/day 1/a.txt", "Trip/empty/"])
            self.assertIsNone(made.testzip())
        self.assertEqual(os.listdir(core.cache_dir()), [])

    def labels(self, size=250_000):
        """What the window shows while one file is sent."""
        seen = []
        path = write(self.p("src/shot.png"), b"x" * size)
        try:
            core.Transfer([path], self.device(), lambda i, n, label, f: seen.append((label, f))).run()
        except core.TailscaleError as err:
            seen.append((str(err), None))
        return seen

    def test_sleeping_device_never_shows_99_percent(self):
        write(self.p("asleep"))
        self.serve({"OutgoingFiles": [{"Name": "shot.png", "Sent": 0, "DeclaredSize": 250_000}]})
        with mock.patch.multiple(core, SLOW_ANSWER=1, NO_ANSWER=2):
            seen = self.labels()
        self.assertEqual({fraction for _, fraction in seen}, {None})
        self.assertIn("Waiting for tab", seen[0][0])
        self.assertTrue(any("isn't responding" in label for label, _ in seen))
        self.assertIn("didn't answer", seen[-1][0])

    def test_small_file_without_progress_details_makes_no_claims(self):
        write(self.p("asleep"))
        os.environ["FAKE_DIAL"] = "1"
        seen = self.labels()
        self.assertEqual({fraction for _, fraction in seen}, {None})
        self.assertIn("didn't answer", seen[-1][0])
        self.assertNotIn("\x1b", seen[-1][0])

    def test_progress_is_what_the_device_has_taken(self):
        os.environ["FAKE_RATE"] = "100000"
        self.serve({"OutgoingFiles": [{"Name": "shot.png", "Sent": 100_000, "DeclaredSize": 250_000}]},
                   {"OutgoingFiles": [{"Name": "shot.png", "Sent": 200_000, "DeclaredSize": 250_000}]})
        seen = self.labels()
        self.assertIn(("Sending shot.png", 0.8), seen)
        self.assertEqual(seen[-1], ("Sent shot.png", 1))

    def test_progress_moves_and_cancel_stops(self):
        os.environ["FAKE_RATE"] = str(20e6)
        path = write(self.p("src/big.bin"), b"x" * 40_000_000)
        seen = []
        transfer = core.Transfer([path], self.device(), lambda i, n, label, f: seen.append(f))
        threading.Timer(1.2, transfer.cancel).start()
        with self.assertRaises(core.Cancelled):
            transfer.run()
        known = [f for f in seen if f is not None]
        self.assertEqual(known, sorted(known))
        self.assertTrue(any(0 < f < 1 for f in known), seen)

    def test_slow_transfer_survives_a_tailscale_that_doesnt_report_progress(self):
        self.serve({"Version": "1"})
        os.environ["FAKE_RATE"] = "100000"
        with mock.patch.multiple(core, SLOW_ANSWER=0.5, NO_ANSWER=1):
            seen = self.labels()
        self.assertEqual(seen[-1], ("Sent shot.png", 1))
        self.assertFalse(any("responding" in label for label, _ in seen))

    def test_permission_error_says_what_to_do(self):
        write(self.p("denied"))
        with self.assertRaisesRegex(core.TailscaleError, "--operator"):
            core.Transfer([write(self.p("src/a"))], self.device()).run()


class TailnetStatus(Base):
    def test_devices(self):
        net = core.tailnet()
        self.assertTrue(net.running)
        self.assertEqual((net.me.name, net.me.ip), ("laptop", "100.64.0.1"))
        self.assertEqual([(m.name, m.online, m.can_receive) for m in net.machines],
                         [("old-phone", False, True), ("pi5", True, True), ("tab", True, True),
                          ("tagged", True, False)])  # and no Mullvad servers
        self.assertEqual(net.machines[1].dns, "pi5.tail1234.ts.net")

    def test_ping(self):
        self.assertEqual(core.ping("100.64.0.3"), "4ms, direct")
        self.assertEqual(core.ping("100.64.0.2"), "61ms, relayed through blr")
        self.assertIsNone(core.ping("100.64.0.5"))

    def test_last_seen(self):
        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        self.assertEqual(core.ago("2026-12-30T08:00:00.123456Z", now), "2 days ago")
        self.assertEqual(core.ago("2027-01-01T11:00:00Z", now), "1 hour ago")
        self.assertEqual(core.ago("0001-01-01T00:00:00Z", now), "")
        self.assertEqual(core.ago("", now), "")

    def test_settings_survive_each_other(self):
        core.save_setting("receive", "folder", "~/100% mine")
        core.remember_device("tab")
        core.save_setting("tray", "watch_devices", "yes")
        self.assertEqual(core.download_dir(), self.p("home/100% mine"))
        self.assertEqual(core.load_config()["send"]["last_device"], "tab")


class NightSky(Base):
    def test_every_frame_is_drawn_and_old_ones_are_cleared(self):
        write(self.p("icons/tail-send-busy.svg"))
        write(self.p("icons/keep-me.svg"))
        icons.write_all(self.p("icons"))
        there = os.listdir(self.p("icons"))
        names = []
        for total in range(12):
            for online in range(total + 1):
                names.append(icons.resting(online, total))
                for kind in icons.FRAMES:
                    names += icons.frames(kind, online, total)
        for name in set(names) | {"tail-send-off", "tail-send-app"}:
            self.assertIn(name + ".svg", there)
            ElementTree.parse(self.p("icons", name + ".svg"))
        self.assertNotIn("tail-send-busy.svg", there)
        self.assertIn("keep-me.svg", there)

    def test_the_dipper_is_a_gauge(self):
        for total in (1, 2, 7, 8, 40):
            lit = [icons.lit_stars(online, total) for online in range(total + 1)]
            self.assertEqual(lit, sorted(lit))
            self.assertEqual(lit[-1], 7)                     # everything is online
            self.assertTrue(all(1 <= n <= 6 for n in lit[:-1]))  # something isn't
        self.assertEqual(icons.lit_stars(39, 40), 6)
        self.assertEqual(icons.lit_stars(0, 0), 7)           # no other devices at all
        for lit in range(8):
            self.assertEqual(icons.sky(lit).count(icons.LIT) // 2, lit)  # a star has two shapes

    def test_comets_fly_in_opposite_directions(self):
        def height(kind, step):
            """Where the comet's head is, from the top."""
            drawing = icons.comet(kind, step)
            turned = re.search(r"rotate\(180 \S+ (\S+)\)", drawing)
            y, scale = re.search(r"translate\(\S+ (\S+)\) scale\((\S+)\)", drawing).groups()
            return float(turned[1]) if turned else float(y) + 20 * float(scale)
        falling = [height("receive", step) for step in range(icons.FRAMES["receive"])]
        rising = [height("send", step) for step in range(icons.FRAMES["send"])]
        self.assertEqual(falling, sorted(falling))
        self.assertEqual(rising, sorted(rising, reverse=True))


class SendingStatus(Base):
    def test_two_windows_and_a_crash(self):
        history.set_sending("1", "tab", 40)
        history.set_sending("2", "pi5", None)
        self.assertEqual([(s["device"], s["percent"]) for s in history.read_sending()],
                         [("tab", 40), ("pi5", None)])
        history.clear_sending("1")
        with mock.patch.object(history, "STALE", -1):
            self.assertEqual(history.read_sending(), [])
        history.clear_sending("1")  # twice is fine
        self.assertEqual(len(history.read_sending()), 1)


class OwnIcon(Base):
    def setUp(self):
        super().setUp()
        try:
            from tailsend import iconset  # pylint: disable=import-outside-toplevel
        except (ImportError, ValueError) as err:
            self.skipTest(f"no GdkPixbuf here: {err}")
        self.iconset = iconset

    def picture(self, name, color):
        return write(self.p("src", name), f'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="50">'
                     f'<rect width="200" height="50" fill="{color}"/></svg>'.encode())

    def test_choose_replace_and_reset(self):
        self.assertIsNone(self.iconset.chosen())
        self.iconset.choose(self.picture("a.svg", "red"))
        first, name = self.iconset.chosen()
        self.assertEqual(sorted(os.listdir(first)), [f"{name}-{s}.png" for s in
                                                    ("off", "on", "ping", "receive", "send")] + ["original.svg"])
        self.iconset.choose(self.picture("b.svg", "blue"))
        self.assertNotEqual(self.iconset.chosen()[0], first)
        self.assertFalse(os.path.exists(first))
        self.iconset.reset()
        self.assertIsNone(self.iconset.chosen())

    def test_icon_made_by_an_older_version_is_completed(self):
        self.iconset.choose(self.picture("a.svg", "red"))
        folder, name = self.iconset.chosen()
        os.unlink(os.path.join(folder, f"{name}-send.png"))
        self.assertEqual(self.iconset.chosen(), (folder, name))
        self.assertTrue(os.path.exists(os.path.join(folder, f"{name}-send.png")))

    def test_the_comet_picked_by_hand_becomes_the_built_in_one(self):
        comet = write(self.p("src/comet.svg"), icons.comet("send", 3).encode())
        self.iconset.choose(comet)
        self.assertIsNone(self.iconset.chosen())

    def test_not_a_picture_keeps_the_old_icon(self):
        self.iconset.choose(self.picture("a.svg", "red"))
        before = self.iconset.chosen()
        with self.assertRaises(Exception):
            self.iconset.choose(write(self.p("src/x.txt")))
        self.assertEqual(self.iconset.chosen(), before)


@mock.patch.multiple(receive, LINGER=1, SLOW_AFTER=0.5, RETRY=0.5)
class Receiving(Base):
    def test_waits_for_a_partial_file(self):
        """systemd starts us at the first byte, long before the file is complete."""
        partial = write(self.p("inbox/sunset.mp4.n1.partial"), b"half")

        def finish():
            with open(partial, "ab") as handle:
                handle.write(b"rest")
            os.rename(partial, self.p("inbox/sunset.mp4"))
        threading.Timer(1.5, finish).start()
        self.assertEqual(receive.Receiver().run(), 0)
        self.assertEqual(self.saved(), ["sunset.mp4"])
        with open(os.path.join(self.downloads, "sunset.mp4"), "rb") as handle:
            self.assertEqual(handle.read(), b"halfrest")
        self.assertEqual(os.listdir(self.p("inbox")), [])

    def test_never_overwrites(self):
        write(os.path.join(self.downloads, "a.txt"), b"mine")
        write(self.p("inbox/a.txt"), b"new")
        receive.Receiver().run()
        self.assertEqual(self.saved(), ["a (1).txt", "a.txt"])
        with open(os.path.join(self.downloads, "a.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"mine")

    def test_later_files_join_the_same_run(self):
        write(self.p("inbox/1.txt"))
        threading.Timer(0.8, lambda: write(self.p("inbox/2.txt"))).start()
        receive.Receiver().run()
        self.assertEqual(self.saved(), ["1.txt", "2.txt"])

    def test_half_copied_file_is_not_delivered(self):
        write(self.p("inbox/1.txt"), b"complete")
        write(self.p("inbox/2.txt"), b"complete")
        flag = write(self.p("fail-after-one"))
        seen = []

        def check():
            seen.extend(self.saved())
            os.unlink(flag)
        threading.Timer(0.4, check).start()
        receive.Receiver().run()
        self.assertEqual(seen, ["1.txt"])
        self.assertEqual(self.saved(), ["1.txt", "2.txt"])
        self.assertEqual(os.path.getsize(os.path.join(self.downloads, "2.txt")), 8)

    def test_leftovers_of_a_crash_are_kept_and_labelled(self):
        write(os.path.join(self.downloads, ".tail-send-incoming", "x.mp4"), b"?")
        write(self.p("inbox/a.txt"))
        receive.Receiver().run()
        self.assertEqual(self.saved(), ["a.txt", "x.mp4.incomplete"])

    def test_shows_progress_and_remembers_what_arrived(self):
        self.serve({"Version": "1"}, {"IncomingFiles": [
            {"Name": "sunset.mp4", "Received": 600_000_000, "DeclaredSize": 1_500_000_000}]})
        partial = write(self.p("inbox/sunset.mp4.n1.partial"))
        seen = []
        threading.Timer(1.5, lambda: (seen.append(history.read()["incoming"]),
                                      os.rename(partial, self.p("inbox/sunset.mp4")))).start()
        receiver = receive.Receiver()
        with mock.patch.object(receiver.notifier, "show", wraps=receiver.notifier.show) as show, \
                mock.patch.object(receiver, "_linger", return_value=False):
            receiver.run()
        self.assertIn(mock.call("Receiving sunset.mp4, 40%", "600.0 MB of 1.5 GB", passing=True), show.mock_calls)
        self.assertEqual((seen[0]["name"], seen[0]["percent"]), ("sunset.mp4", 40))
        state = history.read()
        self.assertIsNone(state["incoming"])
        self.assertEqual([f["path"] for f in state["received"]], [os.path.join(self.downloads, "sunset.mp4")])

    def test_second_large_file_is_waited_for(self):
        self.serve({"IncomingFiles": [{"Name": "b.mp4", "Received": 1, "DeclaredSize": 10}]})
        write(self.p("inbox/a.txt"))
        partial = write(self.p("inbox/b.mp4.n1.partial"))

        def finish():
            receiver.watcher.files = []
            os.rename(partial, self.p("inbox/b.mp4"))
        threading.Timer(4, finish).start()
        receiver = receive.Receiver()
        receiver.run()
        self.assertEqual(self.saved(), ["a.txt", "b.mp4"])

    def test_works_when_progress_is_refused(self):
        self.serve(unknown=("watch-ipn-bus",) if self.OVER_SOCKET else
                   ("watch-ipn-bus", "files", "file-targets", "file-put", "status", "ping"))
        write(self.p("inbox/a.txt"))
        receive.Receiver().run()
        self.assertEqual(self.saved(), ["a.txt"])

    def test_abandoned_upload_doesnt_keep_it_running(self):
        write(self.p("inbox/x.n1.partial"))
        with mock.patch.object(receive, "GIVE_UP_AFTER", 1):
            started = time.monotonic()
            self.assertEqual(receive.Receiver().run(), 0)
            self.assertLess(time.monotonic() - started, 4)

    def test_only_one_runs_at_a_time(self):
        first = receive.Receiver()
        self.assertTrue(first.prepare())
        self.assertFalse(receive.Receiver().prepare())
        first.lock.close()

    @unittest.skipUnless(os.environ.get("BIG"), "set BIG=1 to move a 1.5 GB file both ways")
    def test_large_file(self):
        source = self.p("src/sunset.mp4")
        os.makedirs(self.p("src"))
        with open(source, "wb") as handle:
            for _ in range(1500):
                handle.write(os.urandom(1_000_000))
        core.Transfer([source], core.list_devices()[1]).run()
        os.rename(self.p("sent/sunset.mp4"), self.p("inbox/sunset.mp4"))
        receive.Receiver().run()
        self.assertEqual(digest(source), digest(os.path.join(self.downloads, "sunset.mp4")))


class SendingOverSocket(Sending):
    OVER_SOCKET = True

    def test_a_file_that_shrinks_is_reported(self):
        path = write(self.p("src/log.txt"), b"x" * 3_000_000)
        os.environ["FAKE_RATE"] = "2000000"
        threading.Timer(0.3, lambda: os.truncate(path, 1_500_000)).start()
        with self.assertRaisesRegex(core.TailscaleError, "shorter"):
            core.Transfer([path], self.device()).run()

    def test_empty_file(self):
        core.Transfer([write(self.p("src/empty"), b"")], self.device()).run()
        self.assertEqual(os.path.getsize(self.p("sent/empty")), 0)


class StatusOverSocket(Base):
    OVER_SOCKET = True

    def test_devices(self):
        net = core.tailnet()
        self.assertEqual([(m.name, m.ip, m.online) for m in net.machines],
                         [("old-phone", "100.64.0.4", False), ("pi5", "100.64.0.3", True), ("tab", "100.64.0.2", True)])

    def test_ping(self):
        self.assertEqual(core.ping("100.64.0.3"), "4ms, direct")  # the second try found a direct path
        self.assertEqual(core.ping("100.64.0.2"), "61ms, relayed through blr")
        self.assertIsNone(core.ping("100.64.0.5"))


class Fallback(Base):
    """An older or newer Tailscale whose socket doesn't know some request."""

    def test_each_part_falls_back_by_itself(self):
        self.OVER_SOCKET = True
        self.serve(unknown=("file-put",))
        core.Transfer([write(self.p("src/a.txt"))], core.list_devices()[1]).run()
        self.assertEqual(os.listdir(self.p("sent")), ["a.txt"])
        self.assertTrue(any(c.startswith("file cp") for c in self.commands()) or self.server.calls)
        self.serve(unknown=("status", "ping", "files"))
        self.assertTrue(core.tailnet().running)
        self.assertEqual(core.ping("100.64.0.3"), "4ms, direct")
        write(self.p("inbox/b.txt"))
        with mock.patch.object(receive, "LINGER", 1):
            receive.Receiver().run()
        self.assertEqual(self.saved(), ["b.txt"])

    def test_no_tailscale_at_all(self):
        os.unlink(self.p("bin/tailscale"))
        with mock.patch.object(core, "tailscale_bin", side_effect=core.TailscaleError("Tailscale isn't installed.")):
            with self.assertRaisesRegex(core.TailscaleError, "isn't installed"):
                core.tailnet()


@mock.patch.multiple(receive, LINGER=1, SLOW_AFTER=0.5, RETRY=0.5)
class ReceivingOverSocket(Receiving):
    OVER_SOCKET = True

    def test_half_copied_file_is_not_delivered(self):
        """The connection drops halfway. The file stays in the inbox until it works."""
        self.server.fetch_short = True
        write(self.p("inbox/1.txt"), b"complete")
        seen = []

        def repair():
            seen.extend(self.saved() + os.listdir(self.p("inbox")))
            self.server.fetch_short = False
        threading.Timer(0.4, repair).start()
        receive.Receiver().run()
        self.assertEqual(seen, ["1.txt"])  # only in the inbox
        self.assertEqual(self.saved(), ["1.txt"])
        self.assertEqual(os.path.getsize(os.path.join(self.downloads, "1.txt")), 8)

    def test_a_file_that_cant_be_deleted_isnt_saved_over_and_over(self):
        self.server.keep_files = True
        write(self.p("inbox/1.txt"))
        with mock.patch.object(receive, "GIVE_UP_AFTER", 1):
            self.assertEqual(receive.Receiver().run(), 1)
        self.assertEqual(self.saved(), [])
        self.assertEqual(os.listdir(self.p("inbox")), ["1.txt"])

    def test_leftovers_of_a_crash_are_kept_and_labelled(self):
        staging = os.path.join(self.downloads, ".tail-send-incoming")
        write(os.path.join(staging, ".part"), b"half a file")      # whole in the inbox, so it can go
        write(os.path.join(staging, ".ready", "whole.txt"), b"ok")  # already deleted from the inbox
        write(os.path.join(staging, "old.mp4"), b"?")               # from the command, so who knows
        write(self.p("inbox/a.txt"))
        receive.Receiver().run()
        self.assertEqual(self.saved(), ["a.txt", "old.mp4.incomplete", "whole.txt"])

    def test_full_disk_keeps_the_file_in_the_inbox(self):
        write(self.p("inbox/1.txt"))
        shown = []
        receiver = receive.Receiver()
        with mock.patch.object(local, "fetch", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(receive, "GIVE_UP_AFTER", 1), \
                mock.patch.object(receiver.notifier, "show", side_effect=lambda *a, **k: shown.append(a)):
            self.assertEqual(receiver.run(), 1)
        self.assertEqual(os.listdir(self.p("inbox")), ["1.txt"])
        self.assertIn("No space left", shown[0][1])


if __name__ == "__main__":
    unittest.main()
