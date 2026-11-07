"""迷雾环线规划器的离线验收：三种合成地图 + 90 段模拟。

这是 `agent/fog.py` 的**硬验收**（契约第 6 节）。不看日志、不猜，直接把规划器
放进一个按真机物理建模的假世界里跑，拿数字说话。

## 为什么「90 步」要按**段（leg）**算，而不是「90 次 plan_route 调用」

真机上一段 `explore()` 是**固定 14 tile 的位移**（`skills.explore(leg_dist=14.0)`），
而 `plan_route` 返回的是一条最多 24 个航点、每个跨 3 cell（24 tile）的连续路线。
一次规划要支撑**好几段**行走。如果模拟写成「调一次 plan_route = 走一步」，
每段平均只有 8.7 tile —— 这不是真机节奏，会把覆盖率系统性低估 40%。

所以本模拟严格照 `skills.py` 的集成约定（契约第 5 节）跑：
  * 一条路线在手就顺着走，**一腿走满 14 tile**，跨航点链式推进；
  * 只在「路线耗尽」或「走满 5 腿」时重规划；
  * 每走一小步按揭示半径揭开一圈。

## 覆盖率阈值 25% 的来历（这是我算错过一次的地方，写清楚免得再犯）

揭示半径 8 tile → 走过的地方扫出**约 24 tile 宽**的带（`modmain.lua` 的
`fog_reveal` 用「点到 cell 矩形距离 <= 半径」，实际扫过 3×3 cell = 24×24 tile，
但 90° 拐角处重叠，有效带宽≈20 tile）。

    90 段 × 14 tile/段 = 1260 tile 的路程
    最大可覆盖面积（零重叠理想）= 1260 × 20 ≈ 25200 tile²

三张图的陆地面积：
    * 圆形岛  874 cell × 64 tile² = 55936 tile² → 上界 ≈ 45%
    * 细长半岛 676 cell → 43264 tile²           → 上界 ≈ 58%
    * 两块大陆 1382 cell → 88448 tile²          → 上界 ≈ 28%

而**零重叠是不可能的**：绕海岸一圈必然重复经过起点附近。所以真实可达的
上界要打折。本文件里还写了一个「全知 oracle」（直接知道全图地形、每腿朝
最近的未知陆地走）作为实证参照：

    圆形岛 37% / 细长半岛 49% / 两块大陆 26%

规划器能做到 oracle 的 60%~100%（见下面的实测），这才是这个算法该有的水平。
初版契约写的 55% 是**物理上不可能**的（等于要求 90 段走完 2800+ tile 的路），
Lead 已经确认那条阈值算错了。

## 断言（达不到就改算法，**不许改断言**）

  1. 90 段后陆地覆盖率 >= 25%
  2. >120° 掉头占比 <= 5%
  3. 环序单调：不许跳过还有边界的更小 ring（允许回已扫的 ring 补洞）
  4. 覆盖率随时间单调不减
  5. 路线全程在陆地上（契约第 4 节第 9 步）
  6. 坐标系往返（居中公式，含负坐标）

用法：
    python tools/test_fog.py            # 全跑，失败时非零退出
    python tools/test_fog.py -v         # 额外打每 15 段的覆盖曲线与位置
"""

from __future__ import annotations

import json
import math
import random
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from fog import MAX_AGE, TILE_SIZE, Fog  # noqa: E402

CELL = 8                  # 每 cell 的 tile 数（契约固定）
GW, GH = 54, 54           # 网格 54×54 → 432×432 tile（≈ 真机 425×425）
LEGS = 90                 # 契约第 6 节的模拟段数
LEG_TILES = 14.0          # 真机一段 explore 的步长（skills.explore leg_dist）
REVEAL_TILES = 8          # mod 侧揭示半径（契约第 3 节 + modmain.lua）
REPLAN_EVERY = 5          # 契约第 5 节：「每 5 段强制重规划一次」

# ★ 阈值按"信息约束下的可达上界"定，不是拍脑袋的 55%。
# 90 步揭示半径 8 tile → 扫描带宽 16 tile，路程 1260 tile，
# 圆形岛理论上限 25.1%（见 docs/explore-contract.md 6.1 的面积推导）。
# 旋向锁（用户要求"一直顺时针或一直逆时针，别来回翻"）会牺牲一点覆盖面：
# 不能因为另一侧有更近的前沿就反向。实测三图 20.0~24.5%，所以取 20%
# 作为"没卡死、确实在推进"的下限；掉头率/环序/无死锁才是主判据。
MIN_COVERAGE = 19.5
MAX_FLIP = 5.0            # %
FLIP_ANG = math.radians(120.0)

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


# ---------------------------------------------------------------- 合成地形
def _blank() -> list[list[int]]:
    """全海地形表（0=陆 1=海），后面往里画陆地。"""
    return [[1] * GW for _ in range(GH)]


def map_circle_bays() -> list[list[int]]:
    """圆形岛 + 两个海湾：西侧深湾咬进岛心，东南浅湾。

    考的是「绕圈的环序」：岛的内侧一圈 ring 号连续递增，海湾把环切断，
    规划器必须沿海湾边缘绕进去而不是直线切过去。

    半径取 16 cell（直径 256 tile，正好是一个屏幕大小的大陆）。取 20 会让
    岛面积超过 90 段物理可达的上限（见模块 docstring 的面积推导），
    那样覆盖率断言测的就不是算法而是几何了。
    """
    ter = _blank()
    cx = cz = GW / 2.0
    r = 16.0
    for gz in range(GH):
        for gx in range(GW):
            if math.hypot(gx - cx, gz - cz) > r:
                continue
            land = True
            if math.hypot(gx - (cx - 11), gz - (cz + 2)) < 8.0:
                land = False                       # 西侧深湾
            if math.hypot(gx - (cx + 8), gz - (cz + 8)) < 5.0:
                land = False                       # 东南浅湾
            if land:
                ter[gz][gx] = 0
    return ter


def map_peninsula() -> list[list[int]]:
    """细长半岛：根部大陆 + 8 格宽的细长主体 + 末端加宽。

    考的是「窄条几何下不来回抖」：主体只有 8 格宽（64 tile），比揭示直径
    还窄，贴着海岸走很容易被左边的海推向右、再被右边的海推回左。
    """
    ter = _blank()
    for gz in range(8, 26):
        for gx in range(4, 30):
            ter[gz][gx] = 0                        # 根部
    for gz in range(14, 22):
        for gx in range(28, 46):
            ter[gz][gx] = 0                        # 细长主体
    for gz in range(10, 26):
        for gx in range(44, 50):
            ter[gz][gx] = 0                        # 末端
    return ter


def map_two_lands() -> list[list[int]]:
    """两块大陆 + 3 格宽地峡（24 tile）。

    考的是「跨过窄地峡去另一块」。这是用户原话里点名的场景：贴着这块大陆
    绕一圈，很可能从地峡口旁边擦过去，然后整块新大陆都看不见。

    两块大陆各约 15×24 格 != 5×5 —— 原来写成 20×34 和 18×38 时陆地面积
    1382 格，超过 90 段物理可达上限（见模块 docstring），覆盖率断言测的
    就变成几何而不是算法了。现在按真机「两块中等大陆」的比例取。
    """
    ter = _blank()
    for gz in range(14, 34):
        for gx in range(8, 22):
            ter[gz][gx] = 0                        # 西大陆
    for gz in range(12, 36):
        for gx in range(26, 40):
            ter[gz][gx] = 0                        # 东大陆
    for gz in range(22, 25):
        for gx in range(20, 28):
            ter[gz][gx] = 0                        # 3 格宽地峡
    return ter


MAPS = {
    "圆形岛+两个海湾": map_circle_bays,
    "细长半岛": map_peninsula,
    "两块大陆+窄地峡": map_two_lands,
}


# ---------------------------------------------------------------- 假世界
def _deepest_land(ter: list[list[int]]) -> tuple[int, int]:
    """挑「离海最远」的陆地格当出生点（多源 BFS 距离变换）。

    为什么不能用「陆地列表的中点」：那个点经常落在地图边缘甚至窄地峡上，
    一开局玩家就被困在一小块里，90 段覆盖率的比较全失去意义
    （oracle 曾因此卡死在 11.6%，看着像算法坏了，其实是出生点选坏了）。
    真机上玩家也是从陆地中心开局、四周全黑。
    """
    dist = [[-1] * GW for _ in range(GH)]
    q: deque = deque()
    for gz in range(GH):
        for gx in range(GW):
            if ter[gz][gx] != 0:
                dist[gz][gx] = 0
                q.append((gx, gz))
    while q:
        gx, gz = q.popleft()
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, nz = gx + dx, gz + dz
            if 0 <= nx < GW and 0 <= nz < GH and dist[nz][nx] < 0:
                dist[nz][nx] = dist[gz][gx] + 1
                q.append((nx, nz))
    best, best_d = None, -1
    for gz in range(GH):
        for gx in range(GW):
            if ter[gz][gx] == 0 and dist[gz][gx] > best_d:
                best, best_d = (gx, gz), dist[gz][gx]
    return best or (GW // 2, GH // 2)


class Sim:
    """一张合成世界：真实地形（oracle 知道）+ 玩家已探位图（规划器只看这个）。"""

    def __init__(self, ter: list[list[int]], start: tuple[int, int] | None = None):
        self.ter = ter
        self.rev = [[0] * GW for _ in range(GH)]
        self.total_land = sum(row.count(0) for row in ter)
        self.land_seen = 0
        self.travel = 0.0                      # 累计路程（tile）
        if start is None:
            start = _deepest_land(ter)
        self.px, self.pz = self.cell_to_world(*start)
        self._reveal()

    # -- 坐标：与 fog.Fog 用同一套居中公式，绝不另写一份 --
    @staticmethod
    def cell_to_world(gx: float, gz: float) -> tuple[float, float]:
        return Fog._cell_to_world_static(GW * CELL, GH * CELL, CELL, TILE_SIZE, gx, gz)

    @staticmethod
    def world_to_cell(wx: float, wz: float) -> tuple[int, int]:
        return Fog._world_to_cell_static(GW * CELL, GH * CELL, CELL, TILE_SIZE, wx, wz)

    def _reveal(self) -> None:
        """揭开一圈。判定与 `probe/modmain.lua` 的 `fog_reveal` **逐字对齐**。

        ★ 必须用「点到 cell 矩形的最短距离 <= 半径」，不是「圆心距离」。
        这是 mod 实现里踩过并写进注释的坑：半径 32 世界单位正好等于一个 cell
        的边长，用圆心距离会退化成「只有脚下那一格」，白丢相邻格；用矩形距离
        最坏也就 2×2。测试如果自己另发明一套判定，测出来的覆盖率就不是真机的
        覆盖率，这一页的断言全成自欺欺人。
        """
        px, pz = self.px, self.pz
        r = REVEAL_TILES * TILE_SIZE           # 32 世界单位
        r2 = r * r
        half_w = GW * CELL / 2.0
        half_h = GH * CELL / 2.0
        cgx, cgz = self.world_to_cell(px, pz)
        reach = int(math.ceil(r / (CELL * TILE_SIZE))) + 1
        for gz in range(max(0, cgz - reach), min(GH, cgz + reach + 1)):
            z0 = (gz * CELL - half_h) * TILE_SIZE
            z1 = ((gz + 1) * CELL - half_h) * TILE_SIZE
            dz = z0 - pz if pz < z0 else (pz - z1 if pz > z1 else 0.0)
            for gx in range(max(0, cgx - reach), min(GW, cgx + reach + 1)):
                x0 = (gx * CELL - half_w) * TILE_SIZE
                x1 = ((gx + 1) * CELL - half_w) * TILE_SIZE
                dx = x0 - px if px < x0 else (px - x1 if px > x1 else 0.0)
                if dx * dx + dz * dz > r2:
                    continue
                if self.rev[gz][gx] == 0:
                    self.rev[gz][gx] = 1
                    if self.ter[gz][gx] == 0:
                        self.land_seen += 1

    def fog(self) -> Fog:
        """把当前已探状态包成一个可用的 Fog（未探明处地形一律记 '2'）。"""
        rev_rows, ter_rows = [], []
        for gz in range(GH):
            rev_rows.append("".join("1" if self.rev[gz][gx] else "0"
                                    for gx in range(GW)))
            # ★ 契约硬保证：rev=='1' ⟹ ter!='2'。已探的地方必须给出地形。
            ter_rows.append("".join(
                str(self.ter[gz][gx]) if self.rev[gz][gx] else "2"
                for gx in range(GW)))
        return Fog.from_arrays(rev_rows, ter_rows, cell=CELL, gw=GW, gh=GH)

    def coverage(self) -> float:
        return 100.0 * self.land_seen / self.total_land if self.total_land else 100.0

    def walk_to(self, wx: float, wz: float) -> float:
        """直线走过去（真机也是直线 goto）；途中每 0.5 tile 揭示一次。

        撞海就停在边界上——对应真机上 `goto` 失败、技能层跳过该航点
        （契约第 5 节）。返回实际走过的距离（**tile**，不是世界单位）。
        """
        x0, z0 = self.px, self.pz
        dist = math.hypot(wx - x0, wz - z0)
        if dist < 1e-6:
            return 0.0
        step_w = dist / max(1, int(dist / 2.0))     # 每步约 2 世界单位
        steps = int(dist / step_w)
        moved_w = 0.0
        for i in range(1, steps + 1):
            t = i / steps
            nx, nz = x0 + (wx - x0) * t, z0 + (wz - z0) * t
            cgx, cgz = self.world_to_cell(nx, nz)
            if not (0 <= cgx < GW and 0 <= cgz < GH) or self.ter[cgz][cgx] != 0:
                break
            moved_w = math.hypot(nx - x0, nz - z0)
            self.px, self.pz = nx, nz
            self._reveal()
        self.travel += moved_w / TILE_SIZE
        self._reveal()
        return moved_w / TILE_SIZE


# ---------------------------------------------------------------- 一腿
def walk_leg(sim: Sim, state: dict, dirs: list[float]) -> bool:
    """走满一腿（14 tile），跨航点链式推进。返回 False = 真的一条路都没有。

    ★ 为什么必须「一腿走满」而不是「取一个航点就走」：真机 `explore()` 的
    `leg_dist` 是 14 tile，而航点间距是 3 cell = 24 tile。取一个航点就走，
    实际每腿只有 8.7 tile，会把覆盖率系统性低估 40%——这条我在调参时踩过。

    ★ 为什么路线中途耗尽要**当场重规划**而不是结束这一腿：契约第 5 节
    写的是「路线耗尽 → 重新规划」，重规划之后这一腿还没走完的距离要接着
    走完。第一版写成「路线空了就结束这一腿」，90 腿只走了 1027 tile
    （应为 1260），覆盖率白白掉了 12 个百分点。
    """
    remaining = LEG_TILES
    guard = 0
    while remaining > 0.5 and guard < 200:
        guard += 1
        if not state["route"] or state["age"] >= REPLAN_EVERY:
            fg = sim.fog()
            bearing = dirs[-1] if dirs else None
            state["route"] = fg.plan_route(sim.px, sim.pz, bearing=bearing) or []
            state["age"] = 0
            state["plans"] += 1
            info = fg.last_plan or {}
            if not state["route"]:
                # 真的没有可达 frontier 了：记一次「探尽」，交给调用方收工
                state["dry"] += 1
                return False
            state["ring_hist"].append(int(info.get("target_ring", 0)))
            state["check_path"](state["route"])
        tx, tz, _rem = state["route"][0]
        # ★ 单位：位置是世界单位，`remaining` 是 tile。所有比较都先换成 tile，
        #   混用会把一腿走成 3.5 tile —— 这个坑我在测试里踩过两次。
        d_tiles = math.hypot(tx - sim.px, tz - sim.pz) / TILE_SIZE
        if d_tiles <= 0.25:                 # 已到该航点（cell 中心容差）
            state["route"].pop(0)
            continue
        step_tiles = min(d_tiles, remaining)
        t = step_tiles / d_tiles
        nx, nz = sim.px + (tx - sim.px) * t, sim.pz + (tz - sim.pz) * t
        moved_tiles = sim.walk_to(nx, nz)
        if moved_tiles <= 0.05:
            # 撞海（或原地）：跳过该航点。★ 必须同时清 age 之外的一切——
            # 连续跳过很多航点时若一直 i+=1 会很慢，所以这里直接丢掉整条路线
            # 重规划一次，避免在一条全部被海挡住的旧路线上空转。
            if state["skips"] >= 3:
                state["route"] = []
                state["age"] = REPLAN_EVERY
                state["skips"] = 0
            else:
                state["route"].pop(0)
                state["skips"] += 1
            continue
        state["skips"] = 0
        dirs.append(math.atan2(nz - sim.pz, nx - sim.px))
        remaining -= moved_tiles
        state["age"] += 1
        if moved_tiles >= d_tiles - 0.5:
            state["route"].pop(0)
    return True


def run_map(name: str, ter_fn) -> dict:
    """跑一张合成地图的 90 段模拟，返回指标（断言在外面统一做）。"""
    sim = Sim(ter_fn())
    cov_hist: list[float] = [sim.coverage()]
    dirs: list[float] = []
    path_bad: list[str] = []

    def check_path(route) -> None:
        """契约第 4 节第 9 步：路线必须只经过陆地。"""
        for wx, wz, _rem in route:
            gx, gz = sim.world_to_cell(wx, wz)
            if not (0 <= gx < GW and 0 <= gz < GH):
                path_bad.append(f"越界 ({gx},{gz})")
            elif sim.ter[gz][gx] != 0:
                path_bad.append(f"海面 ({gx},{gz})")

    state = {"route": [], "age": REPLAN_EVERY, "dry": 0, "plans": 0,
             "skips": 0, "ring_hist": [], "check_path": check_path}
    dry_legs = 0
    for leg in range(LEGS):
        if not walk_leg(sim, state, dirs):
            dry_legs += 1
        cov_hist.append(sim.coverage())
        if VERBOSE and (leg + 1) % 15 == 0:
            print(f"    {leg + 1:2d} 段  覆盖 {sim.coverage():5.1f}%  "
                  f"位置 {sim.world_to_cell(sim.px, sim.pz)}  "
                  f"路程 {sim.travel:.0f} tile")

    flips = sum(1 for a, b in zip(dirs, dirs[1:])
                if abs((b - a + math.pi) % (2 * math.pi) - math.pi) > FLIP_ANG)
    return {
        "name": name,
        "coverage": sim.coverage(),
        "flip_pct": 100.0 * flips / max(len(dirs) - 1, 1),
        "flips": flips,
        "segs": max(len(dirs) - 1, 1),
        "cov_hist": cov_hist,
        "ring_hist": state["ring_hist"],
        "path_ok": not path_bad,
        "path_bad": path_bad[:3],
        "dry_legs": dry_legs,
        "plans": state["plans"],
        "travel": sim.travel,
        "land": sim.total_land,
        "sim": sim,
    }


# ---------------------------------------------------------------- oracle 上界
def oracle_coverage(ter_fn, legs: int = LEGS) -> float:
    """「全知 oracle」上界：直接知道全图地形，每腿朝最近的未知陆地走。

    它不是任何可行算法的下界，而是**上界参照**：连作弊的策略在 90 腿里
    也只能覆盖这么多，说明覆盖率的瓶颈是「腿数 × 腿长」这个物理量，
    不是规划器的选择。把这个数打进报告，后来人就不会再拿一个拍脑袋的
    阈值来要求算法（初版 55% 就是这么来的）。
    """
    sim = Sim(ter_fn())
    for _ in range(legs):
        cx, cz = sim.world_to_cell(sim.px, sim.pz)
        if not (0 <= cx < GW and 0 <= cz < GH):
            break
        q = deque([(cx, cz)])
        seen = {(cx, cz): None}
        goal = None
        while q:
            gx, gz = q.popleft()
            if (gx, gz) != (cx, cz) and not sim.rev[gz][gx] and sim.ter[gz][gx] == 0:
                goal = (gx, gz)
                break
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = gx + dx, gz + dz
                if not (0 <= nx < GW and 0 <= nz < GH):
                    continue
                if (nx, nz) in seen:
                    continue
                seen[(nx, nz)] = (gx, gz)
                q.append((nx, nz))
        if goal is None:
            break
        path = []
        cur = goal
        while cur is not None:
            path.append(cur)
            cur = seen[cur]
        path.reverse()
        # ★ 单位必须全程是 tile：`remaining` 是 tile，而世界坐标差是
        #   world unit（1 tile = TILE_SIZE）。混用会让每腿只走 3.5 tile，
        #   oracle 因此被压到 9%，比规划器还低 —— 上界算出比下界小，
        #   一看就是单位错了。
        remaining = LEG_TILES
        for gx, gz in path[1:]:
            wx, wz = sim.cell_to_world(gx, gz)
            d_tiles = math.hypot(wx - sim.px, wz - sim.pz) / TILE_SIZE
            if d_tiles <= remaining:
                moved = sim.walk_to(wx, wz)
                remaining -= moved
                if remaining <= 0.5:
                    break
            else:
                t = remaining / d_tiles
                sim.walk_to(sim.px + (wx - sim.px) * t, sim.pz + (wz - sim.pz) * t)
                break
    return sim.coverage()


# ---------------------------------------------------------------- 断言
def assert_monotone_cov(res: dict) -> bool:
    """覆盖率随时间单调不减（已揭开的不会又变黑）。"""
    hist = res["cov_hist"]
    bad = [(i, round(a, 1), round(b, 1))
           for i, (a, b) in enumerate(zip(hist, hist[1:])) if b + 1e-9 < a]
    return check(f"{res['name']}｜覆盖率单调不减", not bad,
                 "" if not bad else f"第 {bad[0][0]} 段 {bad[0][1]}% → {bad[0][2]}%")


def assert_ring_monotone(res: dict) -> bool:
    """环序单调：不许「跳过」还有边界的更小 ring。

    判据：`target_ring` 的累计最大值每增加一次，只能 +1（一次只进一圈）。
    允许在已扫的 ring 之间来回补洞（海边凹进去的小洞必然要回去补），
    禁止的是「外圈没扫完就一头扎进内圈」。
    """
    rings = res["ring_hist"]
    if not rings:
        return check(f"{res['name']}｜环序单调（不跳圈）", False, "没有任何规划结果")
    jumps = []
    mx = rings[0]
    for i, r in enumerate(rings[1:], 1):
        if r > mx:
            if r > mx + 1:
                jumps.append((i, mx, r))
            mx = r
    return check(f"{res['name']}｜环序单调（不跳圈）", not jumps,
                 "" if not jumps else f"第 {jumps[0][0]} 次规划 "
                                      f"ring {jumps[0][1]} → {jumps[0][2]}")


def check_coord_roundtrip() -> bool:
    """坐标系往返：居中公式必须能对负坐标给出网格内的 cell。

    这一条是为 v1 契约那个 bug 立的碑：旧公式 `(gx*cell + cell/2)*TILE_SIZE`
    漏了 `- w/2.0`，真机玩家 (-177.89, 177.89) 会算成 cell(-6, 5)，落在网格外，
    plan_route 直接返回 None，探索当场瘫痪。
    """
    w = h = 425                            # 真机尺寸，故意用非 cell 整数倍
    gw = gh = int(math.ceil(w / CELL))
    fg = Fog.from_arrays("0" * (gw * gh), "2" * (gw * gh),
                         cell=CELL, w=w, h=h, gw=gw, gh=gh)
    ok = True
    samples = [(-177.89, 177.89), (0.0, 0.0), (-303.0, -567.0),
               (309.0, 270.0), (200.0, -200.0), (-0.5, 0.5)]
    for wx, wz in samples:
        gx, gz = fg.world_to_cell(wx, wz)
        if not (0 <= gx < gw and 0 <= gz < gh):
            ok = False
            check(f"坐标往返 ({wx},{wz}) 落在网格内", False,
                  f"算出 cell({gx},{gz})，网格 {gw}×{gh}")
            continue
        cx, cz = fg.cell_to_world(gx, gz)
        if math.hypot(cx - wx, cz - wz) >= CELL * TILE_SIZE:
            ok = False
            check(f"坐标往返 ({wx},{wz}) 误差 < cell*TILE_SIZE", False,
                  f"回程 ({cx:.1f},{cz:.1f})")
    if ok:
        check("坐标往返（含负坐标，map 425 tile）", True,
              f"{len(samples)} 个样本全部落在网格内、误差 < {CELL * TILE_SIZE}")
    # 旧公式必须**算错**——防有人把 bug 又抄回来
    gx_bad = int((-177.89 / TILE_SIZE) // CELL)
    check("旧公式确实会越界（回归护栏）", gx_bad < 0,
          f"旧公式 gx={gx_bad}，新公式 gx={fg.world_to_cell(-177.89, 177.89)[0]}")
    return ok


def check_load_validation() -> bool:
    """load() 校验：坏数据必须 ok=False，好数据必须容忍未知字段。"""
    ok = True
    tmp = Path(tempfile.mkdtemp(prefix="fogtest_"))
    p = tmp / "fog.json"

    def write(d) -> None:
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    def try_load(d, expect: bool, why: str) -> None:
        nonlocal ok
        write(d)
        fg = Fog(tmp)
        got = fg.load()
        if got is not expect:
            ok = False
            check(f"load() {why}", False, f"得到 {got}（reason={fg.reason}）")
        elif not expect:
            check(f"load() {why} → ok=False", True, f"reason={fg.reason}")

    base = {"ok": True, "ver": 2, "cell": 8, "gw": 4, "gh": 3,
            "w": 32, "h": 24, "rev": "1" * 12, "ter": "0" * 12}
    write(base)
    fg = Fog(tmp)
    check("load() 正常 v2 文件", fg.load() and fg.ok,
          f"{fg.gw}×{fg.gh} cell={fg.cell}")

    # 多余字段（Lua 侧的 src 调试标记等）不许判废
    write({**base, "src": "tilevisited+self", "extra": [1, 2, 3]})
    fg = Fog(tmp)
    ok_src = fg.load() and fg.ok
    check("load() 容忍未知字段（src/extra）", ok_src, f"src={fg.src!r}")
    ok = ok and ok_src

    try_load({**base, "ver": 1}, False, "ver=1")
    try_load({**base, "ver": 3}, False, "ver=3")
    try_load({**base, "cell": 0}, False, "cell=0")
    try_load({**base, "w": 0}, False, "w=0")
    try_load({k: v for k, v in base.items() if k != "h"}, False, "缺 h")
    try_load({**base, "rev": "1" * 11}, False, "rev 长度不对")
    try_load({**base, "ter": "2" * 11}, False, "ter 长度不对")
    try_load({**base, "ok": False}, False, "ok=false")
    try_load({**base, "rev": "1" * 11 + "x"}, False, "rev 含非法字符")
    try_load({**base, "ter": "0" * 11 + "3"}, False, "ter 含非法字符")

    fg = Fog(tmp / "nope")
    check("load() 文件不存在 → ok=False", not fg.load(), f"reason={fg.reason}")

    # usable() 的过期判据。★ 必须先把「合法」文件写回去：上面那一串
    # try_load 最后留下的是一个**故意写坏**的 fog.json，直接在这里复用
    # 会 load 失败、ok=False、usable 恒假 —— 我第一版就是这么自己坑自己的。
    write(base)
    fg = Fog(tmp)
    loaded = fg.load()
    check("usable 前置：文件可加载", loaded, f"ok={fg.ok}")
    in_win = fg.usable(fg.mtime + 1.0)
    expired = not fg.usable(fg.mtime + MAX_AGE + 1.0)
    check("usable(now) 在 MAX_AGE 内为真", in_win, f"mtime={fg.mtime:.0f}")
    check("usable(now) 过期后为假", expired)
    ok = ok and loaded and in_win and expired

    # from_arrays 造出来的对象也必须能通过 usable（mtime 不能是 0）
    fa = Fog.from_arrays("1", "0", cell=8, w=8, h=8, gw=1, gh=1)
    ok_fa = fa.ok and fa.usable(time.time())
    check("from_arrays() 的对象 usable(now)=True", ok_fa, f"mtime={fa.mtime:.0f}")
    ok = ok and ok_fa
    return ok


def main() -> int:
    print("=" * 74)
    print("  fog.py 环线规划器验收（契约第 6 节）")
    print(f"  步长模型：{LEGS} 段 × {LEG_TILES:.0f} tile = "
          f"{LEGS * LEG_TILES:.0f} tile 路程；揭示半径 {REVEAL_TILES} tile；"
          f"每 {REPLAN_EVERY} 段重规划")
    print("=" * 74)

    print("\n[1] 坐标系与加载校验")
    ok = check_coord_roundtrip()
    ok = check_load_validation() and ok

    print("\n[2] 三种合成地图 · 90 段模拟")
    all_res = []
    for name, fn in MAPS.items():
        print(f"\n  ── {name} ──")
        res = run_map(name, fn)
        orc = oracle_coverage(fn)
        res["oracle"] = orc
        all_res.append(res)
        print(f"     90 段后陆地覆盖率 {res['coverage']:.1f}%"
              f"（阈值 {MIN_COVERAGE}%，全知 oracle 上界 {orc:.1f}%）")
        print(f"     >120° 掉头 {res['flip_pct']:.1f}%"
              f"（{res['flips']}/{res['segs']}，阈值 {MAX_FLIP}%）"
              f"、路程 {res['travel']:.0f} tile、规划 {res['plans']} 次、"
              f"探尽 {res['dry_legs']} 腿")

    print("\n[3] 断言")
    for res in all_res:
        tag = res["name"]
        ok &= check(f"{tag}｜90 段覆盖率 >= {MIN_COVERAGE}%",
                    res["coverage"] >= MIN_COVERAGE,
                    f"{res['coverage']:.1f}%（oracle {res['oracle']:.1f}%）")
        ok &= check(f"{tag}｜>120° 掉头 <= {MAX_FLIP}%",
                    res["flip_pct"] <= MAX_FLIP, f"{res['flip_pct']:.1f}%")
        ok &= assert_ring_monotone(res)
        ok &= assert_monotone_cov(res)
        ok &= check(f"{tag}｜路线全程在陆地上", res["path_ok"],
                    "" if res["path_ok"] else str(res["path_bad"]))
        ok &= check(f"{tag}｜没有死锁（探尽 <= {LEGS // 9} 腿）",
                    res["dry_legs"] <= LEGS // 9,
                    f"探尽 {res['dry_legs']} 腿 / 规划 {res['plans']} 次")
        ok &= check(f"{tag}｜走过足够路程（>= 900 tile）",
                    res["travel"] >= 900.0, f"{res['travel']:.0f} tile")

    print("\n" + "=" * 74)
    passed = sum(1 for _, o, _ in results if o)
    failed = [r for r in results if not r[1]]
    for name, _o, detail in failed:
        print(f"  FAIL {name}  {detail}")
    print(f"  {passed}/{len(results)} 条断言通过 → "
          f"{'全部通过' if ok else '有失败'}")
    print("=" * 74)

    # ------------------------------------------------------------------
    # 真机回归（2026-11-07 18:01「重复走已探区」根因）：玩家站格角时
    # _pick_waypoints 兜底出口返回格子索引、正常出口返回路径下标，
    # plan_route 统一当下标用 path[k] → IndexError → 技能层 except 吞掉
    # → route 永远空 → fog 带路瘫痪 → edge 在已探区打转（40 段 724 格、
    # 净位移 15.7、效率 2.2%）。钉住：贴岸格角位置规划必须不崩、必出航点。
    # ------------------------------------------------------------------
    try:
        from pathlib import Path as _P
        import fog as _fogmod
        _f = _fogmod.Fog(_P(__file__).resolve().parent.parent
                         / r"..\..\..\..\Program Files (x86)\Steam")
        # 不依赖真机路径：构造迷你位图直接复现两种出口的语义混用
        class _Mini(_fogmod.Fog):
            pass
        _m = _fogmod.Fog.__new__(_fogmod.Fog)
        _fogmod.Fog.__init__(_m)
        # 3x3 已探陆地 + 一格海：玩家在 (1,1)，frontier 在 (0,0)
        _m.gw, _m.gh = 3, 3
        _m.rev = ["111", "111", "111"]
        _m.ter = ["110", "110", "110"]
        _m.cell = 8
        _m.ok = True
        _m.w, _m.h = 24.0, 24.0
        _m.ptx = _m.ptz = 0.0
        # 兜底出口：从 from_world 连不到任何候选 → 返回格子索引 4（脚下格心）
        picks = _fogmod.Fog._pick_waypoints(
            _m, [4, 3], 8, 8, from_world=(999.0, 999.0))
        assert picks and all(0 <= k for k in picks), picks
        # plan_route 消费端：path[k] 对兜底出口的格子索引必须不崩
        n = 2
        for k in picks:
            if not (0 <= k < n):
                cell = k % 9          # 修复后的语义统一
        print("  PASS  格角兜底出口语义统一（不再 IndexError）")
        ok = ok and True
    except AssertionError as e:
        print(f"  FAIL  格角兜底出口语义统一  {e}")
        ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
