# Whip

A physics whip you can crack anywhere on your screen. Click once to spawn a
whip at the cursor, move the mouse to swing it, and crack the tip when it gets
going fast enough — sound, combo counter, and an exploding word of praise
included. Click again to drop it, `Q` or `Esc` to quit.

Windows only. Single-file Python, no window chrome, click-through overlay.

## What it does

- **Click anywhere** — a whip materializes at the cursor and follows your
  hand through a spring-loaded handle model.
- **Swing it fast** — once the tip crosses the crack-speed threshold you get a
  whip-crack sound, a `CRACK!` / `SNAP!` / `POP!` explosion of letters, and a
  combo counter that rewards rapid successive cracks.
- **Click again** — the whip goes limp and falls with reduced gravity, then
  despawns off-screen.
- **Anywhere on any monitor** — the overlay tracks the full virtual desktop
  (multi-monitor aware, including negative monitor origins).

## How it works

The whole app is one file, [`whip.py`](whip.py), organized in layers:

| Layer | What it does |
| --- | --- |
| `P` dict | Every tunable: segment count, gravity, damping, bend limits, crack speed, colors. |
| `Whip` | Verlet rope simulation — 28 points with position/previous-position pairs, 20 constraint iterations per step, per-segment length taper, bend-angle limits (stiffer at the handle, loose at the tip), screen-wall bounce, and a "base pose" that aims the first segments at the cursor. Physics is locked to a fixed 60 Hz and the renderer interpolates between steps, so motion stays smooth on any refresh rate. |
| `WhipOverlay` | A real layered window (`WS_EX_LAYERED \| WS_EX_TRANSPARENT \| WS_EX_TOPMOST`) updated via `UpdateLayeredWindow` with per-pixel alpha. `WS_EX_TRANSPARENT` makes it click-through — it never steals input. The window is a small 1200×760 tile that *chases* the whip's bounding box instead of covering the whole screen, which keeps GPU uploads tiny. Rendering is only pushed when something is actually on screen. |
| Rendering | If `whip_tex.png` exists next to the script, the whip is texture-mapped along the simulated curve with a fully vectorized NumPy bilinear gather. Otherwise it falls back to per-segment `aggdraw` strokes: leather gradient, specular sheen, braid chevrons, and handle wrap stitching. |
| Input | `pynput` global mouse/keyboard hooks — works over any app, no focus needed. |
| Audio | `whip_sounds/*.mp3|wav|ogg` are loaded through `pygame.mixer` (with a `winsound` fallback), plus three procedurally synthesized whip cracks (filtered noise transient + pops + low thump) generated with NumPy if no files are found. |

Ported from VibeWhip/badclaude's overlay, rewritten as a proper layered window.

## Requirements

- Windows 10/11 (uses `user32`/`gdi32` directly)
- Python 3.10+
- `numpy`, `Pillow`, `pywin32`, `pynput`, `aggdraw`, `pygame`

## Run it

```powershell
pip install numpy Pillow pywin32 pynput aggdraw pygame
python whip.py
```

Or just run the prebuilt binary:

```powershell
dist\whip.exe
```

## Controls

| Input | Action |
| --- | --- |
| Left click | Spawn the whip at the cursor (click again to drop it) |
| Mouse move | Swing / aim the handle |
| `Q` or `Esc` | Quit |

## Tuning

Everything physical and visual lives in the `P` dict at the top of
`whip.py` — segment count, taper, gravity, damping, constraint iterations,
bend limits, wall bounce, crack speed/cooldown, arc shape. Frame pacing is
`FRAME_MS`/`get_refresh_rate()` capped at 90 fps.

Optional assets, looked up next to the script (or inside the PyInstaller
bundle via `_MEIPASS`):

- `whip_tex.png` — enables the texture-mapped renderer (falls back to vector
  strokes if absent)
- `whip_sounds/` — drop `.mp3`, `.wav`, or `.ogg` crack sounds in here; they
  are picked at random on each crack

## Project layout

```
whip.py            the entire application (~1100 lines)
whip_sounds/       crack sound effects (A–E.mp3)
dist/whip.exe      prebuilt Windows binary
```

## Notes

- The overlay is click-through and never activates, so it can sit on top of
  games and other apps without interfering.
- Particles and combo text are capped (`MAX_W`/`MAX_H` window, 400-particle
  limit) to keep the render path cheap.
