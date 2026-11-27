"""图像识别载体：直接从游戏窗口截图里读 HUD，不依赖 mod 上报。

这是「二元结构」里的一元——视觉层。它和 probe mod 的结构化 `state.json`
是**两条独立的感知通道**，页面上并排展示、互相校验：两条通道都读到的
才算可信，只有一条读到的要标出「单源」。

为什么必须自己截图：mod 沙盒拿不到渲染层，第三方 HUD（Combined Status /
Omni Info Panel / Display Food Values）画在屏幕上的东西，Lua 侧根本看不见。
玩家看到的那些数字，只有像素里有。

截取方式（不是 ImageGrab）：
  PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2)
  GetDpiForWindow(hwnd)/96 换算物理像素
原因：ImageGrab 抓的是桌面，游戏窗口被遮挡/失焦时抓错；PrintWindow 直接
让 DWM 把窗口内容渲染到我们的 DC，后台也能抓。

读数方式：不量徽章几何。徽章填充是 SetPercent("anim", 1-val) 的**自下而上
水平填充**（widgets/badge.lua:SetPercent），几何法六种全失败过。改成读徽章
下方那个数字框的文字——字形渲染逐像素确定，所以用模板匹配而不是 OCR。

坐标：HUD 元件位置不稳定（两个圆盘会互换、整体会位移），因此先做哨兵检测
再分配语义；只有数字行的**绝对 x 带**是稳的：饥饿 1810、理智 1881、生命 1953。
"""
from __future__ import annotations

import ctypes
import json
import pathlib
import sys
import time
from ctypes import wintypes

import cv2
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE_PATH = pathlib.Path(__file__).resolve().parent / "hud_digits.json"

# ---- 窗口抓取 -------------------------------------------------------------

PW_RENDERFULLCONTENT = 2
_NO_DPI = 1  # 保持物理像素，别让 Windows 帮我们缩放

CLIENT_ORIGIN = (-1, 30)  # 客户区左上角在屏幕上的位置（标定值，可用 --calib 重测）
DPI_SCALE = 1.5           # GetDpiForWindow = 144

HUD_KEYS = ("hunger", "sanity", "health")

# 三个数字的绝对 x 带起点（main number row）。
# y0/BAND 由贪夜图标定：数字行绝对 y ≈ 249，高 11~12px。
BAND_Y = 69
HUD_X = {"hunger": 209, "sanity": 280, "health": 353}
X0, Y0 = 1600, 180
DIGIT_W, DIGIT_H = 8, 16
THRESH = 140


def _user32():
    return ctypes.windll.user32


def find_window(keyword: str = "Starve"):
    """枚举可见窗口，返回 [(hwnd, title)]，标题含 keyword（不区分大小写）。"""
    u = _user32()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):
        if u.IsWindowVisible(h):
            n = u.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                if keyword.lower() in buf.value.lower():
                    found.append((h, buf.value))
        return True

    u.EnumWindows(cb, 0)
    return found


def window_dpi(hwnd) -> float:
    """每次现算，别信常量——用户改缩放比例就变了。"""
    u = _user32()
    try:
        dpi = u.GetDpiForWindow(hwnd)
        return (dpi or 96) / 96.0
    except Exception:
        return 1.0


def grab(hwnd: int | None = None, keyword: str = "Starve") -> np.ndarray:
    """把一个游戏窗口抓成 BGR ndarray（物理像素尺寸）。"""
    from PIL import Image

    u = _user32()
    gdi = ctypes.windll.gdi32
    if hwnd is None:
        wins = find_window(keyword)
        if not wins:
            raise RuntimeError(f"没找到标题含 {keyword!r} 的可见窗口")
        hwnd = wins[0][0]

    scale = window_dpi(hwnd)
    rect = wintypes.RECT()
    u.GetClientRect(hwnd, ctypes.byref(rect))
    w = int(round(rect.right * scale))
    h = int(round(rect.bottom * scale))
    if w <= 0 or h <= 0:
        raise RuntimeError(f"窗口尺寸异常 {rect.right}x{rect.bottom}（可能已最小化）")

    hdc = u.GetDC(hwnd)
    mdc = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
    old = gdi.SelectObject(mdc, bmp)
    try:
        if not u.PrintWindow(hwnd, mdc, PW_RENDERFULLCONTENT):
            # 个别驱动不认 PW_RENDERFULLCONTENT，退回 0
            u.PrintWindow(hwnd, mdc, 0)

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h  # 负数 = 自上而下
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    finally:
        gdi.SelectObject(mdc, old)
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(mdc)
        u.ReleaseDC(hwnd, hdc)

    img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


# ---- 哨兵：现在是不是在游戏里 ---------------------------------------------


def in_game(img: np.ndarray) -> tuple[bool, dict]:
    """金色 HUD 环带探针。

    状态条圆盘外圈是米金/金色描边。死亡屏、主菜单、生成世界页都没有这一圈。
    以前量过「金环被遮挡时 np.nonzero 空 → min() 抛 ValueError」，那个异常本身
    就是「不在游戏内」的合法信号，这里显式处理成 False。
    """
    h, w = img.shape[:2]
    y0, y1 = int(h * 0.14), int(h * 0.26)
    x0, x1 = int(w * 0.85), w
    sub = img[y0:y1, x0:x1].astype(np.int16)
    b, _g, r = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
    mx = sub.max(2)
    mn = sub.min(2)
    gold = (mx > 120) & ((mx - mn) > 55) & (r > b + 40)
    n = int(gold.sum())
    return n >= 400, {"gold_px": n,
                      "roi": [x0, y0, x1, y1]}


# ---- 数字读数 -------------------------------------------------------------


def load_templates(path: pathlib.Path = TEMPLATE_PATH) -> dict[str, list[np.ndarray]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k: [np.array(v, np.uint8) for v in arr] for k, arr in raw.items()}


def _segment_row(gray, band_y: int, x_from: int):
    """在一条数字行内切字形盒。返回 [(x, y, w, h)]，按 x 升序（相对 X0/Y0）。"""
    sub = gray[Y0:Y0 + 180, X0:gray.shape[1]]
    bits = (sub > THRESH).astype(np.uint8)
    n, _lab, st, _cent = cv2.connectedComponentsWithStats(bits, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, a = [int(v) for v in st[i]]
        if a >= 12 and 8 <= h <= 22 and 2 <= w <= 16 and abs(y - band_y) <= 6:
            out.append((x, y, w, h))
    out.sort()
    return out


def _normalize(gray, x, y, w, h) -> np.ndarray:
    patch = (gray[Y0 + y:Y0 + y + h, X0 + x:X0 + x + w] > THRESH).astype(np.uint8)
    canvas = np.zeros((DIGIT_H, DIGIT_W), np.uint8)
    oy = (DIGIT_H - h) // 2
    canvas[oy:oy + h, 0:w] = patch
    return canvas


def _classify(bit: np.ndarray, bank) -> tuple[str, float]:
    """最近邻（汉明距离）。字体是逐像素确定的，同一字距离应为 0。"""
    best, best_d = "?", 1e9
    for ch, arrs in bank.items():
        for tpl in arrs:
            d = int(np.count_nonzero(bit != tpl))
            if d < best_d:
                best, best_d = ch, d
    total = bit.size
    return best, 1.0 - best_d / total


def read_number(gray, field: str, bank, max_digits: int = 3):
    """读一条数字。返回 {value, digits, conf, boxes}；读不到则 value=None。"""
    start = HUD_X[field]
    boxes = _segment_row(gray, BAND_Y, start)
    # 只取起点带内的字形，别把相邻字段吃进来
    grp = [b for b in boxes if start - 5 <= b[0] < start + 55][:max_digits]
    if not grp:
        return {"value": None, "digits": "", "conf": 0.0, "boxes": []}
    s = ""
    confs = []
    for (x, y, w, h) in grp:
        ch, c = _classify(_normalize(gray, x, y, w, h), bank)
        s += ch
        confs.append(c)
    try:
        val = int(s)
    except ValueError:
        val = None
    return {"value": val, "digits": s,
            "conf": round(min(confs), 3) if confs else 0.0,
            "boxes": [[int(b[0] + X0), int(b[1] + Y0)] for b in grp]}


def read_hud(img: np.ndarray, bank=None) -> dict:
    """从整帧里读 HUD。不在游戏内就直接返回 in_game=False。"""
    ok, sent = in_game(img)
    out = {"in_game": ok, "sentinel": sent, "ts": time.time()}
    if not ok:
        out["why"] = "画面里没有金色 HUD 环带（死亡屏 / 菜单 / 加载中）"
        return out
    bank = bank or load_templates()
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    out["hud"] = {f: read_number(gray, f, bank) for f in HUD_KEYS}
    out["size"] = [int(img.shape[1]), int(img.shape[0])]
    return out


# ---- 校验：HUD 读数 vs mod 上报 -------------------------------------------


def cross_check(hud: dict, state: dict, tol: float = 5.0) -> list[dict]:
    """把视觉读数和 state.json 对齐。

    饥饿值一直在衰减（每 2s 一点），所以「差 > tol」多半不是模板错，而是
    两条通道采样时刻不同。这里把两边的 ts 一起带出来交给页面显示：
    时差大的时候先怀疑采样，不要先怀疑字形。
    """
    if not hud.get("in_game") or "hud" not in hud:
        return []
    p = (state or {}).get("player") or {}
    ts_hud = hud.get("ts")
    ts_mod = (state or {}).get("ts")
    gap = None
    try:
        if ts_hud is not None and ts_mod is not None:
            gap = round(float(ts_hud) - float(ts_mod), 1)
    except (TypeError, ValueError):
        gap = None
    pairs = [("hunger", p.get("hunger")),
             ("sanity", p.get("sanity")),
             ("health", p.get("health"))]
    rows = []
    for field, sv in pairs:
        seen = hud["hud"][field]["value"]
        d = None if (seen is None or sv is None) else round(seen - float(sv), 1)
        # 饥饿每 2s 掉不到 2 点，故 1s 时差折 ~1 点；把时差折算成容差补偿。
        slack = tol + (abs(gap) * 1.5 if gap is not None else 0.0)
        rows.append({
            "field": field,
            "hud": seen,
            "state": None if sv is None else round(float(sv), 1),
            "delta": d,
            "conf": hud["hud"][field]["conf"],
            "digits": hud["hud"][field].get("digits", ""),
            "ts_hud": ts_hud,
            "ts_mod": ts_mod,
            "ts_gap": gap,
            "tol": round(slack, 1),
            "agree": d is not None and abs(d) <= slack,
        })
    return rows


def snapshot(keyword: str = "Starve") -> dict:
    img = grab(keyword=keyword)
    hud = read_hud(img)
    hud["png"] = None
    return hud, img


def _main(argv):
    do_all = "--json" in argv or len(argv) == 1
    out = None
    img = None
    try:
        hud, img = snapshot()
        out = hud
    except Exception as exc:
        out = {"in_game": False, "error": f"{type(exc).__name__}: {exc}", "ts": time.time()}

    if "--png" in argv:
        i = argv.index("--png")
        dst = pathlib.Path(argv[i + 1] if i + 1 < len(argv) else ".tmp/vision.png")
        if img is not None:
            cv2.imwrite(str(dst), img)
            out["saved"] = str(dst)

    if "--state" in argv:
        from bridge import GAME_MOD_DIR  # noqa: F401  (确保路径一致)

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "agent"))
    sys.exit(_main(sys.argv[1:]))
