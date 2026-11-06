"""三段形态：补货 → 找岸 → 沿海定距巡线。

用户 2026-11-05 23:20 的原话，也是这次重做要落地的东西：

> 「你先找到一个海岸线，然后跟海岸线保持一个一定的距离，比如五步，
>   就一直沿着五步距离朝一个方向走，一直走到底。它总归是一个拓扑形态，
>   走到底肯定能绕所有地图走一圈。」
> 「切换形态：出来先在家收集资源，收完整了进入探路模式，路上顺手把
>   资源补足上限（两组草、两组树枝、两组石头、一组碎石、一组金子），
>   剩下的就顺着海岸线一直走。而不是现在这样翻转来翻转去。」

所以这里是一个**显式的有限状态机**，而不是一堆互相抢方向的打分项：

    GATHER   在家附近把核心物资补到上限
      ↓ 达标（或超时，别卡死在开局）
    APPROACH 朝最近的海直线走，走到目标离岸距离
      ↓ 到位，此刻按当前朝向**定一次旋向**
    COAST    保持固定离岸距离、锁定旋向、每段只做小幅修正，一直走
      ↓ 累计走够一圈且回到起点
    SETTLED  探路完成，交回 drive 去做建家/找猪王

三条铁律（针对"翻转来翻转去"）：

1. **旋向一世只定一次**。顺时针就一直顺时针，绝不因为某次采样噪声翻到
   另一侧；翻一次就是把刚走过的路反着再走一遍。
2. **相邻两段方向变化限幅**。海岸再曲折也不许一段拐 90°/180°，
   只能一点一点顺着弯走。这同时消灭了"撞海后掉头"。
3. **COAST 期间 fog/frontier 路线完全不参与决策**。真机抓到过：fog 每次
   重规划都换一个前沿，59 段里把旋向翻了 14 次。迷雾位图留给自检报进度，
   不再拿来指挥脚往哪迈。

状态放在模块级单例里：drive.think 和 skills._heading 都要读它，而两者之间
只通过 World 通信，没有共享的 Ctx 引用。内核热重启会重建（回到 GATHER），
世界 boot 变了也会自动重置。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "logs" / "mode.json"


# ---------------------------------------------------------------- 参数

# 用户给的"上限"。一组 = 20（和 agent/strategy.py 的 ITEM_VALUE 对齐：
# 草/枝/石各两组 40，碎石/金子各一组 20）。改知识库时这里要同步。
# 金子开局往往一块都没有，所以只作顺手目标，不阻塞形态切换。
GATHER_GOALS = {
    "cutgrass": 40,     # 两组草
    "twigs": 40,        # 两组树枝
    "rocks": 40,        # 两组石头
    "flint": 20,        # 一组碎石
    "goldnugget": 20,   # 一组金子（不阻塞）
}
CORE_GOALS = ("cutgrass", "twigs", "rocks", "flint")
# 真机每轮 gather 约 10 秒（4 轮 × 等产物入包），160 轮 = 27 分钟才肯
# 出门，太久了。50 轮 ≈ 8 分钟封顶；资源提前达标就立刻切形态。
GATHER_MAX_TICKS = 50

# 目标离岸距离（世界格）。旧 mod 的射线最小档只有 8，测不出 5；
# 细采样（2/4/6）部署并重启游戏后会自动切到 5。
COAST_DIST_COARSE = 8
COAST_DIST_FINE = 5
COAST_TOL = 2               # 死区：±2 格内不做修正，避免贴着阈值抖
# ★ 距离控制：显式角度 P 控制，不是"向量合成 + 一刀切 clamp"。
# 旧版把 err clamp 到 ±1.5，合成方向最多朝海偏 48°，再被 22° 限幅，
# 每段只往海靠 3 格；海岸一弯就追不上，真机离岸从 2 → 32 → 72 → 104
# 一路飘进内陆，绕的是陆地内部的一个圈，根本不是海岸线。
# ★ 用户 00:27 定调：「贴着，距离海一段距离的地方，顺着走。不是直接贴着海。」
# 所以是**距离带**控制，不是一个点：离得太近就明确退开，离得远了才慢慢
# 往海靠，带内什么都不做、只走切线。上一版 err 不封顶（corr 能到 79°）
# 等于对着海直冲，一步从 24 格冲到 2 格贴水皮，来回摆 2↔24。
# 带宽要够宽：射线是 24 方向 × 离散档位（2/4/6/8/12/16/24/…），
# 海岸本身也有曲率，一步 8 格就能让读数变 4~6 格。带子太窄（4~10）
# 会变成每段都在"太近→退 / 太远→靠"的来回摆，正是用户说的锯齿。
# 用户要的是"距离海一段距离顺着走"，不是精确钉在 5 格上。
COAST_BAND_LO = 4.0         # 低于这个才明确朝内陆退（别贴水皮）
# 真机第 2 世 00:32：带宽 4~20 时贴水 0 次、最大转角 20°、0 掉头，
# 但平均离岸 25 格、出现过 48 格——回岸太慢，还是偏离了"一段距离"。
COAST_BAND_HI = 14.0        # 高于这个就往海靠（别飘到内陆去）
COAST_SEA_MAX = math.radians(42)   # 回岸力度加大，仍不许直冲
COAST_LAND_MAX = math.radians(42)  # 太贴水时朝内陆退的偏角
COAST_SEA_K = 0.45          # 往海靠的 P 系数（接近时自动减速）
SEA_SMOOTH = 0.25           # 海法线低通：dir 逐帧跳会带着切线一起跳
MAX_TURN = math.radians(22)  # 带内相邻段限幅
MAX_TURN_WIDE = math.radians(40)  # 出带时限幅
MIN_LAP = 420               # 走够这么远才允许判"绕完一圈"
MIN_SWEEP = math.radians(340)  # 还要真的转满一圈，不能只靠"路过起点"
LAP_TOL = 42                # 回到起点的容差

# ★ 贴水退让的方向阶梯：第一轮走陆地扇区中心（切角平分线），一轮退不
# 出去（blocked ≥2）就 ±30°、∓30°、±60°… 换着角度侧移，绕开挡路的障碍。
# 真机 00:41 楔形尖角上轮轮失败、方向在 243°↔207° 之间永久振荡，就是
# "每轮都重新算同一个会失败的方向"造成的。
SHORE_RETRY_STEP = math.radians(30)
SHORE_RETRY_MAX = 3         # 偏移倍数封顶（±90° 为止）
# ★ GATHER 空转出口：出生点是沼泽这类贫瘠地形时，核心物资根本补不满，
# 干等 50 轮超时（约 8 分钟）期间 fog 航点在内陆和 U 型湾边来回折返——
# 用户 00:41 看到的正是这个。连续这么多个 tick 背包总量一点没涨，就认定
# "这一带收不着了"，提前进 APPROACH，路上顺手补（用户原话：路上顺手把
# 资源补足上限）。
GATHER_IDLE_TICKS = 12
GATHER_IDLE_MIN = 18        # 至少先给补货这么多个 tick 的机会


def _ang_diff(a: float, b: float) -> float:
    return abs((a - b + math.pi) % (2 * math.pi) - math.pi)


def _sea_span(sea_dirs) -> float:
    """海方向覆盖的角跨度（0~360°）。>210° 说明陆地只占很窄一条，是岬角。"""
    if not sea_dirs or len(sea_dirs) < 2:
        return 0.0
    a = sorted(math.radians(float(x)) % (2 * math.pi) for x in sea_dirs)
    gaps = [(a[(i + 1) % len(a)] - a[i]) % (2 * math.pi)
            for i in range(len(a))]
    return math.degrees(2 * math.pi - max(gaps))


def _land_center(sea_dirs) -> float | None:
    """陆地扇区的中心角：24 个方向里**没被海占**的那些方向的圆平均。

    岬角上不能用「最近那片海的反方向」——真机 00:14 抓到 coast_near
    在 0°/90° 之间逐帧跳，反方向就跟着在 180°/270° 之间跳，限幅 45°
    之后变成 197°/242° 两段来回弹，人就在两个坐标之间原地磨了十几段。
    正确做法是把整圈 24 方向里剩下的陆地扇区取出来，求它的中心。
    """
    sea = {int(round(float(d) / 15.0) * 15) % 360 for d in sea_dirs}
    land = [d for d in (i * 15 for i in range(24)) if d not in sea]
    if not land:
        return None
    sx = sum(math.cos(math.radians(d)) for d in land)
    sz = sum(math.sin(math.radians(d)) for d in land)
    if math.hypot(sx, sz) < 1e-6:
        return None
    return math.atan2(sz, sx) % (2 * math.pi)


def _avoid_water(ang: float, sea: float, sea_dirs,
                 heading: float | None) -> float:
    """硬校验：算出来的方向不能扎进 8 格内已知是海的方向。

    P 控制在离岸太远时会朝海偏到 70°，很容易一头冲到 2 格贴着水皮；
    岬角脱困算出的 cape_dir 也可能正好落在海扇区（真机 00:25
    cape_dir=307.5°，而 sea 里就有 300/315）。这时别再讲切线，
    直接朝最近海的正反方向（内陆）退，走通了再回正常巡线。
    """
    for a in sea_dirs or []:
        # 12° 而不是 28°：切线本来就和海法线差 90°，弯曲海岸上会擦到
        # 海扇区边缘（模拟里误差一放宽到 28°，平均离岸就被这道校验从
        # 5.2 推到 9.1 格，反而违背"时时刻刻贴边"）。只拦真正正对海
        # 的方向；00:25 那个 cape_dir=307.5° 与海方向 300/315 差 7.5°，
        # 12° 照样拦得住。
        if _ang_diff(math.radians(float(a)), ang) < math.radians(12):
            inland = (sea + math.pi) % (2 * math.pi)
            return _limit_turn(heading, inland, MAX_TURN_WIDE)
    return ang


def _limit_turn(old: float | None, new: float, cap: float) -> float:
    """把新方向拉到"离上一段不超过 cap"的范围里。"""
    if old is None:
        return new % (2 * math.pi)
    d = (new - old + math.pi) % (2 * math.pi) - math.pi
    d = max(-cap, min(cap, d))
    return (old + d) % (2 * math.pi)


class Mode:
    """三段形态的共享状态 + 每段的运动学。"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.phase = "gather"
        self.boot: int | None = None
        self.ticks = 0
        self.gather_ticks = 0
        self.fine = False
        # COAST 的锁存状态
        self.side: int | None = None     # -1 海在右手 / +1 海在左手
        self.start: tuple[float, float] | None = None
        self.lap_dist = 0.0
        self.laps = 0
        self.heading: float | None = None
        self.last_sea: float | None = None
        self.last_dist: float | None = None
        self.coast_legs = 0
        self._restored = False
        # 连续 goto 失败次数：贴岸太紧、直线切过海湾时会被挡。失败越多，
        # 目标离岸距离临时越大，人自然往内陆退一点，脱开之后归零。
        self.blocked_legs = 0
        # 岬角脱困：一旦判出三面环海，锁定"陆地扇区中心"连走几段，
        # 期间不再逐帧重算方向（逐帧重算就是来回弹的根源）。
        self.cape_legs = 0
        self.cape_dir: float | None = None
        # 累计带符号转角。只靠"回到起点附近"判闭合会被路过起点骗到——
        # 真机 00:20 在内陆绕了个圈就报 laps=1，然后 fog 航点接管大跳。
        self.sweep = 0.0
        # 贴到水皮时锁定"朝内陆"连走几段，别每段都在 2/4 档之间抖。
        self.shore_legs = 0
        self.shore_dir: float | None = None
        self.shore_prev_base: float | None = None
        # 脊线模式闩锁：检出陆地中心翻转后连锁 N 次布防（期间退让方向
        # 一律= 原路退回、不带阶梯偏移）。只靠单帧翻转判断不稳——射线
        # 这帧扫到东海、下帧扫到西海，恰好有一帧的 land_center 会撞上
        # 退回方向、漏检翻转，阶梯偏移就从那一帧钻回来。
        self.ridge_legs = 0
        # 最近一次走通那段的**反方向**：脊线/沙嘴脱困用的"原路退回"底座。
        self.back_dir: float | None = None
        # 退让/脱困腿进行中的标记：这种腿走通时 back_dir 应记**撤退方向
        # 本身**（它就是"离开险地"的方向），而不是反方向（那会指回险地）。
        self._escaping = False
        # 贴水退让连续失败的轮数：决定下一轮往切角平分线哪边侧移多少。
        self.shore_tries = 0
        # GATHER 空转计数：连续这么久背包总量没涨就提前出门找岸。
        self.gather_idle = 0
        self.gather_inv: int | None = None
        # ★ 海岸线折线（用户 08:03 定调）：把每次 coast_near 测量换算成
        # 海岸上的一个估计点，按绕行顺序攒成折线。巡线时沿它的**等距线**
        # 走（前方 look-ahead 点向内陆偏移 target），岸折目标跟着折、
        # 岸凹目标跟着凹——离岸距离由构造保证，不再靠"切线+事后修正"。
        self.coast_pts: list[tuple[float, float]] = []

    # ------------------------------------------------------------ 形态推进
    def update(self, w) -> None:
        """每个决策周期由 drive.think 调用一次。"""
        boot = getattr(w, "boot", None)
        if boot is None:
            boot = getattr(w, "raw", {}).get("boot")
        if boot is not None and self.boot is not None and boot != self.boot:
            self.reset()
        if boot is not None:
            self.boot = boot
            # 面板每 2 秒比对代码 mtime，改一次代码就热重启一次内核——
            # 内存里的形态（尤其锁定的旋向、已经走的那半圈）不能跟着丢，
            # 否则每次我调一版策略，角色都从"在家补货"重新开始。
            # 只在**同一个 boot**（同一局世界）时恢复，换世界自然清零。
            if not self._restored:
                self._restored = True
                try:
                    d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                    if d.get("boot") == boot and d.get("phase") in (
                            "gather", "approach", "coast", "settled"):
                        self.phase = d["phase"]
                        self.side = d.get("side")
                        self.fine = bool(d.get("fine"))
                        self.lap_dist = float(d.get("lap") or 0.0)
                        self.laps = int(d.get("laps") or 0)
                        self.coast_legs = int(d.get("coast_legs") or 0)
                        self.gather_ticks = int(d.get("gather_ticks") or 0)
                        self.heading = d.get("heading")
                        # 旧法线绑定旧位置，恢复时清掉让第一帧重新测
                        self.last_sea = None
                        self.last_dist = d.get("dist")
                        # 脱困方向绑定当时那一帧的海分布，换个位置就是
                        # 指向海的错误方向，恢复时一律清零重新判。
                        self.cape_legs = 0
                        self.cape_dir = None
                        # 贴水退让同理：方向绑定旧位置，恢复时清掉。
                        self.shore_legs = 0
                        self.shore_dir = None
                        self.shore_tries = 0
                        self.shore_prev_base = None
                        self.back_dir = None
                        self.ridge_legs = 0
                        self.sweep = math.radians(float(d.get("sweep_deg") or 0))
                        self.start = (tuple(d["start"])
                                      if d.get("start") else None)
                        # 海岸线折线跟着恢复：热重启位置没变，折线直接续用
                        pts = d.get("coast_pts") or []
                        self.coast_pts = [(float(p[0]), float(p[1]))
                                          for p in pts][-160:]
                except (OSError, ValueError, TypeError, KeyError):
                    pass
        self.ticks += 1

        cn = w.coast_near
        if cn is not None and cn[1] <= 6:
            self.fine = True        # 细采样档位生效了，可以用 5 格目标
        # 形态写盘：自检报告、我复盘、面板都能直接看到"现在在哪个形态、
        # 锁了哪个旋向、走了多远"。内核和面板是两个进程，内存读不到。
        if self.ticks % 5 == 0:
            try:
                STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
                STATE_PATH.write_text(json.dumps({
                    "boot": self.boot, "phase": self.phase, "side": self.side,
                    "target": self.target_dist(),
                    "dist": self.last_dist,
                    "lap": round(self.lap_dist, 1), "laps": self.laps,
                    "coast_legs": self.coast_legs,
                    "blocked_legs": self.blocked_legs,
                    "cape_legs": self.cape_legs, "cape_dir": self.cape_dir,
                    "sweep_deg": round(math.degrees(self.sweep), 1),
                    "fine": self.fine, "summary": self.summary(),
                    "gather_ticks": self.gather_ticks,
                    "heading": self.heading, "last_sea": self.last_sea,
                    "start": list(self.start) if self.start else None,
                    "coast_pts": [[round(x, 1), round(z, 1)]
                                  for x, z in self.coast_pts[-160:]],
                }, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

        if self.phase == "gather":
            self.gather_ticks += 1
            # ★ 空转出口：背包核心物资总量连续 12 个 tick 一点没涨 = 这
            # 一带（多半是沼泽/沙滩）收不着东西。与其干等 50 轮超时、让
            # fog 航点在内陆来回折返，不如现在就去找岸开巡，路上顺手补。
            try:
                inv = sum(w.count(p) for p in CORE_GOALS)
            except Exception:  # noqa: BLE001
                inv = None
            if inv is None:
                self.gather_idle = 0
            elif self.gather_inv is not None and inv > self.gather_inv:
                self.gather_idle = 0        # 收到东西了，重新计时
            elif self.gather_inv is not None and inv < self.gather_inv:
                self.gather_idle = 0        # 消耗/丢失不算空转，也别惩罚
            else:
                self.gather_idle += 1
            if inv is not None:
                self.gather_inv = inv
            if (self.stocked(w)
                    or self.gather_ticks >= GATHER_MAX_TICKS
                    or (self.gather_ticks >= GATHER_IDLE_MIN
                        and self.gather_idle >= GATHER_IDLE_TICKS)):
                self.phase = "approach"
        elif self.phase == "approach":
            if cn is not None and cn[1] <= self.target_dist() + COAST_TOL:
                self._enter_coast(w, cn)
        elif self.phase == "coast":
            if self.start is None:
                # 恢复/手工重启形态后重新记起点。★ lap_dist 必须一起清零：
                # 它是"闭合门槛"的累计量，若继承旧值（>420 已达标），人
                # 绕个半岛回到新起点就被误判"绕完一圈"（真机 08:30：
                # 实际大陆海岸线还没绕到 1/4）。
                self.start = tuple(w.pos)
                self.lap_dist = 0.0
            if (self.lap_dist > MIN_LAP
                    and abs(self.sweep) >= MIN_SWEEP
                    and self.start is not None
                    and math.hypot(w.pos[0] - self.start[0],
                                   w.pos[1] - self.start[1]) < LAP_TOL):
                self.laps += 1
                self.phase = "settled"

    def stocked(self, w) -> bool:
        """核心物资是不是都到上限了。"""
        try:
            return all(w.count(p) >= GATHER_GOALS[p] for p in CORE_GOALS)
        except Exception:  # noqa: BLE001
            return False

    def target_dist(self) -> int:
        return COAST_DIST_FINE if self.fine else COAST_DIST_COARSE

    def _enter_coast(self, w, cn: tuple[int, int]) -> None:
        self.phase = "coast"
        self.start = tuple(w.pos)
        self.lap_dist = 0.0
        self.coast_legs = 0
        sea = math.radians(cn[0])
        # ★ 旋向只在这里定一次：哪条切线更顺着"刚才朝海走过来"的方向，
        #   就选哪边。之后 side 永不改变（除非换了一世）。
        minus = (sea - math.pi / 2) % (2 * math.pi)
        plus = (sea + math.pi / 2) % (2 * math.pi)
        cur = self.heading if self.heading is not None else sea
        self.side = -1 if _ang_diff(minus, cur) <= _ang_diff(plus, cur) else 1
        self.heading = _coast_tangent(sea, self.side)
        self.last_sea = sea
        self.last_dist = float(cn[1])

    # ------------------------------------------------------------ 撞墙反馈
    def note_ok(self) -> None:
        self.blocked_legs = 0
        # 走通了说明已经离开尖角，不用硬凑满 6 段
        if self.cape_legs > 0:
            self.cape_legs = min(self.cape_legs, 1)
        # 走通了 = 退让方向没被挡，侧移阶梯从头计
        self.shore_tries = 0
        # 记下"刚走通这段"的可复用方向：普通腿记反方向（来时的路走得通，
        # 指回去就是退路）；脱困/退让腿记**本方向**（它刚把人带离险地，
        # 反方向会指回去）。note_ok 是 explore 在 goto 成功后立刻调的，
        # 此刻 heading 正是刚走那段的方向。
        if self.heading is not None:
            if self._escaping:
                self.back_dir = self.heading % (2 * math.pi)
            else:
                self.back_dir = (self.heading + math.pi) % (2 * math.pi)
        self._escaping = False

    def note_blocked(self) -> None:
        self.blocked_legs = min(6, self.blocked_legs + 1)

    # ------------------------------------------------------------ 每段运动
    def step(self, w, leg: float) -> tuple[float, float] | None:
        """返回这一段该走到哪。返回 None = 当前形态不接管方向。"""
        if self.phase == "approach":
            cn = w.coast_near
            if cn is None:
                return None
            ang = math.radians(cn[0])
            # 靠近海岸的过程中，"最近的海"可能在不同射线之间跳。也限幅，
            # 否则 APPROACH 自己就能走出之字形，还没开始巡线就先翻两次。
            ang = _limit_turn(self.heading, ang, math.radians(30))
            self.heading = ang
            # ★ 最后一步必须按剩余距离收步：真机 00:09 从离岸 16 格一步
            # 走满 14 格直接冲到 2 格，整段 COAST 都贴着海皮走、goto 连判
            # "卡住"。目标 5 格，就该停在 5 格，不是冲过头再往回修。
            step = min(leg, max(2.0, float(cn[1]) - self.target_dist()))
            return (w.pos[0] + math.cos(ang) * step,
                    w.pos[1] + math.sin(ang) * step)
        if self.phase != "coast":
            return None
        return self._coast_step(w, leg)

    def _coast_step(self, w, leg: float) -> tuple[float, float]:
        px, pz = w.pos
        cn = w.coast_near
        side = self.side if self.side is not None else -1
        # 连续撞墙时临时把目标距离放大，让修正向量把人往内陆推；
        # 走通一段就归零，回到用户要的五步。
        target = self.target_dist() + min(9.0, self.blocked_legs * 1.8)
        # ★ 高频重采样（用户 08:03：取样取快一点）：8 格一段时海岸一凹
        # 弦就切进内陆。缩到 4 格，每 4 格重测一次岸形重定方向，跟随
        # 误差减半、每格转率翻倍。
        leg = min(leg, 4.0)

        if cn is not None:
            self._record_coast(px, pz, math.radians(cn[0]), float(cn[1]))

        if cn is not None:
            sea = math.radians(cn[0])
            dist = float(cn[1])
            # ★ 海法线低通：coast_near 是 24 条射线里"最近那片海"的方向，
            # 站在海湾里前后都有海时它会逐帧跳 150°+，切线跟着跳，
            # 人就在 2↔24 格之间来回摆。只认小幅变化，大幅全当噪声。
            if self.last_sea is not None:
                dsea = (sea - self.last_sea + math.pi) % (2 * math.pi) - math.pi
                # ★ 大跳不能整个丢弃：真机 00:33 热重启从 mode.json 恢复了
                # 旧位置的 last_sea，之后每帧 dir 都和它差 >60° 被当噪声
                # 丢掉，海法线永远不更新 → 切线固定 → 一路直线飘到 104 格。
                # 改成"限幅靠拢"：单帧最多认 60°，但总要往新方向靠 25%，
                # 真实大拐弯跟得上，单帧噪声也抖不动。
                dsea = max(-math.radians(60), min(math.radians(60), dsea))
                sea = (self.last_sea + SEA_SMOOTH * dsea) % (2 * math.pi)
            self.last_sea, self.last_dist = sea, dist
        else:
            # 这一帧射线没扫到海（海湾拐角 / 短暂离岸太远）。
            # 不许因此重选旋向，也不许掉头：沿上一次的海法线继续走，
            # 并把修正项压到 0，保持切线方向不变。
            sea = self.last_sea if self.last_sea is not None else (
                self.heading - side * math.pi / 2)
            dist = target

        # ★ 岬角脱困（真机 00:14）：站在一个只有约 30° 陆地扇区的尖角上，
        # sea 亮 22/24 个方向，切线往哪边都是水。此时**别再逐帧算切线**，
        # 锁定"陆地扇区中心"连走 6 段走出尖角，再回正常巡线。
        # 旋向锁不变，脱困后仍按原方向绕——这不是翻旋向，是绕过一个凸角。
        sea_dirs = getattr(w, "sea_dirs", None) or []
        # 离岸回到带内：脊线闩锁立即解除（否则会在别的岸段强用旧退回方向）
        if dist >= COAST_BAND_LO:
            self.ridge_legs = 0
        # 阈值 210° 太低：站在**正常直海岸**边，8 格内的海方向本来就能
        # 覆盖 180~255°（真机 00:25 sea 亮 18 个方向、span 255°，陆地
        # 扇区还有 105°，完全不是尖角），却被误判成岬角锁住方向。
        # 真正的岬角是陆地只剩很窄一条，要 >285°（真机 00:14 那次
        # sea 22/24、span 300°，仍会正确触发）。
        if _sea_span(sea_dirs) > 285 and self.cape_legs <= 0:
            self.cape_legs = 6
            self.cape_dir = _land_center(sea_dirs)
        if self.cape_legs > 0 and self.cape_dir is not None:
            self.cape_legs -= 1
            ang = _avoid_water(self.cape_dir, sea, sea_dirs, self.heading)
            ang = _limit_turn(self.heading, ang, MAX_TURN_WIDE)
            if self.heading is not None:
                self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
            self.heading = ang
            self.coast_legs += 1
            self.lap_dist += leg
            self._escaping = True
            return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)

        # ★ 贴到水皮（<=4 格）不是"稍微偏一点"能解决的：射线读数在
        # 2/4 档之间抖，每段修一次就变成来回摆。锁定退让方向连走 3 段
        # 一口气退开，再回正常巡线。旋向锁不变。
        #
        # ★★ 退让方向必须用「陆地扇区中心」（_land_center），绝不能用
        # 「最近海的反方向」（sea+180°）。真机 00:41 楔形尖角：最近海在
        # dir 0 / dir 90 两根射线之间逐帧跳（两边都是 2 格），sea+180°
        # 就跟着在 180°/270° 之间跳，再被 40° 限幅切成 243°↔207° 永久
        # 振荡——人一步没走出去，上一世就这么饿死的。land_center 是对
        # **整个海方向集合**求的，最近射线跳不跳集合都不变，方向稳定。
        if dist < COAST_BAND_LO and self.shore_legs <= 0:
            base = _land_center(sea_dirs)
            # ★★ 陆地扇区中心在相邻两次布防之间翻 >120° = 站在**脊线/沙
            # 嘴**上：8 格内两边都是水，射线这帧扫到东侧那片海、下帧扫到
            # 西侧那片，land_center 跟着在 232°↔37° 之间翻——退让方向
            # 没有稳定底座，±30° 阶梯叠在翻转的底座上就成了 212↔238 的
            # 四相循环（真机 07:50，dist 恒 2、连卡 16+ 段）。此时"陆地
            # 扇区中心"这个概念本身失效（8 格内没有连续的陆地扇区），
            # 唯一保证走得通的方向是**原路退回**——人是走进来的。退回
            # 方向**不许带阶梯偏移**：脊线上偏 30° 就是水。
            # 闩锁：检出一次翻转就连续 N 次布防都按脊线处理（单帧判断
            # 会漏——总有一帧的 land_center 恰好撞上退回方向）；离岸
            # 回到带内在本函数开头统一解除。
            flip = (self.shore_prev_base is not None and base is not None
                    and _ang_diff(base, self.shore_prev_base) > math.radians(120))
            if flip and self.ridge_legs <= 0 and self.back_dir is not None:
                self.ridge_legs = 12
            if self.ridge_legs > 0:
                self.ridge_legs -= 1
                ridge = True
                if self.back_dir is not None:
                    base = self.back_dir
            else:
                ridge = False
            self.shore_prev_base = base
            if base is None:
                base = (sea + math.pi) % (2 * math.pi)
            # 上一轮退让没退出去（还在贴水且一直在撞）→ 下一轮往平分线
            # 旁边侧移，±30° → ∓30° → ±60° …，绕开挡路的障碍；走通过了
            # 就从头再来（note_ok 会清 shore_tries）。倍数单独封顶：k 若
            # 整体截断，tries≥4 之后会永远停在 -60° 不再升级。
            if self.blocked_legs >= 2:
                self.shore_tries += 1
            else:
                self.shore_tries = 0
            if ridge:
                off = 0.0
            else:
                mult = min((self.shore_tries + 1) // 2, SHORE_RETRY_MAX)
                off = (SHORE_RETRY_STEP * mult
                       * (1 if self.shore_tries % 2 == 0 else -1))
            self.shore_dir = (base + off) % (2 * math.pi)
            self.shore_legs = 3
        if self.shore_legs > 0 and self.shore_dir is not None:
            self.shore_legs -= 1
            ang = _limit_turn(self.heading, self.shore_dir, MAX_TURN_WIDE)
            ang = _avoid_water(ang, sea, sea_dirs, self.heading)
            if self.heading is not None:
                self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
            self.heading = ang
            self.coast_legs += 1
            self.lap_dist += leg
            self._escaping = True
            return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)

        tangent = _coast_tangent(sea, side)
        # 撞墙时 target 会被临时放大，带宽跟着整体往内陆挪。
        band_lo = max(3.0, COAST_BAND_LO + (target - 5.0))
        band_hi = COAST_BAND_HI + (target - 5.0)
        if dist < band_lo:
            # 兜底：上面锁定段刚走完、还没退够时继续朝内陆。
            corr = -COAST_LAND_MAX
            cap = MAX_TURN_WIDE
        elif dist > 40.0:
            # 已经完全脱线（真机出现过 104 格）：这时候讲"顺着切线"没有
            # 意义，人根本不在海岸边。★ 折线可用时直接朝**折线上最近的
            # 岸点**走——真机 08:17 在大海湾里贴着 48 格绕了 16 段弧线才
            # 收回来，因为海法线有低通滞后；最近岸点才是真最短回岸路径。
            # 折线不可用才退回海法线。这跟"在近处对着海直冲到 2 格"是
            # 两回事——那时 dist<4 有 shore_legs 锁定退让接管。
            back = None
            if len(self.coast_pts) >= 3:
                bpt = min(self.coast_pts,
                          key=lambda q: (q[0] - px) ** 2 + (q[1] - pz) ** 2)
                if math.hypot(bpt[0] - px, bpt[1] - pz) < 70.0:
                    back = bpt
            raw_ang = (math.atan2(back[1] - pz, back[0] - px) % (2 * math.pi)
                       if back is not None else sea)
            ang = _limit_turn(self.heading, raw_ang, MAX_TURN_WIDE)
            ang = _avoid_water(ang, sea, sea_dirs, self.heading)
            if self.heading is not None:
                self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
            self.heading = ang
            self.coast_legs += 1
            self.lap_dist += leg
            return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
        else:
            # ★★ 沿海岸线**等距线**走（用户 08:03 定调："海岸线折你也折，
            # 它凹你也凹，距离严格保持一致"）。目标点 = 岸线折线上前方
            # look-ahead 处的点向内陆偏移 target——岸的形状直接进目标，
            # 不再是"切线+事后距离修正"（后者在岸凹时把弦切进内陆）。
            goal = self._pursuit_target((px, pz), target)
            if goal is not None:
                gx, gz = goal
                ang = math.atan2(gz - pz, gx - px) % (2 * math.pi)
                cap = MAX_TURN if dist <= band_hi else MAX_TURN_WIDE
                ang = _limit_turn(self.heading, ang, cap)
                ang = _avoid_water(ang, sea, sea_dirs, self.heading)
                if (self.heading is not None
                        and abs(dist - self.target_dist()) <= COAST_TOL * 4):
                    self.sweep += ((ang - self.heading + math.pi)
                                   % (2 * math.pi) - math.pi)
                self.heading = ang
                self.coast_legs += 1
                self.lap_dist += leg
                return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
            # 折线还没攒起来（刚起步/热重启后重建）：退回旧方案——
            # 切线 + 距离带修正。
            if dist > COAST_BAND_HI and not sea_dirs:
                # ★ 8 格内没有海 = 人不在岸线附近（真机 08:24：离岸 16~24
                # 恒定 14+ 段，切线+42° 修正让人**背着海平行走**，把饥饿
                # 全烧在路上）。此时"顺切线慢慢靠"没有意义，直接朝最近
                # 海方向走——那是回岸最短路；dist 进带内后 pursuit 接管。
                ang = math.radians(float(cn[0])) % (2 * math.pi)
                cap = MAX_TURN_WIDE
                ang = _limit_turn(self.heading, ang, cap)
                ang = _avoid_water(ang, sea, sea_dirs, self.heading)
                if (self.heading is not None
                        and abs(dist - self.target_dist()) <= COAST_TOL * 4):
                    self.sweep += ((ang - self.heading + math.pi)
                                   % (2 * math.pi) - math.pi)
                self.heading = ang
                self.coast_legs += 1
                self.lap_dist += leg
                return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
            if dist > COAST_BAND_HI:
                err = min(2.0, (dist - band_hi) / max(1.0, target))
                corr = min(COAST_SEA_MAX, math.atan(COAST_SEA_K * err))
                cap = MAX_TURN_WIDE
            else:
                corr = 0.0
                cap = MAX_TURN
        # -side*corr：side=-1 时 corr>0 → 切线朝海侧转；corr<0 → 朝内陆。
        ang = (tangent - side * corr) % (2 * math.pi)
        ang = _limit_turn(self.heading, ang, cap)
        ang = _avoid_water(ang, sea, sea_dirs, self.heading)

        # 只有**贴着岸**走过的转角才算"绕圈"。从内陆朝海急转也会累计
        # 一大堆角度，那是在原地调头追海岸，不是绕大陆一圈（模拟里
        # 7 段就累计到 -350° 被误判闭合）。
        if (self.heading is not None
                and abs(dist - self.target_dist()) <= COAST_TOL * 4):
            self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
        self.heading = ang
        self.coast_legs += 1
        self.lap_dist += leg
        return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)

    # ------------------------------------------------------------ 海岸线折线
    def _record_coast(self, px: float, pz: float,
                      sea_dir: float, dist: float) -> None:
        """把一次 coast_near 测量换算成海岸线上的估计点，攒成折线。

        折线保持**沿绕行方向单向推进**：人倒退时新点会落回折线中段，
        此时把那段之后的点删掉再追加——否则 look-ahead 会沿来路回找。
        """
        x = px + math.cos(sea_dir) * dist
        z = pz + math.sin(sea_dir) * dist
        pts = self.coast_pts
        if pts:
            lx, lz = pts[-1]
            d = math.hypot(x - lx, z - lz)
            if d < 0.8:
                return          # 同一份 state 快照，别堆重复点
            # 阈值随离岸距离放宽：人离岸 24 格时相邻岸点间距天然 ~20，
            # 固定 12 会把折线饿死（真机 08:24：折线 <3 点、pursuit 失效、
            # 人背着海平行走了 14+ 段）。
            if d > max(12.0, dist * 0.8):
                return          # 跳点：快照漂移或射线噪声，岸点不会瞬移
        if len(pts) >= 4:
            best_i, best_d = 0, 1e18
            for i, (qx, qz) in enumerate(pts):
                dd = (qx - x) ** 2 + (qz - z) ** 2
                if dd < best_d:
                    best_d, best_i = dd, i
            # 新点落在折线中段（不在末尾附近）= 在往回走
            if best_i < len(pts) - 2 and best_d < 36.0:
                del pts[best_i + 1:]
        pts.append((x, z))
        # 只留附近的岸线：太老的点对当前决策无用，还拖慢查找
        while pts and math.hypot(pts[0][0] - px, pts[0][1] - pz) > 150.0:
            pts.pop(0)
        if len(pts) > 320:
            del pts[:80]

    def _pursuit_target(self, pos: tuple[float, float],
                        target: float) -> tuple[float, float] | None:
        """海岸线等距线上的追踪点：折线上前方 look-ahead 处的岸点，
        向内陆法向偏移 target。折线不可信时返回 None（调用方退回切线）。"""
        pts = self.coast_pts
        if len(pts) < 3:
            return None
        px, pz = pos
        best_i, best_d = 0, 1e18
        for i, (qx, qz) in enumerate(pts):
            dd = (qx - px) ** 2 + (qz - pz) ** 2
            if dd < best_d:
                best_d, best_i = dd, i
        if best_d > 30.0 ** 2:
            return None         # 人离折线太远，折线多半过期
        # 沿折线向前累计弧长到 look-ahead（6 格 ≈ 1.5 段）。太近的目标
        # 会让人贴着噪声点打转，太远又开始切弯——6 格是段长的 1.5 倍。
        la = 6.0
        acc = 0.0
        j = best_i
        while acc < la and j + 1 < len(pts):
            acc += math.hypot(pts[j + 1][0] - pts[j][0],
                              pts[j + 1][1] - pts[j][1])
            j += 1
        if acc < 0.5 or j == best_i:
            return None
        # 岸线局部切线：跨两个点取平均方向，抗单点量化噪声
        k = j - 2 if j - 2 >= best_i else j - 1
        seg = math.hypot(pts[j][0] - pts[k][0], pts[j][1] - pts[k][1])
        if seg < 1e-6:
            return None
        tx = (pts[j][0] - pts[k][0]) / seg
        tz = (pts[j][1] - pts[k][1]) / seg
        side = self.side if self.side is not None else -1
        # 内陆法向 = 切线旋转 side*90°（与 _coast_tangent 的号约定一致：
        # side=-1 时切线=海法线-90°，内陆=切线再-90°=海法线-180° ✓）
        th = side * math.pi / 2
        nx = tx * math.cos(th) - tz * math.sin(th)
        nz = tx * math.sin(th) + tz * math.cos(th)
        return (pts[j][0] + nx * target, pts[j][1] + nz * target)

    # ------------------------------------------------------------ 报告
    def summary(self) -> str:
        name = {"gather": "收集资源", "approach": "走向海岸",
                "coast": "沿海定距巡线", "settled": "探路完成"}.get(self.phase,
                                                                self.phase)
        if self.phase == "coast":
            turn = "逆时针" if self.side == -1 else "顺时针"
            return (f"{name} · 锁定{turn} · 保持离岸 "
                    f"{COAST_BAND_LO:.0f}~{COAST_BAND_HI:.0f} 格"
                    f"（实测 {self.last_dist}）/ 已走 {self.lap_dist:.0f} 格"
                    f" / 累计转角 {math.degrees(self.sweep):.0f}°"
                    f" / 完成 {self.laps} 圈")
        return name


def _coast_tangent(sea_center: float, side: int) -> float:
    """切线 = 海的法线 ±90°。side 一世不变。"""
    return (sea_center + side * math.pi / 2) % (2 * math.pi)


# drive 和 skills 共享同一个实例
MODE = Mode()
