"""Adds Tail Send to every file manager's "Open With" without taking over double-click.

A desktop entry has to name each file type it opens, and an app installed for the user beats
system apps when a type has no explicit default. So this lists only the types that already
have a default app, and pins that app as the default wherever it was only implied.
"""
import json
import os
import subprocess
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import core  # noqa: E402

ENTRY = "tail-send.desktop"
SECTION = "Default Applications"


def apps_dir():
    return os.path.join(core.xdg("XDG_DATA_HOME", ".local/share"), "applications")


def mimeapps():
    return os.path.join(core.xdg("XDG_CONFIG_HOME", ".config"), "mimeapps.list")


def manifest():
    return os.path.join(core.xdg("XDG_CONFIG_HOME", ".config"), core.APP, "pinned-defaults.json")


def load_keyfile():
    keys = GLib.KeyFile()
    keys.set_list_separator(ord(";"))
    try:
        keys.load_from_file(mimeapps(), GLib.KeyFileFlags.KEEP_COMMENTS | GLib.KeyFileFlags.KEEP_TRANSLATIONS)
    except GLib.Error as err:
        if os.path.exists(mimeapps()) and os.path.getsize(mimeapps()):
            raise SystemExit(f"{mimeapps()} can't be read, so Open With was left alone: {err.message}")
    return keys


def save_keyfile(keys):
    """Replace the file in one step, so an interruption can't truncate it."""
    path = os.path.realpath(mimeapps())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tail-send-new"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(keys.to_data()[0])
    os.replace(temp, path)


def known_types():
    for folder in [core.xdg("XDG_DATA_HOME", ".local/share"), *GLib.get_system_data_dirs()]:
        try:
            with open(os.path.join(folder, "mime", "types"), encoding="utf-8") as handle:
                for line in handle:
                    kind = line.strip()
                    if "/" in kind and not kind.startswith(("x-scheme-handler/", "x-content/", "multipart/")):
                        if not kind.startswith("inode/") or kind == "inode/directory":
                            yield kind
        except OSError:
            pass


def explicit(keys, kind):
    try:
        return keys.get_string(SECTION, kind)
    except GLib.Error:
        return None


def entry_text(program, types=()):
    lines = ["[Desktop Entry]", "Type=Application", "Name=Tail Send",
             "Comment=Send files to your devices with Taildrop", f'Exec="{program}" %F',
             "Icon=" + os.path.join(os.path.dirname(program), "icons", "tail-send-app.svg"),
             "Terminal=false", "Categories=Network;FileTransfer;",
             "StartupNotify=true"]
    if types:
        lines.append("MimeType=" + ";".join(types) + ";")
    return "\n".join(lines) + "\n"


def refresh():
    subprocess.run(["update-desktop-database", "-q", apps_dir()], check=False, stderr=subprocess.DEVNULL)


def add(program, open_with=True):
    remove()  # so that a second install sees your real defaults, not ours
    types, pins = [], {}
    if open_with:
        keys = load_keyfile()
        for kind in sorted(set(known_types())):
            default = Gio.AppInfo.get_default_for_type(kind, False)
            if default is None or default.get_id() in (None, ENTRY):
                continue
            types.append(kind)
            if explicit(keys, kind) is None:
                pins[kind] = default.get_id()
        os.makedirs(os.path.dirname(manifest()), exist_ok=True)
        with open(manifest(), "w", encoding="utf-8") as handle:
            json.dump(pins, handle, indent=1)
        for kind, app in pins.items():
            keys.set_string(SECTION, kind, app + ";")
        if pins:
            save_keyfile(keys)
    os.makedirs(apps_dir(), exist_ok=True)
    with open(os.path.join(apps_dir(), ENTRY), "w", encoding="utf-8") as handle:
        handle.write(entry_text(program, types))
    refresh()
    return len(types), len(pins)


def remove():
    try:
        os.unlink(os.path.join(apps_dir(), ENTRY))
    except FileNotFoundError:
        pass
    refresh()
    try:
        with open(manifest(), encoding="utf-8") as handle:
            pins = json.load(handle)
    except (OSError, ValueError):
        return
    keys = load_keyfile()
    changed = False
    for kind, app in pins.items():
        # Leave it alone if you have picked another app since.
        if explicit(keys, kind) in (app, app + ";"):
            keys.remove_key(SECTION, kind)
            changed = True
    if changed:
        save_keyfile(keys)
    os.unlink(manifest())


if __name__ == "__main__":
    if sys.argv[1] == "add":
        listed, pinned = add(sys.argv[2], "--no-open-with" not in sys.argv)
        print(f"Open With: {listed} file types, {pinned} current defaults pinned")
    else:
        remove()
