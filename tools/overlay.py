"""游戏画面之上的说图层（overlay）：在 Don't Starve 窗口上盖一层透明窗，
把「画面上这个矩形里是什么」直接画在对应位置。

为什么不是"截图 + 识别"：
    单机版 mod 能拿到引擎真值——每个实体的 prefab、距离、能不能采、剩多少工作量，
    以及 TheSim:GetScreenPos 投出来的屏幕坐标。截图识别是在已知答案之后再去猜，
    误差反而更大。所以分工是：
        mod（感知层）   上报 世界坐标 + 屏幕坐标 + 能力
        overlay（此文件）把真值画到屏幕上，人眼可校验
    等这一层可信了，再谈"边走边识别"——那时改的只是刷新率与数据源。

    截图路径仍然保留（tools/vision.py），用途是校验上面这条链路：
    mod 说的屏幕坐标和实际画面里的物体对不上，overlay 会立刻暴露。

关键实现点（踩过的坑都写在对应位置）：
    1. 逐像素 alpha 的层叠窗必须用 UpdateLayeredWindow + DIB section，
       普通 SetLayeredWindowAttributes 只能整窗一个透明度，画不出"只有框不透明"。
    2. 点的透明性来自 alpha=0；GDI 画到 DIB 上不会写 alpha，所以每帧画完
       自己按"RGB 是否全 0"回填 alpha。全黑像素当作"没画"——这限制了
       不能画纯黑的东西，颜色表里就没有纯黑。
    3. 窗口必须 WS_EX_TRANSPARENT（点击穿透）+ WS_EX_NOACTIVATE（别抢焦点），
       否则游戏收不到点击，人物就不听使唤了。
    4. 本进程声明 per-monitor DPI aware：不声明的话 GetClientRect 返回的是
       被系统缩放过的逻辑像素，框会整体缩小一圈（实测 1920 报 1280）。
    5. 游戏 windowed / fullscreen 都成立；但 fullscreen 独占模式（真全屏）
       下任何覆盖窗都画不上去，那时 overlay 会报错而不是静默不动。

用法：
    python tools/overlay.py                 # 常驻，Ctrl+C 退出
    python tools/overlay.py --fps 30
    python tools/overlay.py --no-panel      # 只画框，不画左侧清单
    python tools/overlay.py --shot a.png --frames 40   # 跑 40 帧存图后退出（自检用）
    python tools/overlay.py --print         # 不进图形界面，只把"画面里有什么"打出来
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import sys
import time
from datetime import datetime

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXCHANGE = r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe"
STATE = os.path.join(EXCHANGE, "state.json")
FOG = os.path.join(EXCHANGE, "fog.json")
COVERAGE = os.path.join(ROOT, "logs", "coverage.json")
WINDOW_KEYWORD = "Starve"
OVERLAY_TITLE = "PlayStarveOverlay"
# 游戏窗口短暂消失（过场/切全屏/重开）时，最后一帧先留着，别瞬间清空。
WINDOW_LOST_GRACE = 1.5
# state.json 超过这么久没更新（主菜单/暂停/死亡/重启）就不再画旧框。
STALE_HOLD = 2.0

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
# 策略层缺件时只该少画一层，不该让 overlay 起不来
try:
    from agent import goals as G
    from agent.fog import Fog
    from agent.screenmap import ScreenMap
    from agent.coast import Coast
except Exception as _exc:      # pragma: no cover
    G = Fog = ScreenMap = Coast = None
    print(f"⚠ 策略模块不可用（只画实体框）：{_exc}", file=sys.stderr)

# ── Win32 ────────────────────────────────────────────────────────────────

u32 = ctypes.WinDLL("user32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

ULW_ALPHA = 0x00000002
AC_SRC_ALPHA = 0x01
AC_SRC_OVER = 0x00
BI_RGB = 0

DT_LEFT = 0x0000
DT_TOP = 0x0000
DT_SINGLELINE = 0x0020
DT_NOPREFIX = 0x0800
DT_CALCRECT = 0x0400
TRANSPARENT = 1

# 系统 DPI 感知：必须在建窗之前调用，否则拿到的是逻辑像素。
try:
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
    u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte),
    ]


# 函数签名（不声明的话 64 位下指针会被截断成 int32，偶发"窗口建不出来"）
u32.GetDC.restype = wt.HDC
u32.GetDC.argtypes = [wt.HWND]
u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
u32.SetForegroundWindow.argtypes = [wt.HWND]
u32.IsIconic.argtypes = [wt.HWND]
u32.IsIconic.restype = wt.BOOL
u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.UpdateLayeredWindow.argtypes = [
    wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
    wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
    ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
]
g32.CreateCompatibleDC.restype = wt.HDC
g32.CreateCompatibleDC.argtypes = [wt.HDC]
g32.CreateDIBSection.restype = wt.HBITMAP
g32.CreateDIBSection.argtypes = [
    wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p),
    wt.HANDLE, wt.DWORD,
]
g32.SelectObject.restype = wt.HGDIOBJ
g32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
g32.CreateFontW.restype = wt.HFONT
g32.CreateSolidBrush.restype = wt.HBRUSH
g32.CreateSolidBrush.argtypes = [wt.COLORREF]
g32.CreatePen.restype = wt.HANDLE
g32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.COLORREF]
g32.MoveToEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
g32.LineTo.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
u32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int,
                          ctypes.POINTER(wt.RECT), wt.UINT]
g32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
g32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
# WNDPROC 收到的 wparam/lparam 是无符号 64 位；不声明签名，ctypes 会按 C int
# 传回去，消息里一带高位指针就 OverflowError（改窗口大小、DPI 变化时必炸）。
u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.DefWindowProcW.restype = LRESULT
# 截图这条链上的都得声明，否则 64 位句柄按 int32 传，OverflowError。
g32.CreateCompatibleBitmap.restype = wt.HBITMAP
g32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
g32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                       ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
g32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                          ctypes.POINTER(BITMAPINFOHEADER), wt.UINT]
g32.DeleteObject.argtypes = [wt.HGDIOBJ]
g32.DeleteDC.argtypes = [wt.HDC]


# ── 颜色：RGB 通道都不为 0，才能和"透明 = 全 0"区分开 ────────────────────
C_HEAD_BG = (16, 18, 24)
C_HEAD_TX = (236, 240, 246)
C_HEAD_DIM = (150, 160, 175)
C_PANEL_BG = (14, 16, 22)
C_PLAYER = (90, 230, 255)
C_CREATURE = (240, 84, 84)
C_RESOURCE = (104, 214, 132)
C_DROP = (250, 205, 90)
C_OTHER = (170, 178, 190)
C_LABEL_BG = (20, 22, 28)
C_WARN = (255, 190, 60)
# 任务/指路层（洋红）：和实体四色都不撞，一眼能分清"这是给我指方向的"和
# "这是世界里的东西"
C_TASK = (255, 96, 208)
C_TASK_DIM = (128, 48, 104)
# 迷雾小地图：越深越没去过
C_FOG_LAND = (46, 92, 62)
C_FOG_FRONTIER = (196, 156, 52)
C_FOG_SEA = (26, 52, 92)
C_FOG_UNKNOWN = (18, 20, 26)
C_COAST = (80, 220, 255)
C_COAST_DARK = (14, 46, 60)

# ── 实体分类 ────────────────────────────────────────────────────────────


def category(e: dict) -> tuple[str, tuple[int, int, int]]:
    """按 mod 上报的能力分色。

    顺序有讲究：能打的先判——一只发条主教同时带 work 也不该被画成绿框，
    它是威胁，不是资源。
    """
    caps = e.get("caps") or []
    if "attack" in caps:
        return "生物", C_CREATURE
    if e.get("dropped"):
        return "掉落", C_DROP
    if any(c in caps for c in ("work", "pick", "harvest", "mine", "chop")):
        return "资源", C_RESOURCE
    return "其他", C_OTHER


# ── 框该画多大 ──
# mod 为省开销只给"脚底那个点"（固定 ±8px 的小方框），照它画，框会缩在草根上，
# 树冠、蜂巢这类高大的东西根本罩不住——看上去就不像"圈住了一个东西"。
# 这里按 prefab 给视觉尺寸（像素，以 1080p 窗口高为基准，画面缩放时按比例放大），
# 框从脚底那一行往上长：脚底永远对得准，高度靠表。
_SPRITE_PX: dict[str, tuple[float, float]] = {
    "evergreen": (120, 265), "evergreen_sparse": (105, 240),
    "deciduoustree": (135, 250), "twiggytree": (95, 155),
    "berrybush": (95, 90), "berrybush2": (95, 90), "berrybush_juicy": (95, 90),
    "grass": (95, 70), "tallgrass": (95, 80),
    "sapling": (80, 95), "reeds": (75, 100),
    "flower": (36, 30), "flower_evil": (38, 32),
    "carrot_planted": (40, 34), "mushroom": (42, 46),
    "rabbit_hole": (85, 55), "beehive": (80, 62), "beebox": (85, 78),
    "rock1": (120, 95), "rock2": (130, 100), "rock3": (130, 95), "rock4": (120, 90),
    "rock5": (130, 100), "rock6": (140, 105), "rock7": (130, 100), "boulder": (120, 95),
    "spiderden": (110, 95), "houndmound": (110, 80),
    "firepit": (95, 60), "fireplace": (105, 85),
    "chest": (70, 45), "trap": (60, 45), "flint": (30, 24), "twigs": (30, 24),
    "rabbit": (46, 42), "butterfly": (30, 24), "pigman": (80, 110),
    "spider": (70, 60), "hound": (72, 60), "crow": (40, 34),
}
# prefab 查不到就按能力类别给个中庸尺寸，别让框忽大忽小。
_SPRITE_BY_CAT: dict[str, tuple[float, float]] = {
    "生物": (70, 70), "资源": (85, 72), "掉落": (42, 34), "其他": (45, 40),
}
SPRITE_REF_H = 1080.0


def sprite_px(e: dict) -> tuple[float, float]:
    """这个实体在屏幕上大概占多少像素（宽, 高），基准 1080p 窗口高。"""
    key = (e.get("prefab") or "").lower()
    hit = _SPRITE_PX.get(key)
    if hit:
        return hit
    # 变体兜底：evergreen_sparse_2 / deciduoustree_burnt 这类按前缀找回主表
    for k, v in _SPRITE_PX.items():
        if key.startswith(k):
            return v
    return _SPRITE_BY_CAT.get(category(e)[0], (45, 40))


def _hit(a, b) -> bool:
    """两个 (x1,y1,x2,y2) 矩形是否相交。"""
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


# 名字用游戏自己的中文表（tools/extract_names.py 从 chinese_s.po 抽的 1593 条）；
# 查不到就露 prefab 原文——谁也别装认识。
_NAME_CACHE: dict[str, str] = {}


def _load_names() -> dict[str, str]:
    names: dict[str, str] = {}
    # 1) 游戏语言表，唯一权威
    path = os.path.join(ROOT, "knowledge", "prefab_names.json")
    try:
        with open(path, encoding="utf-8") as fp:
            node = json.load(fp)
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and v.strip():
                    names[str(k).upper()] = v.strip()
    except Exception:
        pass
    # 2) 老知识库只当补充：两种形状都吃（dict 直接查 / list 逐项挑）
    path = os.path.join(ROOT, "knowledge", "game_data.json")
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        data = {}
    for bucket in ("creatures", "resources", "items", "foods"):
        node = data.get(bucket) if isinstance(data, dict) else None
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, dict):
                    cn = v.get("name") or v.get("cn")
                    if isinstance(cn, str) and cn.strip():
                        names.setdefault(str(k).upper(), cn.strip())
        elif isinstance(node, list):
            for v in node:
                if not isinstance(v, dict):
                    continue
                for idk in ("prefab", "id", "key"):
                    k = v.get(idk)
                    if isinstance(k, str):
                        cn = v.get("name") or v.get("cn")
                        if isinstance(cn, str) and cn.strip():
                            names.setdefault(k.upper(), cn.strip())
                        break
    return names


def name_of(prefab: str, hint: str | None = None) -> str:
    """框上那个名字：游戏中文名 > 知识库 > mod 上报 > prefab 原文。

    hint 是 mod 侧兜底（`STRINGS.NAMES` 里查到的显示名），留给后续版本的 mod；
    现在的 state.json 里还没有，所以主要靠表。
    """
    if not _NAME_CACHE:
        _NAME_CACHE.update(_load_names())
    key = (prefab or "").upper()
    hit = _NAME_CACHE.get(key)
    if hit:
        return hit
    if hint and hint.strip():
        return hint.strip()
    return prefab


def label_text(e: dict) -> str:
    """框上那行字。只放"玩家一眼要判断"的东西：是什么、多远、怎么动它。"""
    t = f"{name_of(e.get('prefab', '?'), e.get('name'))} {e.get('dist', 0):.1f}"
    verb = verb_of(e)
    if verb:
        t += f" ·{verb}"
    if e.get("ready") is False:
        t += " 空"
    else:
        # work 只报"要敲几下"：草/树苗/花都是 1 下，满屏"剩1"纯属噪音，
        # 只有树(15)、石头、蜂巢这种多下才值得写出来
        work = e.get("work")
        if isinstance(work, (int, float)) and work > 1:
            t += f" 剩{work:.0f}"
    if e.get("barren"):
        t += " 枯"
    if e.get("done"):
        t += " 熟"
    if e.get("cooking"):
        t += " 煮"
    return t


# 能力 → 框上的动词。cap 是 mod 逐实体实测的组件表，比 prefab 猜可靠：
# 同是树，砍/挖/锤是三个互不通用的 BufferedAction，猜错就"挥空"。
_CAP_VERB = {
    "attack": "打", "chop": "砍", "mine": "挖", "hammer": "锤",
    "pick": "采", "harvest": "收", "pickup": "捡", "eat": "吃",
    "activate": "激活", "work": "敲",
}
# 优先级 = 玩家会先想干什么：有 combat+pickable 的东西，先考虑要不要打。
_CAP_ORDER = ("attack", "chop", "mine", "hammer", "pick", "harvest",
              "pickup", "eat", "activate", "work")

# cap → mod 的真实 cmd 与参数。全部按 modmain.lua 的 handle_cmd 逐条核对过：
# 只有 goto 认 x/z，其余都是"半径内挑最近的那个"。(cmd, 默认半径, 是否需要 kind)
_CMD: dict[str, tuple[str, float, bool]] = {
    "attack": ("attack", 10, False),
    "chop": ("chop", 15, False),
    "mine": ("mine", 15, False),
    "hammer": ("hammer", 15, False),
    "pick": ("pick", 15, True),
    "pickup": ("pickup", 15, True),
    "activate": ("activate", 12, False),
}


def action_of(e: dict) -> str | None:
    caps = e.get("caps") or []
    for cap in _CAP_ORDER:
        if cap in caps:
            return cap
    return None


def verb_of(e: dict) -> str:
    cap = action_of(e)
    return _CAP_VERB.get(cap, "") if cap else ""


def howto_of(e: dict) -> str:
    """「我怎么跟它交互」——真人按键 + mod 指令两条路都写出来。

    宁可不写也不写错：harvest(浆果丛这类) mod 侧压根没有对应 cmd
    （do_gather 只认 pickable 组件），eat 是"从背包吃"不是"吃地上的"。
    """
    tags = e.get("tags") or []
    if "companion" in tags or "chester" in tags:
        return "伙伴，别打它（mod 的 attack 也会主动跳过）"
    cap = action_of(e)
    dist = e.get("dist") or 0
    if cap is None:
        if e.get("cookable"):
            return "左键丢进火堆/锅；或 cmd=cook kind=%s" % e.get("prefab", "")
        return "没有可点的动作，只能看看"
    verb = _CAP_VERB[cap]
    if cap not in _CMD:
        if cap == "harvest":
            return "左键点它收；mod 没有对应 cmd（pick 只认 pickable）"
        return "左键点它；mod 没有对应 cmd"
    cmd, radius, need_kind = _CMD[cap]
    arg = " kind=%s" % e.get("prefab", "") if need_kind else ""
    if dist > radius:
        return ("超出 cmd 半径(%g)，先 cmd=goto x=%.1f z=%.1f 再 cmd=%s%s"
                % (radius, e.get("x") or 0, e.get("z") or 0, cmd, arg))
    # attack 的判据是 hostile 标签，而 mod 只上报 companion/chester 两个标签，
    # 分不出"凶的"和"猎物"——那就把两条都给人，别让他猜。
    if cap == "attack":
        return "左键点它打；或 cmd=attack（鸟/兔这类不凶的要加 hunt=1）"
    return "左键点它%s；或 cmd=%s%s" % (verb, cmd, arg)


def edge_hint(sx: float, sy: float, w: int, h: int) -> str:
    """屏外物体的方向提示。

    进来的 (sx,sy) 已经是窗口坐标（y 向下，调用方做过 h-sy 翻转）：
    sy<0 在画面上方，该往上找；sy>h 在下方。
    """
    if sx < 0:
        return "←"
    if sx > w:
        return "→"
    if sy < 0:
        return "↑"
    if sy > h:
        return "↓"
    return "·"


# 附近列表里"怎么交互"只留最短的一截：完整 howto_of 太长，一屏摊不下。
_KEY_OF = {"attack": "左键打", "chop": "左键砍", "mine": "左键挖",
           "hammer": "左键锤", "pick": "左键采", "pickup": "左键捡",
           "harvest": "左键收", "eat": "吃", "activate": "左键用",
           "work": "左键敲"}


def verb_short(e: dict) -> str:
    """方框旁/附近列表里的动作词，两个字以内。"""
    cap = action_of(e)
    return _CAP_VERB.get(cap, "") if cap else ""


def howto_short(e: dict) -> str:
    """附近列表那截"怎么动它"：只给玩家该按的键，不给 cmd= 这种内部话。

    够不到就直说先走近——列表里所有东西都是能看见的，所以"按键"永远成立；
    只有 mod 半径不够时才需要补一句。
    """
    tags = e.get("tags") or []
    if "companion" in tags or "chester" in tags:
        return "伙伴，别动手"
    cap = action_of(e)
    if cap is None:
        return "丢火堆" if e.get("cookable") else "只能看"
    if cap == "eat":
        return "背包里吃"
    key = _KEY_OF.get(cap, "左键")
    d = e.get("dist") or 0
    if cap in _CMD and d > _CMD[cap][1]:
        return f"先走近再{key[2:]}"          # "左键采" → "先走近再采"
    return key


# ── 主类 ────────────────────────────────────────────────────────────────


def find_game_window() -> int:
    """标题含 'Starve' 的可见窗口。优先标题正好是 Don't Starve 的那个。

    ★ 必须排除我们自己的覆盖层窗口：它的标题 PlayStarveOverlay 也含
    "Starve"。游戏窗口一旦暂时不可枚举，旧逻辑会 attach 到自己身上
    （10x10 客户区），所有框都在"屏外"——看起来就是框突然全消失。
    """
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _l):
        if u32.IsWindowVisible(h):
            n = u32.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(h, buf, n + 1)
                if buf.value == OVERLAY_TITLE:
                    return True
                if WINDOW_KEYWORD.lower() in buf.value.lower():
                    found.append((h, buf.value))
        return True

    u32.EnumWindows(cb, 0)
    if not found:
        return 0
    found.sort(key=lambda kv: (kv[1].strip() != "Don't Starve", kv[1]))
    return found[0][0]


def _is_tool_window(hwnd) -> bool:
    """操作台/设置窗不是"外部遮挡"，它们在前台时覆盖层不要藏。"""
    try:
        n = u32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return False
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(hwnd, buf, n + 1)
        t = buf.value or ""
        return "AI 饥荒操作台" in t or "模型设置" in t
    except Exception:  # noqa: BLE001
        return False


def focus_game() -> int:
    """把游戏窗口提到最前。

    覆盖层是穿透 + 不抢焦点的，游戏被别的窗口盖住时，屏幕上只剩一层悬空的框
    ——看着像"画错了"。这里显式把游戏叫到前面，再等它重画一帧。
    """
    h = find_game_window()
    if not h:
        print("⚠ 没找到游戏窗口（标题含 %r）——先开游戏" % WINDOW_KEYWORD,
              file=sys.stderr)
        return 0
    # ★ 只有最小化时才 SW_RESTORE。最大化/普通窗口不能 ShowWindow(SW_RESTORE)：
    #   那会把最大化窗口还原成普通尺寸——用户点「启动标注」后游戏大小突变
    #   就是这个原因。标注层只需要读它当前的客户区，不应该改它的大小/位置。
    if u32.IsIconic(h):
        u32.ShowWindow(h, 9)      # SW_RESTORE（仅从最小化恢复）
    u32.SetForegroundWindow(h)
    time.sleep(0.6)               # 等游戏拿到焦点、把画面重画出来
    return h


class Overlay:
    def __init__(self, fps: float = 20.0, panel: bool = True,
                 guard_focus: bool = False):
        self.fps = fps
        self.panel = panel
        # 常驻标注只在游戏是前台窗口时显示。否则游戏最小化/被浏览器盖住时，
        # 置顶覆盖层会把上一帧的框画在桌面上——用户看到的就是"框一直保留"。
        self.guard_focus = guard_focus
        self._shown = False
        self.hwnd_game = 0
        self.hwnd = 0
        self.w = 0
        self.h = 0
        self._mem_dc = None
        self._bmp = None
        self._bits = None
        self._surface = None   # np view (h, w, 4) BGRA，行序自上而下
        self._font = None
        self._font_small = None
        self._frame = 0
        self._fps_seen: list[float] = []
        self._dropped_frames = 0
        self._wproc = WNDPROC(self._wndproc)
        self._cls = "PlayStarveOverlay"
        self._cache_key = None
        self._cache_at = 0.0
        self._cache_state = None
        self._boot = None
        self._cov_data = None
        self._cov_at = 0.0
        # 框要"一直显示"：解析失败/文件半写/世界暂停时都拿最后一帧有效状态兜住。
        # _state_ok 记录这一帧读到的是新鲜数据还是兜底的旧数据，顶栏据此提示。
        self._last_good = None
        self._last_good_at = 0.0
        self._state_ok = True
        self._state_why = ""
        # 世界是否在推进：坐标连续不变就说明游戏暂停/死亡/过场，不是框坏了
        self._px = None
        self._pz = None
        self._moved_at = 0.0
        self._world_note = ""
        self._dead = False
        self._gw = 0
        self._gh = 0
        # 策略层（任务/迷雾）比实体框重得多，按 TTL 缓存，不每帧重算
        self._fog = None
        self._fog_at = 0.0
        self._coast = None
        self._coast_at = 0.0
        self._pens: dict[tuple, object] = {}
        self._strat = None
        self._strat_key = None
        self._strat_at = 0.0

    # ── 窗口 ──
    def _wndproc(self, hwnd, msg, wparam, lparam):
        # 覆盖层不接受任何输入（WS_EX_TRANSPARENT 已让鼠标穿透），
        # 这里只管销毁消息，避免 DefWindowProc 把 WM_PAINT 画成不透明底。
        if msg == 0x0010:  # WM_CLOSE
            return 0
        return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def find_game(self) -> int:
        return find_game_window()

    def create(self):
        hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wproc
        wc.hInstance = hinst
        wc.hCursor = u32.LoadCursorW(None, ctypes.c_void_p(32512))
        wc.hbrBackground = None       # 必须为空：否则系统给我们刷一层不透明底色
        wc.lpszClassName = self._cls
        if not u32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err not in (1410,):     # 1410 = 类已存在，可以继续
                raise ctypes.WinError(err)
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        self.hwnd = u32.CreateWindowExW(
            ex, self._cls, OVERLAY_TITLE, WS_POPUP,
            0, 0, 10, 10, None, None, hinst, None,
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        # 不进任务栏、不被 Alt+Tab 选中（TOOLWINDOW + 无人父窗已够，这里再兜一次）
        u32.ShowWindow(self.hwnd, 8)  # SW_SHOWNA：显示但不激活
        self._shown = True

    def _ensure_surface(self, w: int, h: int):
        if self._surface is not None and w == self.w and h == self.h:
            return
        self.w, self.h = w, h
        if self._bmp:
            g32.DeleteObject(self._bmp)
        if self._mem_dc:
            g32.DeleteDC(self._mem_dc)
        screen_dc = u32.GetDC(None)
        try:
            self._mem_dc = g32.CreateCompatibleDC(screen_dc)
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h          # 负 = 自上而下，省得每帧翻转
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = BI_RGB
            ptr = ctypes.c_void_p()
            self._bmp = g32.CreateDIBSection(
                screen_dc, ctypes.byref(bmi), 0, ctypes.byref(ptr), None, 0)
            if not self._bmp or not ptr:
                raise ctypes.WinError(ctypes.get_last_error())
            g32.SelectObject(self._mem_dc, self._bmp)
            self._bits = ptr
            buf = (ctypes.c_ubyte * (w * h * 4)).from_address(ptr.value)
            self._surface = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
        finally:
            u32.ReleaseDC(None, screen_dc)

    # ── 画笔 ──
    def _fill(self, x1, y1, x2, y2, rgb):
        """实心矩形。坐标是"左上原点、y 向下"的窗口像素，调用方负责取整/裁剪。"""
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        x1 = max(0, min(self.w, x1)); x2 = max(0, min(self.w, x2))
        y1 = max(0, min(self.h, y1)); y2 = max(0, min(self.h, y2))
        if x2 <= x1 or y2 <= y1:
            return
        # 直接写 numpy：GDI 的 FillRect 每帧上千次调用太慢，而且我们本来就要
        # 过一遍 alpha，顺手在这里把颜色写进去，省掉一次 DC 往返。
        self._surface[y1:y2, x1:x2, 0] = rgb[2]
        self._surface[y1:y2, x1:x2, 1] = rgb[1]
        self._surface[y1:y2, x1:x2, 2] = rgb[0]

    def _line(self, x1, y1, x2, y2, rgb, thick=2):
        """GDI 直线。坐标是窗口像素（y 向下），越界由 DC 自动裁剪。"""
        key = (rgb, int(thick))
        pen = self._pens.get(key)
        if pen is None:
            pen = g32.CreatePen(0, int(thick),
                                rgb[2] << 16 | rgb[1] << 8 | rgb[0])
            self._pens[key] = pen
        old = g32.SelectObject(self._mem_dc, pen)
        g32.MoveToEx(self._mem_dc, int(x1), int(y1), None)
        g32.LineTo(self._mem_dc, int(x2), int(y2))
        g32.SelectObject(self._mem_dc, old)

    def _label_spot(self, x1, y1, x2, y2, tw, th, placed, w, h):
        """给标签找个没被占的位置：先框上，再框下，再框右侧，最后往上错开。

        挤成一团时宁可不写这一行（框还在、左栏列表里也有），也不让两块黑底叠字。
        """
        cand = [(x1, y1 - th - 2), (x1, y2 + 2), (x2 + 4, y1 + 4)]
        cand += [(x1, y1 - th - 2 - 11 * i) for i in range(1, 4)]
        for cx, cy in cand:
            cx = max(2, min(int(cx), max(2, w - tw - 8)))
            cy = max(2, min(int(cy), max(2, h - th - 2)))
            box = (cx, cy, cx + tw + 6, cy + th + 1)
            if not any(_hit(box, p) for p in placed):
                return cx, cy
        return None, None

    def _edge_bar(self, e, rgb, w, h):
        """屏外实体 → 窗口边界上的一条短色条（带方向箭头）。

        以前屏外实体直接进 off 列表、一根线都不画，用户看到的就是"框被清掉了"。
        其实它们只是跑到画面外，夹到边界画一条，视觉上就永远连续。
        """
        sxv = e.get("sx") or 0.0
        syv = e.get("sy") or 0.0
        # mod 的 sx/sy 是游戏分辨率下的像素（原点左下）；换成窗口像素
        kx = (w / self._gw) if getattr(self, "_gw", 0) else 1.0
        ky = (h / self._gh) if getattr(self, "_gh", 0) else 1.0
        px = sxv * kx
        py = h - syv * ky
        cx = max(3, min(w - 4, px))
        cy = max(3, min(h - 4, py))
        arm = 16
        # 判断贴哪条边：用超出的方向决定画竖条还是横条
        if px < 0 or px > w:
            x = 3 if px < 0 else w - 6
            self._fill(x, cy - arm, x + 3, cy + arm, rgb)
        elif py < 0 or py > h:
            y = 3 if py < 0 else h - 6
            self._fill(cx - arm, y, cx + arm, y + 3, rgb)
        else:
            self._fill(cx - arm, cy - 1, cx + arm, cy + 2, rgb)
        hint = e.get("_hint") or ""
        if hint:
            tw, th = self._text_size(hint, small=True)
            lx = max(2, min(cx + 8, w - tw - 8))
            ly = max(2, min(cy - th // 2, h - th - 2))
            self._text(hint, lx, ly, rgb, small=True)

    def _frame_rect(self, x1, y1, x2, y2, rgb, thick=2):
        self._fill(x1, y2 - thick, x2, y2, rgb)
        self._fill(x1, y1, x1 + thick, y2, rgb)
        self._fill(x2 - thick, y1, x2, y2, rgb)

    def _text(self, text, x, y, rgb, small=False):
        """GDI 画字。像素写进 DIB，alpha 稍后统一回填。"""
        if not hasattr(self, "_mono") or self._mono is None:
            self._mono = True
        font = self._font_small if small else self._font
        old = g32.SelectObject(self._mem_dc, font)
        g32.SetTextColor(self._mem_dc, rgb[2] << 16 | rgb[1] << 8 | rgb[0])
        g32.SetBkMode(self._mem_dc, TRANSPARENT)
        r = wt.RECT(int(x), int(y), int(x) + 4000, int(y) + 40)
        u32.DrawTextW(self._mem_dc, text, -1, ctypes.byref(r),
                      DT_LEFT | DT_TOP | DT_SINGLELINE | DT_NOPREFIX)
        g32.SelectObject(self._mem_dc, old)

    def _text_size(self, text, small=False) -> tuple[int, int]:
        font = self._font_small if small else self._font
        old = g32.SelectObject(self._mem_dc, font)
        r = wt.RECT(0, 0, 4000, 40)
        u32.DrawTextW(self._mem_dc, text, -1, ctypes.byref(r),
                      DT_LEFT | DT_TOP | DT_SINGLELINE | DT_NOPREFIX | DT_CALCRECT)
        g32.SelectObject(self._mem_dc, old)
        return r.right, r.bottom

    def _make_fonts(self):
        if self._font is not None:
            return
        # 负高度 = 字符高度。雅黑 UI 在 Win10+ 上是有的；没有就退回 Arial，
        # 中文会变方块——但至少不会什么都看不见。
        self._font = g32.CreateFontW(
            -15, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 4, 0, "Microsoft YaHei UI")
        self._font_small = g32.CreateFontW(
            -13, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Microsoft YaHei UI")

    # ── 数据 ──
    def read_state(self) -> dict | None:
        """读 state.json。20ms 内不重复解析（0.05s 档时每帧都能拿到新帧）。

        关键：mod 用 "w" 模式整文件重写，写一半被读到就是坏 JSON。以前这里
        直接 return None，那一帧就整屏空框——看起来正是"框被清理掉了"。
        现在任何读取/解析失败都退回最后一帧有效状态，并把 _state_ok 置 False，
        顶栏会标"沿用旧帧"，框一个都不会掉。
        """
        now = time.time()
        if self._cache_state is not None and now - self._cache_at < 0.02:
            return self._cache_state
        try:
            mt = os.path.getmtime(STATE)
        except OSError as exc:
            return self._stale(f"读不到 state.json（{exc.__class__.__name__}）")
        if mt == self._cache_key and self._cache_state is not None:
            self._cache_at = now
            return self._cache_state
        # mod 的写入窗口极短（实测 5 秒 4 万次读里约 57 次读到 0 字节），
        # 这里给 3 次、每次 2ms 的原地重试，让这个窗口在读侧直接消失，
        # 而不是依赖 _stale 兜底（兜底虽然不掉框，但会让数据"停一拍"）。
        st = None
        last_exc = None
        for attempt in range(3):
            try:
                with open(STATE, encoding="utf-8") as fp:
                    st = json.load(fp)
                if not isinstance(st, dict) or not st.get("entities"):
                    raise ValueError("state 不完整（无 entities）")
                break
            except Exception as exc:
                last_exc = exc
                st = None
                if attempt < 2:
                    time.sleep(0.002)
        if st is None:
            # 三次都没读到完整 JSON → 保留上一帧，绝不清屏
            return self._stale(f"解析失败：{last_exc.__class__.__name__}")
        boot = st.get("boot")
        if self._boot is not None and boot != self._boot:
            self._reset_world_view()
        self._boot = boot
        self._cache_key, self._cache_at, self._cache_state = mt, now, st
        self._last_good, self._last_good_at = st, now
        self._state_ok, self._state_why = True, ""
        return st

    def _reset_world_view(self) -> None:
        """换世界（boot 变了）时清掉上一局的渲染/雾图/海岸/策略缓存。

        不清的话：新世界刚起、mod 还没写第一帧时，overlay 会继续拿旧
        state 的实体表画框，看起来就是"上一局的框一直保留"。
        """
        self._cache_state = None
        self._cache_key = None
        self._cache_at = 0.0
        self._last_good = None
        self._last_good_at = 0.0
        self._state_ok = True
        self._state_why = ""
        self._fog = None
        self._fog_at = 0.0
        self._coast = None
        self._coast_at = 0.0
        self._strat = None
        self._strat_key = None
        self._strat_at = 0.0
        self._px = None
        self._pz = None
        self._dead = False
        self._world_note = ""

    def _stale(self, why: str):
        """拿不到新数据时的兜底：返回最后一帧有效状态。"""
        self._cache_at = time.time()
        self._state_ok = False
        self._state_why = why
        return self._last_good if self._last_good is not None else self._cache_state

    # ── 世界是否在推进 ──
    def _track_world(self, st):
        """区分"框坏了"和"世界停了"。

        注意：玩家站着不动是正常玩法，不是世界冻结——第一版用"坐标多久没变"
        判断，结果人一停下来就报"世界停住了 5s"，纯误报。真正的判据是
        **state.json 里游戏时间还走不走**（world.day/phase 与实体集合都在变），
        所以这里只看两件事：血是否归零（死亡冻结）、数据是否长时间不更新
        （由 age 判，在顶栏另一行）。坐标只用来显示"上一帧动过没有"。
        """
        now = time.time()
        p = (st or {}).get("player") or {}
        px, pz = p.get("x"), p.get("z")
        hp = p.get("health")
        dead = (isinstance(hp, (int, float)) and hp <= 0)
        self._dead = dead
        if px is None or pz is None:
            self._world_note = ""
            return
        if self._px is None or abs(px - self._px) > 1e-6 or abs(pz - self._pz) > 1e-6:
            self._px, self._pz, self._moved_at = px, pz, now
        if dead:
            self._world_note = "⚠ 玩家已死（血 0）——世界冻结在结算界面，不是框的问题"
        else:
            self._world_note = ""

    # ── 渲染 ──
    def render(self, st: dict | None, age: float):
        s = self._surface
        s[:, :, :3] = 0                     # 清成"全 0"，alpha 稍后统一回填
        self._make_fonts()
        w, h = self.w, self.h
        now_fps = self._fps()
        view = (st or {}).get("view") or {}
        ents = (st or {}).get("entities") or []
        gscr = view.get("screen") or {}
        gw, gh = int(gscr.get("w") or 0), int(gscr.get("h") or 0)
        # 屏外贴边条要用它把 mod 像素换成窗口像素
        self._gw, self._gh = gw, gh
        self._track_world(st)
        stale = age > STALE_HOLD
        if self._dead or stale:
            # 死亡屏/主菜单/游戏重启/暂停太久：旧框不能再挂在画面上。
            ents = []
            if not self._dead and not self._world_note:
                self._world_note = f"state.json 已 {age:.0f}s 未更新（等新世界/已暂停）"

        # 游戏分辨率 → 窗口像素的比例。两者不等时（游戏按 1280 渲染、
        # 窗口是 1920 物理像素）不缩放的话所有框都会错位。
        sx = (w / gw) if gw else 1.0
        sy = (h / gh) if gh else 1.0

        on, off = [], []
        k = (h / SPRITE_REF_H) if h else 1.0
        for e in ents:
            box = e.get("box")
            # 没有 box 不再静默跳过：mod 老版本、字段被截断、实体刚进视野时
            # 都可能缺。退化用 sx/sy 定位，至少画一个点，别让物体凭空消失。
            if not box or len(box) != 4:
                sx_, sy_ = e.get("sx"), e.get("sy")
                if sx_ is None or sy_ is None:
                    continue
                cx, foot = sx_ * sx, h - sy_ * sy
                bw, bh = sprite_px(e)
                bw, bh = bw * k, bh * k
                px1, px2 = cx - bw * 0.5, cx + bw * 0.5
                py1, py2 = foot - bh, foot
                e["_nobox"] = True
            else:
                x1, y1, x2, y2 = box
                # 脚底那一行 = 世界坐标投影到的地面点；框从这里往上长。
                # mod 的 y 向上；窗口的 y 向下。翻转：py = h - y。
                cx = (x1 + x2) * 0.5 * sx
                foot = h - y1 * sy
                bw, bh = sprite_px(e)
                bw, bh = bw * k, bh * k
                px1, px2 = cx - bw * 0.5, cx + bw * 0.5
                py1, py2 = foot - bh, foot
            if px2 < 0 or px1 > w or py2 < 0 or py1 > h:
                # 屏外：不画整框（画了也在窗口外），但也不丢——夹到边界画一条
                # 贴边短条 + 方向箭头，这样"框"在视觉上永远是连续的、不会凭空少一个。
                e["_hint"] = edge_hint(e.get("sx", 0) * sx, (gh - e.get("sy", 0)) * sy, w, h)
                off.append(e)
            else:
                e["_px"] = (px1, py1, px2, py2)
                e["_foot"] = (cx, foot)
                on.append(e)

        # 画的顺序：远→近，威胁最后画（压在最上面，别被草丛盖住）
        on.sort(key=lambda e: (category(e)[0] == "生物", -e.get("dist", 0)))
        placed: list[tuple[int, int, int, int]] = []
        for e in on:
            _, col = category(e)
            x1, y1, x2, y2 = e["_px"]
            self._frame_rect(x1, y1, x2, y2, col, 2)
            fx, fy = e["_foot"]
            # 脚底一道短线：框再高，也能一眼看出它到底站在哪儿
            self._fill(fx - 7, fy - 1, fx + 8, fy + 1, col)
            txt = label_text(e)
            tw, th = self._text_size(txt, small=True)
            lx, ly = self._label_spot(x1, y1, x2, y2, tw, th, placed, w, h)
            if lx is None:
                # 四周都挤满了：不再整行丢掉（那看起来就像"标注没了"），
                # 改成压在框上沿、半透黑底，字还是能读。
                lx = max(2, min(int(x1), max(2, w - tw - 8)))
                ly = max(2, min(int(y1) - th - 1, max(2, h - th - 2)))
            placed.append((lx, ly, lx + tw + 6, ly + th + 1))
            self._fill(lx, ly, lx + tw + 5, ly + th, C_LABEL_BG)
            self._text(txt, lx + 3, ly, col, small=True)

        # 屏外实体：贴着窗口边界画短条 + 方向箭头，框不会"凭空少一个"。
        for e in off:
            _, col = category(e)
            self._edge_bar(e, col, w, h)

        # 玩家：屏幕中心那个点。给个十字，方便判断"框离我多远"。
        ps = view.get("player_screen") or {}
        if not (self._dead or stale) and ps.get("x") and ps.get("y"):
            cx, cy = ps["x"] * sx, h - ps["y"] * sy
            self._fill(cx - 10, cy - 1, cx + 10, cy + 2, C_PLAYER)
            self._fill(cx - 1, cy - 10, cx + 2, cy + 10, C_PLAYER)

        # 顶栏
        self._header(st, age, now_fps, on, off, gw, gh, w, h)

        # 策略层：任务点和迷雾边界，屏内画菱形，屏外写进面板指方向
        perc = None if (self._dead or stale) else self._perceive(st, w, h)
        if perc:
            self._draw_coast(perc, w, h, gh, sx, sy)
            self._draw_goals(perc, w, h, gw, gh, sx, sy)
        if self.panel:
            self._panel(on, off, perc)

    # ── 策略层：任务 / 迷雾 / 附近有啥 ──
    STRAT_TTL = 0.35        # 策略重算间隔（秒）；goal 里要跑迷雾 BFS，不能每帧跑

    def _perceive(self, st, w, h):
        """把感知层+策略层接到一起，回答四件事：去哪儿、附近有啥、怎么交互、迷雾还剩多少。

        返回 dict（sm/tasks/primary/frontier/fstats/note），失败时对应键为 None。
        """
        if not st or G is None:
            return None
        now = time.time()

        # fog.json 是 mod 低频写的，按 TTL 触发 load()，它内部按 mtime 判重
        if self._fog is None and Fog is not None:
            try:
                self._fog = Fog(EXCHANGE)   # Fog() 不传根目录就只认 None → 永远不可用
            except Exception:
                self._fog = None
        if self._fog is not None and (now - self._fog_at) >= self.STRAT_TTL:
            try:
                self._fog.load()
            except Exception:
                pass
            self._fog_at = now

        # coast.json 是 mod 5Hz 写的局部细网格，按自己的 TTL 读
        if self._coast is None and Coast is not None:
            try:
                self._coast = Coast(EXCHANGE)
            except Exception:
                self._coast = None
        if self._coast is not None and (now - self._coast_at) >= 0.2:
            try:
                self._coast.load()
            except Exception:
                pass
            self._coast_at = now

        # 新世界 boot 之后的雾图/海岸才算数。上一局的文件还在盘上时，
        # mtime 会早于新 boot；直接拒绝，等 mod 写出新数据。
        boot = float(st.get("boot") or 0)
        tol = 2.0
        fog_fresh = bool(
            self._fog is not None and self._fog.ok
            and (not boot or getattr(self._fog, "mtime", 0.0) >= boot - tol))
        coast_fresh = bool(
            self._coast is not None and self._coast.ok and self._coast.usable(now)
            and (not boot or getattr(self._coast, "mtime", 0.0) >= boot - tol))

        key = (st.get("ts"), boot, getattr(self._fog, "mtime", None),
               getattr(self._coast, "mtime", None), w, h)
        if (self._strat is not None and self._strat_key == key
                and (now - self._strat_at) < self.STRAT_TTL):
            return self._strat

        fog_reason = getattr(self._fog, "reason", "") if self._fog else "未启用"
        if self._fog is not None and self._fog.ok and not fog_fresh:
            fog_reason = "上一局的雾图（boot 不匹配）"
        coast_reason = getattr(self._coast, "reason", "") if self._coast else "未启用"
        if self._coast is not None and self._coast.ok and not coast_fresh:
            coast_reason = "上一局的海岸（boot 不匹配）"
        perc = {"sm": None, "tasks": [], "primary": None, "note": "",
                "frontier": None, "fstats": None,
                "fog_ok": fog_fresh, "fog_reason": fog_reason,
                "coast_ok": coast_fresh, "coast_reason": coast_reason,
                "coast_stats": None, "coast_segments": [], "coast_loops": [],
                "coast_near": None, "far_sea": None, "coast_hint": "",
                "coverage": None}

        # 覆盖地图：coast_mission 写的 visited/target；只认本局的 boot
        if now - self._cov_at >= 0.5:
            try:
                with open(COVERAGE, encoding="utf-8") as fp:
                    d = json.load(fp)
                if int(d.get("boot") or 0) == int(st.get("boot") or 0):
                    self._cov_data = d
                else:
                    self._cov_data = None
            except Exception:
                self._cov_data = None
            self._cov_at = now
        perc["coverage"] = self._cov_data

        ents = st.get("entities") or []
        view = st.get("view") or {}
        if ScreenMap is not None:
            try:
                perc["sm"] = ScreenMap().fit(ents, view.get("player_screen"))
            except Exception as exc:
                perc["note"] = f"投影拟合失败：{exc}"

        try:
            strat = G.compute(st, self._fog if fog_fresh else None)
            perc["tasks"] = strat.get("tasks") or []
            perc["primary"] = strat.get("primary")
            if not perc["note"]:
                perc["note"] = strat.get("note") or ""
        except Exception as exc:
            perc["note"] = f"策略层出错：{exc}"

        p = st.get("player") or {}
        if fog_fresh:
            try:
                perc["fstats"] = self._fog.stats()
                perc["frontier"] = self._fog.nearest_frontier(
                    float(p.get("x") or 0.0), float(p.get("z") or 0.0))
            except Exception:
                pass

        px = float(p.get("x") or 0.0)
        pz = float(p.get("z") or 0.0)
        if coast_fresh:
            try:
                perc["coast_stats"] = self._coast.stats()
                perc["coast_segments"] = self._coast.segments()
                perc["coast_loops"] = self._coast.smoothed_contours(2)
                perc["coast_near"] = self._coast.nearest_sea(px, pz)
            except Exception as exc:  # noqa: BLE001
                perc["coast_reason"] = f"海岸几何失败：{exc}"
        if fog_fresh:
            try:
                # 全图粗地形：玩家还在内陆时也能指出海的方向
                perc["far_sea"] = self._fog.nearest_sea(px, pz)
            except Exception:
                pass

        self._strat, self._strat_key, self._strat_at = perc, key, now
        return perc

    def _clip(self, txt: str, maxw: float, small: bool = True) -> str:
        """把一行字截到 maxw 像素内，超出加省略号。"""
        if self._text_size(txt, small)[0] <= maxw:
            return txt
        lo = 0
        for i in range(len(txt), 0, -1):
            if self._text_size(txt[:i] + "…", small)[0] <= maxw:
                lo = i
                break
        return txt[:lo] + "…"

    def _point_marker(self, px, py, w, h, col, txt) -> bool:
        """在 (px,py) 标一个菱形 + 一行字，用于任务点和迷雾边界。"""
        cx, cy = int(px), int(py)
        if cx < -60 or cx > w + 60 or cy < -60 or cy > h + 60:
            return False
        for i in range(7):        # 菱形，和实体的矩形框区分开
            row = 6 - i
            self._fill(cx - i, cy - row, cx + i + 1, cy - row + 1, col)
            self._fill(cx - i, cy + row, cx + i + 1, cy + row + 1, col)
        tw, th = self._text_size(txt, small=True)
        lx = cx + 10
        if lx + tw + 6 > w:
            lx = cx - tw - 14
        ly = min(max(0, cy - th // 2), h - th - 2)
        self._fill(lx - 2, ly - 1, lx + tw + 4, ly + th + 1, C_LABEL_BG)
        self._text(txt, lx, ly, col, small=True)
        return True

    def _draw_coast(self, perc, w, h, gh, sx, sy):
        """把海岸线段投到屏幕。画面内的画线，最近的"海"给菱形/贴边方向。"""
        perc["coast_hint"] = ""
        sm = perc.get("sm")
        if sm is None or not sm.ok:
            return

        def win(x, z):
            p = sm.project(float(x), float(z))
            if p is None:
                return None
            return p[0] * sx, (gh - p[1]) * sy

        for loop in (perc.get("coast_loops") or []):
            for i in range(len(loop) - 1):
                (x1, z1), (x2, z2) = loop[i], loop[i + 1]
                p1 = win(x1, z1)
                p2 = win(x2, z2)
                if p1 is None or p2 is None:
                    continue
                ax, ay = p1
                bx, by = p2
                if (max(ax, bx) < 0 or min(ax, bx) > w
                        or max(ay, by) < 0 or min(ay, by) > h):
                    continue
                self._line(ax, ay, bx, by, C_COAST_DARK, 5)
                self._line(ax, ay, bx, by, C_COAST, 2)

        near = perc.get("coast_near") or perc.get("far_sea")
        if near is not None:
            p = win(near[0], near[1])
            if p is not None:
                px, py = p
                if 0 <= px <= w and 0 <= py <= h:
                    self._point_marker(px, py, w, h, C_COAST,
                                       f"海 {near[2]:.0f}格")
                    perc["coast_hint"] = "画面内"
                else:
                    perc["coast_hint"] = edge_hint(px, py, w, h)

    def _draw_goals(self, perc, w, h, gw, gh, sx, sy):
        """任务点/迷雾边界投到屏幕上：画面内的画菱形，画面外的只记方向。

        方向记进 perc["task_hint"]/["fog_hint"]，面板拿它拼"←12格"这类指路。
        """
        sm = perc.get("sm")
        perc["task_hint"] = perc["fog_hint"] = ""

        def win(x, z):
            if sm is None or not sm.ok:
                return None
            p = sm.project(float(x), float(z))
            if p is None:
                return None
            return p[0] * sx, (gh - p[1]) * sy       # 游戏像素(y上) → 窗口像素(y下)

        def place(x, z, col, txt):
            p = win(x, z)
            if p is None:
                return ""
            px, py = p
            if 0 <= px <= w and 0 <= py <= h:
                self._point_marker(px, py, w, h, col, txt)
                return "画面内"
            return edge_hint(px, py, w, h)

        prim, fr = perc.get("primary"), perc.get("frontier")
        if prim and prim.get("x") is not None:
            d = prim.get("dist")
            txt = f"▶ {prim['label']}" + (f" {d:.0f}格" if d else "")
            perc["task_hint"] = place(prim["x"], prim["z"], C_TASK, txt)
        if fr:
            perc["fog_hint"] = place(fr[0], fr[1], C_FOG_FRONTIER, f"迷雾 {fr[2]:.0f}格")

    def _header(self, st, age, fps, on, off, gw, gh, w, h):
        view = (st or {}).get("view") or {}
        world = (st or {}).get("world") or {}
        p = (st or {}).get("player") or {}
        day = world.get("day") or world.get("day_count") or "?"
        phase = world.get("phase") or ""
        total = view.get("total", 0)
        trim = view.get("trimmed")
        cut = view.get("cut")

        l1 = f"视野 {gw}×{gh} → {w}×{h}   帧率 {fps:4.1f}"
        if not st:
            l1 = f"等 state.json …（{age:.1f}s 前）"
        elif age > 3:
            l1 = f"⚠ state.json 已 {age:.1f}s 未更新（世界在载入/暂停？）"

        l2 = (f"画面内 {len(on)}   屏外 {len(off)}   采样 {total}"
              f"   数据 {age:.1f}s前"
              f"{'  ⚠截断' if trim else ''}{'  ⚠上限' if cut else ''}")
        l3 = (f"第{day}天 {phase}   玩家 ({p.get('x', 0):.1f}, {p.get('z', 0):.1f})"
              f"   饥饿 {p.get('hunger', 0):.0f} 理智 {p.get('sanity', 0):.0f}"
              f" 血 {p.get('health', 0):.0f}")
        l4 = "🔴威胁 🟢资源 🟡掉落 ⚪其他 🔵我"

        lines = [(l1, C_HEAD_TX), (l2, C_HEAD_TX), (l3, C_HEAD_DIM), (l4, C_HEAD_DIM)]
        # 数据断了 / 世界停了，都直接写出来：框一个都没掉，掉的是世界在不在动
        note = getattr(self, "_world_note", "")
        if not getattr(self, "_state_ok", True):
            note = f"⚠ {self._state_why}——沿用上一帧，框不清空"
        if note:
            lines.insert(1, (note, C_WARN))
        pad = 8
        sizes = [self._text_size(t, small=True) for t, _ in lines]
        bw = max(s[0] for s in sizes) + pad * 2
        bh = sum(s[1] for s in sizes) + pad * 2 + 3 * (len(lines) - 1)
        self._fill(0, 0, bw, bh, C_HEAD_BG)
        self._head_h = bh          # 下面的面板要接着它往下排，别压住
        y = pad
        for (txt, col), (tw, th) in zip(lines, sizes):
            self._text(txt, pad, y, col, small=True)
            y += th + 3

    def _block(self, x0, y0, pw, title, rows, bar=C_HEAD_DIM):
        """一个带标题的小块，rows=[(文字,颜色)]。返回块底边的 y。"""
        pad = 8
        th = self._text_size(title, small=True)[1]
        sizes = [self._text_size(t, small=True) for t, _ in rows]
        bh = pad + th + 4 + sum(s[1] + 2 for s in sizes) + pad - 2
        self._fill(x0, y0, x0 + pw, y0 + bh, C_PANEL_BG)
        self._fill(x0, y0, x0 + 3, y0 + bh, bar)       # 左侧色条：区分是哪一块
        self._text(title, x0 + pad, y0 + pad - 2, C_HEAD_TX, small=True)
        y = y0 + pad - 2 + th + 4
        for (txt, col), (tw, sh) in zip(rows, sizes):
            self._text(txt, x0 + pad + 4, y, col, small=True)
            y += sh + 2
        return y0 + bh

    def _panel(self, on, off, perc=None):
        """左面板：任务在哪 / 附近有啥 / 怎么交互 / 迷雾还剩多少 / 屏外目标。"""
        perc = perc or {}
        w, h = self.w, self.h
        pw = 272
        x0 = 12
        inner = pw - 8 - 4 - 8
        # 贴左边、顶栏下面。右边是小地图，盖上去等于把玩家最常用的
        # 那张图糊掉——信息要加，不能抢。
        y = getattr(self, "_head_h", 100) + 8

        # ① 该去哪儿：策略层排好序的任务，第一行就是现在该干的事
        tasks = perc.get("tasks") or []
        prim = perc.get("primary")
        rows = []
        if prim:
            d = prim.get("dist")
            line = f"▶ {prim['label']}" + (f" {d:.0f}格" if d else "")
            hint = perc.get("task_hint") or ""
            rows.append((self._clip(f"{line}  {hint}".strip(), inner), C_TASK))
            for t in tasks:
                if t is prim or not t.get("label"):
                    continue
                d2 = t.get("dist")
                rows.append((self._clip("  " + t["label"] + (f" {d2:.0f}格" if d2 else ""),
                                        inner), C_HEAD_TX))
                if len(rows) >= 3:
                    break
        else:
            rows.append((self._clip(perc.get("note") or "策略层还没给目标", inner), C_HEAD_DIM))
        y = self._block(x0, y, pw, f"现在该干什么（{len(tasks)} 项）", rows, C_TASK) + 6

        # ② 跟前都有啥、③ 怎么动它们：一屏内按距离排，交互提示直接跟在后面
        near = sorted(on, key=lambda e: e.get("dist", 999))[:9]
        if near:
            rows = []
            for e in near:
                nm = name_of(e.get("prefab", "?"), e.get("name"))
                d = e.get("dist") or 0
                tail = " 熟" if e.get("cooking") else (" 空" if e.get("ready") is False else "")
                rows.append((self._clip(f"{nm} {d:.1f}格  {howto_short(e)}{tail}", inner),
                             category(e)[1]))
            y = self._block(x0, y, pw, f"旁边有什么（画面内 {len(on)} 个）", rows) + 6
        else:
            y = self._block(x0, y, pw, "旁边有什么", [("画面内没有东西在动", C_HEAD_DIM)]) + 6

        # ④ 迷雾：还有多少没去过、往哪个方向最近
        if perc.get("fog_ok"):
            fs = perc.get("fstats") or {}
            fr = perc.get("frontier")
            rows = []
            if fs:
                rows.append((f"陆地已探 {fs.get('coverage_pct', 0):.0f}%   "
                             f"未探 {fs.get('unknown', 0)} 格", C_HEAD_TX))
                rows.append((f"边界 {fs.get('frontier', 0)} 处（已探陆地挨着黑的地方）",
                             C_HEAD_DIM))
            if fr:
                rows.append((f"最近边界 {fr[2]:.0f}格 {perc.get('fog_hint', '')}",
                             C_FOG_FRONTIER))
            cov = perc.get("coverage")
            if cov:
                rows.append((f"覆盖 {cov.get('pct', 0):.1f}% · 未走 "
                             f"{cov.get('unvisited', 0)} 格", C_HEAD_TX))
            y = self._block(x0, y, pw, "迷雾", rows, C_FOG_FRONTIER) + 6
        else:
            y = self._block(x0, y, pw, "迷雾",
                            [(self._clip(f"不可用：{perc.get('fog_reason') or '?'}", inner),
                              C_WARN)], C_FOG_FRONTIER) + 6

        # ④.5 海岸线：本地细网格 + 全图粗地形的最近海方向
        loops = perc.get("coast_loops") or []
        cs = perc.get("coast_stats") or {}
        near = perc.get("coast_near") or perc.get("far_sea")
        if perc.get("coast_ok") or near is not None:
            rows = []
            nseg = sum(max(0, len(p) - 1) for p in loops)
            if loops:
                rows.append((f"海 {cs.get('sea', 0)} 格 · 未知 {cs.get('unknown', 0)} 格",
                             C_HEAD_TX))
                rows.append((f"海岸线 {nseg} 段（平滑）", C_COAST))
            else:
                rows.append((f"本地 ±16 格内还没有海（海 {cs.get('sea', 0)} 格）",
                             C_HEAD_DIM))
            if near is not None:
                rows.append((f"最近海 {near[2]:.0f}格 {perc.get('coast_hint', '')}",
                             C_COAST))
            else:
                rows.append(("全图地形还在补全…", C_HEAD_DIM))
            y = self._block(x0, y, pw, "海岸线", rows, C_COAST) + 6
        else:
            y = self._block(x0, y, pw, "海岸线",
                            [(self._clip(f"不可用：{perc.get('coast_reason') or '?'}", inner),
                              C_WARN)], C_COAST) + 6

        # ⑤ 屏外目标：远处的东西不在框里，但方向得给出来
        rows = sorted(off, key=lambda e: e.get("dist", 999))[:8]
        if rows:
            rub = [(self._clip(f"{e['_hint']} {label_text(e)}", inner), category(e)[1])
                   for e in rows]
            self._block(x0, y, pw, f"画面外 {len(off)} 个（近→远）", rub)

    # ── 提交 ──
    def _commit(self, x: int, y: int):
        s = self._surface
        # alpha 回填：画过的像素（RGB 有非零）→ 255，其余 → 0（透明）。
        # 这条规则意味着"纯黑"等于"没画"，所以调色板里没有纯黑。
        s[:, :, 3] = np.where(s[:, :, :3].any(axis=2), 255, 0)
        pt_dst = wt.POINT(x, y)
        size = wt.SIZE(self.w, self.h)
        pt_src = wt.POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        ok = u32.UpdateLayeredWindow(
            self.hwnd, None, ctypes.byref(pt_dst), ctypes.byref(size),
            self._mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
        )
        if not ok:
            self._dropped_frames += 1

    def _fps(self) -> float:
        self._frame += 1
        t = time.time()
        self._fps_seen.append(t)
        if len(self._fps_seen) > 40:
            self._fps_seen.pop(0)
        if len(self._fps_seen) < 2:
            return 0.0
        dt = self._fps_seen[-1] - self._fps_seen[0]
        return (len(self._fps_seen) - 1) / dt if dt > 0 else 0.0

    # ── 生命周期 ──
    def attach_game(self):
        """返回游戏客户区在屏幕上的 (左, 上)。窗口没了就返回 (None, None)。

        注意不能拿 x < 0 当"消失"的判据：无边框全屏窗口的客户区左沿本来就是
        负的（-8 边框 → 客户区 -1），那样一进循环就会误判成窗口关掉了。
        """
        self.hwnd_game = self.find_game()
        if not self.hwnd_game:
            return None, None
        r = wt.RECT()
        if not u32.GetClientRect(self.hwnd_game, ctypes.byref(r)):
            return None, None
        pt = wt.POINT(0, 0)
        u32.ClientToScreen(self.hwnd_game, ctypes.byref(pt))
        return pt.x, pt.y

    def run(self, frames: int = 0, shot: str | None = None,
            shot_every: float = 0.0, shot_dir: str | None = None):
        # ── 常驻模式 ──────────────────────────────────────────────
        # frames == 0 表示"一直画"（操作台就是这么拉起来的）。
        # 以前这条路径有两个自己退出的点，用户看到的现象就是"框转瞬即逝"：
        #   1) 启动时游戏还没开 → return 2，进程直接没了；
        #   2) 运行中窗口句柄变了（重开游戏）→ return 3，进程又没了。
        # 常驻模式下这两处都改成等，进程活着框就一直有人画。
        # 带 --frames N 的自检/连拍脚本行为不变，跑满仍会退出。
        resident = not frames
        self.create()
        if not self.find_game():
            if not resident:
                print(f"没找到标题含 {WINDOW_KEYWORD!r} 的窗口——先开游戏", file=sys.stderr)
                return 2
            print("等游戏窗口出现……（常驻模式，不会退出）", file=sys.stderr, flush=True)
            while not self.find_game():
                self._pump()
                time.sleep(0.4)
            print("游戏窗口出现了，开始标注", file=sys.stderr, flush=True)
        period = 1.0 / max(1.0, self.fps)
        n = 0
        last = 0.0
        next_shot = 0.0
        seq = 0
        last_pos = (0, 0)
        lost_at = 0.0
        try:
            while True:
                t0 = time.time()
                x, y = self.attach_game()
                if x is None:
                    if not resident:
                        print("游戏窗口不见了，退出", file=sys.stderr)
                        return 3
                    # 常驻：窗口短暂抖动（过场/切全屏/重开）时不要把框瞬间清空，
                    # 先保留最后一帧；超过宽限期才擦成全透明，别让框悬空挂在桌面。
                    if lost_at <= 0:
                        lost_at = time.time()
                    if time.time() - lost_at >= WINDOW_LOST_GRACE:
                        try:
                            if self._surface is not None:
                                self._surface[:] = 0
                                self._commit(last_pos[0], last_pos[1])
                        except Exception:
                            pass
                    self._pump()
                    time.sleep(0.2)
                    continue
                lost_at = 0.0
                last_pos = (x, y)
                # 游戏在后台/最小化时隐藏覆盖层：topmost 的框不能挂在浏览器上。
                # 但操作台自己的窗口在前台时要保留——点「开始 AI」焦点在面板上，
                # 不能因此把框藏掉。
                if (self.guard_focus
                        and u32.GetForegroundWindow() != self.hwnd_game
                        and not _is_tool_window(u32.GetForegroundWindow())):
                    if self._shown:
                        u32.ShowWindow(self.hwnd, 0)   # SW_HIDE
                        self._shown = False
                    self._pump()
                    time.sleep(0.15)
                    continue
                if not self._shown:
                    u32.ShowWindow(self.hwnd, 8)       # SW_SHOWNA
                    self._shown = True
                r = wt.RECT()
                u32.GetClientRect(self.hwnd_game, ctypes.byref(r))
                cw, ch = r.right, r.bottom     # DPI aware → 物理像素
                if cw <= 0 or ch <= 0:
                    time.sleep(0.2)
                    continue
                self._ensure_surface(cw, ch)
                st = self.read_state()
                # 用"最后一次成功解析到新帧"的时间算新鲜度。
                # 不能用 state.ts：那是 os.time() 的整秒值，15Hz 写盘也会
                # 显示成 0~1s，看起来像"数据很旧"，误导实时性判断。
                age = 9e9
                if self._last_good is not None:
                    age = time.time() - self._last_good_at
                # 死亡 / 主菜单 / 暂停太久：整层隐藏，别让上一帧的框和面板
                # 挂在死亡屏或桌面上。新世界第一帧到了会自动再显示。
                _p = (st or {}).get("player") or {}
                _dead = bool(st) and float(_p.get("health") or 0) <= 0
                if _dead or age > STALE_HOLD:
                    if self._shown:
                        u32.ShowWindow(self.hwnd, 0)   # SW_HIDE
                        self._shown = False
                    self._pump()
                    time.sleep(0.1)
                    continue
                if not self._shown:
                    u32.ShowWindow(self.hwnd, 8)       # SW_SHOWNA
                    self._shown = True
                self.render(st, age)
                self._commit(x, y)
                self._pump()
                n += 1
                # 连拍：每 shot_every 秒存一张，用来看"人走动时框是否连续"。
                if shot_dir and shot_every > 0 and time.time() >= next_shot:
                    next_shot = time.time() + shot_every
                    seq += 1
                    path = os.path.join(shot_dir, f"f{seq:03d}.png")
                    try:
                        self._save_shot(x, y, cw, ch, path)
                    except Exception as exc:
                        print(f"连拍失败：{exc}", file=sys.stderr)
                if frames and n >= frames:
                    if shot:
                        self._save_shot(x, y, cw, ch, shot)
                    return 0
                if n % 40 == 0:
                    print(f"[{datetime.now():%H:%M:%S}] {self._fps():.1f} fps  "
                          f"client={cw}x{ch}@{x},{y}  state_age={age:.1f}s", flush=True)
                sleep = period - (time.time() - t0)
                if sleep > 0:
                    time.sleep(sleep)
                last = time.time()
        except KeyboardInterrupt:
            return 0
        finally:
            try:
                u32.DestroyWindow(self.hwnd)
            except Exception:
                pass

    def _pump(self):
        msg = wt.MSG()
        while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            if msg.message == 0x0012:   # WM_QUIT
                return
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def _save_shot(self, x, y, w, h, path):
        """把屏幕这块（含 overlay）抓下来存 PNG，用来核对框画得对不对。

        注意：抓的是系统桌面（DWM 合成后的结果），不是 PrintWindow——
        覆盖层不是游戏的一部分，PrintWindow 抓不到它。
        """
        from PIL import Image

        screen_dc = u32.GetDC(None)
        try:
            mem = g32.CreateCompatibleDC(screen_dc)
            bmp = g32.CreateCompatibleBitmap(screen_dc, w, h)
            g32.SelectObject(mem, bmp)
            g32.BitBlt(mem, 0, 0, w, h, screen_dc, x, y, 0x00CC0020)
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            buf = ctypes.create_string_buffer(w * h * 4)
            g32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)
            # GetDIBits 给的是 BGRA（小端 32bpp），PIL 要 RGB。
            # 直接 [:, :, :3] 会把红蓝互换——图能存下来，但颜色是错的，
            # 绿框会变成"红蓝反着"的怪色，按调色板数像素就一个也数不到。
            arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, 2::-1]
            Image.fromarray(arr).save(path)   # PIL 收 RGB，出来就是正色
            print(f"已存 {path}  ({w}x{h} @ {x},{y})")
        finally:
            u32.ReleaseDC(None, screen_dc)


def print_screen():
    """不开窗，只把"画面里能看到的"打成表。调参时看这个比看屏幕快。"""
    try:
        with open(STATE, encoding="utf-8") as fp:
            st = json.load(fp)
    except Exception as exc:
        print(f"读不到 state.json: {exc}")
        return 1
    try:
        age = time.time() - os.path.getmtime(STATE)
    except OSError:
        age = 9e9
    view = st.get("view") or {}
    g = view.get("screen") or {}
    cw, ch = int(g.get("w") or 0), int(g.get("h") or 0)
    print(f"state age={age:.1f}s  游戏分辨率={cw}x{ch}  采样={view.get('total')}")
    rows = []
    for e in st.get("entities") or []:
        if not e.get("box"):
            continue
        x1, y1, x2, y2 = e["box"]
        inside = not (x2 < 0 or x1 > cw or y2 < 0 or y1 > ch)
        rows.append((inside, e.get("dist", 0), e))
    rows.sort(key=lambda r: (not r[0], r[1]))
    for inside, dist, e in rows:
        cat, _ = category(e)
        tag = "内" if inside else "外" + edge_hint(e.get("sx") or 0, e.get("sy") or 0, cw, ch)
        box = ",".join(f"{v:.0f}" for v in e["box"])
        print(f"  {tag} {dist:6.2f}  {cat}  {label_text(e):<22} box=[{box}]")
    return 0


def set_sampling(seconds: float | None) -> None:
    """把 mod 的采样间隔改掉。覆盖层要"人不动也能实时看"，2 秒一帧太糊。

    走文件桥：cmd.json 写一行 key=value，mod 每 0.5 秒轮询一次。
    seconds 为 None 表示不改。
    """
    if seconds is None:
        return
    try:
        sys.path.insert(0, ROOT)
        from agent.bridge import FileBridge

        br = FileBridge(EXCHANGE)
        br.send("sample", v=f"{seconds:g}")   # mod 读的是 c.v，不是 y
        print(f"采样间隔 → {seconds:g}s")
    except Exception as exc:      # 桥不通不该拦住覆盖层本身
        print(f"⚠ 改采样失败（{exc}），沿用 mod 里的默认值")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Don't Starve 画面覆盖层")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--no-panel", action="store_true")
    ap.add_argument("--frames", type=int, default=0, help="跑 N 帧后退出（自检）")
    ap.add_argument("--shot", default=None, help="退出前把屏幕区域存成 PNG")
    ap.add_argument("--burst", type=float, default=0.0,
                    help="每 N 秒连拍一张到 --burst-dir（用来看移动时框是否连续）")
    ap.add_argument("--burst-dir", default=None, help="连拍输出目录")
    ap.add_argument("--print", dest="do_print", action="store_true")
    ap.add_argument("--sample", type=float, default=0.25,
                    help="采样间隔秒（默认 0.25，覆盖层要跟手）")
    ap.add_argument("--no-sample", action="store_true", help="不动 mod 的采样间隔")
    ap.add_argument("--restore-sample", type=float, default=2.0,
                    help="退出时还原成多少秒（mod 出厂默认 2.0）")
    ap.add_argument("--focus", action="store_true",
                    help="启动前把游戏窗口切到最前（覆盖层是穿透的，游戏在后台就只剩一层空框）")
    a = ap.parse_args(argv)
    if a.do_print:
        return print_screen()
    if a.focus:
        focus_game()
    set_sampling(None if a.no_sample else a.sample)
    ov = Overlay(fps=a.fps, panel=not a.no_panel,
                 guard_focus=(a.frames == 0 and a.shot is None))
    try:
        return ov.run(frames=a.frames, shot=a.shot,
                      shot_every=a.burst, shot_dir=a.burst_dir)
    finally:
        if not a.no_sample:
            set_sampling(a.restore_sample)


if __name__ == "__main__":
    sys.exit(main())
