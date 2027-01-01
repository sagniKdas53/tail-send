"""Your own tray icon: turns one picture into the connected, disconnected and receiving icons.

Everything, with a copy of the original, is kept in the config folder. Updating and uninstalling
leave it alone.
"""
import hashlib
import os
import re
import shutil

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

from . import core  # noqa: E402

SIZE = 64
STATES = ("on", "off", "busy")
BADGE = (b'<svg xmlns="http://www.w3.org/2000/svg" width="36" height="36" viewBox="0 0 36 36">'
         b'<circle cx="18" cy="18" r="17" fill="#1f9d57"/><path d="M18 9v16M11 18.5l7 7 7-7" fill="none" '
         b'stroke="#fff" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/></svg>')


def _root():
    return os.path.join(os.path.dirname(core.config_path()), "icons")


def chosen():
    """The folder and base name of your icon, or None for the built-in one."""
    name = core.load_config().get("tray", "icon", fallback="")
    folder = os.path.join(_root(), name)
    if re.fullmatch(r"[0-9a-f]{12}", name) and all(
            os.path.exists(os.path.join(folder, f"{name}-{state}.png")) for state in STATES):
        return folder, name
    return None


def _canvas():
    made = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, SIZE, SIZE)
    made.fill(0)
    return made


def _place(source, alpha=255):
    """Centre the picture on a transparent square, so that wide ones aren't stretched."""
    made = _canvas()
    width, height = source.get_width(), source.get_height()
    left, top = (SIZE - width) // 2, (SIZE - height) // 2
    source.composite(made, left, top, width, height, left, top, 1, 1, GdkPixbuf.InterpType.BILINEAR, alpha)
    return made


def choose(path):
    """Raises GLib.Error if the file isn't a picture."""
    with open(path, "rb") as handle:
        # A new name for each picture, because panels remember what an icon name looked like.
        name = hashlib.sha256(handle.read()).hexdigest()[:12]
    source = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, SIZE, SIZE, True)
    on = _place(source)
    grey = source.copy()
    source.saturate_and_pixelate(grey, 0, False)
    off = _place(grey, 110)
    loader = GdkPixbuf.PixbufLoader()
    loader.write(BADGE)
    loader.close()
    badge, busy = loader.get_pixbuf(), on.copy()
    side = badge.get_width()
    corner = SIZE - side
    badge.composite(busy, corner, corner, side, side, corner, corner, 1, 1, GdkPixbuf.InterpType.BILINEAR, 255)

    folder = os.path.join(_root(), name)
    os.makedirs(folder, exist_ok=True)
    for state, picture in zip(STATES, (on, off, busy)):
        picture.savev(os.path.join(folder, f"{name}-{state}.png"), "png", [], [])
    shutil.copyfile(path, os.path.join(folder, "original" + os.path.splitext(path)[1].lower()))
    core.save_setting("tray", "icon", name)
    _tidy(keep=name)


def reset():
    core.save_setting("tray", "icon", "")
    _tidy()


def _tidy(keep=None):
    try:
        for name in os.listdir(_root()):
            if name != keep and re.fullmatch(r"[0-9a-f]{12}", name):
                shutil.rmtree(os.path.join(_root(), name), ignore_errors=True)
    except OSError:
        pass
