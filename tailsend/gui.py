"""The Tail Send window: what you're sending, where it can go, and how far it got."""
import os
import threading
import time
import urllib.parse

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import core, history, icons  # noqa: E402

REFRESH_SECONDS = 5
TOGETHER = 2  # seconds between launches that count as one selection
PHONES = ("android", "ios", "tvos")


def icon_for(system):
    names = ["phone", "phone-symbolic"] if system in PHONES else ["computer", "computer-symbolic"]
    return Gio.ThemedIcon.new_from_names(names)


def local_path(argument):
    """File managers pass paths, but some pass file:// addresses."""
    if argument.startswith("file://"):
        argument = urllib.parse.unquote(urllib.parse.urlsplit(argument).path)
    return os.path.abspath(argument)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app, paths):
        super().__init__(application=app, title="Tail Send", default_width=440, default_height=480)
        icons.set_window_icon(self)
        self.paths = []
        self.devices = []
        self.transfer = None
        self.transfer_to = ""
        self.ident = ""
        self.told = 0  # when the tray last heard about our progress
        self.refreshing = False
        self.wanted = core.load_config()["send"]["last_device"]
        self._build()
        self.add_paths(paths)
        self.refresh()
        self.timer = GLib.timeout_add_seconds(REFRESH_SECONDS, self.refresh)
        self.connect("delete-event", self._on_close)
        self.connect("key-press-event", self._on_key)
        self.show_all()
        self.progress_box.hide()

    # ------------------------------------------------------------ layout

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, border_width=14)
        self.add(box)

        head = Gtk.Box(spacing=8)
        self.summary = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        head.pack_start(self.summary, True, True, 0)
        self.add_button = Gtk.Button(label="Add files…")
        self.add_button.connect("clicked", self._on_add)
        head.pack_end(self.add_button, False, False, 0)
        box.pack_start(head, False, False, 0)

        self.note = Gtk.Label(xalign=0, wrap=True, max_width_chars=48, no_show_all=True)
        self.note.get_style_context().add_class("dim-label")
        box.pack_start(self.note, False, False, 0)

        title = Gtk.Label(label="Send to", xalign=0)
        box.pack_start(title, False, False, 0)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      shadow_type=Gtk.ShadowType.IN)
        self.list = Gtk.ListBox(activate_on_single_click=False)
        self.list.connect("row-selected", lambda *_: self._update_button())
        self.list.connect("row-activated", lambda *_: self._on_send())
        self.empty = Gtk.Label(label="Looking for your devices…", wrap=True, justify=Gtk.Justification.CENTER,
                               margin=24, max_width_chars=40, visible=True)
        self.list.set_placeholder(self.empty)
        scroller.add(self.list)
        box.pack_start(scroller, True, True, 0)

        self.progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.progress_label = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=48)
        self.progress = Gtk.ProgressBar(pulse_step=0.06)
        self.progress_box.pack_start(self.progress_label, False, False, 0)
        self.progress_box.pack_start(self.progress, False, False, 0)
        box.pack_start(self.progress_box, False, False, 0)

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, max_width_chars=48, no_show_all=True)
        box.pack_start(self.status, False, False, 0)

        buttons = Gtk.Box(spacing=8, homogeneous=True, halign=Gtk.Align.END)
        self.cancel_button = Gtk.Button(label="Close")
        self.cancel_button.connect("clicked", self._on_cancel)
        self.send_button = Gtk.Button(label="Send", sensitive=False, can_default=True)
        self.send_button.get_style_context().add_class("suggested-action")
        self.send_button.connect("clicked", lambda *_: self._on_send())
        buttons.pack_start(self.cancel_button, True, True, 0)
        buttons.pack_start(self.send_button, True, True, 0)
        box.pack_start(buttons, False, False, 0)

        self.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        self.drag_dest_add_uri_targets()
        self.connect("drag-data-received", self._on_drop)

    # ------------------------------------------------------------ files

    def add_paths(self, paths):
        missing = [p for p in paths if not os.path.exists(p)]
        self.paths += [p for p in paths if os.path.exists(p) and p not in self.paths]
        if missing:
            self._say(f"Can't find {os.path.basename(missing[0])}. Only files on this computer can be sent.")
        self._describe()
        paths_now = list(self.paths)
        threading.Thread(target=self._measure, args=(paths_now,), daemon=True).start()

    def _describe(self, size=None):
        if not self.paths:
            text = "Nothing to send yet"
        elif len(self.paths) == 1:
            text = os.path.basename(self.paths[0].rstrip("/"))
        else:
            text = f"{len(self.paths)} items"
        if size is not None and self.paths:
            text += f"  ({core.human_size(size)})"
        self.summary.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
        self.summary.set_tooltip_text("\n".join(self.paths[:30]))

        notes = []
        folders = sum(os.path.isdir(p) for p in self.paths)
        if folders:
            notes.append("The folder will arrive as a zip." if folders == 1
                         else f"{folders} folders will arrive as zips.")
        names = [os.path.basename(p.rstrip("/")) for p in self.paths]
        renamed = sum(core.safe_name(n) != n for n in names)
        if renamed:
            notes.append("Taildrop doesn't allow some characters, such as colons, so "
                         + ("the name" if renamed == 1 else f"{renamed} names")
                         + " will be changed on arrival.")
        self.note.set_text(" ".join(notes))
        self.note.set_visible(bool(notes))
        self._update_button()

    def _measure(self, paths):
        try:
            size = sum(core.path_size(p) for p in paths)
        except OSError:
            return
        GLib.idle_add(lambda: paths == self.paths and self._describe(size) and False)

    def _on_add(self, _button):
        dialog = Gtk.FileChooserNative(title="Add files", transient_for=self,
                                       action=Gtk.FileChooserAction.OPEN, select_multiple=True)
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            self.add_paths(dialog.get_filenames())

    def _on_drop(self, _widget, _context, _x, _y, data, _info, _time):
        if not self.transfer:
            self.add_paths([local_path(uri) for uri in data.get_uris() or []])

    # ------------------------------------------------------------ devices

    def refresh(self):
        if not self.refreshing and not self.transfer:
            self.refreshing = True
            threading.Thread(target=self._fetch, daemon=True).start()
        return True

    def _fetch(self):
        try:
            found, error = core.list_devices(), None
        except core.TailscaleError as err:
            found, error = [], str(err)
        GLib.idle_add(self._show_devices, found, error)

    def _show_devices(self, devices, error):
        self.refreshing = False
        self.empty.set_text(error or "No devices to send to. Taildrop only reaches your own, "
                                     "untagged devices, and Send Files must be on in the Tailscale admin console.")
        # "last seen 5m ago" changes constantly; rebuilding for it would disturb the selection.
        if [(d.ip, d.online) for d in devices] == [(d.ip, d.online) for d in self.devices]:
            return
        row = self.list.get_selected_row()
        wanted = row.device.name if row else self.wanted
        self.devices = devices
        for child in self.list.get_children():
            self.list.remove(child)
        for device in devices:
            row = self._row(device)
            self.list.add(row)
            if device.name == wanted and device.online:
                self.list.select_row(row)
        self.list.show_all()
        online = [r for r in self.list.get_children() if r.device.online]
        if not self.list.get_selected_row() and len(online) == 1:
            self.list.select_row(online[0])
        self._update_button()

    @staticmethod
    def _row(device):
        row = Gtk.ListBoxRow()
        row.device = device
        line = Gtk.Box(spacing=12, border_width=8)
        line.pack_start(Gtk.Image.new_from_gicon(icon_for(device.os), Gtk.IconSize.LARGE_TOOLBAR),
                        False, False, 0)
        line.pack_start(Gtk.Label(label=device.name, xalign=0, ellipsize=Pango.EllipsizeMode.END),
                        True, True, 0)
        state = Gtk.Label(label="online" if device.online else "offline")
        state.get_style_context().add_class("dim-label")
        line.pack_end(state, False, False, 0)
        if not device.online:
            line.set_opacity(0.55)
            row.set_tooltip_text(device.detail)
        row.add(line)
        return row

    def _update_button(self):
        row = self.list.get_selected_row()
        self.send_button.set_sensitive(bool(row and self.paths and not self.transfer))
        # Tailscale's idea of who is online can lag behind, so offline isn't a hard stop.
        self.send_button.set_label("Send" if not row or row.device.online else "Try anyway")

    # ------------------------------------------------------------ sending

    def _say(self, text):
        self.status.set_text(text)
        self.status.set_visible(bool(text))

    def _on_send(self):
        row = self.list.get_selected_row()
        if not row or not self.paths or self.transfer:
            return
        self._say("")
        self.told, self.transfer_to = 0, row.device.name
        self.ident = f"{os.getpid()}-{time.time_ns()}"
        self.transfer = core.Transfer(list(self.paths), row.device,
                                      self._report)
        self._busy(True)
        threading.Thread(target=self._work, args=(self.transfer,), daemon=True).start()

    def _report(self, index, total, label, fraction):
        """Called on the worker thread, up to four times a second."""
        now = time.monotonic()
        if now - self.told >= 1:
            self.told = now
            percent = None if fraction is None else int((index + fraction) / total * 100)
            history.set_sending(self.ident, self.transfer_to, percent)
        GLib.idle_add(self._on_progress, index, total, label, fraction)

    def _work(self, transfer):
        try:
            transfer.run()
            result = None
        except core.Cancelled:
            result = "Cancelled."
        except (core.TailscaleError, OSError) as err:
            result = f"Not sent. {err}"
        finally:
            history.clear_sending(self.ident)
        GLib.idle_add(self._finished, transfer, result)

    def _busy(self, busy):
        self.progress_box.set_visible(busy)
        self.list.set_sensitive(not busy)
        self.add_button.set_sensitive(not busy)
        self.cancel_button.set_label("Cancel" if busy else "Close")
        self._update_button()

    def _on_progress(self, index, total, label, fraction):
        count = f" ({index + 1} of {total})" if total > 1 else ""
        if fraction is None:
            self.progress_label.set_text(f"{label}{count}")
            self.progress.pulse()
            return
        self.progress_label.set_text(f"{label}{count}  {fraction:.0%}")
        self.progress.set_fraction((index + fraction) / total)

    def _finished(self, transfer, problem):
        self.transfer = None
        self._busy(False)
        if problem:
            self._say(problem)
            return
        device = transfer.device.name
        self.wanted = device
        core.remember_device(device)
        count = len(transfer.paths)
        self._say(f"Sent {'1 item' if count == 1 else f'{count} items'} to {device}.")
        if not self.is_active():
            note = Gio.Notification.new("Sent")
            note.set_body(self.status.get_text())
            self.get_application().send_notification("sent", note)

    def _on_cancel(self, _button):
        if self.transfer:
            self.transfer.cancel()
        else:
            self.close()

    def _on_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape and not self.transfer:
            self.close()

    def _on_close(self, *_):
        if self.transfer:
            self._say("Still sending. Press Cancel first if you want to stop.")
            return True
        GLib.source_remove(self.timer)
        return False


class App(Gtk.Application):
    """Thunar's Send To starts us once per selected file, so launches that arrive together
    are collected in one window. A later launch gets a window of its own."""

    def __init__(self):
        super().__init__(application_id="io.github.tailsend", flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.latest = None
        self.last_open = 0

    def do_activate(self):  # pylint: disable=arguments-differ
        Window(self, []).present()

    def do_open(self, files, _count, _hint):  # pylint: disable=arguments-differ
        paths = [f.get_path() or f.get_uri() for f in files]
        now = time.monotonic()
        if self.latest in self.get_windows() and not self.latest.transfer and now - self.last_open < TOGETHER:
            self.latest.add_paths(paths)
        else:
            self.latest = Window(self, paths)
        self.last_open = now
        self.latest.present()


def main(arguments):
    if arguments and arguments[0] in ("-h", "--help"):
        print("usage: tail-send [FILE OR FOLDER]...")
        return 0
    paths = [local_path(a) for a in arguments]
    return App().run(["tail-send", "--", *paths] if paths else ["tail-send"])
