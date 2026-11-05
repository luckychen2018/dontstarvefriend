"""引擎迷雾栅格：哪块黑就往哪走。

这个模块是「探图」的根本重写。

用户的原话：*"你要沿着海岸线走，而不是瞎猜一个方向。最本质的是看还有
哪些未探明的地方。"* 完全正确——沿切线转多少度是在**猜**，而原版玩家
探图看的是小地图上还没揭开的部分：哪块黑就往哪去。而且贴着海岸走还有
一个致命缺陷：两块大陆之间常常只有一条窄窄的地峡相连，贴着这块大陆的
海岸绕一圈，很可能从地峡口旁边擦过去，然后整块新大陆都看不见。

数据来源：`probe/modmain.lua` 的 `map_fog()`。它每 2 秒把引擎 Map 的
已探明状态降采样成 cell=8 tile 的网格，写到游戏 mod 目录的 fog.json：

    '1' = 已探明陆地
    '2' = 已探明海（走不过去）
    '3' = 未探明海（同样走不过去——不区分它，海岸外的黑区就会被当成
          "还没探的陆地"，人一头撞进海里，另一块大陆永远走不到）
    '0' = 未探明陆地

导航策略（frontier-based exploration，机器人领域三十年没变过的老办法）：

* **frontier** = 未探明、但紧挨着已探明陆地的格子。也就是"迷雾的边界"。
  只认贴着已知陆地的 '0'，深海里那些 '0' 永远不会被选中。
* **优先正前方**：先在当前朝向 ±60° 里找最近的 frontier，这就是用户要的
  "心无旁骛一直往前走"；前方实在没有，才回头补身后的坑。
* **目标锁定几段**：同一个 frontier 连走几段再换，不在相邻格子之间抖。

于是"绕图"变成"把每一块黑的边界吃掉"，地峡、内陆、海湾一个都漏不了。
"""

from __future__ import annotations

import json
import math
from collections import deque
from pathlib import Path

# DS 的世界坐标 = tile 坐标 × 4（TILE_SIZE）。mod 侧的 GetTileAtPoint
# 也按这个换算，两边必须一致。
TILE_SIZE = 4

# 网格超过这么久没更新就当过期：游戏暂停、退回主菜单、mod 没加载，
# 这三种情况下 fog.json 会停在最后一帧，照着它走就是照着旧地图走。
MAX_AGE = 25.0


def _ang_diff(a: float, b: float) -> float:
    return abs((a - b + math.pi) % (2 * math.pi) - math.pi)


class Fog:
    """一张只读的迷雾位图 + frontier 查询。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self.path = (Path(root) / "fog.json") if root else None
        self.ok = False
        self.reason = "未加载"
        self.cell = 8
        self.gw = 0
        self.gh = 0
        self.w = 0
        self.h = 0
        self.rows: list[str] = []
        self.ptx = 0.0
        self.ptz = 0.0
        self.mtime = 0.0

    # ---------------------------------------------------------------- 读取
    def load(self) -> bool:
        """从 fog.json 重新读取。失败时 self.ok=False，调用方退回旧策略。"""
        if self.path is None:
            self.ok = False
            self.reason = "没有 fog.json 路径"
            return False
        try:
            raw = self.path.read_text(encoding="utf-8")
            self.mtime = self.path.stat().st_mtime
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
        if not d.get("ok"):
            self.ok = False
            self.reason = "mod 报告迷雾不可用"
            return False
        bits = d.get("bits") or ""
        gw, gh = int(d.get("gw") or 0), int(d.get("gh") or 0)
        if gw <= 0 or gh <= 0 or len(bits) != gw * gh:
            self.ok = False
            self.reason = f"位图长度不对（{len(bits)} != {gw}×{gh}）"
            return False
        self.cell = int(d.get("cell") or 8)
        self.gw, self.gh = gw, gh
        self.w, self.h = int(d.get("w") or 0), int(d.get("h") or 0)
        self.ptx = float(d.get("ptx") or 0.0)
        self.ptz = float(d.get("ptz") or 0.0)
        self.rows = [bits[i * gw:(i + 1) * gw] for i in range(gh)]
        self.ok = True
        self.reason = "ok"
        return True

    def usable(self, now: float) -> bool:
        """数据还在有效期？"""
        return self.ok and (now - self.mtime) < MAX_AGE

    # ---------------------------------------------------------------- 查询
    def at(self, gx: int, gz: int) -> str:
        if gx < 0 or gz < 0 or gx >= self.gw or gz >= self.gh:
            return "2"          # 地图外一律当不可走
        return self.rows[gz][gx]

    def _is_frontier(self, gx: int, gz: int) -> bool:
        """未探明、且八邻域里有已探明陆地。"""
        if self.at(gx, gz) != "0":
            return False
        for dz in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dx == 0 and dz == 0:
                    continue
                if self.at(gx + dx, gz + dz) == "1":
                    return True
        return False

    def stats(self) -> dict:
        """覆盖统计。land_known=已探陆地格数，frontier=可见边界格数。"""
        land = sea = unknown = 0
        frontier = 0
        for gz in range(self.gh):
            row = self.rows[gz]
            for gx in range(self.gw):
                c = row[gx]
                if c == "1":
                    land += 1
                elif c in ("2", "3"):
                    sea += 1
                else:               # '0' 才是"未探明的陆地"，是唯一的目标
                    unknown += 1
                    if self._is_frontier(gx, gz):
                        frontier += 1
        return {"land": land, "sea": sea, "unknown": unknown,
                "frontier": frontier, "gw": self.gw, "gh": self.gh}

    def route_step(self, px: float, pz: float,
                   max_nodes: int = 6000) -> tuple[float, float, int] | None:
        """在陆地上做 BFS，返回"朝最近一块迷雾边界走的第一步 + 目标距离"。

        ★ 为什么不用环形搜索：环形只看距离，不看可达性。隔着一条海峡的
        frontier 在欧氏距离上可能比自家后院还近，人就会朝海里撞——离线
        模拟里 327 段撞海 1173 次，另一块大陆永远走不到。
        BFS 只在非海格上扩散，海自动成为墙：同一块大陆的边界总是先被找到，
        真正连通的地峡（哪怕只有 24 格宽）一次就能跨过去。

        返回 (世界x, 世界z, 目标距离格)；None = 这块大陆上没有未探边界了。
        """
        if not self.ok:
            return None
        c = self.cell
        sx = int(px // TILE_SIZE // c)
        sz = int(pz // TILE_SIZE // c)
        if not (0 <= sx < self.gw and 0 <= sz < self.gh):
            return None

        seen: dict[tuple[int, int], tuple[int, int] | None] = {(sx, sz): None}
        q = deque([(sx, sz)])
        goal = None
        while q and len(seen) < max_nodes:
            gx, gz = q.popleft()
            if (gx, gz) != (sx, sz) and self._is_frontier(gx, gz):
                goal = (gx, gz)
                break
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                n = (gx + dx, gz + dz)
                if n in seen:
                    continue
                if self.at(n[0], n[1]) in ("2", "3"):
                    continue           # 海：陆地上的 BFS 到此为止
                seen[n] = (gx, gz)
                q.append(n)
        if goal is None:
            return None

        # 回溯到起点的第一步。BFS 保证这是最短路径上的第一步。
        cur = goal
        prev = seen[cur]
        while prev is not None and prev != (sx, sz):
            cur = prev
            prev = seen[cur]
        gx, gz = cur
        wx = (gx * c + c / 2.0) * TILE_SIZE
        wz = (gz * c + c / 2.0) * TILE_SIZE
        d = int(math.hypot(goal[0] - sx, goal[1] - sz) * c)
        return (wx, wz, d)

    def nearest_frontier(self, px: float, pz: float,
                         heading: float | None = None,
                         cone: float = math.radians(35),
                         max_ring: int = 60) -> tuple[float, float, int] | None:
        """离 (px,pz) 最近的 frontier，返回 (世界x, 世界z, 距离格)。

        ★ 位置必须由调用方传进来，不能用 fog.json 里的 ptx/ptz：
        那张位图两秒才刷一次，人已经走出十几格了；拿旧起点做 BFS，
        会一直在"我刚才站的地方"附近找边界，走不动也回不了家。
        （离线模拟里这个 bug 的表现是：西大陆探到 100%，然后原地打转，
        永远想不起地峡那边还有一整块没探。）

        找到就锁一会儿（调用方负责锁）。返回 None 表示这张图上没有边界了。
        """
        if not self.ok:
            return None
        c = self.cell
        gx0 = int(px // TILE_SIZE // c)
        gz0 = int(pz // TILE_SIZE // c)
        if not (0 <= gx0 < self.gw and 0 <= gz0 < self.gh):
            return None

        def to_world(gx: int, gz: int) -> tuple[float, float, int]:
            wx = (gx * c + c / 2.0) * TILE_SIZE
            wz = (gz * c + c / 2.0) * TILE_SIZE
            d = int(math.hypot(gx - gx0, gz - gz0) * c)
            return (wx, wz, d)

        def ring(r: int):
            if r == 0:
                yield gx0, gz0
                return
            for i in range(-r, r + 1):
                yield gx0 + i, gz0 - r
                yield gx0 + i, gz0 + r
            for j in range(-r + 1, r):
                yield gx0 - r, gz0 + j
                yield gx0 + r, gz0 + j

        fallback: tuple[float, float, int] | None = None
        first_r: int | None = None
        for r in range(0, max_ring + 1):
            hits = [(x, z) for x, z in ring(r) if self._is_frontier(x, z)]
            if not hits:
                continue
            if heading is None:
                return to_world(*hits[0])
            if fallback is None:
                first_r, fallback = r, to_world(*hits[0])
            # 同一环上可能有多个边界格，取**方向最正**的那个——
            # 取遍历顺序第一个的话，正东的边界会被"东北偏北"抢走，
            # 人就会斜着走，越走越偏。
            best, best_d = None, 9.9
            for x, z in hits:
                ang = math.atan2(z - gz0, x - gx0)
                d = _ang_diff(ang, heading)
                if d < best_d:
                    best, best_d = (x, z), d
            if best is not None and best_d <= cone:
                return to_world(*best)
            # 眼前这一环只有斜后方的边界（很常见：站在圆弧的内侧）。
            # 别急着认命——界面上"正前方"的边界往往就在下一两环。
            # 往后多看 4 环（≈32 格）还没等到，才退回最近的那个。
            if first_r is not None and r - first_r >= 4:
                break
        return fallback

    def summary(self) -> str:
        if not self.ok:
            return f"迷雾图不可用（{self.reason}）"
        s = self.stats()
        known = s["land"] + s["unknown"]
        pct = (s["land"] / known * 100) if known else 0.0
        return (f"迷雾 {self.gw}×{self.gh} cell={self.cell}："
                f"陆地已探 {s['land']}/{known}（{pct:.0f}%）、"
                f"海 {s['sea']}、边界 {s['frontier']} 处")
