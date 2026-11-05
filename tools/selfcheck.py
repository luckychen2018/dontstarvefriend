"""10 分钟自我校准的观测端（二元性：只观察，不控制）。

AI（分析体）每 10 分钟跑一次本工具，拿到：
  - logs/selfcheck/latest.png   当前屏幕截图（含右上角小地图迷雾）
  - logs/selfcheck/latest.md    人/AI 可读的校准报告
  - logs/selfcheck/latest.json  机器可读指标
  - logs/selfcheck/trend.jsonl  每次一行，看指标随时间的变化

对照的目标由用户锁定：**① 围着海绕一圈；② 找到猪王建家**。
小人的控制始终由本地 drive 策略做，本工具一行控制代码都不碰。

用法: python tools/selfcheck.py
"""
from __future__ import annotations

import ctypes
import json
import math
import re
import struct
import sys
import time
import zlib
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
try:
    from bridge import GAME_MOD_DIR
    MOD = Path(GAME_MOD_DIR)
except Exception:  # noqa: BLE001 - 自检工具不能因为 import 失败就废掉
    MOD = Path(r"C:/Program Files (x86)/Steam/steamapps/common/dont_starve/mods/aiprobe")

OUT = ROOT / "logs" / "selfcheck"
OUT.mkdir(parents=True, exist_ok=True)
LATEST_PNG = OUT / "latest.png"
LATEST_MD = OUT / "latest.md"
LATEST_JSON = OUT / "latest.json"
TREND = OUT / "trend.jsonl"

# 截图缩到屏幕的一半，PNG 通常 1~2MB；固定文件名覆盖，不堆积大文件。
SCALE = 2


def capture(path: Path) -> tuple[bool, str]:
    """纯 ctypes/GDI 截屏写 PNG，不依赖 PIL（环境里没装）。"""
    try:
        u, g = ctypes.windll.user32, ctypes.windll.gdi32
        try:
            u.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass
        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        w, h = max(1, sw // SCALE), max(1, sh // SCALE)
        hdc = u.GetDC(0)
        mem = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        g.SelectObject(mem, bmp)
        g.SetStretchBltMode(mem, 3)
        g.StretchBlt(mem, 0, 0, w, h, hdc, 0, 0, sw, sh, 0x00CC0020)

        class BIH(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bi = BIH()
        bi.biSize = ctypes.sizeof(BIH)
        bi.biWidth, bi.biHeight = w, h
        bi.biPlanes, bi.biBitCount, bi.biCompression = 1, 32, 0
        buf = ctypes.create_string_buffer(w * h * 4)
        g.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
        data = buf.raw
        rows = []
        for y in range(h):
            row = data[(h - 1 - y) * w * 4:(h - y) * w * 4]
            # BGRA -> RGB，DIB 是自下而上，翻成 PNG 的自上而下
            rows.append(b"\x00" + bytes(
                v for i in range(0, w * 4, 4)
                for v in (row[i + 2], row[i + 1], row[i])
            ))

        def chunk(tag: bytes, payload: bytes) -> bytes:
            return (struct.pack(">I", len(payload)) + tag + payload
                    + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

        png = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"".join(rows), 6))
               + chunk(b"IEND", b""))
        path.write_bytes(png)
        g.DeleteObject(bmp)
        g.DeleteDC(mem)
        u.ReleaseDC(0, hdc)
        return True, f"{w}x{h}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def read_state() -> dict:
    try:
        return json.loads((MOD / "state.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def latest_life_log() -> Path | None:
    try:
        fs = sorted((ROOT / "logs" / "lives").glob("*.log"),
                    key=lambda p: p.stat().st_mtime)
        return fs[-1] if fs else None
    except Exception:  # noqa: BLE001
        return None


POS = re.compile(
    r"D\d+\s+(?:day|dusk|night)\s+\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)\)"
)


def movement(log: Path | None, limit: int = 80) -> dict:
    """从每世独立日志里提坐标，量化『左走右走』。"""
    out = {"samples": 0, "distance": 0.0, "net": 0.0,
           "efficiency": None, "turn_rate": None, "start": None, "end": None,
           "span_x": 0.0, "span_z": 0.0}
    if log is None:
        return out
    try:
        pts = []
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            for m in POS.finditer(line):
                pts.append((float(m.group(1)), float(m.group(2))))
        pts = pts[-limit:]
        if len(pts) < 4:
            # 热重启（改 Python 策略会触发）会新建一份每世日志，刚重启时
            # 样本不够、移动指标会突然变 null。回退到最近一份够长的日志，
            # 保证 10 分钟节拍上的趋势曲线不断档。
            try:
                fs = sorted((ROOT / "logs" / "lives").glob("*.log"),
                            key=lambda p: p.stat().st_mtime, reverse=True)
                for older in fs[:4]:
                    if older == log:
                        continue
                    older_pts = [
                        (float(m.group(1)), float(m.group(2)))
                        for line in older.read_text(encoding="utf-8",
                                                    errors="replace").splitlines()
                        for m in POS.finditer(line)
                    ]
                    if len(older_pts) >= 4:
                        pts = older_pts[-limit:]
                        break
            except Exception:  # noqa: BLE001
                pass
        if len(pts) < 4:
            return out
        segs = []
        for (x1, z1), (x2, z2) in zip(pts, pts[1:]):
            d = math.hypot(x2 - x1, z2 - z1)
            if 0.5 < d < 200:
                segs.append((math.atan2(z2 - z1, x2 - x1), d))
        total = sum(d for _, d in segs)
        net = math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
        turns = sum(
            1 for (a1, _), (a2, _) in zip(segs, segs[1:])
            if abs((a2 - a1 + math.pi) % (2 * math.pi) - math.pi) > 2.1  # >120°
        )
        out.update({
            "samples": len(pts),
            "distance": round(total, 1),
            "net": round(net, 1),
            "efficiency": round(net / total * 100, 1) if total else None,
            "turn_rate": round(turns / max(len(segs) - 1, 1) * 100, 1),
            "start": list(pts[0]), "end": list(pts[-1]),
            "span_x": round(max(p[0] for p in pts) - min(p[0] for p in pts), 1),
            "span_z": round(max(p[1] for p in pts) - min(p[1] for p in pts), 1),
        })
    except Exception:  # noqa: BLE001
        pass
    return out


def circuit(window: int = 60) -> dict:
    """从 explore_trace.jsonl 算『绕了多大一圈』。

    绕海岸的判据不是净位移（绕圈本来就回到起点），而是**方向累计转角**：
    一直朝同一侧转，转满 360° 就是绕了一圈；来回摆的话带符号转角互相抵消。
    先做 5 点滑动平均去掉单段抖动，再累加带符号角差。
    """
    out = {"segments": 0, "sweep": 0.0, "flip": 0, "usable": False}
    try:
        f = ROOT / "logs" / "explore_trace.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()
                if x.strip()][-window:]
        dirs = []
        for r in rows:
            dx, dz = r["tx"] - r["x"], r["tz"] - r["z"]
            if math.hypot(dx, dz) < 4:
                continue
            dirs.append(math.atan2(dz, dx))
        if len(dirs) < 6:
            return out
        sm = []
        for i in range(len(dirs)):
            lo, hi = max(0, i - 2), min(len(dirs), i + 3)
            sx = sum(math.cos(a) for a in dirs[lo:hi])
            sz = sum(math.sin(a) for a in dirs[lo:hi])
            sm.append(math.atan2(sz, sx))
        sweep = 0.0
        flip = 0
        for a, b in zip(sm, sm[1:]):
            d = (b - a + math.pi) % (2 * math.pi) - math.pi
            sweep += d
            if abs(d) > 1.0:      # 单段 >57° 的平滑后拐弯，记一次"甩头"
                flip += 1
        out.update({"segments": len(dirs), "sweep": round(math.degrees(sweep), 1),
                    "flip": flip, "usable": True})
    except Exception:  # noqa: BLE001
        pass
    return out


def recent_skills(n: int = 120) -> dict:
    try:
        p = ROOT / "logs" / "events.jsonl"
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
        counts: dict[str, int] = {}
        for line in lines:
            try:
                k = json.loads(line).get("skill") or "?"
                counts[k] = counts.get(k, 0) + 1
            except Exception:  # noqa: BLE001
                pass
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))
    except Exception:  # noqa: BLE001
        return {}


def recent_mod_cmds(n: int = 300) -> dict:
    """从 mod 的指令日志统计最近真正发给游戏的命令，用来核对资源纪律。

    「不满就一直带在身上」= 背包没满就不该出现 drop；
    「天没黑不点火把」= day/dusk 时手上不该是 torch，且 unequip 应出现。
    """
    out = {"drop": 0, "unequip": 0, "equip": 0, "craft_torch": 0}
    try:
        lines = (MOD / "probe_log.txt").read_text(
            encoding="utf-8", errors="replace").splitlines()[-n:]
        for line in lines:
            if "cmd=drop" in line:
                out["drop"] += 1
            elif "cmd=unequip" in line:
                out["unequip"] += 1
            elif "cmd=equip" in line:
                out["equip"] += 1
            elif "cmd=craft" in line and "torch" in line:
                out["craft_torch"] += 1
    except Exception:  # noqa: BLE001
        pass
    return out


def world_memory() -> dict:
    """本地策略自己记的探图成果（注意：worldmap_state 跨世累积）。"""
    try:
        d = json.loads((ROOT / "logs" / "worldmap_state.json").read_text(encoding="utf-8"))
        cells = d.get("explored") or []
        res = d.get("resources") or {}
        xs = [c[0] for c in cells if len(c) >= 2]
        zs = [c[1] for c in cells if len(c) >= 2]
        return {
            "cells": len(cells),
            "span_x": (max(xs) - min(xs)) if xs else 0,
            "span_z": (max(zs) - min(zs)) if zs else 0,
            "resource_types": sorted(res.keys()),
            "pigking_in_map": any("pig" in k.lower() for k in res),
        }
    except Exception:  # noqa: BLE001
        return {"cells": 0, "resource_types": [], "pigking_in_map": False}


def kernel_health(log: Path | None) -> dict:
    alive, age = None, None
    try:
        pidf = ROOT / "logs" / "kernel.pid"
        if pidf.exists():
            pid = int(pidf.read_text(encoding="utf-8").strip())
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)
            alive = bool(h)
            if h:
                k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    if log is not None:
        try:
            age = round((time.time() - log.stat().st_mtime) / 60, 1)
        except OSError:
            pass
    return {"kernel_pid_alive": alive, "log_age_min": age}


def build() -> dict:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok, shot = capture(LATEST_PNG)
    st = read_state()
    p, w = st.get("player") or {}, st.get("world") or {}
    ents = st.get("entities") or []
    counts = p.get("counts") or {}
    ground = st.get("ground") or {}
    log = latest_life_log()
    mv = movement(log)
    cir = circuit()
    mem = world_memory()
    health = kernel_health(log)
    skills = recent_skills()
    cmds = recent_mod_cmds()

    inv_len = len(p.get("inventory") or [])
    slots = 20 if (p.get("equipped") == "backpack"
                   or int(counts.get("backpack", 0) or 0) > 0) else 15
    prefabs = [str(e.get("prefab")) for e in ents]
    sea = ground.get("sea") or []
    sea_far = ground.get("sea_far") or []
    map_ok = ground.get("map_ok")       # None = 旧 mod 没这个字段
    ground_ok = ground.get("ground_ok")
    coast_near = ground.get("coast_near")   # {"dir":角度,"dist":格} 或 None
    tiles = ground.get("tiles") or []
    recipes = st.get("recipes") or []
    can_build = [r.get("name") for r in recipes if r.get("ok")]
    backpack_rec = next((x for x in recipes if x.get("name") == "backpack"), {})
    lab_need = next((x.get("need") for x in recipes
                     if x.get("name") == "researchlab"), None)
    dropped = [(str(e.get("prefab")), round(float(e.get("dist") or 99), 1))
               for e in ents if "pickup" in (e.get("caps") or [])]
    dropped.sort(key=lambda t: t[1])
    pigking = "pigking" in prefabs

    # 迷雾进度：引擎的 explored 位图（mod 侧降采样写 fog.json）。
    # 这是"图探到哪了"唯一的真话——之前只能靠轨迹覆盖的粗略估算。
    foginfo = {"ok": False, "reason": "未读取", "summary": "迷雾图不可用"}
    try:
        from fog import Fog

        fg = Fog(MOD)
        if fg.load():
            fs = fg.stats()
            known = fs["land"] + fs["unknown"]
            foginfo = {
                "ok": fg.usable(time.time()),
                "land_seen": fs["land"], "land_left": fs["unknown"],
                "pct": round(fs["land"] / known * 100, 1) if known else 0.0,
                "frontier": fs["frontier"], "reason": fg.reason,
                "summary": fg.summary(),
            }
        else:
            foginfo["reason"] = fg.reason
    except Exception as exc:  # noqa: BLE001
        foginfo["reason"] = str(exc)

    # 形态机状态（内核写 logs/mode.json；两个进程，内存读不到）
    try:
        modeinfo = json.loads((ROOT / "logs" / "mode.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        modeinfo = {"phase": "?", "summary": "形态状态未落盘"}

    report = {
        "stamp": stamp,
        "fog": foginfo,
        "mode": modeinfo,
        "screenshot": str(LATEST_PNG) if ok else None,
        "screenshot_error": None if ok else shot,
        "world": {
            "boot": st.get("boot"), "day": w.get("day"), "phase": w.get("phase"),
            "season": w.get("season"),
        },
        "player": {
            "hp": p.get("health"), "hunger": p.get("hunger"),
            "sanity": p.get("sanity"),
            "pos": [p.get("x"), p.get("z")], "equipped": p.get("equipped"),
            "bag": counts,
        },
        "intent": {
            "coast_near": sea, "coast_far": sea_far,
            "coast_seen": bool(sea or sea_far or coast_near),
            "map_ok": map_ok,
            "ground_ok": ground_ok,
            # 名字别和上面的 coast_near（近处海方向列表）撞了，
            # 同名键会互相覆盖，报告里会把 dict 显示成 "sea=..."
            "coast_point": coast_near,
            "tile_samples": tiles[:4],
            "pigking_in_view": pigking,
            "pigking_in_memory": mem.get("pigking_in_map"),
            "base_entities": [x for x in prefabs
                              if x in ("firepit", "treasurechest", "sciencemachine",
                                       "alchemymachine", "pighouse")],
            "can_build": can_build,
            # 用户关注项：背包没造过、路上东西没捡。背包其实是被一本科技
            # 卡住（locked=True），所以要连一本的缺口一起报，别误判成"忘了造"。
            "backpack_ok": bool(backpack_rec.get("ok")),
            "backpack_locked": bool(backpack_rec.get("locked")),
            "researchlab_need": lab_need,
            "dropped_nearby": dropped[:8],
            # 物品用途知识有没有真正落地：花瓣攒到 12 就该造花环回理智
            "petals": int(counts.get("petals", 0)),
            "has_flowerhat": (p.get("equipped") == "flowerhat"
                              or counts.get("flowerhat", 0) > 0),
        },
        "discipline": {
            "phase": w.get("phase"),
            "equipped": p.get("equipped"),
            "hand_fuel": p.get("hand_fuel"),
            "bag_used": inv_len,
            "bag_slots": slots,
            "is_full": inv_len >= slots,
            "torch_lit_in_daytime": (w.get("phase") != "night"
                                     and p.get("equipped") == "torch"),
            "recent_cmds": cmds,
        },
        "movement": mv,
        "circuit": cir,
        "world_memory": mem,
        "recent_skills": skills,
        "health": health,
    }
    return report


def hints(r: dict) -> list[str]:
    """规则化提示：只提示『哪里可疑』，改不改策略由 AI 判断。"""
    h = []
    mv, it, hp = r["movement"], r["intent"], r["player"]
    d, c = (r.get("discipline") or {}), (r.get("discipline") or {}).get("recent_cmds") or {}
    if d.get("torch_lit_in_daytime"):
        h.append(f"{d.get('phase')} 天没黑却举着火把（燃料 "
                 f"{d.get('hand_fuel')}）：白烧一根 75 秒。检查 drive 的"
                 "unequip Option 是否压过探索/补货，以及 craft 造完火把后"
                 "引擎自动装备有没有被立刻收回。")
    if c.get("drop", 0) > 0 and not d.get("is_full"):
        h.append(f"最近 300 条指令里有 {c['drop']} 次 drop，而当前背包还有 "
                 f"{int(d.get('bag_slots', 15)) - int(d.get('bag_used', 0))} 格空位。"
                 "若这些 drop 发生在满包时刻属正常；否则违反『不满就不丢』，"
                 "检查 drop_junk 的 is_full 闸门。")
    if (mv.get("turn_rate") or 0) > 20:
        h.append(f"掉头率 {mv['turn_rate']}% > 20%：移动碎片化，检查 drive 的"
                 "补货滞回(RESTOCK_LOW/HIGH)与探索动量是否又被别的动作打断。")
    if (mv.get("efficiency") or 100) < 50:
        h.append(f"推进效率 {mv['efficiency']}% < 50%：走了很多冤枉路，"
                 "看最近决策分布是否 gather/explore 反复横跳。")
    if it.get("coast_point"):
        cn = it["coast_point"]
        h.append(f"已看见海岸线：最近的海在 {cn.get('dir')}° 方向、{cn.get('dist')} 格外。"
                 "检查 explore 是否朝它直线推进、贴岸后是否沿切线稳定绕行。")
    if it.get("map_ok") is False:
        h.append("ground.map_ok=false：地形采样**根本没取到 Map 对象**——单机版要用"
                 "get_world().Map，不能用 TheWorld.Map（那是 DST 的）。沿海绕圈"
                 "不可能启动；需重启游戏进程加载新 mod。")
    elif it.get("ground_ok") is False:
        h.append("ground_ok=false：GLOBAL.GROUND 常量表取不到，IMPASSABLE 判不了海。")
    elif it.get("map_ok") is None:
        h.append("ground 里没有 map_ok 字段：当前世界加载的还是旧 mod；"
                 "Lua 修复要重开世界才生效，别把 sea 恒空当成『附近没海』。")
    elif not it["coast_seen"]:
        h.append("map_ok=true 但 24 方向射线扫到 340 格仍没海（样本 "
                 f"{it.get('tile_samples') or '无'}）：检查 IMPASSABLE 判定与"
                 "地图尺寸；也可能是这一站正好在超大的大陆中心。")
    if not it["pigking_in_view"] and not it["pigking_in_memory"]:
        h.append("还没见过猪王：『找猪王建家』未开始，继续沿未探区域推进。")
    if it["base_entities"]:
        h.append(f"已出现建家/科技实体：{it['base_entities']}")
    if it.get("backpack_locked"):
        h.append("背包 locked=True：不是忘了造，是一本科技没立起来；"
                 f"先凑齐 researchlab 的 {it.get('researchlab_need')}，"
                 "背包挂在它后面（4 草 4 枝）。")
    _key_drops = {"flint", "rocks", "goldnugget", "log", "charcoal", "nitre",
                  "berries", "seeds", "carrot", "meat", "morsel"}
    missed = [f"{n}@{d}格" for n, d in (it.get("dropped_nearby") or [])
              if n in _key_drops]
    if missed:
        h.append(f"路上还有没捡的关键材料/食物：{missed}；检查 explore 的"
                 "顺手捡（_pickup_nearby 距离与前方扇区过滤）是否生效。")
    petals, hat = it.get("petals", 0), it.get("has_flowerhat", False)
    if not hat and 0 < petals < 12:
        h.append(f"花瓣 {petals}/12：正在攒花环（戴上持续回理智），"
                 "别当垃圾丢；够了就该造 flowerhat。")
    if not hat and petals >= 12:
        h.append("花瓣已够 12 片却还没花环：检查 strategy.flowerhat_ready 与"
                 " drive 的通用造花环 Option 是否触发。")
    if hp.get("hp") is not None and float(hp["hp"]) <= 0:
        h.append("hp=0：已死亡，内核应写死亡信封并走重试开新局。")
    age = r["health"].get("log_age_min")
    if age is not None and age > 3:
        h.append(f"每世日志 {age} 分钟没更新：内核可能卡死（检查技能内层循环"
                 "是否在 hp<=0 时及时让出控制权）。")
    if not h:
        h.append("指标未见明显异常；仍需人工看截图右上角小地图，确认已探明区域"
                 "是否从一小块扩展成绕海岸的一圈。")
    return h


def render_md(r: dict) -> str:
    mv, it, mem = r["movement"], r["intent"], r["world_memory"]
    cir = r.get("circuit") or {}
    fog = r.get("fog") or {}
    md = r.get("mode") or {}
    hp = r["player"]
    d = r.get("discipline") or {}
    c = d.get("recent_cmds") or {}
    fuel = (f"，燃料 {d['hand_fuel']:.0%}"
            if d.get("hand_fuel") is not None else "")
    lines = [
        f"# 自检报告 · {r['stamp']}",
        "",
        "> 目标：**① 围着海绕一圈；② 找到猪王建家**。",
        "> 截图在 `latest.png`，**右上角小地图**：有颜色=已探明，黑色=迷雾，",
        "> 用它判断走向是「一小块来回扫」还是「沿边缘绕成一圈」。",
        "",
        "## 当前状态",
        f"- D{r['world'].get('day')} {r['world'].get('phase')} "
        f"hp={hp.get('hp')} 饱={hp.get('hunger')} 智={hp.get('sanity')} "
        f"手持={hp.get('equipped')}",
        f"- 坐标 {hp.get('pos')}  背包 {hp.get('bag')}",
        f"- 现在能造：{it['can_build'] or '（无）'}",
        "",
        "## 意图对照",
        f"- 当前形态：**{md.get('summary')}**"
        f"（旋向 {('逆时针' if md.get('side') == -1 else '顺时针') if md.get('side') else '未定'}，"
        f"目标离岸 {md.get('target')} 格 / 实测 {md.get('dist')}，"
        f"已走 {md.get('lap')} 格）",
        (f"- 迷雾进度：**{fog.get('pct')}%** 陆地已探"
         f"（{fog.get('land_seen')} 已探 / {fog.get('land_left')} 未探），"
         f"还剩 {fog.get('frontier')} 处边界可走"
         if fog.get("ok") else
         f"- 迷雾进度：不可用（{fog.get('reason')}）——探索退回旧的海岸线策略"),
        f"- 近处海 `sea`={it['coast_near']} / 远处海 `sea_far`={it['coast_far']}"
        f" → 看见海岸线：**{'是' if it['coast_seen'] else '否'}**；"
        f"地形采样 map_ok={it.get('map_ok')} ground_ok={it.get('ground_ok')}",
        f"- 最近海岸点 `coast_point`={it.get('coast_point') or '无'}（dir=方向° / dist=格）；"
        f"原始 tile 样本：{it.get('tile_samples') or '无'}",
        f"- 视野内猪王：**{'是' if it['pigking_in_view'] else '否'}**；"
        f"地图记忆里：{'有' if it['pigking_in_memory'] else '无'}",
        f"- 建家/科技实体：{it['base_entities'] or '无'}",
        "",
        "## 背包 / 科技门槛 / 路上可捡",
        f"- 背包可造：**{'是' if it.get('backpack_ok') else '否'}**；"
        f"科技锁住：{'是' if it.get('backpack_locked') else '否'}"
        + ("  ← 不是忘了造，是一本没立起来" if it.get("backpack_locked") else ""),
        f"- 一本 researchlab 还缺：{it.get('researchlab_need') or '（材料齐或不在清单）'}",
        f"- 当前视野可捡掉落物：{it.get('dropped_nearby') or '无'}",
        f"- 花环进度：花瓣 {it.get('petals')}/12，"
        f"已戴花环：{'是' if it.get('has_flowerhat') else '否'}"
        + ("  ← 该造了" if (it.get("petals", 0) >= 12
                          and not it.get("has_flowerhat")) else ""),
        "",
        "## 资源纪律（不满就不丢 / 天没黑不点火把）",
        f"- 背包 {d.get('bag_used')}/{d.get('bag_slots')} 格，"
        f"满包：{'是' if d.get('is_full') else '否'}；"
        f"手上是 {d.get('equipped') or '空'}{fuel}",
        f"- {d.get('phase')} 天没黑却举着火把（白烧）："
        f"{'是' if d.get('torch_lit_in_daytime') else '否'}",
        f"- 最近 300 条 mod 指令：drop={c.get('drop')} "
        f"unequip={c.get('unequip')} equip={c.get('equip')} "
        f"造火把={c.get('craft_torch')}",
        "",
        f"## 移动质量（当前这一世，最近 {mv['samples']} 个坐标 ≈ 最近 8 分钟）",
        f"- 总路程 {mv['distance']} 格 / 净位移 {mv['net']} 格"
        f" → 推进效率 **{mv['efficiency']}%**",
        f"- 掉头(>120°) 比例 **{mv['turn_rate']}%**"
        f"（用户反馈『左走右走』的量化指标）",
        f"- 轨迹覆盖 span_x={mv['span_x']} span_z={mv['span_z']}，"
        f"起 {mv['start']} → 终 {mv['end']}",
        (f"- 绕行进度（最近 {cir['segments']} 段方向累计转角）"
         f" **{cir['sweep']:.0f}°**（一圈=360°；正=逆时针 负=顺时针），"
         f"平滑后大拐弯 {cir['flip']} 次"
         if cir.get("usable") else "- 绕行进度：轨迹样本不足"),
        "",
        "## 本地地图记忆（跨世累积，仅作参考）",
        f"- 已探区块 {mem.get('cells')} 个，跨度 {mem.get('span_x')}×{mem.get('span_z')}",
        f"- 见过的资源种类：{', '.join((mem.get('resource_types') or [])[:12]) or '无'}",
        "",
        "## 最近决策分布",
        "`" + "  ".join(f"{k}:{v}" for k, v in
                        list(r["recent_skills"].items())[:10]) + "`",
        "",
        "## 健康检查",
        f"- 内核 pid 存活：{r['health'].get('kernel_pid_alive')}；"
        f"每世日志 {r['health'].get('log_age_min')} 分钟前更新",
        f"- 截图：{r['screenshot'] or ('失败 ' + str(r['screenshot_error']))}",
        "",
        "## 可疑点 / 待 AI 判断",
    ]
    lines += [f"- {x}" for x in hints(r)]
    lines += [
        "",
        "---",
        "二元性提醒：AI 只观察与改 `agent/*.py` 策略层（热重启生效）；"
        "不接管控制、不改 Lua（Lua 需重开世界）、不碰存档。",
        "改完必须跑 `python tools/regress.py` 并 git 提交。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    r = build()
    md = render_md(r)
    LATEST_JSON.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    LATEST_MD.write_text(md, encoding="utf-8")

    # 10 分钟槽位：本小时第 0/10/20/30/40/50 分钟各占一个固定文件名，
    # 下一小时同名覆盖。文件数恒定为 6，既不堆积大图、也不需要 unlink
    # （删文件会触发安全删除钩子弹透明终端窗口，见 tools/console.py）。
    # AI 每小时来一次就能看到过去 6 个 10 分钟点的截图与报告。
    bucket = datetime.now().minute // 10
    try:
        if LATEST_PNG.exists():
            (OUT / f"slot_{bucket}.png").write_bytes(LATEST_PNG.read_bytes())
        (OUT / f"slot_{bucket}.md").write_text(md, encoding="utf-8")
        with (OUT / "history.md").open("a", encoding="utf-8") as f:
            f.write(f"\n\n<!-- ===== {r['stamp']} ===== -->\n{md}\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        with TREND.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "t": r["stamp"], "day": r["world"].get("day"),
                "eff": r["movement"].get("efficiency"),
                "turn": r["movement"].get("turn_rate"),
                "hp": r["player"].get("hp"),
                "coast": r["intent"]["coast_seen"],
                "pigking": r["intent"]["pigking_in_view"],
                "pos": r["player"].get("pos"),
            }, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
