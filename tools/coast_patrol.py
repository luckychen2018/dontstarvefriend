"""海岸巡逻器：贴着平滑海岸、绕开障碍、只朝未探明的海岸 frontier 走。

这和通用 AI 的 drive 分开：drive 负责活下去（采集/火/战斗），这里只做
"海岸线探索"这一件事，所以可以：
    * 强制 0.05s 采样（框跟手）；
    * 用引擎地形 + coast.json 细网格 + 实体障碍做 1-tile A*；
    * 用 fog.rev 只选未探明的海岸 frontier，不在已探区打转；
    * 遇到蜘蛛/蜂/猎犬或血量低就停/撤，不跟它们硬拼。

用法（先停掉 AI！）：
    python tools/coast_patrol.py --minutes 5
    python tools/coast_patrol.py --minutes 5 --retry     # 死亡屏自动重开一世
    python tools/coast_patrol.py --dry-run --legs 3      # 只看规划，不走路
"""

from __future__ import annotations

import argparse
import heapq
import math
import os
import sys
import time
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402
from fog import Fog  # noqa: E402
from coast import Coast  # noqa: E402

TILE = 4.0
SAMPLE_SEC = 0.05
THREAT_PREFABS = {
    "spider", "spider_warrior", "spider_hider", "spider_spitter", "spider_dropper",
    "hound", "firehound", "icehound", "killerbee", "bee", "tentacle",
    "tentacle_pillar", "merm", "merm_guard", "frog", "mosquito", "bat", "slurper",
    "beefalo", "koalefant", "walrus", "mac_tusk", "pigguard", "werepig",
}
# 会挡路的实体（树/矿/建筑）。只按组件+名单，宁少勿多，别把草挡了。
BLOCK_PREFABS = {
    "evergreen", "evergreen_sparse", "deciduoustree", "birch", "marsh_tree",
    "rock1", "rock2", "rock_ice", "boulder", "boulder_ice", "flintlessrock",
    "pig_house", "pig_house_snow", "pig_house_fire", "rabbit_hole",
    "spiderden", "spiderden_2", "spiderden_3", "beehive", "beebox",
    "wall_stone", "wall_wood", "wall_hay", "wall_ruins",
}


def _now() -> str:
    return time.strftime("%H:%M:%S")


def _dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _read(bridge: FileBridge) -> dict | None:
    try:
        st = bridge.read_state(force=True)
    except Exception:
        return None
    if not isinstance(st, dict) or not isinstance(st.get("player"), dict):
        return None
    return st


def _alive(st: dict | None) -> bool:
    if not st:
        return False
    p = st.get("player") or {}
    return float(p.get("health") or 0) > 0


def _ensure_world(bridge: FileBridge, retry: bool) -> dict | None:
    st = _read(bridge)
    if _alive(st):
        return st
    if not retry:
        print("角色不在世界里（死亡/主菜单）。加 --retry 或先手动重开。")
        return None
    print("角色不在世界里，发 newgame 重开（会删当前死亡档，引擎自带重试流程）")
    bridge.send("newgame")
    t0 = time.time()
    old_boot = (st or {}).get("boot")
    while time.time() - t0 < 120:
        time.sleep(2)
        st = _read(bridge)
        if _alive(st) and (old_boot is None or st.get("boot") != old_boot):
            print("新世界已就绪")
            return st
    print("等新世界超时")
    return _read(bridge) if _alive(_read(bridge)) else None


def _jump(bridge: FileBridge, x: float, z: float, wait_s: float = 1.2) -> None:
    bridge.send("goto", x=f"{x:.1f}", z=f"{z:.1f}")
    time.sleep(wait_s)


def _flee(bridge: FileBridge, st: dict, threat: dict) -> None:
    p = st.get("player") or {}
    px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
    tx, tz = float(threat.get("x") or px), float(threat.get("z") or pz)
    dx, dz = px - tx, pz - tz
    d = math.hypot(dx, dz) or 1.0
    print(f"  威胁 {threat.get('prefab')} 距离 {d:.1f}，后撤")
    bridge.send("stop")
    for k in (1, 2, 3):
        _jump(bridge, px + dx / d * 14 * k, pz + dz / d * 14 * k, 1.5)
        st2 = _read(bridge) or {}
        p2 = st2.get("player") or {}
        if float(p2.get("health") or 0) <= 0:
            break


def _nearest_threat(st: dict) -> dict | None:
    p = st.get("player") or {}
    px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
    best = None
    for e in st.get("entities") or []:
        prefab = str(e.get("prefab") or "")
        if prefab not in THREAT_PREFABS:
            continue
        if "companion" in (e.get("tags") or []):
            continue
        d = _dist((px, pz), (float(e.get("x") or 0), float(e.get("z") or 0)))
        if d <= 12 and (best is None or d < best[0]):
            best = (d, e)
    return best[1] if best else None


def _reachable_land(fog: Fog, start: tuple[int, int]) -> dict[int, int]:
    """fog cell 上的陆地 BFS，返回 cell→步距。"""
    gw = fog.gw
    q = deque([start])
    dist = {start[1] * gw + start[0]: 0}
    while q:
        gx, gz = q.popleft()
        base = gz * gw + gx
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, nz = gx + dx, gz + dz
            if not (0 <= nx < gw and 0 <= nz < fog.gh):
                continue
            j = nz * gw + nx
            if j in dist:
                continue
            if fog.ter[nz][nx] != "0":
                continue
            dist[j] = dist[base] + 1
            q.append((nx, nz))
    return dist


def _coast_goal(fog: Fog, st: dict) -> tuple[float, float] | None:
    """最近的、可达的、未探明且挨着海的地形 cell；没有就退任意未探陆地。"""
    p = st.get("player") or {}
    px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
    gx, gz = fog.world_to_cell(px, pz)
    # 玩家脚下不是已知陆地：就近找一块
    if not (0 <= gx < fog.gw and 0 <= gz < fog.gh and fog.ter[gz][gx] == "0"):
        cand = None
        for z2 in range(fog.gh):
            for x2 in range(fog.gw):
                if fog.ter[z2][x2] != "0":
                    continue
                wx, wz = fog.cell_to_world(x2, z2)
                d = (wx - px) ** 2 + (wz - pz) ** 2
                if cand is None or d < cand[0]:
                    cand = (d, x2, z2)
        if cand is None:
            return None
        gx, gz = cand[1], cand[2]
    reach = _reachable_land(fog, (gx, gz))
    best_coast = None
    best_any = None
    for i, bd in reach.items():
        zg, xg = divmod(i, fog.gw)
        if fog.rev[zg][xg] == "1" or fog.ter[zg][xg] != "0":
            continue
        wx, wz = fog.cell_to_world(xg, zg)
        if best_any is None or bd < best_any[0]:
            best_any = (bd, wx, wz)
        near_sea = any(
            0 <= xg + dx < fog.gw and 0 <= zg + dz < fog.gh
            and fog.ter[zg + dz][xg + dx] == "1"
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
        )
        if near_sea and (best_coast is None or bd < best_coast[0]):
            best_coast = (bd, wx, wz)
    pick = best_coast or best_any
    return (pick[1], pick[2]) if pick else None


def _local_grid(coast: Coast, st: dict) -> tuple[list[list[bool]], int, int]:
    """1-tile 可走网格 + 实体障碍（含 1 格安全边）。返回 (grid, 玩家gx, 玩家gz)。"""
    p = st.get("player") or {}
    px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
    gw, gh = coast.gw, coast.gh
    grid = [[coast.is_land(x, z) for x in range(gw)] for z in range(gh)]
    # 障碍：树/矿/建筑 + 1 格膨胀
    blocked = set()
    for e in st.get("entities") or []:
        prefab = str(e.get("prefab") or "")
        caps = set(e.get("caps") or [])
        if prefab not in BLOCK_PREFABS and not ({"chop", "mine", "hammer"} & caps):
            continue
        ex, ez = float(e.get("x") or 0), float(e.get("z") or 0)
        tx = int(ex / TILE + coast.w / 2.0)
        tz = int(ez / TILE + coast.h / 2.0)
        gx, gz = tx - coast.ox, tz - coast.oz
        if 0 <= gx < gw and 0 <= gz < gh:
            blocked.add((gx, gz))
    for gx, gz in list(blocked):
        for dx in (-1, 0, 1):
            for dz in (-1, 0, 1):
                nx, nz = gx + dx, gz + dz
                if 0 <= nx < gw and 0 <= nz < gh:
                    grid[nz][nx] = False
    pgx = int(px / TILE + coast.w / 2.0) - coast.ox
    pgz = int(pz / TILE + coast.h / 2.0) - coast.oz
    pgx = min(max(pgx, 0), gw - 1)
    pgz = min(max(pgz, 0), gh - 1)
    if not grid[pgz][pgx]:
        # 玩家脚下被障碍膨胀盖了：以他为中心清一格，别把自己封死
        grid[pgz][pgx] = True
    return grid, pgx, pgz


def _astar(grid: list[list[bool]], start: tuple[int, int],
           goal: tuple[int, int]) -> list[tuple[int, int]] | None:
    gh, gw = len(grid), len(grid[0])
    sx, sz = start
    gx, gz = goal

    def h(x, z):
        return math.hypot(x - gx, z - gz)

    openq = [(h(sx, sz), 0.0, sx, sz)]
    best = {(sx, sz): 0.0}
    prev = {}
    while openq:
        _, g, x, z = heapq.heappop(openq)
        if (x, z) == (gx, gz):
            path = [(x, z)]
            while (x, z) in prev:
                x, z = prev[(x, z)]
                path.append((x, z))
            return list(reversed(path))
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1),
                       (1, 1), (1, -1), (-1, 1), (-1, -1)):
            nx, nz = x + dx, z + dz
            if not (0 <= nx < gw and 0 <= nz < gh) or not grid[nz][nx]:
                continue
            if dx and dz and (not grid[z][nx] or not grid[nz][x]):
                continue  # 不切墙角
            ng = g + (1.4142 if dx and dz else 1.0)
            if ng < best.get((nx, nz), 1e18):
                best[(nx, nz)] = ng
                prev[(nx, nz)] = (x, z)
                heapq.heappush(openq, (ng + h(nx, nz), ng, nx, nz))
    return None


def _tile_center_world(coast: Coast, gx: int, gz: int) -> tuple[float, float]:
    tx, tz = coast.ox + gx, coast.oz + gz
    return ((tx + 0.5 - coast.w / 2.0) * TILE,
            (tz + 0.5 - coast.h / 2.0) * TILE)


def _pick_local_goal(coast: Coast, grid, pgx, pgz, goal) -> tuple[int, int] | None:
    gx, gz = goal
    # 朝全局目标走 10 tile；落在本地网格外就夹到边缘
    px, pz = _tile_center_world(coast, pgx, pgz)
    dx, dz = gx - px, gz - pz
    d = math.hypot(dx, dz) or 1.0
    want = (pgx + int(round(dx / d * 10)), pgz + int(round(dz / d * 10)))
    want = (min(max(want[0], 0), coast.gw - 1),
            min(max(want[1], 0), coast.gh - 1))
    if grid[want[1]][want[0]]:
        return want
    # 在目标附近 4 格找最近可走格
    best = None
    for z in range(coast.gh):
        for x in range(coast.gw):
            if not grid[z][x]:
                continue
            d2 = (x - want[0]) ** 2 + (z - want[1]) ** 2
            if best is None or d2 < best[0]:
                best = (d2, x, z)
    if best is None:
        return None
    if best[0] > 36:      # 离期望点太远，这一轮别走
        return None
    return best[1], best[2]


def _walk_path(bridge: FileBridge, coast: Coast, path, stride: int = 2) -> None:
    if not path:
        return
    pts = path[::stride]
    if path[-1] not in pts:
        pts.append(path[-1])
    for gx, gz in pts:
        wx, wz = _tile_center_world(coast, gx, gz)
        _jump(bridge, wx, wz, 1.4)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--legs", type=int, default=200)
    ap.add_argument("--retry", action="store_true", help="死亡屏自动 newgame")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    bridge = FileBridge(GAME_MOD_DIR)
    st = _ensure_world(bridge, a.retry)
    if st is None:
        return 1
    print(f"[{_now()}] 海岸巡逻开始：采样 {SAMPLE_SEC}s")
    if not a.dry_run:
        bridge.send("sample", v=f"{SAMPLE_SEC:g}")
        time.sleep(1.5)

    fog = Fog(GAME_MOD_DIR)
    coast = Coast(GAME_MOD_DIR)
    deadline = time.monotonic() + a.minutes * 60
    leg = 0
    try:
        while time.monotonic() < deadline and leg < a.legs:
            leg += 1
            st = _read(bridge)
            if not _alive(st):
                print(f"[{_now()}] 角色死亡，停止")
                return 2
            p = st.get("player") or {}
            px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
            hp = float(p.get("health") or 0)
            hunger = float(p.get("hunger") or 0)
            if hp < 65:
                print(f"[{_now()}] 血量 {hp:.0f} 低，停止")
                return 3
            if hunger < 45:
                print(f"[{_now()}] 饥饿 {hunger:.0f} 低，停止")
                return 3
            threat = _nearest_threat(st)
            if threat is not None:
                _flee(bridge, st, threat)
                continue
            fog.load()
            coast.load()
            if not fog.ok or not coast.ok:
                print(f"[{_now()}] 地图/海岸数据不可用，等一帧")
                time.sleep(0.5)
                continue
            boot = float(st.get("boot") or 0)
            if boot and (float(getattr(fog, "mtime", 0.0) or 0.0) < boot - 2
                         or float(getattr(coast, "mtime", 0.0) or 0.0) < boot - 2):
                print(f"[{_now()}] 还是上一局的地图数据，等新世界写出")
                time.sleep(0.5)
                continue
            goal = _coast_goal(fog, st)
            if goal is None:
                print(f"[{_now()}] 已知陆地已探完，停止")
                return 0
            gx, gz = goal
            grid, pgx, pgz = _local_grid(coast, st)
            local = _pick_local_goal(coast, grid, pgx, pgz, (gx, gz))
            if local is None:
                print(f"[{_now()}] 本地无安全目标，等一帧")
                time.sleep(0.5)
                continue
            path = _astar(grid, (pgx, pgz), local)
            print(f"[{_now()}] leg {leg}: 玩家({px:.0f},{pz:.0f}) 海岸目标"
                  f"({gx:.0f},{gz:.0f}) 本地({local[0]},{local[1]}) "
                  f"路径 {len(path) if path else 0}")
            if a.dry_run:
                time.sleep(0.2)
                continue
            if not path:
                print("  无可行路径，重选")
                time.sleep(0.5)
                continue
            _walk_path(bridge, coast, path)
    except KeyboardInterrupt:
        print("\n手动停止")
    finally:
        if not a.dry_run:
            bridge.send("stop")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
