"""轨迹可视化：把人物走过的路径 + 海岸线折线 + 离岸距离画成图。

为什么需要它：用户反复说"感觉你好像看不到""走着走着就往内陆去了"。
看日志里的坐标数字根本看不出形状——必须画出来才知道是贴岸、兜圈还是
被拽进内陆。这个工具就是给调轨迹算法用的眼睛。

数据源（都已在盘上，不需要改 mod）：
  logs/explore_trace.jsonl   每段：起点(x,z)、目标(tx,tz)、ok、cn(最近海岸方向,距离)
  logs/mode.json             当前海岸线折线 coast_pts、离岸目标 target、实际 dist
  <mod>/fog.json             已探位图（可选，画成底图）

用法：
  python tools/plot_track.py                  # 最近 300 段
  python tools/plot_track.py --last 800
  python tools/plot_track.py --since 1793978589
  python tools/plot_track.py --out logs/track.png
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACE = ROOT / "logs" / "explore_trace.jsonl"
MODE_STATE = ROOT / "logs" / "mode.json"
GAME_MOD = Path(
    r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe"
)


def load_trace(last: int | None = None, since: float | None = None):
    rows = []
    if not TRACE.exists():
        return rows
    for line in TRACE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if since is not None and float(d.get("t") or 0) < since:
            continue
        if "x" not in d or "z" not in d:
            continue
        rows.append(d)
    if last:
        rows = rows[-last:]
    return rows


def load_coast_pts() -> list[tuple[float, float]]:
    try:
        m = json.loads(MODE_STATE.read_text(encoding="utf-8"))
        return [tuple(p) for p in (m.get("coast_pts") or []) if len(p) == 2]
    except Exception:  # noqa: BLE001
        return []


def load_fog_cells():
    """已探格子（cell 中心世界坐标）+ 海格子。用于画底图。"""
    p = GAME_MOD / "fog.json"
    if not p.exists():
        return [], [], None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return [], [], None
    if d.get("ver") != 2:
        return [], [], None
    cell = int(d.get("cell") or 8)
    gw, gh = int(d.get("gw") or 0), int(d.get("gh") or 0)
    w, h = float(d.get("w") or 0), float(d.get("h") or 0)
    rev, ter = d.get("rev") or "", d.get("ter") or ""
    if len(rev) != gw * gh or len(ter) != gw * gh:
        return [], [], None
    TILE = 4
    land, sea = [], []
    for gz in range(gh):
        for gx in range(gw):
            i = gz * gw + gx
            if rev[i] != "1":
                continue
            wx = (gx * cell + cell / 2 - w / 2.0) * TILE
            wz = (gz * cell + cell / 2 - h / 2.0) * TILE
            (sea if ter[i] == "1" else land).append((wx, wz, cell * TILE))
    return land, sea, cell


JUMP = 120.0    # 相邻段起点位移超过这个值 = 转世/换世界的坐标跳变


def split_runs(rows):
    """按"瞬移"切成若干连续片段（每一世/每个世界一段）。

    ★ 这个切分是必须的：trace 是跨世累积的，200 段里混着多次死亡重生。
      不切开就会把"上个世界死在 A、下个世界生在 B"连成一条横跨全图的
      直线，画出来像"AI 在满地图乱窜"，实际那是两次不同的世。
      同时效率/包围盒这类指标也会被跳变彻底污染（实测净位移被撑到
      1280×1024、效率假性 8%）。
    """
    runs: list[list[dict]] = []
    cur: list[dict] = []
    prev = None
    for r in rows:
        p = (r["x"], r["z"])
        if prev is not None and math.dist(p, prev) > JUMP:
            if cur:
                runs.append(cur)
            cur = []
        cur.append(r)
        prev = p
    if cur:
        runs.append(cur)
    return runs


def render(rows, coast, land, sea, out: Path, title: str,
           show_targets: bool = True, show_coast: bool = True) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except ImportError:
        print("需要 matplotlib：python -m pip install matplotlib")
        return False

    fig, ax = plt.subplots(figsize=(13, 11), dpi=110)
    ax.set_facecolor("#1b1b1b")
    fig.patch.set_facecolor("#111111")

    # 已探陆地/海 底图
    for x, z, s in sea:
        ax.add_patch(Rectangle((x - s / 2, z - s / 2), s, s,
                               facecolor="#123048", edgecolor="none", zorder=1))
    for x, z, s in land:
        ax.add_patch(Rectangle((x - s / 2, z - s / 2), s, s,
                               facecolor="#2f3a22", edgecolor="none", zorder=1))

    # 海岸线折线（mode.coast_pts）——内缩算法的输入
    if coast:
        cx = [p[0] for p in coast]
        cz = [p[1] for p in coast]
        ax.plot(cx, cz, "-o", color="#ffb000", lw=1.6, ms=3,
                label="coast_pts (岸线折线)", zorder=4)

    # 走动轨迹：按"世"分段画，瞬移处断开（不能连成一条跨图直线）
    runs = split_runs(rows)
    if rows:
        colors = ["#5fd7ff", "#7CFFB2", "#FFD166", "#FF7AD9", "#B39DDB",
                  "#FF9F6E", "#8CE99A", "#74C0FC"]
        for i, run in enumerate(runs):
            if len(run) < 2:
                continue
            px = [r["x"] for r in run]
            pz = [r["z"] for r in run]
            ax.plot(px, pz, "-", color=colors[i % len(colors)], lw=1.5,
                    alpha=0.95, zorder=5,
                    label="行走轨迹" if i == 0 else f"轨迹#{i+1}")
            ax.scatter([px[0]], [pz[0]], s=70, c=colors[i % len(colors)],
                       marker="o", edgecolors="black", zorder=7)
            ax.scatter([px[-1]], [pz[-1]], s=90, c=colors[i % len(colors)],
                       marker="*", edgecolors="black", zorder=7)
        if show_targets:
            tx = [r.get("tx", r["x"]) for r in rows]
            tz = [r.get("tz", r["z"]) for r in rows]
            ax.scatter(tx, tz, s=7, c="#888888", alpha=0.30,
                       label="每段目标点", zorder=3)
        fails = [(r["x"], r["z"]) for r in rows if not r.get("ok")]
        if fails:
            ax.scatter([f[0] for f in fails], [f[1] for f in fails],
                       s=26, c="#ff3b3b", marker="x", label="失败段起点",
                       zorder=6)
        ds = [r["cn"][1] for r in rows
              if isinstance(r.get("cn"), (list, tuple)) and len(r["cn"]) >= 2]
        if ds:
            ax.text(0.02, 0.98,
                    "离岸距离: 平均 %.1f  中位 %.1f  最大 %.0f  |  超过30格 %.0f%%"
                    "   |  共 %d 段/切出 %d 世"
                    % (sum(ds) / len(ds), sorted(ds)[len(ds) // 2], max(ds),
                       100.0 * sum(1 for d in ds if d > 30) / len(ds),
                       len(rows), len(runs)),
                    transform=ax.transAxes, color="#ffd166", va="top",
                    fontsize=10, zorder=10)

    ax.set_aspect("equal", adjustable="datalim")
    ax.grid(color="#333333", lw=0.4, alpha=0.5)
    ax.tick_params(colors="#aaaaaa")
    for s in ax.spines.values():
        s.set_color("#444444")
    ax.set_xlabel("x", color="#aaaaaa")
    ax.set_ylabel("z", color="#aaaaaa")
    ax.set_title(title, color="#dddddd", fontsize=12)
    leg = ax.legend(loc="lower right", facecolor="#222222",
                    edgecolor="#555555", fontsize=9)
    for t in leg.get_texts():
        t.set_color("#dddddd")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def render_detail(rows, coast, land, sea, out: Path, title: str,
                  last_n: int = 60) -> bool:
    """逐段细节图：把最近 N 段放大，画出每段的目标点和落点。

    为什么要这张图：总览图只能看出"在打转"，看不出**每一段到底想去哪**。
    用户说"走着走着往内陆去了"——需要看清目标点(tx,tz)是落在岸线内侧
    还是外侧、落点相对目标偏了多少。
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except ImportError:
        return False

    runs = split_runs(rows)
    run = max(runs, key=len) if runs else []
    if len(run) < 3:
        return False
    run = run[-last_n:]

    fig, ax = plt.subplots(figsize=(13, 11), dpi=110)
    ax.set_facecolor("#1b1b1b")
    fig.patch.set_facecolor("#111111")
    for x, z, s in sea:
        ax.add_patch(Rectangle((x - s / 2, z - s / 2), s, s,
                               facecolor="#123048", edgecolor="none", zorder=1))
    for x, z, s in land:
        ax.add_patch(Rectangle((x - s / 2, z - s / 2), s, s,
                               facecolor="#2f3a22", edgecolor="none", zorder=1))
    if coast:
        ax.plot([p[0] for p in coast], [p[1] for p in coast], "-o",
                color="#ffb000", lw=1.8, ms=4, label="coast_pts 岸线折线",
                zorder=4)

    px = [r["x"] for r in run]
    pz = [r["z"] for r in run]
    ax.plot(px, pz, "-", color="#5fd7ff", lw=1.6, zorder=5, label="实际轨迹")

    # 每段：起点(实心) → 目标(空心圈) 用细箭头连
    for i, r in enumerate(run):
        tx, tz = r.get("tx"), r.get("tz")
        if tx is None or tz is None:
            continue
        ok = r.get("ok")
        col = "#66ff99" if ok else "#ff5555"
        ax.annotate("", xy=(tx, tz), xytext=(r["x"], r["z"]),
                    arrowprops=dict(arrowstyle="->", color=col, lw=0.9,
                                    alpha=0.75), zorder=6)
        ax.scatter([tx], [tz], s=30, facecolors="none", edgecolors=col,
                   lw=1.1, zorder=7)
        if i % 5 == 0:
            ax.text(r["x"], r["z"], str(i), color="#cccccc", fontsize=7,
                    zorder=8)

    # mode.json 的当前目标点（诊断用：它想去哪）
    try:
        _m = json.loads(MODE_STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        _m = {}
    g = _m.get("goal")
    if isinstance(g, (list, tuple)) and len(g) == 2:
        ax.scatter([g[0]], [g[1]], s=220, marker="P", c="#00e5ff",
                   edgecolors="white", lw=1.2, zorder=9,
                   label=f"mode.goal ({_m.get('goal_src')})")
        ax.annotate("", xy=(g[0], g[1]), xytext=(px[-1], pz[-1]),
                    arrowprops=dict(arrowstyle="->", color="#00e5ff",
                                    lw=1.6, alpha=0.9), zorder=8)

    ds = [r["cn"][1] for r in run
          if isinstance(r.get("cn"), (list, tuple)) and len(r["cn"]) >= 2]
    if ds:
        ax.text(0.02, 0.98,
                "最近 %d 段：离岸 平均%.1f 中位%.1f 最大%.0f | 超30格 %.0f%%"
                % (len(run), sum(ds) / len(ds), sorted(ds)[len(ds) // 2],
                   max(ds), 100.0 * sum(1 for d in ds if d > 30) / len(ds)),
                transform=ax.transAxes, color="#ffd166", va="top", fontsize=10)
    ax.set_aspect("equal", adjustable="datalim")
    ax.grid(color="#333333", lw=0.4, alpha=0.5)
    ax.tick_params(colors="#aaaaaa")
    for s in ax.spines.values():
        s.set_color("#444444")
    ax.set_xlabel("x", color="#aaaaaa")
    ax.set_ylabel("z", color="#aaaaaa")
    ax.set_title(title, color="#dddddd", fontsize=12)
    leg = ax.legend(loc="lower right", facecolor="#222222",
                    edgecolor="#555555", fontsize=9)
    for t in leg.get_texts():
        t.set_color("#dddddd")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=int, default=300)
    ap.add_argument("--since", type=float, default=None,
                    help="墙钟时间戳下限（trace 的 t 字段）")
    ap.add_argument("--out", default=str(ROOT / "logs" / "track.png"))
    ap.add_argument("--json", action="store_true", help="只输出统计，不画图")
    ap.add_argument("--detail", action="store_true",
                    help="额外画逐段细节图（目标点/落点箭头）")
    ap.add_argument("--detail-n", type=int, default=60)
    args = ap.parse_args()

    rows = load_trace(args.last, args.since)
    coast = load_coast_pts()
    land, sea, cell = load_fog_cells()

    if not rows:
        print("没有轨迹数据")
        return 1

    xs = [r["x"] for r in rows]
    zs = [r["z"] for r in rows]
    runs = split_runs(rows)
    # ★ 只统计"同一世内"的位移：跨世的坐标跳变会把总路程和净位移
    #   一起撑爆（实测 200 段被跳变算成 8707 格路程、1280x1024 包围盒）。
    path = 0.0
    for run in runs:
        for i in range(len(run) - 1):
            path += math.dist((run[i]["x"], run[i]["z"]),
                              (run[i + 1]["x"], run[i + 1]["z"]))
    longest = max(runs, key=len) if runs else []
    net = (math.dist((longest[0]["x"], longest[0]["z"]),
                     (longest[-1]["x"], longest[-1]["z"])) if len(longest) > 1 else 0.0)
    ds = [r["cn"][1] for r in rows
          if isinstance(r.get("cn"), (list, tuple)) and len(r["cn"]) >= 2]

    lx = [r["x"] for r in longest] or [0.0]
    lz = [r["z"] for r in longest] or [0.0]
    stat = {
        "segments": len(rows),
        "lives": len(runs),
        "longest_run": len(longest),
        "path": round(path, 1),
        "net": round(net, 1),
        "efficiency_pct": round(net / path * 100, 1) if path else 0.0,
        "bbox": [round(max(lx) - min(lx), 1), round(max(lz) - min(lz), 1)],
        "start": ([round(longest[0]["x"], 1), round(longest[0]["z"], 1)]
                  if longest else None),
        "end": ([round(longest[-1]["x"], 1), round(longest[-1]["z"], 1)]
                if longest else None),
        "fail_pct": round(100 * sum(1 for r in rows if not r.get("ok")) / len(rows), 1),
        "coast_pts": len(coast),
        "fog_land": len(land),
        "fog_sea": len(sea),
    }
    if ds:
        stat["dist_to_sea"] = {
            "avg": round(sum(ds) / len(ds), 1),
            "median": round(sorted(ds)[len(ds) // 2], 1),
            "max": round(max(ds), 1),
            "min": round(min(ds), 1),
            "over_30_pct": round(100 * sum(1 for d in ds if d > 30) / len(ds), 1),
        }
    if args.json:
        print(json.dumps(stat, ensure_ascii=False, indent=2))
        return 0

    print("轨迹统计：")
    for k, v in stat.items():
        print(f"  {k}: {v}")
    title = (f"轨迹 {len(rows)} 段 | 包围盒 {stat['bbox'][0]}×{stat['bbox'][1]} | "
             f"效率 {stat['efficiency_pct']}% | 失败 {stat['fail_pct']}%")
    out = Path(args.out)
    if render(rows, coast, land, sea, out, title):
        print(f"\n总览图：{out}")
    if args.detail:
        dpath = out.with_name(out.stem + "_detail" + out.suffix)
        if render_detail(rows, coast, land, sea, dpath,
                         "逐段细节：箭头=这一段想去哪", args.detail_n):
            print(f"细节图：{dpath}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
