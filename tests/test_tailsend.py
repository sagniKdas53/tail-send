"""Run with: /usr/bin/python3 -m unittest discover tests"""
import hashlib
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from tailsend import core, receive  # noqa: E402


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
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            os.environ.pop(name, None)
        self.downloads = self.p("home/Downloads")

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def saved(self):
        return sorted(n for n in os.listdir(self.downloads) if not n.startswith("."))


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

    def test_progress_moves_and_cancel_stops(self):
        os.environ["FAKE_RATE"] = str(20e6)
        path = write(self.p("src/big.bin"), b"x" * 40_000_000)
        seen = []
        transfer = core.Transfer([path], self.device(), lambda i, n, label, f: seen.append(f))
        threading.Timer(1.2, transfer.cancel).start()
        with self.assertRaises(core.Cancelled):
            transfer.run()
        self.assertEqual(seen, sorted(seen))
        self.assertTrue(any(0 < f < 1 for f in seen), seen)

    def test_permission_error_says_what_to_do(self):
        write(self.p("denied"))
        with self.assertRaisesRegex(core.TailscaleError, "--operator"):
            core.Transfer([write(self.p("src/a"))], self.device()).run()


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


if __name__ == "__main__":
    unittest.main()
