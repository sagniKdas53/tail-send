"""Your own tray icon: turns one picture into an icon for each state.

Everything, with a copy of the original, is kept in the config folder. Updating and uninstalling
leave it alone.
"""
import glob
import hashlib
import os
import re
import shutil

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402

from . import core  # noqa: E402

SIZE = 64
STATES = ("on", "off", "ping", "receive", "send")
BADGES = {
    "ping": ("#a04df3", '<circle cx="18" cy="18" r="5.5" fill="#fff"/>'),
    "receive": ("#1f7fe0", '<path d="M18 9v16M11 18.5l7 7 7-7"/>'),
    "send": ("#c98a00", '<path d="M18 27V11M11 17.5l7-7 7 7"/>'),
}
BADGE = ('<svg xmlns="http://www.w3.org/2000/svg" width="36" height="36" viewBox="0 0 36 36">'
         '<circle cx="18" cy="18" r="17" fill="{}"/><g fill="none" stroke="#fff" stroke-width="4" '
         'stroke-linecap="round" stroke-linejoin="round">{}</g></svg>')


def _root():
    return os.path.join(os.path.dirname(core.config_path()), "icons")


def chosen():
    """The folder and base name of your icon, or None for the built-in one."""
    name = core.load_config().get("tray", "icon", fallback="")
    if not re.fullmatch(r"[0-9a-f]{12}", name):
        return None
    folder = os.path.join(_root(), name)
    originals = glob.glob(os.path.join(folder, "original.*"))
    if originals and _is_comet(originals[0]):
        return None  # picked by hand before it became the built-in icon, which can also pulse
    if not all(os.path.exists(os.path.join(folder, f"{name}-{state}.png")) for state in STATES):
        # Made by an older version that knew fewer states. Draw it again from what it kept.
        source = originals[0] if originals else os.path.join(folder, f"{name}-on.png")
        try:
            _render(source, folder, name)
        except (GLib.Error, OSError) as err:
            print(f"using the built-in icon: {err}")
            return None
    return folder, name


def _is_comet(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return "M34.4 7.2C20 18 7 32 3 56" in handle.read(20000)
    except (OSError, UnicodeDecodeError):
        return False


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


def _badge(state):
    loader = GdkPixbuf.PixbufLoader()
    loader.write(BADGE.format(*BADGES[state]).encode())
    loader.close()
    return loader.get_pixbuf()


def _render(path, folder, name):
    source = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, SIZE, SIZE, True)
    grey = source.copy()
    source.saturate_and_pixelate(grey, 0, False)
    pictures = {"on": _place(source), "off": _place(grey, 110)}
    for state in BADGES:
        badge, made = _badge(state), pictures["on"].copy()
        side = badge.get_width()
        corner = SIZE - side
        badge.composite(made, corner, corner, side, side, corner, corner, 1, 1,
                        GdkPixbuf.InterpType.BILINEAR, 255)
        pictures[state] = made
    os.makedirs(folder, exist_ok=True)
    for state, picture in pictures.items():
        picture.savev(os.path.join(folder, f"{name}-{state}.png"), "png", [], [])


def choose(path):
    """Raises GLib.Error if the file isn't a picture."""
    with open(path, "rb") as handle:
        # A new name for each picture, because panels remember what an icon name looked like.
        name = hashlib.sha256(handle.read()).hexdigest()[:12]
    folder = os.path.join(_root(), name)
    _render(path, folder, name)
    kept = os.path.join(folder, "original" + os.path.splitext(path)[1].lower())
    if os.path.realpath(path) != os.path.realpath(kept):
        shutil.copyfile(path, kept)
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
