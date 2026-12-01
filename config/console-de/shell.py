#!/usr/bin/env python3
"""Console DE - PS5-style home shell."""

import gc
import glob
import csv
import configparser
import json
import math
import os
import re
import select
import shlex
import signal
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")


class _FrameTimer:
    """Accumulates animation time from the GTK frame clock.

    The frame clock is paced by the display itself, so animations driven by
    it stay even at any refresh rate (60, 120, 144 Hz, VRR). One long frame
    (heavy work on the main loop) is clamped so it shows up as a brief pause
    instead of the animation jumping ahead.
    """
    MAX_STEP = 0.1

    def __init__(self):
        self.elapsed = 0.0
        self._last = None

    def advance(self, frame_clock):
        now = frame_clock.get_frame_time() / 1_000_000.0
        if self._last is not None:
            self.elapsed += min(max(0.0, now - self._last), self.MAX_STEP)
        self._last = now
        return self.elapsed

# Set GDK_SCALE BEFORE importing GTK — must happen at module level
# The DE shell keeps a fixed 3x visual design. The setting file controls
# only labwc's output scale and the scale passed to launched applications.
_scale = 3

# Reference resolution from the existing installation; percentage-based
# geometry already adapts, while pixel-sized text/icons need the same ratio.
_REFERENCE_WIDTH = 2880
_REFERENCE_HEIGHT = 1800
_render_scale = float(_scale)

_menu_font_size_file = os.path.expanduser("~/.config/console-de/menu_font_size")
try:
    with open(_menu_font_size_file) as f:
        _menu_font_size = float(f.read().strip())
except Exception:
    _menu_font_size = 1.0

_menu_font_weight_file = os.path.expanduser("~/.config/console-de/menu_font_weight")
try:
    with open(_menu_font_weight_file) as f:
        _menu_font_weight = int(f.read().strip())
except Exception:
    _menu_font_weight = 600

# The shell scales its own layout manually; keep GTK at 1x so its widgets
# are not scaled a second time by the compositor output scale.
_env_scale = os.environ.get("GDK_SCALE", "unset")
os.environ["GDK_SCALE"] = "1"
os.environ["GDK_DPI_SCALE"] = "1"

def _early_log(msg):
    try:
        with open(os.path.expanduser("~/.cache/console-de-shell.log"), "a") as _f:
            _f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _wlr_read_outputs():
    """[(name, enabled, scale)] from wlr-randr, or None when unavailable."""
    wlr = shutil.which("wlr-randr")
    if not wlr or not os.environ.get("WAYLAND_DISPLAY"):
        return None
    try:
        listing = subprocess.run([wlr], capture_output=True, text=True,
                                 timeout=8).stdout
    except Exception as exc:
        _early_log(f"wlr-randr listing failed: {exc}")
        return None
    outputs, cur = [], None
    for line in listing.splitlines():
        if line and not line[0].isspace():
            if cur:
                outputs.append(tuple(cur))
            cur = [line.split()[0], True, None]
        elif cur is not None:
            low = line.strip().lower()
            if low.startswith("enabled:"):
                cur[1] = "yes" in low
            elif low.startswith("scale:"):
                try:
                    cur[2] = float(low.split(":", 1)[1])
                except ValueError:
                    pass
    if cur:
        outputs.append(tuple(cur))
    return outputs


def _wlr_set_scale(names, scale):
    wlr = shutil.which("wlr-randr")
    ok = False
    for name in names:
        try:
            result = subprocess.run(
                [wlr, "--output", name, "--scale", f"{scale:g}"],
                capture_output=True, text=True, timeout=8)
            _early_log(f"wlr-randr {name} --scale {scale:g}: "
                       f"rc={result.returncode} {result.stderr.strip()}")
            ok = ok or result.returncode == 0
        except Exception as exc:
            _early_log(f"wlr-randr scale failed for {name}: {exc}")
    return ok


def _saved_display_scale():
    """Saved scale (1.0 - 2.0) from the settings file, or None."""
    try:
        with open(os.path.expanduser("~/.config/console-de/scale")) as f:
            return max(1.0, min(2.0, float(f.read().strip())))
    except Exception:
        return None


def _sync_output_scale_with_saved():
    """Make labwc's real output scale match the saved setting.

    After a fresh login the compositor starts at whatever its own config says
    (the old helper only understands whole numbers), while the shell shows the
    saved value. Fix the output before the shell measures the screen.
    Returns True when a change was made.
    """
    want = _saved_display_scale()
    outputs = _wlr_read_outputs()
    if want is None or not outputs:
        return False
    bad = [name for name, enabled, scale in outputs
           if enabled and (scale is None or abs(scale - want) > 0.01)]
    if not bad:
        return False
    _early_log(f"Output scale mismatch at startup ({bad}); applying {want:g}")
    if _wlr_set_scale(bad, want):
        time.sleep(0.6)  # let labwc resize the output before GTK reads it
        return True
    return False


# Log before GTK import
try:
    with open(os.path.expanduser("~/.cache/console-de-shell.log"), "a") as _f:
        _f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                 f"SCALE: file={_scale} env_was={_env_scale} now={os.environ['GDK_SCALE']}\n")
except Exception:
    pass

try:
    _sync_output_scale_with_saved()
except Exception as _exc:
    _early_log(f"Startup output scale sync failed: {_exc}")

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Gdk, GLib, GdkPixbuf, Gio, Pango

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell
    HAVE_LAYER_SHELL = True
except (ImportError, ValueError):
    GtkLayerShell = None
    HAVE_LAYER_SHELL = False


def _layer_shell_available():
    """Return whether this Wayland compositor actually advertises layer-shell."""
    if (not HAVE_LAYER_SHELL or
            os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland"):
        return False
    try:
        return bool(GtkLayerShell.is_supported())
    except Exception as exc:
        _log(f"Layer Shell support check failed; using GTK windows: {exc}")
        return False

try:
    import cairo
    HAVE_CAIRO = True
except ImportError:
    HAVE_CAIRO = False

try:
    import evdev
    from evdev import ecodes
    HAVE_EVDEV = True
except ImportError:
    HAVE_EVDEV = False

def _log(msg):
    try:
        with open(os.path.expanduser("~/.cache/console-de-shell.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


_SETTINGS_GRADIENT_CACHE = {}


CC_CELL_PCT = 6.0    # Control Center icon cell width, % of screen width
CC_BOTTOM_PCT = 1.8  # gap between the Control Center row and the bottom edge, % of height
CC_ICON_PCT = 4.6    # Control Center icon height, % of screen height


def _paint_settings_gradient(cr, w, h):
    """Paint the reference gradient shared by Settings and startup."""
    if w <= 0 or h <= 0:
        return
    key = (int(w), int(h))
    if key not in _SETTINGS_GRADIENT_CACHE:
        _name = "settings_startup_gradient.png"
        image_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), _name)
        if not os.path.isfile(image_path):
            for _dir in (os.path.expanduser("~/.config/console-de"),
                         os.getcwd()):
                _alt = os.path.join(_dir, _name)
                if os.path.isfile(_alt):
                    image_path = _alt
                    break
        try:
            image = GdkPixbuf.Pixbuf.new_from_file(image_path)
            if image.get_width() != w or image.get_height() != h:
                image = image.scale_simple(
                    int(w), int(h), GdkPixbuf.InterpType.BILINEAR)
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, int(w), int(h))
            surface_cr = cairo.Context(surface)
            _set_source_pb(surface_cr, image, 0, 0)
            surface_cr.paint()
            surface.flush()
            _SETTINGS_GRADIENT_CACHE[key] = surface
        except Exception as exc:
            _log(f"Reference gradient load failed: {exc}")
            _SETTINGS_GRADIENT_CACHE[key] = None
    surface = _SETTINGS_GRADIENT_CACHE[key]
    if surface is not None:
        cr.set_source_surface(surface, 0, 0)
        cr.paint()
        return

    # Fall back to a vector gradient if the reference texture is unavailable.
    base = cairo.LinearGradient(0, 0, w, 0)
    base.add_color_stop_rgb(0.0, 0.25, 0.24, 0.25)
    base.add_color_stop_rgb(0.42, 0.12, 0.12, 0.15)
    base.add_color_stop_rgb(1.0, 0.035, 0.045, 0.07)
    cr.set_source(base)
    cr.rectangle(0, 0, w, h)
    cr.fill()

    lx, ly = w * 0.08, -h * 0.02
    glow = cairo.RadialGradient(lx, ly, 1, lx, ly, max(w, h) * 0.92)
    glow.add_color_stop_rgba(0.0, 0.94, 0.80, 0.74, 0.31)
    glow.add_color_stop_rgba(0.24, 0.78, 0.72, 0.70, 0.18)
    glow.add_color_stop_rgba(0.56, 0.53, 0.54, 0.58, 0.06)
    glow.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
    cr.set_source(glow)
    cr.rectangle(0, 0, w, h)
    cr.fill()

    lower_glow = cairo.RadialGradient(
        w * 0.02, h * 0.83, 1, w * 0.02, h * 0.83, max(w, h) * 0.48)
    lower_glow.add_color_stop_rgba(0.0, 0.66, 0.67, 0.69, 0.12)
    lower_glow.add_color_stop_rgba(1.0, 0.40, 0.42, 0.46, 0.0)
    cr.set_source(lower_glow)
    cr.rectangle(0, 0, w, h)
    cr.fill()

def _px(val, m=1.0):
    return int(val * m)


def _cubic_bezier_x(t, x1, x2):
    """Compute x coordinate of cubic-bezier curve at parameter t."""
    return 3 * (1.0 - t) ** 2 * t * x1 + 3 * (1.0 - t) * t ** 2 * x2 + t ** 3


def _cubic_bezier_y(x, x1=0.16, y1=1.0, x2=0.3, y2=1.0):
    """Invert cubic-bezier: given x (progress 0-1), find y (eased progress)."""
    lo, hi = 0.0, 1.0
    for _ in range(20):
        t = (lo + hi) / 2.0
        xt = _cubic_bezier_x(t, x1, x2)
        if xt < x:
            lo = t
        else:
            hi = t
    t = (lo + hi) / 2.0
    return 3 * (1.0 - t) ** 2 * t * y1 + 3 * (1.0 - t) * t ** 2 * y2 + t ** 3


def _font_px(base):
    """Font/pixel size scaled by user preference and reference resolution."""
    return int(base * _render_scale)

def sh(cmd):
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        _log(f"sh error: {e}")


_SCALE_FILE = os.path.expanduser("~/.config/console-de/scale")
# Selectable display scales: 100 %, 125 %, 133 %, 150 %, 166 %, 200 %.
_DISPLAY_SCALES = [1.0, 1.25, 1.33, 1.5, 1.66, 2.0]


def _ensure_natural_touchpad_scroll():
    """Make touchpads scroll inverted ("natural") inside launched apps.

    Scroll direction in apps is decided by the compositor, so this sets
    <naturalScroll>yes</naturalScroll> for touchpads in labwc's rc.xml and
    asks labwc to reload. A one-time backup of the original is kept.
    Returns False so it can be used as a one-shot GLib timeout.
    """
    path = os.path.expanduser("~/.config/labwc/rc.xml")
    try:
        if os.path.isfile(path):
            with open(path, "r") as handle:
                text = handle.read()
        else:
            text = ""
        original = text
        if not text.strip():
            text = '<?xml version="1.0"?>\n<labwc_config>\n</labwc_config>\n'

        block = re.search(
            r'(<device\s+category="touchpad"[^>]*>)(.*?)(</device>)',
            text, re.S)
        if block:
            inner = block.group(2)
            if re.search(r"<naturalScroll>", inner):
                inner = re.sub(r"<naturalScroll>.*?</naturalScroll>",
                               "<naturalScroll>yes</naturalScroll>", inner,
                               flags=re.S)
            else:
                inner = "\n      <naturalScroll>yes</naturalScroll>" + inner
            text = text[:block.start(2)] + inner + text[block.end(2):]
        else:
            device = ('    <device category="touchpad">\n'
                      '      <naturalScroll>yes</naturalScroll>\n'
                      '    </device>\n')
            if "</libinput>" in text:
                text = text.replace("</libinput>", device + "  </libinput>", 1)
            elif "</labwc_config>" in text:
                text = text.replace(
                    "</labwc_config>",
                    "  <libinput>\n" + device + "  </libinput>\n</labwc_config>", 1)
            else:
                _log("labwc rc.xml has no <labwc_config>; touchpad scroll unchanged")
                return False

        if text == original:
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if original.strip():
            backup = path + ".console-de.bak"
            if not os.path.exists(backup):
                with open(backup, "w") as handle:
                    handle.write(original)
        with open(path, "w") as handle:
            handle.write(text)
        _log("Enabled natural touchpad scrolling in labwc rc.xml")
        try:
            subprocess.Popen(["labwc", "--reconfigure"],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError as exc:
            _log(f"labwc --reconfigure failed: {exc}")
    except Exception as exc:
        _log(f"Could not set touchpad scroll direction: {exc}")
    return False


def _ensure_alt_tab_keybinds():
    """Bind Alt+Tab / Shift+Alt+Tab in labwc to the shell's app switcher.

    The keybinds call the running shell over D-Bus (gdbus) so each press is
    instant; without gdbus they start the shell's command-line handler. The
    original rc.xml is backed up once. Returns False for use as a GLib timeout.
    """
    from xml.sax.saxutils import escape
    path = os.path.expanduser("~/.config/labwc/rc.xml")
    mark = "console-de-switcher"
    try:
        if shutil.which("gdbus"):
            base = ("gdbus call --session --dest com.console.de "
                    "--object-path /com/console/de --method "
                    "org.freedesktop.Application.ActivateAction")
            nxt = f"{base} switcher-next '[]' '{{}}'"
            prv = f"{base} switcher-prev '[]' '{{}}'"
        else:
            script = os.path.abspath(__file__)
            nxt = f"{sys.executable} {script} --switcher"
            prv = f"{sys.executable} {script} --switcher-prev"
        block = (f"    <!-- {mark} -->\n"
                 f'    <keybind key="A-Tab"><action name="Execute">'
                 f"<command>{escape(nxt)}</command></action></keybind>\n"
                 f'    <keybind key="S-A-Tab"><action name="Execute">'
                 f"<command>{escape(prv)}</command></action></keybind>\n"
                 f"    <!-- /{mark} -->\n")
        original = ""
        if os.path.isfile(path):
            with open(path, "r") as handle:
                original = handle.read()
        text = original if original.strip() else (
            '<?xml version="1.0"?>\n<labwc_config>\n</labwc_config>\n')
        text = re.sub(rf"[ \t]*<!-- {mark} -->.*?<!-- /{mark} -->\n?", "",
                      text, flags=re.S)
        text = re.sub(r'[ \t]*<keybind\s+key="(?:S-)?A-Tab"[^>]*>.*?</keybind>\n?',
                      "", text, flags=re.S)
        if "</keyboard>" in text:
            text = re.sub(r"[ \t]*</keyboard>", lambda _m: block + "  </keyboard>",
                          text, count=1)
        elif "</labwc_config>" in text:
            text = text.replace(
                "</labwc_config>",
                "  <keyboard>\n    <default />\n" + block +
                "  </keyboard>\n</labwc_config>", 1)
        else:
            _log("labwc rc.xml has no <labwc_config>; Alt+Tab keybind not added")
            return False
        if text == original:
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if original.strip():
            backup = path + ".console-de-alttab.bak"
            if not os.path.exists(backup):
                with open(backup, "w") as handle:
                    handle.write(original)
        with open(path, "w") as handle:
            handle.write(text)
        _log("Added Alt+Tab switcher keybinds to labwc rc.xml")
        try:
            subprocess.Popen(["labwc", "--reconfigure"],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError as exc:
            _log(f"labwc --reconfigure failed: {exc}")
    except Exception as exc:
        _log(f"Could not add Alt+Tab keybinds: {exc}")
    return False


def _read_display_scale(default=2.0):
    """Current display scale as a float, clamped to the supported range."""
    try:
        with open(_SCALE_FILE) as scale_file:
            value = float(scale_file.read().strip())
        if value >= 1.0:
            return min(value, 2.0)  # an old 3x setting becomes 200%
    except Exception:
        pass
    return default


def _format_scale(value):
    """1.0 -> '1', 1.65 -> '1.65' (whole numbers stay plain integers)."""
    value = round(float(value), 2)
    return str(int(value)) if value == int(value) else f"{value:g}"


def _format_scale_percent(value):
    """1.0 -> '100 %', 1.66 -> '166 %' (display only; the file stays decimal)."""
    return f"{int(round(float(value) * 100))} %"


def _nearest_scale_index(value):
    return min(range(len(_DISPLAY_SCALES)),
               key=lambda i: abs(_DISPLAY_SCALES[i] - value))


def _gpu_offload_env():
    """Env vars to force dGPU offload for launched games."""
    import os as _os
    env = dict(_os.environ)
    # Launched apps use the same scale as the labwc output. The shell itself
    # stays at GDK_SCALE=1 because it scales its UI manually.
    # GDK_SCALE only accepts integers: round a fractional scale up so GTK
    # renders sharp buffers and the compositor scales them down to the
    # fractional output scale. Qt accepts the exact fractional factor.
    scale = _read_display_scale(2.0)
    env["GDK_SCALE"] = str(max(1, math.ceil(scale - 1e-6)))
    env["GDK_DPI_SCALE"] = "1"
    env["QT_SCALE_FACTOR"] = _format_scale(scale)
    gpu = "nvidia"
    try:
        gpu = open(_os.path.expanduser("~/.config/console-de/gpu")).read().strip()
    except Exception:
        pass
    if gpu == "nvidia":
        env["__NV_PRIME_RENDER_OFFLOAD"] = "1"
        env["__GLX_VENDOR_LIBRARY_NAME"] = "nvidia"
    elif gpu == "amd":
        env["DRI_PRIME"] = "1"
    # gpu == "off": no overrides
    return env

def take_screenshot():
    """Save screenshot to ~/Pictures/Screenshots/ using Console DE's built-in tool."""
    import shutil as _shutil
    outdir = os.path.expanduser("~/Pictures/Screenshots")
    os.makedirs(outdir, exist_ok=True)
    filename = os.path.join(outdir, f"screenshot-{time.strftime('%Y-%m-%d-%H%M%S')}.png")

    # 1. Console DE's built-in screenshot script (grim — installed by install.sh)
    script = _shutil.which("console-de-screenshot")
    if script:
        try:
            result = subprocess.run(
                [script], capture_output=True, text=True, timeout=8)
            out = result.stdout.strip().splitlines()
            saved = out[-1] if out else ""
            if saved and os.path.exists(saved):
                _log(f"screenshot saved: {saved}")
                return saved
            _log(f"console-de-screenshot failed: {result.stderr[:150]}")
        except Exception as e:
            _log(f"console-de-screenshot error: {e}")

    # 2. grim directly (same tool the script uses)
    grim = _shutil.which("grim")
    if grim:
        try:
            subprocess.run([grim, filename], timeout=8, check=True)
            if os.path.exists(filename):
                _log(f"screenshot saved (grim): {filename}")
                return filename
        except Exception as e:
            _log(f"grim failed: {e}")

    _log("no screenshot tool available (grim missing — run install.sh)")
    return None

_LIB_CACHE = [0.0, []]


def _steam_library_paths():
    """Steam library folders, re-scanned at most every 10 s (art lookups call this a lot)."""
    now = time.monotonic()
    if now - _LIB_CACHE[0] > 10.0 or not _LIB_CACHE[1]:
        _LIB_CACHE[:] = [now, _scan_steam_library_paths()]
    return _LIB_CACHE[1]


def _scan_steam_library_paths():
    """Discover all Steam library folders (including external drives)."""
    paths = set()
    data_home = os.environ.get(
        "XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    candidates = [
        os.environ.get("STEAM_COMPAT_CLIENT_INSTALL_PATH", ""),
        os.path.expanduser("~/.steam/root"),
        os.path.expanduser("~/.steam/steam"),
        os.path.join(data_home, "Steam"),
        os.path.expanduser(
            "~/.var/app/com.valvesoftware.Steam/.local/share/Steam"),
        os.path.expanduser(
            "~/.var/app/com.valvesoftware.Steam/data/Steam"),
        "/usr/share/steam",
        "/usr/share/Steam",
        "/opt/steam",
    ]
    for base in candidates:
        if not base or not os.path.isdir(base):
            continue
        base = os.path.realpath(os.path.expanduser(base))
        vdf = os.path.join(base, "steamapps", "libraryfolders.vdf")
        if os.path.exists(vdf):
            try:
                with open(vdf, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()
                for m in re.finditer(r'"path"\s+"([^"]+)"', content):
                    p = m.group(1).replace('\\\\', '/')
                    if os.path.exists(p):
                        paths.add(os.path.realpath(p))
            except Exception:
                pass
        # Default steamapps
        sa = os.path.join(base, "steamapps")
        if os.path.exists(sa):
            paths.add(base)
    return sorted(paths)


_ART_SUFFIXES = {
    'tile': ("library_capsule.jpg", "library_hero.jpg",
             "library_600x900.jpg", "header.jpg"),
    'title': ("logo.png", "library_capsule.jpg", "library_hero.jpg"),
    'bg': ("library_hero.jpg", "library_600x900.jpg",
           "header.jpg", "library_capsule.jpg"),
}
_ART_CACHE = {}


def _art_candidates(appid, prefer, deep=False):
    """Yield art paths for an appid, ordered by preference.

    prefer: 'tile' (capsule first), 'title' (logo.png first), 'bg' (hero first).
    deep=True adds the slow recursive glob fallback.
    """
    suffixes = _ART_SUFFIXES[prefer]
    for lib in _steam_library_paths():
        bases = [os.path.join(lib, "appcache", "librarycache"),
                 os.path.join(lib, "steamapps", "appcache", "librarycache")]
        for base in bases:
            appdir = os.path.join(base, str(appid))
            if os.path.isdir(appdir):
                dirs = [appdir]
                try:  # hash-named subdirs
                    dirs += [d for d in (os.path.join(appdir, e)
                                         for e in os.listdir(appdir))
                             if os.path.isdir(d)]
                except OSError:
                    pass
                for d in dirs:
                    for suffix in suffixes:
                        path = os.path.join(d, suffix)
                        if os.path.exists(path):
                            yield path
            for suffix in suffixes:  # flat layout
                path = os.path.join(base, f"{appid}_{suffix}")
                if os.path.exists(path):
                    yield path
        if deep:
            for base in bases:
                if os.path.exists(base):
                    for path in glob.glob(os.path.join(
                            base, "**", f"*{appid}*"), recursive=True):
                        if path.lower().endswith((".jpg", ".jpeg", ".png")):
                            yield path


def _find_art(appid, prefer, must_contain=None, only=False):
    """Best art path for an appid (cached); the slow glob runs only as a last resort."""
    if not appid:
        return None
    key = (str(appid), prefer, must_contain, only)
    if key in _ART_CACHE and (_ART_CACHE[key] is None or
                              os.path.exists(_ART_CACHE[key])):
        return _ART_CACHE[key]
    result = None
    for deep in (False, True):
        first = None
        for path in _art_candidates(appid, prefer, deep):
            if must_contain is None:
                result = path
                break
            if must_contain in path.lower() and (
                    not only or path.lower().endswith(must_contain)):
                result = path
                break
            first = first or path
        else:
            result = None if only else first
        if result:
            break
    if result:  # only cache hits so newly downloaded art is still found
        _ART_CACHE[key] = result
    return result


def _find_tile_art(appid):
    """Square box/capsule art for game tiles."""
    return _find_art(appid, 'tile', 'capsule')


def _find_title_art(appid):
    """Stylized title logo (logo.png ONLY); never falls back to tile art."""
    return _find_art(appid, 'title', 'logo.png', only=True)


def _find_bg_art(appid):
    """Wide key art for full-bleed background. Prefers hero art."""
    return _find_art(appid, 'bg', 'hero')


def _bg_art_for(game):
    """Find the best wide key art for a full-bleed background."""
    if not game.get('steam'):
        return None
    appid = game.get('appid')
    return _find_bg_art(appid)


def _cover_pixbuf(path, sw, sh):
    """Load image scaled to COVER the screen (crop, no letterbox)."""
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file(path)
    except Exception:
        return None
    pw, ph = pb.get_width(), pb.get_height()
    if pw <= 0 or ph <= 0:
        return None
    scale = max(sw / pw, sh / ph)
    # ceil (not int) so the scaled image is never 1px smaller than the screen;
    # a 1px shortfall made the result fail the exact-size check in
    # _compose_background and fall back to a plain dark fill.
    nw, nh = max(sw, math.ceil(pw * scale)), max(sh, math.ceil(ph * scale))
    pb = pb.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
    if nw > sw or nh > sh:
        x = max(0, (nw - sw) // 2)
        y = max(0, (nh - sh) // 2)
        pb = pb.new_subpixbuf(x, y, min(sw, nw), min(sh, nh)).copy()
    return pb


class GameTile(Gtk.DrawingArea):
    """Single PS5-style game tile: art clipped to a rounded squircle."""

    def __init__(self, game, tile_w, tile_h, selected=False, shell=None,
                 ring=True, pad=0):
        super().__init__()
        self.ring = ring
        self.pad = pad
        self.set_size_request(tile_w + 2 * pad, tile_h + 2 * pad)
        self.game = game
        self.selected = selected
        self.tile_w = tile_w
        self.tile_h = tile_h
        self.pb = None
        self.shell = shell
        self.connect("draw", self._on_draw)
        self._load_art()

    def _load_art(self):
        art = self._get_game_art()
        if art:
            _log(f"Tile art found: {art}")
            try:
                if self.game.get('library'):
                    # Store original unscaled pixbuf; scale dynamically at draw
                    # time based on selection state.
                    source = GdkPixbuf.Pixbuf.new_from_file(art)
                    self.pb = source
                else:
                    self.pb = _cover_pixbuf(art, self.tile_w, self.tile_h)
                    if self.pb:
                        _log(f"Tile art pixbuf created: {self.pb.get_width()}x{self.pb.get_height()}")
                    else:
                        _log("Tile art pixbuf is None")
            except Exception as e:
                _log(f"Tile art load failed: {e}")
        else:
            _log(f"No tile art for {self.game.get('name')}")

    def _get_game_art(self):
        if self.game.get('library'):
            lib_icon = os.path.expanduser(
                "~/.config/console-de/icons/game-library.png")
            if os.path.isfile(lib_icon):
                return lib_icon
            return None
        if not self.game.get('steam'):
            return None
        appid = self.game.get('appid')
        if not appid:
            return None
        return _find_tile_art(appid)

    def _on_draw(self, widget, cr):
        # Isolate the art's clip/translate so the orbit border (drawn by a
        # later draw handler on the same context) isn't clipped or shifted.
        cr.save()
        try:
            cr.translate(self.pad, self.pad)
            return self._draw_tile(widget, cr)
        finally:
            cr.restore()

    def _draw_tile(self, widget, cr):
        w = self.tile_w
        h = self.tile_h
        radius = _font_px(14)  # match CSS border-radius (decreased)

        # Draw dark rounded background (slightly translucent for library tile)
        if self.game.get('library'):
            cr.set_source_rgba(0.11, 0.13, 0.16, 0.85)
        else:
            cr.set_source_rgba(0.11, 0.13, 0.16, 1.0)
        cr.new_sub_path()
        cr.arc(radius, radius, radius, math.pi, 3 * math.pi / 2)
        cr.arc(w - radius, radius, radius, 3 * math.pi / 2, 2 * math.pi)
        cr.arc(w - radius, h - radius, radius, 0, math.pi / 2)
        cr.arc(radius, h - radius, radius, math.pi / 2, math.pi)
        cr.close_path()
        cr.fill()

        # Clip to the rounded rectangle so art respects corners
        cr.new_sub_path()
        cr.arc(radius, radius, radius, math.pi, 3 * math.pi / 2)
        cr.arc(w - radius, radius, radius, 3 * math.pi / 2, 2 * math.pi)
        cr.arc(w - radius, h - radius, radius, 0, math.pi / 2)
        cr.arc(radius, h - radius, radius, math.pi / 2, math.pi)
        cr.close_path()
        cr.clip()

        # Draw art filling the tile (Game Library icons scale dynamically;
        # overflow is clipped by the rounded-rect mask)
        if self.pb:
            cr.save()
            if self.game.get('library'):
                # 1.29x when not selected, 1.76x when selected
                icon_scale = 1.29 if not self.selected else 1.76
                cr.translate(w * 0.5, h * 0.5)
                cr.scale((w / self.pb.get_width()) * icon_scale,
                         (h / self.pb.get_height()) * icon_scale)
                cr.translate(-self.pb.get_width() * 0.5,
                             -self.pb.get_height() * 0.5)
            else:
                _set_source_pb(cr, self.pb, 0, 0)
                cr.paint()
                cr.restore()
                return
            _set_source_pb(cr, self.pb, 0, 0)
            cr.paint()
            cr.restore()
        else:
            # Fallback: game name text
            cr.set_source_rgba(1, 1, 1, 1)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL,
                                cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(_font_px(14))
            text = self.game['name'][:12]
            xb, yb, w_txt, h_txt, _, _ = cr.text_extents(text)
            cr.move_to((w - w_txt) / 2 - xb, (h - h_txt) / 2 - yb)
            cr.show_text(text)

        # White ring border when selected (skipped where the shell paints
        # the animated orbit border instead, e.g. the All Games grid)
        if self.selected and self.ring:
            cr.set_source_rgba(1.0, 1.0, 1.0, 1.0)
            cr.set_line_width(_font_px(3))
            cr.new_sub_path()
            cr.arc(radius, radius, radius - _font_px(1),
                   math.pi, 3 * math.pi / 2)
            cr.arc(w - radius, radius, radius - _font_px(1),
                   3 * math.pi / 2, 2 * math.pi)
            cr.arc(w - radius, h - radius, radius - _font_px(1),
                   0, math.pi / 2)
            cr.arc(radius, h - radius, radius - _font_px(1),
                   math.pi / 2, math.pi)
            cr.close_path()
            cr.stroke()

        return False




def list_steam_games():
    games = []
    seen_appids = set()
    steam_paths = [os.path.join(lib, "steamapps")
                   for lib in _steam_library_paths()]
    skip_names = {'Proton', 'Steamworks Common Redist', 'Steam Linux Runtime',
                  'Steam Linux Runtime - Soldier', 'Steam Linux Runtime - Sniper',
                  'Proton Hotfix', 'Proton Experimental', 'SteamVR'}
    for steamapps in steam_paths:
        if not os.path.exists(steamapps):
            continue
        for manifest_path in glob.glob(os.path.join(steamapps, "appmanifest_*.acf")):
            try:
                with open(manifest_path, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()
                appid_match = re.search(r'"appid"\s+"(\d+)"', content)
                name_match = re.search(r'"name"\s+"([^"]+)"', content)
                if appid_match and name_match:
                    appid = appid_match.group(1)
                    name = name_match.group(1)
                    if appid in seen_appids:
                        continue
                    if any(name.startswith(s) for s in skip_names):
                        continue
                    seen_appids.add(appid)
                    games.append({'name': name, 'appid': appid, 'steam': True})
            except Exception:
                pass
    _log(f"Found {len(games)} Steam games")
    return games

def desktop_apps():
    """Return visible launchable desktop apps, honoring XDG precedence."""
    data_home = os.path.expanduser(os.environ.get(
        "XDG_DATA_HOME", os.path.join(HOME, ".local", "share")))
    data_dirs = [data_home, os.path.join(data_home, "flatpak", "exports", "share")]
    data_dirs.extend(os.path.expanduser(path) for path in
                     os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")
                     if path)
    data_dirs.extend(("/var/lib/flatpak/exports/share", "/var/lib/snapd/desktop"))
    locale = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG", "")
    locale = locale.split(".", 1)[0].split("@", 1)[0]
    locale_keys = []
    if locale:
        locale_keys.append(f"Name[{locale}]")
        if "_" in locale:
            locale_keys.append(f"Name[{locale.split('_', 1)[0]}]")

    # Desktop file IDs are relative paths with '/' replaced by '-'. The first
    # matching entry wins, including Hidden entries that mask system entries.
    by_id = {}
    for data_dir in filter(None, data_dirs):
        applications_dir = os.path.join(os.path.expanduser(data_dir), "applications")
        if not os.path.isdir(applications_dir):
            continue
        for root, _dirs, filenames in os.walk(applications_dir):
            for filename in filenames:
                if filename.startswith(".") or not filename.endswith(".desktop"):
                    continue
                path = os.path.join(root, filename)
                desktop_id = os.path.relpath(path, applications_dir).replace(os.sep, "-")
                by_id.setdefault(desktop_id, path)

    apps = []
    for desktop_id, path in by_id.items():
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = str
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as desktop_file:
                parser.read_file(desktop_file)
            entry = parser["Desktop Entry"]
            if entry.get("Type", "Application") != "Application":
                continue
            if entry.getboolean("Hidden", fallback=False) or entry.getboolean("NoDisplay", fallback=False):
                continue
            name = next((entry[key].strip() for key in locale_keys
                         if entry.get(key, "").strip()), entry.get("Name", "").strip())
            command = entry.get("Exec", "").strip()
            if not name or not command:
                continue
            try_exec = entry.get("TryExec", "").strip()
            if try_exec:
                available = (os.access(try_exec, os.X_OK) if os.path.isabs(try_exec)
                             else shutil.which(try_exec) is not None)
                if not available:
                    continue
            command = re.sub(r"%[fFuUdDnNickvm]", "", command).strip()
            if not command:
                continue
            icon = entry.get("Icon", "").strip() or None
            apps.append({"name": name, "exec": command, "icon": icon,
                         "desktop_id": desktop_id, "desktop_file": path})
        except (OSError, KeyError, configparser.Error, ValueError):
            continue
    apps.sort(key=lambda app: (app["name"].casefold(), app["desktop_id"].casefold()))
    _log(f"Found {len(apps)} visible launchable desktop apps across "
         f"{len(by_id)} desktop entries")
    return apps


# ---- Performance helpers: cached pixbuf->cairo surfaces, stale-while-revalidate ----

import collections

_PB_LOCK = threading.Lock()
_PB_SURFACES = collections.OrderedDict()
_PB_SCALED = collections.OrderedDict()
_PB_LIMIT = 192


def _pb_surface(pb):
    """Convert a pixbuf to a cairo surface once; Gdk redoes it on every paint."""
    key = id(pb)
    with _PB_LOCK:
        hit = _PB_SURFACES.get(key)
        if hit is not None and hit[0] is pb:
            _PB_SURFACES.move_to_end(key)
            return hit[1]
    surface = cairo.ImageSurface(
        cairo.FORMAT_ARGB32, pb.get_width(), pb.get_height())
    ctx = cairo.Context(surface)
    Gdk.cairo_set_source_pixbuf(ctx, pb, 0, 0)
    ctx.paint()
    surface.flush()
    with _PB_LOCK:
        _PB_SURFACES[key] = (pb, surface)
        while len(_PB_SURFACES) > _PB_LIMIT:
            _PB_SURFACES.popitem(last=False)
    return surface


def _set_source_pb(cr, pb, x=0, y=0):
    try:
        cr.set_source_surface(_pb_surface(pb), x, y)
    except Exception:
        Gdk.cairo_set_source_pixbuf(cr, pb, x, y)


def _scaled_pb(pb, width, height):
    """scale_simple with a cache, so draw handlers never rescale per frame."""
    width, height = int(width), int(height)
    if pb.get_width() == width and pb.get_height() == height:
        return pb
    key = (id(pb), width, height)
    with _PB_LOCK:
        hit = _PB_SCALED.get(key)
        if hit is not None and hit[0] is pb:
            _PB_SCALED.move_to_end(key)
            return hit[1]
    scaled = pb.scale_simple(width, height, GdkPixbuf.InterpType.BILINEAR)
    with _PB_LOCK:
        _PB_SCALED[key] = (pb, scaled)
        while len(_PB_SCALED) > 48:
            _PB_SCALED.popitem(last=False)
    return scaled


_VIGNETTE_CACHE = {}


def _vignette_surface(width, height):
    key = (width, height)
    surface = _VIGNETTE_CACHE.get(key)
    if surface is None:
        _VIGNETTE_CACHE.clear()
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        ctx = cairo.Context(surface)
        gradient = cairo.RadialGradient(
            width * 0.5, height * 0.5, min(width, height) * 0.12,
            width * 0.5, height * 0.5, math.hypot(width * 0.5, height * 0.5))
        gradient.add_color_stop_rgba(0.0, 0.0, 0.0, 0.0, 0.0)
        gradient.add_color_stop_rgba(0.55, 0.0, 0.0, 0.0, 0.08)
        gradient.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.55)
        ctx.set_source(gradient)
        ctx.paint()
        surface.flush()
        _VIGNETTE_CACHE[key] = surface
    return surface


_SWR = {}
_SWR_LOCK = threading.Lock()


def _swr(key, ttl, fn):
    """Stale-while-revalidate: answer instantly from cache, refresh off-thread.

    The first call computes synchronously; later calls never block the UI
    thread, and a stale value is refreshed in the background.
    """
    now = time.monotonic()
    with _SWR_LOCK:
        entry = _SWR.get(key)
    if entry is None:
        value = fn()
        with _SWR_LOCK:
            _SWR[key] = [time.monotonic(), value, False]
        return value
    stamp, value, busy = entry
    if now - stamp > ttl and not busy:
        entry[2] = True

        def refresh():
            try:
                fresh = fn()
                entry[1] = fresh
            except Exception:
                pass
            entry[0] = time.monotonic()
            entry[2] = False
        threading.Thread(target=refresh, name="swr", daemon=True).start()
    return entry[1]


class _PerfMonitor:
    """Opt-in frame-time overlay (CONSOLE_DE_PERF=1 or ~/.config/console-de/perf)."""

    @staticmethod
    def enabled():
        return bool(os.environ.get("CONSOLE_DE_PERF")) or os.path.exists(
            os.path.expanduser("~/.config/console-de/perf"))

    def __init__(self, window, overlay):
        self.deltas = []
        self.last_frame = None
        self.stalls = 0
        self.worst_stall = 0.0
        self.label = Gtk.Label()
        self.label.set_halign(Gtk.Align.END)
        self.label.set_valign(Gtk.Align.START)
        self.label.set_margin_top(8)
        self.label.set_margin_end(12)
        self.label.override_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.6, 1.0, 0.7, 1))
        self.label.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0, 0, 0, 0.6))
        overlay.add_overlay(self.label)
        try:
            overlay.set_overlay_pass_through(self.label, True)
        except Exception:
            pass
        window.add_tick_callback(self._tick)
        self._wd_last = time.monotonic()
        GLib.timeout_add(50, self._watchdog)
        GLib.timeout_add(500, self._report)

    def _tick(self, _widget, clock):
        now = clock.get_frame_time() / 1e6
        if self.last_frame is not None:
            delta = now - self.last_frame
            if delta < 0.25:          # larger gaps are idle, not jank
                self.deltas.append(delta)
        self.last_frame = now
        return True

    def _watchdog(self):
        now = time.monotonic()
        late = now - self._wd_last - 0.05
        self._wd_last = now
        if late > 0.03:
            self.stalls += 1
            self.worst_stall = max(self.worst_stall, late)
            _log(f"PERF: UI thread stalled {late * 1000:.0f} ms")
        return True

    def _report(self):
        deltas, self.deltas = self.deltas, []
        if deltas:
            ordered = sorted(deltas)
            median = ordered[len(ordered) // 2]
            jank = sum(1 for d in deltas if d > median * 1.5 + 0.002)
            text = (f"{len(deltas) * 2} fps  avg {sum(deltas) / len(deltas) * 1000:.1f} ms"
                    f"  worst {ordered[-1] * 1000:.0f} ms  jank {jank}"
                    f"  stalls {self.stalls}")
            if jank:
                _log(f"PERF: {jank} janky frames, worst {ordered[-1] * 1000:.0f} ms")
        else:
            text = f"idle  stalls {self.stalls}"
        self.label.set_text(text)
        return True


class _WaylandToplevels:
    """Tiny wlr-foreign-toplevel-management client over the Wayland socket.

    Lists the compositor's windows and can minimize / restore / activate one,
    with no external tool. One short-lived connection per use.
    """

    OP_SET_MINIMIZED = 2
    OP_UNSET_MINIMIZED = 3
    OP_ACTIVATE = 4

    def __init__(self):
        self.sock = None
        self.buf = b""
        self.next_id = 3     # id 2 is the registry
        self.globals = {}
        self.toplevels = {}
        self.done = set()
        self.mgr_id = None
        self.seat_id = None

    # -- wire helpers --
    @staticmethod
    def _str(value):
        raw = value.encode() + b"\0"
        return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)

    def _alloc(self):
        new = self.next_id
        self.next_id += 1
        return new

    def _send(self, obj, opcode, payload=b""):
        self.sock.sendall(struct.pack(
            "<II", obj, ((8 + len(payload)) << 16) | opcode) + payload)

    @staticmethod
    def _read_str(body, off):
        length = struct.unpack_from("<I", body, off)[0]
        text = body[off + 4:off + 4 + max(0, length - 1)].decode("utf-8", "replace")
        return text, off + 4 + ((length + 3) & ~3)

    def _dispatch(self, obj, opcode, body):
        if obj == 1:
            if opcode == 0:
                raise RuntimeError("Wayland protocol error")
            return
        if obj == 2 and opcode == 0:                       # registry.global
            name = struct.unpack_from("<I", body, 0)[0]
            iface, off = self._read_str(body, 4)
            version = struct.unpack_from("<I", body, off)[0]
            self.globals.setdefault(iface, (name, version))
        elif obj == self.mgr_id and opcode == 0:           # manager.toplevel
            handle = struct.unpack_from("<I", body, 0)[0]
            self.toplevels[handle] = {"id": handle, "title": "", "app_id": "",
                                      "state": set()}
        elif obj in self.toplevels:
            entry = self.toplevels[obj]
            if opcode == 0:
                entry["title"], _ = self._read_str(body, 0)
            elif opcode == 1:
                entry["app_id"], _ = self._read_str(body, 0)
            elif opcode == 4:
                length = struct.unpack_from("<I", body, 0)[0]
                entry["state"] = {struct.unpack_from("<I", body, 4 + i)[0]
                                  for i in range(0, length, 4)}
            elif opcode == 6:
                del self.toplevels[obj]
        elif opcode == 0 and len(body) == 4 and obj in self._callbacks:
            self.done.add(obj)

    _callbacks = ()

    def _pump(self, wait_for):
        while wait_for not in self.done:
            while len(self.buf) >= 8:
                obj, word = struct.unpack_from("<II", self.buf, 0)
                size = word >> 16
                if size < 8 or len(self.buf) < size:
                    break
                body = self.buf[8:size]
                self.buf = self.buf[size:]
                self._dispatch(obj, word & 0xFFFF, body)
                if wait_for in self.done:
                    return
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("Wayland connection closed")
            self.buf += chunk

    def roundtrip(self):
        callback = self._alloc()
        self._callbacks = set(self._callbacks) | {callback}
        self._send(1, 0, struct.pack("<I", callback))
        self._pump(callback)

    # -- public --
    def open(self):
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        display = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        path = display if os.path.isabs(display) else os.path.join(runtime, display)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2.0)
        self.sock.connect(path)
        self._send(1, 1, struct.pack("<I", 2))             # get_registry -> id 2
        self.roundtrip()
        for iface, version in (("zwlr_foreign_toplevel_manager_v1", 3),
                               ("wl_seat", 1)):
            if iface not in self.globals:
                if iface == "wl_seat":
                    continue
                raise RuntimeError(f"compositor lacks {iface}")
            name, offered = self.globals[iface]
            version = min(version, offered)
            new = self._alloc()
            self._send(2, 0, struct.pack("<I", name) + self._str(iface) +
                       struct.pack("<II", version, new))
            if iface == "wl_seat":
                self.seat_id = new
            else:
                self.mgr_id = new
        self.roundtrip()
        self.roundtrip()           # every toplevel's initial state has arrived

    def request(self, handle, opcode, *args):
        self._send(handle, opcode, b"".join(struct.pack("<I", a) for a in args))

    def close(self):
        try:
            if self.sock is not None:
                self.sock.close()
        except OSError:
            pass


class ShellWindow(Gtk.ApplicationWindow):
    TABS = ["Games", "Apps"]
    # Page id behind each header tab: Games, Apps carousel (4). The All Apps
    # grid (1) is hidden and reached through the Apps Library tile.
    HEADER_TAB_IDS = (0, 4)
    CAROUSEL_GAME_LIMIT = 7  # game tiles; Game Library is always the 8th, last

    def __init__(self, app):
        super().__init__(application=app, title="Console DE")
        screen = Gdk.Screen.get_default()
        self._primary_monitor_idx = 0
        self._primary_monitor = None
        if screen:
            try:
                self._primary_monitor_idx = screen.get_primary_monitor()
            except Exception:
                pass
            if self._primary_monitor_idx < 0:
                self._primary_monitor_idx = 0
            try:
                display = Gdk.Display.get_default()
                if display:
                    self._primary_monitor = display.get_monitor(
                        self._primary_monitor_idx)
            except Exception:
                pass
        self._shell_layer_shell = _layer_shell_available()
        if self._shell_layer_shell:
            # Keep the DE on a compositor-managed layer so Control Center's
            # Home action can raise it above fullscreen apps on Wayland.
            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_namespace(self, "console-de-shell")
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.TOP)
            if self._primary_monitor is not None:
                try:
                    GtkLayerShell.set_monitor(self, self._primary_monitor)
                    _log(f"Shell assigned to primary monitor {self._primary_monitor_idx}")
                except Exception as exc:
                    _log(f"Could not assign primary monitor to shell layer: {exc}")
            GtkLayerShell.set_keyboard_mode(
                self, GtkLayerShell.KeyboardMode.ON_DEMAND)
            GtkLayerShell.set_exclusive_zone(self, -1)
            for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                         GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
                GtkLayerShell.set_anchor(self, edge, True)
        elif (HAVE_LAYER_SHELL and
              os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"):
            _log("Compositor has no Layer Shell protocol; using standard GTK windows")
        # Keep the DE above startup applications such as Steam. Steam may show
        # a first-run/update window even when launched with -silent.
        self.set_keep_above(True)
        self.set_default_size(1280, 720)
        self.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.05, 0.07, 0.10, 1.0))

        self._m = float(_scale)
        self._launch_cover = None
        self._launch_cover_da = None
        self._launch_cover_art_pb = None
        self._launch_cover_clip_width = 0
        self._launch_cover_anim_id = None
        self._launch_show_time = None
        self._launch_pre_procs = set()
        self._focus_out_time = None
        self._game_handoff_confirmed = False
        self._game_session_active = False
        self._game_handoff_time = None
        self._game_missing_since = None
        self._launch_game_seen_at = None
        self._game_check_timer_id = None

        # Get actual screen dimensions for responsive sizing
        if screen:
            try:
                geometry = screen.get_monitor_geometry(self._primary_monitor_idx)
                self._sw, self._sh = geometry.width, geometry.height
            except Exception:
                self._sw = screen.get_width()
                self._sh = screen.get_height()
        else:
            self._sw, self._sh = 1920, 1080
        if not self._shell_layer_shell:
            if screen and hasattr(self, "fullscreen_on_monitor"):
                self.fullscreen_on_monitor(screen, self._primary_monitor_idx)
            else:
                self.fullscreen()
        resolution_factor = min(
            self._sw / _REFERENCE_WIDTH,
            self._sh / _REFERENCE_HEIGHT)
        self._m = float(_scale) * resolution_factor
        global _render_scale
        _render_scale = self._m
        _log(f"Screen: {self._sw}×{self._sh}, user_scale={_scale}x, "
             f"reference_factor={resolution_factor:.3f}, "
             f"effective_ui_scale={self._m:.3f}x")

        # RGBA visual so overlays can be semi-transparent
        visual = screen.get_rgba_visual()
        if visual:
            self.set_visual(visual)

        # Apply scaled CSS fonts
        self._apply_css()

        self.games = list_steam_games()
        # Add Game Library tile to the end of the carousel
        self.all_games = list_steam_games()
        self.all_games_sel = 0
        self.games.append({
            "name": "Game Library",
            "appid": None,
            "steam": False,
            "library": True,
        })
        self.apps = desktop_apps()
        self.tab = 0
        self.tab_focus_idx = 0
        self.tab_bar_focused = False
        self._orbit_started_at = time.monotonic()
        self._orbit_timer_id = None
        self._orbit_frame_time = 0.0
        self.gsel = 0
        self.asel = 0
        # Recently-launched item promoted to front a few seconds after launch
        self._promote_appid = None
        self._promote_name = None
        self._promote_app = None
        self._promote_timer_id = None
        # Steam client management (kept warm for fast game launches)
        # Remember game order across restarts (promoted games stay at front)
        self._load_game_order()
        self.games = self._trim_games_list(self.games)
        self.settings_sel = 0
        self._update_check_status = "Press A to check"
        self._update_check_running = False
        self._installed_commit = self._read_installed_commit()
        # Cairo carousel state (PS5 tile belt model)
        self._car_tile = self._sw_pct(8)         # base tile size
        self._car_gap = self._sw_pct(1.5)        # gap between tiles
        self._car_sel_size = int(self._car_tile * 1.28)  # selected size
        # At rest, tile 0 starts where tile 1 used to appear in the original
        # layout: one selected-tile width plus a gap after the normal left inset.
        # This gives the belt room to slide left as the user browses forward.
        self._car_left_inset = self._sw_pct(2)
        self._car_first = self._car_left_inset + self._car_sel_size + self._car_gap
        self._car_stride = self._car_tile + self._car_gap
        # The ring's outer edge sits (offset + half the stroke) outside the tile. The selected
        # tile is pushed down by exactly that much so the ring's top lines up with the others.
        self._car_ring_off = self._sw_pct(0.3)
        self._car_ring_w = max(1, self._sw_pct(0.2))
        self._car_ring_margin = self._car_ring_off + self._car_ring_w / 2.0
        self._carousel_pixbufs = {}
        self._car_sel_from = 0       # selected index at anim start
        self._car_offset_from = 0.0  # belt offset (px) at anim start
        self._car_offset_to = 0.0    # belt offset (px) at anim end
        self._car_progress = 0.0     # eased 0..1 progress of the running animation
        self._car_animating = False
        self._car_id = None
        self._car_anim_id = None     # tick-callback id while animating
        self._car_offset_current = 0.0
        self._car_g_from = []        # per-tile 'selected growth' (0..1) when the animation began
        self._init_home_apps()       # Apps tab carousel state
        self._startup_hidden = False
        self._carousel_intro_started = False
        self._carousel_intro_active = False
        self._carousel_intro_elapsed = 0.0
        self._carousel_intro_id = None
        self._carousel_intro_duration = 1.7
        self._topbar_fade_active = False
        self._topbar_fade_start = None
        self._topbar_fade_duration = 0.65
        self._status_notices_started = False
        self._status_notice_fade_id = None
        self._status_notice_dismiss_id = None
        self._status_notice_fade_start = None
        self._status_notice_fade_from = 0.0
        self._status_notice_fade_to = 0.0
        self._status_notice_fade_duration = 0.45
        self._controller_battery_percent = None
        self._microphone_enabled = False
        self._microphone_state_initialized = False
        self._microphone_poll_active = False
        self._microphone_monitor_id = None
        self._settings_stats_timer_id = None
        self._settings_stats_last_cpu = time.process_time()
        self._settings_stats_last_wall = time.monotonic()
        self._settings_stats_cpu_percent = 0.0
        self._settings_stats_rss_mb = None
        self._settings_system_cpu_baseline = None
        self._settings_system_cpu_percent = None
        self._settings_system_memory = None
        self._process_log_path = None
        self._process_log_timer_id = None
        self.control_center_open = False
        self.control_center_selected = 10
        self.control_center_items = []
        self.control_center_icon_pixbufs = []
        self._cc_icon_frames = []
        self.control_center_power_open = False
        self.control_center_power_choice_idx = 0
        self.control_center_power_buttons = []
        self._cursor_hide_timer = None
        self._pointer_cursor_visible = False
        self._info_fade_delay = 0.5
        self._info_fade_start = None
        self._info_fade_duration = 1.5
        self._info_fade_delay_id = None
        self._info_fade_id = None

        # Play button focus state (D-pad navigable)
        self.play_btn_focused = False
        # More button focus state (D-pad navigable, right of Play button)
        self.more_btn_focused = False

        # Gamepad state
        self._pad_dev = None
        self._pad_src = None
        self._gamepad_scan_in_progress = False
        self._steam_game_scan_in_progress = False
        self._pad_devices = []
        self._pad_watch_ids = []
        self._capture_devices = []
        self._capture_watch_ids = []
        self._capture_device_codes = {}
        self._share_press_started = None
        self._raw_hid_capture_active = False
        self._raw_hid_capture_stop = threading.Event()
        self._raw_hid_capture_button_down = False
        self._gamepad_passthrough_active = False
        self._bridge_launch_id = None   # launch id of an app driven by the controller->keyboard bridge
        self._bridge_kbd = None
        self._bridge_down = {}          # input source -> key currently held for it
        self._game_input_probe_remaining = 0
        self._guide_control_center_pending = False
        self._raw_hid_capture_stop.set()
        self._raw_hid_capture_active = False
        self._raw_hid_capture_button_down = False
        # Single source of truth for controller routing. The visually active
        # top layer owns navigation; the game owns input only while it is the
        # visible layer and Control Center is closed.
        self._controller_owner = "de"
        self._gamepad_regrab_timer = None
        self._home_foreground_timer = None
        self._background_suspend_timer = None
        self._background_suspend_attempts = 0
        self._background_game_suspended = False
        self._background_game_pids = set()
        self._background_muted_sink_inputs = {}
        self._background_audio_resume_timer = None
        self._background_audio_resume_attempts = 0
        self._focus_restore_timer = None
        self._control_center_return_to_game = False
        self._active_game_appid = None
        self._active_game_name = ""
        self._finished_external_ids = set()
        self._active_external_app = False
        self._active_external_launch_id = None
        self._opened_applications = []
        self._opened_application_limit = 4
        self._opened_application_sequence = 0
        self._user_requested_de_foreground = False
        self._last_gamepad_scan_log = 0.0
        self._capture_button_codes = set()
        self._hat_state = (0, 0)
        self._share_press_timer = None
        self._share_long_press_fired = False
        self._screen_record_action_busy = False
        self._screen_recording_active = False
        self._screen_record_proc = None
        self._screen_record_path = None
        self._trig_prev = (0, 0)

        _log(f"ShellWindow: {len(self.games)} games, {len(self.apps)} apps")

        # ---- Overlay layout: background art, gradient, content ----
        overlay = Gtk.Overlay()
        self._overlay = overlay
        self.add(overlay)

        self.bg_image = Gtk.Image()
        overlay.add(self.bg_image)

        # NOTE: the readability gradient is baked into the background pixbuf
        # (see _compose_background) instead of being a separate overlay child —
        # a full-screen overlay widget can end up stacking above the content
        # windows and cover UI elements.

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        main_box.set_hexpand(True)
        main_box.set_vexpand(True)
        # Topbar sits in its own overlay child (added below), so reserve its height here
        main_box.set_margin_top(self._sh_pct(8))
        main_box.set_opacity(0.0)  # hidden during startup, revealed by transition
        main_box.set_sensitive(False)
        self.main_box = main_box
        overlay.add_overlay(main_box)

        # Topbar as a separate overlay child: always allocated the full window
        # width, so content overflow (wide pages) can never push the clock
        # off the right edge of the screen.
        self._create_topbar(overlay)
        self._create_status_notices(overlay)
        self._create_content(main_box)

        self.connect("key-press-event", self.on_key)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect("motion-notify-event", self._on_pointer_motion)
        self.connect("destroy", self._on_destroy)

        # Display Scale dropdown (settings popup list)
        self._dd_widget = None
        self._dd_rows = []
        self._dd_items = []
        self._dd_idx = 0
        self._dd_row_h = 0

        # Background music (DE menu theme) — paused while a game/app is focused
        self._music_proc = None
        self._music_paused = False
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("focus-in-event", self._on_focus_in)

        self._set_tab(0)
        # Startup screen shown while Steam/services get ready in the background
        self._create_startup_screen(overlay)
        # Build the hidden Control Center up front, as in the working iteration.
        # Its current shortcut, startup timing, and toggle/input handling stay
        # unchanged; this only avoids constructing the UI on its first open.
        self._create_control_center(overlay)
        if _PerfMonitor.enabled():
            self._perf = _PerfMonitor(self, overlay)
        self.show_all()
        # Nothing under the intro is visible, so keep the home UI out of the
        # draw pass entirely until the transition reveals it.
        self.main_box.hide()
        self.topbar.hide()
        self._set_pointer_cursor_visible(False)
        self._orbit_last_frame_time = 0.0
        self._orbit_frame_time = 0.0
        self._orbit_timer_id = self.add_tick_callback(self._tick_orbit_border)
        self._session_timer_id = GLib.timeout_add(500, self._session_reconcile)
        # Load carousel art pixbufs after window is shown
        GLib.timeout_add(200, self._load_carousel_pixbufs)

        # Start gamepad after window is shown
        GLib.timeout_add(500, self._init_gamepad)
        self._gamepad_monitor_id = GLib.timeout_add(
            1000, self._monitor_gamepad_connection)
        self._steam_game_refresh_timer_id = None  # started once the intro ends
        # Launch audio pipeline once the window is visible
        GLib.timeout_add(100, self._start_music)
        # A login script/helper can reset the output scale after we started
        GLib.timeout_add(8000, self._verify_output_scale)
        # Ensure Steam is running in background (not suspended) for fast launches
        GLib.timeout_add(1500, self._ensure_steam_running)
        _log("ShellWindow created")

    def _set_shell_layer(self, layer):
        self._shell_layer_name = layer
        self._layer_changed_at = time.monotonic()
        if not self._shell_layer_shell:
            return
        try:
            GtkLayerShell.set_layer(
                self, getattr(GtkLayerShell.Layer, layer.upper()))
            GtkLayerShell.set_keyboard_mode(
                self, GtkLayerShell.KeyboardMode.NONE if layer == "bottom"
                else (getattr(GtkLayerShell.KeyboardMode, "EXCLUSIVE", None)
                      if layer == "overlay" else
                      GtkLayerShell.KeyboardMode.ON_DEMAND))
        except Exception as exc:
            _log(f"DE layer change failed: {exc}")

    def _sw_pct(self, pct):
        """Width as percentage of screen width."""
        return int(self._sw * pct / 100)

    def _sh_pct(self, pct):
        """Height as percentage of screen height."""
        return int(self._sh * pct / 100)

    def _set_pointer_cursor_visible(self, visible):
        window = self.get_window()
        if window is None:
            return
        try:
            cursor_type = (Gdk.CursorType.ARROW if visible
                           else Gdk.CursorType.BLANK_CURSOR)
            cursor = Gdk.Cursor.new_for_display(self.get_display(), cursor_type)
            window.set_cursor(cursor)
            self._pointer_cursor_visible = visible
        except Exception as exc:
            _log(f"Pointer cursor visibility update failed: {exc}")

    def _on_pointer_motion(self, widget, event):
        self._set_pointer_cursor_visible(True)
        if self._cursor_hide_timer is not None:
            try:
                GLib.source_remove(self._cursor_hide_timer)
            except Exception:
                pass
        self._cursor_hide_timer = GLib.timeout_add(1000, self._hide_pointer_cursor)
        return False

    def _hide_pointer_cursor(self):
        self._cursor_hide_timer = None
        self._set_pointer_cursor_visible(False)
        return False

    def _font_px(self, base):
        """Font size scaled for readability."""
        return _px(base, self._m)

    def _apply_css(self):
        m = self._m
        css = f"""
        window {{
            background-color: #0d1117;
        }}
        label {{
            font-family: 'PS5 Font', 'Inter', 'Cantarell', sans-serif;
            color: white;
            font-size: {self._font_px(16)}px;
        }}
        #tab-label {{
            font-size: {self._font_px(int(10 * _menu_font_size))}px;
            font-weight: 500;
        }}
        #clock-label {{
            color: white;
            font-size: {self._font_px(20)}px;
            font-weight: 600;
        }}
        #game-title {{
            font-size: {self._font_px(34)}px;
            font-weight: 800;
        }}
        #game-subtitle {{
            font-size: {self._font_px(20)}px;
            font-weight: 400;
        }}
        #game-tile {{
            background-color: rgba(17, 19, 22, 1);
            border-radius: {self._font_px(14)}px;
        }}
        #app-tile {{
            background-image: linear-gradient(145deg,
                rgba(40, 50, 68, 0.96), rgba(13, 19, 30, 0.96));
            border: 1px solid rgba(185, 199, 224, 0.18);
            border-radius: {self._font_px(22)}px;
            transition: background-image 180ms ease,
                border-color 180ms ease;
        }}
        #app-tile.selected {{
            background-image: linear-gradient(145deg,
                rgba(57, 76, 108, 0.98), rgba(22, 31, 49, 0.98));
            border-color: rgba(185, 207, 255, 0.72);
        }}
        #app-tile label {{
            font-size: {self._font_px(14)}px;
            font-weight: 500;
        }}
        #play-label {{
            font-size: {self._font_px(16)}px;
            font-weight: 700;
            color: #ffffff;
        }}
        #play-button {{
            background-color: rgba(0.24, 0.24, 0.26, 0.4);
            border-radius: {self._font_px(24)}px;
        }}
        #play-button.highlighted {{
            background-color: rgba(1, 1, 1, 1);
        }}
        #play-button.highlighted #play-label {{
            color: #000000;
        }}
        #more-button {{
            background-color: rgba(0.24, 0.24, 0.26, 0.4);
            border-radius: {self._font_px(24)}px;
        }}
        #more-button.highlighted {{
            background-color: rgba(1, 1, 1, 1);
        }}
        #more-button.highlighted #more-label {{
            color: #000000;
        }}
        #more-label {{
            color: #ffffff;
            font-size: {self._font_px(16)}px;
        }}
        #panel-title {{
            font-size: {self._font_px(14)}px;
            font-weight: 500;
        }}
        #panel-value {{
            font-size: {self._font_px(14)}px;
            font-weight: 700;
        }}
        #system-notice-card {{
            background-color: transparent;
            background-image: none;
        }}
        """.encode()
        try:
            provider = Gtk.CssProvider()
            provider.load_from_data(css)
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        except Exception as e:
            _log(f"CSS failed: {e}")

    def _create_topbar(self, parent):
        topbar = Gtk.EventBox()
        topbar.set_size_request(-1, self._sh_pct(8))
        topbar.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.08, 0.10, 0.13, 0.0))

        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        hbox.set_margin_start(self._sw_pct(3))
        hbox.set_margin_top(self._sh_pct(2.5))
        topbar.add(hbox)

        self.tab_labels = []
        self.tab_focus_frames = []
        for name in self.TABS:
            frame = Gtk.EventBox()
            frame.set_name("tab-focus-frame")
            frame.set_visible_window(True)
            frame.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0, 0, 0, 0))
            frame.connect_after("draw", self._draw_orbit_widget)
            btn = Gtk.Label(label=name)
            btn.set_name("tab-label")
            # Layout identical to the original (label + frame margins sum to
            # the same as before) so the top bar does not move; the label's
            # side margin just moves from the frame into the frame's padding.
            btn.set_margin_top(self._font_px(8))
            btn.set_margin_bottom(self._font_px(8))
            btn.set_margin_start(self._sw_pct(0.9))
            btn.set_margin_end(self._sw_pct(0.9))
            frame.set_margin_start(self._sw_pct(0.6))
            frame.set_margin_end(self._sw_pct(0.6))
            btn.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.6, 0.6, 0.6, 1.0))
            frame.add(btn)
            hbox.pack_start(frame, False, False, 0)
            self.tab_labels.append(btn)
            self.tab_focus_frames.append(frame)

        hbox.pack_start(Gtk.Box(), True, True, 0)

        # ---- Right side icons: search, settings, profile, time ----
        icon_size = self._font_px(24)
        icon_spacing = self._sw_pct(2)
        self._top_icon_focus_diameter = round(icon_size * 1.65 * 0.8)
        self.top_icon_frames = []

        # Search icon (leftmost of right side)
        self.search_icon = Gtk.Image()
        self.search_icon.set_size_request(self._font_px(28), self._font_px(28))
        self.search_icon.set_valign(Gtk.Align.CENTER)
        self._load_icon(self.search_icon, "search", self._font_px(28))
        self._search_icon_original = self.search_icon.get_pixbuf()
        self._search_icon_selected = self._tint_pixbuf_black(
            self._search_icon_original)
        self._pack_top_icon(
            hbox, self.search_icon, icon_spacing, circular_focus=True)
        self.search_icon_frame = self.top_icon_frames[-1]

        # Settings icon
        self.settings_icon = Gtk.Image()
        self.settings_icon.set_size_request(icon_size, icon_size)
        self.settings_icon.set_valign(Gtk.Align.CENTER)
        self._load_icon(self.settings_icon, "settings", icon_size)
        self._settings_icon_original = self.settings_icon.get_pixbuf()
        self._settings_icon_selected = self._tint_pixbuf_black(
            self._settings_icon_original)
        self._pack_top_icon(
            hbox, self.settings_icon, icon_spacing, circular_focus=True)
        self.settings_icon_frame = self.top_icon_frames[-1]
        self.settings_icon_frame.connect(
            "button-press-event", self._on_settings_icon_press)

        # User profile picture
        self.profile_pic = Gtk.Image()
        self.profile_pic.set_size_request(icon_size, icon_size)
        self.profile_pic.set_valign(Gtk.Align.CENTER)
        self._load_profile_picture()
        self._pack_top_icon(hbox, self.profile_pic, icon_spacing)

        # Time (rightmost)
        self.clock_label = Gtk.Label(label="--:--")
        self.clock_label.set_name("clock-label")
        self.clock_label.set_halign(Gtk.Align.END)
        self.clock_label.set_valign(Gtk.Align.CENTER)
        self.clock_label.set_can_focus(False)
        self.clock_label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        self.clock_label.show()
        hbox.pack_start(self.clock_label, False, False, self._sw_pct(3))
        _log(f"CLOCK created: text={self.clock_label.get_text()} visible={self.clock_label.get_visible()}")

        # Overlay child (not packed into a box): full window width, on top of content
        topbar.set_halign(Gtk.Align.FILL)
        topbar.set_valign(Gtk.Align.START)
        topbar.set_opacity(0.0)  # hidden during startup, revealed by transition
        topbar.set_sensitive(False)
        self.topbar = topbar
        parent.add_overlay(topbar)
        self._update_clock()
        GLib.timeout_add_seconds(60, self._update_clock)

    def _create_status_notices(self, parent):
        """Create the two transient status cards shown at startup/controller connect."""
        notice_width = self._sw_pct(8)
        notice_height = max(1, int(notice_width * 144.0 / 256.0))
        notice_gap = self._sh_pct(0.7)
        self.status_notice_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=notice_gap)
        self.status_notice_box.set_size_request(
            notice_width, notice_height * 2 + notice_gap)
        self.status_notice_box.set_halign(Gtk.Align.END)
        self.status_notice_box.set_valign(Gtk.Align.START)
        self.status_notice_box.set_margin_end(self._sw_pct(1.6))
        self.status_notice_box.set_margin_top(self._sh_pct(11.5))
        self.status_notice_box.set_opacity(0.0)
        self.status_notice_box.set_no_show_all(False)

        self.controller_notice = Gtk.EventBox()
        self.controller_notice.set_name("system-notice-card")
        self.controller_notice.set_size_request(notice_width, notice_height)
        self.controller_notice.set_visible_window(True)
        self._controller_notice_background = self._load_status_notice_background(
            "status_notice_controller_bg.png")
        self._controller_notice_icon = self._load_status_notice_background(
            "status_notice_controller_icon.png")
        self._battery_notice_icon = self._load_status_notice_background(
            "status_notice_battery_outline.png")
        controller_draw = Gtk.DrawingArea()
        controller_draw.connect("draw", self._draw_controller_notice)
        self.controller_notice.add(controller_draw)
        self.status_notice_box.pack_start(self.controller_notice, False, False, 0)

        self.microphone_notice = Gtk.EventBox()
        self.microphone_notice.set_name("system-notice-card")
        self.microphone_notice.set_size_request(notice_width, notice_height)
        self.microphone_notice.set_visible_window(True)
        self._microphone_notice_background = self._load_status_notice_background(
            "status_notice_microphone_bg.png")
        self._microphone_notice_icon = self._load_status_notice_background(
            "status_notice_microphone_icon.png")
        microphone_draw = Gtk.DrawingArea()
        microphone_draw.connect("draw", self._draw_microphone_notice)
        self.microphone_notice.add(microphone_draw)
        self.status_notice_box.pack_start(self.microphone_notice, False, False, 0)

        parent.add_overlay(self.status_notice_box)
        self.status_notice_box.hide()

    def _create_control_center(self, parent):
        """Build the dimmed PS5-style control strip, hidden until Guide is pressed."""
        self.control_center_items.clear()
        self.control_center_power_buttons.clear()
        self.control_center_window = None
        if self._shell_layer_shell:
            # A GTK child overlay cannot cover another fullscreen client. Use
            # Wayland's OVERLAY layer for this surface so it stacks above games.
            self.control_center_window = Gtk.ApplicationWindow(
                application=self.get_application(), title="Console DE Control Center")
            self.control_center_window.set_decorated(False)
            self.control_center_window.set_skip_taskbar_hint(True)
            self.control_center_window.set_skip_pager_hint(True)
            self.control_center_window.set_accept_focus(False)
            self.control_center_window.set_app_paintable(True)
            screen = Gdk.Screen.get_default()
            if screen is not None and screen.get_rgba_visual() is not None:
                self.control_center_window.set_visual(screen.get_rgba_visual())
            self.control_center_window.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0.0, 0.0, 0.0, 0.0))
            self.control_center_window.connect("key-press-event", self._on_cc_key_press)
            self.control_center_window.connect("key-release-event", self._on_cc_key_release)
            self.control_center_window.connect("key-press-event", self.on_key)
            GtkLayerShell.init_for_window(self.control_center_window)
            GtkLayerShell.set_namespace(
                self.control_center_window, "console-de-control-center")
            if self._primary_monitor is not None:
                try:
                    GtkLayerShell.set_monitor(
                        self.control_center_window, self._primary_monitor)
                except Exception as exc:
                    _log(f"Could not assign Control Center to primary monitor: {exc}")
            GtkLayerShell.set_layer(
                self.control_center_window, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_exclusive_zone(self.control_center_window, -1)
            GtkLayerShell.set_keyboard_mode(
                self.control_center_window, GtkLayerShell.KeyboardMode.NONE)
            for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                         GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
                GtkLayerShell.set_anchor(self.control_center_window, edge, True)

        self.control_center_overlay = Gtk.EventBox()
        self.control_center_overlay.set_visible_window(False)
        self.control_center_overlay.set_hexpand(True)
        self.control_center_overlay.set_vexpand(True)
        self.control_center_overlay.set_halign(Gtk.Align.FILL)
        self.control_center_overlay.set_valign(Gtk.Align.FILL)
        self.control_center_overlay.set_no_show_all(True)

        layer = Gtk.Overlay()
        layer.set_hexpand(True)
        layer.set_vexpand(True)
        self.control_center_overlay.add(layer)

        dim = Gtk.EventBox()
        dim.set_visible_window(True)
        dim.set_hexpand(True)
        dim.set_vexpand(True)
        dim.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.0, 0.0, 0.0, 0.0))
        dim_gradient = Gtk.DrawingArea()
        dim_gradient.set_hexpand(True)
        dim_gradient.set_vexpand(True)
        dim_gradient.set_sensitive(False)
        dim_gradient.connect("draw", self._draw_control_center_dim)
        dim.add(dim_gradient)
        dim.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        dim.connect("button-press-event", self._on_control_center_dim_press)
        layer.add(dim)

        vignette = Gtk.DrawingArea()
        vignette.set_hexpand(True)
        vignette.set_vexpand(True)
        vignette.set_sensitive(False)
        vignette.connect("draw", self._draw_control_center_vignette)
        layer.add_overlay(vignette)

        dock = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        dock.set_hexpand(False)
        dock.set_halign(Gtk.Align.CENTER)
        dock.set_valign(Gtk.Align.END)
        dock.set_size_request(-1, self._sh_pct(10))
        dock.set_margin_bottom(self._sh_pct(CC_BOTTOM_PCT))
        layer.add_overlay(dock)

        names = (
            "Home", "App Switcher", "Notifications", "Friends",
            "Music", "Game Alerts", "Sound", "Microphone", "Controller",
            "Profile", "Power",
        )
        icon_names = (
            "home", "storage", "notifications", "friends",
            "music", "alert", "volume", "microphone", "controller",
            "profile", "power",
        )
        icon_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "icons", "control_center")
        # 11 cells must fit well inside the screen (11 x 6.975% = 76.7%);
        # the Power popover position below is derived from the same width.
        cell_width = self._sw_pct(CC_CELL_PCT)
        icon_height = self._sh_pct(CC_ICON_PCT)
        for index, (name, icon_name) in enumerate(zip(names, icon_names)):
            cell = Gtk.EventBox()
            cell.set_visible_window(False)
            cell.set_size_request(cell_width, self._sh_pct(10))
            cell.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
            cell.connect("button-press-event", self._on_control_center_item_press, index)

            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            content.set_halign(Gtk.Align.CENTER)
            content.set_valign(Gtk.Align.CENTER)

            # Profile and Power icons use the old opacity-only method
            # (no white-circle + black-tint highlight)
            use_new_highlight = icon_name not in ("profile", "power")

            icon_frame = None
            pixbuf_selected = None
            if use_new_highlight:
                # Icon frame for white-circle focus highlight (like topbar icons)
                icon_frame = Gtk.EventBox()
                icon_frame.set_name("cc-icon-frame")
                frame_diameter = int(icon_height * 1.35)
                icon_frame.set_size_request(frame_diameter, frame_diameter)
                icon_frame.set_halign(Gtk.Align.CENTER)
                icon_frame.set_valign(Gtk.Align.CENTER)
                icon_frame.connect("draw", self._draw_orbit_widget)
                self._cc_icon_frames.append(icon_frame)

            image = Gtk.Image()
            pixbuf = None
            icon_ext = "png" if icon_name == "profile" else "svg"
            path = os.path.join(icon_dir, f"cc-{icon_name}.{icon_ext}")
            try:
                if icon_name == "profile":
                    source = self._get_profile_pixbuf()
                    if source is None:
                        source = GdkPixbuf.Pixbuf.new_from_file(path)
                else:
                    source = GdkPixbuf.Pixbuf.new_from_file(path)
                target_w = max(1, round(source.get_width() * icon_height / source.get_height()))
                pixbuf = source.scale_simple(
                    target_w, icon_height, GdkPixbuf.InterpType.BILINEAR)
                image.set_from_pixbuf(pixbuf)
            except Exception as exc:
                _log(f"Control center icon unavailable ({name}): {exc}")
            image.set_halign(Gtk.Align.CENTER)
            image.set_valign(Gtk.Align.CENTER)

            if use_new_highlight:
                icon_frame.add(image)
                pixbuf_selected = self._make_icon_black(pixbuf) if pixbuf else None
                content.pack_start(icon_frame, False, False, 0)
            else:
                content.pack_start(image, False, False, 0)
            cell.add(content)
            dock.pack_start(cell, False, False, 0)
            self.control_center_items.append({
                "name": name, "widget": cell,
                "image": image, "pixbuf": pixbuf,
                "icon_frame": icon_frame,
                "pixbuf_selected": pixbuf_selected,
                "use_new_highlight": use_new_highlight,
            })

        dock.set_size_request(cell_width * len(names), self._sh_pct(10))

        # Power actions sit directly above the Power icon, like a small
        # control-center popover instead of a centered system dialog.
        self.control_center_power_card = Gtk.Frame()
        self.control_center_power_card.set_no_show_all(True)
        self.control_center_power_card.set_shadow_type(Gtk.ShadowType.NONE)
        self.control_center_power_card.set_halign(Gtk.Align.START)
        self.control_center_power_card.set_valign(Gtk.Align.END)
        self.control_center_power_card.set_margin_start(
            self._sw_pct((100 - CC_CELL_PCT * len(names)) / 2)
            + self._sw_pct(CC_CELL_PCT) * names.index("Power")
            + self._sw_pct(CC_CELL_PCT / 2) - self._sw_pct(6.5))
        self.control_center_power_card.set_margin_bottom(
            self._sh_pct(CC_BOTTOM_PCT + 9.0))
        self.control_center_power_card.set_size_request(self._sw_pct(13), -1)
        self.control_center_power_card.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.10, 0.12, 0.16, 0.98))
        power_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        for title, response in (("Log Out", 1), ("Shut Down", 2), ("Cancel", 0)):
            button = Gtk.Button(label=title)
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.set_size_request(-1, self._sh_pct(4.8))
            button.set_can_focus(True)
            button.connect("clicked", self._on_control_center_power_choice, response)
            self.control_center_power_buttons.append(button)
            power_box.pack_start(button, False, False, 0)
        self.control_center_power_card.add(power_box)
        layer.add_overlay(self.control_center_power_card)
        self.control_center_power_card.hide()
        self._update_control_center_power_focus()

        # App Switcher list opens directly above its icon, like Power does.
        switch_width = self._sw_pct(20)
        self.control_center_switch_card = Gtk.Frame()
        self.control_center_switch_card.set_no_show_all(True)
        self.control_center_switch_card.set_shadow_type(Gtk.ShadowType.NONE)
        self.control_center_switch_card.set_halign(Gtk.Align.START)
        self.control_center_switch_card.set_valign(Gtk.Align.END)
        self.control_center_switch_card.set_margin_start(max(0,
            self._sw_pct((100 - CC_CELL_PCT * len(names)) / 2)
            + self._sw_pct(CC_CELL_PCT) * names.index("App Switcher")
            + self._sw_pct(CC_CELL_PCT / 2) - switch_width // 2))
        self.control_center_switch_card.set_margin_bottom(
            self._sh_pct(CC_BOTTOM_PCT + 9.0))
        self.control_center_switch_card.set_size_request(switch_width, -1)
        self.control_center_switch_card.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.10, 0.12, 0.16, 0.98))
        self.control_center_switch_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.control_center_switch_card.add(self.control_center_switch_box)
        layer.add_overlay(self.control_center_switch_card)
        self.control_center_switch_card.hide()

        if self.control_center_window is not None:
            self.control_center_window.add(self.control_center_overlay)
        else:
            # Compositors without Layer Shell cannot place child content above
            # an unrelated fullscreen game; retain the best in-window fallback.
            parent.add_overlay(self.control_center_overlay)
        self.control_center_overlay.hide()
        if self.control_center_window is not None:
            self.control_center_window.hide()
        self._update_control_center_selection()
        _log("Control Center created as " +
             ("Wayland Layer Shell OVERLAY surface" if self.control_center_window
              else "in-window overlay (compositor lacks Layer Shell)"))

    def _update_control_center_selection(self):
        if not self.control_center_items:
            return
        selected = max(0, min(self.control_center_selected,
                              len(self.control_center_items) - 1))
        for index, item in enumerate(self.control_center_items):
            is_selected = index == selected
            if item.get("use_new_highlight"):
                ctx = item["icon_frame"].get_style_context()
                if is_selected:
                    ctx.add_class("selected")
                else:
                    ctx.remove_class("selected")
                item["image"].set_from_pixbuf(
                    item["pixbuf_selected"] if is_selected else item["pixbuf"])
            item["image"].set_opacity(1.0 if is_selected else 0.72)
            if item.get("icon_frame"):
                item["icon_frame"].queue_draw()

    def _move_control_center_selection(self, delta):
        self.control_center_selected = (
            self.control_center_selected + delta) % len(self.control_center_items)
        self._update_control_center_selection()
        self._play_sfx("PS5_Change")

    def _toggle_control_center(self):
        """Open or close Control Center above the current foreground surface."""
        self._close_scale_dropdown()
        if not self._startup_hidden:
            return
        if self._launch_cover is not None:
            self._hide_launch_cover()
        if self.control_center_open:
            self._close_control_center()
            return

        if not self.control_center_items:
            self._create_control_center(self._overlay)
        self._control_center_return_to_game = bool(
            self._active_external_app or
            (self._active_game_appid and
             not self._user_requested_de_foreground and
             self._is_launched_game_running()))
        self.control_center_open = True
        self.control_center_power_open = False
        self.control_center_selected = 0
        if self._control_center_return_to_game:
            self._set_shell_layer("bottom")
            self.set_accept_focus(False)
            self.set_keep_above(False)
        self._set_controller_owner("control_center")
        if self._control_center_return_to_game:
            self._regrab_gamepad()

        overlay = getattr(self, "control_center_overlay", None)
        window = getattr(self, "control_center_window", None)
        if overlay is not None:
            overlay.set_no_show_all(False)
            overlay.show_all()
        if window is not None:
            GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_keyboard_mode(
                window, GtkLayerShell.KeyboardMode.NONE)
            # Layer Shell anchors already make this a full-screen surface.
            # Calling Gtk.Window.fullscreen() on it can leave only a small
            # corner of the widget tree visible under Labwc.
            window.show_all()
            window.present()
            _log("Control Center layer set to OVERLAY (visible=True)")
        elif overlay is not None:
            overlay.show()
        self._update_control_center_selection()
        self._play_sfx("PS5_Control_Center")
        _log("Control Center opened" +
             (" over foreground app; temporary controller capture active"
              if self._control_center_return_to_game else " over DE"))

    def _close_control_center(self, return_to_game=None, play_sound=True,
                              preserve_underlay=False):
        """Hide Control Center and restore the layer that was underneath it."""
        if not self.control_center_open:
            return False
        if return_to_game is None:
            return_to_game = self._control_center_return_to_game
        self.control_center_open = False
        self.control_center_power_open = False
        self._hide_switch_menu()
        self._control_center_return_to_game = False
        if self.control_center_power_card is not None:
            self.control_center_power_card.hide()
            self.control_center_power_card.set_no_show_all(True)
        if self.control_center_window is not None:
            GtkLayerShell.set_layer(
                self.control_center_window, GtkLayerShell.Layer.BOTTOM)
            self.control_center_window.hide()
            _log("Control Center layer set to BOTTOM (visible=False)")
        elif self.control_center_overlay is not None:
            self.control_center_overlay.hide()

        game_is_return_target = bool(
            return_to_game and self._active_game_appid and
            self._is_launched_game_running())
        external_app_is_return_target = bool(
            return_to_game and self._active_external_app)
        if game_is_return_target or external_app_is_return_target:
            self._set_controller_owner("game")
            self._user_requested_de_foreground = False
            self._ungrab_gamepad()
            self.set_accept_focus(False)
            self._set_shell_layer("bottom")
            self.set_keep_above(False)
            _log("Control Center closed; released controller capture to foreground app")
        elif preserve_underlay:
            self._set_controller_owner("de")
            _log("Control Center closed; awaiting Labwc Home activation")
        else:
            self._set_controller_owner("de")
            if not self._user_requested_de_foreground:
                self.set_accept_focus(True)
                self._set_shell_layer("overlay")
                self.set_keep_above(True)
            _log("Control Center closed; DE remains the foreground layer")
        if play_sound:
            self._play_sfx("PS5_Control_Center")
        return False

    def _dispatch_control_center_shortcut(self):
        """Make Guide use the same Labwc shortcut as Super+Shift+Space."""
        if HAVE_EVDEV and self._send_labwc_keybind(
                ecodes.KEY_SPACE, shift=True):
            _log("Guide released; dispatched through Labwc Super+Shift+Space binding")
        else:
            _log("Guide Super+Shift+Space dispatch unavailable; toggling Control Center directly")
            self._toggle_control_center()
        return False

    def _draw_control_center_vignette(self, widget, cr):
        allocation = widget.get_allocation()
        width, height = allocation.width, allocation.height
        if width <= 0 or height <= 0:
            return False
        cr.set_source_surface(_vignette_surface(width, height), 0, 0)
        cr.paint()
        return False

    def _draw_control_center_dim(self, widget, cr):
        """Keep the existing lower-screen dim, fading it toward the top."""
        allocation = widget.get_allocation()
        width, height = allocation.width, allocation.height
        if width <= 0 or height <= 0:
            return False
        gradient = cairo.LinearGradient(0, 0, 0, height)
        gradient.add_color_stop_rgba(0.0, 0.006, 0.008, 0.012, 0.30)
        gradient.add_color_stop_rgba(1.0, 0.006, 0.008, 0.012, 0.78)
        cr.set_source(gradient)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        return False

    def _on_control_center_dim_press(self, widget, event):
        self._toggle_control_center()
        return True

    def _on_control_center_item_press(self, widget, event, index):
        if index != self.control_center_selected:
            self.control_center_selected = index
            self._update_control_center_selection()
            self._play_sfx("PS5_Change")
        self._activate_control_center_item()
        return True

    def _activate_control_center_item(self):
        index = self.control_center_selected
        name = self.control_center_items[index]["name"]
        self._play_sfx("PS5_Select")
        if name == "Home":
            _log("Control Center Home selected; dispatching Labwc Super+Tab")
            self._close_control_center(
                return_to_game=False, preserve_underlay=True)
            if HAVE_EVDEV and self._send_labwc_keybind(ecodes.KEY_TAB):
                _log("Control Center Home dispatched through Labwc Super+Tab binding")
            else:
                _log("Control Center Super+Tab dispatch unavailable; using direct Home fallback")
                self._bring_de_home(controller_already_owns_gamepad=True)
                self._set_tab(0)
                self._update_play_button_label()
        elif name == "App Switcher":
            self._show_control_center_switch_menu(1)
        elif name == "Music":
            self._show_control_center_music_menu()
        elif name == "Sound":
            self._toggle_audio_mute("@DEFAULT_AUDIO_SINK@")
        elif name == "Microphone":
            self._toggle_audio_mute("@DEFAULT_AUDIO_SOURCE@")
        elif name == "Controller":
            self._refresh_status_notice_data()
            self._show_toast("Controller connected" if self._pad_dev else
                             "No controller connected")
        elif name == "Power":
            self._show_control_center_power_menu()
        else:
            self._show_toast(f"{name} control is not available in this DE")

    def _force_home_foreground(self, attempt=0):
        """Re-raise the shell after the Control Center layer has been hidden."""
        self._home_foreground_timer = None
        if self._app_owns_screen():
            return False
        hold_home = bool(
            self._user_requested_de_foreground and self._active_game_appid and
            self._is_launched_game_running() and not self.control_center_open)
        # Re-map after changing from BACKGROUND to OVERLAY. Mutter can retain
        # the old layer ordering for a mapped layer-shell surface; a fresh
        # map commits the new layer and exclusive keyboard mode together.
        if attempt == 0 and self.get_mapped():
            self.hide()
        self._set_shell_layer("overlay")
        self.set_accept_focus(True)
        self.set_keep_above(True)
        self.deiconify()
        self._fullscreen_primary_monitor()
        self.show()
        self.present()
        self.present_with_time(Gdk.CURRENT_TIME)
        self.grab_focus()
        active = self.is_active()
        if attempt == 0 or (hold_home and attempt % 10 == 0):
            _log(f"Home foreground attempt {attempt + 1}; mapped={self.get_mapped()}; "
                 f"DE active={active}; keyboard mode=exclusive")
        if hold_home:
            self._set_controller_owner("de")
            if active:
                self._resume_music()
            self._home_foreground_timer = GLib.timeout_add(
                500, self._force_home_foreground, attempt + 1)
            return False
        if not active and attempt < 5:
            self._home_foreground_timer = GLib.timeout_add(
                120, self._force_home_foreground, attempt + 1)
        return False

    def _bring_de_home(self, controller_already_owns_gamepad=False):
        """Raise the existing DE and take controller ownership for navigation."""
        self._guide_control_center_pending = False
        self._bridge_release_all()
        if not self._active_game_appid:
            latest_game = self._latest_running_game_record()
            if latest_game is not None:
                self._activate_game_record(latest_game)
                self._game_session_active = True
                self._game_handoff_confirmed = True
                self._game_handoff_time = time.monotonic()
                self._game_missing_since = None
                if self._game_check_timer_id is None:
                    self._game_check_timer_id = GLib.timeout_add(
                        200, self._check_game_launched)
        game_running = bool(self._active_game_appid and
                            self._is_launched_game_running())
        if self.control_center_open:
            self._toggle_control_center()
        self._front_record_id = None
        self._user_requested_de_foreground = game_running
        self._active_external_app = False
        self._active_external_launch_id = None
        self._set_controller_owner("de")
        if game_running:
            if not controller_already_owns_gamepad:
                self._regrab_gamepad()
            else:
                _log("Control Center controller grab retained by DE for Home")
            self._schedule_background_game_suspend()
            self._update_play_button_label()
        self.set_accept_focus(True)
        self._set_shell_layer("overlay")
        self.set_keep_above(True)
        self.deiconify()
        self._fullscreen_primary_monitor()
        self.show()
        self.present()
        self.present_with_time(Gdk.CURRENT_TIME)
        self.grab_focus()
        self._resume_music()
        self._schedule_home_foreground()
        _log("DE raised through the shared Home action")
        return False

    def _fullscreen_primary_monitor(self):
        """Keep GTK fallback fullscreening scoped to the selected output."""
        if self._shell_layer_shell:
            # The layer surface is already anchored to its primary monitor.
            return
        screen = Gdk.Screen.get_default()
        if screen and hasattr(self, "fullscreen_on_monitor"):
            self.fullscreen_on_monitor(screen, self._primary_monitor_idx)
        else:
            self.fullscreen()

    def _send_labwc_keybind(self, key_code, shift=False):
        """Send a compositor keybind through uinput for labwc window actions."""
        if not HAVE_EVDEV:
            _log("labwc window shortcut unavailable: python-evdev is missing")
            return False
        keyboard = None
        try:
            meta = ecodes.KEY_LEFTMETA
            shift_key = ecodes.KEY_LEFTSHIFT
            keys = [meta]
            if shift:
                keys.append(shift_key)
            keys.append(key_code)
            keyboard = evdev.UInput(
                name="console-de-window-control",
                bustype=ecodes.BUS_USB,
                events={ecodes.EV_KEY: keys})
            keyboard.write(ecodes.EV_KEY, meta, 1)
            keyboard.syn()
            time.sleep(0.005)
            if shift:
                keyboard.write(ecodes.EV_KEY, shift_key, 1)
                keyboard.syn()
                time.sleep(0.005)
            keyboard.write(ecodes.EV_KEY, key_code, 1)
            keyboard.syn()
            time.sleep(0.005)
            keyboard.write(ecodes.EV_KEY, key_code, 0)
            keyboard.syn()
            if shift:
                keyboard.write(ecodes.EV_KEY, shift_key, 0)
                keyboard.syn()
            keyboard.write(ecodes.EV_KEY, meta, 0)
            keyboard.syn()
            return True
        except Exception as exc:
            _log(f"labwc window shortcut failed: {exc}")
            return False
        finally:
            if keyboard is not None:
                try:
                    keyboard.close()
                except Exception:
                    pass

    def _send_labwc_previous_window_immediate(self):
        """Ask labwc to focus the previous client without opening its switcher."""
        if not HAVE_EVDEV:
            _log("Previous-window activation unavailable: python-evdev is missing")
            return False
        keyboard = None
        try:
            meta = ecodes.KEY_LEFTMETA
            ctrl = ecodes.KEY_LEFTCTRL
            tab = ecodes.KEY_TAB
            keyboard = evdev.UInput(
                name="console-de-window-control",
                bustype=ecodes.BUS_USB,
                events={ecodes.EV_KEY: [meta, ctrl, tab]})
            for key in (meta, ctrl, tab):
                keyboard.write(ecodes.EV_KEY, key, 1)
                keyboard.syn()
                time.sleep(0.02)
            keyboard.write(ecodes.EV_KEY, tab, 0)
            keyboard.syn()
            keyboard.write(ecodes.EV_KEY, ctrl, 0)
            keyboard.syn()
            keyboard.write(ecodes.EV_KEY, meta, 0)
            keyboard.syn()
            return True
        except Exception as exc:
            _log(f"Previous-window activation failed: {exc}")
            return False
        finally:
            if keyboard is not None:
                try:
                    keyboard.close()
                except Exception:
                    pass

    def _focus_previous_window_after_resume(self):
        """Explicitly focus the game after the DE has left the foreground."""
        if (self._user_requested_de_foreground or
                not self._active_game_appid or
                not self._is_launched_game_running()):
            return False
        if self._send_labwc_previous_window_immediate():
            _log("Resume sent Labwc PreviousWindowImmediate to focus the game")
        else:
            _log("Resume could not dispatch Labwc PreviousWindowImmediate")
        return False

    def _schedule_background_game_suspend(self):
        if not self._active_game_appid:
            return
        self._background_suspend_attempts = 0
        if self._background_suspend_timer is not None:
            try:
                GLib.source_remove(self._background_suspend_timer)
            except Exception:
                pass
        # Let the compositor commit the Home transition before muting the
        # game stream, so the DE is already the visible top layer.
        self._background_suspend_timer = GLib.timeout_add(
            400, self._suspend_background_game)

    def _suspend_background_game(self):
        self._io_submit(self._suspend_background_game_impl)
        return False

    def _suspend_background_game_impl(self):
        """Mute the game's Pulse/PipeWire streams without stopping its processes."""
        self._background_suspend_timer = None
        if (not self._user_requested_de_foreground or
                not self._active_game_appid):
            return False
        game_pids = self._find_launched_game_processes()
        pactl = shutil.which("pactl")
        if not pactl:
            _log("Cannot mute background game audio: pactl is unavailable")
            return False
        try:
            result = subprocess.run([pactl, "list", "sink-inputs"],
                                    capture_output=True, text=True,
                                    timeout=3, check=True)
        except Exception as exc:
            _log(f"Could not inspect background audio streams: {exc}")
            return False

        appid = str(self._active_game_appid or "")
        title_tokens = [token for token in re.findall(
            r"[a-z0-9]+", (self._active_game_name or "").lower())
                        if len(token) > 3]
        blocks = re.split(r"(?=Sink Input #\d+)", result.stdout)
        matched = []
        for block in blocks:
            id_match = re.search(r"Sink Input #(\d+)", block)
            if not id_match:
                continue
            pid_match = any(re.search(
                rf"application\.process\.id\s*=\s*\"?{pid}\"?(?:\s|$)",
                block, re.IGNORECASE) for pid in game_pids)
            title_match = bool(title_tokens and any(
                token in block.lower() for token in title_tokens))
            appid_match = bool(appid and appid in block)
            if pid_match or title_match or appid_match:
                mute_match = re.search(r"^\s*Mute:\s*(yes|no)\s*$", block,
                                       re.IGNORECASE | re.MULTILINE)
                was_muted = (mute_match.group(1).lower() == "yes"
                             if mute_match else False)
                matched.append((id_match.group(1), was_muted))

        if not matched:
            self._background_suspend_attempts += 1
            if self._background_suspend_attempts < 10:
                self._background_suspend_timer = GLib.timeout_add(
                    500, self._suspend_background_game)
            else:
                _log("No game audio stream matched for muting")
            return False

        muted = 0
        for sink_id, was_muted in matched:
            try:
                subprocess.run([pactl, "set-sink-input-mute", sink_id, "1"],
                               capture_output=True, timeout=3, check=True)
                self._background_muted_sink_inputs[sink_id] = was_muted
                muted += 1
            except Exception as exc:
                _log(f"Could not mute game audio stream {sink_id}: {exc}")
        self._background_game_suspended = False
        self._background_game_pids.clear()
        _log(f"Muted {muted} background game audio stream(s); game kept running")
        return False

    def _resume_background_audio(self):
        self._io_submit(self._resume_background_audio_impl)

    def _resume_background_audio_impl(self):
        """Restore audio for the active game, including streams recreated on resume."""
        pactl = shutil.which("pactl")
        if not pactl:
            return
        try:
            result = subprocess.run([pactl, "list", "sink-inputs"],
                                    capture_output=True, text=True,
                                    timeout=3, check=True)
        except Exception as exc:
            _log(f"Could not inspect game audio streams for restore: {exc}")
            return

        game_pids = self._find_launched_game_processes()
        appid = str(self._active_game_appid or "")
        title_tokens = [token for token in re.findall(
            r"[a-z0-9]+", (self._active_game_name or "").lower())
                        if len(token) > 3]
        blocks = re.split(r"(?=Sink Input #\d+)", result.stdout)
        current_ids = set()
        game_ids = []
        for block in blocks:
            id_match = re.search(r"Sink Input #(\d+)", block)
            if not id_match:
                continue
            sink_id = id_match.group(1)
            current_ids.add(sink_id)
            pid_match = any(re.search(
                rf"application\.process\.id\s*=\s*\"?{pid}\"?(?:\s|$)",
                block, re.IGNORECASE) for pid in game_pids)
            title_match = bool(title_tokens and any(
                token in block.lower() for token in title_tokens))
            appid_match = bool(appid and appid in block)
            if pid_match or title_match or appid_match:
                game_ids.append(sink_id)

        # A resumed game can recreate its PipeWire stream with a new ID. Such
        # streams were muted by the DE and have no saved ID, so explicitly
        # unmute them; for IDs we muted ourselves, restore their prior state.
        restored = 0
        for sink_id in game_ids:
            was_muted = self._background_muted_sink_inputs.get(sink_id, False)
            try:
                block = next((item for item in blocks
                              if re.search(rf"Sink Input #{sink_id}(?:\D|$)", item)), "")
                volume_values = [int(value) for value in re.findall(
                    r"\b(\d+)%\s*/\s*-?[\d.]+\s*dB", block,
                    re.IGNORECASE)]
                if volume_values and not any(volume_values):
                    subprocess.run([pactl, "set-sink-input-volume", sink_id,
                                    "100%"], capture_output=True,
                                   timeout=3, check=True)
                    _log(f"Game audio stream {sink_id} was at 0%; restored to 100%")
                subprocess.run([pactl, "set-sink-input-mute", sink_id,
                                "1" if was_muted else "0"],
                               capture_output=True, timeout=3, check=True)
                self._background_muted_sink_inputs.pop(sink_id, None)
                restored += 1
                _log(f"Game audio stream {sink_id} restored (muted={was_muted})")
            except Exception as exc:
                _log(f"Could not restore game audio stream {sink_id}: {exc}")

        # Drop IDs whose streams have disappeared. A short retry window catches
        # the delay between Steam raising the game and its audio stream opening.
        for sink_id in tuple(self._background_muted_sink_inputs):
            if sink_id not in current_ids:
                self._background_muted_sink_inputs.pop(sink_id, None)
        if self._active_game_appid and not game_ids:
            self._background_audio_resume_attempts += 1
            # Some Proton titles do not create their PipeWire stream until
            # the first menu finishes loading; keep checking for 40 seconds.
            if self._background_audio_resume_attempts <= 80:
                if self._background_audio_resume_timer is not None:
                    try:
                        GLib.source_remove(self._background_audio_resume_timer)
                    except Exception:
                        pass
                self._background_audio_resume_timer = GLib.timeout_add(
                    500, self._retry_background_audio_resume)
            else:
                _log("No active game audio stream found after resume retries")
        else:
            self._background_audio_resume_attempts = 0
            if self._background_audio_resume_timer is not None:
                try:
                    GLib.source_remove(self._background_audio_resume_timer)
                except Exception:
                    pass
                self._background_audio_resume_timer = None
            if restored:
                _log(f"Restored {restored} active game audio stream(s)")

    def _retry_background_audio_resume(self):
        self._background_audio_resume_timer = None
        self._resume_background_audio()
        return False

    def _resume_background_game(self):
        """Resume the game's processes after it was suspended behind the DE."""
        if not self._background_game_suspended:
            _log("Background game was not suspended; skipping SIGCONT")
            return False
        pids = set(self._background_game_pids)
        pids.update(self._find_launched_game_processes())
        resumed = 0
        for pid in pids:
            try:
                os.kill(pid, signal.SIGCONT)
                resumed += 1
            except ProcessLookupError:
                pass
            except OSError as exc:
                _log(f"Could not resume game process {pid}: {exc}")
        self._background_game_pids.clear()
        self._background_game_suspended = False
        if resumed:
            _log(f"Background game resumed ({resumed} process(es))")
        return resumed > 0

    def _schedule_home_foreground(self):
        if self._home_foreground_timer is None:
            self._home_foreground_timer = GLib.idle_add(
                self._force_home_foreground)

    def _cancel_home_foreground_enforcement(self):
        if self._home_foreground_timer is not None:
            try:
                GLib.source_remove(self._home_foreground_timer)
            except Exception:
                pass
            self._home_foreground_timer = None

    def _toggle_audio_mute(self, target):
        wpctl = shutil.which("wpctl")
        if wpctl:
            try:
                subprocess.Popen([wpctl, "set-mute", target, "toggle"],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
        self._show_toast("Audio control is unavailable")

    def _show_control_center_power_menu(self):
        self.control_center_power_open = True
        self.control_center_power_choice_idx = 0
        self.control_center_power_card.set_no_show_all(False)
        self.control_center_power_card.show_all()
        self.control_center_power_card.set_no_show_all(True)
        self._update_control_center_power_focus()

    def _move_control_center_power_choice(self, delta):
        self.control_center_power_choice_idx = (
            self.control_center_power_choice_idx + delta) % len(self.control_center_power_buttons)
        self._update_control_center_power_focus()
        self._play_sfx("PS5_Change")

    def _update_control_center_power_focus(self):
        for index, button in enumerate(self.control_center_power_buttons):
            if index == self.control_center_power_choice_idx:
                button.override_background_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.27, 0.39, 0.62, 1))
                button.override_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            else:
                button.override_background_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.10, 0.12, 0.16, 0.98))
                button.override_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.78, 0.81, 0.87, 1))

    def _on_control_center_power_choice(self, button, response):
        self.control_center_power_card.hide()
        self.control_center_power_card.set_no_show_all(True)
        self.control_center_power_open = False
        if response == 1:
            self._toggle_control_center()
            self._on_logout()
        elif response == 2:
            self._toggle_control_center()
            self._on_shutdown()

    def _load_status_notice_background(self, filename):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
        try:
            return GdkPixbuf.Pixbuf.new_from_file(path)
        except Exception as exc:
            _log(f"Status notice background load failed ({filename}): {exc}")
            return None

    def _paint_status_notice_background(self, cr, width, height, image):
        if image is None:
            return
        scaled = _scaled_pb(image, width, height)
        _set_source_pb(cr, scaled, 0, 0)
        cr.paint()

    @staticmethod
    def _paint_status_notice_icon(cr, image, x, y, width, height):
        if image is None or width <= 0 or height <= 0:
            return
        cr.save()
        cr.translate(x, y)
        cr.scale(width / image.get_width(), height / image.get_height())
        _set_source_pb(cr, image, 0, 0)
        cr.paint()
        cr.restore()

    def _draw_controller_notice(self, widget, cr):
        alloc = widget.get_allocation()
        w, h = float(alloc.width), float(alloc.height)
        if w <= 0 or h <= 0:
            return False
        self._paint_status_notice_background(
            cr, int(w), int(h), self._controller_notice_background)
        has_battery = self._controller_battery_percent is not None
        gw, gh = w * 70.0 / 256.0, h * 46.0 / 144.0
        gx = w * 59.0 / 256.0 if has_battery else (w - gw) / 2.0
        gy = h * 47.0 / 144.0 if has_battery else (h - gh) / 2.0
        self._paint_status_notice_icon(
            cr, self._controller_notice_icon, gx, gy, gw, gh)

        if has_battery:
            bx, by = w * 139.0 / 256.0, h * 65.0 / 144.0
            bw, bh = w * 53.0 / 256.0, h * 34.0 / 144.0
            self._paint_status_notice_icon(
                cr, self._battery_notice_icon, bx, by, bw, bh)
            percent = max(0, min(100, self._controller_battery_percent)) / 100.0
            bars = min(3, int(math.ceil(percent * 3)))
            cr.set_source_rgba(1, 1, 1, 1)
            bar_w, bar_h = w * 7.0 / 256.0, h * 16.0 / 144.0
            for index, source_x in enumerate((153, 164, 175)):
                if index >= bars:
                    break
                cr.rectangle(w * source_x / 256.0, h * 74.0 / 144.0,
                             bar_w, bar_h)
            cr.fill()
        return False

    def _draw_microphone_notice(self, widget, cr):
        alloc = widget.get_allocation()
        w, h = float(alloc.width), float(alloc.height)
        if w <= 0 or h <= 0:
            return False
        self._paint_status_notice_background(
            cr, int(w), int(h), self._microphone_notice_background)
        cx, cy = w * 154.0 / 256.0, h * 72.0 / 144.0
        mic_w, mic_h = w * 44.0 / 256.0, h * 64.0 / 144.0
        self._paint_status_notice_icon(
            cr, self._microphone_notice_icon,
            w * 132.0 / 256.0, h * 40.0 / 144.0, mic_w, mic_h)
        if not self._microphone_enabled:
            # Small red no-entry mark at the lower-right of the microphone.
            nr = min(w, h) * 0.075
            nx, ny = cx + mic_w * 0.78, cy + mic_h * 0.60
            cr.save()
            cr.set_source_rgba(0.95, 0.08, 0.12, 0.98)
            cr.set_line_width(max(1.5, h * 0.028))
            cr.arc(nx, ny, nr, 0, 2 * math.pi)
            cr.stroke()
            cr.move_to(nx - nr * 0.68, ny - nr * 0.68)
            cr.line_to(nx + nr * 0.68, ny + nr * 0.68)
            cr.stroke()
            cr.restore()
        return False

    def _read_controller_battery(self, device_names):
        keywords = ("controller", "gamepad", "xbox", "dualshock", "dualsense")
        for supply in glob.glob("/sys/class/power_supply/*"):
            name = os.path.basename(supply).lower()
            try:
                with open(os.path.join(supply, "type"), encoding="utf-8") as stream:
                    power_type = stream.read().strip().lower()
                if power_type != "battery" or not any(word in name for word in keywords):
                    continue
                with open(os.path.join(supply, "capacity"), encoding="utf-8") as stream:
                    return max(0, min(100, int(stream.read().strip())))
            except (OSError, ValueError):
                continue

        # UPower exposes controller batteries on some Bluetooth/HID drivers.
        upower = shutil.which("upower")
        if upower:
            try:
                devices = subprocess.run([upower, "-e"], capture_output=True,
                                         text=True, timeout=1.5, check=True).stdout.splitlines()
                for path in devices:
                    if not any(word in path.lower() for word in keywords):
                        continue
                    info = subprocess.run([upower, "-i", path], capture_output=True,
                                          text=True, timeout=1.5, check=True).stdout
                    match = re.search(r"^\s*percentage:\s*(\d+)%", info, re.MULTILINE | re.IGNORECASE)
                    if match:
                        return max(0, min(100, int(match.group(1))))
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    def _read_microphone_state(self):
        # PipeWire's wpctl reports mute state in one fast IPC call. Fall back
        # to PulseAudio only when wpctl is absent or cannot query the source.
        wpctl = shutil.which("wpctl")
        if wpctl:
            try:
                result = subprocess.run(
                    [wpctl, "get-volume", "@DEFAULT_AUDIO_SOURCE@"],
                    capture_output=True, text=True, timeout=1.2, check=True)
                return "[muted]" not in result.stdout.lower()
            except (OSError, subprocess.SubprocessError):
                pass
        pactl = shutil.which("pactl")
        if pactl:
            try:
                source = subprocess.run(
                    [pactl, "get-default-source"], capture_output=True,
                    text=True, timeout=1.2, check=True).stdout.strip()
                if source and not source.endswith(".monitor"):
                    muted = subprocess.run(
                        [pactl, "get-source-mute", source], capture_output=True,
                        text=True, timeout=1.2, check=True).stdout.lower()
                    return "mute: no" in muted
            except (OSError, subprocess.SubprocessError):
                pass
        return False

    def _refresh_status_notice_data(self):
        device_names = tuple(dev.name for dev in self._pad_devices)
        def worker():
            battery = self._read_controller_battery(device_names)
            microphone = self._read_microphone_state()
            GLib.idle_add(self._apply_status_notice_data, battery, microphone)
        threading.Thread(target=worker, name="status-notices", daemon=True).start()

    def _apply_status_notice_data(self, battery, microphone):
        self._controller_battery_percent = battery
        self._microphone_enabled = microphone
        self._microphone_state_initialized = True
        self.controller_notice.queue_draw()
        self.microphone_notice.queue_draw()
        return False

    def _show_status_notices(self, show_controller=None, show_microphone=True):
        if self._status_notice_dismiss_id is not None:
            GLib.source_remove(self._status_notice_dismiss_id)
            self._status_notice_dismiss_id = None
        self._refresh_status_notice_data()
        self.status_notice_box.show_all()
        if show_controller is None:
            show_controller = self._pad_dev is not None
        self.controller_notice.set_visible(
            bool(show_controller and self._pad_dev is not None))
        self.microphone_notice.set_visible(bool(show_microphone))
        self._status_notices_started = True
        self.status_notice_box.set_opacity(0.0)
        self._play_sfx("PS5_Peripherals")
        self._animate_status_notices(0.0, 1.0)

    def _start_microphone_state_monitor(self):
        if self._microphone_monitor_id is None:
            self._microphone_monitor_id = GLib.timeout_add(
                3000, self._poll_microphone_state)

    def _poll_microphone_state(self):
        if not self._status_notices_started or self._microphone_poll_active:
            return True
        self._microphone_poll_active = True

        def worker():
            enabled = self._read_microphone_state()
            GLib.idle_add(self._apply_polled_microphone_state, enabled)

        threading.Thread(target=worker, name="microphone-state", daemon=True).start()
        return True

    def _apply_polled_microphone_state(self, enabled):
        self._microphone_poll_active = False
        if not self._microphone_state_initialized:
            self._microphone_enabled = enabled
            self._microphone_state_initialized = True
            self.microphone_notice.queue_draw()
            return False
        if enabled != self._microphone_enabled:
            self._microphone_enabled = enabled
            self.microphone_notice.queue_draw()
            self._show_status_notices(show_controller=False, show_microphone=True)
        return False

    def _animate_status_notices(self, start_opacity, end_opacity):
        if self._status_notice_fade_id is not None:
            self.remove_tick_callback(self._status_notice_fade_id)
            self._status_notice_fade_id = None
        self._status_notice_fade_from = start_opacity
        self._status_notice_fade_to = end_opacity
        self._status_notice_fade_clock = _FrameTimer()
        self._status_notice_fade_id = self.add_tick_callback(
            self._on_status_notice_fade)

    def _on_status_notice_fade(self, _widget, frame_clock, _user_data=None):
        elapsed = self._status_notice_fade_clock.advance(frame_clock)
        progress = min(1.0, elapsed / self._status_notice_fade_duration)
        eased = _cubic_bezier_y(progress)
        opacity = (self._status_notice_fade_from +
                   (self._status_notice_fade_to - self._status_notice_fade_from) * eased)
        self.status_notice_box.set_opacity(opacity)
        if progress >= 1.0:
            self._status_notice_fade_id = None
            if self._status_notice_fade_to > 0:
                self._status_notice_dismiss_id = GLib.timeout_add_seconds(
                    4, self._begin_status_notice_fadeout)
            else:
                self.status_notice_box.hide()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _begin_status_notice_fadeout(self):
        self._status_notice_dismiss_id = None
        self._animate_status_notices(self.status_notice_box.get_opacity(), 0.0)
        return False

    def _on_controller_connected(self):
        if self._status_notices_started:
            self._show_status_notices(show_controller=True, show_microphone=False)

    def _on_controller_disconnected(self):
        if self._pad_dev is None:
            return False
        self._guide_control_center_pending = False
        self._raw_hid_capture_stop.set()
        self._raw_hid_capture_active = False
        for watch_id in self._pad_watch_ids:
            try:
                GLib.source_remove(watch_id)
            except Exception:
                pass
        for watch_id in self._capture_watch_ids:
            try:
                GLib.source_remove(watch_id)
            except Exception:
                pass
        for dev in self._pad_devices:
            try:
                dev.ungrab()
            except Exception:
                pass
            try:
                dev.close()
            except Exception:
                pass
        for dev in self._capture_devices:
            try:
                dev.close()
            except Exception:
                pass
        self._pad_devices = []
        self._pad_watch_ids = []
        self._capture_devices = []
        self._capture_watch_ids = []
        self._capture_device_codes = {}
        self._pad_dev = None
        self._pad_src = None
        self._capture_button_codes.clear()
        self.controller_notice.hide()
        self._controller_battery_percent = None
        return False

    def _monitor_gamepad_connection(self):
        if self._pad_dev is not None and not os.path.exists(self._pad_dev.path):
            _log(f"Controller input node disappeared: {self._pad_dev.path}")
            self._on_controller_disconnected()
        if self._pad_dev is None:
            try:
                self._init_gamepad()
            except Exception as exc:
                # A device can vanish between opening its event node and
                # reading capabilities. Keep the hotplug monitor alive.
                _log(f"Gamepad scan survived an input hotplug race: {exc}")
        return True

    def _pack_top_icon(self, parent, icon, spacing, circular_focus=False):
        """Add an icon inside a focusable frame in the top-right menu."""
        frame = Gtk.EventBox()
        frame.set_name("top-icon-frame")
        frame.set_visible_window(True)
        frame.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0, 0, 0, 0))
        if circular_focus:
            diameter = self._top_icon_focus_diameter
            frame.set_size_request(diameter, diameter)
            frame.set_halign(Gtk.Align.CENTER)
            frame.set_valign(Gtk.Align.CENTER)
            frame.connect("draw", self._draw_orbit_widget)
        else:
            frame.connect_after("draw", self._draw_orbit_widget)
        frame.set_margin_start(spacing)
        frame.set_margin_end(spacing)
        frame.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        frame.add(icon)
        parent.pack_start(frame, False, False, 0)
        self.top_icon_frames.append(frame)

    def _on_settings_icon_press(self, widget, event):
        # Clicking the gear highlights it; Enter/A opens its menu.
        self.tab_focus_idx = len(self.TABS) + 1
        self.tab_bar_focused = True
        self._update_tab_focus_frame()
        return True

    def _tint_pixbuf_black(self, pixbuf):
        """Create a black version of an icon while preserving its alpha mask."""
        if pixbuf is None or not pixbuf.get_has_alpha():
            return pixbuf
        width, height = pixbuf.get_width(), pixbuf.get_height()
        channels = pixbuf.get_n_channels()
        rowstride = pixbuf.get_rowstride()
        source = pixbuf.get_pixels()
        tinted = bytearray(width * height * 4)
        for y in range(height):
            for x in range(width):
                src = y * rowstride + x * channels
                dst = (y * width + x) * 4
                tinted[dst:dst + 4] = bytes((0, 0, 0, source[src + channels - 1]))
        return GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(bytes(tinted)), GdkPixbuf.Colorspace.RGB, True, 8,
            width, height, width * 4)

    def _make_icon_black(self, pixbuf):
        """Create a black version of an icon, generating alpha if missing (SVGs)."""
        if pixbuf is None:
            return None
        if pixbuf.get_has_alpha():
            return self._tint_pixbuf_black(pixbuf)
        # SVG may load without alpha — build one from luminance so the icon
        # shape shows through as black instead of a solid black square.
        width, height = pixbuf.get_width(), pixbuf.get_height()
        channels = pixbuf.get_n_channels()
        rowstride = pixbuf.get_rowstride()
        source = pixbuf.get_pixels()
        tinted = bytearray(width * height * 4)
        for y in range(height):
            for x in range(width):
                src = y * rowstride + x * channels
                r = source[src]
                g = source[src + 1]
                b = source[src + 2]
                lum = (r + g + b) / 3.0
                alpha = min(255, int(lum * 1.2))
                dst = (y * width + x) * 4
                tinted[dst:dst + 4] = bytes((0, 0, 0, alpha))
        return GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(bytes(tinted)), GdkPixbuf.Colorspace.RGB, True, 8,
            width, height, width * 4)

    def _create_content(self, parent):
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(200)
        self.stack.add_named(self._create_games_page(), "games")
        self.stack.add_named(self._create_apps_page(), "apps")
        self.stack.add_named(self._create_home_apps_page(), "home_apps")
        self.stack.add_named(self._create_settings_page(), "settings")
        self.stack.add_named(self._create_all_games_page(), "all_games")
        parent.pack_start(self.stack, True, True, 0)

    def _create_games_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        page.set_hexpand(True)
        page.set_vexpand(True)

        # Cairo carousel: conveyor belt drawn with Cairo, full control
        self.carousel = Gtk.DrawingArea()
        self.carousel.set_hexpand(True)
        # Keep the belt in a fixed vertical lane. Letting this DrawingArea
        # expand makes its apparent position depend on the selected game's
        # lower information panel and can shift the whole row on edge items.
        self.carousel.set_vexpand(False)
        self.carousel.set_valign(Gtk.Align.START)
        self.carousel.set_margin_top(self._sh_pct(7))
        self.carousel.set_size_request(-1, self._sw_pct(15))
        self.carousel.connect("draw", self._on_carousel_draw)
        page.pack_start(self.carousel, False, False, 0)

        # ---- Selected game info overlay (bottom-left) ----
        self.info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                spacing=self._font_px(10))
        self.info_box.set_halign(Gtk.Align.START)
        self.info_box.set_valign(Gtk.Align.END)
        self.info_box.set_margin_start(self._sw_pct(10))
        self._info_box_base_margin_bottom = self._sh_pct(4)
        self._info_box_start_offset = self._sh_pct(1.5)
        self.info_box.set_margin_bottom(
            self._info_box_base_margin_bottom + self._info_box_start_offset)
        self.info_box.set_opacity(0.0)

        # Title art (stylized logo image above the title text)
        self.title_art = Gtk.Image()
        self.title_art.set_valign(Gtk.Align.START)
        self.title_art.set_hexpand(False)
        self.info_box.pack_start(self.title_art, False, False, self._font_px(6))

        self.game_subtitle = Gtk.Label(label="")
        self.game_subtitle.set_halign(Gtk.Align.CENTER)
        self.game_subtitle.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.75, 0.78, 0.84, 1.0))
        self.game_subtitle.set_name("game-subtitle")
        self.info_box.pack_start(self.game_subtitle, False, False, self._font_px(4))

        # Play button (PS5 style: pill-shaped, gray-tint semi-transparent)
        self.play_box = Gtk.EventBox()
        self.play_box.set_size_request(self._sw_pct(20), self._sh_pct(7))
        self.play_box.set_name("play-button")
        self.play_box.set_valign(Gtk.Align.CENTER)
        self.play_box.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
        self.play_box.set_events(Gdk.EventMask.BUTTON_PRESS_MASK |
                                 Gdk.EventMask.BUTTON_RELEASE_MASK |
                                 Gdk.EventMask.ENTER_NOTIFY_MASK |
                                 Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.play_box.connect("button-press-event", self._on_play_button_press)
        self.play_btn = Gtk.Label(label="Play")
        self.play_btn.set_halign(Gtk.Align.CENTER)
        self.play_btn.set_name("play-label")
        self.play_box.add(self.play_btn)

        # Play + more options container
        self.play_container = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                      spacing=self._font_px(10))
        self.play_container.set_halign(Gtk.Align.CENTER)
        self.play_container.set_valign(Gtk.Align.CENTER)
        self.play_container.pack_start(self.play_box, False, False, 0)

        # More options button (three dots)
        self.more_box = Gtk.EventBox()
        self.more_box.set_size_request(self._sh_pct(7), self._sh_pct(7))
        self.more_box.set_name("more-button")
        self.more_box.set_valign(Gtk.Align.CENTER)
        self.more_box.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
        self.more_box.set_events(Gdk.EventMask.BUTTON_PRESS_MASK |
                                 Gdk.EventMask.BUTTON_RELEASE_MASK |
                                 Gdk.EventMask.ENTER_NOTIFY_MASK |
                                 Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.more_box.connect("button-press-event", self._on_more_button_press)
        self.more_btn = Gtk.Label(label="...")
        self.more_btn.set_halign(Gtk.Align.CENTER)
        self.more_btn.set_valign(Gtk.Align.CENTER)
        self.more_btn.set_justify(Gtk.Justification.CENTER)
        self.more_btn.set_alignment(0.5, 0.5)
        self.more_btn.set_name("more-label")
        self.more_box.add(self.more_btn)
        self.play_container.pack_start(self.more_box, False, False, 0)

        self.info_box.pack_start(self.play_container, False, False, self._font_px(14))

        page.pack_end(self.info_box, False, False, 0)

        self._update_game_info()
        self._set_play_button_highlight(False)
        return page

    def _create_apps_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)

        grid = Gtk.Grid()
        grid.set_column_spacing(self._sw_pct(2.0))
        grid.set_row_spacing(self._sh_pct(2.4))
        grid.set_column_homogeneous(True)
        grid.set_row_homogeneous(False)
        grid.set_margin_start(self._sw_pct(6))
        grid.set_margin_top(self._sh_pct(4))
        grid.set_margin_end(self._sw_pct(6))
        grid.set_margin_bottom(self._sh_pct(5))
        self.app_grid = grid
        self.app_scrolled = scrolled
        scrolled.connect("scroll-event", self._on_inverted_scroll)

        usable_width = self._sw * 0.88
        target_tile_width = self._sw * 0.15
        cols = max(3, min(6, int(usable_width / target_tile_width)))
        self._app_cols = cols
        self.app_tiles = []
        self._app_animation_source = None
        self._app_page_build_source = None
        self._app_tile_build_index = 0
        self._apps_loading_label = None
        if self.apps:
            gaps = self._sw_pct(2.0) * (cols - 1)
            self._app_tile_width = max(
                self._sw_pct(12), int((usable_width - gaps) / cols))
            self._apps_loading_label = Gtk.Label(label="Loading applications…")
            self._apps_loading_label.set_margin_top(self._sh_pct(10))
            self._apps_loading_label.set_halign(Gtk.Align.CENTER)
            self._apps_loading_label.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            grid.attach(self._apps_loading_label, 0, 0, cols, 1)
        else:
            lbl = Gtk.Label(label="No applications found")
            lbl.set_margin_top(self._sh_pct(10))
            lbl.set_halign(Gtk.Align.CENTER)
            lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            grid.attach(lbl, 0, 0, cols, 1)

        scrolled.add(grid)
        page.pack_start(scrolled, True, True, 0)
        return page

    def _create_all_games_page(self):
        """Hidden page (no top-bar tab) listing every installed game in a grid.

        Reached only through the Game Library tile on the Games carousel.
        """
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        page.set_hexpand(True)
        page.set_vexpand(True)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)

        grid = Gtk.Grid()
        grid.set_column_spacing(self._sw_pct(2.0))
        grid.set_row_spacing(self._sh_pct(2.4))
        grid.set_column_homogeneous(True)
        grid.set_row_homogeneous(False)
        grid.set_margin_start(self._sw_pct(6))
        grid.set_margin_top(self._sh_pct(4))
        grid.set_margin_end(self._sw_pct(6))
        grid.set_margin_bottom(self._sh_pct(5))
        self.all_games_scrolled = scrolled
        scrolled.connect("scroll-event", self._on_inverted_scroll)
        self.all_games_grid = grid

        usable_width = self._sw * 0.88
        target_tile_width = self._sw * 0.15
        cols = max(3, min(6, int(usable_width / target_tile_width)))
        gaps = self._sw_pct(2.0) * (cols - 1)
        self._all_games_cols = cols
        # Padding around each tile's art so the orbit border sits just outside
        # it, like on the carousel, instead of being clipped to the tile.
        self._all_games_tile_pad = self._car_ring_off + self._font_px(3)
        self._all_games_tile_w = max(
            self._sw_pct(12),
            int((usable_width - gaps) / cols) - 2 * self._all_games_tile_pad)
        self.all_games = []
        self.all_games_sel = 0
        self.all_game_tiles = []
        self._populate_all_games_grid(list_steam_games())

        scrolled.add(grid)
        page.pack_start(scrolled, True, True, 0)
        return page

    def _populate_all_games_grid(self, games):
        """(Re)build the All Games grid from a fresh list of installed games."""
        grid = self.all_games_grid
        for child in grid.get_children():
            grid.remove(child)
        games = sorted(games, key=lambda g: g["name"].casefold())
        self.all_games = games
        self.all_game_tiles = []
        cols = self._all_games_cols
        tile_w = self._all_games_tile_w

        if not games:
            lbl = Gtk.Label(label="No games found")
            lbl.set_margin_top(self._sh_pct(10))
            lbl.set_halign(Gtk.Align.CENTER)
            lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            grid.attach(lbl, 0, 0, cols, 1)
            lbl.show()
            return

        label = Gtk.Label(label=f"All Games ({len(games)})")
        label.set_margin_top(self._sh_pct(2))
        label.set_halign(Gtk.Align.CENTER)
        label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        grid.attach(label, 0, 0, cols, 1)
        label.show()

        for i, game in enumerate(games):
            tile = GameTile(game, tile_w, tile_w, selected=False,
                            shell=self, ring=False,
                            pad=self._all_games_tile_pad)
            tile.set_halign(Gtk.Align.CENTER)
            tile.set_valign(Gtk.Align.START)
            tile.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
            tile.connect("button-press-event", self._on_all_game_tile_press, i)
            tile.connect_after("draw", self._draw_all_game_tile_orbit)
            grid.attach(tile, i % cols, 1 + i // cols, 1, 1)
            tile.show()
            self.all_game_tiles.append(tile)

    def _open_all_games(self):
        """Open the hidden All Games page from the Game Library tile."""
        self.play_btn_focused = False
        self.more_btn_focused = False
        self._set_play_button_highlight(False)
        self._set_more_button_highlight(False)
        self.all_games_sel = 0
        self._populate_all_games_grid(list_steam_games())
        self._set_tab(3)
        self.all_games_scrolled.get_vadjustment().set_value(0)
        self._refresh_all_games_selection()

    def _draw_all_game_tile_orbit(self, widget, cr):
        """Same animated orbit border as the carousel, hugging the art edge."""
        if not HAVE_CAIRO or not getattr(widget, "selected", False):
            return False
        off = self._car_ring_off
        pad = widget.pad
        self._paint_orbit_border(
            cr, pad - off, pad - off,
            widget.tile_w + 2 * off, widget.tile_h + 2 * off,
            self._font_px(14),
            max(self._car_ring_w, self._font_px(1)) * 1.6)
        return False

    def _on_all_game_tile_press(self, widget, event, index):
        """Launch a game from the All Games grid and promote to carousel."""
        if event.button != 1:
            return False
        if index >= len(self.all_games):
            return False
        game = self.all_games[index]
        self.all_games_sel = index
        self._refresh_all_games_selection()
        self._play_sfx("PS5_Select")
        self._launch_all_games_game(game)
        return True

    def _launch_all_games_game(self, game):
        """Launch a game from the All Games page and promote it to the
        front of the carousel."""
        appid = str(game.get('appid') or "")
        _log(f"Launch from All Games: {game['name']} (appid={appid})")

        # Promote to front of carousel
        if appid and self.games:
            before = [g.get('appid') for g in self.games]
            if any(g.get('appid') == appid for g in self.games):
                self._move_to_front(self.games, 'appid', appid)
            else:
                self.games.insert(0, dict(game))
            self.games = self._trim_games_list(self.games)
            if [g.get('appid') for g in self.games] != before:
                self.gsel = 0
                self._refresh_selection()
                self._save_game_order()
                self._load_carousel_pixbufs()

        # Launch the game
        self._ensure_open_application_slot()
        self._user_requested_de_foreground = False
        self._active_game_appid = appid
        self._active_game_name = game.get("name", "")
        self._update_play_button_label()
        self._show_launch_cover(game)
        self._opened_application_sequence += 1
        game_record = {
            "id": self._opened_application_sequence,
            "kind": "game", "name": self._active_game_name,
            "appid": appid,
            "opened_at": time.monotonic(),
            "pre_pids": set(self._launch_pre_procs),
            "pids": set(), "ever_seen": False,
            "last_seen": time.monotonic(),
        }
        game_record["last_foreground"] = time.monotonic()
        self._opened_applications.append(game_record)
        self._front_record_id = game_record["id"]
        self._set_shell_layer("bottom")
        self.set_keep_above(False)
        self._ungrab_gamepad()
        steam_pid = self._find_steam_pid()
        if steam_pid is not None:
            self._wake_steam_process(steam_pid)
        try:
            subprocess.Popen(
                ["steam", "-silent", "-applaunch", appid],
                env=_gpu_offload_env(), stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            _log(f"Launch command sent: {appid}")
        except Exception as e:
            _log(f"Launch failed: {e}")
        self._resume_background_audio()
        self._schedule_promote(appid=appid)

    def _refresh_all_games_selection(self):
        """Move the orbit selection border to the selected All Games tile."""
        for i, tile in enumerate(self.all_game_tiles):
            tile.selected = (i == self.all_games_sel and
                             not self.tab_bar_focused)
            tile.queue_draw()
        self._scroll_all_games_to_selection()

    def _scroll_all_games_to_selection(self):
        if not self.all_game_tiles or self.all_games_sel >= len(self.all_game_tiles):
            return
        adj = self.all_games_scrolled.get_vadjustment()
        if self.all_games_sel < self._all_games_cols:
            adj.set_value(0)  # first row: show the header too
            return
        tile = self.all_game_tiles[self.all_games_sel]
        grid = self.all_games_grid
        pos = tile.translate_coordinates(grid, 0, 0)
        if pos is None:
            return
        top = pos[1] + grid.get_margin_top()
        bottom = top + tile.get_allocated_height()
        pad = self._sh_pct(3)
        view_top = adj.get_value()
        view_h = adj.get_page_size()
        if top - pad < view_top:
            adj.set_value(max(0, top - pad))
        elif bottom + pad > view_top + view_h:
            adj.set_value(bottom + pad - view_h)

    def _start_app_tile_build(self):
        if (self._app_page_build_source is None and
                self._app_tile_build_index < len(self.apps)):
            self._app_page_build_source = GLib.timeout_add(
                8,
                self._build_next_app_tile)

    def _build_next_app_tile(self):
        """Create one app tile per idle turn so input and rendering stay responsive."""
        if self.tab != 1:
            self._app_page_build_source = None
            return False
        index = self._app_tile_build_index
        if index >= len(self.apps):
            self._app_page_build_source = None
            return False
        app = self.apps[index]
        if self._apps_loading_label is not None:
            self.app_grid.remove(self._apps_loading_label)
            self._apps_loading_label = None
        tile = self._create_app_tile(app, index == self.asel)
        tile._app = app  # the tile, not a list index, decides what launches
        tile.set_size_request(self._app_tile_width, self._app_tile_width)
        tile.set_hexpand(True)
        tile.set_halign(Gtk.Align.FILL)
        tile.connect("button-press-event", self._on_app_tile_press, index)
        self.app_grid.attach(tile, index % self._app_cols,
                             index // self._app_cols, 1, 1)
        tile.show_all()
        self.app_tiles.append(tile)
        self._app_tile_build_index = index + 1
        if self._app_tile_build_index >= len(self.apps):
            self._app_page_build_source = None
            return False
        # Pace construction across frames instead of letting idle callbacks
        # drain the entire app list in one uninterrupted main-loop pass.
        self._app_page_build_source = GLib.timeout_add(
            8, self._build_next_app_tile)
        return False

    def _create_app_tile(self, app, selected):
        tile = Gtk.EventBox()
        tile.set_name("app-tile")
        tile.connect_after("draw", self._draw_orbit_widget)
        tile.set_visible_window(True)
        tile.set_events(Gdk.EventMask.BUTTON_PRESS_MASK)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        spacing=self._font_px(10))
        inner.set_halign(Gtk.Align.CENTER)
        inner.set_valign(Gtk.Align.CENTER)
        inner.set_margin_start(self._font_px(10))
        inner.set_margin_end(self._font_px(10))
        inner.set_margin_top(self._font_px(10))
        inner.set_margin_bottom(self._font_px(10))

        # Load themed and file-based icons at display resolution to avoid the
        # soft, upscaled 48px icons that made the previous tiles look blurry.
        icon_name = app.get('icon')
        img = None
        if icon_name:
            try:
                icon_px = min(self._font_px(92), self._sw_pct(5.2))
                if os.path.isfile(icon_name):
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        icon_name, icon_px, icon_px, True)
                else:
                    theme = Gtk.IconTheme.get_default()
                    pb = theme.load_icon(
                        icon_name, icon_px, Gtk.IconLookupFlags.FORCE_SIZE)
                img = Gtk.Image.new_from_pixbuf(pb)
            except Exception:
                img = None
        if img is None:
            img = Gtk.Image.new_from_icon_name("application-x-executable",
                                               Gtk.IconSize.DIALOG)
            img.set_pixel_size(self._font_px(76))
        img.set_halign(Gtk.Align.CENTER)
        inner.pack_start(img, False, False, 0)

        lbl = Gtk.Label(label=app['name'])
        lbl.set_halign(Gtk.Align.CENTER)
        lbl.set_justify(Gtk.Justification.CENTER)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(22)
        lbl.set_line_wrap(True)
        lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        inner.pack_start(lbl, False, False, 0)
        tile.add(inner)

        if selected and not self.tab_bar_focused:
            tile.get_style_context().add_class("selected")
        return tile

    def _selected_app(self):
        """The app shown in the highlighted tile (falls back to the list)."""
        tiles = getattr(self, "app_tiles", [])
        if 0 <= self.asel < len(tiles):
            app = getattr(tiles[self.asel], "_app", None)
            if app is not None:
                return app
        if 0 <= self.asel < len(self.apps):
            return self.apps[self.asel]
        return None

    def _sync_app_tiles_to_order(self):
        """Make the grid follow self.apps after the list was reordered."""
        tiles = getattr(self, "app_tiles", [])
        by_app = {id(getattr(t, "_app", None)): t for t in tiles}
        complete = (len(tiles) == len(self.apps) and
                    all(id(a) in by_app for a in self.apps))
        for tile in tiles:
            self.app_grid.remove(tile)
        if complete:
            self.app_tiles = [by_app[id(a)] for a in self.apps]
            for i, tile in enumerate(self.app_tiles):
                self.app_grid.attach(tile, i % self._app_cols,
                                     i // self._app_cols, 1, 1)
        else:
            # Grid only partly built: start over so tiles match the new order.
            self.app_tiles = []
            self._app_tile_build_index = 0
            if self.tab == 1:
                self._start_app_tile_build()

    def _on_app_tile_press(self, _widget, event, index):
        if event.button != 1:
            return False
        try:
            index = self.app_tiles.index(_widget)
        except ValueError:
            pass
        self.asel = index
        self._refresh_app_selection()
        self._play_sfx("PS5_Select")
        self._launch_app()
        return True

    def _animate_apps_in(self):
        """Stagger a short fade and upward settle as the Apps page appears."""
        if self._app_animation_source is not None:
            try:
                self.remove_tick_callback(self._app_animation_source)
            except Exception:
                pass
            self._app_animation_source = None
        tiles = getattr(self, "app_tiles", [])
        if not tiles:
            return
        started = time.monotonic()
        stagger = 0.018
        duration = 0.24
        for tile in tiles:
            tile.set_opacity(0.0)

        def frame(_widget, frame_clock, _user_data=None):
            elapsed = frame_clock.get_frame_time() / 1_000_000.0 - started
            complete = True
            for index, tile in enumerate(tiles):
                progress = max(0.0, min(1.0, (elapsed - index * stagger) / duration))
                eased = 1.0 - (1.0 - progress) ** 3
                tile.set_opacity(eased)
                if progress < 1.0:
                    complete = False
            if complete:
                self._app_animation_source = None
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        self._app_animation_source = self.add_tick_callback(frame)

    def _refresh_app_selection(self):
        """Move the white selection frame to the selected application tile."""
        for i, tile in enumerate(getattr(self, "app_tiles", [])):
            ctx = tile.get_style_context()
            if i == self.asel and not self.tab_bar_focused:
                ctx.add_class("selected")
            else:
                ctx.remove_class("selected")
            tile.queue_draw()
        self._scroll_apps_to_selection()

    def _scroll_apps_to_selection(self):
        """Keep the selected app tile inside the visible part of the grid."""
        tiles = getattr(self, "app_tiles", [])
        if not tiles or self.asel >= len(tiles):
            return
        adj = self.app_scrolled.get_vadjustment()
        if self.asel < self._app_cols:
            adj.set_value(0)  # first row: show the top margin too
            return
        tile = tiles[self.asel]
        grid = self.app_grid
        pos = tile.translate_coordinates(grid, 0, 0)
        if pos is None:
            return
        top = pos[1] + grid.get_margin_top()
        bottom = top + tile.get_allocated_height()
        pad = self._sh_pct(3)
        view_top = adj.get_value()
        view_h = adj.get_page_size()
        if top - pad < view_top:
            adj.set_value(max(0, top - pad))
        elif bottom + pad > view_top + view_h:
            adj.set_value(bottom + pad - view_h)

    def _build_settings_data(self):
        return [
            {"name": "Display", "options": [
                {"label": "Display Scale", "get": self._get_scale_label,
                 "cb": self._open_scale_dropdown,
                 "cb_backward": self._open_scale_dropdown,
                 "dropdown": True},
                {"label": "GPU", "get": self._get_gpu_label,
                 "cb": self._on_gpu_changed,
                 "cb_backward": self._on_gpu_changed_backward},
                {"label": "Menu Font Size", "get": self._get_menu_font_size_label,
                 "cb": self._on_menu_font_size_changed,
                 "cb_backward": self._on_menu_font_size_changed_backward},
                {"label": "Menu Font Weight", "get": self._get_menu_font_weight_label,
                 "cb": self._on_menu_font_weight_changed,
                 "cb_backward": self._on_menu_font_weight_changed_backward},
            ]},
            {"name": "System", "options": [
                {"label": "Log Out", "get": lambda: "",
                 "cb": self._on_logout, "action": True},
                {"label": "Shut Down", "get": lambda: "",
                 "cb": self._on_shutdown, "action": True},
            ]},
            {"name": "About", "options": [
                {"label": "Console DE", "get": lambda: "PS5 Shell 1.0",
                 "cb": None},
                {"label": "Installed Build", "get": self._get_installed_build_label,
                 "cb": None},
                {"label": "Check for Updates", "get": lambda: self._update_check_status,
                 "cb": self._check_for_updates, "action": True},
                {"label": "Resolution",
                 "get": lambda: f"{self._sw}×{self._sh}", "cb": None},
            ]},
            {"name": "Performance", "options": [
                {"label": "System CPU Usage", "get": self._get_system_cpu_label,
                 "cb": None},
                {"label": "System Memory", "get": self._get_system_memory_label,
                 "cb": None},
                {"label": "Process Memory Details", "get": lambda: "Open",
                 "cb": self._show_process_memory_details, "action": True},
                {"label": "DE Process CPU", "get": self._get_shell_cpu_label,
                 "cb": None},
                {"label": "DE Process Memory", "get": self._get_shell_memory_label,
                 "cb": None},
                {"label": "Process ID", "get": lambda: str(os.getpid()),
                 "cb": None},
            ]},
        ]

    def _read_installed_commit(self):
        path = os.path.expanduser("~/.config/console-de/install_commit")
        try:
            with open(path, encoding="ascii") as version_file:
                commit = version_file.read().strip().lower()
            if re.fullmatch(r"[0-9a-f]{40}", commit):
                return commit
        except OSError:
            pass
        return None

    def _get_installed_build_label(self):
        return self._installed_commit[:7] if self._installed_commit else "Unknown"

    def _check_for_updates(self):
        if self._update_check_running:
            return
        if not self._installed_commit:
            self._update_check_status = "Reinstall to record build"
            self._refresh_update_status_row()
            return

        self._update_check_running = True
        self._update_check_status = "Checking…"
        self._refresh_update_status_row()
        installed_commit = self._installed_commit

        def check_worker():
            try:
                from urllib.request import Request, urlopen
                url = ("https://api.github.com/repos/beastzy/PS5-Shell/compare/"
                       f"{installed_commit}...main")
                request = Request(url, headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "PS5-Shell-update-check",
                    "X-GitHub-Api-Version": "2022-11-28",
                })
                with urlopen(request, timeout=8) as response:
                    result = json.loads(response.read().decode("utf-8"))
                relation = result.get("status")
                newer = int(result.get("ahead_by", 0))
                latest = result.get("head", {}).get("sha", "")[:7]
                if relation == "identical":
                    message = f"Up to date · {latest}"
                elif relation == "ahead" and newer:
                    message = f"{newer} newer commit{'s' if newer != 1 else ''} · {latest}"
                elif relation == "behind":
                    message = f"Installed build is newer · {latest}"
                elif relation == "diverged":
                    message = f"Build differs from main · {latest}"
                elif newer:
                    message = f"{newer} newer commit{'s' if newer != 1 else ''} · {latest}"
                else:
                    message = f"Up to date · {latest}"
            except Exception as exc:
                _log(f"Update check failed: {exc}")
                message = "Check failed · try again"
            GLib.idle_add(self._finish_update_check, message)

        threading.Thread(target=check_worker, daemon=True,
                         name="console-de-update-check").start()

    def _finish_update_check(self, message):
        self._update_check_running = False
        self._update_check_status = message
        self._refresh_update_status_row()
        return False

    def _refresh_update_status_row(self):
        for row in getattr(self, "settings_rows", []):
            label = row["label"].get_text()
            if label == "Check for Updates":
                row["value_label"].set_text(self._update_check_status)
            elif label == "Installed Build":
                row["value_label"].set_text(self._get_installed_build_label())

    def _create_settings_page(self):
        self.settings_data = self._build_settings_data()
        self.settings_cat = 0
        self.settings_opt = 0
        self.settings_pane = 0  # 0 = categories, 1 = options

        page = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                       spacing=self._sw_pct(3))
        page.set_margin_start(self._sw_pct(5))
        page.set_margin_top(self._sh_pct(3))
        page.set_margin_end(self._sw_pct(5))

        # Left: category list
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        left.set_size_request(self._sw_pct(22), -1)

        self.cat_rows = []
        for cat in self.settings_data:
            row = Gtk.EventBox()
            row.set_name("settings-item")
            row.connect_after("draw", self._draw_orbit_widget)
            row.set_size_request(-1, self._sh_pct(6))
            lbl = Gtk.Label(label=cat["name"])
            lbl.set_halign(Gtk.Align.START)
            lbl.set_margin_start(self._font_px(16))
            lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            row.add(lbl)
            row.connect("button-press-event", self._on_cat_clicked)
            left.pack_start(row, False, False, self._font_px(2))
            self.cat_rows.append(row)
        page.pack_start(left, False, False, 0)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        page.pack_start(sep, False, False, 0)

        # Right: options for the selected category
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        spacing=self._font_px(4))
        right.set_hexpand(True)
        self.options_box = right
        page.pack_start(right, True, True, 0)

        self._rebuild_options()
        return page

    def _rebuild_options(self):
        for child in self.options_box.get_children():
            self.options_box.remove(child)
        self.settings_rows = []
        cat = self.settings_data[self.settings_cat]
        for opt in cat["options"]:
            self._add_setting_row(self.options_box, opt["label"],
                                  opt["get"](), opt["cb"],
                                  opt.get("action", False),
                                  dropdown=opt.get("dropdown", False))
        if self.settings_opt >= len(self.settings_rows):
            self.settings_opt = 0
        self._refresh_settings_highlight()
        self.options_box.show_all()
        self._sync_settings_stats_timer()

    def _get_shell_cpu_label(self):
        return f"{self._settings_stats_cpu_percent:.1f}%"

    def _get_shell_memory_label(self):
        if self._settings_stats_rss_mb is None:
            return "-- MB"
        return f"{self._settings_stats_rss_mb:.1f} MB"

    def _get_system_cpu_label(self):
        if self._settings_system_cpu_percent is None:
            return "Measuring..."
        return f"{self._settings_system_cpu_percent:.1f}%"

    def _get_system_memory_label(self):
        if self._settings_system_memory is None:
            return "-- / -- GB"
        used_gb, total_gb, percent = self._settings_system_memory
        return f"{used_gb:.1f}/{total_gb:.1f} GB ({percent:.0f}%)"

    def _read_top_process_memory(self, limit=18):
        """Return the largest resident processes owned by this login user."""
        page_size = os.sysconf("SC_PAGE_SIZE")
        processes = []
        try:
            proc_entries = os.scandir("/proc")
        except OSError:
            return processes
        with proc_entries:
            for entry in proc_entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                proc_path = entry.path
                try:
                    if os.stat(proc_path).st_uid != os.getuid():
                        continue
                    with open(os.path.join(proc_path, "statm"), "r") as statm:
                        fields = statm.read().split()
                    resident_mb = int(fields[1]) * page_size / (1024 * 1024)
                    if resident_mb < 1.0:
                        continue
                    with open(os.path.join(proc_path, "comm"), "r") as comm_file:
                        name = comm_file.read().strip() or "unknown process"
                    processes.append((resident_mb, pid, name))
                except (OSError, ValueError, IndexError):
                    # Processes can exit while /proc is being sampled.
                    continue
        return sorted(processes, reverse=True)[:limit]

    def _start_process_logging(self):
        """Create a visible per-session CSV log of all /proc processes."""
        log_dir = os.path.join(
            HOME, "Documents", "Console DE", "Process Logs")
        try:
            os.makedirs(log_dir, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
            self._process_log_path = os.path.join(
                log_dir, f"console-de-processes-{stamp}.csv")
            with open(self._process_log_path, "w", newline="",
                      encoding="utf-8") as log_file:
                writer = csv.writer(log_file)
                writer.writerow([
                    "timestamp", "pid", "parent_pid", "uid", "state",
                    "resident_memory_mb", "process_name"])
            self._process_log_scan_active = False
            self._append_process_log_snapshot()
            self._process_log_timer_id = GLib.timeout_add_seconds(
                30, self._append_process_log_snapshot)
            _log(f"Process snapshots are being logged to {self._process_log_path}")
        except OSError as exc:
            self._process_log_path = None
            _log(f"Could not start process logging: {exc}")

    def _append_process_log_snapshot(self):
        """Collect a complete process snapshot off the GTK thread."""
        if not self._process_log_path:
            return False
        if self._process_log_scan_active:
            return True
        self._process_log_scan_active = True
        log_path = self._process_log_path

        def collect_and_write():
            rows = []
            page_size = os.sysconf("SC_PAGE_SIZE")
            try:
                proc_entries = os.scandir("/proc")
                with proc_entries:
                    for entry in proc_entries:
                        if not entry.name.isdigit():
                            continue
                        try:
                            proc_path = entry.path
                            with open(os.path.join(proc_path, "stat"), "r") as stat_file:
                                stat_text = stat_file.read()
                            close_paren = stat_text.rfind(")")
                            stat_fields = stat_text[close_paren + 2:].split()
                            state = stat_fields[0]
                            parent_pid = int(stat_fields[1])
                            with open(os.path.join(proc_path, "status"), "r") as status_file:
                                uid_line = next(
                                    line for line in status_file
                                    if line.startswith("Uid:"))
                            uid = int(uid_line.split()[1])
                            with open(os.path.join(proc_path, "statm"), "r") as statm_file:
                                resident_pages = int(statm_file.read().split()[1])
                            with open(os.path.join(proc_path, "comm"), "r") as comm_file:
                                name = comm_file.read().strip()
                            rss_mb = resident_pages * page_size / (1024 * 1024)
                            rows.append((entry.name, parent_pid, uid, state,
                                         f"{rss_mb:.2f}", name))
                        except (OSError, ValueError, IndexError, StopIteration):
                            continue
                timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                with open(log_path, "a", newline="", encoding="utf-8") as log_file:
                    writer = csv.writer(log_file)
                    writer.writerows((timestamp, *row) for row in rows)
            except OSError as exc:
                _log(f"Could not collect process log snapshot: {exc}")
            finally:
                self._process_log_scan_active = False

        threading.Thread(target=collect_and_write, name="process-snapshot",
                         daemon=True).start()
        return True

    def _show_process_memory_details(self):
        """Show an on-screen, refreshable view of this login's memory use."""
        dialog = Gtk.Dialog(
            title="Memory Use",
            transient_for=self,
            flags=Gtk.DialogFlags.MODAL | Gtk.DialogFlags.DESTROY_WITH_PARENT)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(self._sw_pct(58), self._sh_pct(72))
        dialog.set_position(Gtk.WindowPosition.CENTER_ON_PARENT)

        content = dialog.get_content_area()
        content.set_spacing(self._font_px(8))
        content.set_margin_start(self._sw_pct(2))
        content.set_margin_end(self._sw_pct(2))
        content.set_margin_top(self._sh_pct(2))
        content.set_margin_bottom(self._sh_pct(1))

        summary = Gtk.Label()
        summary.set_halign(Gtk.Align.START)
        summary.set_line_wrap(True)
        summary.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        content.pack_start(summary, False, False, 0)

        heading = Gtk.Label(label="Largest processes for this login")
        heading.set_halign(Gtk.Align.START)
        heading.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.75, 0.82, 1, 1))
        content.pack_start(heading, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.connect("scroll-event", self._on_inverted_scroll)
        process_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=self._font_px(3))
        scroll.add(process_box)
        content.pack_start(scroll, True, True, 0)

        note = Gtk.Label(label=(
            "This on-screen list shows apps running under your login. The saved "
            "session log also records all readable processes, including system services."))
        note.set_halign(Gtk.Align.START)
        note.set_line_wrap(True)
        note.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.68, 0.7, 0.75, 1))
        content.pack_start(note, False, False, 0)

        if self._process_log_path:
            log_location = Gtk.Label(label=(
                f"Full session process log (all readable processes, every 30 seconds):\n"
                f"{self._process_log_path}"))
            log_location.set_halign(Gtk.Align.START)
            log_location.set_line_wrap(True)
            log_location.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0.68, 0.7, 0.75, 1))
            content.pack_start(log_location, False, False, 0)

        def refresh_process_view():
            self._read_shell_resource_usage()
            if self._settings_system_memory:
                used, total, percent = self._settings_system_memory
                available = max(0.0, total - used)
                summary.set_text(
                    f"System memory in use: {used:.1f} GB of {total:.1f} GB "
                    f"({percent:.0f}%)  •  Available: {available:.1f} GB")
            else:
                summary.set_text("System memory: unavailable")
            for child in process_box.get_children():
                process_box.remove(child)
            processes = self._read_top_process_memory()
            if not processes:
                empty = Gtk.Label(label="No readable user processes found.")
                empty.set_halign(Gtk.Align.START)
                process_box.pack_start(empty, False, False, 0)
            else:
                for rss_mb, pid, name in processes:
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
                    process_label = Gtk.Label(label=f"{name}  (PID {pid})")
                    process_label.set_halign(Gtk.Align.START)
                    process_label.set_ellipsize(Pango.EllipsizeMode.END)
                    process_label.set_xalign(0)
                    memory_label = Gtk.Label(label=f"{rss_mb:.0f} MB")
                    memory_label.set_halign(Gtk.Align.END)
                    memory_label.set_xalign(1)
                    row.pack_start(process_label, True, True, 0)
                    row.pack_end(memory_label, False, False, self._sw_pct(1))
                    process_box.pack_start(row, False, False, 0)
            process_box.show_all()
            return True

        refresh_process_view()
        refresh_id = GLib.timeout_add_seconds(5, refresh_process_view)
        content.show_all()
        dialog.run()
        try:
            GLib.source_remove(refresh_id)
        except Exception:
            pass
        dialog.destroy()

    def _sync_settings_stats_timer(self):
        performance_open = bool(
            getattr(self, "tab", None) == 2 and
            getattr(self, "settings_data", None) and
            self.settings_data[self.settings_cat]["name"] == "Performance")
        if performance_open:
            self._read_shell_resource_usage()
            if self._settings_stats_timer_id is None:
                self._settings_stats_timer_id = GLib.timeout_add(
                    1000, self._poll_shell_resource_usage)
        elif self._settings_stats_timer_id is not None:
            try:
                GLib.source_remove(self._settings_stats_timer_id)
            except Exception:
                pass
            self._settings_stats_timer_id = None

    def _read_shell_resource_usage(self):
        """Sample this DE process's CPU share and resident memory from procfs."""
        now_wall = time.monotonic()
        now_cpu = time.process_time()
        elapsed = now_wall - self._settings_stats_last_wall
        if elapsed > 0:
            self._settings_stats_cpu_percent = max(
                0.0, (now_cpu - self._settings_stats_last_cpu) / elapsed * 100.0)
        self._settings_stats_last_wall = now_wall
        self._settings_stats_last_cpu = now_cpu
        try:
            with open("/proc/self/statm", "r") as statm:
                resident_pages = int(statm.read().split()[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            self._settings_stats_rss_mb = resident_pages * page_size / (1024 * 1024)
        except (OSError, ValueError, IndexError):
            self._settings_stats_rss_mb = None

        # System-wide CPU counters: user, nice, system, idle, iowait, irq,
        # softirq, and steal. Compare samples to report busy time over one core.
        try:
            with open("/proc/stat", "r") as stat_file:
                # Ignore guest/guest_nice columns because Linux already
                # includes their ticks in user/nice.
                cpu_fields = stat_file.readline().split()[1:9]
            counters = [int(value) for value in cpu_fields]
            total = sum(counters)
            idle = counters[3] + (counters[4] if len(counters) > 4 else 0)
            previous = self._settings_system_cpu_baseline
            if previous is not None:
                total_delta = total - previous[0]
                idle_delta = idle - previous[1]
                if total_delta > 0:
                    self._settings_system_cpu_percent = max(
                        0.0, min(100.0, 100.0 *
                                 (total_delta - idle_delta) / total_delta))
            self._settings_system_cpu_baseline = (total, idle)
        except (OSError, ValueError, IndexError):
            self._settings_system_cpu_percent = None

        try:
            meminfo = {}
            with open("/proc/meminfo", "r") as info_file:
                for line in info_file:
                    key, value = line.split(":", 1)
                    meminfo[key] = int(value.strip().split()[0])
            total_kb = meminfo["MemTotal"]
            available_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            used_kb = max(0, total_kb - available_kb)
            self._settings_system_memory = (
                used_kb / 1024 / 1024, total_kb / 1024 / 1024,
                100.0 * used_kb / total_kb if total_kb else 0.0)
        except (OSError, ValueError, KeyError, IndexError):
            self._settings_system_memory = None

    def _poll_shell_resource_usage(self):
        self._settings_stats_timer_id = None
        self._read_shell_resource_usage()
        if self.tab == 2 and self.settings_data[
                self.settings_cat]["name"] == "Performance":
            for row in self.settings_rows:
                label = row["label"].get_text()
                if label == "System CPU Usage":
                    row["value_label"].set_text(self._get_system_cpu_label())
                elif label == "System Memory":
                    row["value_label"].set_text(self._get_system_memory_label())
                elif label == "DE Process CPU":
                    row["value_label"].set_text(self._get_shell_cpu_label())
                elif row["label"].get_text() == "DE Process Memory":
                    row["value_label"].set_text(self._get_shell_memory_label())
            self._settings_stats_timer_id = GLib.timeout_add(
                1000, self._poll_shell_resource_usage)
        return False

    def _on_cat_clicked(self, widget, event):
        try:
            idx = self.cat_rows.index(widget)
        except ValueError:
            return True
        if idx != self.settings_cat:
            self.settings_cat = idx
            self.settings_opt = 0
            self.settings_pane = 1
            self._rebuild_options()
        return True

    def _add_setting_row(self, parent, label, value, callback, action=False,
                         dropdown=False):
        row = Gtk.EventBox()
        row.connect_after("draw", self._draw_orbit_widget)
        row.set_hexpand(True)
        row.set_size_request(-1, self._sh_pct(6))
        row.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.11, 0.13, 0.16, 0.0))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        box.set_margin_start(self._sw_pct(2))
        box.set_margin_end(self._sw_pct(2))

        lbl = Gtk.Label(label=label)
        lbl.set_halign(Gtk.Align.START)
        lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        box.pack_start(lbl, False, False, 0)

        val_label = Gtk.Label(label=value)
        val_label.set_halign(Gtk.Align.END)
        val_label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.6, 0.6, 0.6, 1.0))
        val_label.set_ellipsize(Pango.EllipsizeMode.END)
        val_label.set_width_chars(18)
        box.pack_end(val_label, True, True, 0)

        row.add(box)
        row.connect("button-press-event",
                    lambda w, e: (callback() if callback else None) or True)

        parent.pack_start(row, False, False, self._font_px(4))
        self.settings_rows.append({
            'widget': row, 'label': lbl, 'value_label': val_label,
            'callback': callback, 'action': action, 'dropdown': dropdown,
        })
        return row

    def _refresh_settings_highlight(self):
        # Category pane
        for i, row in enumerate(self.cat_rows):
            on = (i == self.settings_cat and self.settings_pane == 0)
            row.override_background_color(
                Gtk.StateFlags.NORMAL,
                Gdk.RGBA(0.20, 0.25, 0.35, 1.0) if on and not self.tab_bar_focused
                else Gdk.RGBA(0.11, 0.13, 0.16, 0.0))
            row.get_style_context().remove_class("selected")
            if on and not self.tab_bar_focused:
                row.get_style_context().add_class("selected")
            row.queue_draw()
        # Options pane
        for i, row in enumerate(self.settings_rows):
            on = (i == self.settings_opt and self.settings_pane == 1)
            row['widget'].override_background_color(
                Gtk.StateFlags.NORMAL,
                Gdk.RGBA(0.20, 0.25, 0.35, 1.0) if on and not self.tab_bar_focused
                else Gdk.RGBA(0.11, 0.13, 0.16, 0.0))
            row['widget'].set_name("settings-item")
            row['widget'].get_style_context().remove_class("selected")
            if on and not self.tab_bar_focused:
                row['widget'].get_style_context().add_class("selected")
            row['widget'].queue_draw()

    @staticmethod
    def _scale_row_text(value):
        return f"{_format_scale_percent(value)}  \u25BE"

    def _get_scale_label(self):
        return self._scale_row_text(_read_display_scale())

    def _get_gpu_label(self):
        try:
            with open(os.path.expanduser("~/.config/console-de/gpu")) as f:
                return f.read().strip().upper()
        except Exception:
            return "NVIDIA"

    def _get_menu_font_size_label(self):
        try:
            with open(_menu_font_size_file) as f:
                return f"{float(f.read().strip()):.1f}x"
        except Exception:
            return "1.0x"

    def _get_menu_font_weight_label(self):
        try:
            with open(_menu_font_weight_file) as f:
                w = int(f.read().strip())
                return f"{w}"
        except Exception:
            return "600"

    @staticmethod
    def _set_outputs_scale_wlr(scale):
        """Set every enabled output to the exact (possibly fractional) scale.

        The older helper script only understands whole numbers, so a value
        like 1.65 would silently fall back to 1x. wlr-randr takes floats.
        """
        outputs = _wlr_read_outputs()
        if outputs is None:
            _log("wlr-randr unavailable; fractional output scale not applied")
            return False
        names = [name for name, enabled, _scale in outputs if enabled]
        return _wlr_set_scale(names, scale) if names else False

    def _verify_output_scale(self):
        """Shortly after login: re-check the output scale, fix once if reset."""
        def worker():
            want = _saved_display_scale()
            outputs = _wlr_read_outputs()
            if want is None or not outputs:
                return
            bad = [n for n, en, sc in outputs
                   if en and (sc is None or abs(sc - want) > 0.01)]
            if not bad or os.environ.get("CONSOLE_DE_SCALE_RETRY"):
                return
            _log(f"Output scale was reset after startup ({bad}); reapplying {want:g}")
            if _wlr_set_scale(bad, want):
                os.environ["CONSOLE_DE_SCALE_RETRY"] = "1"  # only one retry
                GLib.idle_add(self._schedule_shell_restart)
        threading.Thread(target=worker, name="scale-verify", daemon=True).start()
        return False

    def _apply_display_scale_setting(self, scale):
        """Apply labwc output/app scaling, then restart shell at its fixed 3x UI."""
        helper = os.path.expanduser("~/.config/console-de/labwc-output-scale.py")

        def worker():
            try:
                with open(os.path.expanduser("~/.cache/console-de-output-scale.log"), "a") as log_file:
                    proc = subprocess.Popen(
                        [sys.executable, helper], stdout=log_file, stderr=log_file,
                        start_new_session=True)
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        _log("labwc scale helper still running after 15s")
                _log(f"Requested labwc and app scale update to {scale}x")
            except Exception as exc:
                _log(f"Could not start labwc scale update: {exc}")
            # Run after the helper so the exact value wins over any rounding.
            self._set_outputs_scale_wlr(scale)
            GLib.idle_add(self._schedule_shell_restart)

        threading.Thread(target=worker, name="display-scale-apply",
                         daemon=True).start()

    def _schedule_shell_restart(self):
        # Recreate the shell after labwc changes the output's logical size.
        GLib.timeout_add(700, self._restart_shell)
        return False

    def _set_display_scale(self, value):
        """Persist a new display scale, refresh the row, and apply it."""
        text = _format_scale(value)
        with open(_SCALE_FILE, "w") as f:
            f.write(text)
        for row in self.settings_rows:
            if row.get('dropdown') and row['label'].get_text() == "Display Scale":
                row['value_label'].set_text(self._scale_row_text(value))
        _log(f"Display/app scale changed to {text}x")
        self._apply_display_scale_setting(value)

    # ---- Display Scale dropdown ----

    def _on_inverted_scroll(self, scrolled, event):
        """Scroll lists the opposite way to GTK's default (touchpad/wheel)."""
        adj = scrolled.get_vadjustment()
        if adj is None:
            return False
        step = max(1.0, adj.get_page_size()) ** (2.0 / 3.0)
        if event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if not ok:
                return False
            delta = dy * step
        elif event.direction == Gdk.ScrollDirection.UP:
            delta = -step
        elif event.direction == Gdk.ScrollDirection.DOWN:
            delta = step
        else:
            return False
        top = max(adj.get_lower(), adj.get_upper() - adj.get_page_size())
        adj.set_value(max(adj.get_lower(), min(top, adj.get_value() - delta)))
        return True

    def _open_scale_dropdown(self):
        """Pop a list of scales under the Display Scale row."""
        if self._dd_widget is not None:
            return
        if not (0 <= self.settings_opt < len(self.settings_rows)):
            return
        anchor = self.settings_rows[self.settings_opt]['widget']
        self._dd_items = list(_DISPLAY_SCALES)
        current = _read_display_scale()
        self._dd_idx = _nearest_scale_index(current)
        self._dd_row_h = self._sh_pct(5)
        visible = len(self._dd_items)
        width = self._sw_pct(14)
        height = self._dd_row_h * visible

        frame = Gtk.Frame()
        frame.set_shadow_type(Gtk.ShadowType.NONE)
        frame.set_halign(Gtk.Align.START)
        frame.set_valign(Gtk.Align.START)
        frame.set_size_request(width, height)
        frame.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.08, 0.10, 0.14, 0.98))

        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.EXTERNAL)
        sw.set_min_content_height(height)
        sw.connect("scroll-event", self._on_inverted_scroll)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._dd_rows = []
        for i, val in enumerate(self._dd_items):
            ev = Gtk.EventBox()
            ev.set_size_request(-1, self._dd_row_h)
            lbl = Gtk.Label()
            mark = "  \u2713" if i == _nearest_scale_index(current) else ""
            lbl.set_text(f"{_format_scale_percent(val)}{mark}")
            lbl.set_halign(Gtk.Align.START)
            lbl.set_margin_start(self._sw_pct(1.5))
            lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            ev.add(lbl)
            ev.connect("button-press-event", self._on_scale_dropdown_click, i)
            box.pack_start(ev, False, False, 0)
            self._dd_rows.append(ev)
        sw.add(box)
        frame.add(sw)
        self._dd_scroller = sw

        # Place it just below the row, right-aligned with it; flip above
        # the row if there is no room underneath.
        margin_x, margin_y = self._sw_pct(60), self._sh_pct(20)
        try:
            pos = anchor.translate_coordinates(self._overlay, 0, 0)
            if pos is not None:
                x, y = pos
                rw = anchor.get_allocated_width()
                rh = anchor.get_allocated_height()
                margin_x = max(0, x + rw - self._sw_pct(2) - width)
                margin_y = y + rh
                if margin_y + height > self._overlay.get_allocated_height() - self._sh_pct(2):
                    margin_y = max(self._sh_pct(2), y - height)
        except Exception as exc:
            _log(f"Scale dropdown placement fallback: {exc}")
        frame.set_margin_start(margin_x)
        frame.set_margin_top(margin_y)

        self._overlay.add_overlay(frame)
        self._dd_widget = frame
        frame.show_all()
        self._refresh_scale_dropdown()
        GLib.idle_add(self._scroll_scale_dropdown)
        _log("Scale dropdown opened")

    def _refresh_scale_dropdown(self):
        for i, ev in enumerate(self._dd_rows):
            on = (i == self._dd_idx)
            ev.override_background_color(
                Gtk.StateFlags.NORMAL,
                Gdk.RGBA(0.20, 0.25, 0.35, 1.0) if on
                else Gdk.RGBA(0.08, 0.10, 0.14, 0.0))
            ev.queue_draw()
        self._scroll_scale_dropdown()

    def _scroll_scale_dropdown(self):
        sw = getattr(self, "_dd_scroller", None)
        if self._dd_widget is None or sw is None:
            return False
        adj = sw.get_vadjustment()
        top = self._dd_idx * self._dd_row_h
        bottom = top + self._dd_row_h
        page = adj.get_page_size()
        if top < adj.get_value():
            adj.set_value(top)
        elif page > 0 and bottom > adj.get_value() + page:
            adj.set_value(bottom - page)
        return False

    def _scale_dropdown_move(self, delta):
        new_idx = max(0, min(len(self._dd_items) - 1, self._dd_idx + delta))
        if new_idx != self._dd_idx:
            self._dd_idx = new_idx
            self._refresh_scale_dropdown()
            self._play_sfx("PS5_Change")

    def _close_scale_dropdown(self):
        if self._dd_widget is None:
            return
        try:
            self._overlay.remove(self._dd_widget)
        except Exception:
            pass
        self._dd_widget = None
        self._dd_rows = []
        self._dd_scroller = None
        _log("Scale dropdown closed")

    def _commit_scale_dropdown(self):
        if self._dd_widget is None:
            return
        value = self._dd_items[self._dd_idx]
        changed = (_nearest_scale_index(_read_display_scale()) != self._dd_idx)
        self._close_scale_dropdown()
        if changed:
            self._set_display_scale(value)

    def _on_scale_dropdown_click(self, widget, event, idx):
        self._dd_idx = idx
        self._play_sfx("PS5_Select")
        self._commit_scale_dropdown()
        return True

    def _restart_shell(self):
        _log("shell re-exec to apply new scale")
        # exec keeps our PID, so the music group is not tied to a dying parent:
        # stop it here or the new shell starts a second copy and the old one
        # plays forever (even after logout).
        self._stop_music()
        try:
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
        except Exception as e:
            _log(f"restart failed: {e}")
        return False

    _SETTING_CHOICES = {
        "gpu": (["nvidia", "amd", "off"], 1),
        "size": ([0.7, 1.0, 1.3, 1.6, 2.0], 2),
        "weight": ([400, 600, 800], 3),
    }

    def _apply_tab_font(self, size, weight):
        """Restyle the tab labels live (no restart needed)."""
        css = (f"#tab-label {{ font-weight: {weight}; "
               f"font-size: {self._font_px(int(10 * size))}px; }}")
        try:
            provider = Gtk.CssProvider()
            provider.load_from_data(css.encode())
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        except Exception as e:
            _log(f"menu font CSS failed: {e}")

    def _cycle_setting(self, key, step):
        """Step a GPU / menu font size / menu font weight choice and save it."""
        global _menu_font_size, _menu_font_weight
        options, row = self._SETTING_CHOICES[key]
        path, cast, default = {
            "gpu": (os.path.expanduser("~/.config/console-de/gpu"), str, "nvidia"),
            "size": (_menu_font_size_file, float, 1.0),
            "weight": (_menu_font_weight_file, int, 600),
        }[key]
        try:
            with open(path) as f:
                current = cast(f.read().strip())
        except Exception:
            current = default
        idx = options.index(current) if current in options else options.index(default)
        value = options[(idx + step) % len(options)]
        with open(path, "w") as f:
            f.write(str(value))
        if key == "size":
            _menu_font_size = value
        elif key == "weight":
            _menu_font_weight = value
        if key != "gpu":
            self._apply_tab_font(_menu_font_size, _menu_font_weight)
        text = (value.upper() if key == "gpu" else
                f"{value:.1f}x" if key == "size" else str(value))
        if len(self.settings_rows) > row:
            self.settings_rows[row]['value_label'].set_text(text)
        _log(f"{key} setting changed to {value}")

    def _on_gpu_changed(self): self._cycle_setting("gpu", 1)
    def _on_gpu_changed_backward(self): self._cycle_setting("gpu", -1)
    def _on_menu_font_size_changed(self): self._cycle_setting("size", 1)
    def _on_menu_font_size_changed_backward(self): self._cycle_setting("size", -1)
    def _on_menu_font_weight_changed(self): self._cycle_setting("weight", 1)
    def _on_menu_font_weight_changed_backward(self): self._cycle_setting("weight", -1)


    def _is_printable_key(self, kv):
        """Check if a keyval is a printable character."""
        return (Gdk.KEY_0 <= kv <= Gdk.KEY_9 or
                Gdk.KEY_a <= kv <= Gdk.KEY_z or
                Gdk.KEY_A <= kv <= Gdk.KEY_Z or
                kv in (Gdk.KEY_space, Gdk.KEY_minus, Gdk.KEY_period,
                       Gdk.KEY_KP_Minus, Gdk.KEY_KP_Decimal,
                       Gdk.KEY_KP_0, Gdk.KEY_KP_1, Gdk.KEY_KP_2,
                       Gdk.KEY_KP_3, Gdk.KEY_KP_4, Gdk.KEY_KP_5,
                       Gdk.KEY_KP_6, Gdk.KEY_KP_7, Gdk.KEY_KP_8,
                       Gdk.KEY_KP_9))

    def _show_text_input_dialog(self):
        """Open a text entry dialog to type a value for the current setting."""
        opt = self.settings_rows[self.settings_opt]
        label = opt['label'].get_text()
        current = opt['value_label'].get_text()

        dialog = Gtk.Dialog(title=f"Enter value for {label}",
                            transient_for=self,
                            flags=Gtk.DialogFlags.MODAL | Gtk.DialogFlags.DESTROY_WITH_PARENT)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("OK", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)

        entry = Gtk.Entry()
        entry.set_text(current)
        entry.set_activates_default(True)
        entry.connect("activate", lambda e: dialog.response(Gtk.ResponseType.OK))

        box = dialog.get_content_area()
        box.pack_start(entry, True, True, 0)
        box.show_all()
        entry.grab_focus()

        response = dialog.run()
        result = entry.get_text().strip()
        dialog.destroy()

        if response == Gtk.ResponseType.OK and result:
            self._apply_text_input(result)

    def _apply_text_input(self, text):
        """Apply typed text to the current setting."""
        global _menu_font_size, _menu_font_weight
        opt_idx = self.settings_opt
        opt = self.settings_rows[opt_idx]
        label = opt['label'].get_text()

        try:
            if label == "Display Scale":
                raw = text.strip().lower().rstrip("x")
                val = float(raw.rstrip("%"))
                if raw.endswith("%") or val > 10:
                    val /= 100.0  # "165" or "165%" means 165%
                val = round(val, 2)
                if not 1.0 <= val <= 2.0:
                    _log(f"Invalid scale: {val}, must be between 100% and 200%")
                    return
                val_text = _format_scale(val)
                with open(_SCALE_FILE, "w") as f:
                    f.write(val_text)
                opt['value_label'].set_text(self._scale_row_text(val))
                _log(f"Scale set to {val_text}x — applying and restarting shell")
                self._apply_display_scale_setting(val)

            elif label == "GPU":
                val = text.lower()
                if val not in ("nvidia", "amd", "off"):
                    _log(f"Invalid GPU: {val}, must be nvidia/amd/off")
                    return
                with open(os.path.expanduser("~/.config/console-de/gpu"), "w") as f:
                    f.write(val)
                opt['value_label'].set_text(val.upper())
                _log(f"GPU set to {val}")

            elif label == "Menu Font Size":
                val = float(text)
                if val <= 0:
                    _log(f"Invalid font size: {val}, must be > 0")
                    return
                _menu_font_size = val
                with open(_menu_font_size_file, "w") as f:
                    f.write(str(val))
                self._apply_tab_font(val, _menu_font_weight)
                opt['value_label'].set_text(f"{val:.1f}x")

            elif label == "Menu Font Weight":
                val = int(text)
                if val not in (400, 600, 800):
                    _log(f"Invalid font weight: {val}, must be 400/600/800")
                    return
                _menu_font_weight = val
                with open(_menu_font_weight_file, "w") as f:
                    f.write(str(val))
                self._apply_tab_font(_menu_font_size, val)
                opt['value_label'].set_text(str(val))

        except ValueError:
            _log(f"Invalid input: {text}")
        except Exception as e:
            _log(f"Text input error: {e}")

    def _on_logout(self):
        _log("Settings: Log Out")
        self._stop_music()
        sh(["pkill", "-TERM", "-x", "labwc"])
        self.destroy()

    def _on_shutdown(self):
        _log("Settings: Shut Down")
        self._raw_hid_capture_stop.set()
        sh(["systemctl", "poweroff"])
        self.destroy()

    def _set_tab(self, idx):
        if idx not in (0, 1, 2, 3, 4):
            return
        self._close_scale_dropdown()
        previous_tab = self.tab
        page_name = ("games", "apps", "settings", "all_games", "home_apps")[idx]
        page_label = ("Games", "All Apps", "Settings", "All Games", "Apps")[idx]
        _log(f"Page: {page_label}")
        self.tab = idx
        if idx != 1:
            self._all_apps_from_library = False
        if idx != previous_tab:
            self._reset_page_position(idx)
        if idx == 1:
            self._start_app_tile_build()
        self._sync_settings_stats_timer()
        if idx in self.HEADER_TAB_IDS:
            self.tab_focus_idx = self.HEADER_TAB_IDS.index(idx)
        self._update_tab_focus_frame()
        active_header_tab = (self.HEADER_TAB_IDS.index(idx)
                             if idx in self.HEADER_TAB_IDS else -1)
        for i, lbl in enumerate(self.tab_labels):
            if i == active_header_tab:
                lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1.0, 1.0, 1.0, 1.0))
                # Active tab: bold + slightly larger
                desc = Pango.FontDescription()
                desc.set_family("PS5 Font")
                desc.set_weight(Pango.Weight.BOLD)
                desc.set_size(self._font_px(int(12 * _menu_font_size)) * Pango.SCALE)
                lbl.override_font(desc)
            else:
                lbl.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.54, 0.56, 0.59, 1.0))
                # Inactive tab: normal weight
                desc = Pango.FontDescription()
                desc.set_family("PS5 Font")
                desc.set_weight(Pango.Weight.NORMAL)
                desc.set_size(self._font_px(int(10 * _menu_font_size)) * Pango.SCALE)
                lbl.override_font(desc)
        self.stack.set_visible_child_name(page_name)
        if idx == 1:
            self._refresh_app_selection()
            if (previous_tab != 1 and
                    self._app_tile_build_index >= len(self.apps)):
                self._animate_apps_in()
        elif idx == 2:
            self._refresh_settings_highlight()
            self._sync_settings_stats_timer()
        elif idx == 3:
            self._refresh_all_games_selection()
        elif idx == 4:
            self._refresh_home_selection()
        self._sync_background()
        _log(f"Page: {page_label}")

    def _reset_page_position(self, idx):
        """Put a page back at its default position when switching to it."""
        if idx == 0:
            self.gsel = 0
            self.play_btn_focused = False
            self.more_btn_focused = False
            self._set_play_button_highlight(False)
            self._set_more_button_highlight(False)
            if self.games:
                self._refresh_selection()
        elif idx == 4:
            self.hsel = 0
            self.home_open_focused = False
            self.home_more_focused = False
            self._set_home_open_highlight(False)
            self._set_home_more_highlight(False)
            self._cancel_home_anim()
        elif idx == 1:
            self.asel = 0
            self.app_scrolled.get_vadjustment().set_value(0)
        elif idx == 3:
            self.all_games_sel = 0
            self.all_games_scrolled.get_vadjustment().set_value(0)
        elif idx == 2:
            self.settings_pane = 0
            self.settings_cat = 0
            self.settings_opt = 0
            if getattr(self, "settings_data", None):
                self._rebuild_options()

    def _update_tab_focus_frame(self):
        """Show the white selection frame on the focused header item."""
        for i, frame in enumerate(self.tab_focus_frames):
            ctx = frame.get_style_context()
            if self.tab_bar_focused and self.tab_focus_idx == i:
                ctx.add_class("focused")
            else:
                ctx.remove_class("focused")
            frame.queue_draw()
        icon_idx = self.tab_focus_idx - len(self.TABS)
        for i, frame in enumerate(self.top_icon_frames):
            ctx = frame.get_style_context()
            selected = self.tab_bar_focused and icon_idx == i
            if selected:
                ctx.add_class("focused")
            else:
                ctx.remove_class("focused")
            if frame is getattr(self, "settings_icon_frame", None):
                icon = (self._settings_icon_selected if selected
                        else self._settings_icon_original)
                if icon is not None:
                    self.settings_icon.set_from_pixbuf(icon)
            elif frame is getattr(self, "search_icon_frame", None):
                icon = (self._search_icon_selected if selected
                        else self._search_icon_original)
                if icon is not None:
                    self.search_icon.set_from_pixbuf(icon)
            frame.queue_draw()

    def _enter_tab_bar(self):
        self.tab_focus_idx = self._header_index_for_tab(self.tab)
        self.tab_bar_focused = True
        self._update_tab_focus_frame()
        if hasattr(self, "carousel"):
            self.carousel.queue_draw()
        if self.tab == 1:
            self._refresh_app_selection()
        elif self.tab == 2:
            self._refresh_settings_highlight()
        elif self.tab == 3:
            self._refresh_all_games_selection()
        elif self.tab == 4:
            self.home_carousel.queue_draw()
        self._play_sfx("PS5_Change")
        focused_label = (self.TABS[self.tab_focus_idx]
                         if self.tab_focus_idx < len(self.TABS)
                         else ("Search", "Settings icon", "Profile")[
                             self.tab_focus_idx - len(self.TABS)])
        _log(f"Tab menu focused: {focused_label}")

    def _leave_tab_bar(self, commit=False):
        """Leave tab focus, optionally switching to the focused tab."""
        if not self.tab_bar_focused:
            return
        idx = self.tab_focus_idx
        self.tab_bar_focused = False
        self._update_tab_focus_frame()
        if commit and idx < len(self.TABS):
            self._set_tab(self.HEADER_TAB_IDS[idx])
        else:
            self.tab_focus_idx = self._header_index_for_tab(self.tab)
        if hasattr(self, "carousel"):
            self.carousel.queue_draw()
        if self.tab == 1:
            self._refresh_app_selection()
        elif self.tab == 2:
            self._refresh_settings_highlight()
        elif self.tab == 3:
            self._refresh_all_games_selection()
        elif self.tab == 4:
            self.home_carousel.queue_draw()
        self._play_sfx("PS5_Change")

    def _move_tab_focus(self, direction):
        item_count = len(self.TABS) + len(self.top_icon_frames)
        idx = max(0, min(self.tab_focus_idx + direction, item_count - 1))
        if idx == self.tab_focus_idx:
            return
        self.tab_focus_idx = idx
        self._update_tab_focus_frame()
        self._play_sfx("PS5_Change")
        if idx < len(self.TABS):
            label = self.TABS[idx]
        else:
            label = ("Search", "Settings icon", "Profile")[idx - len(self.TABS)]
        _log(f"Header selection: {label}")

    def _draw_orbit_widget(self, widget, cr):
        """Draw the animated blue-violet selection frame over a widget."""
        if not HAVE_CAIRO:
            return False
        ctx = widget.get_style_context()
        if not (ctx.has_class("focused") or ctx.has_class("selected")):
            return False
        alloc = widget.get_allocation()
        inset = max(1.0, self._font_px(1) / 2.0)
        if widget in (getattr(self, "settings_icon_frame", None),
                      getattr(self, "search_icon_frame", None)) or \
           widget in getattr(self, "_cc_icon_frames", []):
            diameter = min(alloc.width, alloc.height) - 2 * inset
            radius = diameter / 2.0
            cx, cy = alloc.width / 2.0, alloc.height / 2.0
            cr.save()
            cr.arc(cx, cy, radius, 0, 2 * math.pi)
            cr.set_source_rgba(0.91, 0.93, 0.97, 0.98)
            cr.fill()
            self._paint_orbit_border(
                cr, cx - radius, cy - radius, diameter, diameter,
                radius, max(2.0, self._font_px(1)))
            cr.restore()
            return False
        else:
            radius = min(self._font_px(9), alloc.width / 4, alloc.height / 4)
        # Header tabs: the label's line box is much taller than its letters,
        # so pull the border in top and bottom to hug the text.
        v_inset = (inset + self._font_px(5)
                   if widget in self.tab_focus_frames else inset)
        self._paint_orbit_border(
            cr, inset, v_inset, alloc.width - 2 * inset,
            alloc.height - 2 * v_inset,
            radius, max(2.0, self._font_px(1)))
        return False

    def _paint_orbit_border(self, cr, x, y, w, h, radius, line_width, alpha=1.0):
        """Paint a rounded indigo frame whose glow flows around the full edge."""
        if not HAVE_CAIRO or w <= 2 or h <= 2 or alpha <= 0:
            return
        alpha *= 0.5
        line_width *= 0.7
        radius = max(1.0, min(radius, w / 2.0, h / 2.0))
        perimeter = 2 * (w + h - 4 * radius) + 2 * math.pi * radius
        if perimeter <= 0:
            return

        def path():
            cr.new_sub_path()
            cr.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
            cr.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
            cr.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
            cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
            cr.close_path()

        cr.save()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)

        # Soft, consistent outer glow, then the subdued continuous outline.
        path()
        cr.set_line_width(line_width * 2.2)
        cr.set_source_rgba(0.30, 0.38, 0.96, 0.07 * alpha)
        cr.stroke()

        path()
        grad = cairo.LinearGradient(x, y, x + w, y + h)
        grad.add_color_stop_rgba(0.0, 0.39, 0.42, 0.88, 0.38 * alpha)
        grad.add_color_stop_rgba(0.5, 0.36, 0.55, 0.98, 0.56 * alpha)
        grad.add_color_stop_rgba(1.0, 0.50, 0.42, 0.91, 0.38 * alpha)
        cr.set_source(grad)
        cr.set_line_width(line_width)
        cr.stroke()

        # Split the whole perimeter into short, smoothly colored strokes. A
        # soft brightness wave travels around it without forming a separate dash.
        parts = [
            ("line", (x + radius, y, x + w - radius, y), w - 2 * radius),
            ("arc", (x + w - radius, y + radius, radius, -math.pi / 2, 0), math.pi * radius / 2),
            ("line", (x + w, y + radius, x + w, y + h - radius), h - 2 * radius),
            ("arc", (x + w - radius, y + h - radius, radius, 0, math.pi / 2), math.pi * radius / 2),
            ("line", (x + w - radius, y + h, x + radius, y + h), w - 2 * radius),
            ("arc", (x + radius, y + h - radius, radius, math.pi / 2, math.pi), math.pi * radius / 2),
            ("line", (x, y + h - radius, x, y + radius), h - 2 * radius),
            ("arc", (x + radius, y + radius, radius, math.pi, 3 * math.pi / 2), math.pi * radius / 2),
        ]

        def point_at(distance):
            distance %= perimeter
            for kind, values, length in parts:
                if distance <= length:
                    t = 0.0 if length <= 0 else distance / length
                    if kind == "line":
                        x1, y1, x2, y2 = values
                        return (x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                    cx, cy, r, a0, a1 = values
                    angle = a0 + (a1 - a0) * t
                    return (cx + r * math.cos(angle), cy + r * math.sin(angle))
                distance -= length
            return (x + radius, y)

        phase = ((time.monotonic() - self._orbit_started_at) % 9.0) / 9.0
        segment_count = max(96, min(400, int(perimeter / 1.5)))
        segment_len = perimeter / segment_count
        low = (0.28, 0.34, 0.70)
        high = (0.72, 0.85, 1.0)
        for i in range(segment_count):
            start = i * segment_len
            end = (i + 1) * segment_len
            mid = (start + end) / (2.0 * perimeter)
            wave = 0.5 + 0.5 * math.cos(2 * math.pi * (mid - phase))
            blend = wave * wave * (3 - 2 * wave)
            color = tuple(a + (b - a) * blend for a, b in zip(low, high))
            p0 = point_at(start)
            p1 = point_at(end)

            cr.new_path()
            cr.move_to(*p0)
            cr.line_to(*p1)
            cr.set_source_rgba(*color, alpha * (0.08 + 0.14 * wave))
            cr.set_line_width(line_width * 1.4)
            cr.stroke()

            cr.new_path()
            cr.move_to(*p0)
            cr.line_to(*p1)
            cr.set_source_rgba(*color, alpha * (0.36 + 0.34 * wave))
            cr.set_line_width(line_width)
            cr.stroke()
        cr.restore()

    def _tick_orbit_border(self, _widget, frame_clock, _user_data=None):
        """Advance the selected glow every display frame while the home UI is visible."""
        if not self._startup_hidden:
            return True
        frame_time = frame_clock.get_frame_time() / 1_000_000.0
        if frame_time - self._orbit_last_frame_time < 1.0 / 30.0:
            return True
        self._orbit_last_frame_time = frame_time
        self._orbit_frame_time = frame_time
        if self._car_animating or self._h_animating:
            return True  # the belt animation already repaints every frame
        if self.tab_bar_focused:
            if self.tab_focus_idx < len(self.TABS):
                self.tab_focus_frames[self.tab_focus_idx].queue_draw()
            else:
                idx = self.tab_focus_idx - len(self.TABS)
                if idx < len(self.top_icon_frames):
                    self.top_icon_frames[idx].queue_draw()
        elif self.tab == 0 and self.games:
            self.carousel.queue_draw()
        elif self.tab == 1 and self.asel < len(self.app_tiles):
            self.app_tiles[self.asel].queue_draw()
        elif self.tab == 3 and self.all_games_sel < len(self.all_game_tiles):
            self.all_game_tiles[self.all_games_sel].queue_draw()
        elif self.tab == 4:
            self.home_carousel.queue_draw()
        elif self.tab == 2:
            if self.settings_pane == 0 and self.settings_cat < len(self.cat_rows):
                self.cat_rows[self.settings_cat].queue_draw()
            elif self.settings_pane == 1 and self.settings_opt < len(self.settings_rows):
                self.settings_rows[self.settings_opt]["widget"].queue_draw()
        return True

    def _compose_background(self, pb, heavy_shade=True):
        """Bake the page background into the pixbuf.

        Done at the pixbuf level (instead of a separate overlay widget) so the
        gradient can never stack above the content and cover UI elements.
        heavy_shade=False is used for the custom PS background so the image
        stays visible instead of being darkened to near-black on the left.
        """
        if not HAVE_CAIRO:
            return pb
        w, h = self._sw, self._sh
        if pb is None and self.tab in (2, 3):
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            _paint_settings_gradient(cairo.Context(surface), w, h)
            return Gdk.pixbuf_get_from_surface(surface, 0, 0, w, h)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surface)
        cr.set_source_rgb(0.051, 0.067, 0.090)  # 0d1117 fallback fill
        cr.paint()
        if pb is not None:
            # Scale-to-cover with Cairo so any pixbuf size works; the old
            # exact-size check silently discarded the image on a 1px mismatch.
            pw, ph = pb.get_width(), pb.get_height()
            if pw > 0 and ph > 0:
                scale = max(w / pw, h / ph)
                cr.save()
                cr.translate((w - pw * scale) / 2.0, (h - ph * scale) / 2.0)
                cr.scale(scale, scale)
                _set_source_pb(cr, pb, 0, 0)
                cr.paint()
                cr.restore()
        grad = cairo.LinearGradient(0, 0, w, 0)
        if heavy_shade:
            grad.add_color_stop_rgba(0.0, 0.02, 0.03, 0.05, 0.88)
            grad.add_color_stop_rgba(0.55, 0.02, 0.03, 0.05, 0.55)
            grad.add_color_stop_rgba(1.0, 0.02, 0.03, 0.05, 0.35)
        else:
            grad.add_color_stop_rgba(0.0, 0.02, 0.03, 0.05, 0.30)
            grad.add_color_stop_rgba(1.0, 0.02, 0.03, 0.05, 0.10)
        cr.set_source(grad)
        cr.paint()
        return Gdk.pixbuf_get_from_surface(surface, 0, 0, w, h)

    def _sync_background(self):
        """Show selected game's key art on Games tab; dark gradient elsewhere."""
        try:
            pb = None
            if self.tab in (1, 3, 4):
                # Apps, All Apps and All Games share the Game Library tile's background
                bg_path = os.path.expanduser(
                    "~/.config/console-de/icons/ps-background.png")
                if os.path.isfile(bg_path):
                    pb = _cover_pixbuf(bg_path, self._sw, self._sh)
                    if pb:
                        _log("PS Background set as All Games background")
            elif self.tab == 0 and self.games:
                g = self.games[self.gsel]
                if g.get('library'):
                    # Game Library: use PS Background image
                    bg_path = os.path.expanduser(
                        "~/.config/console-de/icons/ps-background.png")
                    if os.path.isfile(bg_path):
                        pb = _cover_pixbuf(bg_path, self._sw, self._sh)
                        if pb:
                            _log("PS Background set as DE background")
                else:
                    art = _bg_art_for(g)
                    if art:
                        _log(f"BG art found: {art}")
                        pb = _cover_pixbuf(art, self._sw, self._sh)
                        if pb:
                            _log("BG art set on window")
                        else:
                            _log("BG art pixbuf failed")
                    else:
                        _log(f"No BG art found for appid={g.get('appid')}")
            ps_bg = bool(pb is not None and (
                self.tab in (1, 3, 4) or
                (self.tab == 0 and self.games and
                 self.games[self.gsel].get('library'))))
            composed = self._compose_background(pb, heavy_shade=not ps_bg)
            if composed:
                self.bg_image.set_from_pixbuf(composed)
            else:
                self.bg_image.clear()
        except Exception as e:
            _log(f"bg sync failed: {e}")

    def _update_clock(self):
        text = time.strftime("%H:%M")
        self.clock_label.set_text(text)
        return True

    def _load_profile_picture(self):
        """Load user profile picture from GDM/login manager face icon."""
        import getpass
        username = getpass.getuser()
        face_paths = [
            f"/var/lib/AccountsService/icons/{username}",
            os.path.expanduser("~/.face"),
            os.path.expanduser("~/.config/console-de/profile.png"),
        ]
        for path in face_paths:
            if os.path.exists(path):
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file(path)
                    pw, ph = pb.get_width(), pb.get_height()
                    if pw > 0 and ph > 0:
                        size = self._font_px(22)
                        pb = pb.scale_simple(size, size, GdkPixbuf.InterpType.BILINEAR)
                        self.profile_pic.set_from_pixbuf(pb)
                        _log(f"Profile picture loaded: {path}")
                        return
                except Exception as e:
                    _log(f"Failed to load profile picture {path}: {e}")
        # Fallback: user icon emoji
        self.profile_pic.clear()
        self.profile_pic.set_from_icon_name("system-users", Gtk.IconSize.DIALOG)
        _log("Profile picture: using fallback icon")

    def _get_profile_pixbuf(self):
        """Return the user's account image for the control-center profile icon."""
        import getpass
        username = getpass.getuser()
        face_paths = (
            f"/var/lib/AccountsService/icons/{username}",
            os.path.expanduser("~/.face"),
            os.path.expanduser("~/.config/console-de/profile.png"),
        )
        for path in face_paths:
            if os.path.exists(path):
                try:
                    return GdkPixbuf.Pixbuf.new_from_file(path)
                except Exception as exc:
                    _log(f"Failed to load control-center profile picture {path}: {exc}")
        return None

    def _load_icon(self, image_widget, name, size):
        """Load an icon PNG from ~/.config/console-de/icons/."""
        icon_path = os.path.expanduser(f"~/.config/console-de/icons/{name}.png")
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(icon_path)
            pb = pb.scale_simple(size, size, GdkPixbuf.InterpType.BILINEAR)
            image_widget.set_from_pixbuf(pb)
            _log(f"Icon loaded: {icon_path}")
        except Exception as e:
            _log(f"Failed to load icon {icon_path}: {e}")
            image_widget.clear()

    def _update_game_info(self):
        if self.games and 0 <= self.gsel < len(self.games):
            g = self.games[self.gsel]
            if g.get('library'):
                # Game Library tile: hide subtitle, title art, Play button, More button
                self.game_subtitle.set_text("")
                self.title_art.clear()
                self.play_box.set_visible(False)
                self.more_box.set_visible(False)
            else:
                source = "Steam" if g.get('steam') else "App"
                self.game_subtitle.set_text(f"Ready to play  ·  {source}".title())
                # Load title art (logo.png) above the Play button
                title_art = _find_title_art(g.get('appid'))
                if title_art:
                    self._set_title_art(title_art)
                else:
                    self.title_art.clear()
                self.play_box.set_visible(True)
                self.more_box.set_visible(True)
        else:
            self.game_subtitle.set_text("")
            self.title_art.clear()
        self._sync_background()

    def _set_title_art(self, path):
        """Load title art (logo.png) above the Play button."""
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(path)
        except Exception:
            self.title_art.clear()
            return
        pw, ph = pb.get_width(), pb.get_height()
        if pw <= 0 or ph <= 0:
            self.title_art.clear()
            return
        tw = self._sw_pct(30)
        th = max(1, int(ph * tw / pw))
        pb = pb.scale_simple(tw, th, GdkPixbuf.InterpType.BILINEAR)
        self.title_art.set_from_pixbuf(pb)

    # ---- Sound effects ----

    def _play_sfx(self, name):
        """Play a short sound effect (non-blocking)."""
        path = os.path.expanduser(f"~/.config/console-de/sfx/{name}.mp3")
        if not os.path.isfile(path):
            _log(f"SFX file not found: {path}")
            return
        if not shutil.which("ffplay"):
            _log("SFX unavailable: ffplay is missing (install ffmpeg)")
            return
        try:
            cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]
            if name == "PS5_Change":
                # Change sound on navigation
                cmd += ["-af", "volume=4"]
            elif name in ("PS5_Select", "Cancel"):
                # Keep cancel feedback at the same level as selection.
                cmd += ["-af", "volume=2.1"]
            else:
                # Select sound on confirm
                cmd += ["-af", "volume=2.1"]
            cmd += [path]
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except Exception as e:
            _log(f"SFX play failed ({name}): {e}")

    # ---- Navigation ----

    def _nav_up(self):
        _log("Nav: Up")
        if self._dd_widget is not None:
            self._scale_dropdown_move(-1)
            return
        if self.control_center_open:
            if self.control_center_switch_open:
                self._move_control_center_switch_choice(-1)
            elif self.control_center_power_open:
                self._move_control_center_power_choice(-1)
            return
        if self.tab_bar_focused:
            return
        elif self.tab == 0:
            if self.games and self.more_btn_focused:
                self.more_btn_focused = False
                self._set_more_button_highlight(False)
                self.play_btn_focused = True
                self._set_play_button_highlight(True)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            if self.games and self.play_btn_focused:
                self.play_btn_focused = False
                self._set_play_button_highlight(False)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            self._enter_tab_bar()
        elif self.tab == 4:
            if self.home_more_focused:
                self.home_more_focused = False
                self._set_home_more_highlight(False)
                self.home_open_focused = True
                self._set_home_open_highlight(True)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            if self.home_open_focused:
                self.home_open_focused = False
                self._set_home_open_highlight(False)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            self._enter_tab_bar()
        elif self.tab == 1:
            if not self.apps or self.asel < self._app_cols:
                self._enter_tab_bar()
            else:
                self.asel = max(self.asel - self._app_cols, 0)
                self._refresh_app_selection()
                self._play_sfx("PS5_Change")
        elif self.tab == 3:
            if (not self.all_game_tiles or
                    self.all_games_sel < self._all_games_cols):
                self._enter_tab_bar()
            else:
                self.all_games_sel -= self._all_games_cols
                self._refresh_all_games_selection()
                self._play_sfx("PS5_Change")
        elif self.tab == 2:
            if self.settings_pane == 1:
                if self.settings_opt > 0:
                    self.settings_opt -= 1
                    self._refresh_settings_highlight()
                    self._play_sfx("PS5_Change")
                else:
                    self._enter_tab_bar()
            else:
                if self.settings_cat > 0:
                    self.settings_cat -= 1
                    self.settings_opt = 0
                    self._rebuild_options()
                    self._play_sfx("PS5_Change")
                else:
                    self._enter_tab_bar()

    def _nav_down(self):
        _log("Nav: Down")
        if self._dd_widget is not None:
            self._scale_dropdown_move(1)
            return
        if self.control_center_open:
            if self.control_center_switch_open:
                self._move_control_center_switch_choice(1)
            elif self.control_center_power_open:
                self._move_control_center_power_choice(1)
            return
        if self.tab_bar_focused:
            self._leave_tab_bar(commit=False)
            return
        elif self.tab == 0 and self.games:
            if (not self.play_btn_focused and
                    not self.games[self.gsel].get('library')):
                self.play_btn_focused = True
                self._set_play_button_highlight(True)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
        elif self.tab == 4 and self.home_apps:
            if (not self.home_open_focused and
                    not self.home_apps[self.hsel].get('library')):
                self.home_open_focused = True
                self._set_home_open_highlight(True)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
        elif self.tab == 1 and self.apps:
            self.asel = min(self.asel + self._app_cols, len(self.apps) - 1)
            self._refresh_app_selection()
            self._play_sfx("PS5_Change")
        elif self.tab == 3 and self.all_game_tiles:
            target = min(self.all_games_sel + self._all_games_cols,
                         len(self.all_game_tiles) - 1)
            if target != self.all_games_sel:
                self.all_games_sel = target
                self._refresh_all_games_selection()
                self._play_sfx("PS5_Change")
        elif self.tab == 2:
            if self.settings_pane == 1:
                if self.settings_opt < len(self.settings_rows) - 1:
                    self.settings_opt += 1
                    self._refresh_settings_highlight()
                    self._play_sfx("PS5_Change")
            else:
                if self.settings_cat < len(self.settings_data) - 1:
                    self.settings_cat += 1
                    self.settings_opt = 0
                    self._rebuild_options()
                    self._play_sfx("PS5_Change")



    def _nav_left(self):
        _log("Nav: Left")
        if self._dd_widget is not None:
            self._scale_dropdown_move(-3)  # jump up
            return
        if self.control_center_open:
            if self.control_center_switch_open:
                self._move_control_center_switch_choice(-1)
                return
            if self.control_center_power_open:
                self._move_control_center_power_choice(-1)
                return
            self._move_control_center_selection(-1)
            return
        if self.tab_bar_focused:
            self._move_tab_focus(-1)
            return
        elif self.tab == 0 and self.games:
            if self.more_btn_focused:
                # Move focus from More button back to Play button
                self.more_btn_focused = False
                self._set_more_button_highlight(False)
                self.play_btn_focused = True
                self._set_play_button_highlight(True)
                self._play_sfx("PS5_Change")
                return
            if self.play_btn_focused:
                # Unfocus buttons, return to game tiles
                self.play_btn_focused = False
                self._set_play_button_highlight(False)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            prev = self.gsel
            self.gsel = max(self.gsel - 1, 0)
            self._refresh_selection(prev=prev)
            self._play_sfx("PS5_Change")
        elif self.tab == 4 and self.home_apps:
            if self.home_more_focused:
                self.home_more_focused = False
                self._set_home_more_highlight(False)
                self.home_open_focused = True
                self._set_home_open_highlight(True)
                self._play_sfx("PS5_Change")
                return
            if self.home_open_focused:
                self.home_open_focused = False
                self._set_home_open_highlight(False)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            prev = self.hsel
            self.hsel = max(self.hsel - 1, 0)
            self._refresh_home_selection(prev=prev)
            self._play_sfx("PS5_Change")
        elif self.tab == 1 and self.apps:
            self.asel = max(self.asel - 1, 0)
            self._refresh_app_selection()
            self._play_sfx("PS5_Change")
        elif self.tab == 3 and self.all_game_tiles:
            if self.all_games_sel > 0:
                self.all_games_sel -= 1
                self._refresh_all_games_selection()
                self._play_sfx("PS5_Change")
        elif self.tab == 2:
            if self.settings_pane == 1:
                # Cycle current option value backward (Left)
                cb = self.settings_rows[self.settings_opt].get('cb_backward')
                if cb:
                    cb()
                    self._play_sfx("PS5_Change")
                return
            elif self.settings_pane == 0:
                if self.settings_cat > 0:
                    self.settings_cat -= 1
                    self.settings_opt = 0
                    self._rebuild_options()
                    self._play_sfx("PS5_Change")

    def _nav_right(self):
        _log("Nav: Right")
        if self._dd_widget is not None:
            self._scale_dropdown_move(3)  # jump down
            return
        if self.control_center_open:
            if self.control_center_switch_open:
                self._move_control_center_switch_choice(1)
                return
            if self.control_center_power_open:
                self._move_control_center_power_choice(1)
                return
            self._move_control_center_selection(1)
            return
        if self.tab_bar_focused:
            self._move_tab_focus(1)
            return
        elif self.tab == 0 and self.games:
            if self.play_btn_focused and not self.more_btn_focused:
                # Move focus from Play button to More button
                self.play_btn_focused = False
                self._set_play_button_highlight(False)
                self.more_btn_focused = True
                self._set_more_button_highlight(True)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            if self.more_btn_focused:
                # Unfocus buttons, return to game tiles
                self.more_btn_focused = False
                self._set_more_button_highlight(False)
                self.carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            prev = self.gsel
            self.gsel = min(self.gsel + 1, len(self.games) - 1)
            self._refresh_selection(prev=prev)
            self._play_sfx("PS5_Change")
        elif self.tab == 4 and self.home_apps:
            if self.home_open_focused and not self.home_more_focused:
                self.home_open_focused = False
                self._set_home_open_highlight(False)
                self.home_more_focused = True
                self._set_home_more_highlight(True)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            if self.home_more_focused:
                self.home_more_focused = False
                self._set_home_more_highlight(False)
                self.home_carousel.queue_draw()
                self._play_sfx("PS5_Change")
                return
            prev = self.hsel
            self.hsel = min(self.hsel + 1, len(self.home_apps) - 1)
            self._refresh_home_selection(prev=prev)
            self._play_sfx("PS5_Change")
        elif self.tab == 1 and self.apps:
            self.asel = min(self.asel + 1, len(self.apps) - 1)
            self._refresh_app_selection()
            self._play_sfx("PS5_Change")
        elif self.tab == 3 and self.all_game_tiles:
            if self.all_games_sel < len(self.all_game_tiles) - 1:
                self.all_games_sel += 1
                self._refresh_all_games_selection()
                self._play_sfx("PS5_Change")
        elif self.tab == 2:
            if self.settings_pane == 1:
                # Cycle current option value forward (Right)
                cb = self.settings_rows[self.settings_opt]['callback']
                if cb:
                    cb()
                    self._play_sfx("PS5_Change")
                return
            elif self.settings_pane == 0:
                if self.settings_cat < len(self.settings_data) - 1:
                    self.settings_cat += 1
                    self.settings_opt = 0
                    self._rebuild_options()
                    self._play_sfx("PS5_Change")

    def _nav_activate(self):
        _log("Nav: Activate (A/Enter)")
        if self._dd_widget is not None:
            self._play_sfx("PS5_Select")
            self._commit_scale_dropdown()
            return
        if self.control_center_open:
            if self.control_center_switch_open:
                self._cc_switch_commit()
                return
            if self.control_center_power_open:
                self.control_center_power_buttons[
                    self.control_center_power_choice_idx].clicked()
                return
            self._activate_control_center_item()
            return
        if self.tab_bar_focused:
            focused = self.tab_focus_idx
            if focused < len(self.TABS):
                self._set_tab(self.HEADER_TAB_IDS[focused])
            if focused == len(self.TABS) + 1:
                self._set_tab(2)
            self._leave_tab_bar(commit=False)
            self._play_sfx("PS5_Select")
            return
        if self.tab == 0 and self.games:
            self._play_sfx("PS5_Select")
            self._play_selected()
        elif self.tab == 4 and self.home_apps:
            if self.home_more_focused:
                self._on_home_more_press(None, None)
            else:
                self._play_sfx("PS5_Select")
                self._activate_home_selection()
        elif self.tab == 1 and self.apps:
            self._play_sfx("PS5_Select")
            self._launch_app()
        elif self.tab == 3 and self.all_game_tiles:
            self._play_sfx("PS5_Select")
            self._launch_all_games_game(self.all_games[self.all_games_sel])
        elif self.tab == 2:
            if self.settings_pane == 0:
                self.settings_pane = 1
                self.settings_opt = 0
                self._refresh_settings_highlight()
                self._sync_settings_stats_timer()
                self._play_sfx("PS5_Select")
            elif self.settings_pane == 1:
                # Enter does NOT change value rows (Left/Right cycles those),
                # but action rows (Log Out, Shut Down) must confirm on Enter/A.
                opt = self.settings_rows[self.settings_opt]
                if (opt['action'] or opt.get('dropdown')) and opt['callback']:
                    self._play_sfx("PS5_Select")
                    opt['callback']()

    def _set_play_button_highlight(self, highlighted):
        """Toggle play button highlight: white bg + black text when selected."""
        if highlighted:
            self.play_box.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            self.play_btn.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0, 0, 0, 1))
            # Remove CSS class since we use Python override
            ctx = self.play_box.get_style_context()
            ctx.remove_class("highlighted")
        else:
            self.play_box.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
            self.play_btn.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            ctx = self.play_box.get_style_context()
            ctx.remove_class("highlighted")

    def _set_more_button_highlight(self, highlighted):
        """Toggle more button highlight: white bg + black text when selected."""
        if highlighted:
            self.more_box.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            self.more_btn.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0, 0, 0, 1))
        else:
            self.more_box.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
            self.more_btn.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))

    def _on_play_button_press(self, widget, event):
        """Handle Play button click — launch the selected game."""
        self._play_selected()
        return True

    def _on_more_button_press(self, widget, event):
        """Handle More options button click — placeholder."""
        _log("More options button pressed")
        return True

    def _nav_next_tab(self):
        _log("Nav: Next Tab")
        if self._dd_widget is not None:
            return
        self._play_sfx("PS5_Change")
        order = self.HEADER_TAB_IDS
        self._set_tab(order[(order.index(self.tab) + 1) % len(order)] if self.tab in order else 0)

    def _nav_prev_tab(self):
        _log("Nav: Prev Tab")
        if self._dd_widget is not None:
            return
        self._play_sfx("PS5_Change")
        order = self.HEADER_TAB_IDS
        self._set_tab(order[(order.index(self.tab) - 1) % len(order)] if self.tab in order else 0)

    def _nav_back(self):
        """Go back one menu level (B / ESC):
        settings options pane -> settings categories pane;
        settings categories pane -> games tab;
        games/apps tab -> no-op (stay)."""
        _log("Nav: Back (B/Esc)")
        self._play_sfx("Cancel")
        if self._dd_widget is not None:
            self._close_scale_dropdown()
            return True
        if self.control_center_open:
            if self.control_center_switch_open:
                self._hide_switch_menu()
            elif self.control_center_power_open:
                self.control_center_power_card.hide()
                self.control_center_power_card.set_no_show_all(True)
                self.control_center_power_open = False
            else:
                self._close_control_center()
            return True
        if self.tab_bar_focused:
            self._leave_tab_bar(commit=False)
            return
        if self.tab == 3:
            self._set_tab(0)
            return
        if self.tab == 1:
            self._set_tab(4)
            return
        if self.tab == 2:
            if self.settings_pane == 1:
                self.settings_pane = 0
                self.settings_opt = 0
                self._refresh_settings_highlight()
                self._sync_settings_stats_timer()
            else:
                self._set_tab(0)

    # ---- Keyboard ----

    def on_key(self, widget, event):
        if not self._startup_hidden:
            return True
        kv = event.keyval
        if kv == Gdk.KEY_Home:
            self._toggle_control_center()
            return True
        if self._dd_widget is not None:
            # Display Scale dropdown owns the keyboard while it is open.
            if kv == Gdk.KEY_Up:
                self._nav_up()
            elif kv == Gdk.KEY_Down:
                self._nav_down()
            elif kv == Gdk.KEY_Left:
                self._nav_left()
            elif kv == Gdk.KEY_Right:
                self._nav_right()
            elif kv in (Gdk.KEY_Page_Up, Gdk.KEY_KP_Page_Up):
                self._scale_dropdown_move(-3)
            elif kv in (Gdk.KEY_Page_Down, Gdk.KEY_KP_Page_Down):
                self._scale_dropdown_move(3)
            elif kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
                self._nav_activate()
            elif kv == Gdk.KEY_Escape:
                self._nav_back()
            return True
        if self._controller_owner == "game" and not self.control_center_open:
            # Leave ordinary keyboard input to the foreground game too.
            return False
        if self.control_center_open:
            if kv == Gdk.KEY_Left:
                self._nav_left()
            elif kv == Gdk.KEY_Right:
                self._nav_right()
            elif kv == Gdk.KEY_Up:
                self._nav_up()
            elif kv == Gdk.KEY_Down:
                self._nav_down()
            elif kv == Gdk.KEY_Return or kv == Gdk.KEY_KP_Enter:
                self._nav_activate()
            elif kv == Gdk.KEY_Escape:
                self._nav_back()
            return True
        self._dismiss_toast()
        _log(f"Key pressed: {Gdk.keyval_name(kv)}")
        # Ctrl+Alt+Delete = Log Out
        if (kv == Gdk.KEY_Delete
                and (event.state & Gdk.ModifierType.CONTROL_MASK)
                and (event.state & Gdk.ModifierType.MOD1_MASK)):
            _log("Ctrl+Alt+Delete -> Logout")
            self._on_logout()
            return True
        if kv == Gdk.KEY_q and (event.state & Gdk.ModifierType.CONTROL_MASK):
            _log("Ctrl+Q -> Quit")
            self.destroy()
            return True
        elif kv == Gdk.KEY_Right:
            self._nav_right(); return True
        elif kv == Gdk.KEY_Left:
            self._nav_left(); return True
        elif kv == Gdk.KEY_Up:
            self._nav_up(); return True
        elif kv == Gdk.KEY_Down:
            self._nav_down(); return True
        elif kv == Gdk.KEY_Tab:
            self._nav_next_tab(); return True
        elif kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._nav_activate(); return True
        elif kv == Gdk.KEY_Escape:
            self._nav_back(); return True
        # Settings options pane: type a value directly
        elif self.tab == 2 and self.settings_pane == 1:
            if self._dd_widget is not None:
                return True
            if self._is_printable_key(kv):
                self._show_text_input_dialog(); return True
        return False

    # ---- Gamepad (evdev) ----

    def _init_gamepad(self):
        if not HAVE_EVDEV:
            if not getattr(self, "_evdev_unavailable_logged", False):
                _log("evdev not available, gamepad disabled")
                self._evdev_unavailable_logged = True
            return False
        if self._pad_dev is not None or self._gamepad_scan_in_progress:
            return False

        self._gamepad_scan_in_progress = True

        def scan_devices():
            discovered = []
            scan_errors = []
            for path in sorted(glob.glob("/dev/input/event*")):
                dev = None
                try:
                    dev = evdev.InputDevice(path)
                    keys = dev.capabilities().get(ecodes.EV_KEY, [])
                except Exception as exc:
                    try:
                        if dev is not None:
                            dev.close()
                    except Exception:
                        pass
                    scan_errors.append(f"{path}: {exc}")
                    continue
                discovered.append((dev, keys))

            primary = next((dev for dev, keys in discovered
                            if ecodes.BTN_SOUTH in keys and
                            ecodes.BTN_START in keys), None)
            if primary is None:
                names = [f"{dev.name} ({dev.path})"
                         for dev, _keys in discovered[:8]]
                for dev, _keys in discovered:
                    try:
                        dev.close()
                    except Exception:
                        pass
                GLib.idle_add(self._finish_gamepad_scan_missing,
                              len(discovered), names, scan_errors)
                return
            GLib.idle_add(self._finish_gamepad_scan_found,
                          discovered, primary, scan_errors)

        threading.Thread(target=scan_devices, name="gamepad-discovery",
                         daemon=True).start()
        return False

    def _finish_gamepad_scan_missing(self, device_count, names, scan_errors):
        self._gamepad_scan_in_progress = False
        now = time.monotonic()
        if now - self._last_gamepad_scan_log >= 10:
            detail = "; ".join(scan_errors[:4])
            suffix = "; ".join(part for part in (", ".join(names), detail) if part)
            _log(f"No gamepad found in {device_count} readable input devices; "
                 f"retrying{': ' + suffix if suffix else ''}")
            self._last_gamepad_scan_log = now
        return False

    def _finish_gamepad_scan_found(self, discovered, primary, scan_errors):
        self._gamepad_scan_in_progress = False
        if self._pad_dev is not None:
            for dev, _keys in discovered:
                try:
                    dev.close()
                except Exception:
                    pass
            return False
        if scan_errors:
            now = time.monotonic()
            if now - self._last_gamepad_scan_log >= 10:
                _log("Some input nodes were unreadable: " + "; ".join(scan_errors[:4]))
                self._last_gamepad_scan_log = now

        self._pad_dev = primary
        self._pad_devices = [primary]
        _log(f"Gamepad found: {primary.name} ({primary.path})")
        primary_hardware = self._input_device_hardware_id(primary)
        info = getattr(primary, "info", None)
        if (getattr(info, "vendor", 0), getattr(info, "product", 0)) == (0x3537, 0x100B):
            self._raw_hid_capture_stop.clear()
            threading.Thread(
                target=self._raw_hid_capture_worker,
                args=(primary_hardware,),
                name="gamesir-share-capture",
                daemon=True).start()
        capture_candidates = {
            getattr(ecodes, name, None)
            for name in ("KEY_RECORD", "KEY_SYSRQ", "KEY_PRINT",
                         "KEY_SCREENSHOT", "KEY_CAMERA")
        }
        capture_candidates.discard(None)
        for dev, keys in discovered:
            if dev is not primary:
                codes = capture_candidates.intersection(keys)
                same_hardware = (
                    primary_hardware is not None and
                    self._input_device_hardware_id(dev) == primary_hardware)
                if codes and same_hardware:
                    self._capture_devices.append(dev)
                    self._capture_device_codes[dev.fd] = codes
                    watch_id = GLib.io_add_watch(
                        dev.fd, GLib.IO_IN, self._on_capture_readable)
                    self._capture_watch_ids.append(watch_id)
                    _log(f"Capture-button companion found: {dev.name} "
                         f"({dev.path}), codes={sorted(codes)}")
                else:
                    if codes:
                        _log(f"Ignoring unrelated capture-capable input: "
                             f"{dev.name} ({dev.path})")
                    dev.close()
                continue
            # KEY_RECORD is the normal Xbox Series Share event. Some generic
            # HID controllers identify a dedicated capture key as KEY_SYSRQ or
            # KEY_CAMERA. Happy1 is only a fallback when it is not part of the
            # four-button D-pad mapping used by some gamepads.
            happy_codes = [getattr(ecodes, f"BTN_TRIGGER_HAPPY{i}", None)
                           for i in range(1, 5)]
            happy1 = happy_codes[0]
            if happy1 is not None and happy1 in keys and not all(
                    code in keys for code in happy_codes if code is not None):
                capture_candidates.add(happy1)
            self._capture_button_codes.update(
                code for code in capture_candidates
                if code is not None and code in keys)
            watch_id = GLib.io_add_watch(dev.fd, GLib.IO_IN, self._on_pad_readable)
            self._pad_watch_ids.append(watch_id)
            if dev is primary:
                self._pad_src = watch_id

        if self._capture_button_codes:
            _log(f"Dedicated capture button code(s): {sorted(self._capture_button_codes)}")
        if not self._capture_button_codes and not self._capture_devices:
            _log("No recognized capture button on gamepad or companion input nodes")
        if self._gamepad_passthrough_active:
            _log("Controller discovered while a game is focused; leaving it available to the game")
        else:
            try:
                for dev in self._pad_devices:
                    dev.grab()
                    _log(f"Controller interface grabbed by DE: {dev.path}")
            except Exception as e:
                _log(f"Controller interface grab failed (may need permissions): {e}")
        self._on_controller_connected()
        return False

    @staticmethod
    def _input_device_hardware_id(dev):
        """Return a stable physical-device ID shared by evdev siblings."""
        event_name = os.path.basename(dev.path)
        hardware = ShellWindow._sysfs_usb_hardware_id(
            os.path.join("/sys/class/input", event_name, "device"))
        if hardware:
            return hardware
        info = getattr(dev, "info", None)
        vendor = getattr(info, "vendor", 0)
        product = getattr(info, "product", 0)
        phys = getattr(dev, "phys", "") or ""
        phys = re.sub(r"/input\d+(?:/.*)?$", "", phys)
        if phys:
            return f"phys:{vendor:04x}:{product:04x}:{phys}"
        if vendor or product:
            return f"id:{vendor:04x}:{product:04x}"
        return None

    @staticmethod
    def _sysfs_usb_hardware_id(sysfs_path):
        current = os.path.realpath(sysfs_path)
        while current and current != os.path.dirname(current):
            if (os.path.isfile(os.path.join(current, "idVendor")) and
                    os.path.isfile(os.path.join(current, "idProduct")) and
                    os.path.isfile(os.path.join(current, "busnum"))):
                try:
                    with open(os.path.join(current, "idVendor"), encoding="ascii") as f:
                        vendor = f.read().strip()
                    with open(os.path.join(current, "idProduct"), encoding="ascii") as f:
                        product = f.read().strip()
                    return f"usb:{vendor}:{product}:{current}"
                except OSError:
                    pass
            current = os.path.dirname(current)
        return None

    def _raw_hid_capture_nodes(self, expected_hardware):
        nodes = []
        for sysfs in glob.glob("/sys/class/hidraw/hidraw*"):
            try:
                with open(os.path.join(sysfs, "device", "uevent"),
                          encoding="ascii", errors="ignore") as uevent_file:
                    fields = dict(line.split("=", 1) for line in
                                  uevent_file.read().splitlines()
                                  if "=" in line)
            except OSError:
                continue
            parts = fields.get("HID_ID", "").split(":")
            if len(parts) != 3:
                continue
            try:
                bus, vendor, product = (int(value, 16) for value in parts)
            except ValueError:
                continue
            if (bus != 3 or vendor != 0x3537 or product != 0x100B):
                continue
            hardware = self._sysfs_usb_hardware_id(
                os.path.join(sysfs, "device"))
            if expected_hardware and hardware != expected_hardware:
                continue
            nodes.append((os.path.join("/dev", os.path.basename(sysfs)),
                          fields.get("HID_NAME", "GameSir HID")))
        return nodes

    def _raw_hid_capture_worker(self, expected_hardware):
        """Read the Cyclone 2's real Share-button state from its vendor HID report.

        Its keyboard interface emits PrintScreen as an instantaneous tap, so it
        cannot convey how long Share was held. The 0x12 vendor report carries
        the physical held state; 0x0F/0xF2 is its read-only input-stream keepalive.
        """
        last_error_log = 0.0
        last_missing_log = 0.0
        while not self._raw_hid_capture_stop.is_set():
            connected = False
            nodes = self._raw_hid_capture_nodes(expected_hardware)
            if not nodes and time.monotonic() - last_missing_log >= 10:
                _log("GameSir capture HID node not found for the connected controller")
                last_missing_log = time.monotonic()
            for path, name in nodes:
                if self._raw_hid_capture_stop.is_set():
                    return
                fd = None
                try:
                    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
                    _log(f"Opening GameSir capture HID: {name} ({path})")
                    probe_until = time.monotonic() + 1.5
                    last_heartbeat = 0.0
                    live = False
                    while (time.monotonic() < probe_until and
                           not self._raw_hid_capture_stop.is_set()):
                        now = time.monotonic()
                        if now - last_heartbeat >= 0.4:
                            os.write(fd, bytes([0x0F, 0xF2]) + bytes(62))
                            last_heartbeat = now
                        readable, _, _ = select.select([fd], [], [], 0.05)
                        if not readable:
                            continue
                        report = os.read(fd, 128)
                        if (len(report) >= 61 and report[0] == 0x12 and
                                any(report[1:5]) or
                                (len(report) >= 61 and report[0] == 0x12 and
                                 report[36] != 0)):
                            live = True
                            break
                    if not live:
                        os.close(fd)
                        fd = None
                        continue

                    connected = True
                    GLib.idle_add(self._set_raw_hid_capture_active, True, path)
                    _log(f"GameSir Share held-state stream active: {path}")
                    last_heartbeat = 0.0
                    while not self._raw_hid_capture_stop.is_set():
                        now = time.monotonic()
                        if now - last_heartbeat >= 0.4:
                            os.write(fd, bytes([0x0F, 0xF2]) + bytes(62))
                            last_heartbeat = now
                        readable, _, _ = select.select([fd], [], [], 0.05)
                        if not readable:
                            continue
                        report = os.read(fd, 128)
                        if len(report) < 61 or report[0] != 0x12:
                            continue
                        pressed = bool(report[60] & 0x02)
                        if pressed != self._raw_hid_capture_button_down:
                            self._raw_hid_capture_button_down = pressed
                            GLib.idle_add(
                                self._handle_capture_button,
                                ecodes.KEY_RECORD,
                                1 if pressed else 0,
                                f"hidraw:{path}")
                    break
                except (OSError, ValueError) as exc:
                    if time.monotonic() - last_error_log >= 10:
                        _log(f"GameSir capture HID unavailable ({path}): {exc}")
                        last_error_log = time.monotonic()
                finally:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
            if connected or not self._raw_hid_capture_stop.is_set():
                GLib.idle_add(self._set_raw_hid_capture_active, False, "")
            if not self._raw_hid_capture_stop.wait(1.0):
                continue

    def _set_raw_hid_capture_active(self, active, path):
        self._raw_hid_capture_active = active
        if not active:
            self._raw_hid_capture_button_down = False
        return False

    def _on_pad_readable(self, fd, condition):
        dev = next((item for item in self._pad_devices if item.fd == fd), None)
        if dev is None:
            return False
        try:
            for event in dev.read():
                self._handle_pad_event(event)
        except BlockingIOError:
            pass
        except Exception as e:
            _log(f"Pad read error: {e}")
            GLib.idle_add(self._on_controller_disconnected)
            return False
        return True

    def _on_capture_readable(self, fd, condition):
        dev = next((item for item in self._capture_devices if item.fd == fd), None)
        if dev is None:
            return False
        try:
            for event in dev.read():
                if self._raw_hid_capture_active:
                    continue
                if (event.type == ecodes.EV_KEY and
                        event.code in self._capture_device_codes.get(fd, set())):
                    self._handle_capture_button(
                        event.code, event.value, dev.path)
        except BlockingIOError:
            pass
        except Exception as exc:
            _log(f"Capture-button input read failed ({dev.path}): {exc}")
            return False
        return True

    def _handle_pad_event(self, event):
        if event.type == ecodes.EV_KEY:
            self._handle_pad_button(event.code, event.value)
        elif event.type == ecodes.EV_ABS:
            self._handle_pad_abs(event.code, event.value)

    def _dismiss_toast(self):
        if hasattr(self, '_toast_label') and self._toast_label.get_visible():
            self._hide_toast()
        if hasattr(self, '_toast_timeout') and self._toast_timeout:
            try:
                GLib.source_remove(self._toast_timeout)
            except Exception:
                pass
            self._toast_timeout = 0

    def _handle_pad_button(self, code, value):
        # Capture remains a global action even while the game owns the rest
        # of the controller or the startup animation is still playing.
        if code in self._capture_button_codes:
            self._handle_capture_button(
                code, value, self._pad_dev.path if self._pad_dev else "gamepad")
            return
        if not self._startup_hidden:
            return
        if code == ecodes.BTN_MODE:
            if value == 1:
                self._guide_control_center_pending = True
                _log("Guide pressed; waiting for release before Super+Shift+Space dispatch")
            elif value == 0 and self._guide_control_center_pending:
                self._guide_control_center_pending = False
                GLib.idle_add(self._dispatch_control_center_shortcut)
            return
        # While an external game owns focus, its input stream is passed through
        # untouched. The DE keeps only the Guide button as a global action.
        owner = self._controller_owner
        if self._bridge_down and not self._pad_bridge_active():
            self._bridge_release_all()
        if owner == "game" and self._pad_bridge_active():
            self._bridge_button(code, value)
            return
        if owner == "game" and not self.control_center_open:
            if self._game_input_probe_remaining > 0:
                self._game_input_probe_remaining -= 1
                _log(f"Post-resume controller probe: EV_KEY code={code}, "
                     f"value={value}; DE observes the ungrabbed device")
            if (value == 1 and self._game_session_active and
                    self._launch_cover is not None):
                _log(f"In-game controller input observed (code={code}); removing launch cover")
                self._hide_launch_cover()
            return
        dpad_names = (
            ("BTN_DPAD_UP", self._nav_up),
            ("BTN_DPAD_DOWN", self._nav_down),
            ("BTN_DPAD_LEFT", self._nav_left),
            ("BTN_DPAD_RIGHT", self._nav_right),
            ("KEY_UP", self._nav_up),
            ("KEY_DOWN", self._nav_down),
            ("KEY_LEFT", self._nav_left),
            ("KEY_RIGHT", self._nav_right),
        )
        for button_name, navigate in dpad_names:
            if code == getattr(ecodes, button_name, None):
                if value == 1:
                    self._dismiss_toast()
                    navigate()
                return
        if self.control_center_open:
            if value == 1:
                if code == ecodes.BTN_EAST:
                    self._nav_back()
                elif code == ecodes.BTN_SOUTH:
                    self._nav_activate()
            return
        # Select/View has no DE action and must never be repurposed as capture.
        if code == ecodes.BTN_SELECT:
            return
        # Other controls only act on press (value=1), not release (value=0).
        if value != 1:
            return
        self._dismiss_toast()

        # A button (BTN_SOUTH / BTN_A) = activate
        if code == ecodes.BTN_SOUTH:
            _log("Pad: A pressed")
            self._nav_activate()

        # B button (BTN_EAST) = back / undo previous input
        elif code == ecodes.BTN_EAST:
            _log("Pad: B pressed -> back")
            self._nav_back()

        # Start (BTN_START) = home / reset to games tab
        elif code == ecodes.BTN_START:
            _log("Pad: Start pressed -> home")
            self._set_tab(0)

        # L1 (BTN_TL) = previous tab
        elif code == ecodes.BTN_TL:
            _log("Pad: L1 pressed")
            self._nav_prev_tab()

        # R1 (BTN_TR) = next tab
        elif code == ecodes.BTN_TR:
            _log("Pad: R1 pressed")
            self._nav_next_tab()
        else:
            _log(f"Pad: unmapped button event code={code}")

    def _handle_capture_button(self, code, value, source="unknown"):
        if value == 1 and self._share_press_timer is None:
            self._share_long_press_fired = False
            self._share_press_started = time.monotonic()
            self._share_press_timer = GLib.timeout_add(
                700, self._on_share_long_press)
            _log(f"Capture button pressed (code={code}, source={source})")
        elif value == 0:
            if self._share_press_timer is not None:
                GLib.source_remove(self._share_press_timer)
                self._share_press_timer = None
                held_for = (time.monotonic() - self._share_press_started
                            if self._share_press_started is not None else 0)
                _log(f"Capture button released after {held_for:.2f}s "
                     f"(code={code}, source={source})")
                self._share_press_started = None
                if not self._share_long_press_fired:
                    self._dismiss_toast()
                    GLib.idle_add(self._do_screenshot)
            elif self._share_long_press_fired:
                self._share_long_press_fired = False
                self._share_press_started = None

    # ---- Multi-app sessions: freeze, resume, Alt+Tab switcher ----

    SESSION_FREEZE_DELAY = 1.5   # seconds in the background before freezing
    _shell_layer_name = "overlay"
    switcher_open = False
    _switcher_window = None
    _switcher_area = None
    _switcher_items = []
    _switcher_sel = 0
    _switcher_kb = False
    _switcher_timeout = None
    _switcher_rects = []
    _switcher_hat = 0
    _session_signature = None
    _home_fg_ts = 0.0

    def _proc_table(self):
        """pid -> (ppid, pgrp, session) for every process, from /proc."""
        table = {}
        try:
            names = os.listdir("/proc")
        except OSError:
            return table
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", "rb") as handle:
                    data = handle.read().decode("utf-8", "ignore")
                rest = data[data.rindex(")") + 2:].split()
                table[int(name)] = (int(rest[1]), int(rest[2]), int(rest[3]))
            except (OSError, ValueError, IndexError):
                continue
        return table

    def _record_process_ids(self, record):
        """Every process belonging to a tracked app/game (never the shell)."""
        table = self._proc_table()
        if record.get("kind") == "game":
            roots = set(self._find_game_processes_for(
                record.get("appid"), record.get("name"),
                record.get("pre_pids", set())))
        else:
            pgid = record.get("pgid")
            roots = {pid for pid, (_pp, pg, sid) in table.items()
                     if pgid is not None and (pg == pgid or sid == pgid)}
        pids = set(roots)
        grew = True
        while grew:
            grew = False
            for pid, (ppid, _pg, _sid) in table.items():
                if ppid in pids and pid not in pids:
                    pids.add(pid)
                    grew = True
        # Never stop the shell itself or anything it runs inside of.
        protected = {1, os.getpid()}
        pid = os.getpid()
        while pid in table and table[pid][0] > 1:
            pid = table[pid][0]
            protected.add(pid)
        return pids - protected

    def _freeze_record(self, record):
        if record.get("frozen"):
            return
        pids = self._record_process_ids(record)
        if not pids:
            return
        for pid in sorted(pids, reverse=True):
            try:
                os.kill(pid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
            except OSError as exc:
                _log(f"Could not freeze {pid}: {exc}")
        record["frozen"] = True
        record["frozen_pids"] = pids
        _log(f"Froze {record.get('name')} ({len(pids)} process(es))")

    def _thaw_record(self, record):
        if not record.get("frozen"):
            return
        pids = set(record.get("frozen_pids") or ())
        pids |= self._record_process_ids(record)
        for pid in sorted(pids):
            try:
                os.kill(pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
            except OSError as exc:
                _log(f"Could not thaw {pid}: {exc}")
        record["frozen"] = False
        record["frozen_pids"] = set()
        _log(f"Resumed {record.get('name')} ({len(pids)} process(es))")

    def _thaw_all_records(self):
        for record in list(self._opened_applications):
            self._thaw_record(record)

    def _de_is_foreground(self):
        if self._shell_layer_shell:
            return self._shell_layer_name in ("overlay", "top")
        return self.is_active()

    def _app_owns_screen(self):
        """True while the user has deliberately put a tracked app/game in front.

        Incidental DE focus events and old Home timers must not pull Home back
        over it; only an explicit Home request (or the app exiting) may.
        """
        if self._user_requested_de_foreground or self.control_center_open:
            return False
        if self._front_record_id is None or self._de_is_foreground():
            return False
        return any(r.get("id") == self._front_record_id
                   for r in self._opened_applications)

    def _foreground_record(self):
        """The tracked app/game currently in front, or None when Home is."""
        if self._de_is_foreground() or not self._opened_applications:
            return None
        record = next((r for r in self._opened_applications
                       if r.get("id") == self._front_record_id), None)
        if record is not None:
            return record
        return max(self._opened_applications,
                   key=lambda r: r.get("last_foreground",
                                       r.get("opened_at", 0.0)))

    def _session_reconcile(self):
        """Keep the front item running and freeze everything behind it.

        One declarative pass instead of freeze/resume calls scattered through
        every launch, Home and focus path: whatever is in front is thawed,
        anything else is frozen after it has been in the background a moment.
        """
        try:
            records = list(self._opened_applications)
            now = time.monotonic()
            front = self._foreground_record()
            if front is None:
                self._home_fg_ts = now
            # Only freeze/minimize what is behind once the compositor has
            # confirmed the front window really is on top; otherwise a
            # visible window could be frozen (and stop taking input).
            safe = front is None or front.get("focus_ok", True)
            for record in records:
                if record is front:
                    record["last_foreground"] = now
                    record["bg_since"] = None
                    if record.get("minimized"):
                        self._focus_record_window(record)
                    if record.get("frozen"):
                        self._thaw_record(record)
                    continue
                if record.get("bg_since") is None:
                    record["bg_since"] = now
                if not safe:
                    if record.get("frozen"):
                        self._thaw_record(record)
                    continue
                # Everything not in front goes behind the DE (minimized) at
                # once; the DE then sits between it and the front app.
                if (not record.get("minimized") and
                        self._launch_cover is None and
                        now - record["bg_since"] >= 0.4):
                    record["minimized"] = True
                    self._wm_submit(self._minimize_record_window, record)
                if (not record.get("frozen") and
                        self._launch_cover is None and
                        now - record["bg_since"] >= self.SESSION_FREEZE_DELAY):
                    self._freeze_record(record)
            self._sync_controller_ownership(front)
            signature = tuple(r.get("id") for r in records)
            if signature != self._session_signature:
                self._session_signature = signature
                self._update_home_app_info()
        except Exception as exc:
            _log(f"Session reconcile failed: {exc}")
        return True

    _layer_changed_at = 0.0

    def _grab_pad_devices(self):
        """Grab the controller for the shell without touching the owner."""
        for dev in self._pad_devices:
            try:
                dev.grab()
            except Exception:
                pass   # already grabbed by us
        self._gamepad_passthrough_active = False

    def _sync_controller_ownership(self, front):
        """Make controller routing match what is actually on screen.

        Launch, Home, resume and focus paths each set the owner themselves and
        could leave it out of step (input going to a hidden DE, or to nothing).
        Every pass compares the layout with the routing and repairs a mismatch
        once the layers have settled.
        """
        if (time.monotonic() - self._layer_changed_at < 1.0 or
                not self._startup_hidden or self._launch_cover is not None):
            return
        if self.control_center_open:
            owner, grabbed = "control_center", True
        elif front is None:
            owner, grabbed = "de", True
        elif (front.get("id") == self._bridge_launch_id and
              self._bridge_kbd is not None):
            owner, grabbed = "game", True        # shell types keys into the app
        else:
            owner, grabbed = "game", False       # the app reads the pad itself
        if owner != "game" and self._controller_owner != owner:
            _log(f"Controller routing repaired: {self._controller_owner} -> {owner}")
            self._set_controller_owner(owner)
        if owner == "game":
            if self._controller_owner != "game" or (
                    not grabbed and not self._gamepad_passthrough_active):
                _log("Controller routing repaired: handing it to the front app")
                if grabbed:
                    self._set_controller_owner("game")
                else:
                    self._ungrab_gamepad()
            if grabbed and self._gamepad_passthrough_active:
                self._grab_pad_devices()
        elif self._gamepad_passthrough_active:
            self._regrab_gamepad()

    def _running_app_record(self, app):
        key = app.get("desktop_id") or app.get("name")
        for record in getattr(self, "_opened_applications", []):
            if record.get("kind") == "app" and record.get("app_key") == key:
                if self._opened_application_is_running(record):
                    return record
        return None

    def _record_window_matchers(self, record):
        if record.get("kind") == "game":
            appid = record.get("appid")
            return [f"app_id:steam_app_{appid}", f"title:{record.get('name')}"]
        app = record.get("app") or {}
        desktop_id = (app.get("desktop_id") or "")
        if desktop_id.endswith(".desktop"):
            desktop_id = desktop_id[:-8]
        matchers = []
        if desktop_id:
            matchers.append(f"app_id:{desktop_id}")
        if record.get("name"):
            matchers.append(f"title:{record['name']}")
        return matchers

    # Window-manager operations run on one worker thread, in order, so a
    # slow wlrctl call never stalls the UI and a minimize can never overtake
    # the focus that was requested before it.
    _wm_queue = None

    _io_queue = None

    def _io_submit(self, func, *args):
        """Run blocking work (pactl, D-Bus, /proc) off the UI thread, in order."""
        if self._io_queue is None:
            import queue
            self._io_queue = queue.Queue()
            threading.Thread(target=self._io_worker, name="io-ops",
                             daemon=True).start()
        self._io_queue.put((func, args))

    def _io_worker(self):
        while True:
            func, args = self._io_queue.get()
            try:
                func(*args)
            except Exception as exc:
                _log(f"Background task failed: {exc}")

    def _wm_submit(self, func, *args):
        if self._wm_queue is None:
            import queue
            self._wm_queue = queue.Queue()
            threading.Thread(target=self._wm_worker, name="wm-ops",
                             daemon=True).start()
        self._wm_queue.put((func, args))

    def _wm_worker(self):
        while True:
            func, args = self._wm_queue.get()
            try:
                func(*args)
            except Exception as exc:
                _log(f"Window operation failed: {exc}")

    def _record_name_tokens(self, record):
        """Every name a record's window might report as its app_id."""
        names = set()
        if record.get("kind") == "game":
            names.add(f"steam_app_{record.get('appid')}")
            return names
        app = record.get("app") or {}
        desktop_id = (app.get("desktop_id") or "")
        if desktop_id.endswith(".desktop"):
            desktop_id = desktop_id[:-8]
        try:
            exe = os.path.basename(shlex.split(app.get("exec", "") or "x")[0])
        except ValueError:
            exe = ""
        for token in (desktop_id, desktop_id.rsplit(".", 1)[-1],
                      record.get("name", ""), exe):
            if token:
                names.add(token.lower())
        command = record.get("command") or ""
        m = re.search(r"--command=(\S+)", command)
        if m:
            names.add(m.group(1).lower())
        m = re.search(r"flatpak run\b.*?\s([A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+)(?:\s|$)",
                      command)
        if m:
            names.add(m.group(1).lower())
        return names

    def _match_toplevels(self, entries, record):
        names = self._record_name_tokens(record)
        hits = [e for e in entries
                if e["app_id"] and e["app_id"].lower() in names]
        if hits:
            return hits
        hint = (record.get("name") or "").lower()
        if hint:
            hits = [e for e in entries if hint in e["title"].lower()]
        if record.get("kind") == "game" and not hits:
            hits = [e for e in entries
                    if hint and hint in e["title"].lower()]
        return hits

    def _window_action(self, action, record):
        """Minimize or focus a record's window. True when it was done (focus: verified)."""
        client = _WaylandToplevels()
        try:
            client.open()
            hits = self._match_toplevels(list(client.toplevels.values()), record)
            if not hits:
                _log(f"No window matched {record.get('name')} (looked for "
                     f"{sorted(self._record_name_tokens(record))}); open "
                     f"windows: {[(e['app_id'], e['title']) for e in client.toplevels.values()]}")
                return False
            if action == "minimize":
                for entry in hits:
                    if 1 not in entry["state"]:
                        client.request(entry["id"], client.OP_SET_MINIMIZED)
                client.roundtrip()
                return True
            target = hits[0]
            client.request(target["id"], client.OP_UNSET_MINIMIZED)
            if client.seat_id is not None:
                client.request(target["id"], client.OP_ACTIVATE, client.seat_id)
            client.roundtrip()
            client.roundtrip()
            entry = client.toplevels.get(target["id"], target)
            ok = 2 in entry["state"] and 1 not in entry["state"]
            _log(f"Window focus {record.get('name')}: "
                 f"{'verified' if ok else 'not confirmed'} "
                 f"({target['app_id']} / {target['title']})")
            return ok
        except Exception as exc:
            _log(f"Window protocol {action} failed: {exc}")
            return self._wlrctl_fallback(action, record)
        finally:
            client.close()

    def _wlrctl_fallback(self, action, record):
        wlrctl = shutil.which("wlrctl")
        if not wlrctl:
            if not getattr(self, "_wlrctl_missing_logged", False):
                self._wlrctl_missing_logged = True
                _log("Compositor window control unavailable (no "
                     "foreign-toplevel protocol, no wlrctl).")
            return False
        for token in sorted(self._record_name_tokens(record)):
            matcher = f"app_id:{token}"
            try:
                if subprocess.run([wlrctl, "toplevel", "find", matcher],
                                  capture_output=True, timeout=2).returncode:
                    continue
                if action == "focus":
                    subprocess.run([wlrctl, "toplevel", "unminimize", matcher],
                                   capture_output=True, timeout=2)
                subprocess.run([wlrctl, "toplevel", action, matcher],
                               capture_output=True, timeout=2)
                return action == "minimize"   # focus cannot be verified here
            except Exception as exc:
                _log(f"wlrctl {action} failed: {exc}")
                return False
        return False

    def _minimize_record_window(self, record):
        if (record.get("id") == self._front_record_id
                and not self._de_is_foreground()):
            return      # never hide the window the user is looking at
        self._window_action("minimize", record)

    def _focus_record_window(self, record, *_ignored):
        """Raise (and un-minimize) one tracked window; runs off the UI thread."""
        record["minimized"] = False
        record["focus_ok"] = False       # until the compositor confirms it
        self._wm_submit(self._focus_record_window_blocking, record)
        return False

    def _focus_record_window_blocking(self, record):
        if self._window_action("focus", record):
            record["focus_ok"] = True
            return
        command = record.get("command") or ""
        if record.get("kind") == "app" and "flatpak run" in command:
            # Flatpak apps are single-instance: running them again just
            # raises the existing window.
            try:
                subprocess.Popen(
                    command, shell=True, env=_gpu_offload_env(),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True)
                _log(f"Raised {record.get('name')} by re-running its launcher")
                return
            except Exception as exc:
                _log(f"Could not raise {record.get('name')}: {exc}")
        if record.get("kind") != "game":   # games already got their own nudge
            self._send_labwc_previous_window_immediate()

    def _resume_app_record(self, record):
        """Bring a running (possibly frozen) app back to the front."""
        _log(f"Resume app: {record.get('name')}")
        self._cancel_home_foreground_enforcement()
        de_was_foreground = self._de_is_foreground()
        self._close_switcher(restore=False)
        self._active_game_appid = None
        self._active_game_name = ""
        self._game_session_active = False
        self._active_external_app = True
        self._active_external_launch_id = record["id"]
        self._front_record_id = record["id"]
        self._launch_game_seen_at = None
        self._game_handoff_confirmed = False
        if self._focus_restore_timer is not None:
            try:
                GLib.source_remove(self._focus_restore_timer)
            except Exception:
                pass
            self._focus_restore_timer = None
        self._user_requested_de_foreground = False
        record["last_foreground"] = time.monotonic()
        record["focus_ok"] = False
        self._pause_music()
        use_bridge = bool(record.get("bridge") and self._bridge_keyboard_ready())
        self._bridge_launch_id = record["id"] if use_bridge else None
        if use_bridge:
            self._set_controller_owner("game")
            self._bridge_release_all()
        else:
            self._ungrab_gamepad()
        if de_was_foreground:
            remap_shell = bool(self._shell_layer_shell and self.get_mapped())
            if remap_shell:
                self.hide()
            self.set_accept_focus(False)
            self._set_shell_layer("bottom")
            self.set_keep_above(False)
            if remap_shell:
                self.show()
            elif not self._shell_layer_shell:
                self.iconify()
        self._session_reconcile()      # thaws it before it is asked to focus
        GLib.timeout_add(150, self._focus_record_window, record)
        if record.get("app") is not None:
            self._schedule_promote(name=record.get("name"), app=record["app"])
        self._update_play_button_label()

    def _resume_record(self, record):
        if record.get("kind") == "game":
            self._close_switcher(restore=False)
            record["focus_ok"] = False
            self._resume_game_record(record.get("appid"), record.get("name"))
            self._bridge_launch_id = None
            self._ungrab_gamepad()
            self._session_reconcile()
            self._resume_background_audio()
        else:
            self._resume_app_record(record)

    # ---- App switcher: Control Center sub-menu (Alt+Tab opens it too) ----

    control_center_switch_open = False
    _front_record_id = None
    control_center_switch_card = None
    control_center_switch_box = None
    control_center_switch_buttons = []
    control_center_switch_choice_idx = 0
    _switch_items = []

    def _switcher_items_now(self):
        records = self._refresh_opened_applications()
        front = self._foreground_record()
        now = time.monotonic()
        items = [{"kind": "home", "name": "Home",
                  "ts": now if front is None else self._home_fg_ts}]
        for record in records:
            items.append({
                "kind": record.get("kind", "app"), "name": record.get("name", ""),
                "record": record,
                "ts": now if record is front else record.get(
                    "last_foreground", record.get("opened_at", 0.0))})
        items.sort(key=lambda item: -item["ts"])
        return items

    def _cc_switcher_cell_index(self):
        for index, item in enumerate(self.control_center_items):
            if item["name"] == "App Switcher":
                return index
        return None

    @staticmethod
    def _draw_switcher_icon(height):
        """Two overlapping windows, in the same white line style as the other icons."""
        height = max(8, int(height))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, height, height)
        cr = cairo.Context(surface)
        line = height * 0.075
        cr.set_line_width(line)
        cr.set_source_rgba(1, 1, 1, 1)
        corner = height * 0.1
        side = height * 0.52
        for (x, y, fill) in ((height * 0.32, height * 0.14, False),
                             (height * 0.16, height * 0.34, True)):
            ShellWindow._rounded_rect_path(cr, x, y, side, side * 0.8, corner)
            if fill:
                cr.set_source_rgba(0, 0, 0, 0.0)
                cr.set_operator(cairo.OPERATOR_CLEAR)
                cr.fill_preserve()
                cr.set_operator(cairo.OPERATOR_OVER)
                cr.set_source_rgba(1, 1, 1, 1)
            cr.stroke()
        surface.flush()
        return Gdk.pixbuf_get_from_surface(surface, 0, 0, height, height)

    def _rebuild_switch_menu(self, items):
        box = self.control_center_switch_box
        for child in box.get_children():
            box.remove(child)
        self.control_center_switch_buttons = []
        kinds = {"home": "Home", "game": "Game", "app": "App"}
        for index, item in enumerate(items):
            marker = "●  " if index == 0 else "    "
            button = Gtk.Button(label=f"{marker}{item['name']}   ·   {kinds.get(item['kind'], '')}")
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.set_size_request(-1, self._sh_pct(4.8))
            button.set_can_focus(True)
            child = button.get_child()
            if child is not None:
                child.set_halign(Gtk.Align.START)
                child.set_ellipsize(Pango.EllipsizeMode.END)
                child.set_max_width_chars(34)
            button.connect("clicked", self._on_cc_switch_choice, index)
            self.control_center_switch_buttons.append(button)
            box.pack_start(button, False, False, 0)

    def _show_control_center_switch_menu(self, step=1):
        if self.control_center_switch_card is None:
            return False
        items = self._switcher_items_now()
        if len(items) < 2:
            self._show_toast("No other apps or games are open")
            return False
        if self.control_center_power_open:
            self.control_center_power_card.hide()
            self.control_center_power_card.set_no_show_all(True)
            self.control_center_power_open = False
        self._switch_items = items
        self._switch_kind = "apps"
        cell = self._cc_switcher_cell_index() or 0
        w = self._sw_pct(20)
        self.control_center_switch_card.set_margin_start(max(0,
            self._sw_pct((100 - CC_CELL_PCT * len(self.control_center_items)) / 2)
            + self._sw_pct(CC_CELL_PCT) * cell
            + self._sw_pct(CC_CELL_PCT / 2) - w // 2))
        self._rebuild_switch_menu(items)
        self.control_center_switch_choice_idx = 1 if step > 0 else len(items) - 1
        card = self.control_center_switch_card
        card.set_no_show_all(False)
        card.show_all()
        card.set_no_show_all(True)
        self.control_center_switch_open = True
        self._update_control_center_switch_focus()
        return True

    def _update_control_center_switch_focus(self):
        for index, button in enumerate(self.control_center_switch_buttons):
            if index == self.control_center_switch_choice_idx:
                button.override_background_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.27, 0.39, 0.62, 1))
                button.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            else:
                button.override_background_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.10, 0.12, 0.16, 0.98))
                button.override_color(
                    Gtk.StateFlags.NORMAL, Gdk.RGBA(0.78, 0.81, 0.87, 1))

    def _move_control_center_switch_choice(self, delta):
        if not self.control_center_switch_buttons:
            return
        self.control_center_switch_choice_idx = (
            self.control_center_switch_choice_idx + delta
        ) % len(self.control_center_switch_buttons)
        self._update_control_center_switch_focus()
        self._play_sfx("PS5_Change")
        self._switcher_touch()

    def _hide_switch_menu(self):
        was_open = self.control_center_switch_open
        self.control_center_switch_open = False
        if self.control_center_switch_card is not None:
            self.control_center_switch_card.hide()
            self.control_center_switch_card.set_no_show_all(True)
        if self._switcher_timeout is not None:
            try:
                GLib.source_remove(self._switcher_timeout)
            except Exception:
                pass
            self._switcher_timeout = None
        if self._switcher_kb:
            self._switcher_kb = False
            win = getattr(self, "control_center_window", None)
            if win is not None:
                try:
                    GtkLayerShell.set_keyboard_mode(
                        win, GtkLayerShell.KeyboardMode.NONE)
                except Exception:
                    pass
        return was_open

    def _close_switcher(self, restore=True):
        """Kept for the resume paths: closes the sub-menu if it is open."""
        self._hide_switch_menu()

    def _on_cc_switch_choice(self, _button, index):
        items = self._switch_items
        if not (0 <= index < len(items)):
            return
        if self._switch_kind == "music":
            self._run_music_action(items[index])
            return
        item, current = items[index], items[0]
        record = item.get("record")
        self._hide_switch_menu()
        if item is current:
            self._close_control_center()
            return
        _log(f"App switcher selected: {item['name']}")
        self._close_control_center(
            return_to_game=False, preserve_underlay=True, play_sound=False)
        if record is None:
            self._bring_de_home(controller_already_owns_gamepad=True)
            self._update_play_button_label()
        else:
            self._resume_record(record)

    # ---- Spotify: Control Center Music sub-menu (MPRIS, no Spotify window) ----

    _MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
    _music_menu_timer = None
    _spotify_launching = False

    def _mpris_bus(self):
        return Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def _mpris_name(self):
        try:
            res = self._mpris_bus().call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "ListNames", None,
                GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE, 300, None)
            for name in res.unpack()[0]:
                if (name.startswith("org.mpris.MediaPlayer2.")
                        and "spotify" in name.lower()):
                    return name
        except Exception:
            pass
        return None

    def _mpris_state(self, name):
        try:
            res = self._mpris_bus().call_sync(
                name, "/org/mpris/MediaPlayer2",
                "org.freedesktop.DBus.Properties", "GetAll",
                GLib.Variant("(s)", (self._MPRIS_PLAYER,)),
                GLib.VariantType("(a{sv})"), Gio.DBusCallFlags.NONE, 500, None)
            return res.unpack()[0]
        except Exception:
            return None

    def _mpris_call(self, name, method, params=None):
        try:
            self._mpris_bus().call_sync(
                name, "/org/mpris/MediaPlayer2", self._MPRIS_PLAYER, method,
                params, None, Gio.DBusCallFlags.NONE, 800, None)
        except Exception as exc:
            _log(f"Spotify {method} failed: {exc}")

    def _mpris_set(self, name, prop, signature, value):
        try:
            self._mpris_bus().call_sync(
                name, "/org/mpris/MediaPlayer2",
                "org.freedesktop.DBus.Properties", "Set",
                GLib.Variant("(ssv)", (self._MPRIS_PLAYER, prop,
                                       GLib.Variant(signature, value))),
                None, Gio.DBusCallFlags.NONE, 800, None)
        except Exception as exc:
            _log(f"Spotify set {prop} failed: {exc}")

    def _spotify_header(self, name, state):
        if self._spotify_launching:
            return "Starting Spotify…"
        if name is None or state is None:
            return "Spotify is not running"
        meta = state.get("Metadata") or {}
        title = meta.get("xesam:title") or ""
        artist = ", ".join(meta.get("xesam:artist") or [])
        if not title:
            return "Spotify — nothing playing"
        return f"{title}\n{artist}" if artist else title

    def _music_menu_items(self):
        name = self._mpris_name()
        state = self._mpris_state(name) if name else None
        items = []
        if name is None or state is None:
            items.append({"kind": "action", "name": "Start Spotify",
                          "action": self._spotify_start, "main": True})
        else:
            playing = state.get("PlaybackStatus") == "Playing"
            loop = state.get("LoopStatus", "None")
            vol = state.get("Volume")
            shuffle = bool(state.get("Shuffle"))
            def call(method, params=None):
                return lambda: self._mpris_call(name, method, params)
            def set_loop():
                nxt = {"None": "Playlist", "Playlist": "Track",
                       "Track": "None"}.get(loop, "None")
                self._mpris_set(name, "LoopStatus", "s", nxt)
            def set_vol(delta):
                cur = vol if isinstance(vol, float) else 0.5
                self._mpris_set(name, "Volume", "d",
                                max(0.0, min(1.0, cur + delta)))
            items += [
                {"kind": "action", "name": "Pause" if playing else "Play",
                 "action": call("PlayPause")},
                {"kind": "action", "name": "Next track", "action": call("Next")},
                {"kind": "action", "name": "Previous track",
                 "action": call("Previous")},
                {"kind": "action",
                 "name": f"Shuffle: {'On' if shuffle else 'Off'}",
                 "action": lambda: self._mpris_set(
                     name, "Shuffle", "b", not shuffle)},
                {"kind": "action", "name": f"Repeat: {loop}",
                 "action": set_loop},
                {"kind": "action", "name": "Seek +10s",
                 "action": call("Seek", GLib.Variant("(x)", (10_000_000,)))},
                {"kind": "action", "name": "Seek −10s",
                 "action": call("Seek", GLib.Variant("(x)", (-10_000_000,)))},
                {"kind": "action", "name": "Volume +",
                 "action": lambda: set_vol(0.1)},
                {"kind": "action", "name": "Volume −",
                 "action": lambda: set_vol(-0.1)},
            ]
        items.append({"kind": "action",
                      "name": "Menu music: " + ("Off" if self._music_paused
                                                 else "On"),
                      "action": self._toggle_menu_music, "main": True})
        return items, self._spotify_header(name, state)

    def _toggle_menu_music(self):
        if self._music_paused:
            self._resume_music()
        else:
            self._pause_music()

    def _spotify_start(self):
        if self._spotify_launching:
            return
        if shutil.which("spotify"):
            cmd = ["spotify"]
        elif shutil.which("flatpak"):
            cmd = ["flatpak", "run", "com.spotify.Client"]
        else:
            self._show_toast("Spotify is not installed")
            return
        try:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except Exception as exc:
            _log(f"Spotify launch failed: {exc}")
            self._show_toast("Could not start Spotify")
            return
        self._spotify_launching = True
        GLib.timeout_add(700, self._spotify_wait, 0)

    def _spotify_wait(self, tries):
        self._io_submit(self._spotify_wait_worker, tries)
        return False

    def _spotify_wait_worker(self, tries):
        """Hide Spotify's window as soon as it is up; the DE is the UI."""
        fake = {"kind": "app", "name": "Spotify",
                "app": {"desktop_id": "com.spotify.Client", "exec": "spotify"}}
        self._window_action("minimize", fake)
        done = self._mpris_name() is not None or tries >= 40
        GLib.idle_add(self._spotify_wait_done, tries, done)

    def _spotify_wait_done(self, tries, done):
        if done:
            self._spotify_launching = False
            self._music_request_refresh()
        else:
            GLib.timeout_add(700, self._spotify_wait, tries + 1)
        return False

    _switch_kind = "apps"
    _music_header = None

    def _show_control_center_music_menu(self):
        if self.control_center_switch_card is None:
            return False
        if self.control_center_power_open:
            self.control_center_power_card.hide()
            self.control_center_power_card.set_no_show_all(True)
            self.control_center_power_open = False
        count = max(1, len(self.control_center_items))
        index = next((i for i, it in enumerate(self.control_center_items)
                      if it["name"] == "Music"), 0)
        width = self._sw_pct(20)
        self.control_center_switch_card.set_margin_start(max(0,
            self._sw_pct((100 - CC_CELL_PCT * count) / 2)
            + self._sw_pct(CC_CELL_PCT) * index
            + self._sw_pct(CC_CELL_PCT / 2) - width // 2))
        self._switch_kind = "music"
        self.control_center_switch_choice_idx = 0
        self._refresh_music_menu([], "Spotify…")
        self._music_request_refresh()
        card = self.control_center_switch_card
        card.set_no_show_all(False)
        card.show_all()
        card.set_no_show_all(True)
        self.control_center_switch_open = True
        self._update_control_center_switch_focus()
        if self._music_menu_timer is None:
            self._music_menu_timer = GLib.timeout_add(
                1000, self._music_menu_tick)
        return True

    def _music_request_refresh(self):
        if self.control_center_switch_open and self._switch_kind == "music":
            self._io_submit(self._music_refresh_worker)

    def _music_refresh_worker(self):
        items, header = self._music_menu_items()
        GLib.idle_add(self._music_apply, items, header)

    def _music_apply(self, items, header):
        if self.control_center_switch_open and self._switch_kind == "music":
            self._refresh_music_menu(items, header)
        return False

    def _refresh_music_menu(self, items, header):
        box = self.control_center_switch_box
        for child in box.get_children():
            box.remove(child)
        label = Gtk.Label(label=header)
        label.set_xalign(0)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(34)
        label.set_margin_start(12)
        label.set_margin_top(10)
        label.set_margin_bottom(8)
        label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
        box.pack_start(label, False, False, 0)
        self._music_header = label
        self.control_center_switch_buttons = []
        for index, item in enumerate(items):
            button = Gtk.Button(label=item["name"])
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.set_size_request(-1, self._sh_pct(4.8))
            child = button.get_child()
            if child is not None:
                child.set_halign(Gtk.Align.START)
            button.connect("clicked", self._on_cc_switch_choice, index)
            self.control_center_switch_buttons.append(button)
            box.pack_start(button, False, False, 0)
        self._switch_items = items
        self.control_center_switch_choice_idx = max(0, min(
            self.control_center_switch_choice_idx, len(items) - 1))
        box.show_all()
        self._update_control_center_switch_focus()

    def _music_menu_tick(self):
        if not (self.control_center_switch_open
                and self._switch_kind == "music"):
            self._music_menu_timer = None
            return False
        if not self._spotify_launching:
            self._io_submit(self._music_header_worker)
        return True

    def _music_header_worker(self):
        name = self._mpris_name()
        state = self._mpris_state(name) if name else None
        GLib.idle_add(self._music_set_header,
                      self._spotify_header(name, state))

    def _music_set_header(self, text):
        if (self._music_header is not None and self.control_center_switch_open
                and self._switch_kind == "music"):
            self._music_header.set_text(text)
        return False

    def _run_music_action(self, item):
        if item.get("main"):
            try:
                item["action"]()
            except Exception as exc:
                _log(f"Music action failed: {exc}")
        else:
            self._io_submit(item["action"])
        GLib.timeout_add(250, self._music_after_action)

    def _music_after_action(self):
        self._music_request_refresh()
        return False

    def _cc_switch_commit(self):
        if self.control_center_switch_open:
            self._on_cc_switch_choice(
                None, self.control_center_switch_choice_idx)

    def _switcher_trigger(self, step, keyboard=True):
        """Alt+Tab (step=1) / Shift+Alt+Tab (step=-1): open the App Switcher menu."""
        if not self._startup_hidden:
            return False
        if self.control_center_open and self.control_center_switch_open:
            self._move_control_center_switch_choice(step)
            return False
        if not self.control_center_open:
            if len(self._switcher_items_now()) < 2:
                return False
            self._toggle_control_center()
        if not self.control_center_open:
            return False
        cell = self._cc_switcher_cell_index()
        if cell is None:
            return False
        self.control_center_selected = cell
        self._update_control_center_selection()
        if not self._show_control_center_switch_menu(step):
            return False
        if keyboard and self.control_center_window is not None:
            self._switcher_kb = True
            self.control_center_window.set_accept_focus(True)
            GtkLayerShell.set_keyboard_mode(
                self.control_center_window,
                getattr(GtkLayerShell.KeyboardMode, "EXCLUSIVE",
                        GtkLayerShell.KeyboardMode.ON_DEMAND))
            self._switcher_touch()
        return False

    def _switcher_touch(self):
        """Fail-safe: a keyboard-opened menu commits itself if Alt-release is missed."""
        if self._switcher_timeout is not None:
            try:
                GLib.source_remove(self._switcher_timeout)
            except Exception:
                pass
            self._switcher_timeout = None
        if self.control_center_switch_open and self._switcher_kb:
            self._switcher_timeout = GLib.timeout_add(
                2500, self._switcher_auto_commit)

    def _switcher_auto_commit(self):
        self._switcher_timeout = None
        self._cc_switch_commit()
        return False

    def _on_cc_key_press(self, _widget, event):
        if not self.control_center_switch_open:
            return False
        name = Gdk.keyval_name(event.keyval) or ""
        if name in ("Tab", "ISO_Left_Tab"):
            shifted = name == "ISO_Left_Tab" or bool(
                event.state & Gdk.ModifierType.SHIFT_MASK)
            self._move_control_center_switch_choice(-1 if shifted else 1)
            return True
        return False

    def _on_cc_key_release(self, _widget, event):
        name = Gdk.keyval_name(event.keyval) or ""
        if (self._switcher_kb and self.control_center_switch_open and
                name in ("Alt_L", "Alt_R", "Meta_L", "Meta_R")):
            self._cc_switch_commit()
            return True
        return False

    # ---- Controller -> keyboard bridge (Red in TV mode) ----

    def _bridge_key_map(self):
        """evdev button code -> keyboard key, matching Red's TV-mode shortcuts."""
        if getattr(self, "_bridge_buttons", None) is None:
            def c(name):
                return getattr(ecodes, name, None)
            pairs = [
                ("BTN_SOUTH", "KEY_ENTER"), ("BTN_EAST", "KEY_ESC"),
                ("BTN_TL", "KEY_F4"), ("BTN_TR", "KEY_F5"),
                ("BTN_TL2", "KEY_F2"), ("BTN_TR2", "KEY_F3"),
                ("BTN_SELECT", "KEY_MINUS"), ("BTN_START", "KEY_EQUAL"),
                ("BTN_THUMBL", "KEY_M"),
                ("BTN_DPAD_UP", "KEY_UP"), ("BTN_DPAD_DOWN", "KEY_DOWN"),
                ("BTN_DPAD_LEFT", "KEY_LEFT"), ("BTN_DPAD_RIGHT", "KEY_RIGHT"),
            ]
            self._bridge_buttons = {c(b): c(k) for b, k in pairs
                                    if c(b) is not None and c(k) is not None}
        return self._bridge_buttons

    def _bridge_keyboard_ready(self):
        """Create the virtual keyboard (once); False if uinput is unavailable."""
        if not HAVE_EVDEV:
            return False
        if self._bridge_kbd is not None:
            return True
        try:
            keys = sorted(set(self._bridge_key_map().values()) |
                          {ecodes.KEY_UP, ecodes.KEY_DOWN,
                           ecodes.KEY_LEFT, ecodes.KEY_RIGHT,
                           ecodes.KEY_F2, ecodes.KEY_F3})
            self._bridge_kbd = evdev.UInput(
                name="console-de-controller-keyboard",
                bustype=ecodes.BUS_USB,
                events={ecodes.EV_KEY: keys})
            _log("Controller->keyboard bridge ready")
            return True
        except Exception as exc:
            _log(f"Controller->keyboard bridge unavailable: {exc}")
            self._bridge_kbd = None
            return False

    def _pad_bridge_active(self):
        launch_id = self._bridge_launch_id
        return bool(
            launch_id is not None and self._bridge_kbd is not None and
            launch_id == self._active_external_launch_id and
            launch_id not in self._finished_external_ids and
            self._controller_owner == "game" and
            not self.control_center_open)

    def _bridge_write(self, key, value):
        try:
            self._bridge_kbd.write(ecodes.EV_KEY, key, value)
            self._bridge_kbd.syn()
        except Exception as exc:
            _log(f"Controller->keyboard write failed: {exc}")

    def _bridge_set(self, source, key):
        """Hold `key` for `source` (or release it when key is None)."""
        held = self._bridge_down.get(source)
        if held == key:
            return
        if held is not None:
            del self._bridge_down[source]
            if held not in self._bridge_down.values():
                self._bridge_write(held, 0)
        if key is not None:
            self._bridge_down[source] = key
            if list(self._bridge_down.values()).count(key) == 1:
                self._bridge_write(key, 1)

    def _bridge_release_all(self):
        for source in list(self._bridge_down):
            self._bridge_set(source, None)

    def _bridge_button(self, code, value):
        key = self._bridge_key_map().get(code)
        if key is None or value == 2:   # 2 = evdev auto-repeat; the app repeats itself
            return
        if value == 1:
            if key in (ecodes.KEY_UP, ecodes.KEY_DOWN,
                       ecodes.KEY_LEFT, ecodes.KEY_RIGHT):
                self._play_sfx("PS5_Change")
            elif key == ecodes.KEY_ESC:
                self._play_sfx("Cancel")
            else:
                self._play_sfx("PS5_Select")
        self._bridge_set(("b", code), key if value else None)

    def _bridge_axis_fraction(self, code, value, centered):
        try:
            info = self._pad_dev.absinfo(code)
            lo, hi = info.min, info.max
        except Exception:
            lo, hi = (-32768, 32767) if centered else (0, 255)
        if hi <= lo:
            return 0.0
        if centered:
            return (value - (lo + hi) / 2.0) / ((hi - lo) / 2.0)
        return (value - lo) / float(hi - lo)

    def _bridge_abs(self, code, value):
        def a(name):
            return getattr(ecodes, name, None)
        if code == a("ABS_HAT0X"):
            self._bridge_set(("hat", "x"), ecodes.KEY_RIGHT if value > 0 else
                             ecodes.KEY_LEFT if value < 0 else None)
        elif code == a("ABS_HAT0Y"):
            self._bridge_set(("hat", "y"), ecodes.KEY_DOWN if value > 0 else
                             ecodes.KEY_UP if value < 0 else None)
        elif code in (a("ABS_X"), a("ABS_Y")):
            f = self._bridge_axis_fraction(code, value, True)
            if code == a("ABS_X"):
                key = (ecodes.KEY_RIGHT if f > 0.5 else
                       ecodes.KEY_LEFT if f < -0.5 else None)
            else:
                key = (ecodes.KEY_DOWN if f > 0.5 else
                       ecodes.KEY_UP if f < -0.5 else None)
            self._bridge_set(("stick", code), key)
        elif code in (a("ABS_Z"), a("ABS_RZ"), a("ABS_BRAKE"), a("ABS_GAS")):
            f = self._bridge_axis_fraction(code, value, False)
            left = code in (a("ABS_Z"), a("ABS_BRAKE"))
            key = ecodes.KEY_F2 if left else ecodes.KEY_F3
            self._bridge_set(("trigger", code), key if f > 0.5 else None)

    def _handle_pad_abs(self, code, value):
        if not self._startup_hidden:
            return
        if self._bridge_down and not self._pad_bridge_active():
            self._bridge_release_all()
        if self._controller_owner == "game" and self._pad_bridge_active():
            self._bridge_abs(code, value)
            return
        if self._controller_owner == "game" and not self.control_center_open:
            if self._game_input_probe_remaining > 0:
                self._game_input_probe_remaining -= 1
                _log(f"Post-resume controller probe: EV_ABS code={code}, "
                     f"value={value}; DE observes the ungrabbed device")
            return
        # D-pad (ABS_HAT0X / ABS_HAT0Y)
        self._dismiss_toast()
        if code == ecodes.ABS_HAT0X:
            new_x = 1 if value > 0 else (-1 if value < 0 else 0)
            if new_x != self._hat_state[0]:
                if new_x > 0:
                    _log("Pad: D-pad Right")
                    self._nav_right()
                elif new_x < 0:
                    _log("Pad: D-pad Left")
                    self._nav_left()
                self._hat_state = (new_x, self._hat_state[1])
        elif code == ecodes.ABS_HAT0Y:
            new_y = 1 if value > 0 else (-1 if value < 0 else 0)
            if new_y != self._hat_state[1]:
                if new_y > 0:
                    _log("Pad: D-pad Down")
                    self._nav_down()
                elif new_y < 0:
                    _log("Pad: D-pad Up")
                    self._nav_up()
                self._hat_state = (self._hat_state[0], new_y)

    def _do_screenshot(self):
        path = take_screenshot()
        if path:
            self._play_sfx("PS5_Select")
            self._show_toast("Screenshot saved")
        else:
            self._show_toast("Screenshot failed")
        return False

    def _on_share_long_press(self):
        self._share_press_timer = None
        self._share_long_press_fired = True
        self._share_press_started = None
        _log("Capture button long-press threshold reached -> toggle recording")
        self._toggle_screen_recording()
        return False

    def _toggle_screen_recording(self):
        if self._screen_record_action_busy:
            return
        self._screen_record_action_busy = True
        self._show_toast("Starting screen recording" if
                         not self._screen_recording_active else
                         "Stopping screen recording")
        threading.Thread(
            target=self._screen_recording_worker,
            name="screen-record-toggle", daemon=True).start()

    def _screen_recording_worker(self):
        try:
            if self._screen_recording_active:
                proc = self._screen_record_proc
                if proc is None or proc.poll() is not None:
                    raise RuntimeError("The recorder is no longer running")
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=3)
                    raise RuntimeError("The recorder did not stop cleanly")
                self._screen_record_proc = None
                action = "stopped"
            else:
                recorder = shutil.which("wf-recorder")
                if not recorder:
                    raise RuntimeError(
                        "wf-recorder is missing; install it with pacman -S wf-recorder")
                videos_dir = os.path.join(HOME, "Videos")
                try:
                    videos_dir = subprocess.run(
                        ["xdg-user-dir", "VIDEOS"], capture_output=True,
                        text=True, timeout=3, check=True).stdout.strip() or videos_dir
                except (OSError, subprocess.SubprocessError):
                    pass
                os.makedirs(videos_dir, exist_ok=True)
                try:
                    default_sink = subprocess.run(
                        ["pactl", "get-default-sink"], capture_output=True,
                        text=True, timeout=3, check=True).stdout.strip()
                    source_list = subprocess.run(
                        ["pactl", "list", "short", "sources"],
                        capture_output=True, text=True, timeout=3,
                        check=True).stdout
                except (OSError, subprocess.SubprocessError) as exc:
                    raise RuntimeError(
                        "Could not find the system audio output") from exc
                audio_source = f"{default_sink}.monitor"
                source_names = {
                    fields[1] for line in source_list.splitlines()
                    if len(fields := line.split()) >= 2
                }
                if not default_sink or audio_source not in source_names:
                    raise RuntimeError(
                        "Could not find a monitor for the system audio output")
                filename = os.path.join(
                    videos_dir,
                    f"ConsoleDE_{time.strftime('%Y-%m-%d_%H-%M-%S')}.mp4")
                recorder_log = os.path.expanduser(
                    "~/.cache/console-de-wf-recorder.log")
                with open(recorder_log, "w", encoding="utf-8") as log_file:
                    proc = subprocess.Popen(
                        [recorder, f"--audio={audio_source}",
                         "--file", filename],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=log_file,
                        start_new_session=True)
                time.sleep(0.5)
                if proc.poll() is not None:
                    try:
                        with open(recorder_log, "r", encoding="utf-8") as log_file:
                            details = log_file.read().strip().splitlines()[-1:]
                    except OSError:
                        details = []
                    raise RuntimeError(
                        details[0][:100] if details else
                        "wf-recorder exited before recording started")
                self._screen_record_proc = proc
                self._screen_record_path = filename
                action = "started"

            GLib.idle_add(self._finish_screen_recording_action, action, None)
        except Exception as exc:
            _log(f"Screen recording failed: {exc}")
            GLib.idle_add(
                self._finish_screen_recording_action, None, str(exc))

    def _finish_screen_recording_action(self, action, error):
        self._screen_record_action_busy = False
        if error:
            self._show_toast(f"Recording: {error[:70]}")
        elif action == "started":
            self._screen_recording_active = True
            self._show_toast("Recording started")
        else:
            self._screen_recording_active = False
            self._show_toast("Recording saved to Videos")
        return False

    def _show_toast(self, msg):
        """Show a temporary message overlay."""
        if not hasattr(self, '_toast_label'):
            self._toast_label = Gtk.Label(label="")
            self._toast_label.override_background_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(0.0, 0.0, 0.0, 0.7))
            self._toast_label.override_color(
                Gtk.StateFlags.NORMAL, Gdk.RGBA(1, 1, 1, 1))
            self._toast_label.set_halign(Gtk.Align.CENTER)
            self._toast_label.set_valign(Gtk.Align.END)
            self._toast_label.set_margin_bottom(self._sh_pct(4))
            # Add as overlay child so it floats on top
            self._overlay.add_overlay(self._toast_label)
            self._toast_label.show()

        self._toast_label.set_text(f"  {msg}  ")
        self._toast_label.show()
        if hasattr(self, '_toast_timeout') and self._toast_timeout:
            GLib.source_remove(self._toast_timeout)
        self._toast_timeout = GLib.timeout_add(1000, self._hide_toast)

    def _hide_toast(self):
        if hasattr(self, '_toast_label'):
            self._toast_label.hide()
        return False

    def _refresh_selection(self, prev=None):
        """Update game selection. prev = previous gsel (triggers carousel anim)."""
        _log(f"Selected: {self.games[self.gsel]['name']}")
        self._update_game_info()
        self._update_play_button_label()
        if prev is not None and prev != self.gsel:
            self._start_carousel_anim(prev)
        elif prev is None:
            # Selection was set directly (list reordered / reset): show the resting state
            self._cancel_carousel_anim()
            if hasattr(self, 'carousel'):
                self.carousel.queue_draw()

    def _is_background_resume_selection(self):
        if (not self._user_requested_de_foreground or
                not self.games):
            return False
        selected_appid = str(self.games[self.gsel].get("appid") or "")
        record = self._opened_game_record(selected_appid)
        if record is not None:
            return self._opened_application_is_running(record)
        return (selected_appid == str(self._active_game_appid or "") and
                self._is_launched_game_running())

    def _update_play_button_label(self):
        if hasattr(self, "play_btn"):
            self.play_btn.set_text(
                "Resume" if self._is_background_resume_selection() else "Play")

    def _cancel_carousel_anim(self):
        tid = getattr(self, '_car_anim_id', None)
        if tid is not None:
            try:
                self.carousel.remove_tick_callback(tid)
            except Exception:
                pass
        self._car_anim_id = None
        self._car_animating = False

    def _car_grow_at(self, i, target_sel):
        """How 'selected' tile i currently looks: 0 = normal size, 1 = fully selected.
        At rest only target_sel is 1. While animating, every tile eases from the
        growth it had when the animation started toward its new value."""
        tgt = 1.0 if i == target_sel else 0.0
        if not self._car_animating:
            return tgt
        frm = self._car_g_from[i] if i < len(self._car_g_from) else 0.0
        return frm + (tgt - frm) * self._car_progress

    def _carousel_offset_for_selection(self, index):
        """Return the belt offset for a selected tile.

        Selection 0: first tile rests at the old second-tile position.
        Selection 1: first tile slides back to the normal left inset.
        Selection 2: first tile is mostly off-screen (about 30% remains).
        Later selections continue scrolling at the normal tile stride.
        """
        if index <= 0:
            return 0.0
        if index == 1:
            return float(self._car_sel_size + self._car_gap)

        third_selection_offset = self._car_first + self._car_tile * 0.70
        if index == 2:
            return float(third_selection_offset)
        return float(third_selection_offset + (index - 2) * self._car_stride)

    # ---- Apps tab: carousel of recent apps + Apps Library tile ----

    HOME_APP_LIMIT = 7  # apps in the carousel; the Apps Library tile is the 8th

    def _header_index_for_tab(self, tab_id):
        """Header position that represents a page (Settings/All Games have no tab)."""
        if tab_id == 2:
            return len(self.TABS) + 1   # the Settings icon
        if tab_id == 3:
            return 0                    # All Games sits under Games
        if tab_id == 1:
            return self.HEADER_TAB_IDS.index(4)  # All Apps sits under Apps
        return self.HEADER_TAB_IDS.index(tab_id)

    def _init_home_apps(self):
        """State for the Apps tab (separate from the All Apps grid)."""
        self._apps_library_tile = {
            "name": "Apps Library", "library": True, "icon": None,
            "exec": "", "desktop_id": None,
        }
        self.hsel = 0
        self.home_open_focused = False
        self.home_more_focused = False
        self._all_apps_from_library = False
        self._home_pixbufs = {}        # desktop_id -> icon pixbuf
        self._home_library_pb = None
        self._h_animating = False
        self._h_anim_id = None
        self._h_clock = None
        self._h_progress = 0.0
        self._h_duration = 0.26
        self._h_g_from = []
        self._h_offset_from = 0.0
        self._h_offset_to = 0.0
        self._h_offset_current = 0.0
        self.home_apps = self._build_home_apps()
        self._load_home_pixbufs()

    @staticmethod
    def _home_app_order_file():
        return os.path.expanduser("~/.config/console-de/app_order")

    def _build_home_apps(self):
        """Most recently opened apps first (saved order), then fill alphabetically."""
        unclaimed = {a["desktop_id"]: a for a in self.apps}
        ordered = []
        try:
            with open(self._home_app_order_file(), "r") as order_file:
                for line in order_file:
                    app = unclaimed.pop(line.strip(), None)
                    if app is not None:
                        ordered.append(app)
        except OSError:
            pass
        for app in self.apps:
            if len(ordered) >= self.HOME_APP_LIMIT:
                break
            if app["desktop_id"] in unclaimed:
                ordered.append(app)
        return ordered[:self.HOME_APP_LIMIT] + [self._apps_library_tile]

    def _save_home_app_order(self):
        path = self._home_app_order_file()
        try:
            with open(path, "w") as order_file:
                for app in self.home_apps:
                    if not app.get("library"):
                        order_file.write(f"{app['desktop_id']}\n")
        except OSError as exc:
            _log(f"Failed to save app order: {exc}")

    def _load_app_icon_pixbuf(self, icon_name, size):
        """App icon at `size`; themed names and absolute file paths both work."""
        theme = Gtk.IconTheme.get_default()
        if icon_name:
            try:
                if os.path.isfile(icon_name):
                    return GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        icon_name, size, size, True)
                return theme.load_icon(
                    icon_name, size, Gtk.IconLookupFlags.FORCE_SIZE)
            except Exception as exc:
                _log(f"Home app icon load failed ({icon_name}): {exc}")
        try:
            return theme.load_icon("application-x-executable", size,
                                   Gtk.IconLookupFlags.FORCE_SIZE)
        except Exception:
            return None

    def _load_home_pixbufs(self):
        size = max(16, int(self._car_sel_size * 0.62))
        for app in self.home_apps:
            key = app.get("desktop_id")
            if app.get("library") or key in self._home_pixbufs:
                continue
            self._home_pixbufs[key] = self._load_app_icon_pixbuf(
                app.get("icon"), size)
        if self._home_library_pb is None:
            lib_icon = os.path.expanduser(
                "~/.config/console-de/icons/game-library.png")
            if os.path.isfile(lib_icon):
                try:
                    self._home_library_pb = GdkPixbuf.Pixbuf.new_from_file(lib_icon)
                except Exception as exc:
                    _log(f"Apps Library icon load failed: {exc}")

    def _create_home_apps_page(self):
        """Apps tab page: same layout as the Games page, built for apps."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        page.set_hexpand(True)
        page.set_vexpand(True)

        self.home_carousel = Gtk.DrawingArea()
        self.home_carousel.set_hexpand(True)
        self.home_carousel.set_vexpand(False)
        self.home_carousel.set_valign(Gtk.Align.START)
        self.home_carousel.set_margin_top(self._sh_pct(7))
        self.home_carousel.set_size_request(-1, self._sw_pct(15))
        self.home_carousel.connect("draw", self._on_home_carousel_draw)
        page.pack_start(self.home_carousel, False, False, 0)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       spacing=self._font_px(10))
        info.set_halign(Gtk.Align.START)
        info.set_valign(Gtk.Align.END)
        info.set_margin_start(self._sw_pct(10))
        info.set_margin_bottom(self._sh_pct(4))
        self.home_info_box = info

        self.home_title = Gtk.Label(label="")
        self.home_title.set_name("game-title")
        self.home_title.set_halign(Gtk.Align.CENTER)
        self.home_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.home_title.set_max_width_chars(28)
        info.pack_start(self.home_title, False, False, self._font_px(6))

        self.home_subtitle = Gtk.Label(label="")
        self.home_subtitle.set_halign(Gtk.Align.CENTER)
        self.home_subtitle.override_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.75, 0.78, 0.84, 1.0))
        self.home_subtitle.set_name("game-subtitle")
        info.pack_start(self.home_subtitle, False, False, self._font_px(4))

        pill_events = (Gdk.EventMask.BUTTON_PRESS_MASK |
                       Gdk.EventMask.BUTTON_RELEASE_MASK |
                       Gdk.EventMask.ENTER_NOTIFY_MASK |
                       Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.home_open_box = Gtk.EventBox()
        self.home_open_box.set_size_request(self._sw_pct(20), self._sh_pct(7))
        self.home_open_box.set_name("play-button")
        self.home_open_box.set_valign(Gtk.Align.CENTER)
        self.home_open_box.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
        self.home_open_box.set_events(pill_events)
        self.home_open_box.connect("button-press-event", self._on_home_open_press)
        self.home_open_btn = Gtk.Label(label="Open")
        self.home_open_btn.set_halign(Gtk.Align.CENTER)
        self.home_open_btn.set_name("play-label")
        self.home_open_box.add(self.home_open_btn)

        container = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                            spacing=self._font_px(10))
        container.set_halign(Gtk.Align.CENTER)
        container.set_valign(Gtk.Align.CENTER)
        container.pack_start(self.home_open_box, False, False, 0)

        self.home_more_box = Gtk.EventBox()
        self.home_more_box.set_size_request(self._sh_pct(7), self._sh_pct(7))
        self.home_more_box.set_name("more-button")
        self.home_more_box.set_valign(Gtk.Align.CENTER)
        self.home_more_box.override_background_color(
            Gtk.StateFlags.NORMAL, Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
        self.home_more_box.set_events(pill_events)
        self.home_more_box.connect("button-press-event", self._on_home_more_press)
        self.home_more_btn = Gtk.Label(label="...")
        self.home_more_btn.set_halign(Gtk.Align.CENTER)
        self.home_more_btn.set_valign(Gtk.Align.CENTER)
        self.home_more_btn.set_justify(Gtk.Justification.CENTER)
        self.home_more_btn.set_alignment(0.5, 0.5)
        self.home_more_btn.set_name("more-label")
        self.home_more_box.add(self.home_more_btn)
        container.pack_start(self.home_more_box, False, False, 0)

        info.pack_start(container, False, False, self._font_px(14))
        page.pack_end(info, False, False, 0)

        self._update_home_app_info()
        self._set_pill_highlight(self.home_open_box, self.home_open_btn, False)
        self._set_pill_highlight(self.home_more_box, self.home_more_btn, False)
        return page

    @staticmethod
    def _set_pill_highlight(box, label, highlighted):
        """White pill with black text when focused, translucent grey otherwise."""
        box.override_background_color(
            Gtk.StateFlags.NORMAL,
            Gdk.RGBA(1, 1, 1, 1) if highlighted else Gdk.RGBA(0.24, 0.24, 0.26, 0.4))
        label.override_color(
            Gtk.StateFlags.NORMAL,
            Gdk.RGBA(0, 0, 0, 1) if highlighted else Gdk.RGBA(1, 1, 1, 1))

    def _set_home_open_highlight(self, highlighted):
        self._set_pill_highlight(self.home_open_box, self.home_open_btn, highlighted)

    def _set_home_more_highlight(self, highlighted):
        self._set_pill_highlight(self.home_more_box, self.home_more_btn, highlighted)

    def _update_home_app_info(self):
        app = (self.home_apps[self.hsel]
               if self.home_apps and 0 <= self.hsel < len(self.home_apps) else None)
        if app is None or app.get("library"):
            # Like the Game Library tile: no title, subtitle or buttons.
            self.home_title.set_text("")
            self.home_subtitle.set_text("")
            self.home_open_box.set_visible(False)
            self.home_more_box.set_visible(False)
        else:
            running = self._running_app_record(app) is not None
            self.home_title.set_text(app["name"])
            self.home_open_btn.set_text("Resume" if running else "Open")
            self.home_subtitle.set_text("Running  ·  App" if running
                                        else "Ready To Open  ·  App")
            self.home_open_box.set_visible(True)
            self.home_more_box.set_visible(True)

    def _refresh_home_selection(self, prev=None):
        """Update the Apps selection. prev = previous hsel (starts the belt anim)."""
        if self.home_apps:
            _log(f"Selected app: {self.home_apps[self.hsel]['name']}")
        self._update_home_app_info()
        if prev is not None and prev != self.hsel:
            self._start_home_anim(prev)
        elif prev is None:
            self._cancel_home_anim()
            self.home_carousel.queue_draw()

    def _open_all_apps(self):
        """Apps Library tile: open the All Apps grid."""
        _log("Launch: Apps Library - opening All Apps")
        self.home_open_focused = False
        self.home_more_focused = False
        self._set_home_open_highlight(False)
        self._set_home_more_highlight(False)
        self.asel = 0
        self._set_tab(1)
        self._all_apps_from_library = True  # B returns to the Apps tab
        self.app_scrolled.get_vadjustment().set_value(0)

    def _activate_home_selection(self):
        if not self.home_apps or self.home_more_focused:
            return
        app = self.home_apps[self.hsel]
        if app.get("library"):
            self._open_all_apps()
        else:
            self._launch_app(app)

    def _on_home_open_press(self, widget, event):
        self._play_sfx("PS5_Select")
        self._activate_home_selection()
        return True

    def _on_home_more_press(self, widget, event):
        _log("Apps: More options button pressed")
        return True

    def _promote_home_app(self, app):
        """Move a just-opened app to the front of the Apps carousel."""
        items = [a for a in self.home_apps if not a.get("library")]
        idx = next((i for i, a in enumerate(items) if a is app), None)
        if idx == 0:
            return False
        if idx is not None:
            items.insert(0, items.pop(idx))
        else:
            items.insert(0, app)
        self.home_apps = (items[:self.HOME_APP_LIMIT] +
                          [self._apps_library_tile])
        self.hsel = 0
        self._load_home_pixbufs()
        self._refresh_home_selection()
        self._save_home_app_order()
        return True

    # Belt animation: same easing, duration and morph as the Games carousel.

    def _cancel_home_anim(self):
        if self._h_anim_id is not None:
            try:
                self.home_carousel.remove_tick_callback(self._h_anim_id)
            except Exception:
                pass
        self._h_anim_id = None
        self._h_animating = False

    def _home_grow_at(self, i, target_sel):
        tgt = 1.0 if i == target_sel else 0.0
        if not self._h_animating:
            return tgt
        frm = self._h_g_from[i] if i < len(self._h_g_from) else 0.0
        return frm + (tgt - frm) * self._h_progress

    def _start_home_anim(self, prev):
        n = len(self.home_apps)
        if self._h_animating:
            offset_from = self._h_offset_current
        else:
            offset_from = self._carousel_offset_for_selection(prev)
        grow_from = [self._home_grow_at(i, prev) for i in range(n)]
        self._cancel_home_anim()

        self._h_g_from = grow_from
        self._h_offset_from = offset_from
        self._h_offset_to = self._carousel_offset_for_selection(self.hsel)
        self._h_offset_current = offset_from
        self._h_progress = 0.0
        self._h_clock = _FrameTimer()
        if not self.home_carousel.get_mapped():
            self.home_carousel.queue_draw()
            return
        self._h_animating = True
        self._h_anim_id = self.home_carousel.add_tick_callback(self._on_home_tick)
        self.home_carousel.queue_draw()

    def _on_home_tick(self, widget, frame_clock):
        elapsed = self._h_clock.advance(frame_clock)
        progress = min(1.0, elapsed / self._h_duration)
        eased = _cubic_bezier_y(progress)
        self._h_progress = eased
        self._h_offset_current = (
            self._h_offset_from +
            (self._h_offset_to - self._h_offset_from) * eased)
        widget.queue_draw()
        if progress >= 1.0:
            self._h_anim_id = None
            self._h_animating = False
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    @staticmethod
    def _rounded_rect_path(cr, x, y, w, h, r):
        r = max(0.0, min(r, w / 2.0, h / 2.0))
        cr.new_sub_path()
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.arc(x + w - r, y + r, r, 3 * math.pi / 2, 2 * math.pi)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.close_path()

    def _paint_home_tile_base(self, cr, x, y, w, h, selected=False):
        """Flat translucent dark fill, as behind the Game Library tile art."""
        cr.set_source_rgba(0.11, 0.13, 0.16, 0.85)
        cr.rectangle(x, y, w, h)
        cr.fill()

    def _paint_home_library_tile(self, cr, x, y, w, h, selected):
        pb = self._home_library_pb
        if pb is not None:
            self._paint_home_tile_base(cr, x, y, w, h)
            # Custom icon: same treatment as the Game Library tile.
            icon_scale = 1.76 if selected else 1.29
            cr.save()
            cr.translate(x + w * 0.5, y + h * 0.5)
            cr.scale((w / pb.get_width()) * icon_scale,
                     (h / pb.get_height()) * icon_scale)
            cr.translate(-pb.get_width() * 0.5, -pb.get_height() * 0.5)
            _set_source_pb(cr, pb, 0, 0)
            cr.paint()
            cr.restore()
            return
        # No icon file: a 2x2 grid of rounded squares.
        self._paint_home_tile_base(cr, x, y, w, h, selected)
        side = w * 0.17
        gap = w * 0.06
        total = side * 2 + gap
        left = x + (w - total) / 2.0
        top = y + (h - total) / 2.0
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.92)
        for row in range(2):
            for col in range(2):
                self._rounded_rect_path(
                    cr, left + col * (side + gap), top + row * (side + gap),
                    side, side, side * 0.28)
                cr.fill()

    def _paint_home_app_tile(self, cr, x, y, w, h, pb, selected=False):
        self._paint_home_tile_base(cr, x, y, w, h, selected)
        if pb is None:
            return
        pw, ph = pb.get_width(), pb.get_height()
        if pw <= 0 or ph <= 0:
            return
        scale = (w * 0.58) / max(pw, ph)
        cr.save()
        cr.translate(x + (w - pw * scale) / 2.0, y + (h - ph * scale) / 2.0)
        cr.scale(scale, scale)
        _set_source_pb(cr, pb, 0, 0)
        cr.paint()
        cr.restore()

    def _on_home_carousel_draw(self, widget, cr):
        """Apps tile belt: same geometry, motion and selection ring as Games."""
        if not HAVE_CAIRO or not self.home_apps:
            return False
        vp_w = widget.get_allocated_width()
        vp_h = widget.get_allocated_height()
        if vp_w <= 0 or vp_h <= 0:
            return False

        sel = self.hsel
        tile = self._car_tile
        gap = self._car_gap
        sel_size = self._car_sel_size
        ring_m = self._car_ring_margin
        ring_off = self._car_ring_off
        radius = self._sw_pct(1.2)
        belt_px = (self._h_offset_current if self._h_animating
                   else self._carousel_offset_for_selection(sel))
        ring_hidden = (self.tab_bar_focused or self.home_open_focused or
                       self.home_more_focused)

        x_cursor = self._car_first - belt_px
        for i, app in enumerate(self.home_apps):
            grow = self._home_grow_at(i, sel)
            w = tile + (sel_size - tile) * grow
            h = w
            x = x_cursor
            x_cursor += w + gap
            y = ring_m * grow
            ring_a = 0.0 if ring_hidden else grow

            if x > vp_w + 10:
                break
            if x + w < -10:
                continue

            cr.save()
            self._rounded_rect_path(cr, x, y, w, h, radius)
            cr.clip()
            if app.get("library"):
                self._paint_home_library_tile(cr, x, y, w, h, ring_a > 0.5)
            else:
                self._paint_home_app_tile(
                    cr, x, y, w, h, self._home_pixbufs.get(app.get("desktop_id")),
                    ring_a > 0.5)
            cr.restore()

            if ring_a > 0.01:
                self._paint_orbit_border(
                    cr, x - ring_off, y - ring_off, w + 2 * ring_off,
                    h + 2 * ring_off, radius,
                    max(self._car_ring_w, self._font_px(1)), ring_a)

            if ring_a > 0.5:
                cr.save()
                cr.select_font_face("SF Compact Display", cairo.FONT_SLANT_NORMAL,
                                    cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(self._sw_pct(1.0))
                cr.set_source_rgba(1.0, 1.0, 1.0, ring_a)
                text = app.get("name", "")[:24]
                tw = cr.text_extents(text)[2]
                cr.move_to(x + w / 2 - tw / 2, y + h + self._sw_pct(1.8))
                cr.show_text(text)
                cr.restore()
        return False


    def _start_carousel_anim(self, prev):
        """Start the belt morph: the strip slides while the old and new selected tiles
        shrink and grow, all on one clock. Rapid presses retarget from what is on screen."""
        n = len(self.games)

        # Capture the visual state before touching any animation state
        if self._car_animating:
            offset_from = self._car_offset_current
        else:
            offset_from = self._carousel_offset_for_selection(prev)
        grow_from = [self._car_grow_at(i, prev) for i in range(n)]
        self._cancel_carousel_anim()

        self._car_g_from = grow_from
        self._car_sel_from = prev
        self._car_offset_from = offset_from
        self._car_offset_to = self._carousel_offset_for_selection(self.gsel)
        self._car_offset_current = offset_from
        self._car_progress = 0.0
        self._car_clock = _FrameTimer()
        self._car_duration = 0.34

        if not self.carousel.get_mapped():
            # Not on screen (e.g. another tab is showing): nothing to animate
            self.carousel.queue_draw()
            return
        self._car_animating = True
        # Frame-clock tick: runs once per display frame, so motion stays smooth
        self._car_anim_id = self.carousel.add_tick_callback(self._on_carousel_tick)
        self.carousel.queue_draw()

    def _on_carousel_tick(self, widget, frame_clock):
        return (GLib.SOURCE_CONTINUE
                if self._on_carousel_anim(frame_clock)
                else GLib.SOURCE_REMOVE)

    def _on_carousel_anim(self, frame_clock):
        """Advance the animation one step. Returns True while it should keep running."""
        elapsed = self._car_clock.advance(frame_clock)
        progress = min(1.0, elapsed / self._car_duration)
        eased = _cubic_bezier_y(progress)
        self._car_progress = eased
        self._car_offset_current = (
            self._car_offset_from +
            (self._car_offset_to - self._car_offset_from) * eased)
        if progress >= 1.0:
            self._car_anim_id = None       # the tick callback removes itself
            self._car_animating = False    # back to the resting state derived from gsel
            self.carousel.queue_draw()
            return False
        self.carousel.queue_draw()
        return True

    def _on_carousel_draw(self, widget, cr):
        """Draw the PS5 tile belt conveyor using Cairo."""
        if not HAVE_CAIRO or not self.games:
            return False
        vp_w = widget.get_allocated_width()
        vp_h = widget.get_allocated_height()
        if vp_w <= 0 or vp_h <= 0:
            return False

        n = len(self.games)
        gsel = self.gsel
        tile = self._car_tile
        gap = self._car_gap
        sel_size = self._car_sel_size
        stride = self._car_stride
        ring_m = self._car_ring_margin
        ring_off = self._car_ring_off
        radius = self._sw_pct(1.2)  # rounded corners
        intro_elapsed = (
            self._carousel_intro_elapsed if self._carousel_intro_active else 0.0)

        # Use the same selection-to-offset mapping as the animation target.
        # This keeps the first tile at the intended positions: initial inset,
        # near the edge on selection 2, then ~30% visible on selection 3.
        if self._car_animating:
            belt_px = self._car_offset_current
        else:
            belt_px = self._carousel_offset_for_selection(gsel)

        # All tiles share one fixed top edge; only their widths morph.
        x_cursor = self._car_first - belt_px
        for i in range(n):
            grow = self._car_grow_at(i, gsel)
            target_w = tile + (sel_size - tile) * grow
            x = x_cursor
            x_cursor += target_w + gap
            intro_scale = 1.0
            if self._carousel_intro_active:
                # Stagger from first to last tile while keeping the whole
                # entrance bounded to the same two-second interval.
                lag = min(i * 0.10, self._carousel_intro_duration * 0.4)
                local_duration = self._carousel_intro_duration - lag
                local_progress = max(0.0, min(
                    1.0, (intro_elapsed - lag) / local_duration))
                eased_intro = 1.0 - (1.0 - local_progress) ** 3
                intro_scale = 0.18 + 0.82 * eased_intro
                start_x = vp_w + target_w
                x = x + (start_x - x) * (1.0 - eased_intro)
            w = target_w * intro_scale
            h = w                       # tiles are square
            # The selection outline extends beyond the tile. Offset the
            # selected art by the ring margin so the outer ring aligns with
            # the top edge of the unselected tiles, without moving the belt.
            y = ring_m * grow
            ring_a = (0.0 if self.tab_bar_focused
                      or self.play_btn_focused or self.more_btn_focused
                      else grow * intro_scale)

            if x > vp_w + 10:
                break                   # everything further right is off-screen too
            if x + w < -10:
                continue

            game = self.games[i]
            pb = self._carousel_pixbufs.get(i)

            # Clip to rounded rect
            cr.save()
            cr.new_sub_path()
            cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
            cr.arc(x + w - radius, y + radius, radius, 3 * math.pi / 2, 2 * math.pi)
            cr.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
            cr.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
            cr.close_path()
            cr.clip()

            # Draw art scaled to the tile (moved to the tile's position first)
            # Game Library icons are pre-scaled 1.6x at load time (sharp HYPER);
            # draw centered 1:1 so overflow is clipped by the rounded-rect mask.
            if pb:
                cr.save()
                if self.games[i].get('library'):
                    # 1.29x when not selected, 1.76x when selected
                    icon_scale = 1.29 if ring_a <= 0.5 else 1.76
                    cr.translate(x + w * 0.5, y + h * 0.5)
                    cr.scale((w / pb.get_width()) * icon_scale,
                             (h / pb.get_height()) * icon_scale)
                    cr.translate(-pb.get_width() * 0.5,
                                 -pb.get_height() * 0.5)
                else:
                    cr.translate(x, y)
                    cr.scale(w / pb.get_width(), h / pb.get_height())
                _set_source_pb(cr, pb, 0, 0)
                cr.paint()
                cr.restore()
            else:
                cr.set_source_rgba(0.11, 0.13, 0.16, 1.0)
                cr.rectangle(x, y, w, h)
                cr.fill()

            cr.restore()

            # Animated outline sits just outside the selected tile edge.
            if ring_a > 0.01:
                off = ring_off
                self._paint_orbit_border(
                    cr, x - off, y - off, w + 2 * off, h + 2 * off,
                    radius, max(self._car_ring_w, self._font_px(1)), ring_a)

            # Selected tile name under it
            if ring_a > 0.5:
                cr.save()
                cr.select_font_face("SF Compact Display", cairo.FONT_SLANT_NORMAL,
                                    cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(self._sw_pct(1.0))
                cr.set_source_rgba(1.0, 1.0, 1.0, ring_a)
                text = game.get('name', '')[:24]
                xb, yb, tw, th, dx, dy = cr.text_extents(text)
                cr.move_to(x + w / 2 - tw / 2, y + h + self._sw_pct(1.8))
                cr.show_text(text)
                cr.restore()

        return False

    def _load_carousel_pixbufs(self):
        """Decode game art off the GTK thread, then publish it in one UI update."""
        self._carousel_load_generation = getattr(
            self, "_carousel_load_generation", 0) + 1
        generation = self._carousel_load_generation
        games = [(i, dict(game)) for i, game in enumerate(self.games)]
        tile_size = self._car_sel_size

        def load_art():
            loaded = {}
            for index, game in games:
                if game.get("library"):
                    lib_icon = os.path.expanduser(
                        "~/.config/console-de/icons/game-library.png")
                    if os.path.isfile(lib_icon):
                        try:
                            source = GdkPixbuf.Pixbuf.new_from_file(lib_icon)
                            # Store original unscaled pixbuf; scale at draw time
                            # based on selection state.
                            loaded[index] = source
                        except Exception:
                            pass
                    continue
                if not game.get("steam"):
                    continue
                art = _find_tile_art(game.get("appid"))
                if not art:
                    continue
                try:
                    pixbuf = _cover_pixbuf(art, tile_size, tile_size)
                    if pixbuf is not None:
                        loaded[index] = pixbuf
                except Exception as exc:
                    _log(f"Carousel art decode failed for {game.get('appid')}: {exc}")
            for pixbuf in loaded.values():      # pre-render off the UI thread
                try:
                    _pb_surface(pixbuf)
                except Exception:
                    pass
            GLib.idle_add(self._publish_carousel_pixbufs, generation, games, loaded)

        threading.Thread(target=load_art, name="carousel-art-loader",
                         daemon=True).start()
        return False

    def _publish_carousel_pixbufs(self, generation, games, loaded):
        if generation != self._carousel_load_generation:
            return False
        self._carousel_pixbufs = {}
        for index, game in games:
            if index in loaded:
                self._carousel_pixbufs[index] = loaded[index]
        if hasattr(self, "carousel"):
            self.carousel.queue_draw()
        _log(f"Carousel art loaded off-thread: {len(self._carousel_pixbufs)} tiles")
        return False

    def _music_file(self):
        return os.path.expanduser("~/.config/console-de/sfx/PS5_Home_Menu.mp3")

    def _kill_stale_music(self):
        """Kill leftover home-music pipelines (ffmpeg/ffplay) from older shells."""
        try:
            menu = os.path.basename(self._music_file())
        except Exception:
            menu = "PS5_Home_Menu"
        own_uid, me = os.getuid(), os.getpid()
        victims = []
        try:
            entries = list(os.scandir("/proc"))
        except OSError:
            return
        for entry in entries:
            if not entry.name.isdigit() or int(entry.name) == me:
                continue
            pid = int(entry.name)
            try:
                if os.stat(f"/proc/{pid}").st_uid != own_uid:
                    continue
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if ((("ffmpeg" in cmd and "-stream_loop" in cmd and menu in cmd) or
                 ("ffplay" in cmd and "-nodisp" in cmd and "-f s16le" in cmd
                  and "-volume 25" in cmd) or
                 (cmd.startswith("sh -c") and "ffplay" in cmd and menu in cmd))):
                victims.append(pid)
        for pid in victims:
            for sig in (signal.SIGCONT, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        if victims:
            _log(f"Killed {len(victims)} stale music process(es)")

    def _start_music(self):
        """Play PS5_Home_Menu.mp3 looping during startup animation."""
        if self._music_proc is not None:
            return False
        self._kill_stale_music()
        menu = self._music_file()
        if not os.path.isfile(menu):
            _log(f"Music file not found: {menu}")
            return False
        inputs = ["-stream_loop", "-1", "-i", menu]
        graph = ("[0:a]aformat=sample_rates=48000:channel_layouts=stereo[out]")
        ffmpeg_cmd = ("ffmpeg -nostdin -loglevel quiet "
                      "-probesize 32768 -analyzeduration 0 "
                      + " ".join(shlex.quote(a) for a in inputs)
                      + f" -filter_complex {shlex.quote(graph)} -map [out] "
                      + "-f s16le -ar 48000 -ac 2 -")

        def _preexec():
            # Die (and take our process group down) if the shell dies
            try:
                import ctypes
                libc = ctypes.CDLL("libc.so.6", use_errno=True)
                libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
            except Exception:
                pass

        # Own session/process group; trap keeps ffmpeg+ffplay tied to the shell
        cmd = (f'trap "kill -9 -$$" TERM INT HUP; '
               f'{ffmpeg_cmd} | '
               'ffplay -nodisp -loglevel quiet -f s16le -ar 48000 '
               '-ch_layout stereo -i - -volume 25')
        try:
            self._music_proc = subprocess.Popen(
                ["sh", "-c", cmd],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, preexec_fn=_preexec)
            try:
                os.makedirs(os.path.expanduser("~/.cache"), exist_ok=True)
                with open(self._music_pgid_file(), "w", encoding="ascii") as pgid_file:
                    pgid_file.write(f"{self._music_proc.pid}\n")
            except OSError as exc:
                _log(f"Could not save home-music process group: {exc}")
            _log(f"Music pipeline started: {menu}")
        except Exception as e:
            _log(f"Music start failed: {e}")
        return False

    def _create_startup_screen(self, overlay):
        """PS5-inspired login transition with a soft light beam and fine motes."""
        self.startup_screen = StartupAnimation(
            self._sw, self._sh, on_finished=self._hide_startup_screen)
        overlay.add_overlay(self.startup_screen)
        self.startup_screen.show_all()
        # Safety net only: the animation ends the intro itself when it
        # reaches its duration, so it never drifts from what is on screen.
        GLib.timeout_add_seconds(15, self._hide_startup_screen)

    def _hide_startup_screen(self):
        """Remove the startup screen overlay once services are ready."""
        if self._startup_hidden:
            return False
        self._startup_hidden = True
        self.main_box.set_sensitive(True)
        self.topbar.set_sensitive(True)
        if hasattr(self, 'startup_screen') and self.startup_screen.get_parent():
            self.startup_screen.stop_animation()
            try:
                self._overlay.remove(self.startup_screen)
            except Exception:
                pass
            _log("Startup screen hidden")
        # Play PS5_Home.mp3 immediately after the startup animation ends
        GLib.timeout_add(100, self._play_home_sound)
        # Start the home screen transition (fade in UI over background)
        GLib.timeout_add(100, self._start_home_transition)
        # Background scans wait until the intro is over so their thread work
        # cannot steal frames from it.
        self._steam_game_refresh_timer_id = GLib.timeout_add_seconds(
            4, self._refresh_steam_game_list)
        GLib.timeout_add_seconds(4, self._start_process_logging)
        GLib.timeout_add_seconds(5, _ensure_natural_touchpad_scroll)
        GLib.timeout_add_seconds(6, _ensure_alt_tab_keybinds)
        return False

    def _start_home_transition(self):
        """Show the content and start the one-time carousel entrance."""
        if self._carousel_intro_started:
            return False
        self._carousel_intro_started = True
        self.main_box.show()
        self.topbar.show()
        self.main_box.set_opacity(1.0)
        self.topbar.set_opacity(0.0)
        self._carousel_intro_clock = _FrameTimer()
        self._carousel_intro_elapsed = 0.0
        self._carousel_intro_active = True
        self.carousel.queue_draw()
        self._carousel_intro_id = self.carousel.add_tick_callback(
            self._on_carousel_intro_animate)
        return False

    def _on_carousel_intro_animate(self, widget, frame_clock, _user_data=None):
        # The draw handler reads this value, so tile positions come from the
        # same frame timestamp as the tick rather than a later wall-clock read.
        elapsed = self._carousel_intro_clock.advance(frame_clock)
        self._carousel_intro_elapsed = elapsed
        progress = min(1.0, elapsed / self._carousel_intro_duration)
        widget.queue_draw()
        if progress >= 1.0:
            self._carousel_intro_active = False
            self._carousel_intro_id = None
            widget.queue_draw()
            self._start_topbar_fade()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _start_topbar_fade(self):
        self._topbar_fade_clock = _FrameTimer()
        self._topbar_fade_active = True
        self.topbar.set_opacity(0.0)
        self._topbar_fade_id = self.add_tick_callback(
            self._on_topbar_fade_animate)

    def _on_topbar_fade_animate(self, _widget, frame_clock, _user_data=None):
        elapsed = self._topbar_fade_clock.advance(frame_clock)
        progress = min(1.0, elapsed / self._topbar_fade_duration)
        self.topbar.set_opacity(_cubic_bezier_y(progress))
        if progress >= 1.0:
            self._topbar_fade_active = False
            self._topbar_fade_id = None
            self._show_status_notices(
                show_controller=self._pad_dev is not None,
                show_microphone=True)
            self._start_microphone_state_monitor()
            self._info_fade_delay_id = GLib.timeout_add(
                int(self._info_fade_delay * 1000), self._start_info_box_fade)
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _start_info_box_fade(self):
        self._info_fade_clock = _FrameTimer()
        self._info_fade_delay_id = None
        self.info_box.set_opacity(0.0)
        self.info_box.set_margin_bottom(
            self._info_box_base_margin_bottom + self._info_box_start_offset)
        self._info_fade_id = self.add_tick_callback(
            self._on_info_box_fade_animate)
        return False

    def _on_info_box_fade_animate(self, _widget, frame_clock, _user_data=None):
        elapsed = self._info_fade_clock.advance(frame_clock)
        progress = min(1.0, elapsed / self._info_fade_duration)
        eased = _cubic_bezier_y(progress)
        self.info_box.set_opacity(eased)
        margin_bottom = round(
            self._info_box_base_margin_bottom +
            self._info_box_start_offset * (1.0 - eased))
        self.info_box.set_margin_bottom(margin_bottom)
        if progress >= 1.0:
            self._info_fade_id = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _play_home_sound(self):
        """Play PS5_Home.mp3 once over the looping menu music."""
        stinger = os.path.expanduser("~/.config/console-de/sfx/PS5_Home.mp3")
        if not os.path.isfile(stinger):
            _log(f"Home sound not found: {stinger}")
            return False
        try:
            cmd = (f'ffmpeg -nostdin -loglevel quiet -i "{stinger}" '
                   f'-filter_complex "volume=4,aformat=sample_rates=48000:channel_layouts=stereo[out]" '
                   f'-map [out] -f s16le -ar 48000 -ac 2 - | '
                   f'ffplay -nodisp -loglevel quiet -f s16le -ar 48000 '
                   f'-ch_layout stereo -i - -volume 100 -autoexit')
            self._home_sound_proc = subprocess.Popen(
                ["sh", "-c", cmd],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            _log("Home sound playing once over menu music")
        except Exception as e:
            _log(f"Home sound failed: {e}")
        return False


    def _trim_games_list(self, games):
        """Cap the carousel at CAROUSEL_GAME_LIMIT games followed by the
        Game Library tile, which always stays last. Games are ordered most
        recently opened first, so the oldest-opened ones fall off the end."""
        library = next((g for g in games if g.get("library")), None) or {
            "name": "Game Library", "appid": None,
            "steam": False, "library": True,
        }
        items = [g for g in games if not g.get("library")]
        return items[:self.CAROUSEL_GAME_LIMIT] + [library]

    def _move_to_front(self, items, key, value):
        """Move the item whose items[i][key]==value to index 0 of items."""
        for i, item in enumerate(items):
            if item.get(key) == value:
                if i == 0:
                    return False  # already at front
                items.pop(i)
                items.insert(0, item)
                return True
        return False

    def _load_game_order(self):
        """Apply persisted game order (promoted games stay at front across restarts)."""
        order_file = os.path.expanduser("~/.config/console-de/game_order")
        if not os.path.isfile(order_file):
            return
        try:
            with open(order_file, "r") as f:
                saved_appids = [line.strip() for line in f if line.strip()]
        except Exception as e:
            _log(f"Failed to read game order: {e}")
            return
        if not saved_appids:
            return
        # Build a lookup by appid
        by_appid = {g.get('appid'): g for g in self.games}
        ordered = []
        for appid in saved_appids:
            g = by_appid.get(appid)
            if g:
                ordered.append(g)
        # Append any games not in the saved list (new games) at the end
        for g in self.games:
            if g not in ordered:
                ordered.append(g)
        if ordered != self.games:
            self.games = ordered
            _log(f"Restored saved game order ({len(saved_appids)} games)")
            self.gsel = 0

    def _refresh_steam_game_list(self):
        """Rescan Steam manifests away from GTK's drawing thread."""
        self._steam_game_refresh_timer_id = None
        if self._steam_game_scan_in_progress:
            self._steam_game_refresh_timer_id = GLib.timeout_add_seconds(
                5, self._refresh_steam_game_list)
            return False
        self._steam_game_scan_in_progress = True

        def scan_games():
            try:
                discovered = list_steam_games()
                error = None
            except Exception as exc:
                discovered = None
                error = exc
            GLib.idle_add(self._finish_steam_game_refresh, discovered, error)

        threading.Thread(target=scan_games, name="steam-library-scan",
                         daemon=True).start()
        self._steam_game_refresh_timer_id = GLib.timeout_add_seconds(
            30, self._refresh_steam_game_list)
        return False

    def _finish_steam_game_refresh(self, discovered, error):
        self._steam_game_scan_in_progress = False
        if error is not None:
            _log(f"Steam game-list refresh failed: {error}")
            return False
        try:
            selected_appid = (self.games[self.gsel].get("appid")
                              if self.games and 0 <= self.gsel < len(self.games)
                              else None)
            library = next((g for g in self.games if g.get("library")), None)
            installed = {g["appid"]: g for g in discovered}
            kept = [installed[g["appid"]] for g in self.games
                    if not g.get("library") and g.get("appid") in installed]
            kept_ids = {g["appid"] for g in kept}
            extra = [g for g in discovered if g["appid"] not in kept_ids]
            new_list = self._trim_games_list(
                kept + extra + ([library] if library else []))
            old_sig = [(g.get("appid"), g.get("name")) for g in self.games]
            new_sig = [(g.get("appid"), g.get("name")) for g in new_list]
            if old_sig != new_sig:
                self.games = new_list
                if selected_appid is not None:
                    self.gsel = next((i for i, game in enumerate(self.games)
                                      if game.get("appid") == selected_appid),
                                     min(self.gsel, max(0, len(self.games) - 1)))
                elif self.games:
                    # Library tile was selected: it is always the last tile
                    self.gsel = len(self.games) - 1
                else:
                    self.gsel = 0
                self._load_carousel_pixbufs()
                if self.games:
                    self._refresh_selection()
                else:
                    self._update_game_info()
                    self._update_play_button_label()
                if hasattr(self, "carousel"):
                    self.carousel.queue_draw()
                _log(f"Steam game list refreshed: {len(self.games)} games")
        except Exception as exc:
            _log(f"Steam game-list refresh update failed: {exc}")
        return False

    def _save_game_order(self):
        """Persist current game order so promoted games stay at front."""
        order_file = os.path.expanduser("~/.config/console-de/game_order")
        try:
            with open(order_file, "w") as f:
                for g in self.games:
                    aid = g.get('appid')
                    if aid is not None:
                        f.write(f"{aid}\n")
        except Exception as e:
            _log(f"Failed to save game order: {e}")

    def _schedule_promote(self, appid=None, name=None, app=None):
        """Schedule promoting a recently launched item to the front after 5s.

        Cancels any pending promotion so only the most recent launch counts.
        """
        if self._promote_timer_id is not None:
            try:
                GLib.source_remove(self._promote_timer_id)
            except Exception:
                pass
        self._promote_appid = appid
        self._promote_name = name
        self._promote_app = app
        self._promote_timer_id = GLib.timeout_add_seconds(5, self._promote_launched)

    def _promote_launched(self):
        """A few seconds after launch, move the recently opened item to the front.

        Runs while the user is in the (fullscreen) game/app, so they never see
        the reorder happen — when they return to the DE it's already at the start.
        """
        self._promote_timer_id = None
        changed = False
        apps_changed = False
        if self._promote_appid is not None and self.games:
            changed = self._move_to_front(self.games, 'appid', self._promote_appid)
        promote_app = getattr(self, "_promote_app", None)
        if promote_app is not None and self.apps:
            # Move that exact app (names are not unique across .desktop files).
            idx = next((i for i, a in enumerate(self.apps)
                        if a is promote_app), None)
            if idx is not None and idx > 0:
                self.apps.insert(0, self.apps.pop(idx))
                apps_changed = True
        elif self._promote_name is not None and self.apps:
            apps_changed = self._move_to_front(
                self.apps, 'name', self._promote_name)
        if changed:
            self.gsel = 0
            self._refresh_selection()
            self._save_game_order()
            self._load_carousel_pixbufs()
        if apps_changed:
            self.asel = 0
            self._sync_app_tiles_to_order()
            self._refresh_app_selection()
        if promote_app is not None and self._promote_home_app(promote_app):
            changed = True
        if changed or apps_changed:
            _log("Promoted recently launched item to front")
        self._promote_appid = None
        self._promote_name = None
        self._promote_app = None
        return False  # one-shot timer

    def _find_steam_pid(self):
        """Find a running Steam process PID."""
        return _swr("steam-pid", 2.0, self._scan_steam_pid)

    @staticmethod
    def _scan_steam_pid():
        try:
            for entry in os.scandir("/proc"):
                if not entry.name.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry.name}/comm", "rb") as fh:
                        if fh.read().strip() == b"steam":
                            return int(entry.name)
                except OSError:
                    continue
        except OSError:
            pass
        return None

    def _wake_steam_process(self, pid):
        """Resume Steam if an earlier shell version left it stopped."""
        try:
            pgid = os.getpgid(pid)
            if pgid == pid:
                # Older shell code launched Steam in its own session before
                # stopping the process group, so resume that group together.
                os.killpg(pgid, signal.SIGCONT)
            else:
                # Do not signal an unrelated session/process group.
                os.kill(pid, signal.SIGCONT)
            _log(f"Steam process resumed (pid={pid}, pgid={pgid})")
        except ProcessLookupError:
            _log(f"Steam process {pid} exited before resume")
        except Exception as e:
            _log(f"Steam resume failed (pid={pid}): {e}")

    def _ensure_steam_running(self):
        """Start Steam quietly in the background without freezing its client."""
        pid = self._find_steam_pid()
        if pid is None:
            try:
                proc = subprocess.Popen(
                    ["steam", "-silent"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True)
                pid = proc.pid
                # Let Steam finish initialization so later -applaunch requests
                # can reach its client. The DE remains above it during startup.
                _log(f"Steam started quietly in background (pid={pid})")
                # Reassert the DE after the compositor has had time to process
                # any window Steam created while starting.
                GLib.timeout_add(700, self._restore_de_foreground)
                GLib.timeout_add(1800, self._restore_de_foreground)
            except Exception as e:
                _log(f"Steam start failed: {e}")
                return False
        else:
            self._wake_steam_process(pid)

        _log("Steam running in background")
        # This is a one-shot GLib timeout; do not start duplicate checks.
        return False

    def _restore_de_foreground(self):
        """Keep the DE above Steam and restore it after Steam startup."""
        try:
            # Steam's startup callbacks can arrive after Play was pressed. Never
            # let a stale callback raise the shell over a game launch.
            if (self._active_game_appid and
                    not self._user_requested_de_foreground):
                _log("Skipped Steam startup foreground restore during game session")
                return False
            self.set_keep_above(True)
            self.present()
            _log("DE foreground restored after Steam startup")
        except Exception as e:
            _log(f"DE foreground restore failed: {e}")
        return False

    def _opened_game_record(self, appid):
        appid = str(appid or "")
        return next((record for record in self._opened_applications
                     if record.get("kind") == "game" and
                     record.get("appid") == appid), None)

    def _opened_application_is_running(self, record):
        now = time.monotonic()
        if record.get("kind") == "game":
            pids = self._find_game_processes_for(
                record.get("appid"), record.get("name"),
                record.get("pre_pids", set()))
            record["pids"] = pids
            if pids:
                record["ever_seen"] = True
                record["last_seen"] = now
                return True
            if record.get("ever_seen"):
                return now - record.get("last_seen", now) < 5.0
            # Leave time for Steam and Proton to create the actual game process.
            return now - record.get("opened_at", now) < 180.0

        pgid = record.get("pgid")
        if pgid is None:
            process = record.get("process")
            return process is not None and process.poll() is None
        process = record.get("process")
        if process is not None:
            process.poll()  # Reap the launcher wrapper when it has exited.
        try:
            os.killpg(int(pgid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except (OSError, TypeError, ValueError):
            process = record.get("process")
            return process is not None and process.poll() is None

    def _refresh_opened_applications(self):
        live = []
        for record in self._opened_applications:
            if self._opened_application_is_running(record):
                live.append(record)
            else:
                _log(f"Opened app exited: {record.get('name', 'Unknown app')}")
        self._opened_applications = live
        return live

    def _ensure_open_application_slot(self):
        """Keep at most four DE-launched games/apps, evicting oldest first."""
        self._refresh_opened_applications()
        while len(self._opened_applications) >= self._opened_application_limit:
            oldest = self._opened_applications.pop(0)
            self._close_opened_application(oldest)

    def _close_opened_application(self, record):
        """Request a close for the oldest app, then force it only if needed."""
        name = record.get("name", "Unknown app")
        self._thaw_record(record)   # a stopped process cannot act on SIGTERM
        if record.get("kind") == "game":
            pids = self._find_game_processes_for(
                record.get("appid"), name, record.get("pre_pids", set()))
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    _log(f"Could not close oldest game process {pid}: {exc}")
        else:
            pgid = record.get("pgid")
            if pgid is not None:
                try:
                    os.killpg(int(pgid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except (OSError, TypeError, ValueError) as exc:
                    _log(f"Could not close oldest app process group: {exc}")

        _log(f"Closing oldest opened app: {name} "
             f"(kind={record.get('kind')}, appid={record.get('appid', '')})")
        GLib.timeout_add(2000, self._force_close_opened_application, record)
        if (record.get("kind") == "game" and
                str(self._active_game_appid or "") == record.get("appid")):
            self._active_game_appid = None
            self._active_game_name = ""
            self._game_session_active = False
            self._game_handoff_confirmed = False
            self._game_handoff_time = None
            self._game_missing_since = None
            self._launch_pre_procs = set()
            self._user_requested_de_foreground = False
            self._update_play_button_label()
        elif (record.get("kind") == "app" and
              record.get("id") == self._active_external_launch_id):
            self._active_external_app = False
            self._active_external_launch_id = None

    def _force_close_opened_application(self, record):
        """Finish closing an evicted app if it ignored the graceful request."""
        name = record.get("name", "Unknown app")
        self._thaw_record(record)
        if record.get("kind") == "game":
            pids = self._find_game_processes_for(
                record.get("appid"), name, record.get("pre_pids", set()))
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    _log(f"Could not force-close game process {pid}: {exc}")
        else:
            pgid = record.get("pgid")
            if pgid is not None:
                try:
                    os.killpg(int(pgid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except (OSError, TypeError, ValueError) as exc:
                    _log(f"Could not force-close app process group: {exc}")
        _log(f"Evicted app close completed: {name}")
        return False

    def _latest_running_game_record(self):
        self._refresh_opened_applications()
        for record in reversed(self._opened_applications):
            if (record.get("kind") == "game" and
                    self._opened_application_is_running(record)):
                return record
        return None

    def _activate_game_record(self, record):
        """Make one tracked game the current game for existing audio/focus code."""
        self._active_game_appid = str(record.get("appid") or "")
        self._active_game_name = record.get("name", "")
        self._launch_pre_procs = set(record.get("pre_pids", set()))
        record["last_activated"] = time.monotonic()
        record["last_foreground"] = time.monotonic()
        self._front_record_id = record.get("id")

    def _launch_app(self, app=None):
        self._cancel_home_foreground_enforcement()
        if app is None:
            app = self._selected_app()
        if app is None:
            return
        existing = self._running_app_record(app)
        if existing is not None:
            self._resume_app_record(existing)
            return
        cmd = re.sub(r'%[fFuUdDnNickvm]', '', app.get('exec', '')).strip()
        if not cmd:
            _log(f"App has no exec: {app['name']}")
            return
        # Red (YouTube client) only reads the controller in its TV mode.
        if "com.ktechpit.red" in cmd and not re.search(r"(^|\s)(--tv|-t|--music|-m)(\s|$)", cmd):
            cmd += " --tv"
        self._ensure_open_application_slot()
        _log(f"Launch app: {app['name']} -> {cmd}")
        # Stop the menu music right away instead of waiting for a focus event
        # (the shell can keep reporting focus while the app is still opening).
        self._pause_music()
        # Let the launched app take the fullscreen layer and focus.
        self._set_shell_layer("bottom")
        self.set_keep_above(False)
        bridge = "com.ktechpit.red" in cmd
        if bridge and self._bridge_keyboard_ready():
            # Red's own gamepad support never saw the controller here, so the
            # shell keeps the pad and types the matching keys into Red.
            self._set_controller_owner("game")
            self._bridge_release_all()
        else:
            bridge = False
            # Ungrab gamepad so the launched game can see it
            self._ungrab_gamepad()
        try:
            process = subprocess.Popen(
                cmd, shell=True, env=_gpu_offload_env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            self._opened_application_sequence += 1
            record = {
                "id": self._opened_application_sequence,
                "kind": "app", "name": app["name"], "command": cmd,
                "opened_at": time.monotonic(), "process": process,
                "pgid": process.pid, "app": app, "bridge": bridge,
                "app_key": app.get("desktop_id") or app.get("name"),
                "last_foreground": time.monotonic(),
            }
            self._opened_applications.append(record)
            self._front_record_id = record["id"]
            self._active_external_app = True
            self._active_external_launch_id = record["id"]
            self._bridge_launch_id = record["id"] if bridge else None
            GLib.timeout_add(500, self._watch_external_app, record["id"], 0)
            # Background games remain registered and muted, but must not be
            # treated as the foreground audio/input owner while this app runs.
            self._active_game_appid = None
            self._active_game_name = ""
            self._game_session_active = False
            self._user_requested_de_foreground = False
            _log(f"Tracked opened app {record['id']}/"
                 f"{self._opened_application_limit}: {app['name']} "
                 f"(pid={process.pid})")
        except Exception as e:
            _log(f"App launch failed: {e}")
        GLib.timeout_add(4000, self._music_focus_check)
        # Promote recently opened item to front a few seconds after launch
        self._schedule_promote(name=app.get('name'), app=app)

    def _watch_external_app(self, launch_id, misses):
        """Poll a DE-launched app; when it closes, take the shell back.

        This deliberately does not depend on _active_external_app: a stray
        focus event can clear that flag while the shell is still demoted to
        the background layer with the gamepad released.
        """
        if launch_id in self._finished_external_ids:
            return False
        record = next((r for r in self._opened_applications
                       if r.get("id") == launch_id), None)
        if record is not None and self._opened_application_is_running(record):
            misses = 0
        else:
            misses += 1
        if misses >= 3:  # ~1.5s of absence, ignores brief relaunch gaps
            self._finish_external_app_session(launch_id)
            return False
        GLib.timeout_add(500, self._watch_external_app, launch_id, misses)
        return False

    def _finish_external_app_session(self, launch_id):
        """Restore shell focus, keyboard and gamepad ownership after an app exits."""
        if launch_id in self._finished_external_ids:
            return False
        self._finished_external_ids.add(launch_id)
        if launch_id == self._bridge_launch_id:
            self._bridge_release_all()
            self._bridge_launch_id = None
        _log(f"Launched app {launch_id} exited")
        self._opened_applications = [
            r for r in self._opened_applications if r.get("id") != launch_id]
        # Something else (another app or a game) is now in front: leave it be.
        other_app = (self._active_external_app and
                     self._active_external_launch_id not in (None, launch_id))
        game_in_front = bool(
            self._active_game_appid and
            not self._user_requested_de_foreground and
            self._is_launched_game_running())
        if other_app or game_in_front:
            _log("Another app/game owns the foreground; shell left as is")
            return False
        _log("Reclaiming shell input after app exit "
             f"(owner={self._controller_owner}, passthrough="
             f"{self._gamepad_passthrough_active}, active={self.is_active()})")
        self._active_external_app = False
        self._active_external_launch_id = None
        self._user_requested_de_foreground = False
        self._set_controller_owner(
            "control_center" if self.control_center_open else "de")
        self._regrab_gamepad()
        self.set_accept_focus(True)
        self._set_shell_layer("overlay")
        self.set_keep_above(True)
        self.deiconify()
        self._cancel_home_foreground_enforcement()
        if not self.control_center_open:
            self._schedule_home_foreground()
        self._update_play_button_label()
        self._resume_music()
        return False

    def _resume_game_record(self, appid, name):
        """Bring an already-running (possibly frozen) game back to the front."""
        appid = str(appid or "")
        previous_appid = str(self._active_game_appid or "")
        game_record = self._opened_game_record(appid)
        resume_specific_game = bool(
            game_record is not None and previous_appid != appid)
        _log(f"Resume background game: {name} (appid={appid})")
        # Resuming counts as opening: bump it to the front of the carousel
        # (applied as soon as the DE loses focus to the game).
        self._schedule_promote(appid=appid)
        if game_record is not None:
            self._activate_game_record(game_record)
            self._game_session_active = True
            self._game_handoff_confirmed = True
            self._game_handoff_time = time.monotonic()
            self._game_missing_since = None
        self._active_external_app = False
        self._active_external_launch_id = None
        if self._background_suspend_timer is not None:
            try:
                GLib.source_remove(self._background_suspend_timer)
            except Exception:
                pass
            self._background_suspend_timer = None
        self._user_requested_de_foreground = False
        # Keep DE ownership until the compositor has actually moved focus
        # away. This resumes the existing game window instead of asking
        # Steam to relaunch an app that is already running.
        self._set_controller_owner("de")
        self._control_center_return_to_game = False
        self._pause_music()
        self._update_play_button_label()
        # A mapped layer-shell surface can retain its old layer and
        # keyboard focus in Labwc after set_layer()/set_keyboard_mode().
        # Unmap it first so the background layer and non-interactive
        # keyboard mode are committed when it is mapped again. This lets
        # the already-running game regain focus without a window-switcher
        # detour.
        remap_shell = bool(self._shell_layer_shell and self.get_mapped())
        if remap_shell:
            self.hide()
        self.set_accept_focus(False)
        self._set_shell_layer("bottom")
        self.set_keep_above(False)
        steam_pid = self._find_steam_pid()
        if steam_pid is not None:
            self._wake_steam_process(steam_pid)
        if remap_shell:
            self.show()
            _log("DE layer remapped to background before game resume")
        else:
            # Without layer-shell support, changing keep-above does not
            # reliably return keyboard focus beneath a fullscreen GTK
            # window. Iconify the DE to force the compositor to reactivate
            # the already-running game underneath it.
            self.iconify()
            _log("DE window iconified to return focus to the running game")
        if resume_specific_game:
            # Steam routes an -applaunch request for an already-running
            # AppID to that game's existing instance, allowing selection
            # of an older entry while other games remain open.
            try:
                subprocess.Popen(
                    ["steam", "-silent", "-applaunch", appid],
                    env=_gpu_offload_env(), stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                _log(f"Requested existing Steam game to foreground: {appid}")
            except Exception as exc:
                _log(f"Could not foreground selected Steam game {appid}: {exc}")
        else:
            # Preserve the established handoff for the most recently
            # focused game; it avoids the task-switcher flash.
            GLib.timeout_add(120, self._focus_previous_window_after_resume)
            _log("Resume requested; scheduling explicit Labwc game focus")
        if game_record is not None:
            game_record["focus_ok"] = False
            GLib.timeout_add(250, self._focus_record_window, game_record)
        if self._game_check_timer_id is None:
            self._game_check_timer_id = GLib.timeout_add(
                200, self._check_game_launched)

    def _play_selected(self):
        self._cancel_home_foreground_enforcement()
        g = self.games[self.gsel]
        if g.get('library'):
            _log("Launch: Game Library - opening All Games")
            self._open_all_games()
            return
        if self._is_background_resume_selection():
            self._resume_game_record(g.get("appid"), g["name"])
            return

        _log(f"Launch: {g['name']} (appid={g.get('appid')})")
        self._ensure_open_application_slot()
        self._user_requested_de_foreground = False
        self._active_game_appid = str(g.get('appid') or "")
        self._active_game_name = g.get("name", "")
        self._update_play_button_label()
        self._show_launch_cover(g)
        self._opened_application_sequence += 1
        game_record = {
            "id": self._opened_application_sequence,
            "kind": "game", "name": self._active_game_name,
            "appid": self._active_game_appid,
            "opened_at": time.monotonic(),
            "pre_pids": set(self._launch_pre_procs),
            "pids": set(), "ever_seen": False,
            "last_seen": time.monotonic(),
        }
        game_record["last_foreground"] = time.monotonic()
        self._opened_applications.append(game_record)
        self._front_record_id = game_record["id"]
        _log(f"Tracked opened app {game_record['id']}/"
             f"{self._opened_application_limit}: {game_record['name']} "
             f"(appid={game_record['appid']})")
        # The DE stays above Steam while browsing, but must yield the top
        # fullscreen layer so the game window can become visible.
        self._set_shell_layer("bottom")
        self.set_keep_above(False)
        self._ungrab_gamepad()
        # Recover a client that an earlier shell version may have left stopped.
        steam_pid = self._find_steam_pid()
        if steam_pid is not None:
            self._wake_steam_process(steam_pid)
        try:
            subprocess.Popen(
                ["steam", "-silent", "-applaunch", str(g['appid'])],
                env=_gpu_offload_env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _log("Launch command sent")
        except Exception as e:
            _log(f"Launch failed: {e}")
        # Game audio can attach a little after its process starts. Retry
        # against the current stream IDs so launch never inherits a stale mute.
        self._resume_background_audio()
        self._schedule_promote(appid=g.get('appid'))

    def _show_launch_cover(self, game=None):
        """Show a compositor-level cover revealing game art from the left."""
        if self._launch_cover is not None:
            return
        _log("LAUNCH COVER: shown")
        self._pause_music()
        self._launch_cover_clip_width = 0
        self._launch_cover_anim_id = None
        self._launch_cover_anim_start = None  # set on the first animation frame

        # Load game background art
        art_pb = None
        if game:
            art = _bg_art_for(game)
            if art:
                _log(f"LAUNCH COVER: art found for {game.get('name')}")
                art_pb = _cover_pixbuf(art, self._sw, self._sh)
                if art_pb:
                    _log("LAUNCH COVER: art pixbuf created")
                else:
                    _log("LAUNCH COVER: art pixbuf failed")
        self._launch_cover_art_pb = art_pb
        self._launch_cover_surface = None
        self._launch_cover_prev_clip = 0
        if art_pb is not None and HAVE_CAIRO:
            # Convert the art to an opaque Cairo surface once, before the
            # first frame; converting the pixbuf on every frame was the stall.
            self._launch_cover_surface = self._build_launch_cover_surface(
                art_pb, self._sw, self._sh)

        use_layer_shell = self._shell_layer_shell
        if use_layer_shell:
            cover = Gtk.ApplicationWindow(
                application=self.get_application(), title="Console DE launch cover")
            cover.set_decorated(False)
            cover.set_skip_taskbar_hint(True)
            cover.set_skip_pager_hint(True)
            cover.set_accept_focus(False)
            GtkLayerShell.init_for_window(cover)
            GtkLayerShell.set_namespace(cover, "console-de-launch-cover")
            if self._primary_monitor is not None:
                try:
                    GtkLayerShell.set_monitor(cover, self._primary_monitor)
                except Exception as exc:
                    _log(f"Could not assign launch cover to primary monitor: {exc}")
            GtkLayerShell.set_layer(cover, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_keyboard_mode(
                cover, GtkLayerShell.KeyboardMode.NONE)
            GtkLayerShell.set_exclusive_zone(cover, -1)
            for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                         GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
                GtkLayerShell.set_anchor(cover, edge, True)

            da = Gtk.DrawingArea()
            da.set_size_request(self._sw, self._sh)
            da.connect("draw", self._draw_launch_cover)
            cover.add(da)
            self._launch_cover_da = da
            self._launch_cover = cover
            cover.show_all()
            _log("LAUNCH COVER: using Wayland overlay layer")
        else:
            # X11 fallback: keep the cover in the shell window when the
            # layer-shell protocol is unavailable.
            da = Gtk.DrawingArea()
            da.set_hexpand(True)
            da.set_vexpand(True)
            da.connect("draw", self._draw_launch_cover)
            self._overlay.add_overlay(da)
            self._launch_cover_da = da
            self._launch_cover = da
            da.show_all()

        # Animate reveal from left
        # Frame-clock driven: one step per display frame at any refresh rate.
        self._launch_cover_anim_id = self._launch_cover_da.add_tick_callback(
            self._animate_launch_cover)

        self._launch_show_time = time.monotonic()
        self._launch_cover_animating = True
        self._game_handoff_confirmed = False
        self._game_session_active = False
        self._game_handoff_time = None
        self._game_missing_since = None
        self._launch_game_seen_at = None
        # Store game info for process matching
        self._launch_game_name = game.get("name", "") if game else ""
        self._launch_game_appid = str(game.get("appid", "")) if game else ""
        # Snapshot current processes (backup detection only)
        self._launch_pre_procs = self._get_running_procs()
        # Only hide after both the game exists and the DE is no longer active.
        if self._game_check_timer_id is None:
            self._game_check_timer_id = GLib.timeout_add(
                200, self._check_game_launched)

    @staticmethod
    def _build_launch_cover_surface(pb, w, h):
        """Opaque, screen-sized Cairo copy of the cover art (art anchored top-left)."""
        w, h = int(w), int(h)
        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
        cr = cairo.Context(surface)
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        pw, ph = pb.get_width(), pb.get_height()
        if pw > 0 and ph > 0:
            scale = max(w / pw, h / ph)
            nw, nh = max(1, int(pw * scale)), max(1, int(ph * scale))
            if (nw, nh) != (pw, ph):
                pb = _scaled_pb(pb, nw, nh)
            _set_source_pb(cr, pb, max(0, (w - nw) // 2),
                                        max(0, (h - nh) // 2))
            cr.paint()
        surface.flush()
        return surface

    def _draw_launch_cover(self, widget, cr):
        """Draw the cached cover art revealed from the left edge."""
        if not HAVE_CAIRO:
            return False
        alloc = widget.get_allocation()
        w, h = alloc.width, alloc.height
        clip_w = getattr(self, "_launch_cover_clip_width", 0)
        pb = getattr(self, "_launch_cover_art_pb", None)

        if pb is None:
            # No art available: draw black curtain
            cr.set_source_rgba(0.0, 0.0, 0.0, 1.0)
            cr.rectangle(0, 0, w, h)
            cr.fill()
            return False

        surface = getattr(self, "_launch_cover_surface", None)
        if surface is None or (surface.get_width(), surface.get_height()) != (w, h):
            if w <= 0 or h <= 0:
                return False
            surface = self._launch_cover_surface = \
                self._build_launch_cover_surface(pb, w, h)

        # GTK clips cr to the freshly revealed strip; a plain opaque copy of
        # the cached surface is all each frame has to do.
        cr.save()
        cr.rectangle(0, 0, min(clip_w, w), h)
        cr.clip()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_surface(surface, 0, 0)
        cr.paint()
        cr.restore()
        return False

    def _animate_launch_cover(self, da, frame_clock):
        """Reveal the launch cover left to right with an ease-out, once per frame."""
        if da is not getattr(self, "_launch_cover_da", None):
            return GLib.SOURCE_REMOVE
        if getattr(self, "_launch_cover_anim_start", None) is None and \
                not getattr(self, "_launch_cover_animating", False):
            return GLib.SOURCE_REMOVE
        w = da.get_allocated_width()
        h = da.get_allocated_height()
        if w <= 0:
            return GLib.SOURCE_CONTINUE

        # Start the clock on the first frame we actually get to draw, so the
        # time spent creating the window is not eaten from the animation.
        now = frame_clock.get_frame_time() / 1_000_000.0
        if getattr(self, "_launch_cover_anim_start", None) is None:
            self._launch_cover_anim_start = now
        t = min(1.0, max(0.0, (now - self._launch_cover_anim_start) / 0.30))
        progress = 1.0 - (1.0 - t) ** 3   # cubic ease-out

        previous = int(getattr(self, "_launch_cover_prev_clip", 0))
        clip_w = int(round(w * progress))
        self._launch_cover_clip_width = clip_w
        if clip_w > previous:
            # Only the newly revealed strip needs repainting.
            da.queue_draw_area(max(0, previous - 1), 0,
                               clip_w - previous + 2, h)
            self._launch_cover_prev_clip = clip_w

        if t >= 1.0:
            self._launch_cover_anim_id = None
            self._launch_cover_animating = False
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _hide_launch_cover(self):
        _log("LAUNCH COVER: hidden")
        self._launch_show_time = None
        self._launch_cover_anim_start = None
        self._launch_cover_animating = False
        # Stop any in-progress animation
        anim_id = getattr(self, "_launch_cover_anim_id", None)
        if anim_id is not None:
            try:
                cover_da = getattr(self, "_launch_cover_da", None)
                if cover_da is not None:
                    cover_da.remove_tick_callback(anim_id)
            except Exception:
                pass
            self._launch_cover_anim_id = None

        if self._launch_cover is not None:
            cover = self._launch_cover
            self._launch_cover = None
            self._launch_cover_da = None
            self._launch_cover_art_pb = None
            self._launch_cover_surface = None
            self._launch_cover_scaled = None
            self._launch_cover_clip_width = 0
            try:
                if cover.get_parent() is self._overlay:
                    self._overlay.remove(cover)
                else:
                    cover.destroy()
            except Exception:
                pass

    def _place_launch_cover_below_game(self):
        """Keep the launch curtain visible but let the fullscreen game cover it."""
        cover = self._launch_cover
        if cover is None or not self._shell_layer_shell:
            return
        try:
            GtkLayerShell.set_layer(cover, GtkLayerShell.Layer.BOTTOM)
            GtkLayerShell.set_keyboard_mode(
                cover, GtkLayerShell.KeyboardMode.NONE)
            _log("LAUNCH COVER: moved below game layer")
        except Exception as exc:
            _log(f"LAUNCH COVER: could not lower behind game: {exc}")

    def _get_running_procs(self):
        """Return dict of {pid: cmdline} for all running processes."""
        procs = {}
        try:
            for pid_dir in os.listdir("/proc"):
                if not pid_dir.isdigit():
                    continue
                try:
                    with open(f"/proc/{pid_dir}/cmdline", "r") as f:
                        cmdline = f.read().replace("\x00", " ").strip()
                    if cmdline:
                        procs[pid_dir] = cmdline
                except Exception:
                    pass
        except Exception:
            pass
        return procs

    def _find_game_processes_for(self, appid, game_name, pre_pids=None):
        """Cached (stale-while-revalidate) so /proc is never scanned on the UI thread."""
        key = ("game", str(appid or ""), game_name or "",
               frozenset(str(p) for p in (pre_pids or ())))
        return set(_swr(key, 0.7, lambda: self._scan_game_processes(
            appid, game_name, pre_pids)))

    def _scan_game_processes(self, appid, game_name, pre_pids=None):
        """Find one game's processes without confusing other Steam titles."""
        appid = str(appid or "")
        title = re.sub(r"[^a-z0-9]+", " ",
                       (game_name or "").lower()).strip()
        pre_pids = {str(pid) for pid in (pre_pids or set())}
        title_tokens = [token for token in title.split() if len(token) > 2]
        helper_names = {
            "steam", "steamwebhelper", "gameoverlayui", "wineserver",
            "wine", "wine64", "wineboot", "services", "winedevice",
            "plugplay", "svchost", "lsass", "explorer", "rpcss",
            "tabtip", "xalia",
            "reaper", "srt-bwrap", "pv-adverb", "pressure-vessel",
            "pressure-vessel-wrap", "bwrap", "python", "python3", "sh",
            "bash", "steam-runtime-launcher-service",
        }
        matches = set()
        try:
            for entry in os.scandir("/proc"):
                if not entry.name.isdigit():
                    continue
                # Steam and its client existed before Play; they cannot be
                # evidence that the selected game is still running.
                if entry.name in pre_pids:
                    continue
                try:
                    with open(os.path.join(entry.path, "cmdline"), "rb") as cmd_file:
                        cmd = cmd_file.read().replace(b"\0", b" ").decode(
                            "utf-8", "ignore").strip().lower()
                    argv = shlex.split(cmd) if cmd else []
                    binary = os.path.basename(argv[0]) if argv else ""
                    binary = binary.removesuffix(".exe")
                    if binary in helper_names:
                        continue
                    normalized = re.sub(r"[^a-z0-9]+", " ", cmd)
                    title_match = bool(title_tokens and any(
                        token in normalized for token in title_tokens))
                    appid_match = False
                    if appid:
                        try:
                            with open(os.path.join(entry.path, "environ"), "rb") as env_file:
                                env = env_file.read().replace(b"\0", b"\n").decode(
                                    "utf-8", "ignore")
                            appid_match = any(
                                line.split("=", 1)[-1] == appid
                                for line in env.splitlines()
                                if line.startswith(("SteamAppId=", "SteamGameId=",
                                                   "STEAM_COMPAT_APP_ID=")))
                        except (OSError, PermissionError):
                            pass
                    if title_match or appid_match:
                        matches.add(int(entry.name))
                except (OSError, PermissionError, ValueError):
                    pass
        except OSError as exc:
            _log(f"Game process check failed: {exc}")
        return matches

    def _find_launched_game_processes(self):
        """Find the current game's processes, excluding Steam's helpers."""
        record = self._opened_game_record(self._active_game_appid)
        pre_pids = (record.get("pre_pids", set()) if record is not None
                    else self._launch_pre_procs)
        return self._find_game_processes_for(
            self._active_game_appid, self._active_game_name, pre_pids)

    def _is_launched_game_running(self):
        """Detect the launched game executable, ignoring persistent Steam helpers."""
        return bool(self._find_launched_game_processes())

    def _check_game_launched(self):
        """Track game startup and exit; remove the cover at confirmed handoff."""
        if (self._launch_cover is None and
                not self._game_session_active and
                self._launch_game_seen_at is None):
            self._game_check_timer_id = None
            return False
        if not self._active_game_appid and self._launch_cover is None:
            # An app (or Home) is in front and no game is the current one, so
            # "the active game is gone" must not be read as the game exiting;
            # that used to raise Home over the app. Resuming a game restarts
            # this timer, and exits of background games are tracked per record.
            self._game_check_timer_id = None
            return False
        game_running = bool(
            self._active_game_appid and self._is_launched_game_running())
        if game_running and self._launch_game_seen_at is None:
            self._launch_game_seen_at = time.monotonic()
            _log("Launched game process detected")
        controller_passed_to_game = (
            game_running and self._gamepad_passthrough_active)
        if controller_passed_to_game and not self._game_handoff_confirmed:
            _log("Game detected with controller passthrough; placing cover below game")
            # Keep the curtain above the shell but below normal fullscreen
            # application windows in the compositor stack.
            self._set_shell_layer("background")
            self._place_launch_cover_below_game()
            self._game_handoff_confirmed = True
            self._game_session_active = True
            self._game_handoff_time = time.monotonic()
            self._game_missing_since = None
        if game_running:
            self._game_missing_since = None
        if (not game_running and
                (self._game_session_active or
                 self._launch_game_seen_at is not None) and
                self._game_exit_confirmed()):
            _log("Launched game exited; clearing launch cover and reclaiming shell input")
            self._game_check_timer_id = None
            self._finish_game_session()
            return False
        if not game_running:
            return True
        return True

    def _game_exit_confirmed(self):
        """Ignore short process gaps while Steam is opening the actual game."""
        now = time.monotonic()
        reference_time = (self._game_handoff_time
                          if self._game_handoff_time is not None
                          else self._launch_game_seen_at)
        if reference_time is not None and now - reference_time < 5.0:
            return False
        if self._game_missing_since is None:
            self._game_missing_since = now
            return False
        return now - self._game_missing_since >= 1.0

    def _set_controller_owner(self, owner):
        """Route controller events only to the current top interaction layer."""
        if owner not in ("de", "control_center", "game", "switcher"):
            raise ValueError(f"Invalid controller owner: {owner}")
        previous = self._controller_owner
        self._controller_owner = owner
        if previous != owner:
            _log(f"Controller owner: {previous} -> {owner}")

    def _ungrab_gamepad(self):
        self._set_controller_owner("game")
        self._ungrab_gamepad_devices()

    def _ungrab_gamepad_devices(self):
        """Release evdev grabs so a foreground game can read the controller."""
        self._gamepad_passthrough_active = True
        if self._gamepad_regrab_timer is not None:
            try:
                GLib.source_remove(self._gamepad_regrab_timer)
            except Exception:
                pass
            self._gamepad_regrab_timer = None
        _log("Controller passthrough enabled for launched game")
        for dev in self._pad_devices:
            try:
                dev.ungrab()
                _log(f"Controller interface ungrabbed for game launch: {dev.path}")
            except Exception as e:
                _log(f"Ungrab failed for {dev.path}: {e}")

    def _regrab_gamepad(self, attempt=0):
        """Take controller ownership back, retrying while the game releases it."""
        if attempt == 0 and self._gamepad_regrab_timer is not None:
            try:
                GLib.source_remove(self._gamepad_regrab_timer)
            except Exception:
                pass
        self._gamepad_regrab_timer = None
        if self._controller_owner == "game":
            _log("Controller re-grab cancelled; game owns the top interaction layer")
            return False
        failures = []
        for dev in self._pad_devices:
            try:
                dev.grab()
                _log(f"Controller interface re-grabbed by DE: {dev.path}")
            except Exception as exc:
                failures.append((dev, exc))
                if attempt == 0 or attempt % 10 == 0:
                    _log(f"Re-grab failed for {dev.path}: {exc}")
        if failures:
            self._gamepad_passthrough_active = True
            keep_retrying_for_home = bool(
                self._user_requested_de_foreground and
                self._active_game_appid and self._is_launched_game_running())
            if attempt < 30 or keep_retrying_for_home:
                self._gamepad_regrab_timer = GLib.timeout_add(
                    100 if attempt < 30 else 500,
                    self._regrab_gamepad, attempt + 1)
            else:
                _log("Controller reclaim still failing after 3 seconds; hotplug scan will retry")
            return False
        self._gamepad_passthrough_active = False
        return False

    def _on_destroy(self, w):
        self._raw_hid_capture_stop.set()
        intro_tick = getattr(self, "_carousel_intro_id", None)
        if intro_tick is not None:
            try:
                self.carousel.remove_tick_callback(intro_tick)
            except Exception:
                pass
            self._carousel_intro_id = None
        for tick_attr in ("_orbit_timer_id", "_app_animation_source",
                          "_topbar_fade_id", "_info_fade_id",
                          "_status_notice_fade_id"):
            tick_id = getattr(self, tick_attr, None)
            if tick_id is not None:
                try:
                    self.remove_tick_callback(tick_id)
                except Exception:
                    pass
                setattr(self, tick_attr, None)
        _log("=== Session ended (Ctrl+Alt+Del or logout) ===")
        try:
            self._thaw_all_records()
        except Exception:
            pass
        _log("ShellWindow destroyed")
        if self._background_game_suspended:
            self._resume_background_game()
        for attr in ("_info_fade_delay_id",
                     "_share_press_timer", "_gamepad_monitor_id",
                     "_gamepad_regrab_timer",
                     "_game_check_timer_id", "_background_audio_resume_timer",
                     "_app_page_build_source",
                     "_home_foreground_timer",
                     "_background_suspend_timer",
                     "_cursor_hide_timer", "_focus_restore_timer",
                     "_microphone_monitor_id", "_settings_stats_timer_id",
                     "_process_log_timer_id", "_steam_game_refresh_timer_id",
                     "_status_notice_dismiss_id"):
            timer_id = getattr(self, attr, None)
            if timer_id is not None:
                try:
                    GLib.source_remove(timer_id)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._stop_music()
        if self._screen_record_proc and self._screen_record_proc.poll() is None:
            try:
                self._screen_record_proc.send_signal(signal.SIGINT)
                self._screen_record_proc.wait(timeout=8)
            except Exception as e:
                _log(f"Recording shutdown failed: {e}")
                try:
                    self._screen_record_proc.terminate()
                except Exception:
                    pass
            self._screen_record_proc = None
            self._screen_recording_active = False
        for watch_id in self._pad_watch_ids:
            try:
                GLib.source_remove(watch_id)
            except Exception:
                pass
        for watch_id in self._capture_watch_ids:
            try:
                GLib.source_remove(watch_id)
            except Exception:
                pass
        if self._pad_dev:
            try:
                self._pad_dev.ungrab()
            except Exception:
                pass
        for dev in self._pad_devices:
            try:
                dev.close()
            except Exception:
                pass
        for dev in self._capture_devices:
            try:
                dev.close()
            except Exception:
                pass
        Gtk.main_quit()

    def _pause_music(self):
        """Pause music (used when a game/app takes focus)."""
        if self._music_proc is None or self._music_paused:
            return
        if self._music_proc.poll() is not None:
            return
        try:
            os.killpg(self._music_proc.pid, signal.SIGSTOP)
            self._music_paused = True
            _log("Music paused")
        except Exception as e:
            _log(f"Music pause failed: {e}")

    def _resume_music(self):
        """Resume music when focus returns to the DE."""
        if self._music_proc is None or not self._music_paused:
            return
        if self._music_proc.poll() is not None:
            self._music_paused = False
            return
        try:
            os.killpg(self._music_proc.pid, signal.SIGCONT)
            self._music_paused = False
            _log("Music resumed")
        except Exception as e:
            _log(f"Music resume failed: {e}")

    def _music_focus_check(self):
        """Resume if the DE still has focus 4s after a launch (launch failed/stayed)."""
        if (self.is_active() and not self._active_game_appid and
                not self._active_external_app):
            self._resume_music()
        return False

    def _finish_game_session(self):
        """Restore shell ownership after the game process exits."""
        finished_appid = str(self._active_game_appid or "")
        # The launch cover is a separate Wayland surface and must be destroyed
        # explicitly when returning to the DE.
        self._hide_launch_cover()
        self._resume_background_audio()
        if self._background_audio_resume_timer is not None:
            try:
                GLib.source_remove(self._background_audio_resume_timer)
            except Exception:
                pass
            self._background_audio_resume_timer = None
        self._background_audio_resume_attempts = 0
        self._cancel_home_foreground_enforcement()
        if self._background_suspend_timer is not None:
            try:
                GLib.source_remove(self._background_suspend_timer)
            except Exception:
                pass
            self._background_suspend_timer = None
        self._background_game_suspended = False
        self._background_game_pids.clear()
        self._game_handoff_confirmed = False
        if finished_appid:
            self._opened_applications = [
                record for record in self._opened_applications
                if not (record.get("kind") == "game" and
                        record.get("appid") == finished_appid)]
        self._active_game_appid = None
        self._active_game_name = ""
        self._active_external_app = False
        self._active_external_launch_id = None
        self._user_requested_de_foreground = False
        self._game_session_active = False
        self._game_handoff_confirmed = False
        self._game_handoff_time = None
        self._game_missing_since = None
        self._launch_game_seen_at = None
        self._launch_pre_procs = set()
        self._control_center_return_to_game = False
        next_game = self._latest_running_game_record()
        if next_game is not None:
            self._activate_game_record(next_game)
            self._user_requested_de_foreground = True
            self._game_session_active = True
            self._game_handoff_confirmed = True
            self._game_handoff_time = time.monotonic()
            self._game_missing_since = None
            if self._game_check_timer_id is None:
                self._game_check_timer_id = GLib.timeout_add(
                    200, self._check_game_launched)
            _log(f"Game exited; {next_game['name']} remains open in background")
        self._set_controller_owner(
            "control_center" if self.control_center_open else "de")
        self._regrab_gamepad()
        self.set_accept_focus(True)
        # The shell was demoted while the game ran. Restore it above normal
        # application windows and give it exclusive keyboard ownership.
        self._set_shell_layer("overlay")
        self.set_keep_above(True)
        self.deiconify()
        if not self.control_center_open:
            self._schedule_home_foreground()
        self._update_play_button_label()
        if self.is_active():
            self._resume_music()

    def _stop_music(self):
        if self._music_proc is None:
            self._kill_stale_music()
            return
        pid = self._music_proc.pid
        try:
            os.killpg(pid, signal.SIGCONT)  # unstick if paused
        except Exception:
            pass
        try:
            # kill the WHOLE group (sh wrapper + ffplay), not just the wrapper
            os.killpg(pid, signal.SIGTERM)
            self._music_proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                self._music_proc.wait(timeout=1)
            except Exception:
                pass
        self._music_proc = None
        self._music_paused = False
        try:
            os.unlink(self._music_pgid_file())
        except OSError:
            pass
        self._kill_stale_music()
        _log("Music stopped")

    @staticmethod
    def _music_pgid_file():
        return os.path.expanduser("~/.cache/console-de-home-music.pgid")

    def _on_focus_out(self, widget, event):
        """DE lost focus; keep the launch curtain until the game is ready."""
        _log("Focus: lost")
        if self.control_center_open:
            self._set_controller_owner("control_center")
        elif (self._user_requested_de_foreground and
              self._active_game_appid and self._is_launched_game_running()):
            self._set_controller_owner("de")
            if self._home_foreground_timer is None:
                self._schedule_home_foreground()
        elif (not self._user_requested_de_foreground and
              (self._active_game_appid or
               (self._gamepad_passthrough_active and self._game_session_active))):
            self._ungrab_gamepad()
            if self._active_game_appid:
                self._resume_background_audio()
        self._focus_out_time = time.monotonic()
        if self._focus_restore_timer is not None:
            try:
                GLib.source_remove(self._focus_restore_timer)
            except Exception:
                pass
            self._focus_restore_timer = None
        # labwc can report a short focus loss while the DE layer is being
        # restored after a game exits. Home music should continue in that
        # case; pause it only for a known launched game/app handoff.
        if (self._active_game_appid or self._game_session_active or
                self._active_external_app):
            self._pause_music()
        # Promote right away so the user never sees the reorder when they return
        if self._promote_appid is not None or self._promote_name is not None:
            if self._promote_timer_id is not None:
                try:
                    GLib.source_remove(self._promote_timer_id)
                except Exception:
                    pass
                self._promote_timer_id = None
            self._promote_launched()
        return False

    def _on_focus_in(self, widget, event):
        """Ignore incidental focus while a launched game owns the session."""
        _log("Focus: gained (DE)")
        if self._app_owns_screen():
            _log("Ignoring DE focus; an opened app/game is in front")
            return False
        if self._active_external_app:
            _ext_id = self._active_external_launch_id
            self._active_external_app = False
            self._active_external_launch_id = None
            _ext_rec = next((r for r in self._opened_applications
                             if r.get("id") == _ext_id), None)
            if (_ext_id is not None and (_ext_rec is None or
                    not self._opened_application_is_running(_ext_rec))):
                GLib.idle_add(self._finish_external_app_session, _ext_id)
            latest_game = self._latest_running_game_record()
            if latest_game is not None:
                self._activate_game_record(latest_game)
                self._user_requested_de_foreground = True
                self._game_session_active = True
                self._game_handoff_confirmed = True
                self._game_handoff_time = time.monotonic()
                self._game_missing_since = None
                if self._game_check_timer_id is None:
                    self._game_check_timer_id = GLib.timeout_add(
                        200, self._check_game_launched)
            else:
                self._user_requested_de_foreground = False
            self._resume_music()
        if self.control_center_open:
            self._set_controller_owner("control_center")
        elif (self._active_game_appid and
              not self._user_requested_de_foreground and
              self._is_launched_game_running()):
            self._ungrab_gamepad()
        elif (self._user_requested_de_foreground and self._active_game_appid and
              self._is_launched_game_running()):
            self._set_controller_owner("de")
            if self._home_foreground_timer is None:
                self._schedule_home_foreground()
        else:
            self._set_controller_owner("de")
        if self._game_session_active and self._active_game_appid:
            if (not self._is_launched_game_running() and
                    self._game_exit_confirmed()):
                _log("DE focus returned after game process exited")
                self._finish_game_session()
                return False
        if (self._active_game_appid and not self._user_requested_de_foreground
                and not self.control_center_open):
            _log("Ignoring incidental DE focus during game session")
            self._pause_music()
            if self._focus_restore_timer is not None:
                try:
                    GLib.source_remove(self._focus_restore_timer)
                except Exception:
                    pass
                self._focus_restore_timer = None
            # Keep the launch cover in place through the handoff. Once
            # the game is visible, lower the DE without presenting it again.
            if (self._launch_cover is None and
                    self._is_launched_game_running()):
                self._set_shell_layer("bottom")
                self.set_keep_above(False)
                if not self._shell_layer_shell:
                    self.iconify()
            return False
        if self._app_owns_screen():
            return False
        if not self._active_game_appid:
            self._resume_music()
        # Wait for focus to settle: games can briefly bounce focus through the
        # DE while opening. Raise the shell only if it still owns focus.
        if self._focus_restore_timer is not None:
            try:
                GLib.source_remove(self._focus_restore_timer)
            except Exception:
                pass
        self._focus_restore_timer = GLib.timeout_add_seconds(
            3, self._restore_de_layer_if_active)
        self._focus_out_time = None
        return False

    def _restore_de_layer_if_active(self):
        """Put the DE above Steam after focus has returned and settled."""
        self._focus_restore_timer = None
        if self._app_owns_screen():
            _log("Skipped DE restore; an opened app/game is in front")
            return False
        if self._user_requested_de_foreground and self._active_game_appid:
            game_running = self._is_launched_game_running()
            if game_running or self._game_session_active:
                self._set_controller_owner("de")
                self._set_shell_layer("overlay")
                self.set_keep_above(True)
                if self._home_foreground_timer is None:
                    self._schedule_home_foreground()
                return False
            # The launch never reached a game window, so stop treating a stale
            # app id as a background game that needs foreground enforcement.
            self._active_game_appid = None
            self._active_game_name = ""
        if (self._active_game_appid and
                not self._user_requested_de_foreground):
            _log("Skipped DE foreground restore; game session has not been returned")
            return False
        if self.is_active():
            if (self._active_game_appid and not self._user_requested_de_foreground
                    and self._is_launched_game_running()):
                _log("Focus returned temporarily while the launched game is still running")
                if not self.control_center_open:
                    self.set_keep_above(False)
                    if not self._shell_layer_shell:
                        self.iconify()
                return False
            self._active_game_appid = None
            self._active_game_name = ""
            self._set_controller_owner("de")
            if self._gamepad_passthrough_active:
                self._regrab_gamepad()
            self.set_keep_above(True)
            # "top" switches the layer surface to on-demand keyboard mode, which
            # in labwc drops keyboard focus a few seconds after an app closes.
            # Keep the exclusive overlay layer that the app-exit path set up.
            self._set_shell_layer("top" if self.control_center_open else "overlay")
            _log("DE layer restored after focus settled")
        return False


class StartupAnimation(Gtk.DrawingArea):
    """Full-screen cinematic startup animation drawn with Cairo.

    Everything static (background and lettering) is rendered once into cached
    surfaces, so each frame only blits those and draws the moving particles.
    Time comes from the GTK frame clock, which the compositor paces to the
    display, so motion stays even at any refresh rate (60, 120, 144 Hz, VRR).
    The animation reports its own completion instead of relying on a separate
    wall-clock timer that could drift from what is on screen.
    """

    DURATION = 6.0        # total length of the intro, in animation seconds
    WAVE_END = 1.0        # incoming wave finishes; the dust starts to spread
    SPREAD_TIME = 3.8     # how long the dust takes to spread over the screen
    TEXT_START = 1.0
    TEXT_FINISH = 5.0
    PARTICLE_COUNT = 140
    GLOW_MIN_SIZE = 1.8   # particles at least this big get a soft glow

    def __init__(self, width=0, height=0, on_finished=None):
        super().__init__()
        self._on_finished = on_finished
        self._clock = _FrameTimer()
        self._t = 0.0
        self._finished = False
        self._cache_size = None
        self._background = None
        self._text_layer = None
        self._text_geometry = None
        self._text_edge = None   # x of the lettering's reveal edge
        self._frame = []         # this frame's visible particles
        self._gc_paused = False
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.connect("draw", self._on_draw)
        self.connect("size-allocate", self._on_size_allocate)
        self._particles = self._create_particles()
        self._glow_surfaces = {}
        if HAVE_CAIRO:
            # Pre-render glow sprites and the static layers so no frame has
            # to build them mid-animation.
            for key in {p['glow_key'] for p in self._particles}:
                self._glow_surface(*key)
            if width > 0 and height > 0:
                self._build_cache(width, height)
        # A garbage-collection pass is a classic source of one dropped frame.
        # Collect now and hold collection off until the intro ends.
        gc.collect()
        gc.disable()
        self._gc_paused = True
        self._anim_id = self.add_tick_callback(self._on_animate)

    def stop_animation(self):
        """Stop the frame callback and release the intro's cached surfaces."""
        if self._anim_id is not None:
            try:
                self.remove_tick_callback(self._anim_id)
            except Exception:
                pass
            self._anim_id = None
        if self._gc_paused:
            self._gc_paused = False
            gc.enable()
        self._background = None
        self._text_layer = None
        self._cache_size = None
        self._frame = []

    def _create_particles(self):
        import random
        particles = []
        for _ in range(self.PARTICLE_COUNT):
            if random.random() < 0.66:
                final_x = min(1.0, max(0.0, random.gauss(0.39, 0.22)))
                final_y = min(1.0, max(0.0, random.gauss(0.49, 0.25)))
            else:
                final_x = random.random()
                final_y = random.random()
            size = (random.uniform(2.4, 4.4) if random.random() < 0.08
                    else random.uniform(0.3, 2.2))
            gold = random.random() < 0.18
            # Reuse a small set of pre-rendered glow sprites instead of
            # constructing a Cairo radial-gradient pattern for every mote on
            # every frame.
            glow_radius = max(4, int(round(size * 3.2 / 2.0)) * 2)
            particles.append({
                'x': final_x,
                'y': final_y,
                'wave_x': random.random(),
                'wave_y_offset': random.gauss(0.0, 0.018),
                'drift_x': random.uniform(-0.025, 0.025),
                'drift_y': random.uniform(-0.025, 0.025),
                'size': size,
                'base_alpha': (random.uniform(0.66, 0.96)
                               if random.random() < 0.12
                               else random.uniform(0.06, 0.64)),
                'gold': gold,
                'color': (1.0, 0.73, 0.54) if gold else (0.93, 0.95, 1.0),
                'glow_key': (glow_radius, gold),
                'twinkle': random.uniform(0.0, 2 * math.pi),
                'rect': None,   # last invalidated pixel rect
            })
        return particles

    def _glow_surface(self, radius, gold):
        key = (radius, gold)
        surface = self._glow_surfaces.get(key)
        if surface is not None:
            return surface
        size = radius * 2 + 2
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        glow_cr = cairo.Context(surface)
        center = size / 2.0
        color = (1.0, 0.73, 0.54) if gold else (0.93, 0.95, 1.0)
        gradient = cairo.RadialGradient(center, center, 0.0,
                                        center, center, radius)
        gradient.add_color_stop_rgba(0.0, *color, 1.0)
        gradient.add_color_stop_rgba(1.0, *color, 0.0)
        glow_cr.set_source(gradient)
        glow_cr.paint()
        surface.flush()
        self._glow_surfaces[key] = surface
        return surface

    # ---- Cached static layers ----

    def _on_size_allocate(self, widget, allocation):
        # Runs before the first draw, so a size that differs from the
        # prewarmed one is rebuilt here instead of stalling a frame.
        if HAVE_CAIRO and self._anim_id is not None:
            self._build_cache(allocation.width, allocation.height)

    def _build_cache(self, w, h):
        w, h = int(w), int(h)
        if w <= 1 or h <= 1 or (w, h) == self._cache_size:
            return
        # Opaque copy of the gradient, so each frame can blit it with
        # OPERATOR_SOURCE (no read-modify-write of the destination).
        background = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
        _paint_settings_gradient(cairo.Context(background), w, h)
        background.flush()
        self._background = background
        self._build_text_layer(w, h)
        self._cache_size = (w, h)

    def _build_text_layer(self, w, h):
        """Render the 'Welcome' lettering (halo + gradient fill) once."""
        text = "Welcome"
        font_size = h * 0.055
        font_options = cairo.FontOptions()
        font_options.set_antialias(cairo.ANTIALIAS_BEST)
        font_options.set_hint_style(cairo.HINT_STYLE_FULL)
        font_options.set_hint_metrics(cairo.HINT_METRICS_ON)

        scratch = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        scratch.set_font_options(font_options)
        scratch.select_font_face("SF Compact Display", cairo.FONT_SLANT_NORMAL,
                                 cairo.FONT_WEIGHT_BOLD)
        scratch.set_font_size(font_size)
        ascent, descent, _height, _max_x, _max_y = scratch.font_extents()
        advance = scratch.text_extents(text)[4]
        left = (w - advance) / 2.0
        baseline = (h - ascent - descent) / 2.0 + ascent
        scratch.move_to(left, baseline)
        scratch.text_path(text)
        path = scratch.copy_path()

        # The cached layer covers only the horizontal band the text occupies.
        pad = max(8, int(h * 0.012))
        band_top = max(0, int(baseline - ascent) - pad)
        band_bottom = min(h, int(math.ceil(baseline + descent)) + pad)
        band_h = max(1, band_bottom - band_top)

        layer = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, band_h)
        lcr = cairo.Context(layer)
        lcr.translate(0, -band_top)

        # A faint two-pass outline creates a soft halo, while the gradient
        # fill keeps the letter edges crisp.
        lcr.append_path(path)
        lcr.set_source_rgba(1.0, 0.84, 0.70, 0.035)
        lcr.set_line_width(max(5.0, h * 0.004))
        lcr.stroke()
        lcr.append_path(path)
        lcr.set_source_rgba(0.93, 0.92, 0.88, 0.055)
        lcr.set_line_width(max(2.0, h * 0.0018))
        lcr.stroke()

        gradient = cairo.LinearGradient(0, 0, w, 0)
        gradient.add_color_stop_rgba(0.0, 0.99, 0.87, 0.77, 1.0)
        gradient.add_color_stop_rgba(0.48, 0.91, 0.91, 0.91, 1.0)
        gradient.add_color_stop_rgba(1.0, 0.73, 0.82, 0.96, 1.0)
        lcr.append_path(path)
        lcr.clip()
        lcr.set_source(gradient)
        lcr.paint()
        layer.flush()

        self._text_layer = layer
        # x of the reveal start, full reveal span, band top, band height
        self._text_geometry = (left - pad, advance + 2 * pad, band_top, band_h)

    # ---- Animation ----

    def _on_animate(self, widget, frame_clock, user_data=None):
        # The frame clock fires once per display frame at whatever rate the
        # display runs, and its timestamp is the frame's own, so motion
        # advances evenly regardless of how long drawing took.
        self._t = self._clock.advance(frame_clock)
        self._step(self._t)
        if self._t >= self.DURATION and not self._finished:
            self._finished = True
            self._anim_id = None
            GLib.idle_add(self._notify_finished)
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _notify_finished(self):
        if self._on_finished is not None:
            self._on_finished()
        else:
            self.stop_animation()
        return False

    def _invalidate_particle(self, p, rect):
        """Mark only the pixels this particle left and entered as dirty."""
        old = p['rect']
        p['rect'] = rect
        if old is None and rect is None:
            return
        if old is None:
            self.queue_draw_area(*rect)
        elif rect is None:
            self.queue_draw_area(*old)
        else:
            ox, oy, ow, oh = old
            nx, ny, nw, nh = rect
            ux, uy = min(ox, nx), min(oy, ny)
            uw = max(ox + ow, nx + nw) - ux
            uh = max(oy + oh, ny + nh) - uy
            if uw * uh <= 4 * max(ow * oh, nw * nh):
                self.queue_draw_area(ux, uy, uw, uh)
            else:  # big jump: two small rects beat one huge one
                self.queue_draw_area(*old)
                self.queue_draw_area(*rect)

    def _step(self, t):
        """Work out this frame's scene and invalidate only what changed.

        Redrawing the whole 2880x1800 surface every frame is what made the
        intro stutter; the background never changes and the particles and
        lettering touch a tiny fraction of it. GTK clips the draw handler to
        the invalidated region, so only those pixels are repainted and
        handed to the compositor.
        """
        w = self.get_allocated_width()
        h = self.get_allocated_height()
        if w <= 1 or h <= 1:
            return

        # Lettering: invalidate just the strip revealed since the last frame.
        if t >= self.TEXT_START and self._text_geometry is not None:
            progress = min(1.0, max(
                0.0, (t - self.TEXT_START) / (self.TEXT_FINISH - self.TEXT_START)))
            progress = 0.5 - 0.5 * math.cos(math.pi * progress)
            x0, span, y0, band_h = self._text_geometry
            edge = x0 + span * progress
            prev = self._text_edge if self._text_edge is not None else x0
            if edge != prev:
                ix = int(math.floor(min(prev, edge))) - 2
                iw = int(math.ceil(abs(edge - prev))) + 5
                self.queue_draw_area(ix, y0, iw, band_h)
            self._text_edge = edge

        # Particles. The wave travels first; the dust then spreads across the
        # screen, with subtle individual drift continuing to the last frame.
        disperse = min(1.0, max(0.0, (t - self.WAVE_END) / self.SPREAD_TIME))
        disperse = disperse * disperse * (3 - 2 * disperse)
        settle = 1.0 - disperse
        drift = 1.0 - math.exp(-t * 0.35)
        two_pi = 2 * math.pi
        floor = math.floor
        frame = []

        for p in self._particles:
            wx = p['wave_x']
            appeared = min(1.0, max(0.0, (t - wx * 0.82) / 0.16))
            alpha = 0.0
            if appeared > 0.0:
                phase = p['twinkle']
                twinkle = 0.58 + 0.42 * math.sin(t * 3.0 + phase)
                alpha = p['base_alpha'] * appeared * twinkle
            if alpha <= 0.004:
                self._invalidate_particle(p, None)
                continue

            wave_y = (0.70 - 0.24 * wx +
                      0.075 * math.sin(wx * two_pi - t * 0.65) +
                      p['wave_y_offset'])
            px = w * (wx * settle + p['x'] * disperse)
            py = h * (wave_y * settle + p['y'] * disperse)
            px += w * (p['drift_x'] * drift + 0.006 * math.sin(t * 0.72 + phase))
            py += h * (p['drift_y'] * drift +
                       0.0045 * math.sin(t * 0.55 + phase * 1.37))

            glow = p['size'] >= self.GLOW_MIN_SIZE
            ext = (p['glow_key'][0] if glow else p['size']) + 2.0
            side = int(2 * ext) + 3
            self._invalidate_particle(
                p, (int(floor(px - ext)), int(floor(py - ext)), side, side))

            r, g, b = p['color']
            sprite = self._glow_surfaces[p['glow_key']] if glow else None
            frame.append((px, py, p['size'], ext,
                          alpha if p['gold'] else alpha * 0.88,
                          r, g, b, sprite, alpha * 0.22))
        self._frame = frame

    def _on_draw(self, widget, cr):
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        if w <= 0 or h <= 0 or not HAVE_CAIRO:
            return False
        if self._cache_size != (w, h) and self._anim_id is not None:
            self._build_cache(w, h)  # fallback; normally built before frame 1

        # GTK has already clipped cr to the invalidated region; the extents
        # let us skip anything entirely outside it.
        cx1, cy1, cx2, cy2 = cr.clip_extents()

        if self._background is not None:
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_surface(self._background, 0, 0)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
        else:
            _paint_settings_gradient(cr, w, h)

        if self._text_layer is not None and self._text_edge is not None:
            x0, span, y0, band_h = self._text_geometry
            if cy2 > y0 and cy1 < y0 + band_h and cx1 < self._text_edge:
                cr.save()
                cr.rectangle(x0, y0, self._text_edge - x0, band_h)
                cr.clip()
                cr.set_source_surface(self._text_layer, 0, y0)
                cr.paint()
                cr.restore()

        two_pi = 2 * math.pi
        for (px, py, size, ext, fill_alpha,
             r, g, b, sprite, glow_alpha) in self._frame:
            if (px + ext < cx1 or px - ext > cx2 or
                    py + ext < cy1 or py - ext > cy2):
                continue
            if sprite is not None:
                center = sprite.get_width() / 2.0
                cr.set_source_surface(sprite, px - center, py - center)
                cr.paint_with_alpha(glow_alpha)
            cr.set_source_rgba(r, g, b, fill_alpha)
            cr.arc(px, py, size, 0, two_pi)
            cr.fill()

        return False


def main():
    _log(f"=== Console DE shell starting (scale={_scale}x) ===")
    _log(f"Session started at {time.strftime('%Y-%m-%d %H:%M:%S')}")

    app = Gtk.Application(
        application_id="com.console.de",
        flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
    current_window = {"window": None}
    pending_control_center = {"value": False}

    def on_activate(a):
        if current_window["window"] is not None:
            if pending_control_center["value"]:
                pending_control_center["value"] = False
                GLib.idle_add(
                    current_window["window"]._toggle_control_center)
                return
            current_window["window"]._bring_de_home()
            return
        win = ShellWindow(a)
        current_window["window"] = win
        win.present()
        if pending_control_center["value"]:
            pending_control_center["value"] = False
            GLib.idle_add(win._toggle_control_center)
        # Log actual GTK scale
        screen = win.get_screen()
        scale = screen.get_monitor_scale(0) if hasattr(screen, 'get_monitor_scale') else 'N/A'
        win_scale = win.get_scale_factor() if hasattr(win, 'get_scale_factor') else 'N/A'
        _log(f"Window scale_factor={win_scale}, monitor_scale={scale}, "
             f"GDK_SCALE={os.environ.get('GDK_SCALE')}")
        _log("Window presented")
        libs = _steam_library_paths()
        _log(f"Steam libraries: {libs}")

    def on_command_line(a, command_line):
        args = command_line.get_arguments()
        if "--switcher" in args or "--switcher-prev" in args:
            open_switcher(-1 if "--switcher-prev" in args else 1)
        elif "--control-center" in args:
            _log("Control Center requested through shell command line")
            window = current_window["window"]
            if window is not None:
                GLib.idle_add(window._toggle_control_center)
            else:
                pending_control_center["value"] = True
                a.activate()
        else:
            a.activate()
        return 0

    def open_switcher(step):
        window = current_window["window"]
        if window is not None:
            GLib.idle_add(window._switcher_trigger, step, True)

    for action_name, action_step in (("switcher-next", 1), ("switcher-prev", -1)):
        action = Gio.SimpleAction.new(action_name, None)
        action.connect("activate",
                       lambda _a, _p, step=action_step: open_switcher(step))
        app.add_action(action)

    app.connect("activate", on_activate)
    app.connect("command-line", on_command_line)
    return app.run(sys.argv)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        _log(f"FATAL: {e}")
        import traceback
        _log(traceback.format_exc())
        traceback.print_exc()
        sys.exit(1)
