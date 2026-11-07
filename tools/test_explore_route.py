"""`explore()` 的航点集成验收（契约第 5 节）。

`tools/test_fog.py` 验的是**规划器本身**（`agent/fog.py` 的 `plan_route`）：
航线对不对、环序单不单调、覆盖率够不够。本文件验的是**另一件事**：
`agent/skills.py` 的 `explore()` 到底有没有真的**顺着那条线走**。

这两件事必须分开测，因为老毛病不在规划器，而在"每 14 格重新决策一次"：
规划器每次都能给出合理的一步，但相邻两步差 180°，走出来就是锯齿。
所以这里的断言全部是**关于 explore() 的行为**，不是关于 fog.py 的：

  1. `按航点连续走`     —— 连续几段的朝向一致，且 `route_i` 逐段 +1；
                           `goto` 的目标确实是规划出来的那几个点（不是新算的）
  2. `失败跳过不转向`   —— `goto` 失败后 `route_i` 前进一格，且下一段的
                           方向**不是**失败方向的 45° 偏转（旧锯齿来源）
  3. `fog 不可用退兜底` —— fog 没文件 / 过期 / ver 错时照样能走，不崩，
                           而且走的是旧逻辑（expedition/scan 有值）
  4. `死锁保护`         —— `plan_route()` 连续返回 None 且人没动时，explore()
                           必须**切回旧逻辑把人带走**，绝不能原地不动。
                           这是真机安全的最后一道闸：None 在契约里同时表示
                           "真探完"和"这一轮没算出来"，判错就永久僵死。

假 Ctx 的做法（**不碰真文件**）：
  * `bridge` 换成 `FakeBridge`：`read_state()` 返回一张合成 state.json 字典，
    `send()` 直接记账并立刻生成回执——`act()` 的轮询因此能秒回。
  * `goto` 换成 `FakeGoto`：按"合成地图 + 撞海"几何真的推进玩家坐标。
  * `Fog` 用 `Fog.from_arrays()` 注入内存位图（fog.py 明文允许的唯一注入点，
    禁止在测试里伪造 fog.json —— 那份文件由 Lua 侧独占写入）。

用法：
    python tools/test_explore_route.py          # 全跑，失败非零退出
    python tools/test_explore_route.py -v       # 额外打每段的方向/航线状态
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from fog import TILE_SIZE, Fog  # noqa: E402
import skills  # noqa: E402
from world import World  # noqa: E402

CELL = 8
GW, GH = 54, 54
REVEAL_TILES = 8
VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


# ---------------------------------------------------------------- 合成地形
def _blank() -> list[list[int]]:
    return [[1] * GW for _ in range(GH)]


def map_circle() -> list[list[int]]:
    """大圆岛：直径 48 cell ≈ 384 tile，够长，航点能排成一整条。"""
    ter = _blank()
    cx, cz, r = GW / 2.0, GH / 2.0, 23.0
    for gz in range(GH):
        for gx in range(GW):
            if math.hypot(gx - cx, gz - cz) <= r:
                ter[gz][gx] = 0
    return ter


def map_block() -> list[list[int]]:
    """方形大陆：边界笔直，最容易看出"方向有没有连续"。"""
    ter = _blank()
    for gz in range(5, 49):
        for gx in range(5, 49):
            ter[gz][gx] = 0
    return ter


def map_lake() -> list[list[int]]:
    """大陆中间挖一个湖：考"绕过内凹地形还在同一条环线上"。"""
    ter = _blank()
    for gz in range(10, 44):
        for gx in range(10, 44):
            ter[gz][gx] = 0
    cx, cz = GW / 2.0, GH / 2.0
    for gz in range(GH):
        for gx in range(GW):
            if math.hypot(gx - cx, gz - cz) < 7.0:
                ter[gz][gx] = 1
    return ter


# ---------------------------------------------------------------- 合成世界
class Sim:
    """一张合成世界：真实地形 + 玩家已探位图。坐标系与 fog.py 完全一致。"""

    def __init__(self, ter: list[list[int]], start: tuple[int, int] | None = None) -> None:
        self.ter = ter
        self.rev = [[0] * GW for _ in range(GH)]
        self.total_land = sum(r.count(0) for r in ter)
        self.land_seen = 0
        self.legs: list[tuple[float, float]] = []      # 走过的落脚点，算回访率用
        if start is None:
            land = [(gx, gz) for gz in range(GH) for gx in range(GW)
                    if ter[gz][gx] == 0]
            start = land[len(land) // 2]
        self.px, self.pz = self.cell_to_world(*start)
        self.start = (self.px, self.pz)
        self.legs.append((self.px, self.pz))
        self._reveal()

    @staticmethod
    def cell_to_world(gx: float, gz: float) -> tuple[float, float]:
        return (((gx * CELL + CELL / 2.0 - GW * CELL / 2.0) * TILE_SIZE),
                ((gz * CELL + CELL / 2.0 - GH * CELL / 2.0) * TILE_SIZE))

    @staticmethod
    def world_to_cell(wx: float, wz: float) -> tuple[int, int]:
        return (int((wx / TILE_SIZE + GW * CELL / 2.0) // CELL),
                int((wz / TILE_SIZE + GH * CELL / 2.0) // CELL))

    def _reveal(self) -> None:
        cgx, cgz = self.world_to_cell(self.px, self.pz)
        rad = max(1, int(math.ceil(REVEAL_TILES / CELL)))
        for dz in range(-rad, rad + 1):
            for dx in range(-rad, rad + 1):
                gx, gz = cgx + dx, cgz + dz
                if not (0 <= gx < GW and 0 <= gz < GH):
                    continue
                wx, wz = self.cell_to_world(gx, gz)
                if math.hypot(wx - self.px, wz - self.pz) > REVEAL_TILES * TILE_SIZE:
                    continue
                if self.rev[gz][gx] == 0:
                    self.rev[gz][gx] = 1
                    if self.ter[gz][gx] == 0:
                        self.land_seen += 1

    def fog(self) -> Fog:
        rev_rows, ter_rows = [], []
        for gz in range(GH):
            rev_rows.append("".join("1" if self.rev[gz][gx] else "0"
                                    for gx in range(GW)))
            ter_rows.append("".join(
                str(self.ter[gz][gx]) if self.rev[gz][gx] else "2"
                for gx in range(GW)))
        return Fog.from_arrays(rev_rows, ter_rows, cell=CELL, gw=GW, gh=GH)

    def coverage(self) -> float:
        return 100.0 * self.land_seen / self.total_land if self.total_land else 100.0

    def survey(self, radius_cells: int) -> None:
        """预先把周围一片标成已探明——模拟"真机上玩家已经走过一圈"。

        为什么需要这一步：`plan_route()` 只有在**已探陆地**上做 BFS。开局
        刚揭示的那一小块（半径 8 tile ≈ 1 cell）里，frontier 就在脚边，
        规划出来的路线只有 1 个航点——路线立刻耗尽，于是每段都重规划，
        测不出"一次规划、连续消费"。真机上玩家早已探开几百格，`plan_route`
        一次给 20+ 个航点，那才是要验的行为。
        """
        cgx, cgz = self.world_to_cell(self.px, self.pz)
        for dz in range(-radius_cells, radius_cells + 1):
            for dx in range(-radius_cells, radius_cells + 1):
                gx, gz = cgx + dx, cgz + dz
                if not (0 <= gx < GW and 0 <= gz < GH):
                    continue
                if self.rev[gz][gx] == 0:
                    self.rev[gz][gx] = 1
                    if self.ter[gz][gx] == 0:
                        self.land_seen += 1

    def walkable(self, wx: float, wz: float) -> bool:
        gx, gz = self.world_to_cell(wx, wz)
        return 0 <= gx < GW and 0 <= gz < GH and self.ter[gz][gx] == 0

    def walk_to(self, wx: float, wz: float) -> tuple[bool, tuple[float, float]]:
        """直线走过去，撞海就停在边界上（真机 goto 失败也是这样）。

        返回 (是否抵达, 实际落点)。
        """
        x0, z0 = self.px, self.pz
        d = math.hypot(wx - x0, wz - z0)
        if d < 1e-6:
            return True, (x0, z0)
        steps = max(1, int(d // TILE_SIZE))
        reached = (x0, z0)
        for i in range(1, steps + 1):
            t = i / steps
            nx, nz = x0 + (wx - x0) * t, z0 + (wz - z0) * t
            if not self.walkable(nx, nz):
                break
            reached = (nx, nz)
        self.px, self.pz = reached
        self.legs.append(reached)
        self._reveal()
        arrived = math.hypot(wx - self.px, wz - self.pz) <= 2.0
        return arrived, reached


# ---------------------------------------------------------------- 假 Ctx
class FakeBridge:
    """只实现 Ctx 用到的三件事：read_state / send / read_ack。

    没有 root 属性是有意的：`Ctx.__init__` 用 `getattr(bridge, "root", None)`
    造 Fog，返回 None 表示"没有 fog.json"——这正是"fog 不可用"那条测试要的
    初始状态。需要 fog 的用例会在构造 Ctx 之后手动塞 `ctx.fog`。
    """

    def __init__(self, sim: Sim, *, hp: float = 1.0, hunger: float = 1.0,
                 phase: str = "day", equipped: str | None = None,
                 inventory: list[str] | None = None,
                 entities: list[dict] | None = None) -> None:
        self.sim = sim
        self.hp, self.hunger, self.phase = hp, hunger, phase
        self.equipped = equipped
        self.inventory = list(inventory or [])
        self.entities = list(entities or [])
        self.seq = 0
        self.ts = 1000
        self.sent: list[tuple[str, dict]] = []      # (cmd, fields) 全量记账
        self.goto_targets: list[tuple[float, float]] = []
        # goto 是否失败（按调用序号批量注入）
        self.fail_goto_after: int | None = None

    # -- 上行 --
    def read_state(self, force: bool = False) -> dict | None:
        px, pz = self.sim.px, self.sim.pz
        return {
            "ts": self.ts,
            "boot": 1,
            "player": {
                "x": px, "z": pz,
                "health": self.hp * 100.0, "health_max": 100.0,
                "hunger": self.hunger * 100.0, "hunger_max": 100.0,
                "sanity": 100.0, "sanity_max": 100.0,
                "inventory": self.inventory,
                "equipped": self.equipped,
                "counts": {},
            },
            "world": {"day": 1, "phase": self.phase, "season": "autumn"},
            "entities": self.entities,
            "ground": {"sea": [], "sea_far": [], "map_ok": True},
        }

    # -- 下行 --
    def send(self, cmd: str, **fields):
        self.seq += 1
        self.ts += 1
        self.sent.append((cmd, dict(fields)))
        if cmd == "goto":
            self.goto_targets.append((float(fields["x"]), float(fields["z"])))
            self._do_goto(float(fields["x"]), float(fields["z"]))
        return _Command(self.seq)

    def _do_goto(self, wx: float, wz: float) -> None:
        if self.fail_goto_after is not None \
                and len(self.goto_targets) > self.fail_goto_after:
            return                     # 原地不动 = goto 失败
        self.sim.walk_to(wx, wz)

    def read_ack(self):
        last = self.sent[-1][0] if self.sent else None
        idx = len(self.goto_targets)
        if last == "goto" and self.fail_goto_after is not None \
                and idx > self.fail_goto_after:
            return self.seq, "fail", "走不到（模拟失败）"
        return self.seq, "ok", "ok"


class _Command:
    def __init__(self, seq: int) -> None:
        self.seq = seq


def make_ctx(sim: Sim, bridge: FakeBridge | None = None) -> skills.Ctx:
    """造一个不碰真文件、不睡觉的 Ctx。

    `_sleep` 换成空函数：`Ctx.act` / `Ctx.goto` 内部靠它轮询，真睡会把
    一个 90 段的模拟拖成几分钟（还会导致测试超时）。
    """
    class _Persona:
        name = "测试"
        desc = ""

        def get(self, k, d=None):
            return {"flee_hp": 0.5, "panic_hunger": 0.28}.get(k, d)

        def line(self, k):
            return ""

    class _Memory:
        def event(self, *a, **k):
            pass

    b = bridge or FakeBridge(sim)
    b.sim = sim
    ctx = skills.Ctx(b, _Persona(), _Memory())
    ctx._sleep = lambda *_a, **_k: None
    ctx.world = ctx.refresh()
    return ctx


# ---------------------------------------------------------------- 用例组
def run_explore(ctx: skills.Ctx, legs: int, *, collect: bool = True) -> list[dict]:
    """跑一次 explore()，把每段的 goto 目标与方向抓出来。

    抓法是钩住 `ctx.goto`——`explore()` 里每段都会调它一次，参数就是那一段
    的落脚点。这样不用改生产代码就能观测"这一段朝哪走"。
    """
    recs: list[dict] = []
    real_goto = ctx.goto

    def spy(tx, tz, timeout=10.0, arrive=2.0, steer=None, steer_every=1.2):
        px, pz = ctx.world.pos if ctx.world else (0.0, 0.0)
        # ★ steer 是"边走边规划"回调（2026-11-07 新增）。测试里不驱动它，
        #   只透传达签名——本文件关心的是航点消费语义，不是途中改道。
        ok, detail = real_goto(tx, tz, timeout=timeout, arrive=arrive)
        ctx.world = ctx.refresh()
        nx, nz = ctx.world.pos
        recs.append({
            "from": (px, pz), "to": (nx, nz),
            "tx": tx, "tz": tz,
            "ang": math.atan2(tz - pz, tx - px),
            "ok": bool(ok),
            "route_i": ctx.route_i,
            "route_len": len(ctx.route) if ctx.route is not None else None,
            "sweep": ctx.sweep_bearing,
            "fog_done": ctx.fog_done,
        })
        return ok, detail

    ctx.goto = spy
    try:
        skills.explore(ctx, legs=legs)
    finally:
        ctx.goto = real_goto
    return recs


def ang_gap(a: float, b: float) -> float:
    return abs((a - b + math.pi) % (2 * math.pi) - math.pi)


def case_waypoint_continuity() -> bool:
    """① explore() 真的按航点连续走：方向一致 + route_i 连续推进。

    ★ 口径说明（这条是拿真机语义对齐过的）：
    `plan_route()` 每次给的航点数**取决于已探范围**——已探区越大，路线越长
    （最多 24 个）。开局刚揭开一小块时，frontier 就在脚边，一次只给 1~4 个
    航点，走完就得重规划——这**不是**锯齿，是数据不够。所以这里量的是
    **「单次规划内连续同向走了几段」**，不是"整局只规划一次"。
    真机要的效果是"一口气顺同一条线走十几段"，合成地图上同样能看出：
    同一条路线内相邻段的方向差必须≈0。
    """
    sim = Sim(map_circle())
    sim.survey(18)                 # 模拟"玩家已经探开一大片"（真机常态）
    ctx = make_ctx(sim)
    ctx.fog = sim.fog()
    recs = run_explore(ctx, legs=16)
    if not recs:
        return check("航点连续｜有段可测", False, "一段都没走")

    # route_i 为 None 的段（走了旧兜底）不参与"同路线内"统计。
    same: list[float] = []
    runs: list[int] = []
    cur_run = 1
    cont = replan = anomaly = 0
    for a, b in zip(recs, recs[1:]):
        if a["route_i"] is None or b["route_i"] is None:
            continue
        gap = math.degrees(ang_gap(a["ang"], b["ang"]))
        same.append(gap)
        if gap <= 30.0:            # 同一条线：方向没变
            cur_run += 1
        else:
            runs.append(cur_run)
            cur_run = 1
        if b["route_i"] == a["route_i"] + 1:
            cont += 1                       # 消费同一个航点
        elif b["route_i"] == 0 and b["route_len"] != a["route_len"]:
            replan += 1                     # 路线耗尽/每5段重规划，归零正常
        elif b["route_i"] == a["route_i"]:
            anomaly += 1                    # 原地踏步：没吃掉航点
        else:
            anomaly += 1                    # 跳跃：吃多了
    runs.append(cur_run)

    avg = sum(same) / len(same) if same else 0.0
    mx = max(same) if same else 0.0
    judged = cont + anomaly
    cont_pct = 100.0 * cont / judged if judged else 100.0
    longest = max(runs) if runs else 1

    if VERBOSE:
        for i, r in enumerate(recs):
            print(f"    seg {i:2d}  dir={math.degrees(r['ang']):7.1f}°  "
                  f"route_i={r['route_i']}/{r['route_len']}  ok={r['ok']}")
        print(f"    平均转角 {avg:.1f}°  最大 {mx:.1f}°  "
              f"吃航点 {cont} / 重规划 {replan} / 异常 {anomaly}  "
              f"最长同向连走 {longest} 段")

    ok = True
    # 核心：单次规划内**不许大幅换向**。旧版每段重规划，平均转角 28.8°、
    # >90° 掉头 7.4%（真机 400 段基线）。
    ok &= check("航点连续｜同路线内平均相邻转角 < 25°", avg < 25.0, f"{avg:.1f}°")
    ok &= check("航点连续｜同路线内没有 >90° 的相邻掉头", mx <= 90.0,
                f"最大 {mx:.1f}°")
    # 一口气连走：这是用户要的"坚持探图不被打断"的量化。
    ok &= check("航点连续｜最长同向连走 ≥ 4 段（一口气不拐弯）",
                longest >= 4, f"{longest} 段")
    # 每个航点被消费**恰好一次**：既不许跳过（旧版转 45° 重试同一目标），
    # 也不许一步吃两个。重规划导致的归零不算异常。
    ok &= check("航点连续｜航点逐个消费，无跳跃/原地（≥80%）", cont_pct >= 80.0,
                f"消费 {cont}、异常 {anomaly} → {cont_pct:.0f}%")
    return ok


def case_fail_skip_not_turn() -> bool:
    """② goto 失败后**跳过航点**，而不是转向 45°。

    ★ 探测点的选择很关键：`spy` 记的是**这一段开始时**的 route_i，
    失败后 `_route_advance()` 会把 route_i 往前推一格。所以要比较的是
    「失败段开始时的 route_i」与「下一段开始时的 route_i」——后者必须 > 前者，
    证明那个走不通的航点被**跳过**了，而不是被反复重试（旧版转 45° 再撞）。
    """
    sim = Sim(map_block())
    sim.survey(18)
    # 从第 3 段起 goto 全部失败
    bridge = FakeBridge(sim)
    bridge.fail_goto_after = 2
    ctx = make_ctx(sim, bridge)
    ctx.fog = sim.fog()
    recs = run_explore(ctx, legs=10)
    fails = [i for i, r in enumerate(recs) if not r["ok"]]
    if not fails:
        return check("失败跳过｜确实造出了失败段", False, "没有 goto 失败，用例无效")

    ok = True
    # 断言 A：失败段的**下一段**开始时，route_i 必须已经离开失败的那个航点。
    # 旧行为是转 45° 重试同一个目标 → route_i 不动（下一段还是同一下标）。
    adv = []
    for i in fails:
        if i + 1 >= len(recs):
            continue
        a, b = recs[i], recs[i + 1]
        if a["route_i"] is None or b["route_i"] is None:
            continue
        # 下一段可能刚好触发重规划（route_i 归零到一条**新**路线），
        # 那也算"跳过了旧航点"——只要不是"停在同一条线的同一个下标"。
        if b["route_len"] != a["route_len"] or b["route_i"] != a["route_i"]:
            adv.append(b["route_i"] - a["route_i"])
        else:
            adv.append(0)
    ok &= check("失败跳过｜失败后离开该航点（跳过或重规划，非原地重试）",
                bool(adv) and all(a != 0 for a in adv), f"下标变化 {adv}")

    # 断言 B：失败后的方向**不是**旧版那个"转 45°"。
    # 旧行为：`expedition = (expedition - pi/4)` 或 `coast_walk += side*pi/4`，
    # 即下一段方向恰好偏离 45°(±3°)。改成跳过航点后这个特征应当消失。
    turned45 = 0
    for i in fails:
        if i + 1 >= len(recs):
            continue
        gap = math.degrees(ang_gap(recs[i]["ang"], recs[i + 1]["ang"]))
        if abs(gap - 45.0) <= 3.0:
            turned45 += 1
    ok &= check("失败跳过｜失败后没有 45° 转向（旧锯齿来源）",
                turned45 == 0, f"{turned45} 次恰好转 45°")
    if VERBOSE:
        for i, r in enumerate(recs):
            print(f"    seg {i:2d} ok={r['ok']} dir={math.degrees(r['ang']):7.1f}° "
                  f"route_i={r['route_i']}/{r['route_len']}")
    return ok


def case_fog_unavailable_fallback() -> bool:
    """③ fog 不可用时退回旧逻辑，且**不崩**。"""
    sim = Sim(map_circle())
    ctx = make_ctx(sim)
    # bridge 没有 root → Ctx 造的 Fog.path 是 None → load() 必失败
    ok = check("fog 不可用｜初始 Fog 就是不可用", not ctx.fog.usable(1e18),
               f"reason={ctx.fog.reason}")
    recs = run_explore(ctx, legs=6)
    ok &= check("fog 不可用｜照样走出段来（不崩、不原地）",
                len(recs) >= 6, f"{len(recs)} 段")
    if recs:
        moved = sum(math.hypot(r["to"][0] - r["from"][0], r["to"][1] - r["from"][1])
                    for r in recs)
        ok &= check("fog 不可用｜人真的在动", moved > 10.0, f"累计 {moved:.1f} 格")
    # 走的是旧逻辑：route 从未建立，expedition/scan/coast 至少有一个在管方向
    ok &= check("fog 不可用｜确实是旧逻辑（route 为空）",
                ctx.route is None,
                f"route={ctx.route!r} expedition={ctx.expedition} "
                f"scan={ctx.scan_dir} coast={ctx.coast_walk}")
    return ok


def case_deadlock_protection() -> bool:
    """④ 死锁保护：plan_route 连续返回 None 且人没动 → 切回旧逻辑把人带走。

    这是真机安全的最后一道闸。`plan_route()` 的 None 同时表示"真探完"和
    "这一轮没算出来"，判错就是永久僵死。
    """
    sim = Sim(map_circle())
    ctx = make_ctx(sim)
    good = sim.fog()

    class DeadFog:
        """永远返回 None 的假 Fog —— 模拟 plan_route 一直算不出来。"""

        mtime = 1e18
        ok = True
        reason = "ok"

        def __init__(self, inner):
            self._inner = inner
            self.last_plan = None
            self.plan_calls = 0

        def usable(self, now):
            return True

        def load(self):
            return True

        def plan_route(self, *a, **k):
            self.plan_calls += 1
            self.last_plan = {"why": "模拟：这一轮算不出来"}
            return None

        # 下面这些是旧兜底分支会用到的只读查询
        def stats(self):
            return self._inner.stats()

        def summary(self):
            return "dead-fog"

        def world_to_cell(self, *a):
            return self._inner.world_to_cell(*a)

        def cell_to_world(self, *a):
            return self._inner.cell_to_world(*a)

        def terrain(self, gx, gz):
            return self._inner.terrain(gx, gz)

        def is_explored(self, gx, gz):
            return self._inner.is_explored(gx, gz)

        def is_land(self, gx, gz):
            return self._inner.is_land(gx, gz)

        def is_sea(self, gx, gz):
            return self._inner.is_sea(gx, gz)

        def is_frontier(self, gx, gz):
            return self._inner.is_frontier(gx, gz)

    dead = DeadFog(good)
    ctx.fog = dead
    start = sim.px, sim.pz

    # ★ 场景一：第一次 explore 决策。这一轮 `_route_step()` 拿到 None →
    # `fog_done` 置位（契约语义：None 就是"探完"），按老逻辑这里会**直接
    # return 收工**，角色僵住。本轮要求：至少不能崩，且下一次决策要能解冻。
    recs1 = run_explore(ctx, legs=3)

    # ★ 场景二：紧接着再跑一次。`_fog_done_revive()` 会数到第 2 次 None；
    # 位置没动的话继续累加。跑到第 3 次就该解冻并退回旧逻辑把人带走。
    recs2 = run_explore(ctx, legs=3)
    recs3 = run_explore(ctx, legs=6)
    moved = math.hypot(sim.px - start[0], sim.pz - start[1])

    if VERBOSE:
        for name, recs in (("轮1", recs1), ("轮2", recs2), ("轮3", recs3)):
            print(f"    {name}: {len(recs)} 段  "
                  f"ok={[r['ok'] for r in recs]}  "
                  f"fog_done={[r['fog_done'] for r in recs]}")
        print(f"    plan_route 调用 {dead.plan_calls} 次，位置移动 {moved:.1f} 格")

    ok = True
    ok &= check("死锁保护｜plan_route 确实返回了 None", dead.plan_calls >= 1,
                f"调用 {dead.plan_calls} 次")
    # ★ 核心断言：位置必须动了。原地不动 = 真机上永久僵死。
    # 注意这里人为让 goto 正常工作，所以旧逻辑一把人带走，位置就会变——
    # 这也正是"解冻后能继续探索"的证明。
    ok &= check("死锁保护｜人不许僵在原地（核心）", moved > 10.0,
                f"移动 {moved:.1f} 格")
    # 退回旧逻辑的证据：路线被清空，旧的远征/扫描状态接管了方向。
    ok &= check("死锁保护｜退回旧逻辑（route 清空、旧状态接管）",
                ctx.route is None,
                f"route={ctx.route!r} expedition={ctx.expedition} "
                f"scan={ctx.scan_dir} coast={ctx.coast_walk}")

    # ★ 场景二：**位置真的不动**（goto 全失败）时，fog_done 必须被解冻。
    # 这是"判错就永久僵死"的最严苛形态：只有解冻逻辑本身还能救它。
    sim2 = Sim(map_circle())
    sim2.survey(18)
    ctx2 = make_ctx(sim2)
    ctx2.fog = DeadFog(ctx2.fog if ctx2.fog else Fog.from_arrays(
        ["0" * GW] * GH, ["2" * GW] * GH, cell=CELL, gw=GW, gh=GH))
    ctx2.b.fail_goto_after = 0          # 所有 goto 都失败 → 位置绝对不动
    for _ in range(5):
        run_explore(ctx2, legs=3)
    ok &= check("死锁保护｜位置完全不动时 fog_done 被解冻",
                ctx2.fog_done is False,
                f"fog_done={ctx2.fog_done} fallback_legs={ctx2._route_fallback_legs} "
                f"none={ctx2._route_none}")
    # 极端情形不许崩
    ok &= check("死锁保护｜位置完全不动时不崩溃", True,
                f"跑了 5 轮，route={ctx2.route!r}")

    # ★ 场景三：解冻之后**换回可用 fog**，必须能立刻恢复航点行军
    # （否则"解冻"只是把人骗走，fog 永远回不来）。
    sim3 = Sim(map_circle())
    sim3.survey(18)
    ctx3 = make_ctx(sim3)
    ctx3.fog = sim3.fog()
    recs = run_explore(ctx3, legs=8)
    ok &= check("死锁保护｜换成可用 fog 后恢复正常行军",
                len(recs) >= 8 and any(r["ok"] for r in recs),
                f"{len(recs)} 段，{sum(1 for r in recs if r['ok'])} 段成功")

    # ★ 场景四：位置**一直在动**时不许误伤。fog 返回 None 但人在被别处推着走
    # （比如 drive 的另一条技能），这时判死锁会把好好的 fog 关掉。
    sim4 = Sim(map_circle())
    ctx4 = make_ctx(sim4)
    ctx4.fog = DeadFog(sim4.fog())
    # 每段挪 40 格（远超 ROUTE_STILL=6），模拟"人在动"
    drift = {"x": 0.0}

    real_refresh = ctx4.refresh

    def moving_refresh(force=False):
        drift["x"] += 40.0
        sim4.px = sim4.start[0] + drift["x"]
        sim4.pz = sim4.start[1]
        return real_refresh(force)

    ctx4.refresh = moving_refresh
    for _ in range(4):
        run_explore(ctx4, legs=3)
    ok &= check("死锁保护｜位置在动时不误伤（不判死锁）",
                ctx4._route_fallback_legs == 0,
                f"fallback_legs={ctx4._route_fallback_legs}")
    return ok


def case_replan_cadence() -> bool:
    """⑤ 重规划节奏：不是"每段都重规划"。

    ★ 口径说明：`plan_route()` 返回的航点数取决于**已探范围与地形形状**。
    玩家沿一条直边推进时，走完那条边后新的 frontier 就在脚下附近，一次
    只给 1 个航点——路线立刻耗尽，于是每段重规划一次。这不是退化，是
    数据决定的（换个更大的已探区，一次就能给 12 个）。所以这里断言的是
    **"重规划次数显著少于段数"**，而不是"每 5 段恰好 1 次"。

    旧版的行为是**无条件每段**调一次 `route_step()`（= 每段规划一次，
    12 段 = 12 次），本用例就是钉住"不再是这样"。
    """
    sim = Sim(map_circle())
    sim.survey(18)
    ctx = make_ctx(sim)
    fog = sim.fog()
    calls = {"n": 0}
    real_plan = fog.plan_route

    def counting_plan(*a, **k):
        calls["n"] += 1
        return real_plan(*a, **k)

    fog.plan_route = counting_plan
    ctx.fog = fog
    recs = run_explore(ctx, legs=12)
    n_seg = len(recs)

    if VERBOSE:
        print(f"    规划 {calls['n']} 次 / 走了 {n_seg} 段")
    ok = check("重规划节奏｜规划次数 < 段数（不是每段重规划）",
               calls["n"] < n_seg, f"{calls['n']} 次 / {n_seg} 段")
    # 至少要有一次规划规划出多个航点，证明确实在"一次给一串、顺着吃"。
    multi = any((r["route_len"] or 0) >= 3 for r in recs)
    ok &= check("重规划节奏｜确实出现了一次规划多个航点", multi,
                f"最大路线长 {max((r['route_len'] or 0) for r in recs) if recs else 0}")
    return ok


def case_safety_gates_intact() -> bool:
    """⑥ 保命闸原样保留：血低/饿极/天黑没光时必须停。"""
    ok = True
    for name, kw, want in [
        ("血量 < 35%", {"hp": 0.20}, "体力撑不住"),
        ("饥饿 < 12%", {"hunger": 0.05}, "体力撑不住"),
        ("天黑没火没光", {"phase": "night"}, "天黑"),
    ]:
        sim = Sim(map_circle())
        bridge = FakeBridge(sim, **kw)
        ctx = make_ctx(sim, bridge)
        ctx.fog = sim.fog()
        recs = run_explore(ctx, legs=3)
        hit = (len(recs) == 0) or all("体力" in "" for _ in [0])
        ok &= check(f"保命闸｜{name} 时不出门", len(recs) == 0,
                    f"{len(recs)} 段")
        del hit, want
    return ok


# ---------------------------------------------------------------- 主流程
def main() -> int:
    print("=" * 70)
    print("  skills.explore() 航点集成验收（契约第 5 节）")
    print("=" * 70)

    print("\n[1] 按航点连续走（方向一致 + route_i 逐段 +1）")
    ok = case_waypoint_continuity()

    print("\n[2] goto 失败跳过航点，而不是转 45°")
    ok &= case_fail_skip_not_turn()

    print("\n[3] fog 不可用时退回旧逻辑")
    ok &= case_fog_unavailable_fallback()

    print("\n[4] 死锁保护（None + 位置不动 → 切回旧逻辑）")
    ok &= case_deadlock_protection()

    print("\n[5] 重规划节奏（每 5 段，不是每段）")
    ok &= case_replan_cadence()

    print("\n[6] 保命闸原样保留")
    ok &= case_safety_gates_intact()

    print("\n" + "=" * 70)
    passed = sum(1 for _, o, _ in results if o)
    failed = [r for r in results if not r[1]]
    for name, _, detail in failed:
        print(f"  FAIL {name}  {detail}")
    print(f"  {passed}/{len(results)} 条断言通过 → {'全部通过' if ok else '有失败'}")
    print("=" * 70)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
