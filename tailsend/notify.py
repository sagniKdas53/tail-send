"""Desktop notifications with buttons, sent over D-Bus.

notify-send on Ubuntu 22.04 is too old for buttons.
"""
import os
import subprocess
import time

try:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None  # a headless machine: files still arrive, just silently

DISMISSED = 2  # the reason code for "closed by the user"


class Notifier:
    """One desktop notification that is updated in place, with buttons."""

    def __init__(self):
        self.ident = 0
        self.files = []
        self.dismissed = False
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

    def show(self, title, body="", files=(), icon="folder-download", passing=False):
        """passing is for short-lived news, which is kept out of the notification log.

        There's a standard hint for a progress bar, but XFCE hides the text when it's used.
        """
        if not passing:
            print(f"{title} {body}".strip())
        self.files = list(files)
        self.dismissed = False
        if not self.bus:
            return
        actions = []
        if self.files:
            # XFCE draws "default" as a button; GNOME and KDE use it for a click on the body.
            actions = ["default", "Show in folder"]
            if len(self.files) == 1:
                actions += ["open", "Open"]
        hints = {"transient": GLib.Variant("b", True)} if passing else {}
        body = GLib.markup_escape_text(body)
        try:
            reply = self._call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                               "org.freedesktop.Notifications", "Notify",
                               GLib.Variant("(susssasa{sv}i)", ("Tail Send", self.ident, icon, title,
                                                                body, actions, hints, -1)))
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
            self.dismissed = value == DISMISSED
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
