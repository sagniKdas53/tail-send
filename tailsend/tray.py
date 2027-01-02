"""The tray icon: your devices, their addresses, ping, and what has been received.

It only displays. Files are received by systemd starting tail-receive, whether or not this runs.
"""
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from . import core, history, icons, iconset  # noqa: E402
from .notify import Notifier  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
POLL_SECONDS = 30
SHOW_RECEIVED = 8
FRAME_MS = 100


def find_indicator():
    for name in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(name, "0.1")
            return getattr(__import__("gi.repository", fromlist=[name]), name)
        except (ImportError, ValueError, AttributeError):
            continue
    return None


class Icon:
    """An app indicator, or the older kind of tray icon where that library is missing."""

    def __init__(self):
        self.name = None
        self.own = iconset.chosen()
        self.folder, self.base = self.own or (icons.folder(), "tail-send")
        self.extension = ".png" if self.own else ".svg"
        library = find_indicator()
        self.indicator = self.status = None
        if library:
            # XFCE's indicator plugin sorts by this name, capitals first. System icons such as
            # blueman and nm-applet are lowercase, so this stays among the apps, next to MEGAsync.
            self.indicator = library.Indicator.new_with_path(
                "TailSend", self.still("off"), library.IndicatorCategory.APPLICATION_STATUS, self.folder)
            self.indicator.set_status(library.IndicatorStatus.ACTIVE)
            self.indicator.set_title("Tail Send")
        else:
            self.status = Gtk.StatusIcon(title="Tail Send")
            self.status.connect("popup-menu", self._popup)
            self.status.connect("activate", lambda icon: self._popup(icon, 1, Gtk.get_current_event_time()))
        self.menu = None

    def _popup(self, icon, button, time):
        if self.menu:
            self.menu.popup(None, None, Gtk.StatusIcon.position_menu, icon, button, time)

    def set_menu(self, menu):
        self.menu = menu
        if self.indicator:
            self.indicator.set_menu(menu)

    def still(self, state, online=0, total=0):
        if self.own or state == "off":
            return f"{self.base}-{state}"
        return icons.resting(online, total)

    def frames(self, state, online=0, total=0):
        if self.own:
            return [self.still(state)] * 8 + [self.still("on")] * 8
        return icons.frames(state, online, total)

    def set_icon(self, name, text):
        if (name, text) == self.name:
            return
        self.name = (name, text)
        if self.indicator:
            self.indicator.set_icon_full(name, text)
        else:
            self.status.set_from_file(os.path.join(self.folder, name + self.extension))
            self.status.set_tooltip_text(text)


class Show:
    """Plays what is going on. A scene always finishes, so even a quick ping can be seen."""

    TEXT = {"ping": "Working…", "receive": "Receiving a file", "send": "Sending a file"}

    def __init__(self, icon):
        self.icon = icon
        self.connected, self.online, self.total = False, 0, 0
        self.moving = []    # "receive" and "send", or both, which then take turns
        self.jobs = 0       # pings and switches that are still running
        self.once = []      # things too short to be seen otherwise, one scene each
        self.scene = []
        self.timer = None

    def rest(self, connected, online, total, moving):
        self.connected, self.online, self.total, self.moving = connected, online, total, moving
        self.wake()

    def _rest_now(self):
        if not self.connected:
            self.icon.set_icon(self.icon.still("off"), "Tailscale is not connected")
            return
        self.icon.set_icon(self.icon.still("on", self.online, self.total),
                           f"Connected, {self.online} of {self.total} other devices online")

    def begin(self):
        self.jobs += 1
        self.blink("ping")

    def end(self):
        self.jobs -= 1

    def blink(self, state):
        if state not in self.once:
            self.once.append(state)
        self.wake()

    def _next(self):
        """What to play now, or nothing."""
        if self.once:
            return [self.once.pop(0)]
        return ["ping"] if self.jobs else self.moving

    def wake(self):
        if self.timer:
            return
        states = self._next()
        if not states:
            self._rest_now()
            return
        self.scene = [(name, self.TEXT[state]) for state in states
                      for name in self.icon.frames(state, self.online, self.total)]
        if Gtk.Settings.get_default().get_property("gtk-enable-animations"):
            self.timer = GLib.timeout_add(FRAME_MS, self._tick)
        else:
            # Hold one picture instead. Look again in a while, for when it's over.
            self.icon.set_icon(*self.scene[len(self.scene) // 2])
            self.timer = GLib.timeout_add(1000, self._again)

    def _tick(self):
        self.icon.set_icon(*self.scene.pop(0))
        return True if self.scene else self._again()

    def _again(self):
        self.timer = None
        self.wake()
        return False


def item(label, action=None, *args):
    made = Gtk.MenuItem(label=label)
    if action:
        made.connect("activate", lambda _item: action(*args))
    else:
        made.set_sensitive(False)
    return made


class Tray:
    def __init__(self, app):
        self.app = app
        self.icon = Icon()
        self.show = Show(self.icon)
        self.notifier = Notifier()
        self.workers = ThreadPoolExecutor(max_workers=8)
        self.net = None
        self.error = "Connecting to Tailscale…"
        self.polling = False
        self.shape = None
        self.pings = {}
        self.ping_items = {}
        self.rebuild()
        self.poll()
        GLib.timeout_add_seconds(POLL_SECONDS, self.poll)
        # Created by the receiver, so watch the folder: the file is replaced on every update.
        folder = os.path.dirname(history.path())
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.monitor = Gio.File.new_for_path(folder).monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.seen = set()
        self.newest = self._newest(history.read())
        self.monitor.connect("changed", self._changed)

    # ------------------------------------------------------------ state

    def poll(self):
        if not self.polling:
            self.polling = True
            threading.Thread(target=self._fetch, daemon=True).start()
        return True

    def _fetch(self):
        try:
            net, error = core.tailnet(), None
        except core.TailscaleError as err:
            net, error = None, str(err)
        GLib.idle_add(self._fetched, net, error)

    def _fetched(self, net, error):
        self.polling = False
        before, self.net, self.error = self.net, net, error
        if before and net and before.running and net.running and self.watching():
            was = {m.ip: m.online for m in before.machines}
            for name, text in (("online", "is online"), ("offline", "went offline")):
                names = [m.name for m in net.machines
                         if m.ip in was and was[m.ip] != m.online and m.online == (name == "online")]
                if names:
                    self.show.blink("ping")
                    self.say(f"{', '.join(names)} {text if len(names) == 1 else text.replace('is', 'are', 1)}")
        self.refresh()

    @staticmethod
    def watching():
        return core.load_config().getboolean("tray", "watch_devices", fallback=False)

    @staticmethod
    def _newest(state):
        return state["received"][0]["time"] if state["received"] else 0

    def _changed(self, _monitor, *files_and_event):
        """A small file can come and go before we look, so make sure that it gets one comet."""
        for file in files_and_event[:2]:
            name = file.get_basename() if file else ""
            if name.startswith("sending-") and name.endswith(".json") and name not in self.seen:
                self.seen.add(name)
                self.show.blink("send")
        newest = self._newest(history.read())
        if newest > self.newest:
            self.newest = newest
            self.show.blink("receive")
        self.refresh()

    def refresh(self):
        """Update the menu. It's only rebuilt when its entries change, since that can close it."""
        state = history.read()
        incoming = state["incoming"]
        net = self.net
        sending = history.read_sending()
        moving = [name for name, active in (("receive", incoming), ("send", sending)) if active]
        machines = net.machines if net else []
        self.show.rest(bool(net and net.running), sum(m.online for m in machines), len(machines), moving)
        shape = (self.error, net and (net.state, net.me.ip, [
            (m.name, m.ip, m.online, m.can_receive, None if m.online else core.ago(m.last_seen))
            for m in net.machines]), [f["path"] for f in state["received"]], bool(incoming), len(sending))
        if shape != self.shape:
            self.shape = shape
            self.rebuild(state, sending)
            return
        if incoming:
            self.incoming_item.set_label(self._incoming_text(incoming))
        for line, one in zip(self.sending_items, sending):
            line.set_label(self._sending_text(one))

    @staticmethod
    def _incoming_text(incoming):
        percent = incoming["percent"]
        return f"Receiving {incoming['name']}" + (f", {percent}%" if percent is not None else "…")

    @staticmethod
    def _sending_text(sending):
        percent = sending["percent"]
        return f"Sending to {sending['device']}" + (f", {percent}%" if percent is not None else "…")

    # ------------------------------------------------------------ menu

    def rebuild(self, state=None, sending=()):
        state = state or history.read()
        menu = Gtk.Menu()
        self.ping_items = {}
        net = self.net

        if not net:
            menu.append(item(self.error))
        elif net.running:
            menu.append(item(f"{net.me.name}  {net.me.ip}", self.copy, net.me.ip))
        elif net.state == "NeedsLogin":
            menu.append(item("Signed out. Run: tailscale up"))
        else:
            menu.append(item("Tailscale is disconnected"))

        self.incoming_item = item("")
        if state["incoming"]:
            self.incoming_item.set_label(self._incoming_text(state["incoming"]))
            menu.append(self.incoming_item)
        self.sending_items = [item(self._sending_text(one)) for one in sending]
        for line in self.sending_items:
            menu.append(line)
        menu.append(Gtk.SeparatorMenuItem())

        if net and net.running:
            online = [m for m in net.machines if m.online]
            offline = [m for m in net.machines if not m.online]
            for machine in online:
                menu.append(self._machine(machine))
            if not online:
                menu.append(item("No other device is online"))
            if offline:
                rest = Gtk.Menu()
                for machine in offline:
                    seen = core.ago(machine.last_seen)
                    rest.append(item(f"{machine.name}  {machine.ip}" + (f"  ({seen})" if seen else ""),
                                     self.copy, machine.ip))
                holder = Gtk.MenuItem(label=f"Offline ({len(offline)})", submenu=rest)
                menu.append(holder)
            menu.append(Gtk.SeparatorMenuItem())
            if online:
                menu.append(item("Ping all", self.ping, online))
            menu.append(item("Send files…", self.send))

        menu.append(self._received(state["received"]))
        menu.append(Gtk.SeparatorMenuItem())
        watch = Gtk.CheckMenuItem(label="Notify when devices come and go", active=self.watching())
        watch.connect("toggled", self._set_watching)
        menu.append(watch)
        if net and net.running:
            menu.append(item("Disconnect Tailscale", self.switch, "down"))
        elif net and net.state != "NeedsLogin":
            menu.append(item("Connect Tailscale", self.switch, "up"))
        menu.append(item("Change icon…", self.change_icon))
        if iconset.chosen():
            menu.append(item("Use the built-in icon", self.reset_icon))
        menu.append(item("Quit", self.app.quit))
        menu.show_all()
        self.icon.set_menu(menu)

    def _machine(self, machine):
        sub = Gtk.Menu()
        sub.append(item(f"Copy {machine.ip}", self.copy, machine.ip))
        if machine.dns:
            sub.append(item(f"Copy {machine.dns}", self.copy, machine.dns))
        ping = item(self._ping_text(machine), self.ping, [machine])
        self.ping_items[machine.ip] = (ping, machine)
        sub.append(ping)
        if machine.can_receive:
            sub.append(item("Send files…", self.send, machine.name))
        return Gtk.MenuItem(label=f"{machine.name}  {machine.ip}", submenu=sub)

    def _ping_text(self, machine):
        return f"Ping  ({self.pings[machine.ip]})" if machine.ip in self.pings else "Ping"

    def _received(self, files):
        sub = Gtk.Menu()
        there = [f["path"] for f in files if os.path.exists(f["path"])][:SHOW_RECEIVED]
        for path in there:
            name = os.path.basename(path)
            sub.append(item(name if len(name) <= 50 else name[:30] + "…" + name[-19:], self.open, path))
        if not there:
            sub.append(item("Nothing yet"))
        sub.append(Gtk.SeparatorMenuItem())
        sub.append(item("Open the folder", self.open, core.download_dir()))
        return Gtk.MenuItem(label="Received files", submenu=sub)

    # ------------------------------------------------------------ actions

    def say(self, title, body="", icon="network-workgroup"):
        self.notifier.show(title, body, icon=icon, passing=True)

    def copy(self, text):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()
        self.show.blink("ping")
        self.say(f"Copied {text}", icon="edit-copy")

    def ping(self, machines):
        def work():
            answers = list(self.workers.map(lambda m: core.ping(m.ip) or "no answer", machines))
            GLib.idle_add(self._pinged, machines, answers)
        self.show.begin()
        threading.Thread(target=work, daemon=True).start()

    def _pinged(self, machines, answers):
        self.show.end()
        for machine, answer in zip(machines, answers):
            self.pings[machine.ip] = answer
            if machine.ip in self.ping_items:
                self.ping_items[machine.ip][0].set_label(self._ping_text(machine))
        if len(machines) == 1:
            self.say(machines[0].name, answers[0])
        else:
            self.say("Ping", "\n".join(f"{m.name}: {a}" for m, a in zip(machines, answers)))

    def send(self, device=None):
        if device:
            core.remember_device(device)  # the window starts with this one selected
        subprocess.Popen([os.path.join(HERE, "tail-send")], start_new_session=True)

    def open(self, path):
        try:
            Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(path, None), None)
        except GLib.Error as err:
            self.say("Couldn't open it", err.message, "dialog-error")

    def switch(self, direction):
        def work():
            try:
                core.run([direction], timeout=30)
            except core.TailscaleError as err:
                GLib.idle_add(self.say, "That didn't work", str(err), "dialog-error")
            GLib.idle_add(self.show.end)
            GLib.idle_add(self.poll)
        self.show.begin()
        threading.Thread(target=work, daemon=True).start()

    def change_icon(self):
        dialog = Gtk.FileChooserNative(title="Choose a tray icon", action=Gtk.FileChooserAction.OPEN)
        pictures = Gtk.FileFilter()
        pictures.set_name("Pictures")
        pictures.add_pixbuf_formats()
        dialog.add_filter(pictures)
        if dialog.run() != Gtk.ResponseType.ACCEPT:
            return
        try:
            iconset.choose(dialog.get_filename())
        except (GLib.Error, OSError) as err:
            self.say("That picture can't be used", str(getattr(err, "message", err)), "dialog-error")
            return
        self.app.restart()

    def reset_icon(self):
        iconset.reset()
        self.app.restart()

    def _set_watching(self, check):
        core.save_setting("tray", "watch_devices", "yes" if check.get_active() else "no")


class App(Gtk.Application):
    """Registers a name on the session bus, so that starting it twice gives one icon."""

    def __init__(self):
        super().__init__(application_id="io.github.tailsend.tray", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.tray = None
        self.again = False

    def restart(self):
        """Panels look for an icon where it was when the tray started, so start over."""
        self.again = True
        self.quit()

    def do_activate(self):  # pylint: disable=arguments-differ
        if not self.tray:
            self.hold()
            self.tray = Tray(self)


def main():
    app = App()
    code = app.run([])
    if app.again:
        time.sleep(0.5)  # let go of the name on the bus, or the new one would think it's a duplicate
        os.execv(sys.executable, [sys.executable, os.path.join(HERE, "tail-send-tray")])
    return code
