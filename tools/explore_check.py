#!/usr/bin/env python3
"""探索质量指标：把「探得好不好」变成可回归的数字。

用户的核心抱怨是「探索一小部分 + 反复折返」。这个工具从
`logs/explore_trace.jsonl`（每行一段：起点、目标、是否走通）算出
一组**算法明确、可复现**的指标，并按 `docs/explore-contract.md` 第 6 节
的阈值给出 ✅/❌ 判定。

设计约束（很重要，改之前先看）：
1. **必须和 `tools/selfcheck.py::circuit()` 同口径**——5 点环形滑动平均、
   带符号转角归一化到 (-π, π]、`|转角| > 1.0 rad` 记一次 flip。
   两处数字打架比没有数字更糟。`circuit_metrics()` 是它的逐行复刻，
   `tools/test_explore_metrics.py` 会拿真实轨迹断言两者完全相等。
2. **缺字段必须降级不崩**。新代码会往轨迹里加 `ring` / `route_i` /
   `route_len`，老轨迹没有；任何一项缺失只让该项指标显示「无数据」。
3. **`t` 是墙钟（浮点），`ts` 是游戏内时间（整数）**，两者用途不同：
   窗口过滤一律用 `t`，`ts` 只用于展示和 `--since` 的小数值写法。

指标分三个「口径」（basis），因为「转弯」这件事在轨迹里有三种物理含义：

| 口径 | 方向取自 | 含义 |
|---|---|---|
| `path`（**主口径**） | 相邻两段起点 (x,z) 的位移 | 人**实际**怎么走的 |
| `leg` | 单段自己的 (x,z)→(tx,tz) | 这一步**想去**的方向 |
| `circuit` | `leg` + 5 点平滑 | 和 selfcheck 对齐的绕圈口径 |

总路程 / 净位移 / 包围盒 / 推进效率 / 回访率 一律用 `path` 口径，
因为它们描述的是「实际走了多少路」，和转弯口径必须一致，否则
`效率=净位移/路程` 会和「>120° 掉头」打架。

用法::

    python tools/explore_check.py                  # 全部 760 段 + 多窗口对比
    python tools/explore_check.py --last 400       # 只看最近 400 段
    python tools/explore_check.py --since "2026-11-05 18:00:00"
    python tools/explore_check.py --json           # 机器可读
    python tools/explore_check.py --cross-check    # 顺带核对 selfcheck.circuit()
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRACE = ROOT / "logs" / "explore_trace.jsonl"
DEFAULT_WORLDMAP = ROOT / "logs" / "worldmap_state.json"

# fog.json 默认位置和 tools/selfcheck.py 保持一致（同一份数据源）。
FALLBACK_MOD_DIR = Path(r"C:/Program Files (x86)/Steam/steamapps/common/dont_starve/mods/aiprobe")

# cell = 8 tile × TILE_SIZE 4 = 32 世界单位（见契约 §1）。
CELL_WORLD = 32.0

# 相邻两段起点距离超过这个值就认为发生了「瞬移」（死亡重生 / 世界切换 /
# 断线），这一段不是走出来的路，不能算进总路程。
TELEPORT_JUMP = 50.0

# 契约 §6 的阈值。None = 只报告不判定。
COVERAGE_MIN_PCT = 55.0      # 90 步后陆地覆盖率（离线模拟项）
FLIP120_MAX_PCT = 5.0        # >120° 掉头占比
EFFICIENCY = None            # 推进效率：契约明说「不作为主判据，只报告」

# 回访率告警线（本工具新增的建议指标，不在契约里）。
RETRACE_WARN_PCT = 30.0

# 和 selfcheck.circuit() 保持一致的两个常数
CIRCUIT_SMOOTH_K = 2         # ±2 → 5 点
CIRCUIT_FLIP_RAD = 1.0       # >1.0 rad（≈57.3°）记一次 flip
CIRCUIT_MIN_DIRS = 6
CIRCUIT_MIN_LEG = 4.0        # 段长 < 4 格的方向不要（防抖）


# ---------------------------------------------------------------- 小工具
def _f(row: dict, key: str) -> float | None:
    """容错取数：缺字段 / null / 非数字一律 None。"""
    v = row.get(key)
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _norm(a: float) -> float:
    """把角度归一化到 (-π, π]。和 selfcheck.circuit() 里的写法一致。"""
    return (a + math.pi) % (2 * math.pi) - math.pi


def _deg(rad: float) -> float:
    return rad * 180.0 / math.pi


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _dwidth(s: str) -> int:
    """东亚宽度：中文字符占 2 列，对齐才不会错位。"""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def _pad(s: object, width: int, align: str = "l") -> str:
    text = str(s)
    gap = max(0, width - _dwidth(text))
    return (" " * gap + text) if align == "r" else (text + " " * gap)


def _fmt(v: float | None, nd: int = 1, suffix: str = "") -> str:
    return "—" if v is None else f"{v:.{nd}f}{suffix}"


# ---------------------------------------------------------------- 读取
def load_trace(path: Path | str | None = None) -> tuple[list[dict], dict]:
    """读 jsonl。坏行、缺坐标的行跳过，不抛异常。

    返回 (rows, meta)。meta 里记下坏行数，报告里显示出来——
    悄悄吞掉解析错误是数据工程事故。
    """
    p = Path(path) if path else DEFAULT_TRACE
    if not p.is_absolute() and not p.exists():
        p = ROOT / p          # 相对路径按仓库根解析，而不是进程 cwd
    meta = {"path": str(p), "ok": False, "reason": "", "bad_lines": 0, "skipped": 0}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        meta["reason"] = f"读不到轨迹文件：{exc}"
        return [], meta

    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            meta["bad_lines"] += 1
            continue
        if not isinstance(r, dict):
            meta["bad_lines"] += 1
            continue
        if _f(r, "x") is None or _f(r, "z") is None:
            meta["skipped"] += 1
            continue
        rows.append(r)
    meta["ok"] = bool(rows)
    if not rows:
        meta["reason"] = "轨迹文件里没有可用记录"
    return rows, meta


def parse_since(text: str) -> float:
    """解析 --since。

    纯数字：≥1e9 当墙钟 epoch 用（和 `t` 比）；<1e9 当游戏内时间用（和 `ts` 比）。
    其它：按 ISO / 'YYYY-MM-DD HH:MM:SS' 等常见格式解析成本地时间。
    """
    s = (text or "").strip()
    if not s:
        raise ValueError("--since 不能为空")
    try:
        return float(s)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    raise ValueError(f"看不懂的时间：{text!r}（试 '2026-11-05 18:00:00' 或 epoch 秒）")


def select_window(rows: list[dict], last: int | None = None,
                  since: float | None = None) -> list[dict]:
    """先按 since 截，再取最后 last 段。纯函数，方便单测。"""
    out = list(rows)
    if since is not None:
        use_wall = since >= 1e9
        key = "t" if use_wall else "ts"
        out = [r for r in out if (_f(r, key) or 0.0) >= since]
    if last is not None:
        out = out[-last:] if last > 0 else []
    return out


# ---------------------------------------------------------------- 方向序列
def leg_dirs(rows: list[dict], min_len: float = CIRCUIT_MIN_LEG) -> list[float]:
    """每段自己的方向（起点→目标）。和 selfcheck.circuit() 同口径。"""
    out: list[float] = []
    for r in rows:
        x, z, tx, tz = _f(r, "x"), _f(r, "z"), _f(r, "tx"), _f(r, "tz")
        if None in (x, z, tx, tz):
            continue
        dx, dz = tx - x, tz - z
        if math.hypot(dx, dz) < min_len:
            continue
        out.append(math.atan2(dz, dx))
    return out


def path_points(rows: list[dict], with_tail: bool = False) -> list[tuple[float, float]]:
    """实际行走的折线 = 每段的**起点**连起来。

    ★ 不补「最后一段的目标点」：目标是**意图**，不保证走到了；
    而且下一段的起点本来就是它落地的位置。补进去会让总路程多算
    最后一步的 yaw 抖动，和 Lead 的基线（起点链 = 6563.2 格）对不上。
    """
    pts: list[tuple[float, float]] = []
    for r in rows:
        x, z = _f(r, "x"), _f(r, "z")
        if x is None or z is None:
            continue
        pts.append((x, z))
    if with_tail and rows:
        tx, tz = _f(rows[-1], "tx"), _f(rows[-1], "tz")
        if tx is not None and tz is not None:
            pts.append((tx, tz))
    return pts


def path_dirs(pts: list[tuple[float, float]],
              max_step: float | None = TELEPORT_JUMP) -> list[float]:
    """折线的逐段方向（主口径）。零长度段丢掉。

    `max_step`：超过它的位移不是「走」出来的（死亡重生 / 换世界），
    它的方向是个假方向，留着会凭空制造一次 180° 大掉头。
    """
    out: list[float] = []
    for a, b in zip(pts, pts[1:]):
        dx, dz = b[0] - a[0], b[1] - a[1]
        d = math.hypot(dx, dz)
        if d < 1e-9:
            continue
        if max_step is not None and d > max_step:
            continue
        out.append(math.atan2(dz, dx))
    return out


def smooth5(dirs: list[float], k: int = CIRCUIT_SMOOTH_K) -> list[float]:
    """5 点环形滑动平均——逐行复刻 selfcheck.circuit()。

    角度不能用算术平均（359° 和 1° 的平均是 0° 不是 180°），
    必须转成向量求和再取 atan2。
    """
    out: list[float] = []
    n = len(dirs)
    for i in range(n):
        lo, hi = max(0, i - k), min(n, i + k + 1)
        sx = sum(math.cos(a) for a in dirs[lo:hi])
        sz = sum(math.sin(a) for a in dirs[lo:hi])
        out.append(math.atan2(sz, sx))
    return out


def turn_degrees(dirs: list[float]) -> list[float]:
    """逐段转向的**绝对**角度（度）。带符号的累计量在 circuit_sweep() 里。"""
    return [abs(_deg(_norm(b - a))) for a, b in zip(dirs, dirs[1:])]


def turn_stats(dirs: list[float]) -> dict:
    """转角统计：均值 / 中位数 / >90° / >120° / >150° 的次数与占比。

    占比的分母是「转角的个数」= 方向数 - 1，也就是真正评估过转弯的次数。
    """
    t = turn_degrees(dirs)
    n = len(t)
    out: dict = {"n_turns": n, "mean": None, "median": None, "p90": None,
                 "gt90": 0, "gt120": 0, "gt150": 0,
                 "gt90_pct": None, "gt120_pct": None, "gt150_pct": None}
    if not n:
        return out
    out["mean"] = round(statistics.mean(t), 1)
    out["median"] = round(statistics.median(t), 1)
    out["p90"] = round(sorted(t)[min(n - 1, int(round(0.9 * (n - 1))))], 1)
    # ★ 用「严格大于 + 极小容差」而不是裸 >：
    # 恰好 150.0° 的转角在浮点上可能是 150.00000000000003，
    # 裸 > 会把它误记成「>150°」。加 1e-9 容差让边界值稳定落在「不算」这一侧，
    # 而 180° 掉头（180 > 150 + 1e-9）依然稳稳计入。
    for th, key in ((90.0, "gt90"), (120.0, "gt120"), (150.0, "gt150")):
        c = sum(1 for x in t if x > th + 1e-9)
        out[key] = c
        out[f"{key}_pct"] = round(c / n * 100, 1)
    return out


# ---------------------------------------------------------------- 绕圈口径
def circuit_metrics(rows: list[dict]) -> dict:
    """`tools/selfcheck.py::circuit()` 的逐行复刻。

    它的意义：绕海岸的判据不是净位移（绕圈本来就回到起点），而是
    **方向累计转角**——一直朝同一侧转，转满 360° 就是绕了一圈；
    来回摆的话带符号转角互相抵消。先 5 点平滑去掉单段抖动，再累加。
    """
    out = {"segments": 0, "sweep": 0.0, "flip": 0, "usable": False}
    dirs = leg_dirs(rows)
    if len(dirs) < CIRCUIT_MIN_DIRS:
        return out
    sm = smooth5(dirs)
    sweep = 0.0
    flip = 0
    for a, b in zip(sm, sm[1:]):
        d = _norm(b - a)
        sweep += d
        if abs(d) > CIRCUIT_FLIP_RAD:      # 平滑后单步 >57.3° 记一次「甩头」
            flip += 1
    out.update({"segments": len(dirs), "sweep": round(_deg(sweep), 1),
                "flip": flip, "usable": True})
    return out


# ---------------------------------------------------------------- 路程口径
def extent_points(rows: list[dict]) -> list[tuple[float, float]]:
    """包围盒用的点集：起点链 **+ 最后一段的目标点**。

    为什么不把**每段**的目标都算进来：`ok=false` 的段是没走到的地方，
    把没到过的目标算进「活动范围」等于虚报探索广度。
    只补最后一个目标（当前正在走向的位置），范围才名副其实。

    （实测最近 400 段：只用起点 612.9×837.2、加最后目标后仍是 612.9×837.2，
    和 Lead 的基线一致；把**全部**目标都算进去会变成 613.5，属于虚报。）
    """
    pts = path_points(rows)
    if rows:
        tx, tz = _f(rows[-1], "tx"), _f(rows[-1], "tz")
        if tx is not None and tz is not None:
            pts.append((tx, tz))
    return pts


def path_metrics(rows: list[dict], jump: float = TELEPORT_JUMP) -> dict:
    """总路程 / 净位移 / 推进效率 / 包围盒 / 瞬移拆分。

    口径（和 Lead 粗算的 6563.2 / 554.9 / 612.9×837.2 完全一致）：
    * 总路程 = 相邻两段起点之间的位移之和（起点链）
    * 净位移 = 第一段起点 → 最后一段起点
    * 包围盒 = 所有起点的跨度（实测全是起点/目标是同一批坐标，两者一致）

    ★ 瞬移：起点链里偶尔会有一次几百格的跳跃（死亡重生 / 换世界，
    实测最近 400 段里有一次 643 格），它会把「总路程」凭空抬高 10%。
    所以同时给 `*_clean`：把 >jump 的跳变从路程里剔除，
    净位移取「最长一段连续行走」的净位移，推进效率也用 clean 口径。
    """
    pts = path_points(rows)
    out: dict = {"legs": len(rows), "points": len(pts),
                 "total_dist": None, "total_dist_clean": None,
                 "net": None, "net_clean": None,
                 "efficiency_pct": None, "efficiency_clean_pct": None,
                 "span_x": None, "span_z": None, "area": None,
                 "teleports": 0, "teleport_gaps": [], "jumps": []}
    if len(pts) < 2:
        return out

    steps = [_dist(a, b) for a, b in zip(pts, pts[1:])]
    total = sum(steps)
    # 起点链天然漏掉最后一段（最后一段的终点还没被记成下一个起点）。
    # 真实轨迹里下一段的起点就是上一段的目标，所以只差最后这一步。
    # 两个数都给出来：`total_dist` 和 Lead 的基线口径一致（6563.2），
    # `total_dist_walked` 是物理上真正走过的路程（多最后一段）。
    tail = 0.0
    if rows:
        ox, oz = _f(rows[-1], "x"), _f(rows[-1], "z")
        tx, tz = _f(rows[-1], "tx"), _f(rows[-1], "tz")
        if None not in (ox, oz, tx, tz):
            tail = math.hypot(tx - ox, tz - oz)
    jumps = [(i, round(d, 1)) for i, d in enumerate(steps) if d > jump]
    # 按跳变把折线切成连续块
    runs: list[list[tuple[float, float]]] = [[pts[0]]]
    for i, a in enumerate(pts[1:], start=1):
        if steps[i - 1] > jump:
            runs.append([a])
        else:
            runs[-1].append(a)

    # 两种 clean 口径，含义不同，都要给：
    # * total_dist_clean  = 所有非瞬移步长之和（字面意思：路程剔除瞬移）
    # * best_run_*        = 最长的一段连续行走（瞬移把轨迹切段，只有这一段
    #                       的「净位移/路程」才有意义——所以效率用它做分母）
    clean = sum(s for s in steps if s <= jump)
    net = _dist(pts[0], pts[-1])
    best_run = max(runs, key=len, default=[])
    if len(best_run) >= 2:
        net_clean = _dist(best_run[0], best_run[-1])
        run_len = sum(_dist(a, b) for a, b in zip(best_run, best_run[1:]))
    else:
        net_clean, run_len = 0.0, 0.0

    xs = [p[0] for p in pts]
    zs = [p[1] for p in pts]
    # 包围盒用「起点 + 目标」的并集，范围反映的是去过/去过的全部地方
    ext = extent_points(rows)
    exs = [p[0] for p in ext]
    ezs = [p[1] for p in ext]
    span_x = max(exs) - min(exs) if exs else 0.0
    span_z = max(ezs) - min(ezs) if ezs else 0.0

    out.update({
        "total_dist": round(total, 1),
        "total_dist_walked": round(total + tail, 1),
        "total_dist_clean": round(clean, 1),
        "best_run_dist": round(run_len, 1),
        "net": round(net, 1),
        "net_clean": round(net_clean, 1),
        "efficiency_pct": round(net / total * 100, 1) if total else None,
        "efficiency_clean_pct": round(net_clean / run_len * 100, 1) if run_len else None,
        "span_x": round(span_x, 1),
        "span_z": round(span_z, 1),
        "area": round(span_x * span_z, 0),
        "teleports": len(jumps),
        "teleport_gaps": [i for i, _ in jumps],
        "jumps": jumps,
    })
    return out


def retrace_pct(rows: list[dict], radius: float = 20.0, skip: int = 3) -> float | None:
    """回访率：有多少比例的路程是**踩回已经走过的地方**。

    这是「反复折返」最直接的量化——比 >120° 掉头更贴用户的抱怨：
    掉头可以是绕圈的正常转弯，而回访率只会被真正的走回头路抬高。

    算法：对每段的目标点，看它是否落在 `skip` 段之前的某个起点附近，
    是则把这一段的长度计入回访路程。分母是全部段长之和。
    """
    orig = [(_f(r, "x"), _f(r, "z")) for r in rows]
    if len(orig) < skip + 2:
        return None
    total = 0.0
    back = 0.0
    for i, r in enumerate(rows):
        tx, tz = _f(r, "tx"), _f(r, "tz")
        ox, oz = orig[i]
        if None in (tx, tz, ox, oz):
            continue
        seg = math.hypot(tx - ox, tz - oz)
        total += seg
        for j in range(0, max(0, i - skip)):
            px, pz = orig[j]
            if px is not None and pz is not None and \
                    math.hypot(tx - px, tz - pz) < radius:
                back += seg
                break
    return round(back / total * 100, 1) if total else None


def visited_area(rows: list[dict], cell: float = CELL_WORLD) -> dict:
    """**没有 fog.json 时的覆盖率替身**：踩过多少个 cell、填满了包围盒的几成。

    只用轨迹坐标（起点 + 目标），不依赖任何引擎数据，所以任何时候都算得出来。
    "踩过的 cell 数 / 包围盒占的 cell 数" = 填充率，能直接看出
    「跑得范围很大，但绝大部分是空的」——这正是现在的问题。
    """
    cells: set[tuple[int, int]] = set()
    for r in rows:
        for kx, kz in (("x", "z"), ("tx", "tz")):
            x, z = _f(r, kx), _f(r, kz)
            if x is None or z is None:
                continue
            cells.add((int(math.floor(x / cell)), int(math.floor(z / cell))))
    if not cells:
        return {"cells": 0, "fill_pct": None}
    nx = max(c[0] for c in cells) - min(c[0] for c in cells) + 1
    ny = max(c[1] for c in cells) - min(c[1] for c in cells) + 1
    return {"cells": len(cells), "fill_pct": round(len(cells) / (nx * ny) * 100, 1),
            "bbox_cells": nx * ny}


# ---------------------------------------------------------------- 可选字段
def ring_metrics(rows: list[dict]) -> dict | None:
    """环序单调性（需要 `ring` 字段，task-3 加的）。缺失返回 None。"""
    rings = [_f(r, "ring") for r in rows]
    rings = [int(r) for r in (x for x in rings if x is not None)]
    if len(rings) < 3:
        return None
    regress: list[tuple[int, int, int]] = []      # (位置, 旧 ring, 新 ring)
    for i, (a, b) in enumerate(zip(rings, rings[1:])):
        if b < a:
            regress.append((i + 1, a, b))
    big = sum(1 for a, b in zip(rings, rings[1:]) if b - a > 1)
    return {"n": len(rings), "ring_min": min(rings), "ring_max": max(rings),
            "regressions": len(regress), "regression_pct": round(len(regress) / (len(rings) - 1) * 100, 1),
            "skips": big, "first_regressions": regress[:10],
            "monotonic": not regress}


def route_metrics(rows: list[dict]) -> dict | None:
    """航点连续性（需要 `route_i` / `route_len`，task-3 加的）。缺失返回 None。

    契约 §6 真机验收第 3 条「单次 explore 决策内航点连续，不再每 14 格
    换方向」——`route_i` 应该逐段 +1，而不是反复归零/跳变。
    """
    idx = [(i, _f(r, "route_i")) for i, r in enumerate(rows)]
    idx = [(i, int(v)) for i, v in idx if v is not None]
    if len(idx) < 3:
        return None
    lens = {int(v) for v in (_f(r, "route_len") for r in rows) if v is not None}
    step = [b - a for (_, a), (_, b) in zip(idx, idx[1:])]
    cont = sum(1 for s in step if s == 1)
    resets = sum(1 for (_, a), (_, b) in zip(idx, idx[1:]) if b <= a)
    return {"n": len(idx), "continuous": cont,
            "continuous_pct": round(cont / len(step) * 100, 1) if step else None,
            "resets": resets, "route_len_values": sorted(lens)[:10],
            "max_route_i": max(a for _, a in idx)}


# ---------------------------------------------------------------- 覆盖率
def fog_coverage(fog_dir: Path | str | None = None) -> dict:
    """读 fog.json 调 agent/fog.py 的 stats()。没有文件就报「无数据」，不崩。

    兼容 stats() 的两种返回：带 `coverage_pct`（新契约 §4 签名）和
    不带（旧的只有 land/sea/unknown）。都缺时按 selfcheck 的算法
    `land/(land+unknown)` 兜底，保证和 selfcheck 显示同一个百分比。
    """
    out: dict = {"ok": False, "reason": "未读取", "checked": str(fog_dir or ""),
                 "land": None, "sea": None, "unknown": None, "frontier": None,
                 "gw": None, "gh": None, "coverage_pct": None,
                 "age_s": None, "stale": None}
    try:
        sys.path.insert(0, str(ROOT / "agent"))
        from fog import Fog  # noqa: PLC0415  延迟导入：没装好或不给 fog 也能跑
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"agent/fog.py 导入失败：{exc}"
        return out

    if fog_dir is None:
        try:
            from bridge import GAME_MOD_DIR  # noqa: PLC0415
            root = Path(GAME_MOD_DIR)
        except Exception:  # noqa: BLE001
            root = FALLBACK_MOD_DIR
    else:
        root = Path(fog_dir)
    out["checked"] = str(root / "fog.json")

    try:
        fg = Fog(root)
        if not fg.load():
            out["reason"] = getattr(fg, "reason", "fog.json 不可用") or "fog.json 不可用"
            return out
        s = fg.stats() or {}
        land = s.get("land")
        unknown = s.get("unknown")
        pct = s.get("coverage_pct")
        if pct is None:                       # 旧 stats() 没有 coverage_pct
            known = (land or 0) + (unknown or 0)
            pct = round(land / known * 100, 1) if known else 0.0
        age = None
        try:
            import time as _time
            age = round(_time.time() - float(fg.mtime), 1)
        except Exception:  # noqa: BLE001
            pass
        out.update({
            "ok": True, "reason": "ok",
            "land": land, "sea": s.get("sea"), "unknown": unknown,
            "frontier": s.get("frontier"), "gw": s.get("gw"), "gh": s.get("gh"),
            "coverage_pct": round(float(pct), 1),
            "age_s": age,
            "stale": (age is not None and age >= float(getattr(fg, "MAX_AGE", 25.0))),
        })
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"读 fog.json 出错：{exc}"
    return out


def worldmap_coverage(path: Path | str | None = None) -> dict:
    """本地策略自己记的探图成果（跨世累积，只能当参考量级）。"""
    p = Path(path) if path else DEFAULT_WORLDMAP
    out = {"ok": False, "cells": None, "span_x": None, "span_z": None, "path": str(p)}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        cells = d.get("explored") or []
        xs = [c[0] for c in cells if isinstance(c, (list, tuple)) and len(c) >= 2]
        zs = [c[1] for c in cells if isinstance(c, (list, tuple)) and len(c) >= 2]
        out.update({"ok": True, "cells": len(cells),
                    "span_x": (max(xs) - min(xs)) if xs else 0,
                    "span_z": (max(zs) - min(zs)) if zs else 0})
    except Exception as exc:  # noqa: BLE001
        out["reason"] = str(exc)
    return out


# ---------------------------------------------------------------- 汇总
def analyze(rows: list[dict], label: str = "", do_fog: bool = False,
            fog_dir: Path | str | None = None) -> dict:
    """把一个窗口算成一个完整指标块。纯函数（除 fog 外），方便单测。"""
    leg = leg_dirs(rows)
    pts = path_points(rows)
    pdirs = path_dirs(pts)
    pm = path_metrics(rows)
    circ = circuit_metrics(rows)

    rep: dict = {
        "label": label,
        "legs": len(rows),
        "ts_first": next((_f(r, "ts") for r in rows if _f(r, "ts") is not None), None),
        "ts_last": next((_f(r, "ts") for r in reversed(rows) if _f(r, "ts") is not None), None),
        "t_first": _f(rows[0], "t") if rows else None,
        "t_last": _f(rows[-1], "t") if rows else None,
        "ok_legs": sum(1 for r in rows if r.get("ok") is True),
        "fail_legs": sum(1 for r in rows if r.get("ok") is False),
        **{k: v for k, v in pm.items() if k not in ("legs", "jumps")},
        "jumps": pm["jumps"],
        # 主口径：实际行走路径
        "turn_path": turn_stats(pdirs),
        # 参考口径：单段意图方向
        "turn_leg": turn_stats(leg),
        # 绕圈口径（和 selfcheck.circuit 一致）
        "circuit": circ,
        "turn_circuit": turn_stats(smooth5(leg)) if len(leg) >= CIRCUIT_MIN_DIRS else turn_stats([]),
        "retrace_pct": retrace_pct(rows),
        "retrace_pct_r10": retrace_pct(rows, radius=10.0),
        "retrace_pct_r30": retrace_pct(rows, radius=30.0),
        "visited": visited_area(rows),
        "ring": ring_metrics(rows),
        "route": route_metrics(rows),
    }
    if do_fog:
        rep["fog"] = fog_coverage(fog_dir)
    return rep


def verdicts(rep: dict, fog: dict | None = None) -> list[dict]:
    """按契约 §6 给每个指标一个判定。

    注意：契约里的「90 步后陆地覆盖率 ≥55%」是**离线模拟**判据，
    真机没有「90 步」这个网格步定义，所以真机侧覆盖率只报数不判定
    （除非 fog.json 真的存在）。
    """
    out: list[dict] = []
    tp = rep.get("turn_path") or {}
    # ★ 判定必须用**未取整**的比值：20/398 = 5.03%，取整成 5.0 会假通过 ≤5%。
    n_turns, gt120 = tp.get("n_turns") or 0, tp.get("gt120") or 0
    if not n_turns or tp.get("gt120_pct") is None:
        out.append({"metric": ">120° 掉头占比", "value": None,
                    "threshold": f"≤ {FLIP120_MAX_PCT:.0f}%", "verdict": "⚪",
                    "note": "段数不足，算不出"})
    else:
        exact = gt120 / n_turns * 100.0
        ok = exact <= FLIP120_MAX_PCT
        out.append({"metric": ">120° 掉头占比", "value": tp.get("gt120_pct"),
                    "threshold": f"≤ {FLIP120_MAX_PCT:.0f}%",
                    "verdict": "✅" if ok else "❌",
                    "note": f"{gt120}/{n_turns} = {exact:.2f}%"
                            f"（主口径=实际行走路径，阈值边界用精确值判）"})

    fog = fog or {}
    if fog.get("ok"):
        cov = fog.get("coverage_pct")
        ok = cov is not None and cov >= COVERAGE_MIN_PCT
        out.append({"metric": "陆地覆盖率（fog.json）", "value": cov,
                    "threshold": f"≥ {COVERAGE_MIN_PCT:.0f}%",
                    "verdict": "✅" if ok else "❌",
                    "note": f"land {fog.get('land')} / unknown {fog.get('unknown')}"})
    else:
        out.append({"metric": "陆地覆盖率（fog.json）", "value": None,
                    "threshold": f"≥ {COVERAGE_MIN_PCT:.0f}%", "verdict": "⚪",
                    "note": f"无数据：{fog.get('reason') or 'fog.json 不存在'}"
                            "（离线模拟项，真机需先跑出新 mod）"})

    eff = rep.get("efficiency_pct")
    out.append({"metric": "推进效率", "value": eff, "threshold": "只报告",
                "verdict": "⚪",
                "note": "契约明说不作主判据：绕圈本来就回到起点"})

    ring = rep.get("ring")
    if ring:
        out.append({"metric": "环序单调性", "value": ring.get("regression_pct"),
                    "threshold": "必须先扫完 ring k 再进 k+1",
                    "verdict": "✅" if ring.get("monotonic") else "❌",
                    "note": f"回退 {ring.get('regressions')} 次 / 跳级 {ring.get('skips')} 次"})
    else:
        out.append({"metric": "环序单调性", "value": None,
                    "threshold": "必须先扫完 ring k 再进 k+1", "verdict": "⚪",
                    "note": "无数据：轨迹里没有 ring 字段（等 task-3 上线）"})

    route = rep.get("route")
    if route:
        ok = (route.get("continuous_pct") or 0) >= 90
        out.append({"metric": "航点连续性", "value": route.get("continuous_pct"),
                    "threshold": "route_i 逐段 +1（≥90%）",
                    "verdict": "✅" if ok else "❌",
                    "note": f"重置 {route.get('resets')} 次"})
    else:
        out.append({"metric": "航点连续性", "value": None,
                    "threshold": "route_i 逐段 +1（≥90%）", "verdict": "⚪",
                    "note": "无数据：轨迹里没有 route_i 字段（等 task-3 上线）"})

    rp = rep.get("retrace_pct")
    out.append({"metric": "回访率（本工具建议）", "value": rp,
                "threshold": f"≤ {RETRACE_WARN_PCT:.0f}%（建议值）",
                "verdict": "⚪" if rp is None else ("⚠️" if rp > RETRACE_WARN_PCT else "✅"),
                "note": "踩回 20 格内已走过区域的路程占比——「反复折返」的直接度量"})
    return out


# ---------------------------------------------------------------- 渲染
def render(rep: dict, windows: list[dict], meta: dict, verds: list[dict],
           fog: dict | None, worldmap: dict | None, notes: list[str]) -> str:
    L: list[str] = []
    ts0, ts1 = rep.get("ts_first"), rep.get("ts_last")
    L.append("")
    L.append("探索质量报告")
    L.append(f"  轨迹  {meta.get('path')}")
    if meta.get("bad_lines") or meta.get("skipped"):
        L.append(f"  ⚠️  跳过坏行 {meta.get('bad_lines', 0)} / 缺坐标行 {meta.get('skipped', 0)}")
    L.append(f"  窗口  {rep.get('label') or '全部'}：{rep.get('legs')} 段，"
             f"游戏时间 {_fmt(ts0, 0)} → {_fmt(ts1, 0)}")
    okn, failn = rep.get("ok_legs"), rep.get("fail_legs")
    if okn is not None:
        rate = (okn / (okn + failn) * 100) if (okn + failn) else None
        L.append(f"  走通  {okn}/{okn + failn}（{_fmt(rate, 1, '%')}），失败 {failn} 段")
    L.append("")

    # ---- 多窗口对比
    if len(windows) > 1:
        cols = [("窗口", 12, "l"), ("段数", 5, "r"), ("总路程", 9, "r"),
                ("净位移", 8, "r"), ("推进效率", 9, "r"), ("包围盒", 15, "l"),
                ("平均转角", 9, "r"), ("中位", 7, "r"), (">90°", 11, "r"),
                (">120°", 11, "r"), ("回访率", 8, "r"), ("circuit.flip", 13, "r")]
        L.append("┌─ 多窗口对比 ─────────────────────────────────────────────────")
        L.append("  " + " ".join(_pad(c, w, a) for c, w, a in cols))
        L.append("  " + "─" * (sum(w for _, w, _ in cols) + len(cols) - 1))
        for w in windows:
            t = w.get("turn_path") or {}
            box = (f"{_fmt(w.get('span_x'))}×{_fmt(w.get('span_z'))}")
            vals = [
                w.get("label") or "", w.get("legs"), _fmt(w.get("total_dist")),
                _fmt(w.get("net")), _fmt(w.get("efficiency_pct"), 1, "%"),
                box, _fmt(t.get("mean"), 1, "°"), _fmt(t.get("median"), 1, "°"),
                f"{t.get('gt90', 0)} ({_fmt(t.get('gt90_pct'), 1, '%')})",
                f"{t.get('gt120', 0)} ({_fmt(t.get('gt120_pct'), 1, '%')})",
                _fmt(w.get("retrace_pct"), 1, "%"),
                ((w.get("circuit") or {}).get("flip")),
            ]
            L.append("  " + " ".join(_pad(v, wd, al) for v, (_, wd, al) in zip(vals, cols)))
        L.append("└" + "─" * 64)
        L.append("")

    # ---- 契约判定
    L.append("┌─ 契约 §6 判定 ───────────────────────────────────────────────")
    head = [("", 3, "l"), ("指标", 22, "l"), ("实测", 10, "r"),
            ("阈值", 26, "l"), ("说明", 40, "l")]
    L.append("  " + " ".join(_pad(c, w, a) for c, w, a in head))
    L.append("  " + "─" * 100)
    for v in verds:
        val = "—" if v.get("value") is None else (
            f"{v['value']:g}" if isinstance(v["value"], (int, float)) else str(v["value"]))
        row = [v.get("verdict", ""), v.get("metric", ""), val,
               v.get("threshold", ""), v.get("note", "")]
        L.append("  " + " ".join(_pad(x, wd, al) for x, (_, wd, al) in zip(row, head)))
    L.append("└" + "─" * 100)
    L.append("")

    # ---- 细节
    t = rep.get("turn_path") or {}
    tl = rep.get("turn_leg") or {}
    tc = rep.get("turn_circuit") or {}
    circ = rep.get("circuit") or {}
    vis = rep.get("visited") or {}
    L.append("┌─ 细节 ───────────────────────────────────────────────────────")
    L.append(f"  行进  总路程 {_fmt(rep.get('total_dist'))} 格"
             f"（剔除瞬移 {_fmt(rep.get('total_dist_clean'))}）"
             f" | 净位移 {_fmt(rep.get('net'))} 格"
             f" | 推进效率 {_fmt(rep.get('efficiency_pct'), 1, '%')}"
             f"（clean {_fmt(rep.get('efficiency_clean_pct'), 1, '%')}）")
    L.append(f"  范围  包围盒 {_fmt(rep.get('span_x'))} × {_fmt(rep.get('span_z'))} 格"
             f"（面积 {_fmt(rep.get('area'), 0)}）"
             f" | 踩过 {vis.get('cells', 0)} 个 32 格 cell，"
             f"填充率 {_fmt(vis.get('fill_pct'), 1, '%')}")
    L.append(f"  转角  path 口径 mean {_fmt(t.get('mean'), 1, '°')} / "
             f"med {_fmt(t.get('median'), 1, '°')} / "
             f">90° {t.get('gt90', 0)} >120° {t.get('gt120', 0)} >150° {t.get('gt150', 0)}"
             f"（共 {t.get('n_turns', 0)} 次）")
    L.append(f"        leg 口径 mean {_fmt(tl.get('mean'), 1, '°')} / "
             f"med {_fmt(tl.get('median'), 1, '°')} / "
             f">90° {tl.get('gt90', 0)} >120° {tl.get('gt120', 0)}")
    L.append(f"        5点平滑口径 mean {_fmt(tc.get('mean'), 1, '°')} / "
             f"med {_fmt(tc.get('median'), 1, '°')} / "
             f">57.3° {tc.get('gt90', 0)}")
    L.append(f"  circuit  segments {circ.get('segments', 0)} | "
             f"sweep {_fmt(circ.get('sweep'), 1, '°')}（一圈=360°）| "
             f"flip {circ.get('flip', 0)} 次（>57.3° 平滑拐弯）")
    L.append(f"  回访率 {_fmt(rep.get('retrace_pct'), 1, '%')}"
             f"（20 格内 / 10 格 {_fmt(rep.get('retrace_pct_r10'), 1, '%')}"
             f" / 30 格 {_fmt(rep.get('retrace_pct_r30'), 1, '%')}）"
             f" ← 「反复折返」的直接度量")
    if rep.get("teleports"):
        L.append(f"  ⚠️  检出 {rep['teleports']} 次瞬移（死亡重生/换世界），"
                 f"位置 {rep.get('teleport_gaps')}，跳幅 {[g for _, g in (rep.get('jumps') or [])]}")
    else:
        L.append("  瞬移  无")
    ring = rep.get("ring")
    L.append("  环序  " + (f"ring {ring.get('ring_min')}..{ring.get('ring_max')}，"
                          f"回退 {ring.get('regressions')} 次，跳级 {ring.get('skips')} 次，"
                          f"{'单调 ✅' if ring.get('monotonic') else '有回退 ❌'}"
                          if ring else "无数据（轨迹无 ring 字段）"))
    route = rep.get("route")
    L.append("  航点  " + (f"route_i 连续 {route.get('continuous')}/{route.get('n')}"
                          f"（{_fmt(route.get('continuous_pct'), 1, '%')}），"
                          f"重置 {route.get('resets')} 次"
                          if route else "无数据（轨迹无 route_i 字段）"))
    if fog is not None:
        if fog.get("ok"):
            L.append(f"  覆盖率 {_fmt(fog.get('coverage_pct'), 1, '%')}"
                     f"（land {fog.get('land')} / sea {fog.get('sea')} / "
                     f"unknown {fog.get('unknown')} / frontier {fog.get('frontier')}"
                     f"，{fog.get('gw')}×{fog.get('gh')} cell）"
                     + ("  ⚠️ 数据过期" if fog.get("stale") else ""))
        else:
            L.append(f"  覆盖率 无数据（{fog.get('reason')}）")
            L.append(f"         查过：{fog.get('checked')}")
    if worldmap and worldmap.get("ok"):
        L.append(f"  参考  worldmap_state 已记录 {worldmap.get('cells')} 个 cell，"
                 f"跨世累积跨度 {worldmap.get('span_x')} × {worldmap.get('span_z')}"
                 f"（跨世累积，不能直接当本次覆盖率）")
    L.append("└" + "─" * 100)
    if notes:
        L.append("")
        for n in notes:
            L.append(f"  ※ {n}")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- main
def cross_check(rows: list[dict], ns: list[int]) -> list[str]:
    """和 tools/selfcheck.py::circuit() 逐窗口核对，防止两处算法漂移。"""
    msgs: list[str] = []
    try:
        sys.path.insert(0, str(ROOT / "tools"))
        import selfcheck as sc  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        return [f"cross-check 跳过：导入 selfcheck 失败（{exc}）"]
    for n in ns:
        try:
            theirs = sc.circuit(n)
        except Exception as exc:  # noqa: BLE001
            msgs.append(f"cross-check n={n} 失败：{exc}")
            continue
        mine = circuit_metrics(rows[-n:])
        same = (theirs.get("segments") == mine.get("segments")
                and theirs.get("flip") == mine.get("flip")
                and abs(float(theirs.get("sweep") or 0) - float(mine.get("sweep") or 0)) < 0.05
                and bool(theirs.get("usable")) == bool(mine.get("usable")))
        msgs.append(f"cross-check n={n}: {'✅ 一致' if same else '❌ 不一致'} "
                    f"selfcheck={theirs} mine={mine}")
    return msgs


def _utf8_stdout() -> None:
    """Windows 控制台默认 GBK，打 ✅/❌/⚠️ 会 UnicodeEncodeError。

    这个工具的输出要被人和脚本同时读，直接强制 UTF-8；
    万一底层还是接不住（重定向到 GBK 文件），退化成 '?' 而不是崩溃。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 老 Python / 已包装流
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdout()
    ap = argparse.ArgumentParser(
        description="探索质量指标（对照 docs/explore-contract.md §6）")
    ap.add_argument("--trace", default=None, help="轨迹文件，默认 logs/explore_trace.jsonl")
    ap.add_argument("--last", type=int, default=None, help="只看最近 N 段")
    ap.add_argument("--since", default=None, help="起始时间：ISO 或 epoch 秒")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--windows", default="all,400,100",
                    help="多窗口对比，逗号分隔（all 或整数），默认 all,400,100")
    ap.add_argument("--fog-dir", default=None, help="fog.json 所在目录（默认游戏 mod 目录）")
    ap.add_argument("--no-fog", action="store_true", help="不读 fog.json")
    ap.add_argument("--no-worldmap", action="store_true", help="不读 worldmap_state.json")
    ap.add_argument("--cross-check", action="store_true",
                    help="和 tools/selfcheck.py::circuit() 对账")
    args = ap.parse_args(argv)

    rows, meta = load_trace(args.trace)
    if not rows:
        msg = meta.get("reason") or "没有轨迹数据"
        if args.json:
            print(json.dumps({"ok": False, "reason": msg, "trace": meta},
                             ensure_ascii=False, indent=2))
        else:
            print(f"探索质量报告\n  无数据：{msg}\n  查过：{meta.get('path')}")
        return 2

    since = None
    if args.since:
        try:
            since = parse_since(args.since)
        except ValueError as exc:
            print(f"参数错误：{exc}", file=sys.stderr)
            return 2

    sel = select_window(rows, args.last, since)
    label = (f"最近 {args.last}" if args.last else "全部") + \
            ("（含 --since）" if since is not None else "")

    # 窗口为空（--last 0 / --since 过滤掉全部）时，主表没东西可看；
    # 此时对比表也别印——否则会让人误以为「这个窗口的数据长那样」。
    if not sel:
        msg = ("--since 之后没有数据" if since is not None
               else f"--last {args.last} 得到空窗口")
        if args.json:
            print(json.dumps({"ok": False, "reason": msg, "trace": meta},
                             ensure_ascii=False, indent=2))
        else:
            print(f"探索质量报告\n  轨迹  {meta.get('path')}\n  无数据：{msg}")
        return 2

    do_fog = not args.no_fog
    rep = analyze(sel, label=label, do_fog=do_fog, fog_dir=args.fog_dir)
    fog = rep.get("fog")
    worldmap = None if args.no_worldmap else worldmap_coverage()
    verds = verdicts(rep, fog)

    # 多窗口：都在**已按 --since 过滤**的数据上取，否则 --since 只管主窗口、
    # 对比表却悄悄用了全量，两张表会指向不同的时间范围。
    pool = select_window(rows, None, since)
    windows: list[dict] = []
    for tok in (args.windows or "").split(","):
        tok = tok.strip().lower()
        if not tok:
            continue
        try:
            n = len(pool) if tok == "all" else int(tok)
        except ValueError:
            continue
        if n <= 0 or n > len(pool):
            continue
        if any(w.get("_n") == n for w in windows):
            continue
        sub = analyze(select_window(pool, None if tok == "all" else n, None),
                      label="全部" if tok == "all" else f"最近{n}")
        sub["_n"] = n
        windows.append(sub)

    notes: list[str] = []
    if meta.get("bad_lines"):
        notes.append(f"轨迹里有 {meta['bad_lines']} 行不是合法 JSON，已跳过。")
    if rep.get("teleports"):
        notes.append(
            "总路程里含瞬移跳变（死亡重生/换世界），实测 "
            f"{[g for _, g in (rep.get('jumps') or [])]} 格；"
            f"剔除后的实际行走路程是 {rep.get('total_dist_clean')} 格，"
            f"推进效率 clean 口径 {rep.get('efficiency_clean_pct')}%。"
            "对外引用基线时请说明用哪个口径。")
    if not (fog or {}).get("ok"):
        notes.append("覆盖率读不到 fog.json——位图还没造出来（见契约 §0）。"
                     "本报告的「踩过 cell / 填充率」是纯轨迹的覆盖率替身。")
    if args.cross_check:
        ns: list[int] = [len(rows)]
        for w in windows:
            n = w.get("_n")
            if isinstance(n, int) and n not in ns:
                ns.append(n)
        notes.extend(cross_check(rows, sorted(ns)))

    if args.json:
        payload = {
            "ok": True,
            "trace": meta,
            "window": {k: v for k, v in rep.items()
                       if k not in ("fog", "ring", "route", "visited", "turn_leg",
                                    "turn_circuit", "circuit", "jumps")},
            "turn_path": rep.get("turn_path"),
            "turn_leg": rep.get("turn_leg"),
            "turn_circuit": rep.get("turn_circuit"),
            "circuit": rep.get("circuit"),
            "visited": rep.get("visited"),
            "ring": rep.get("ring"),
            "route": rep.get("route"),
            "teleport_jumps": rep.get("jumps"),
            "fog": fog,
            "worldmap": worldmap,
            "verdicts": verds,
            "windows": [{k: v for k, v in w.items() if k != "_n"} for w in windows],
            "notes": notes,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(render(rep, windows, meta, verds, fog, worldmap, notes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
