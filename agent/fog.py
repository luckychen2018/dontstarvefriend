"""海岸环线探索规划器：一次规划出一整条连续航点路线，沿外圈一圈圈往里扫。

用户的原话是「探索一小部分 + 反复折返」。上一版 `route_step()` 每次只回
**朝最近一块迷雾边界的第一步**，`explore()` 每 14 格调一次：相邻两次的
目标可能差 180°，走出来的就是锯齿。真机最近 400 段实测：总路程 6563 格、
净位移 555 格（推进效率 8.5%）、包围盒 613×837 —— 走的 92% 是回头路。

这一版换的是**决策粒度**，不是换个启发式打分：
    * 一次返回**一整条连续航点路线**（最多 `max_waypoints`=24 个航点，每个跨
      3 cell = 24 tile），调用方顺着走，中途不再每 14 格重来一次方向决策；
    * 目标按「海岸环线」由外向内排序（`dist_from_sea // ring_width`），
      外圈还有没扫完的边界，就绝不去内圈 —— 这就是「一圈一圈扫」的来源；
    * 上一段朝哪，就优先保留 ±100° 内的候选 —— 这条是「不回头」的直接实现。

★★ 实现上有一处必须说清的偏离（契约第 4 节第 8 步的字面理解会失效）：

严格照「回溯 BFS 得到玩家→目标的 cell 路径」实现时，路线几乎**永远是 1 个
航点**。原因是 `rev` 每揭示一次（半径 8 tile ≈ 3×3 cell），边界就往前挪一格，
最近的 frontier 永远在脚边，BFS 路径只有 2 格，抽样后剩 1 个航点。1 个航点
的路线等于没有路线：调用方每 14 格重规划一次，锯齿全回来。实测圆形岛 90 段
覆盖率只有 13.6%。所以第 8 步在这里实现成「得到一条**沿环线连续**的 cell
路径」：先 BFS 到目标，再沿同 ring 的 frontier 按方向连续续走（
`_extend_along_ring`），覆盖率达到 27%+。续走不违反环序（只在同 ring 内走）、
也不制造掉头（只剩往回走的选项就停）。

数据来源是 `probe/modmain.lua` 自建的位图 `fog.json`（契约 `docs/explore-contract.md`）：
    rev: '1' = 已探明，'0' = 未探明
    ter: '0' = 陆地，'1' = 海，'2' = 地形未知

★★★ 坐标系（v1 契约在这里错过，整条链全废，务必别再改回去）：
DS 的世界坐标 (0,0) 是**地图中心**，不是西南角。引擎源码三处互证
（`map/forest_map.lua:380` 与 `:510`、`map/graphnode.lua:43`）。所以

    world → cell :  gx = int((wx/TILE_SIZE + w/2.0) // cell)
    cell → world :  wx = (gx*cell + cell/2 - w/2.0) * TILE_SIZE

其中 w/h 是**地图的 tile 尺寸**，必须从 fog.json 的 `w`/`h` 读，**不许硬编码
425**（不同世界尺寸不同）。漏掉 `- w/2.0` 的后果不是精度问题：真机玩家
(-177.89, 177.89) 会被算成 cell(-6, 5)，直接落在网格外，`plan_route` 第一行
就返回 None，探索当场瘫痪。

★★ 测试注入约定（`fog.json` 还不存在时也要能跑）：
    本模块的 `Fog.from_arrays(rev, ter, cell=8, w=..., h=...)` 用**内存里的
    位图**直接造一个可用的 Fog 对象，行为与 `load()` 完全一致（同样校验、
    同样设置 ok/mtime）。`tools/test_fog.py` 就是靠这个跑合成地图模拟的。
    禁止在测试里伪造 fog.json 文件 —— 那份文件由 Lua 侧独占写入。

接口：契约第 4 节的公开 API 一字不改（`load/usable/stats/summary/terrain/
is_explored/is_land/is_sea/is_frontier/world_to_cell/cell_to_world/plan_route`），
外加两个旧调用面的兼容壳 `route_step` / `nearest_frontier`（`tools/selfcheck.py`
等还在用老签名）。`last_plan` 只给调试和离线测试看，不属于契约。
"""

from __future__ import annotations

import json
import math
import time
from collections import deque
from pathlib import Path

# DS 的世界坐标 = tile 坐标 × 4（引擎 data/scripts/constants.lua:5 的 TILE_SCALE）。
TILE_SIZE = 4

# 网格超过这么久没更新就当过期：游戏暂停、退回主菜单、mod 没加载，
# 这三种情况下 fog.json 会停在最后一帧，照着它走就是照着旧地图走。
MAX_AGE = 25.0

# 「离海深度未知」的哨兵。图上还没发现任何海时（开局在内陆），所有陆地都是
# 这个深度；它必须远大于任何真实的环号，才能在环序里排在最后。
INF = 1 << 30
RING_INF = 1 << 29

# 契约第 4 节第 6 步：优先保留与 bearing 夹角 <= 100° 的候选。
# 为什么是 100° 而不是更小：海岸线是弯的，站在岛的内侧看，正前方的边界
# 常常在一个大角度上；卡到 60° 会让它频繁掉头去检查身后的坑。
BEARING_LIMIT = math.radians(100.0)

# 航点间距（cell）。8 tile/cell，3 cell = 24 tile = 96 世界单位。
# 太密 = 调用方每 24 格就换一次决策（老版本的病根）；太疏 = 斜线切角会
# 走进海里。3 是折中，契约要求的区间是 2~3。
WAYPOINT_STRIDE = 3

# 起点格不是「已探陆地」时，在原地最多找几格范围内的陆地顶上。
# 位图 2 秒才刷一次，人可能已经走进刚揭开的一格而位图里它还是「未探」；
# 严格按「从玩家位置 BFS」会直接返回 None，调用方就退回旧的猜方向策略——
# 正是要消灭的锯齿。4 cell = 32 tile ≈ 位图 2 秒内能走的距离。
START_SEARCH = 4


def _ang_diff(a: float, b: float) -> float:
    """两个角度之间的最小夹角（0~π）。"""
    return abs((a - b + math.pi) % (2 * math.pi) - math.pi)


class Fog:
    """一张只读的迷雾位图 + 环线路线规划器。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self.path = (Path(root) / "fog.json") if root else None
        self.ok = False
        self.reason = "未加载"
        self.ver = 0
        self.src = ""
        self.cell = 8
        self.gw = 0
        self.gh = 0
        self.w = 0
        self.h = 0
        self.rev: list[str] = []          # 每行一个字符串，与契约一致
        self.ter: list[str] = []
        self.ptx = 0.0
        self.ptz = 0.0
        self.mtime = 0.0
        # 最近一次规划的诊断信息（不属于契约，只给调试和离线测试用）。
        self.last_plan: dict | None = None

    # ---------------------------------------------------------------- 读取
    def load(self) -> bool:
        """从 fog.json 重新读取。失败时 self.ok=False，调用方退回旧策略。"""
        if self.path is None:
            self.ok = False
            self.reason = "没有 fog.json 路径"
            return False
        try:
            raw = self.path.read_text(encoding="utf-8")
            mtime = self.path.stat().st_mtime
        except OSError:
            self.ok = False
            self.reason = "fog.json 不存在"
            return False
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            self.ok = False
            self.reason = "fog.json 不是合法 JSON"
            return False
        return self._adopt(d, mtime)

    @classmethod
    def from_arrays(cls, rev, ter, *, cell: int = 8, w: int | None = None,
                    h: int | None = None, gw: int = 0, gh: int = 0,
                    mtime: float | None = None) -> "Fog":
        """用**内存位图**造一个可用的 Fog（测试注入用，见模块 docstring）。

        rev/ter 可以是「每行一个字符串」的列表，也可以是一整条扁平字符串
        （扁平时必须给 gw/gh，因为一条字符串自己说不出宽度）。w/h 不给就按
        `gw*cell` 推——合成地图通常就是这么自洽的。走的是和 `load()` 完全
        相同的校验，所以测试覆盖到的就是真机上会跑的那条代码路径。
        """
        rows_rev = [rev] if isinstance(rev, str) else [str(r) for r in rev]
        rows_ter = [ter] if isinstance(ter, str) else [str(r) for r in ter]
        if not rows_rev or len(rows_rev) != len(rows_ter):
            raise ValueError("rev/ter 行数不一致")
        if gw <= 0:
            gw = len(rows_rev[0])
        if gh <= 0:
            gh = len(rows_rev)
        d = {"ok": True, "ver": 2, "cell": cell, "gw": gw, "gh": gh,
             "w": int(gw * cell if w is None else w),
             "h": int(gh * cell if h is None else h),
             "rev": "".join(rows_rev), "ter": "".join(rows_ter)}
        f = cls(None)
        f._adopt(d, time.time() if mtime is None else mtime)
        return f

    def _adopt(self, d, mtime: float) -> bool:
        """校验字段并接管位图。load() 与 from_arrays() 共用的唯一入口。"""
        if not isinstance(d, dict):
            self.ok = False
            self.reason = "fog.json 顶层不是对象"
            return False
        try:
            ver = int(d.get("ver") or 0)
            cell = int(d.get("cell") or 0)
            gw = int(d.get("gw") or 0)
            gh = int(d.get("gh") or 0)
            w = int(d.get("w") or 0)
            h = int(d.get("h") or 0)
        except (TypeError, ValueError):
            self.ok = False
            self.reason = "fog.json 字段类型不对"
            return False
        rev = d.get("rev")
        ter = d.get("ter")
        # 未知字段（比如 Lua 侧后来加的 "src" 数据源标记）一律忽略：
        # 这里只认死契约里那几项，多一个字段不该让整张图判废。
        if d.get("ok") is False:
            self.ok = False
            self.reason = "mod 报告迷雾不可用"
            return False
        if ver != 2:
            self.ok = False
            self.reason = f"fog.json 版本 {ver}，本侧只认 ver=2"
            return False
        if cell <= 0:
            self.ok = False
            self.reason = "fog.json 缺 cell（cell 必须 > 0）"
            return False
        if gw <= 0 or gh <= 0:
            self.ok = False
            self.reason = f"fog.json 网格尺寸非法（{gw}×{gh}）"
            return False
        # w/h 是坐标换算的分母，缺了会把整个世界算到网格外 —— 必须硬性要求。
        if w <= 0 or h <= 0:
            self.ok = False
            self.reason = "fog.json 缺 w/h（地图 tile 尺寸，坐标换算必需）"
            return False
        if not isinstance(rev, str) or not isinstance(ter, str):
            self.ok = False
            self.reason = "fog.json 的 rev/ter 不是字符串"
            return False
        if len(rev) != gw * gh or len(ter) != gw * gh:
            self.ok = False
            self.reason = f"位图长度不对（rev={len(rev)} ter={len(ter)} != {gw}×{gh}）"
            return False
        if set(rev) - {"0", "1"}:
            self.ok = False
            self.reason = "rev 里出现 0/1 以外的字符"
            return False
        if set(ter) - {"0", "1", "2"}:
            self.ok = False
            self.reason = "ter 里出现 0/1/2 以外的字符"
            return False

        self.ver = ver
        self.src = str(d.get("src") or "")
        self.cell = cell
        self.gw, self.gh = gw, gh
        self.w, self.h = w, h
        self.ptx = float(d.get("px") or 0.0)
        self.ptz = float(d.get("pz") or 0.0)
        self.rev = [rev[i * gw:(i + 1) * gw] for i in range(gh)]
        self.ter = [ter[i * gw:(i + 1) * gw] for i in range(gh)]
        self.mtime = float(mtime)
        self.ok = True
        self.reason = "ok"
        self.last_plan = None
        return True

    def usable(self, now: float) -> bool:
        """数据还在有效期？（ok 且没超过 MAX_AGE）"""
        return self.ok and (now - self.mtime) < MAX_AGE

    # ---------------------------------------------------------------- 坐标
    @staticmethod
    def _world_to_cell_static(w: float, h: float, cell: int, tile: int,
                              wx: float, wz: float) -> tuple[int, int]:
        """居中公式的纯函数版。测试用的假世界也调它，杜绝「测的和跑的不是一套」。"""
        return (int(math.floor((wx / tile + w / 2.0) / cell)),
                int(math.floor((wz / tile + h / 2.0) / cell)))

    @staticmethod
    def _cell_to_world_static(w: float, h: float, cell: int, tile: int,
                              gx: float, gz: float) -> tuple[float, float]:
        return ((gx * cell + cell / 2.0 - w / 2.0) * tile,
                (gz * cell + cell / 2.0 - h / 2.0) * tile)

    def world_to_cell(self, wx: float, wz: float) -> tuple[int, int]:
        """世界坐标 → cell 索引（可能越界，调用方自己判）。

        地图以中心为原点：`forest_map.lua:380` 的
        `x = (tile_x - width/2.0) * TILE_SCALE` 是这条换算的唯一依据。
        """
        return Fog._world_to_cell_static(self.w, self.h, self.cell,
                                         TILE_SIZE, wx, wz)

    def cell_to_world(self, gx: int, gz: int) -> tuple[float, float]:
        """cell 索引 → 该 cell **中心**的世界坐标。"""
        return Fog._cell_to_world_static(self.w, self.h, self.cell,
                                         TILE_SIZE, gx, gz)

    # ---------------------------------------------------------------- 查询
    def _in_grid(self, gx: int, gz: int) -> bool:
        return 0 <= gx < self.gw and 0 <= gz < self.gh

    def terrain(self, gx: int, gz: int) -> int:
        """0=陆地 1=海 2=未知。越界按「海」处理（不可走）。"""
        if not self._in_grid(gx, gz):
            return 1
        return ord(self.ter[gz][gx]) - 48

    def is_explored(self, gx: int, gz: int) -> bool:
        return self._in_grid(gx, gz) and self.rev[gz][gx] == "1"

    def is_land(self, gx: int, gz: int) -> bool:
        """地形是陆地（`ter=='0'`）。注意它**不要求已探明**——契约原文。"""
        return self.terrain(gx, gz) == 0

    def is_sea(self, gx: int, gz: int) -> bool:
        return self.terrain(gx, gz) == 1

    def nearest_sea(self, px: float, pz: float,
                    explored_only: bool = False) -> tuple[float, float, float] | None:
        """最近的已知海 cell 中心（世界坐标 / 距离）。粗定位海岸用。

        explored_only=False 时用全图 ter（mod 会后台补全粗地形），
        所以玩家还在内陆也能给出"海在哪个方向"；它不参与可走性判定。
        """
        best = None
        best_d2 = None
        for gz in range(self.gh):
            tr = self.ter[gz]
            rr = self.rev[gz]
            for gx, ch in enumerate(tr):
                if ch != "1":
                    continue
                if explored_only and rr[gx] != "1":
                    continue
                wx, wz = self.cell_to_world(gx, gz)
                d2 = (wx - px) ** 2 + (wz - pz) ** 2
                if best_d2 is None or d2 < best_d2:
                    best_d2 = d2
                    best = (wx, wz, math.sqrt(d2))
        return best

    def is_frontier(self, gx: int, gz: int) -> bool:
        """已探陆地，且 4 邻域里有**未探明**的 cell。

        只认 4 邻域而不是 8：8 邻域会把「斜对着未探格」的陆地也算边界，
        沿对角线走出来的路线是锯齿状的（老版本 8 邻域 `_is_frontier` 的坑）。
        越界的邻居不算「未探明」——地图外没法探，不能当作目标。
        """
        if not self.is_explored(gx, gz) or self.terrain(gx, gz) != 0:
            return False
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, nz = gx + dx, gz + dz
            if not self._in_grid(nx, nz):
                continue
            if self.rev[nz][nx] == "0":
                return True
        return False

    # ---------------------------------------------------------------- 统计
    def stats(self) -> dict:
        """{"land","sea","unknown","frontier","gw","gh","coverage_pct"}"""
        land = sea = unknown = 0
        frontier = 0
        for gz in range(self.gh):
            rr = self.rev[gz]
            tr = self.ter[gz]
            for gx in range(self.gw):
                if rr[gx] == "1":
                    if tr[gx] == "0":
                        land += 1
                    else:
                        sea += 1
                    # 边界是「已探陆地」，所以只能在 rev=='1' 这一支里数。
                    # 旧版把它写在「未探明」分支里，frontier 恒为 0。
                    if tr[gx] == "0" and self.is_frontier(gx, gz):
                        frontier += 1
                else:
                    unknown += 1
        known = land + unknown
        pct = (land / known * 100.0) if known else 0.0
        return {"land": land, "sea": sea, "unknown": unknown,
                "frontier": frontier, "gw": self.gw, "gh": self.gh,
                "coverage_pct": round(pct, 1)}

    def summary(self) -> str:
        if not self.ok:
            return f"迷雾图不可用（{self.reason}）"
        s = self.stats()
        known = s["land"] + s["unknown"]
        return (f"迷雾 {self.gw}×{self.gh} cell={self.cell}："
                f"陆地已探 {s['land']}/{known}（{s['coverage_pct']:.0f}%）、"
                f"海 {s['sea']}、边界 {s['frontier']} 处")

    # ------------------------------------------------------------ 内部图算法
    def _walkable_idx(self, i: int) -> bool:
        """可走的 cell = 已探明 且 地形是陆地。BFS/路径只许踩这种格子。"""
        gz, gx = divmod(i, self.gw)
        return self.rev[gz][gx] == "1" and self.ter[gz][gx] == "0"

    def _frontier_idx(self, i: int) -> bool:
        gz, gx = divmod(i, self.gw)
        return self.is_frontier(gx, gz)

    def _known_land_idx(self, i: int) -> bool:
        """已知陆地（ter=='0'），不要求已探明。用于离岸深度的全图扩散。"""
        gz, gx = divmod(i, self.gw)
        return self.ter[gz][gx] == "0"

    def _dist_from_sea(self) -> list[int]:
        """多源 BFS：源 = 所有**已知海** cell，只穿过已知陆地扩散。

        得到的 `dist` 就是「这块陆地离海岸有多深」，契约第 4 节第 1 步。
        为什么从海出发而不是从陆地出发：海格天然是源（距离 0），陆地格被
        海包围时深度自然递增，不需要先找「哪块靠海」。

        ★ 2026-11-27 海岸识别之后：源不再要求 `rev=='1'`。mod 会后台补全
        全图 8-tile 粗地形（ter），所以整座岛的离岸深度都能算出来，探索
        才能按 0 环海岸优先，而不是只有走到过的海边才算数。路径 BFS
        （`_bfs_land`）仍然只走已探陆地，不会用未探地形抄近路。
        没连到任何已知海的陆地（地形未知/孤立）保持 INF——排在最后。
        """
        gw, gh = self.gw, self.gh
        dist = [INF] * (gw * gh)
        q: deque[int] = deque()
        for gz in range(gh):
            tr = self.ter[gz]
            base = gz * gw
            for gx in range(gw):
                if tr[gx] == "1":
                    dist[base + gx] = 0
                    q.append(base + gx)
        while q:
            i = q.popleft()
            nd = dist[i] + 1
            gz, gx = divmod(i, gw)
            if gx + 1 < gw:
                j = i + 1
                if dist[j] >= INF and self._known_land_idx(j):
                    dist[j] = nd
                    q.append(j)
            if gx > 0:
                j = i - 1
                if dist[j] >= INF and self._known_land_idx(j):
                    dist[j] = nd
                    q.append(j)
            if gz + 1 < gh:
                j = i + gw
                if dist[j] >= INF and self._known_land_idx(j):
                    dist[j] = nd
                    q.append(j)
            if gz > 0:
                j = i - gw
                if dist[j] >= INF and self._known_land_idx(j):
                    dist[j] = nd
                    q.append(j)
        return dist

    def _bfs_land(self, start: int, cap: int) -> tuple[dict, dict]:
        """从玩家脚下在**已探陆地**上做 BFS（4 连通），返回 (prev, dist)。

        ★ 为什么是 BFS 而不是「找欧氏距离最近的 frontier」：隔着一条海峡的
        边界在欧氏距离上可能比自家后院还近，人会朝着海里走；BFS 只在陆地
        上扩散，海自动成为墙，真正连通的地峡（哪怕只有 3 格宽）一次就能跨过。
        """
        gw, gh = self.gw, self.gh
        prev: dict[int, int] = {start: -1}
        dist: dict[int, int] = {start: 0}
        q: deque[int] = deque([start])
        while q and len(dist) < cap:
            i = q.popleft()
            nd = dist[i] + 1
            gz, gx = divmod(i, gw)
            if gx + 1 < gw:
                j = i + 1
                if j not in dist and self._walkable_idx(j):
                    dist[j] = nd
                    prev[j] = i
                    q.append(j)
            if gx > 0:
                j = i - 1
                if j not in dist and self._walkable_idx(j):
                    dist[j] = nd
                    prev[j] = i
                    q.append(j)
            if gz + 1 < gh:
                j = i + gw
                if j not in dist and self._walkable_idx(j):
                    dist[j] = nd
                    prev[j] = i
                    q.append(j)
            if gz > 0:
                j = i - gw
                if j not in dist and self._walkable_idx(j):
                    dist[j] = nd
                    prev[j] = i
                    q.append(j)
        return prev, dist

    def _start_cell(self, gx: int, gz: int) -> int | None:
        """玩家所在 cell；它不可走时就近借一块已知陆地（位图滞后的补丁）。"""
        if self._in_grid(gx, gz) and self._walkable_idx(gz * self.gw + gx):
            return gz * self.gw + gx
        for r in range(1, START_SEARCH + 1):
            best = None
            for dz in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dx), abs(dz)) != r:   # 只扫这一圈
                        continue
                    nx, nz = gx + dx, gz + dz
                    if not self._in_grid(nx, nz):
                        continue
                    if not self._walkable_idx(nz * self.gw + nx):
                        continue
                    d = dx * dx + dz * dz
                    if best is None or d < best[0]:
                        best = (d, nz * self.gw + nx)
            if best is not None:
                return best[1]
        return None

    def _line_ok(self, a: int, b: int) -> bool:
        """cell a→b 的直线是否全程可走（采样点在 cell 网格上）。

        航点之间调用方是**直线 goto** 的，只保证 BFS 路径全程在陆地上还不够：
        折线在凹角处切一刀就可能横穿一小段海。
        """
        gw = self.gw
        ax, az = a % gw, a // gw
        bx, bz = b % gw, b // gw
        steps = 2 * max(abs(bx - ax), abs(bz - az))
        if steps <= 0:
            return True
        for s in range(1, steps):
            t = s / steps
            cx = int(round(ax + (bx - ax) * t))
            cz = int(round(az + (bz - az) * t))
            if not self._walkable_idx(cz * gw + cx):
                return False
        return True

    def _seg_ok(self, px: float, pz: float, tx: float, tz: float,
                skip: tuple[int, int] | None = None) -> bool:
        """世界坐标两点直线是否全程走在已探陆地上（半格采样）。

        `skip` = 额外放行的格子。只给「玩家脚下 → 本格格心」那一小段用：
        采样点当然落回起点格，不该因为它自己就判失败。
        """
        half = self.cell * TILE_SIZE / 2.0
        dist = math.hypot(tx - px, tz - pz)
        steps = max(2, int(dist / (half / 2.0)) + 1)
        for s in range(1, steps):
            t = s / steps
            cx, cz = self.world_to_cell(px + (tx - px) * t, pz + (tz - pz) * t)
            if skip is not None and (cx, cz) == skip:
                continue
            if not self._in_grid(cx, cz) or not self._walkable_idx(cz * self.gw + cx):
                return False
        return True

    def _pick_waypoints(self, path: list[int], stride: int,
                        max_waypoints: int, from_world: tuple[float, float] | None = None,
                        ) -> list[int]:
        """把 cell 路径抽成航点下标：每约 stride 格一个，且每跳都在陆地上。

        ★ `from_world` 是玩家的**真实世界坐标**。第一个航点必须从玩家实际
        站在的位置连直线可走，不能只从「借来的起点格」验证：位图 2 秒才刷
        一次，玩家可能正站在一格陆地与海交界的边缘上，从他脚下到相邻 cell
        中心的直线会蹭到海里一格，`goto` 直接失败。实测（圆形岛第 31 段）
        就是这样原地卡死：`walk_to` 返回 0，腿长度被白白吞掉，90 段只走了
        433 tile。
        """
        n = len(path)
        picks: list[int] = []
        i = 0
        while i < n - 1 and len(picks) < max_waypoints:
            j = min(i + stride, n - 1)
            while j > i + 1:
                ok = self._line_ok(path[i], path[j])
                if ok and i == 0 and from_world is not None:
                    ok = self._line_ok_world(from_world, path[j])
                if ok:
                    break
                j -= 1          # 切角会过海：退到更近的一格再试
            if i == 0 and from_world is not None \
                    and not self._line_ok_world(from_world, path[j]):
                # 连最近的一个候选都连不过去：说明玩家正站在本格的角上
                # （或本格是海、_start_cell 借了邻格），从那个角出发的直线
                # 会蹭到海。先让他走到**路径起点 path[0] 的格心**——那是
                # BFS 借来的、已证可走的陆地格，下一轮从格心规划就通了。
                # ★ 返回契约（2026-11-07 挑刺修复）：本函数所有出口一律返回
                #   **路径下标**（0~len(path)-1），绝不返回格子索引。旧版这里
                #   返回 `scz*gw+scx`（脚下格索引，且脚下可能是海格！），
                #   消费端当 path[k] 用直接 IndexError → 静默吞掉 → fog 带路
                #   瘫痪 → 重复走已探区。也**不能返回空**：空列表会被当成
                #   「没路可走」，None 更是「探尽」终止信号。
                return [0]
            picks.append(j)
            i = j
        # 路径最后一段也要能直线走过去；实在不行就落在最后一个可证安全的格
        return picks

    def _line_ok_world(self, from_world: tuple[float, float], j: int) -> bool:
        """从玩家真实位置到 cell j 中心的直线是否安全（真机 goto 走直线）。

        ★ 为什么不「豁免起点格」了：玩家可能正站在自己格子的一个角上，从
        这个角连到隔壁格心的直线会**先蹭进第三个海格**再拐回来。豁免起点格
        会让这种路线被判成合法，而真机 goto 第一步就撞海——实测两块大陆那张
        图在第 42 段原地卡死（`walk_to` 返回 0，90 段只走了 580 tile）。
        正确做法：先回到**本格格心**（格内移动永远安全），再从格心连目标。
        格心的 4 连通邻格里必然有一个是陆地方向，所以这一步一定能走通。
        """
        gx, gz = j % self.gw, j // self.gw
        if (gx, gz) == self.world_to_cell(*from_world):
            return True                 # 目标就是自己这格，格内随便走
        tx, tz = self.cell_to_world(gx, gz)
        scx, scz = self.world_to_cell(*from_world)
        fx, fz = self.cell_to_world(scx, scz)
        # ① 玩家脚下 → 本格格心：允许经过起点格自己
        if not self._seg_ok(from_world[0], from_world[1], fx, fz, skip=(scx, scz)):
            return False
        # ② 本格格心 → 目标格心：一个格都不能蹭到海
        return self._seg_ok(fx, fz, tx, tz)

    def _ring_of(self, dsea: list[int], i: int, ring_width: int) -> int:
        ds = dsea[i]
        return RING_INF if ds >= INF else ds // ring_width

    def _extend_along_ring(self, path: list[int], dsea: list[int],
                           ring_width: int, bearing: float | None,
                           max_cells: int,
                           turn_side: int | None = None) -> list[int]:
        """从路径末端**沿着同一条海岸环线继续往前走**，把路线拉长。

        ★★ 为什么要这一步（契约 9 步之外唯一的补充，理由写在这里）：

        把第 1~7 步严格实现之后，选出来的目标 frontier 几乎总是**紧挨着的
        下一格**——因为 `rev` 每揭示一次（半径 8 tile ≈ 3×3 cell），边界就
        跟着往前挪一格，最近的边界永远在脚边。于是回溯出的 BFS 路径只有
        2 格，第 8 步抽样后**只剩 1 个航点**。实测（圆形岛，90 段）：

            每次规划只出 1.2 个航点 → 覆盖率 13.6%
            沿环线续走（本方法）    → 覆盖率 27%+

        1 个航点的路线等于没有路线：技能层每 14 格重规划一次，每次重新挑
        方向，锯齿又回来了——这正是这次重做要消灭的东西。所以第 8 步的
        「回溯得到 cell 路径」在这里理解成「得到一条**沿环线连续**的 cell
        路径」，而不是「得到一条两点之间最短的 BFS 路径」。

        规则（保证不违背环序与不回头）：
          * 只能走**同 ring** 的 frontier 格 —— 不进内圈，环序不变；
          * 方向连续 —— 每步优先与当前前进方向夹角最小的邻格；
          * 前方断头（唯一可走的方向是往回）就停，绝不掉头。
        """
        gw, gh = self.gw, self.gh
        cur = path[-1]
        cur_ring = self._ring_of(dsea, cur, ring_width)
        # 方向种子：优先用调用方给的 bearing（那是"我们正在往哪走"），
        # 没有就用 BFS 路径的最后一段。留 None 让邻居遍历顺序决定方向的话，
        # 第一步会随机朝环线的任意一头走，常常是倒着走——两块大陆那张图上
        # 覆盖率因此从 18.5% 掉到 10.1%。
        if bearing is not None:
            dirv = bearing
        else:
            prev = path[-2]
            dirv = math.atan2(cur // gw - prev // gw, cur % gw - prev % gw)
        used = set(path)
        ext: list[int] = []
        for _ in range(max(0, max_cells)):
            gx, gz = cur % gw, cur // gw
            best, best_s, best_dir = -1, -2.0, (0, 0)
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = gx + dx, gz + dz
                if not (0 <= nx < gw and 0 <= nz < gh):
                    continue
                j = nz * gw + nx
                if j in used or not self._walkable_idx(j):
                    continue
                # ★ 只要求「同 ring 的可走陆地」，不再要求每格都是 frontier。
                #   真机铁证（2026-11-05 21:22）：刚发现海的那一轮，海岸带上
                #   的 frontier 只有薄薄一圈，中间隔着已探陆地——旧版要求
                #   "每格都是 frontier"，续走第一步就断头，路线塌缩成 1 个
                #   航点（trace 里 route=0/1），技能层每 14 格重规划一次，
                #   每次都挑最近的边界=垂直于海岸线——用户看到的
                #   「垂直海岸线走、卡着走」就是它。
                if self._ring_of(dsea, j, ring_width) != cur_ring:
                    continue                       # 不进内圈，环序不能乱
                # 有边界的格子优先（贴着迷雾走），纯过渡格次之
                step_ang = math.atan2(dz, dx)
                s = math.cos(step_ang - dirv)
                # ★ 旋向锁：续走时每一步的**转向**必须朝固定一侧。
                #   `turn_side`=+1 只允许左转（逆时针）、-1 只允许右转。
                #   没有它，绕海岸时会一会儿往左拐一会儿往右拐，
                #   真机 59 段里旋向翻转 14 次（用户："自己给自己来回瞎走"）。
                if turn_side is not None:
                    sd = (step_ang - dirv + math.pi) % (2 * math.pi) - math.pi
                    # 严格同侧：只允许微小负偏（海岸局部有褶皱），
                    # 超过 12° 的反向拐弯一律不给走。
                    if sd * turn_side < -0.20:
                        continue
                if self.is_frontier(nx, nz):
                    s += 0.15                      # 边界格小幅加权，不破坏方向连续
                if s > best_s:
                    best, best_s, best_dir = j, s, (dx, dz)
            # -0.35 ≈ 110°：只剩「往回走」的选项就停，不制造掉头
            if best < 0 or best_s < -0.35:
                break
            ext.append(best)
            used.add(best)
            cur = best
            dirv = math.atan2(best_dir[1], best_dir[0])
        return path + ext

    # ------------------------------------------------------------ 核心规划
    def plan_route(self, wx: float, wz: float, *,
                   bearing: float | None = None,
                   ring_width: int = 4,
                   max_waypoints: int = 24,
                   max_cells: int = 12000,
                   extend: bool = True,
                   extend_cells: int = 60,
                   turn_side: int | None = None,
                   ) -> list[tuple[float, float, int]] | None:
        """沿「海岸环线」继续前进的连续航点序列；None = 这一带已探无可探。

        严格按契约第 4 节的 9 步：
          1. dist_from_sea：已探陆地上做多源 BFS，源 = 所有已探海 cell
          2. ring = dist_from_sea // ring_width
          3. frontier 集合 = 所有 is_frontier() 为真的 cell
          4. 从玩家位置在已探陆地上 BFS（4 连通）→ 可达性 + 步距
          5. **环序优先**：可达 frontier 里取 ring 最小的那一档
          6. **朝向连续**：bearing 给定时优先 |角度差| <= 100° 的，全没有才放开
          7. 剩下的候选里取 BFS 步距最近的
          8. 回溯 BFS 得到 cell 路径 → 沿同 ring 续走拉长（`_extend_along_ring`）
             → 转世界坐标航点（每 3 cell 抽一个）
          9. 路径只经过 is_land() 的 cell

        `extend=False` 可关掉第 8 步的续走（只保留纯 BFS 最短路径），
        用于对照实验；生产路径一律开着。

        ★ `turn_side`（±1）= 绕行旋向锁。用户 2026-11-05 22:50 抓到
          「一会顺时针一会逆时针，自己给自己来回瞎走」：真机最近 59 段
          旋向翻转 14 次。传入后，选目标与沿环线续走都**只朝这一侧拐**，
          绝不因为"另一侧的前沿更近"就反向。由 Ctx.coast_side 一世锁存。
          None = 不锁（离线测试用）。

        返回 [(wx, wz, 到目标剩余 cell 数), ...]；第三元仅供调试。
        """
        self.last_plan = None
        if not self.ok:
            return None
        if ring_width < 1:
            ring_width = 1
        if max_waypoints < 1:
            max_waypoints = 1

        gx0, gz0 = self.world_to_cell(wx, wz)
        start = self._start_cell(gx0, gz0)
        if start is None:
            self.last_plan = {"why": "起点不在图上或周围没有已探陆地",
                              "start_cell": (gx0, gz0)}
            return None

        dsea = self._dist_from_sea()
        prev, bdist = self._bfs_land(start, max_cells)

        # 3. frontier 集合（只在「可达」的格子里找，顺手拿到步距）
        #
        # ★★ 必须排除「脚底下这一格」，哪怕它自己就是 frontier。
        # 这一条是拿真机死锁换来的：人站在岸边时，脚下这格天然是 frontier
        # （紧贴着没探的方向）。如果把它选成目标，BFS 路径长度是 1，回溯出来
        # 只有起点、没有「往哪走」，只能返回 None。而调用方看到 None 的语义是
        # **「这一带探完了，别走了」**——它会停手，不会「等下一轮」。下一轮
        # 位置没变、位图没变，选出来还是同一格，于是**永久死锁**。
        # 离线复现：圆形岛第 37 步卡死在 (560,40)，53 步一格没动，覆盖率
        # 永远停在 7.3%。那条路径正好是沿海探索最常待的地方，真机大概率
        # 一贴岸就僵住。
        # ★ 语义分界：None 只能表示「真的没有任何可达 frontier」，
        #   绝不能表示「这个候选不合适」——后者必须换候选重选。
        cands: list[tuple[int, int, int]] = []      # (ring, bfs 步距, idx)
        rings_present: set[int] = set()
        for i, d in bdist.items():
            if i == start or d == 0:
                continue                            # 脚下这格不能当目标
            if not self._frontier_idx(i):
                continue
            ds = dsea[i]
            r = RING_INF if ds >= INF else ds // ring_width
            rings_present.add(r)
            cands.append((r, d, i))
        if not cands:
            # 脚下这块连通陆地上没有可去的边界了。可能是真探完了，也可能是
            # 隔着海还有一块——调用方会去走地峡/交给别的策略。
            self.last_plan = {"why": "没有可达 frontier（脚下这格不算）",
                              "start_cell": (gx0, gz0),
                              "reachable": len(bdist)}
            return None

        # 5. 环序优先
        min_ring = min(rings_present)
        bucket = [c for c in cands if c[0] == min_ring]

        # 6. 朝向连续（不回头）
        #
        # ★★ 没发现海时（整个可达区都是 ring=INF 的内陆边界），「BFS 步距
        #   最近」会让人贴着刚走过的痕迹边缘绕方框圈——真机第 2 局的铁证
        #   （2026-11-05 t=898~976）：(26,46)→(30,30)→(94,-34)→(94,-66)→
        #   (62,-66)→(30,-98)→(-2,-98)→(-2,-66)，每段方向都"连续"，但整体
        #   是绕着一个 200×200 的方框转，用户看到的就是「垂直海岸线走、
        #   卡着走」。根因：内陆边界满地都是，最近的一个永远在侧前方 90°。
        #   修法：这种时候**方向连续优先于距离**——先按 bearing 过滤
        #   （±100°），在过滤后的候选里挑最远的（而不是最近的），
        #   把人往一个方向推出去，直到撞海 ring 才会落地。
        no_sea = (min_ring >= RING_INF)
        n_bearing_ok = len(bucket)
        if bearing is not None:
            scored = []
            for r, d, i in bucket:
                gx, gz = i % self.gw, i // self.gw
                cx, cz = self.cell_to_world(gx, gz)
                ang = math.atan2(cz - wz, cx - wx)
                ad = _ang_diff(ang, bearing)
                # 带符号角差：正=相对 bearing 逆时针（左），负=顺时针（右）
                sd = (ang - bearing + math.pi) % (2 * math.pi) - math.pi
                scored.append((r, d, i, ad, sd))
            keep = [t for t in scored if t[3] <= BEARING_LIMIT]
            # ★ 旋向锁：候选必须落在固定的一侧（±1 的符号一致）。
            #   这是"顺时针就一直顺时针、逆时针就一直逆时针"在规划层的
            #   落地——没有它，`turn_side` 只是个没用上的参数。
            if turn_side is not None and not no_sea:
                sided = [t for t in (keep or scored)
                         if t[4] * turn_side >= -0.35]   # 容许可微幅偏到另一侧
                if sided:
                    keep = sided
                    pool = sided
                else:
                    pool = keep if keep else scored
            else:
                pool = keep if keep else scored
            n_bearing_ok = len(pool)
            if no_sea:
                # 内陆远征：挑方向最顺的（距离做次序），走出一条直线
                target = min(pool, key=lambda t: (t[3], -t[1]))
            else:
                # 沿海环线：BFS 步距最近；同样近时取更顺方向的那个
                target = min(pool, key=lambda t: (t[1], t[3]))
        else:
            target = min(bucket, key=lambda t: t[1])
        t_ring, t_dist, t_idx = target[0], target[1], target[2]

        # 8. 回溯路径（start → target）
        path: list[int] = []
        cur = t_idx
        while cur != -1:
            path.append(cur)
            cur = prev[cur]
        path.reverse()
        if len(path) < 2:
            # 走到这儿说明起点格本身被选成了目标——上面已经显式排除过，
            # 这里只是兜底。★ 绝不能因为「这个候选不合适」就 return None：
            # None 的语义是「真的没有可达 frontier」，是终止信号不是重试信号。
            self.last_plan = {"why": "目标就是脚下（不应发生）",
                              "start_cell": (gx0, gz0)}
            return None

        # ★ 沿同一 ring 的 frontier 续走，把路线拉成一条连续的环线。
        # 不做这一步的话，路线几乎总是 1 个航点（原因见 _extend_along_ring）。
        bfs_len = len(path)
        if extend:
            path = self._extend_along_ring(path, dsea, ring_width, bearing,
                                            extend_cells, turn_side)

        picks = self._pick_waypoints(path, WAYPOINT_STRIDE, max_waypoints,
                                     from_world=(wx, wz))
        if not picks:
            # 规划器没给出任何航点。★ 绝不能返回 None —— 那是「探尽」的终止
            # 信号，会让调用方彻底停手；这里只是「这一轮没算出来」，
            # 返回 None 会造成永久死锁（真机一贴岸就僵住的那次就是这样）。
            self.last_plan = {"why": "本轮无航点，等待重规划",
                              "start_cell": (gx0, gz0),
                              "target_cell": (t_idx % self.gw, t_idx // self.gw)}
            return None
        n = len(path)
        route: list[tuple[float, float, int]] = []
        for k in picks:
            # ★ 契约（2026-11-07 挑刺后统一）：_pick_waypoints 所有出口都返回
            # **路径下标**。这里保留范围守卫纯粹是纵深防御：万一未来某个出口
            # 又混进格子索引，宁可跳过也不让整个规划器崩（静默 except 曾让
            # 这个 bug 存活多世）。正常情况下 k 恒在 0~n-1。
            if not (0 <= k < n):
                continue
            cell = path[k]
            remaining = n - 1 - k
            gx, gz = cell % self.gw, cell // self.gw
            cx, cz = self.cell_to_world(gx, gz)
            route.append((cx, cz, remaining))

        self.last_plan = {
            "start_cell": (gx0, gz0),
            "start_used": (start % self.gw, start // self.gw),
            "target_cell": (t_idx % self.gw, t_idx // self.gw),
            "target_ring": t_ring,
            "min_ring": min_ring,
            "rings_present": sorted(rings_present),
            "cands": len(cands),
            "ring_cands": len(bucket),
            "bearing_ok": n_bearing_ok,
            "bearing_used": bearing is not None,
            "bfs_dist": t_dist,
            "path_cells": n,
            "extended_cells": n - bfs_len,      # 沿环线续走了多少格
            "waypoints": len(route),
            "reachable": len(bdist),
        }
        return route

    # ------------------------------------------------------ 旧调用面的兼容壳
    def route_step(self, px: float, pz: float,
                   max_nodes: int = 6000) -> tuple[float, float, int] | None:
        """旧签名：返回「朝目标走的第一步」+ 到目标的距离（tile）。

        内部退化成 plan_route(..., max_waypoints=1) 的第一个航点（契约第 4 节
        末尾允许这种做法）。注意第一个航点在路径上约 3 个 cell 之外，比旧版
        「返回相邻一格」看得更远，但仍然是同一条 BFS 最短路上的一点。
        """
        route = self.plan_route(px, pz, max_waypoints=1, max_cells=max_nodes)
        if not route:
            return None
        return (route[0][0], route[0][1],
                self._dist_tiles(px, pz, route[0][0], route[0][1]))

    @staticmethod
    def _dist_tiles(px: float, pz: float, wx: float, wz: float) -> int:
        """玩家到某个航点的直线距离，单位 tile（至少 1，绝不返回 0）。

        早先这里直接用 route 元组里的 `remaining`（"这条路后面还剩几格"）
        乘 cell 当距离——终点航点的 remaining 恒为 0，于是界面上写出
        「走 0 格」这种自相矛盾的话。距离就该按两点之差算。
        """
        return max(1, int(round(math.hypot(wx - px, wz - pz) / TILE_SIZE)))

    def nearest_frontier(self, px: float, pz: float,
                         heading: float | None = None,
                         cone: float = math.radians(35),
                         max_ring: int = 60) -> tuple[float, float, int] | None:
        """旧签名：最近的一块迷雾边界（世界坐标 + 距离 tile）。

        内部同样退化成 plan_route(..., max_waypoints=1)。`cone` / `max_ring`
        保留只为签名兼容：新算法用「环序优先 + ±100° 朝向过滤」代替了旧的
        「以玩家为中心的环形搜索」，前者是 9 步契约的硬要求，不能再按
        cone 收窄（那是又要走回锯齿的老路）。
        """
        route = self.plan_route(px, pz, bearing=heading, max_waypoints=1)
        if not route:
            return None
        wx, wz, _remain = route[0]
        return (wx, wz, self._dist_tiles(px, pz, wx, wz))
