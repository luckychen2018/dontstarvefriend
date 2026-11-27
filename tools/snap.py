"""抓一张游戏客户区实拍图，用来留「框到底在不在」的证据。

为什么不直接用 PrintWindow：这局渲染走 D3D 独占/翻转链，
PrintWindow 返回全黑（实测 extrema 全 0）。唯一能拿到画面的路是
BitBlt 抓桌面合成结果 / ImageGrab.grab —— 它们拿的是"屏幕上真正
显示出来的东西"，所以连覆盖层画的矩形框也一起抓进去。
这正是我们要的证据。

命令行：
    python tools/snap.py                 -> logs/snap.png
    python tools/snap.py -o logs/x.png
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WINDOW_KEYWORD = "Starve"

u32 = ctypes.WinDLL("user32", use_last_error=True)


def dpi_aware() -> None:
    """不声明就拿到逻辑像素（实测 1920 报 1280），抓出来的框会错位。"""
    try:
        u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        try:
            u32.SetProcessDPIAware()
        except Exception:
            pass


def find_game_window():
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lp):
        if not u32.IsWindowVisible(hwnd):
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(hwnd, buf, n + 1)
        if WINDOW_KEYWORD.lower() in buf.value.lower():
            r = wt.RECT()
            u32.GetClientRect(hwnd, ctypes.byref(r))
            if r.right - r.left > 400 and r.bottom - r.top > 300:
                found.append(hwnd)
                return False
        return True

    u32.EnumWindows(cb, 0)
    return found[0] if found else 0


def geometry():
    h = find_game_window()
    if not h:
        raise SystemExit("没找到游戏窗口（标题含 %r）——先开游戏" % WINDOW_KEYWORD)
    r = wt.RECT()
    u32.GetClientRect(h, ctypes.byref(r))
    w, hh = r.right - r.left, r.bottom - r.top
    pt = wt.POINT(0, 0)
    u32.ClientToScreen(h, ctypes.byref(pt))
    return h, pt.x, pt.y, w, hh


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default=os.path.join(ROOT, "logs", "snap.png"))
    a = ap.parse_args(argv)

    dpi_aware()
    h, x, y, w, hh = geometry()
    from PIL import ImageGrab

    img = ImageGrab.grab(bbox=(x, y, x + w, y + hh), all_screens=True)
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    img.save(a.out)
    print(f"已存 {a.out}  ({img.size[0]}x{img.size[1]} @ {x},{y})  hwnd={h}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
