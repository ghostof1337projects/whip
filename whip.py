"""whip.py - a physics whip you can crack anywhere on screen.

Port of VibeWhip/badclaude's overlay, rewritten as a real layered window:
per-pixel alpha via UpdateLayeredWindow + PIL rendering, WS_EX_TRANSPARENT so
it never blocks clicks, global mouse/keyboard hooks via pynput.

Left-click anywhere -> whip spawns at cursor; move mouse to swing; tip cracks
when fast (sound + combo + explosion text). Click again -> drop the whip.
Q or Esc quits.

Needs: numpy, Pillow, pywin32, pynput.
"""

import ctypes
import glob
import io
import math
import os
import queue
import random
import sys
import time
import wave
from ctypes import wintypes

import aggdraw
import numpy as np
import winsound
import win32con
import win32gui
import win32ui
from PIL import Image, ImageDraw, ImageFont
from pynput import keyboard, mouse

# ------------------------------------------------------- physics settings ---

P = {
    "segments": 28,
    "segmentLength": 25.0,
    "taper": 0.6,
    "gravity": 1.2,
    "dropGravity": 0.95,
    "damping": 0.96,
    "constraintIters": 20,
    "maxStretchRatio": 1.2,
    "baseTargetAngle": -1.12,
    "handleAimByMouseX": 0.4,
    "handleAimByMouseY": 0.2,
    "handleAimClamp": 2.0,
    "handleSpring": 0.7,
    "handleAngularDamping": 0.078,
    "basePoseSegments": 2,
    "basePoseStiffStart": 0.9,
    "basePoseStiffEnd": 0.8,
    "handleMaxBendDeg": 16.0,
    "tipMaxBendDeg": 130.0,
    "bendRigidityStart": 0.8,
    "bendRigidityEnd": 0.12,
    "wallBounce": 0.42,
    "wallFriction": 0.86,
    "crackSpeed": 340.0,
    "crackCooldown": 0.2,
    "firstCrackGrace": 0.35,
    "arcWidth": 260.0,
    "arcHeight": 185.0,
}

FRAME_MS = 16
COMBO_WINDOW = 0.3
PHYS_DT = 1.0 / 60.0          # physics always steps at 60Hz


class DEVMODE(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmOrientation", ctypes.c_short), ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short), ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short), ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short), ("dmPrintQuality", ctypes.c_short),
        ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD),
    ]


def get_refresh_rate() -> float:
    """Primary monitor refresh rate in Hz (falls back to 60)."""
    try:
        u32.EnumDisplaySettingsW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        u32.EnumDisplaySettingsW.restype = wintypes.BOOL
        dm = DEVMODE()
        dm.dmSize = ctypes.sizeof(DEVMODE)
        if u32.EnumDisplaySettingsW(None, -1, ctypes.byref(dm)):
            hz = dm.dmDisplayFrequency
            if 30 <= hz <= 500:
                return float(hz)
    except Exception:
        pass
    return 60.0


# ------------------------------------------------------------------ sound ---

def _make_crack(seed: int, sr: int = 44100) -> bytes:
    """Synthesize a whip-crack: sharp noise transient + pops + low thump."""
    rng = np.random.default_rng(seed)
    dur = 0.22
    n = int(sr * dur)
    t = np.linspace(0.0, dur, n, endpoint=False)

    noise = np.diff(rng.standard_normal(n), prepend=0.0)
    env = np.exp(-t / rng.uniform(0.018, 0.03))
    snap = noise * env * rng.uniform(0.7, 1.0)

    pops = np.zeros(n)
    for _ in range(rng.integers(2, 4)):
        i = int(rng.uniform(0.0, 0.25) * n)
        length = int(sr * rng.uniform(0.004, 0.012))
        seg = np.hanning(length) * rng.uniform(0.8, 1.4)
        end = min(i + length, n)
        pops[i:end] += seg[: end - i]

    body_freq = rng.uniform(75, 130)
    body = np.sin(2 * np.pi * body_freq * t) * np.exp(-t / 0.06) * 0.45
    sub = np.sin(2 * np.pi * body_freq * 0.5 * t) * np.exp(-t / 0.09) * 0.25

    mix = np.tanh((snap * 1.6 + pops * 1.2 + body + sub) * 1.4)
    pcm = (mix * 32767).astype("<i2")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def build_sound_bank(count: int = 6) -> list:
    return [_make_crack(1000 + i) for i in range(count)]


_sounds = None


def init_audio() -> None:
    """Load real whip sounds from ./whip_sounds + a few synthesized extras."""
    global _sounds
    paths = []
    try:
        sdir = os.path.join(_res_dir(), "whip_sounds")
        for ext in ("*.mp3", "*.wav", "*.ogg"):
            paths += sorted(glob.glob(os.path.join(sdir, ext)))
    except Exception:
        pass
    try:
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            import pygame
            pygame.mixer.init(44100, -16, 1)
        loaded = []
        for p in paths:
            try:
                loaded.append(pygame.mixer.Sound(p))
            except Exception:
                pass
        synth = [pygame.mixer.Sound(io.BytesIO(b))
                 for b in build_sound_bank(3)]
        _sounds = loaded + synth or None
    except Exception:
        _sounds = None


def play_crack(bank: list = None) -> None:
    if _sounds:
        random.choice(_sounds).play()
    else:
        # winsound can't do SND_MEMORY|SND_ASYNC; sync is the fallback
        winsound.PlaySound(random.choice(build_sound_bank()),
                           winsound.SND_MEMORY)


# ------------------------------------------------------------- math helpers --

def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def lerp(a, b, t):
    return a + (b - a) * t


def wrap_pi(a):
    while a > math.pi:
        a -= math.pi * 2
    while a < -math.pi:
        a += math.pi * 2
    return a


def seg_len(i, n):
    t = i / (n - 1)
    return P["segmentLength"] * (1 - t * (1 - P["taper"]))


def whip_color(t):
    # dark wrapped handle -> braided brown -> tan tip
    if t < 0.12:
        return (46, 42, 48)
    k = (t - 0.12) / 0.88
    return (int(lerp(110, 184, k)),
            int(lerp(60, 136, k)),
            int(lerp(32, 90, k)))


def whip_width(t):
    t = clamp(t, 0.0, 1.0)
    return 10.5 * (1 - t) ** 0.8 + 2.2


def _res_dir() -> str:
    """Resource dir: bundle dir when frozen, script dir otherwise."""
    return getattr(sys, "_MEIPASS",
                   os.path.dirname(os.path.abspath(__file__)))


_whip_tex_cache = None


def whip_texture():
    """Load whip_tex.png once -> premultiplied float32 (H, L, 4)."""
    global _whip_tex_cache
    if _whip_tex_cache is None:
        path = os.path.join(_res_dir(), "whip_tex.png")
        try:
            pim = Image.open(path).convert("RGBA")
            # whip is ~12px wide on screen; 128 rows across = heavy
            # minification shimmer. 32 rows is ~2x screen res - plenty.
            if pim.size[1] > 32:
                pim = pim.resize((pim.size[0], 32), Image.LANCZOS)
            a = np.asarray(pim, dtype=np.float32)
            # premultiply: UpdateLayeredWindow expects premultiplied alpha,
            # otherwise soft texture edges show a bright/white fringe
            a[:, :, :3] *= a[:, :, 3:4] / 255.0
            _whip_tex_cache = a
        except Exception:
            _whip_tex_cache = False
    return None if _whip_tex_cache is False else _whip_tex_cache


# ------------------------------------------------------------- whip physics --

class Whip:
    """Verlet rope: pts are [x, y, px, py]."""

    def __init__(self, mx, my):
        self.pts = []
        for i in range(P["segments"]):
            t = i / (P["segments"] - 1)
            x = mx + t * P["arcWidth"]
            y = my - math.sin(t * math.pi * 0.75) * P["arcHeight"]
            self.pts.append([x, y, x, y])
        self.dropping = False
        self.spawn_time = time.monotonic()
        self.drop_time = 0.0
        self.last_crack = 0.0
        self.handle_angle = P["baseTargetAngle"]
        self.handle_ang_vel = 0.0
        self.prev_xy = None          # (x, y) snapshot for render interpolation

    def update_handle_aim(self, mx, my, pmx, pmy):
        mvx = mx - pmx
        mvy = my - pmy
        delta = clamp(mvx * P["handleAimByMouseX"] + mvy * P["handleAimByMouseY"],
                      -P["handleAimClamp"], P["handleAimClamp"])
        target = P["baseTargetAngle"] + delta
        err = wrap_pi(target - self.handle_angle)
        self.handle_ang_vel += err * P["handleSpring"]
        self.handle_ang_vel *= P["handleAngularDamping"]
        self.handle_angle = wrap_pi(self.handle_angle + self.handle_ang_vel)

    def integrate(self, mx, my, w, h):
        self.prev_xy = [(p[0], p[1]) for p in self.pts]
        g = P["dropGravity"] if self.dropping else P["gravity"]
        start = 0 if self.dropping else 1
        for i in range(start, len(self.pts)):
            p = self.pts[i]
            vx = (p[0] - p[2]) * P["damping"]
            vy = (p[1] - p[3]) * P["damping"]
            p[2], p[3] = p[0], p[1]
            p[0] += vx
            p[1] += vy + g
        if not self.dropping:
            p = self.pts[0]
            p[0], p[1], p[2], p[3] = mx, my, mx, my
        self.cap_stretch()
        self.wall_collide(w, h)
        self.apply_base_pose()
        for _ in range(P["constraintIters"]):
            for i in range(len(self.pts) - 1):
                a, b = self.pts[i], self.pts[i + 1]
                dx, dy = b[0] - a[0], b[1] - a[1]
                dist = math.hypot(dx, dy) or 0.0001
                diff = (dist - seg_len(i, len(self.pts))) / dist * 0.5
                ox, oy = dx * diff, dy * diff
                if i == 0 and not self.dropping:
                    b[0] -= ox * 2
                    b[1] -= oy * 2
                else:
                    a[0] += ox; a[1] += oy
                    b[0] -= ox; b[1] -= oy
            self.apply_bend_limits()
            if not self.dropping:
                self.apply_base_pose()
            self.cap_stretch()
            self.wall_collide(w, h)

    def apply_base_pose(self):
        if self.dropping:
            return
        dx, dy = math.cos(self.handle_angle), math.sin(self.handle_angle)
        guided = min(P["basePoseSegments"], len(self.pts) - 1)
        for i in range(1, guided + 1):
            t = (i - 1) / max(guided - 1, 1)
            stiff = lerp(P["basePoseStiffStart"], P["basePoseStiffEnd"], t)
            prev = self.pts[i - 1]
            p = self.pts[i]
            target_len = seg_len(i - 1, len(self.pts))
            tx = prev[0] + dx * target_len
            ty = prev[1] + dy * target_len
            p[0] = lerp(p[0], tx, stiff)
            p[1] = lerp(p[1], ty, stiff)

    def apply_bend_limits(self):
        pts = self.pts
        if len(pts) < 3:
            return
        for i in range(1, len(pts) - 1):
            a, b, c = pts[i - 1], pts[i], pts[i + 1]
            v1x, v1y = a[0] - b[0], a[1] - b[1]
            v2x, v2y = c[0] - b[0], c[1] - b[1]
            l1 = math.hypot(v1x, v1y) or 0.0001
            l2 = math.hypot(v2x, v2y) or 0.0001
            n1x, n1y = v1x / l1, v1y / l1
            n2x, n2y = v2x / l2, v2y / l2
            dot = clamp(n1x * n2x + n1y * n2y, -1, 1)
            angle = math.acos(dot)
            t = i / (len(pts) - 2)
            max_bend = lerp(P["handleMaxBendDeg"], P["tipMaxBendDeg"], t) * math.pi / 180
            bend = math.pi - angle
            if bend <= max_bend:
                continue
            cross = n1x * n2y - n1y * n2x
            sign = 1 if cross >= 0 else -1
            target_angle = math.pi - max_bend
            target_a = math.atan2(n1y, n1x) + sign * target_angle
            tx = b[0] + math.cos(target_a) * l2
            ty = b[1] + math.sin(target_a) * l2
            rigidity = lerp(P["bendRigidityStart"], P["bendRigidityEnd"], t)
            c[0] = lerp(c[0], tx, rigidity)
            c[1] = lerp(c[1], ty, rigidity)

    def cap_stretch(self):
        pts = self.pts
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            dx, dy = b[0] - a[0], b[1] - a[1]
            dist = math.hypot(dx, dy) or 0.0001
            max_len = seg_len(i, len(pts)) * P["maxStretchRatio"]
            if dist <= max_len:
                continue
            k = max_len / dist
            b[0] = a[0] + dx * k
            b[1] = a[1] + dy * k

    def wall_collide(self, w, h):
        if self.dropping:
            return
        for p in self.pts[1:]:
            vx, vy = p[0] - p[2], p[1] - p[3]
            hit = False
            if p[0] < 0:
                p[0] = 0
                if vx < 0: vx = -vx * P["wallBounce"]
                vy *= P["wallFriction"]; hit = True
            elif p[0] > w:
                p[0] = w
                if vx > 0: vx = -vx * P["wallBounce"]
                vy *= P["wallFriction"]; hit = True
            if p[1] < 0:
                p[1] = 0
                if vy < 0: vy = -vy * P["wallBounce"]
                vx *= P["wallFriction"]; hit = True
            elif p[1] > h:
                p[1] = h
                if vy > 0: vy = -vy * P["wallBounce"]
                vx *= P["wallFriction"]; hit = True
            if hit:
                p[2] = p[0] - vx
                p[3] = p[1] - vy

    def tip_speed(self):
        t = self.pts[-1]
        return math.hypot(t[0] - t[2], t[1] - t[3])

    def gone(self, w, h):
        if self.dropping:
            if time.monotonic() - self.drop_time > 3.0:
                return True
            return all(p[1] > h + 60 for p in self.pts)
        return False

    # -- catmull-rom sampling for smooth render ---------------------------

    def _catmull(self, i, pts=None):
        pts = pts if pts is not None else self.pts
        n = len(pts)
        if i < 0:
            if n >= 2:
                return (2 * pts[0][0] - pts[1][0], 2 * pts[0][1] - pts[1][1])
            return (pts[0][0], pts[0][1])
        if i >= n:
            if n >= 2:
                a, b = pts[n - 2], pts[n - 1]
                return (2 * b[0] - a[0], 2 * b[1] - a[1])
            return (pts[n - 1][0], pts[n - 1][1])
        return (pts[i][0], pts[i][1])

    def smooth_points(self, subs=3, alpha=1.0):
        """Return list of (x, y, seg_index) sampled along the whip."""
        pts = self.pts
        if alpha < 1.0 and self.prev_xy is not None \
                and len(self.prev_xy) == len(pts):
            pts = [[lerp(px, p[0], alpha), lerp(py, p[1], alpha),
                    p[2], p[3]]
                   for (px, py), p in zip(self.prev_xy, pts)]
        n = len(pts)
        out = []
        for i in range(n - 1):
            p0 = self._catmull(i - 1, pts)
            p1 = (pts[i][0], pts[i][1])
            p2 = (pts[i + 1][0], pts[i + 1][1])
            p3 = self._catmull(i + 2, pts)
            cp1x = p1[0] + (p2[0] - p0[0]) / 6
            cp1y = p1[1] + (p2[1] - p0[1]) / 6
            cp2x = p2[0] - (p3[0] - p1[0]) / 6
            cp2y = p2[1] - (p3[1] - p1[1]) / 6
            for s in range(subs):
                t = s / subs
                mt = 1 - t
                x = (mt**3 * p1[0] + 3 * mt * mt * t * cp1x
                     + 3 * mt * t * t * cp2x + t**3 * p2[0])
                y = (mt**3 * p1[1] + 3 * mt * mt * t * cp1y
                     + 3 * mt * t * t * cp2y + t**3 * p2[1])
                out.append((x, y, i + t))
        out.append((pts[-1][0], pts[-1][1], n - 1))
        return out


# ------------------------------------------------------- layered window -----

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte),
    ]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32

# 64-bit-safe prototypes (default ctypes truncates handles to 32-bit)
u32.GetDC.restype = wintypes.HDC
u32.GetDC.argtypes = [wintypes.HWND]
u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
g32.CreateCompatibleDC.restype = wintypes.HDC
g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
g32.CreateDIBSection.restype = wintypes.HBITMAP
g32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
g32.SelectObject.restype = wintypes.HGDIOBJ
g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
g32.DeleteDC.argtypes = [wintypes.HDC]
u32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.c_void_p, ctypes.POINTER(SIZE),
    wintypes.HDC, ctypes.POINTER(POINT), wintypes.DWORD,
    ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD]
u32.UpdateLayeredWindow.restype = wintypes.BOOL


def _font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


class WhipOverlay:
    """Per-pixel-alpha layered window (click-through, topmost) that follows
    the whip instead of covering the whole screen — keeps uploads small."""

    MAX_W = 1200
    MAX_H = 760
    MARGIN = 60

    def __init__(self):
        # virtual screen covers all monitors, origin may be negative
        self.x = u32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        self.y = u32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
        self.w = u32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
        self.h = u32.GetSystemMetrics(79)   # SM_CYVIRTUALSCREEN

        exstyle = (win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT |
                   win32con.WS_EX_TOPMOST | win32con.WS_EX_TOOLWINDOW |
                   win32con.WS_EX_NOACTIVATE)
        self.win_x, self.win_y = self.x, self.y
        self.ox = self.oy = 0.0             # virtual-local -> bitmap offset
        self.hwnd = win32gui.CreateWindowEx(
            exstyle, "STATIC", "whip", win32con.WS_POPUP | win32con.WS_VISIBLE,
            self.win_x, self.win_y, self.MAX_W, self.MAX_H, 0, 0, 0, None)

        self.screen_dc = u32.GetDC(0)
        self.mem_dc = g32.CreateCompatibleDC(self.screen_dc)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.MAX_W
        bmi.bmiHeader.biHeight = -self.MAX_H    # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = win32con.BI_RGB
        self.bits = ctypes.c_void_p()
        self.bmp = g32.CreateDIBSection(
            self.mem_dc, ctypes.byref(bmi), win32con.DIB_RGB_COLORS,
            ctypes.byref(self.bits), None, 0)
        g32.SelectObject(self.mem_dc, self.bmp)

        self.blend = BLENDFUNCTION()
        self.blend.BlendOp = win32con.AC_SRC_OVER
        self.blend.BlendFlags = 0
        self.blend.SourceConstantAlpha = 255
        self.blend.AlphaFormat = win32con.AC_SRC_ALPHA

        # fonts (cached by path+size)
        self._fonts = {}
        self.font_impact = r"C:\Windows\Fonts\impact.ttf"
        self.font_combo_path = r"C:\Windows\Fonts\segoeuib.ttf"

        self.whip = None
        self.mx = self.w / 2.0
        self.my = self.h / 2.0
        self.pmx = self.mx
        self.pmy = self.my
        self.clicks = queue.Queue()
        self.bank = build_sound_bank()
        self.combo = 0
        self.last_combo = 0.0
        self.combo_job_at = 0.0
        self.combo_text = None       # (text, x, y, size)
        self.particles = []          # dicts: kind,ch,x,y,vx,vy,life,dur,size
        self.running = True
        self._was_dirty = False
        self.interp_alpha = 1.0

    # -- input --------------------------------------------------------------

    def start_listeners(self):
        def on_move(x, y):
            self.mx, self.my = float(x), float(y)

        def on_click(x, y, button, pressed):
            if button == mouse.Button.left and pressed:
                self.clicks.put((float(x), float(y)))

        def on_key(key):
            if key == keyboard.Key.esc:
                self.running = False
                return
            try:
                k = key.char.lower()
            except AttributeError:
                k = ""
            if k == "q":
                self.running = False

        self._ml = mouse.Listener(on_move=on_move, on_click=on_click)
        self._kl = keyboard.Listener(on_press=on_key)
        self._ml.daemon = True
        self._kl.daemon = True
        self._ml.start()
        self._kl.start()

    # -- combo / explosion ---------------------------------------------------

    def combo_tick(self, x, y):
        now = time.monotonic()
        self.combo = self.combo + 1 if now - self.last_combo <= COMBO_WINDOW else 1
        self.last_combo = now
        if self.combo >= 2:
            size = min(48 + self.combo * 4, 80)
            self.combo_text = (f"{self.combo}x COMBO!", x, y - 60, size)
        self.combo_job_at = now + 0.8

    def combo_clear_if_due(self):
        if self.combo_text and time.monotonic() > self.combo_job_at:
            self.combo_text = None
            self.combo = 0

    def spawn_explosion(self, text, x, y):
        if len(self.particles) > 400:
            return
        # x,y are absolute screen coords; convert to bitmap coords
        bx, by = x - self.x, y - self.y
        self.particles.append({"kind": "big", "ch": text, "x": bx, "y": by - 40,
                               "vx": 0.0, "vy": -60.0, "life": 0.0, "dur": 1.0,
                               "size": 64, "color": (255, 51, 0, 255)})
        chars = [c for c in text if c != " "]
        for i, ch in enumerate(chars):
            ang = (i / max(len(chars), 1)) * math.pi * 2 + random.uniform(-0.4, 0.4)
            speed = 120 + random.uniform(0, 180)
            self.particles.append({
                "kind": "char", "ch": ch, "x": bx, "y": by,
                "vx": math.cos(ang) * speed, "vy": math.sin(ang) * speed - 80,
                "life": 0.0, "dur": 0.8 + random.uniform(0, 0.4),
                "size": int(28 + random.uniform(0, 20)), "color": (255, 204, 0, 255),
            })

    def update_particles(self, dt):
        alive = []
        for p in self.particles:
            p["life"] += dt
            t = p["life"] / p["dur"]
            if t >= 1.0:
                continue
            if p["kind"] == "big":
                p["y"] += p["vy"] * dt
                p["size"] = max(10, int(64 * (1 - t * 0.7)))
            else:
                p["x"] += p["vx"] * dt
                p["y"] += p["vy"] * dt
                p["vy"] += 200 * dt
                p["size"] = max(8, int(48 * (1 - t)))
            # fade alpha
            a = int(255 * (1 - t * t))
            p["color"] = (p["color"][0], p["color"][1], p["color"][2], a)
            alive.append(p)
        self.particles = alive

    # -- window follows the action -------------------------------------------

    def _content_bbox(self):
        xs, ys = [], []
        if self.whip is not None:
            for p in self.whip.pts:
                xs.append(p[0]); ys.append(p[1])
        for p in self.particles:
            xs.append(p["x"]); ys.append(p["y"])
        if self.combo_text:
            xs.append(self.combo_text[1] - self.x)
            ys.append(self.combo_text[2] - self.y)
        if not xs:
            return None
        return min(xs), min(ys), max(xs), max(ys)

    def _update_window_pos(self):
        bbox = self._content_bbox()
        if bbox is None:
            tx, ty = self.x, self.y
        else:
            x0, y0, x1, y1 = bbox
            # absolute screen coords of the content
            ax0, ay0 = x0 + self.x, y0 + self.y
            ax1, ay1 = x1 + self.x, y1 + self.y
            # deadzone: only chase the content when it nears the window
            # edge, so the whip isn't jittering against int-snapped moves
            m = 140
            need_move = (ax0 < self.win_x + m
                         or ax1 > self.win_x + self.MAX_W - m
                         or ay0 < self.win_y + m
                         or ay1 > self.win_y + self.MAX_H - m)
            if need_move:
                cx = (ax0 + ax1) / 2
                cy = (ay0 + ay1) / 2
                tx = int(cx - self.MAX_W / 2)
                ty = int(cy - self.MAX_H / 2)
                # clamp inside the virtual screen
                if self.w > self.MAX_W:
                    tx = int(clamp(tx, self.x, self.x + self.w - self.MAX_W))
                else:
                    tx = self.x
                if self.h > self.MAX_H:
                    ty = int(clamp(ty, self.y, self.y + self.h - self.MAX_H))
                else:
                    ty = self.y
            else:
                tx, ty = self.win_x, self.win_y
        # don't SetWindowPos here: render() passes the new position to
        # UpdateLayeredWindow so the move and the pixels update atomically
        # (separate calls leave a 1-frame ghost of the old bitmap)
        self.win_x, self.win_y = tx, ty
        self.ox = self.x - self.win_x
        self.oy = self.y - self.win_y

    def is_dirty(self):
        return (self.whip is not None or bool(self.particles)
                or self.combo_text is not None)

    # -- render ---------------------------------------------------------------

    def get_font(self, path, size):
        key = (path, size)
        f = self._fonts.get(key)
        if f is None:
            f = _font(path, size)
            self._fonts[key] = f
        return f

    def render(self):
        ox, oy = self.ox, self.oy
        tex = whip_texture()
        use_tex = tex is not None and self.whip is not None
        if use_tex:
            arr = np.zeros((self.MAX_H, self.MAX_W, 4), dtype=np.uint8)
            self._render_whip_tex(arr, tex)
            img = Image.fromarray(arr)
        else:
            img = Image.new("RGBA", (self.MAX_W, self.MAX_H), (0, 0, 0, 0))

        if self.whip is not None and not use_tex:
            pts = self.whip.smooth_points(subs=3, alpha=self.interp_alpha)
            ad = aggdraw.Draw(img)
            nphys = P["segments"] - 2          # si ranges 0..nphys-1

            # group samples per physics segment -> per-segment polylines
            seg_pts = {}
            for x, y, si in pts:
                seg_pts.setdefault(int(si), []).append((x + ox, y + oy))

            def whip_color(t):
                # dark wrapped handle -> braided brown -> tan tip
                if t < 0.12:
                    return (46, 42, 48)
                k = (t - 0.12) / 0.88
                return (int(lerp(110, 184, k)),
                        int(lerp(60, 136, k)),
                        int(lerp(32, 90, k)))

            def whip_width(t):
                return 10.5 * (1 - t) ** 0.8 + 2.2

            keys = sorted(seg_pts)
            for k in keys:
                poly = list(seg_pts[k])
                if k + 1 in seg_pts:
                    poly.append(seg_pts[k + 1][0])
                if len(poly) < 2:
                    continue
                t = min(k / max(nphys, 1), 1.0)
                col = list(whip_color(t))
                # leather isn't uniform - subtle per-segment tone variation
                jit = ((k * 37) % 13) - 6
                col = [clamp(c + jit, 0, 255) for c in col]
                col = tuple(col) + (255,)
                edge = tuple(int(c * 0.45) for c in col[:3]) + (255,)
                wd = whip_width(t)
                flat = tuple(c for p in poly for c in p)
                # dark edge, leather core
                ad.line(flat, aggdraw.Pen(edge, wd + 3.4))
                ad.line(flat, aggdraw.Pen(col, wd))

                # specular sheen along the crown - sells the round braid
                if 0.12 <= t <= 0.95:
                    hi = []
                    for j, (px, py) in enumerate(poly):
                        j0 = max(j - 1, 0)
                        j1 = min(j + 1, len(poly) - 1)
                        dx = poly[j1][0] - poly[j0][0]
                        dy = poly[j1][1] - poly[j0][1]
                        ln = math.hypot(dx, dy) or 0.0001
                        hi.append((px - dy / ln * wd * 0.28,
                                   py + dx / ln * wd * 0.28))
                    ad.line(tuple(c for p in hi for c in p),
                            aggdraw.Pen((255, 226, 180, 70),
                                        max(wd * 0.34, 0.8)))

            # braid chevrons + handle wrap texture
            for k in keys:
                poly = list(seg_pts[k])
                if k + 1 in seg_pts:
                    poly.append(seg_pts[k + 1][0])
                t = min(k / max(nphys, 1), 1.0)
                wd = whip_width(t)
                is_handle = t < 0.12
                is_braid = 0.15 < t < 0.92
                if not (is_handle or is_braid):
                    continue
                col = ((175, 175, 190, 120) if is_handle
                       else (212, 162, 102, 85))
                dark = ((90, 90, 105, 110) if is_handle
                        else (96, 56, 30, 120))
                pen_w = 1.5 if is_handle else 1.3
                for j in range(1, len(poly) - 1):
                    if (j + k) % 4 != 0:
                        continue
                    x0, y0 = poly[j - 1]
                    x1, y1 = poly[j + 1]
                    dx, dy = x1 - x0, y1 - y0
                    ln = math.hypot(dx, dy) or 0.0001
                    ux, uy = dx / ln, dy / ln
                    nx, ny = -uy, ux
                    px, py = poly[j]
                    s = 1 if ((j // 3) % 2 == 0) else -1
                    # diagonal slash across the strand, alternating slope
                    xA = px - nx * wd * 0.8
                    yA = py - ny * wd * 0.8
                    xB = px + nx * wd * 0.8 + ux * wd * 1.1 * s
                    yB = py + ny * wd * 0.8 + uy * wd * 1.1 * s
                    # dark under-stitch shadow, then light crown stitch on top
                    ad.line((xA - ux * 0.6, yA - uy * 0.6,
                             xB - ux * 0.6, yB - uy * 0.6),
                            aggdraw.Pen(dark, pen_w))
                    ad.line((xA, yA, xB, yB), aggdraw.Pen(col, pen_w))
            ad.flush()

        d = ImageDraw.Draw(img, "RGBA")

        if self.combo_text:
            text, x, y, size = self.combo_text
            bx = x - self.x + ox
            by = y - self.y + oy
            font = self.get_font(self.font_combo_path, size)
            d.text((bx, by), text, font=font, fill=(255, 68, 68, 255),
                   stroke_width=2, stroke_fill=(0, 0, 0, 255), anchor="ms")

        for p in self.particles:
            f = self.get_font(self.font_impact, p["size"])
            d.text((p["x"] + ox, p["y"] + oy), p["ch"], font=f,
                   fill=p["color"], anchor="mm")

        # PIL -> BGRA top-down DIB (native rawmode ~7x faster than numpy path)
        ctypes.memmove(self.bits, img.tobytes("raw", "BGRA"),
                       self.MAX_W * self.MAX_H * 4)

        size = SIZE(self.MAX_W, self.MAX_H)
        pt_src = POINT(0, 0)
        pt_dst = POINT(self.win_x, self.win_y)
        u32.UpdateLayeredWindow(
            self.hwnd, self.screen_dc, ctypes.byref(pt_dst),
            ctypes.byref(size), self.mem_dc,
            ctypes.byref(pt_src), 0,
            ctypes.byref(self.blend), win32con.ULW_ALPHA)

    def _render_whip_tex(self, arr, tex):
        """Texture-map whip_tex.png along the whip curve (straight alpha).

        Fully vectorized: station frames -> candidate pixels -> one bilinear
        gather + masked write. dst is transparent under the whip, so masked
        texels are written directly (whip-over-whip overlaps just overdraw).
        """
        ox, oy = self.ox, self.oy
        pts = self.whip.smooth_points(subs=2, alpha=self.interp_alpha)
        denom = max(len(self.whip.pts) - 1, 1)
        m = len(pts)
        if m < 2:
            return
        H, L = tex.shape[0], tex.shape[1]
        CW, CH = self.MAX_W, self.MAX_H

        xs = np.array([p[0] + ox for p in pts], dtype=np.float64)
        ys = np.array([p[1] + oy for p in pts], dtype=np.float64)
        sis = np.array([p[2] for p in pts], dtype=np.float64)

        # --- per-station frames (all vectorized) -------------------------
        gx = np.gradient(xs)
        gy = np.gradient(ys)
        gl = np.hypot(gx, gy)
        gl[gl < 1e-6] = 1.0
        txs, tys = gx / gl, gy / gl
        nxs, nys = -tys, txs

        d = np.hypot(np.diff(xs), np.diff(ys))          # m-1 sample gaps
        hl_prev = np.empty(m)
        hl_next = np.empty(m)
        hl_prev[0] = d[0] * 0.5
        hl_prev[1:] = d * 0.5
        hl_next[-1] = d[-1] * 0.5
        hl_next[:-1] = d * 0.5
        hl_prev = np.maximum(hl_prev, 0.6)
        hl_next = np.maximum(hl_next, 0.6)

        t = np.clip(sis / denom, 0.0, 1.0)
        hw = np.maximum(10.5 * (1 - t) ** 0.8 + 2.2, 1.2) * 0.62

        # material window of each station's quad, in texel units
        si_prev = np.empty(m)
        si_next = np.empty(m)
        si_prev[0] = sis[0]
        si_prev[1:] = sis[:-1]
        si_next[-1] = sis[-1]
        si_next[:-1] = sis[1:]
        u_lo = (si_prev + sis) * 0.5 / denom * (L - 1)
        u_hi = (si_next + sis) * 0.5 / denom * (L - 1)

        # --- bboxes ------------------------------------------------------
        ex = txs * (hl_prev + hl_next) * 0.5
        ey = tys * (hl_prev + hl_next) * 0.5
        cx = xs + txs * (hl_next - hl_prev) * 0.5
        cy = ys + tys * (hl_next - hl_prev) * 0.5
        hwx = nxs * hw
        hwy = nys * hw
        x_lo = np.minimum.reduce([cx - ex - hwx, cx - ex + hwx,
                                  cx + ex - hwx, cx + ex + hwx])
        x_hi = np.maximum.reduce([cx - ex - hwx, cx - ex + hwx,
                                  cx + ex - hwx, cx + ex + hwx])
        y_lo = np.minimum.reduce([cy - ey - hwy, cy - ey + hwy,
                                  cy + ey - hwy, cy + ey + hwy])
        y_hi = np.maximum.reduce([cy - ey - hwy, cy - ey + hwy,
                                  cy + ey - hwy, cy + ey + hwy])
        xa = np.clip(np.floor(x_lo).astype(np.int64), 0, CW)
        xb = np.clip(np.ceil(x_hi).astype(np.int64), 0, CW)
        ya = np.clip(np.floor(y_lo).astype(np.int64), 0, CH)
        yb = np.clip(np.ceil(y_hi).astype(np.int64), 0, CH)
        bw = xb - xa
        bh = yb - ya
        counts = np.where((bw > 0) & (bh > 0), bw * bh, 0)
        N = int(counts.sum())
        if N == 0:
            return

        # --- candidate pixel list ----------------------------------------
        J = np.repeat(np.arange(m), counts)
        starts = np.zeros(m, dtype=np.int64)
        np.cumsum(counts[:-1], out=starts[1:])
        local = np.arange(N, dtype=np.int64) - starts[J]
        row = local // bw[J]
        col = local % bw[J]
        PX = (xa[J] + col).astype(np.int64)
        PY = (ya[J] + row).astype(np.int64)

        # --- per-pixel station frame coords ------------------------------
        rx = PX - xs[J]
        ry = PY - ys[J]
        a = rx * txs[J] + ry * tys[J]
        b = rx * nxs[J] + ry * nys[J]
        inside = ((a >= -hl_prev[J]) & (a <= hl_next[J])
                  & (b >= -hw[J]) & (b <= hw[J]))

        u = u_lo[J] + (a + hl_prev[J]) / (hl_prev[J] + hl_next[J]) \
            * (u_hi[J] - u_lo[J])
        v = (b / hw[J] * 0.5 + 0.5) * (H - 1)
        u = np.clip(u, 0, L - 1)
        v = np.clip(v, 0, H - 1)

        # --- bilinear gather ----------------------------------------------
        u0 = np.floor(u).astype(np.int64)
        v0 = np.floor(v).astype(np.int64)
        u1 = np.minimum(u0 + 1, L - 1)
        v1 = np.minimum(v0 + 1, H - 1)
        du = (u - u0)[..., None]
        dv = (v - v0)[..., None]
        Ia = tex[v0, u0]
        Ib = tex[v0, u1]
        Ic = tex[v1, u0]
        Id = tex[v1, u1]
        src = (Ia * (1 - du) * (1 - dv) + Ib * du * (1 - dv)
               + Ic * (1 - du) * dv + Id * du * dv)

        sa = src[:, 3] / 255.0
        mask = inside & (sa > 0.004)
        if not mask.any():
            return
        flat = arr.reshape(-1, 4)
        flat[PY[mask] * CW + PX[mask]] = np.clip(src[mask], 0, 255) \
            .astype(np.uint8)


# -------------------------------------------------------------------- app ---

def _physics_step(overlay):
    """One fixed 60Hz simulation step."""
    now = time.monotonic()
    if overlay.whip is not None:
        overlay.whip.update_handle_aim(overlay.mx, overlay.my,
                                       overlay.pmx, overlay.pmy)
        overlay.whip.integrate(overlay.mx - overlay.x,
                               overlay.my - overlay.y,
                               overlay.w, overlay.h)

        tip = overlay.whip.pts[-1]
        tip_speed = overlay.whip.tip_speed()
        if (not overlay.whip.dropping
                and tip_speed > P["crackSpeed"]
                and now - overlay.whip.spawn_time >= P["firstCrackGrace"]
                and now - overlay.whip.last_crack > P["crackCooldown"]):
            overlay.whip.last_crack = now
            play_crack(overlay.bank)
            # convert tip pos to absolute screen coords for text
            overlay.combo_tick(tip[0] + overlay.x, tip[1] + overlay.y)
            word = random.choice(["CRACK!", "SNAP!", "CRACK!", "POP!"])
            overlay.spawn_explosion(word, tip[0] + overlay.x,
                                    tip[1] + overlay.y)

        if overlay.whip.gone(overlay.w, overlay.h):
            overlay.whip = None

    overlay.pmx, overlay.pmy = overlay.mx, overlay.my


def main():
    init_audio()
    overlay = WhipOverlay()
    overlay.start_listeners()

    # cap at 90fps: AA render costs ~8.5ms, so faster pacing would overrun and judder
    hz = min(get_refresh_rate(), 90.0)
    frame_dt = 1.0 / hz
    phys_acc = 0.0
    last = time.monotonic()
    while overlay.running:
        win32gui.PumpWaitingMessages()

        now = time.monotonic()
        dt = min(now - last, 0.1)
        last = now

        # drain clicks
        try:
            while True:
                x, y = overlay.clicks.get_nowait()
                overlay.handle_click(x, y)
        except queue.Empty:
            pass

        # physics locked to 60Hz regardless of monitor refresh
        phys_acc += dt
        while phys_acc >= PHYS_DT:
            phys_acc -= PHYS_DT
            _physics_step(overlay)
        # fractional position between the last two physics steps
        overlay.interp_alpha = min(phys_acc / PHYS_DT, 1.0)

        overlay.combo_clear_if_due()
        overlay.update_particles(dt)
        overlay._update_window_pos()

        # only push pixels when something is (or just was) on screen
        dirty = overlay.is_dirty()
        if dirty or overlay._was_dirty:
            overlay.render()
        overlay._was_dirty = dirty

        # sleep until next refresh
        elapsed = time.monotonic() - now
        if elapsed < frame_dt:
            time.sleep(frame_dt - elapsed)

    try:
        g32.DeleteObject(overlay.bmp)
        g32.DeleteDC(overlay.mem_dc)
        u32.ReleaseDC(0, overlay.screen_dc)
        win32gui.DestroyWindow(overlay.hwnd)
    except Exception:
        pass


# attach click handling as a method (kept out of class for readability)
def _handle_click(self, x, y):
    self.mx, self.my = x, y
    if self.whip is None:
        self.whip = Whip(x - self.x, y - self.y)
        self.pmx, self.pmy = x, y
    elif not self.whip.dropping:
        self.whip.dropping = True
        self.whip.drop_time = time.monotonic()
    else:
        self.whip = Whip(x - self.x, y - self.y)
        self.pmx, self.pmy = x, y


WhipOverlay.handle_click = _handle_click

if __name__ == "__main__":
    main()
