"""One-off calibration probe: how do engine screen coords map onto client pixels?"""
import json, sys, os
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import overlay as ov
import measure_sprites as ms


def blobs(img, ax, ay):
    x0, x1 = ax - 110, ax + 110
    y0, y1 = ay - 200, ay + 20
    crop = img[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]
    f = crop.astype(np.int16)
    pad = 5
    bg = np.median(np.concatenate([f[:, :pad], f[:, -pad:]], axis=1), axis=1)
    diff = np.abs(f - bg[:, None, :]).max(axis=2).astype(np.float32)
    m = diff > 40
    # nearest foreground pixel to (anchor adjusted for crop) - report centroid of
    # the row-band right at the anchor level (the sprite's feet)
    cx = ax - max(0, x0)
    cy = ay - max(0, y0)
    band = m[max(0, cy - 3):cy + 2, :]
    cols = np.nonzero(band.any(axis=0))[0]
    if len(cols) == 0:
        return None
    # cluster columns into runs, take the run nearest to the anchor column
    runs, s = [], cols[0]
    for a, b in zip(cols, cols[1:]):
        if b - a > 6:
            runs.append((s, a)); s = b
    runs.append((s, cols[-1]))
    runs.sort(key=lambda r: min(abs(r[0] - cx), abs(r[1] - cx)))
    r0, r1 = runs[0]
    com = (r0 + r1) / 2.0
    # vertical extent: scan up from cy in that column run
    sub = m[:, max(0, int(r0) - 2):int(r1) + 3]
    rows = np.nonzero(sub.any(axis=1))[0]
    top = int(rows.min()) if len(rows) else cy
    return com - cx, cy - top


def main():
    with open(ms.STATE, encoding="utf-8") as fh:
        st = json.load(fh)
    o = ov.Overlay()
    hwnd = o.find_game()
    img, dx, dy, ch = ms.grab_frame(hwnd)
    h, w = img.shape[:2]
    print("crop", w, h, "client_h", ch, "dx,dy", dx, dy)
    print("player", st.get("player"))
    rows = []
    for e in st.get("entities") or []:
        if e.get("sx") is None or e.get("prefab") in ms.MOVING:
            continue
        ax = int(round(e["sx"])) - dx
        ay = int(round(ch - e["sy"])) - dy
        if not (120 <= ax < w - 120 and 220 <= ay < h - 30):
            continue
        r = blobs(img, ax, ay)
        if r is None:
            continue
        rows.append((e["prefab"], ax, ay, r[0], r[1]))
    print(f"{'prefab':16s} {'ax':>5s} {'ay':>5s} {'dx':>6s} {'h':>5s}")
    for p, ax, ay, ddx, hh in rows[:40]:
        print(f"{p:16s} {ax:5d} {ay:5d} {ddx:6.1f} {hh:5d}")
    if rows:
        ds = np.array([r[3] for r in rows], float)
        xs = np.array([r[1] for r in rows], float)
        print("dx mean=%.2f median=%.2f std=%.2f" % (ds.mean(), np.median(ds), ds.std()))
        if len(rows) > 3:
            A = np.vstack([xs, np.ones_like(xs)]).T
            sol, *_ = np.linalg.lstsq(A, ds, rcond=None)
            print("fit ddx = %.5f*ax + %.2f" % tuple(sol))
    return 0


if __name__ == "__main__":
    sys.exit(main())
