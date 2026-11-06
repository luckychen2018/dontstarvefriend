"""世界地图记忆：哪片区域有什么资源、哪些已经采空。

饥荒的资源不是无限的：一丛草采 3 次就秃，一棵树砍了就没了，一块石头
挖了就空了。没有地图记忆的 AI 只会"走到哪采到哪"，采完一片就不知道
下一片在哪——"缺石头却满地图瞎转"的根子就在这里。

这里不画像素级地图，只记三样东西：
  1. 资源索引  product -> 一堆坐标（探索时顺手记，缺料时查最近的点）
  2. 耗尽标记  采空/挖空的资源点记下来，下次 find 跳过它
  3. 海岸方向  撞墙（goto 失败）的方向 ≈ 海，用于沿海岸线绕图

坐标量化到整数格：一是省内存（同一丛草每 0.4 秒被采样一次，浮点会记
几百遍），二是采空标记能精确命中（浮点比对永远不相等）。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path


def _cell(x: float, z: float) -> tuple[int, int]:
    return (int(round(x)), int(round(z)))


# 探索区块边长（世界格）。"这块探没探过"的最小粒度：8×8 格一个区块，
# 地图 300×300 格也就 37×37≈1400 个区块，set 存得下、查询是 O(1)。
BLOCK = 8

# 视野揭示半径（世界格）：玩家周围这个范围内的地图都算"看过了"。
# 取值与 mod 的实体采样半径 RADIUS=20 一致——mod 每 0.4 秒采样玩家周围
# 20 格内的实体，说明 20 格内的东西我们都"看得见"，20 格之外才是
# "没视野的未知区"。这是"有没有视野"的准确模型。
REVEAL = 20


def _block(x: float, z: float) -> tuple[int, int]:
    return (int(x) // BLOCK, int(z) // BLOCK)


class WorldMap:
    """跨采样累积的资源记忆。存活期内一直增长，不随快照清空。"""

    def __init__(self) -> None:
        # product（产物名，如 cutgrass/twigs/log/rocks/flint）-> 资源点格坐标
        self.resources: dict[str, set[tuple[int, int]]] = {}
        # 已采空的资源点格坐标。find 时跳过。
        self.depleted: set[tuple[int, int]] = set()
        # 已经到过的位置（格坐标），用于判断"这片探过没"。
        self.visited: set[tuple[int, int]] = set()
        # 已经到过的探索区块（8×8 格一个），"往没探过的地方走"的全局依据。
        # visited 是路径上的点（稀疏的线），用它判"哪里没探过"会误判——
        # 路径两侧其实看过了、但 visited 里没有。区块把"到过"放大成"覆盖"。
        self.explored: set[tuple[int, int]] = set()
        # 撞墙（海）的方向（弧度）+ 记录时刻，沿海岸线走用。
        # 带时效：角色离开海岸后这些记忆要自动失效，否则会在内陆
        # 也被"这里靠海"的记忆拖着走。存 (角度, monotonic 时间)。
        self.coast: list[tuple[float, float]] = []
        # ★ 这份记忆属于哪个世界（state.json 的 boot）。
        #   换世界 = 坐标全部作废（用户 2026-11-06：「换世界就得清理上下文」）。
        #   地图种子不同，上个世界的岸在这个世界可能是内陆湖，照着走
        #   就是把角色往错的地方拽。
        self.boot: int | None = None

    # ------------------------------------------------------------ 记录

    def observe(self, w) -> None:
        """把当前视野里能产出原料的实体记进索引。只记有坐标、有产物的。

        调用方（Ctx.refresh）每 0.4 秒就调一次，所以这里必须廉价：
        set 天然去重，重复采样不会让索引膨胀。
        """
        try:
            px, pz = w.pos
        except Exception:  # noqa: BLE001
            return
        self.visited.add(_cell(px, pz))
        # 视野圆覆盖：玩家周围 REVEAL 格内的区块都算"看过了"，不只是脚下
        # 那一个。之前只标站立点所在的 8×8 区块，严重低估了"已揭示"——
        # 玩家走过的路径两侧其实都看到了，却没被标记，于是 freshness 把
        # "其实看过的地方"误判成"没去过"，探索方向就糊了。视野圆才是
        # "有没有视野"的正确记录。
        r = math.ceil(REVEAL / BLOCK)
        bx0, bz0 = _block(px, pz)
        for bx in range(bx0 - r, bx0 + r + 1):
            for bz in range(bz0 - r, bz0 + r + 1):
                cx = bx * BLOCK + BLOCK / 2.0
                cz = bz * BLOCK + BLOCK / 2.0
                if math.hypot(cx - px, cz - pz) <= REVEAL + BLOCK * 0.7:
                    self.explored.add((bx, bz))
        for e in w.entities:
            prod = e.get("product")
            if not prod:
                continue
            try:
                x = float(e.get("x") or 0.0)
                z = float(e.get("z") or 0.0)
            except (TypeError, ValueError):
                continue
            if x == 0.0 and z == 0.0:
                continue
            self.resources.setdefault(str(prod), set()).add(_cell(x, z))

    def mark_depleted(self, x: float, z: float) -> None:
        """采空一个资源点（采完数量没涨、或这个点消失了）。"""
        self.depleted.add(_cell(x, z))

    def record_coast(self, ang: float) -> None:
        """记一个撞墙方向 ≈ 海的方向。带时效，最多记 12 条。"""
        self.coast.append((ang, time.monotonic()))
        self._prune_coast()

    def _prune_coast(self) -> None:
        """丢掉 90 秒前、以及超出最近 12 条的撞墙记录。"""
        now = time.monotonic()
        self.coast = [(a, t) for a, t in self.coast if now - t < 90.0][-12:]

    def coast_avoid(self, ang: float) -> int:
        """候选方向 ang 里，有多少个"朝海"的撞墙方向。

        撞墙时记的是"从当前位置指向目标点"的方向 ≈ 朝海。候选方向跟它
        接近（< 0.9 rad ≈ 52°），说明还在朝海走，该扣分。
        """
        self._prune_coast()
        n = 0
        for a, _ in self.coast:
            diff = abs((ang - a + math.pi) % (2 * math.pi) - math.pi)
            if diff < 0.9:
                n += 1
        return n

    def coast_parallel(self, ang: float) -> int:
        """候选方向 ang 里，有多少个"与海岸垂直（沿海切线）"的方向。

        垂直方向 = 贴着海岸线推进，是真人开图的标准打法——先沿海绕一圈，
        摸清每片区域有什么，而不是一次次往海里钻。
        """
        self._prune_coast()
        n = 0
        for a, _ in self.coast:
            diff = abs((ang - a + math.pi) % (2 * math.pi) - math.pi)
            if math.pi / 2 - 0.5 < diff < math.pi / 2 + 0.5:
                n += 1
        return n

    def freshness(self, px: float, pz: float, ang: float) -> float:
        """该方向的"未探索度"：0 = 前方都已探明，1 = 前方是大片没视野的空白。

        采样点取在视野半径（REVEAL=20）之外——20 格内刚被 observe 标成
        explored，测不出"前方空白"。要看 24/40/56 格处是不是还没探过，
        那才是"没视野、该去的地方"。

        之前采样 0.5/1.0/1.5 倍 leg（约 7/14/21 格），几乎全落在视野圆内、
        都算"探过"，于是 freshness 处处为 0，选方向就退化成"离刚走过的点
        远一点"，而不是"往没视野的空白推"。这就是"不往没视野的地方走"的根。
        """
        fresh = 0
        for d in (24.0, 40.0, 56.0):
            x = px + math.cos(ang) * d
            z = pz + math.sin(ang) * d
            if _block(x, z) not in self.explored:
                fresh += 1
        return fresh / 3.0

    # ------------------------------------------------------------ 查询

    def find(self, product: str, pos: tuple[float, float],
             max_dist: float = 9999.0) -> tuple[float, float] | None:
        """离 pos 最近、还没被标记采空的 product 资源点。

        返回格坐标（误差 <1 格，goto 走得到）。没见过这种资源，或全采空了，
        返回 None——上层该去探索新区域，而不是原地放大半径死磕。
        """
        pts = self.resources.get(product)
        if not pts:
            return None
        best: tuple[float, float] | None = None
        best_d = max_dist
        for c in pts:
            if c in self.depleted:
                continue
            d = math.hypot(c[0] - pos[0], c[1] - pos[1])
            if d < best_d:
                best, best_d = (float(c[0]), float(c[1])), d
        return best

    def have_seen(self, product: str) -> bool:
        """见过这种资源没有（不管采没采空）。"""
        return product in self.resources

    def live_count(self, product: str) -> int:
        """还有多少个没采空的资源点。0 = 见过的都采空了，得探索。"""
        pts = self.resources.get(product)
        if not pts:
            return 0
        return sum(1 for c in pts if c not in self.depleted)

    def seen_count(self, product: str) -> int:
        return len(self.resources.get(product, set()))

    # ------------------------------------------------------------ 持久化

    def save(self, path) -> None:
        """把探图成果（已探区块 + 资源索引）落盘。

        内存态在热重启（改代码触发的内核重启）里会清零——不清的话，每改
        一次代码，角色就"忘了自己探过哪"，从头再扫一遍，这就是"原地打转"
        的一个来源。存的是跨重启仍有价值的：explored（探图覆盖）和
        resources（资源点），coast 是时效的、visited 是路径点，都不存。

        ★ 但**换世界必须清**（用户 2026-11-06 23:40：「换世界就得清理
        上下文了」）。这份记忆带一组世界坐标，而这些坐标只在**生成它的
        那个世界**里成立：新世界地图种子不同，上个世界的"岸"在这个世界
        可能是内陆湖，照着走就是把人往错的地方拽。
        所以存盘时记下 boot；load 时 boot 不一致就整份丢弃。
        """
        try:
            data = {
                "boot": self.boot,
                "explored": [[int(x), int(z)] for x, z in self.explored],
                "resources": {k: [[int(x), int(z)] for x, z in v]
                              for k, v in self.resources.items()},
            }
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001 - 存档失败不影响决策
            pass

    def load(self, path, boot: int | None = None) -> None:
        """读回探图成果。文件不存在、坏了、或**不是同一个世界**就空手回来。

        boot 是 mod 每次进世界生成的标识（`state.json` 的 boot 字段）。
        存档里的 boot 与当前 boot 不同 = 换了世界 → 坐标全部作废，
        一行都不恢复。boot 缺失（老存档）也按"不可信"处理，宁可从零探。
        """
        try:
            p = Path(path)
            if not p.exists():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            saved_boot = data.get("boot")
            if boot is not None and saved_boot != boot:
                return          # 换世界：旧坐标作废，绝不带过界
            if boot is not None:
                self.boot = boot
            self.explored |= {tuple(c) for c in data.get("explored") or []}
            for k, pts in (data.get("resources") or {}).items():
                self.resources.setdefault(k, set()).update(tuple(c) for c in pts)
        except Exception:  # noqa: BLE001
            return

    # ------------------------------------------------------------ 概览

    def summary(self) -> str:
        if not self.resources:
            return "还没见过任何资源。"
        parts = []
        for k in sorted(self.resources, key=lambda p: -self.live_count(p)):
            live = self.live_count(k)
            if live > 0:
                parts.append(f"{k}:{live}")
        return "已探明 " + " ".join(parts) if parts else "见过的资源都采空了。"
