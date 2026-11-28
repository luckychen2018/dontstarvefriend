"""扫地机器人式覆盖地图：visited / seen / unknown / blocked + 持久 target。

为什么不用 fog.rev 直接当目标：rev 是"看见过"，玩家站在海岸就能把一大片
内地标成已探；它不知道哪些路**走过**。结果就是被采花/逃跑打断后，下一次
又按"最近边界"重选，来回走已探区。

这里按 2 tile 一格维护 visited（玩家轨迹覆盖，半径约 1 格），目标从
"未 visited 的已知陆地"里选；优先 rev==0 的 unseen，其次 seen 未走。
target 一旦选定就持久化，采花/逃命/守夜只暂停，不换目标；目标覆盖/失败
才换下一个。这就是机器人吸尘器的动态覆盖。
"""

from __future__ import annotations

import json
import math
import time
from collections import deque
from pathlib import Path

TILE = 4.0
FOG_CELL = 8
STEP = 2                  # 每个覆盖格 = 2 tile = 8 世界单位
VISIT_WORLD = 7.0         # 经过时覆盖半径（世界单位）
TARGET_HIT = 7.0          # 离目标这么近就算覆盖到
BAD_TTL = 90.0            # 目标 A* 失败后的冷却


class CoverageMap:
    def __init__(self, root: Path | str, boot: int, fog) -> None:
        self.path = Path(root) / "coverage.json"
        self.boot = int(boot or 0)
        self.w = int(getattr(fog, "w", 0) or 0)
        self.h = int(getattr(fog, "h", 0) or 0)
        self.step = STEP
        self.visited: set[int] = set()
        self.target: int | None = None
        self.bad: dict[int, float] = {}
        self._last_save = 0.0
        self._land: set[int] = set()
        self.cw = (self.w + STEP - 1) // STEP if self.w else 0
        self.ch = (self.h + STEP - 1) // STEP if self.h else 0
        if not self._load():
            self._rebuild_land(fog)
            self.save(force=True)
        else:
            self._rebuild_land(fog)

    # ── 坐标 ──
    def cell_of_world(self, wx: float, wz: float) -> tuple[int, int]:
        tx = wx / TILE + self.w / 2.0
        tz = wz / TILE + self.h / 2.0
        cx = min(max(int(tx // self.step), 0), self.cw - 1)
        cz = min(max(int(tz // self.step), 0), self.ch - 1)
        return cx, cz

    def world_of_cell(self, cx: int, cz: int) -> tuple[float, float]:
        tx = cx * self.step + self.step / 2.0
        tz = cz * self.step + self.step / 2.0
        return ((tx - self.w / 2.0) * TILE,
                (tz - self.h / 2.0) * TILE)

    def _fog_cell(self, cx: int, cz: int) -> tuple[int, int]:
        tx = cx * self.step + self.step // 2
        tz = cz * self.step + self.step // 2
        return tx // FOG_CELL, tz // FOG_CELL

    # ── 索引 ──
    def _idx(self, cx: int, cz: int) -> int:
        return cz * self.cw + cx

    def _cell(self, i: int) -> tuple[int, int]:
        return i % self.cw, i // self.cw

    def _rebuild_land(self, fog) -> None:
        self._land = set()
        if fog is None or not getattr(fog, "ok", False):
            return
        for cz in range(self.ch):
            for cx in range(self.cw):
                fx, fz = self._fog_cell(cx, cz)
                if 0 <= fx < fog.gw and 0 <= fz < fog.gh and fog.ter[fz][fx] == "0":
                    self._land.add(self._idx(cx, cz))

    # ── 持久化 ──
    def _load(self) -> bool:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if int(d.get("boot") or 0) != self.boot:
            return False
        if (int(d.get("w") or 0) != self.w or int(d.get("h") or 0) != self.h
                or int(d.get("step") or 0) != self.step):
            return False
        try:
            self.visited = {int(v) for v in d.get("visited") or []
                            if 0 <= int(v) < self.cw * self.ch}
            t = d.get("target")
            self.target = int(t) if t is not None and 0 <= int(t) < self.cw * self.ch else None
            return True
        except Exception:
            return False

    def save(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_save < 2.0:
            return
        self._last_save = now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            land = len(self._land)
            vis = len(self.visited & self._land) if self._land else len(self.visited)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "boot": self.boot, "w": self.w, "h": self.h, "step": self.step,
                "visited": sorted(self.visited),
                "target": self.target,
                "land": land, "visited_n": vis,
                "pct": round(100.0 * vis / land, 1) if land else 0.0,
                "unvisited": max(0, land - vis),
                "updated": round(now, 3),
            }, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    # ── 覆盖 ──
    def mark_visited(self, px: float, pz: float) -> None:
        cx, cz = self.cell_of_world(px, pz)
        rad = max(1, int(math.ceil(VISIT_WORLD / (self.step * TILE))))
        changed = False
        for dz in range(-rad, rad + 1):
            for dx in range(-rad, rad + 1):
                x, z = cx + dx, cz + dz
                if 0 <= x < self.cw and 0 <= z < self.ch:
                    i = self._idx(x, z)
                    if i in self._land and i not in self.visited:
                        self.visited.add(i)
                        changed = True
        if changed:
            self.save()

    def _target_hit(self, px: float, pz: float) -> bool:
        if self.target is None:
            return False
        cx, cz = self._cell(self.target)
        wx, wz = self.world_of_cell(cx, cz)
        if math.hypot(wx - px, wz - pz) <= TARGET_HIT:
            return True
        return self.target in self.visited

    def _reachable_fog(self, fog, start: tuple[int, int]) -> dict[int, int]:
        gw, gh = fog.gw, fog.gh
        q = deque([start])
        dist = {start[1] * gw + start[0]: 0}
        while q:
            gx, gz = q.popleft()
            base = gz * gw + gx
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = gx + dx, gz + dz
                if not (0 <= nx < gw and 0 <= nz < gh):
                    continue
                j = nz * gw + nx
                if j in dist or fog.ter[nz][nx] != "0":
                    continue
                dist[j] = dist[base] + 1
                q.append((nx, nz))
        return dist

    def next_target(self, st: dict | None, fog) -> tuple[float, float] | None:
        if st is None or fog is None or not getattr(fog, "ok", False):
            return None
        p = st.get("player") or {}
        px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
        self.mark_visited(px, pz)
        if self.target is not None and not self._target_hit(px, pz):
            cx, cz = self._cell(self.target)
            return self.world_of_cell(cx, cz)
        self.target = None

        self._rebuild_land(fog)
        if not self._land:
            return None
        gx, gz = fog.world_to_cell(px, pz)
        if not (0 <= gx < fog.gw and 0 <= gz < fog.gh and fog.ter[gz][gx] == "0"):
            # 玩家在海上/未知：就近找一块陆地作为 BFS 起点
            best = None
            for fz in range(fog.gh):
                for fx in range(fog.gw):
                    if fog.ter[fz][fx] != "0":
                        continue
                    wx, wz = fog.cell_to_world(fx, fz)
                    d = (wx - px) ** 2 + (wz - pz) ** 2
                    if best is None or d < best[0]:
                        best = (d, fx, fz)
            if best is None:
                return None
            gx, gz = best[1], best[2]
        reach = self._reachable_fog(fog, (gx, gz))
        now = time.time()
        unseen = None       # (fog步距, 覆盖格索引)
        seen = None
        for i in self._land:
            if i in self.visited:
                continue
            bad_until = self.bad.get(i, 0.0)
            if bad_until > now:
                continue
            cx, cz = self._cell(i)
            fx, fz = self._fog_cell(cx, cz)
            fd = reach.get(fz * fog.gw + fx)
            if fd is None:
                continue
            fresh = fog.rev[fz][fx] == "0"
            cand = (fd, i)
            if fresh:
                if unseen is None or cand < unseen:
                    unseen = cand
            else:
                if seen is None or cand < seen:
                    seen = cand
        pick = unseen or seen
        if pick is None:
            self.save()
            return None
        self.target = pick[1]
        self.save(force=True)
        cx, cz = self._cell(self.target)
        return self.world_of_cell(cx, cz)

    def fail_target(self) -> None:
        if self.target is not None:
            self.bad[self.target] = time.time() + BAD_TTL
            self.target = None
            self.save(force=True)

    def stats(self) -> dict:
        land = len(self._land)
        vis = len(self.visited & self._land) if self._land else len(self.visited)
        return {
            "boot": self.boot, "land": land, "visited": vis,
            "pct": round(100.0 * vis / land, 1) if land else 0.0,
            "target": self.target,
            "unvisited": max(0, land - vis),
        }
