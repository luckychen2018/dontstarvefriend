"""海岸线数据：读 mod 写的 coast.json，给出陆地/海细网格和海岸线段。

数据来源是引擎地形（只读）：mod 在玩家周围 ±16 tile 内按 1-tile 精度查
GetTileAtPoint，把 0/1/2 写进 mask。这里只做几何转换：
    tile 坐标 → 世界坐标（世界 (0,0) 是地图中心，乘 TILE_SCALE=4）
    陆地 cell 与海 cell 的公共边 → 世界坐标线段（合并共线段）

不猜颜色、不截图：引擎说哪格是海就是海，所以海岸线在夜晚/黄昏也不会漂。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

TILE_SIZE = 4
MAX_AGE = 8.0


class Coast:
    def __init__(self, root: Path | str | None = None) -> None:
        self.ok = False
        self.reason = "未加载"
        self.mtime = 0.0
        self.w = 0
        self.h = 0
        self.ox = 0
        self.oz = 0
        self.gw = 0
        self.gh = 0
        self.mask = ""
        self.px = 0.0
        self.pz = 0.0
        self.ptx = 0
        self.ptz = 0
        self._path = Path(root) / "coast.json" if root is not None else None

    # ── 加载 ──
    def load(self) -> bool:
        if self._path is None:
            self.reason = "未指定交换目录"
            return False
        try:
            mtime = self._path.stat().st_mtime
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError:
            self.reason = "读不到 coast.json"
            return False
        except Exception as exc:  # noqa: BLE001
            self.reason = f"coast.json 解析失败：{exc.__class__.__name__}"
            return False

        if not data.get("ok") or int(data.get("ver") or 0) != 1:
            self.reason = "coast.json 版本/ok 不对"
            return False
        try:
            w = int(data["w"])
            h = int(data["h"])
            ox = int(data["ox"])
            oz = int(data["oz"])
            gw = int(data["gw"])
            gh = int(data["gh"])
        except (KeyError, TypeError, ValueError):
            self.reason = "coast.json 缺尺寸字段"
            return False
        mask = data.get("mask")
        if not isinstance(mask, str) or len(mask) != gw * gh:
            self.reason = f"mask 长度 {len(mask) if isinstance(mask, str) else '?'} != {gw}×{gh}"
            return False
        if set(mask) - {"0", "1", "2"}:
            self.reason = "mask 出现 0/1/2 以外的字符"
            return False

        self.ok = True
        self.reason = ""
        self.mtime = mtime
        self.w, self.h = w, h
        self.ox, self.oz = ox, oz
        self.gw, self.gh = gw, gh
        self.mask = mask
        self.px = float(data.get("px") or 0.0)
        self.pz = float(data.get("pz") or 0.0)
        self.ptx = int(data.get("ptx") or 0)
        self.ptz = int(data.get("ptz") or 0)
        return True

    def usable(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.ok and (now - self.mtime) < MAX_AGE

    # ── 单元分类 ──
    def terrain(self, gx: int, gz: int) -> int:
        if gx < 0 or gx >= self.gw or gz < 0 or gz >= self.gh:
            return 2
        return ord(self.mask[gz * self.gw + gx]) - 48

    def is_sea(self, gx: int, gz: int) -> bool:
        return self.terrain(gx, gz) == 1

    def is_land(self, gx: int, gz: int) -> bool:
        return self.terrain(gx, gz) == 0

    def tile_of(self, gx: int, gz: int) -> tuple[int, int]:
        return self.ox + gx, self.oz + gz

    def tile_rect(self, tx: int, tz: int) -> tuple[float, float, float, float]:
        """tile 的世界包围盒 (x0, z0, x1, z1)。"""
        x0 = (tx - self.w / 2.0) * TILE_SIZE
        z0 = (tz - self.h / 2.0) * TILE_SIZE
        return x0, z0, x0 + TILE_SIZE, z0 + TILE_SIZE

    # ── 海岸线段 ──
    def segments(self) -> list[tuple[float, float, float, float]]:
        """陆地与海的公共边，返回世界坐标线段 (x1,z1,x2,z2)。"""
        if not self.ok:
            return []
        vert: dict[float, list[tuple[float, float]]] = {}
        horz: dict[float, list[tuple[float, float]]] = {}

        def add_vert(x: float, z0: float, z1: float) -> None:
            vert.setdefault(round(x, 4), []).append((z0, z1))

        def add_horz(z: float, x0: float, x1: float) -> None:
            horz.setdefault(round(z, 4), []).append((x0, x1))

        for gz in range(self.gh):
            for gx in range(self.gw):
                if not self.is_land(gx, gz):
                    continue
                tx, tz = self.tile_of(gx, gz)
                x0, z0, x1, z1 = self.tile_rect(tx, tz)
                if self.is_sea(gx + 1, gz):
                    add_vert(x1, z0, z1)
                if self.is_sea(gx - 1, gz):
                    add_vert(x0, z0, z1)
                if self.is_sea(gx, gz - 1):
                    add_horz(z0, x0, x1)
                if self.is_sea(gx, gz + 1):
                    add_horz(z1, x0, x1)

        out: list[tuple[float, float, float, float]] = []

        def merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
            spans = sorted(spans)
            merged: list[tuple[float, float]] = []
            for a, b in spans:
                if not merged or a > merged[-1][1] + 1e-4:
                    merged.append([a, b])  # type: ignore[arg-type]
                elif b > merged[-1][1]:
                    merged[-1] = (merged[-1][0], b)
            return [(a, b) for a, b in merged]

        for x, spans in vert.items():
            for z0, z1 in merge(spans):
                out.append((x, z0, x, z1))
        for z, spans in horz.items():
            for x0, x1 in merge(spans):
                out.append((x0, z, x1, z))
        return out

    # ── 平滑轮廓（子格拐角 → Chaikin 样条）──
    def _corner_world(self, c: tuple[int, int]) -> tuple[float, float]:
        tx, tz = c
        return ((tx - self.w / 2.0) * TILE_SIZE,
                (tz - self.h / 2.0) * TILE_SIZE)

    def _boundary_edges(self) -> list[tuple[tuple[int, int], tuple[int, int]]]:
        edges = set()
        for gz in range(self.gh):
            for gx in range(self.gw):
                if not self.is_land(gx, gz):
                    continue
                tx, tz = self.tile_of(gx, gz)
                c00, c10 = (tx, tz), (tx + 1, tz)
                c01, c11 = (tx, tz + 1), (tx + 1, tz + 1)
                if self.is_sea(gx + 1, gz):
                    edges.add(tuple(sorted((c10, c11))))
                if self.is_sea(gx - 1, gz):
                    edges.add(tuple(sorted((c00, c01))))
                if self.is_sea(gx, gz - 1):
                    edges.add(tuple(sorted((c00, c10))))
                if self.is_sea(gx, gz + 1):
                    edges.add(tuple(sorted((c01, c11))))
        return list(edges)

    def contours(self) -> list[tuple[list[tuple[float, float]], bool]]:
        """把 tile 边界连成有序折线（世界坐标）。返回 [(点列, 是否闭合)]。

        边界是 1-tile 的直角阶梯；这里只负责**排序成连续折线**，
        平滑交给 `smoothed_contours()`。
        """
        if not self.ok:
            return []
        edges = self._boundary_edges()
        adj: dict[tuple[int, int], set[tuple[int, int]]] = {}
        for a, b in edges:
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)
        used: set[frozenset] = set()
        loops: list[tuple[list[tuple[float, float]], bool]] = []

        for a, b in edges:
            e = frozenset((a, b))
            if e in used:
                continue
            used.add(e)
            path = [a, b]
            cur = b
            closed = False
            while True:
                if cur == path[0] and len(path) > 2:
                    closed = True
                    break
                nxts = [n for n in adj.get(cur, ())
                        if frozenset((cur, n)) not in used]
                if not nxts:
                    if len(path) > 2 and path[0] in adj.get(cur, ()):
                        closed = True
                    break
                if len(nxts) > 1 and len(path) >= 2:
                    px, pz = path[-2]
                    dx, dz = cur[0] - px, cur[1] - pz

                    def _straight(n, cx=cur, dx=dx, dz=dz):
                        vx, vz = n[0] - cx[0], n[1] - cx[1]
                        return -(vx * dx + vz * dz)

                    nxts.sort(key=_straight)
                nxt = nxts[0]
                used.add(frozenset((cur, nxt)))
                path.append(nxt)
                cur = nxt

            pts = [self._corner_world(c) for c in path]
            if closed and pts[0] != pts[-1]:
                pts.append(pts[0])
            if len(pts) >= 2:
                loops.append((pts, closed))
        return loops

    @staticmethod
    def _chaikin(pts: list[tuple[float, float]], iterations: int,
                 closed: bool) -> list[tuple[float, float]]:
        for _ in range(max(0, iterations)):
            if len(pts) < 3:
                break
            out: list[tuple[float, float]] = []
            if closed:
                n = len(pts)
                for i in range(n):
                    p, q = pts[i], pts[(i + 1) % n]
                    out.append((0.75 * p[0] + 0.25 * q[0],
                                0.75 * p[1] + 0.25 * q[1]))
                    out.append((0.25 * p[0] + 0.75 * q[0],
                                0.25 * p[1] + 0.75 * q[1]))
            else:
                out.append(pts[0])
                for i in range(len(pts) - 1):
                    p, q = pts[i], pts[i + 1]
                    out.append((0.75 * p[0] + 0.25 * q[0],
                                0.75 * p[1] + 0.25 * q[1]))
                    out.append((0.25 * p[0] + 0.75 * q[0],
                                0.25 * p[1] + 0.75 * q[1]))
                out.append(pts[-1])
            pts = out
        return pts

    def smoothed_contours(self, iterations: int = 2) -> list[list[tuple[float, float]]]:
        """直角阶梯 → 圆角折线。迭代 2 次约等于 1/4 tile 倒角。"""
        out: list[list[tuple[float, float]]] = []
        for pts, closed in self.contours():
            if closed and pts and pts[0] == pts[-1]:
                pts = pts[:-1]
            sm = self._chaikin(pts, iterations, closed)
            if closed and sm and sm[0] != sm[-1]:
                sm.append(sm[0])
            if len(sm) >= 2:
                out.append(sm)
        return out

    def stats(self) -> dict:
        land = sea = unknown = 0
        for ch in self.mask:
            if ch == "0":
                land += 1
            elif ch == "1":
                sea += 1
            else:
                unknown += 1
        return {"land": land, "sea": sea, "unknown": unknown,
                "gw": self.gw, "gh": self.gh}

    def nearest_sea(self, px: float, pz: float) -> tuple[float, float, float] | None:
        """最近的已知海 cell 中心（世界坐标）和距离（世界单位）。"""
        best = None
        best_d2 = None
        for gz in range(self.gh):
            for gx in range(self.gw):
                if not self.is_sea(gx, gz):
                    continue
                tx, tz = self.tile_of(gx, gz)
                wx = (tx + 0.5 - self.w / 2.0) * TILE_SIZE
                wz = (tz + 0.5 - self.h / 2.0) * TILE_SIZE
                d2 = (wx - px) ** 2 + (wz - pz) ** 2
                if best_d2 is None or d2 < best_d2:
                    best_d2 = d2
                    best = (wx, wz, math.sqrt(d2))
        return best
