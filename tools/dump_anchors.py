"""Dump an annotated frame: client pixels + engine anchors overlaid, for eyeballing."""
import json, sys, os
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import overlay as ov
import measure_sprites as ms
from PIL import Image, ImageDraw


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "logs/anchors.png"
    crop = "--crop" in sys.argv
    with open(ms.STATE, encoding="utf-8") as fh:
        st = json.load(fh)
    o = ov.Overlay()
    hwnd = o.find_game()
    img, dx, dy, ch = ms.grab_frame(hwnd)
    h, w = img.shape[:2]
    im = Image.fromarray(img)
    d = ImageDraw.Draw(im)
    n = 0
    for e in st.get("entities") or []:
        if e.get("sx") is None:
            continue
        ax = int(round(e["sx"])) - dx
        ay = int(round(ch - e["sy"])) - dy
        if not (0 <= ax < w and 0 <= ay < h):
            continue
        d.line([(ax - 7, ay), (ax + 7, ay)], fill=(255, 0, 255), width=1)
        d.line([(ax, ay - 7), (ax, ay + 7)], fill=(255, 0, 255), width=1)
        d.rectangle([ax - 1, ay - 1, ax + 1, ay + 1], outline=(0, 255, 255))
        if crop:
            d.text((ax + 4, ay - 16), e["prefab"][:12], fill=(255, 255, 0))
        n += 1
    print("marked", n, "of", len(st.get("entities") or []))
    im.save(out)
    print("->", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
