"""Measure on-screen sprite extents per prefab from real game frames.

The engine tells us an entity's anchor (its "feet" centre) but not how tall its
sprite is.  A box drawn only from the analytic footprint therefore clips tall
objects (trees, saplings, grass) at the ground.

This tool grabs a pixel-accurate frame of the game client (PrintWindow with
PW_RENDERFULLCONTENT -> no overlay, no occlusion), segments the sprite around
each anchor with a local foreground mask, and aggregates the measured height /
half-width per prefab into ``tools/sprite_size.json`` which the overlay uses to
draw tight boxes.

Usage:
    python tools/measure_sprites.py                # measure + write json
    python tools/measure_sprites.py --dry          # print table only
    python tools/measure_sprites.py --montage out.png
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import statistics
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import overlay as ov  # noqa: E402  (re-use the w32 bindings)

STATE = r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe\state.json"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sprite_size.json")

# entities whose sprite does not stand still long enough to be measured
MOVING = {
    "crow", "robin", "butterfly", "bee", "rabbit", "killerbee", "firefly",
    "mosquito", "frog", "pigman", "hound", "spider", "bird", "beefalo",
    "player", "wilson",
}

ov.u32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
ov.u32.PrintWindow.restype = wt.BOOL


def grab_frame(hwnd):
    """Return (rgb HxWx3 uint8 top-down, client_origin_x, client_origin_y)."""
    cr = wt.RECT()
    ov.u32.GetClientRect(hwnd, ctypes.byref(cr))
    w, h = cr.right, cr.bottom
    wr = wt.RECT()
    ov.u32.GetWindowRect(hwnd, ctypes.byref(wr))
    org = wt.POINT(0, 0)
    ov.u32.ClientToScreen(hwnd, ctypes.byref(org))

    sdc = ov.u32.GetDC(None)
    mem = ov.g32.CreateCompatibleDC(sdc)
    bmp = ov.g32.CreateCompatibleBitmap(sdc, w, h)
    ov.g32.SelectObject(mem, bmp)
    try:
        ov.u32.PrintWindow(hwnd, mem, 2)  # PW_RENDERFULLCONTENT
        bmi = ov.BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(bmi)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down rows
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        ov.g32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        img = np.frombuffer(buf.raw, np.uint8).reshape(h, w, 4)[:, :, 2::-1]
    finally:
        ov.g32.DeleteObject(bmp)
        ov.g32.DeleteDC(mem)
        ov.u32.ReleaseDC(None, sdc)

    # PrintWindow renders the whole window; align it onto the client area.
    dx = org.x - wr.left
    dy = org.y - wr.top
    return img[max(0, dy):, max(0, dx):], dx, dy, h


def runs_of(row):
    """[(start, end)] inclusive index runs of a boolean row."""
    idx = np.nonzero(row)[0]
    if len(idx) == 0:
        return []
    out, s = [], idx[0]
    for a, b in zip(idx, idx[1:]):
        if b - a > 1:
            out.append((int(s), int(a)))
            s = b
    out.append((int(s), int(idx[-1])))
    return out


def row_profile(win, ax):
    """Sprite extent above the anchor, walking up from the feet.

    Ground is locally flat per row, so a row's own outer margins give its
    background level.  From the feet we follow the connected column run that
    stays near the anchor, tolerating short gaps (thin trunks, stems, legs).
    """
    h, w = win.shape[:2]
    if w < 24 or h < 8:
        return None, None
    pad = 4
    f = win.astype(np.int16)
    bg = np.median(np.concatenate([f[:, :pad], f[:, -pad:]], axis=1), axis=1)
    diff = np.abs(f - bg[:, None, :]).max(axis=2).astype(np.float32)
    mask = diff > 26

    cy = h - 1
    center = float(ax)
    top = None
    gap = 0
    half = 0.0
    for y in range(cy - 3, 2, -1):
        band = mask[y]
        cand = [r for r in runs_of(band)
                if r[1] >= center - 22 and r[0] <= center + 22]
        if not cand:
            gap += 1
            if gap > 5:
                break
            continue
        cand.sort(key=lambda r: abs((r[0] + r[1]) / 2.0 - center))
        r0, r1 = cand[0]
        if r1 - r0 > 120:               # spilled into neighbouring scenery
            break
        center = 0.6 * center + 0.4 * ((r0 + r1) / 2.0)
        gap = 0
        top = y
        half = max(half, abs(ax - r0), abs(ax - r1))
    if top is None:
        return None, None
    return (cy - 3) - top, half


def measure(state, img, dx, dy, ch, x0, x1, y0, y1):
    h, w = img.shape[:2]
    out = {}
    for e in state.get("entities") or []:
        p = e.get("prefab")
        if not p or p in MOVING:
            continue
        sx, sy = e.get("sx"), e.get("sy")
        if sx is None or sy is None:
            continue
        ax = int(round(sx)) - dx
        ay = int(round(ch - sy)) - dy
        if not (x0 + 30 <= ax < x1 - 30 and y0 + 190 <= ay < y1 - 20):
            continue
        wx0, wx1 = ax - 62, ax + 62
        wy0, wy1 = ay - 190, ay + 1
        win = img[wy0:wy1, wx0:wx1]
        got = row_profile(win, ax - wx0)
        if not got or got[0] is None:
            continue
        height, half = got
        if height < 8 or height > 185 or half > 58:
            continue
        out.setdefault(p, []).append((height, half))
    agg = {}
    for p, rows in out.items():
        hs = [r[0] for r in rows]
        ws = [r[1] for r in rows]
        agg[p] = {
            "h": int(statistics.median(hs)),
            "hw": int(statistics.median(ws)),
            "n": len(rows),
        }
    return agg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--montage")
    ap.add_argument("--state", default=STATE)
    args = ap.parse_args()

    with open(args.state, encoding="utf-8") as fh:
        state = json.load(fh)

    o = ov.Overlay()
    hwnd = o.find_game()
    if not hwnd:
        print("game window not found")
        return 2
    img, dx, dy, ch = grab_frame(hwnd)
    h, w = img.shape[:2]
    print(f"frame {w}x{h} offset=({dx},{dy}) entities={len(state.get('entities') or [])}")

    agg = measure(state, img, dx, dy, ch, 0, w, 60, h - 60)
    for p, m in sorted(agg.items(), key=lambda kv: -kv[1]["h"]):
        print(f"  {p:16s} h={m['h']:4d}px hw={m['hw']:4d}px  n={m['n']}")

    if args.montage:
        from PIL import Image, ImageDraw

        crops = []
        for p, m in sorted(agg.items()):
            for e in state["entities"]:
                if e.get("prefab") != p or e.get("sx") is None:
                    continue
                ax = int(round(e["sx"])) - dx
                ay = int(round(ch - e["sy"])) - dy
                if not (60 <= ax < w - 60 and 190 <= ay < h - 60):
                    continue
                crop = img[max(0, ay - 190):ay + 16, max(0, ax - 60):ax + 61].copy()
                im = Image.fromarray(crop)
                d = ImageDraw.Draw(im)
                cx, cy = 60, crop.shape[0] - 16
                d.line([(cx, cy), (cx, cy + 14)], fill=(255, 0, 255), width=2)
                d.line([(cx - 8, cy), (cx + 8, cy)], fill=(255, 0, 255), width=2)
                d.rectangle([cx - m["hw"], cy - m["h"], cx + m["hw"], cy],
                            outline=(0, 255, 0), width=2)
                d.text((3, 3), p, fill=(255, 255, 0))
                crops.append(im)
                break
        if crops:
            cw = max(c.width for c in crops)
            ch = max(c.height for c in crops)
            cols = 6
            rows = (len(crops) + cols - 1) // cols
            sheet = Image.new("RGB", (cols * cw, rows * ch))
            for i, c in enumerate(crops):
                sheet.paste(c, ((i % cols) * cw, (i // cols) * ch))
            sheet.save(args.montage)
            print("montage ->", args.montage)

    if not args.dry:
        old = {}
        if os.path.exists(OUT):
            try:
                with open(OUT, encoding="utf-8") as fh:
                    old = json.load(fh)
            except Exception:
                old = {}
        old.update(agg)
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(old, fh, indent=1, sort_keys=True)
        print("wrote", OUT, len(old), "prefabs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
