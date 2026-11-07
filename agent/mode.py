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

# ★ 需求三档（用户 2026-11-06 13:08 定调：「出生地一般没有 rock。探图
#   碰到石头地图有很多就一直采，没有也不影响探图。分清最低需求、建家
#   需求、最好需求，不定非得死磕」）：
#   - 最低需求 = 草/枝（火把/绳/工具，保命），出生地一定有，GATHER 死磕；
#   - 建家需求 = 石/燧/金，出生地一般没有 rock——降到"一本+火坑底线"
#     的充裕量，没有时靠 _gather_zero 放弃出门，碰到石地图顺路挖满；
#   - 最好需求 = 囤满一组（ITEM_VALUE 的 target 40/20），纯顺路实现，
#     永不作为出门/补货的门槛（drive 的池子、mine 选项分档查询 strategy
#     .home_target）。
# 一组 = 20（和 agent/strategy.py 的 ITEM_VALUE 对齐）。改知识库时这里要同步。
GATHER_GOALS = {
    # ★★ 40 → 12（2026-11-07 12:15 分析体实测：目标物理上不可能完成）。
    #    要采满 cutgrass40 + twigs40 + flint8 + rocks8 = 96 件，
    #    每件约 10 秒（含走过去/等产物入包）= **16 分钟**，而一天只有
    #    8 分钟。结果就是永远采不满 → 只能靠 GATHER_MAX_TICKS 超时兜底
    #    → 一天的时间全烧在出生点，探索占比 0%（真机最近 100 决策里
    #    explore 出现 0 次）。用户 2026-11-07 要的是"绕大地图一圈"，
    #    而这个人根本没出过门。
    #    12 = 够造 2 根火把 + 1 个营火 + 1 把斧头的量，能在 2 分钟内
    #    达成；其余靠"顺路捡"（_harvest_passing / _pickup_nearby 一直在跑）
    #    和"碰到矿区就地挖"补。探路本身也会遇到资源。
    "cutgrass": 12,     # 最低需求：够 2 火把 + 营火，出门后再顺路补
    "twigs": 12,        # 最低需求：够 2 火把 + 斧头，出门后再顺路补
    "rocks": 8,         # 建家需求：一本4+火坑2+余量（原 40 = 最好档死磕）
    "flint": 8,         # 建家需求：镐斧底线4+余量
    "goldnugget": 2,    # 建家需求：一本 1 块+余量（不阻塞）
}
# ★ CORE_GOALS 只留"出生地一定有、且保命必需"的两样（草/枝）。
#   rocks / flint 是建家档：出生地多半没有（用户 2026-11-06 13:08 定调
#   「碰到石地图有很多就一直采，没有也不影响探图，不死磕」）。把它们
#   算进出门门槛，等于要求"先找到矿区才许出门"——而这恰恰要靠出门
#   探索才能找到。真机 12:15 实测：cutgrass19/40 twigs6/40 flint0/8
#   rocks0/8，四项全缺，stocked() 永远 False，靠 GATHER_MAX_TICKS 硬超时
#   才出门，一天 8 分钟全烧在出生点，explore 出现 0 次。
#   改后：草12 + 枝12 = 24 件 ≈ 4 分钟，出生地通常都够；石头燧石靠
#   路上顺路捡 + 碰到矿区就地挖（drive 的 mine 选项已按"视野内有矿"提权）。
CORE_GOALS = ("cutgrass", "twigs")
# 真机每轮 gather 约 10 秒（4 轮 × 等产物入包），160 轮 = 27 分钟才肯
# 出门，太久了。50 轮 ≈ 8 分钟封顶；资源提前达标就立刻切形态。
# ★ 30 → 12（2026-11-07）：配合上面的目标下调。12 tick ≈ 2 分钟，
#   还采不齐就说明这一带没货，出门路上再捡——不能让"补货"成为
#   永远不出发的理由。一天只有 8 分钟。
GATHER_MAX_TICKS = 12

# 目标离岸距离（世界格）。旧 mod 的射线最小档只有 8，测不出 5；
# 细采样（2/4/6）部署并重启游戏后会自动切到细档目标。
# ★ 用户 11:10 定调：目标是探路，不是贴岸——"离海边有一段较长的间隔，
# 正好忽略掉锯齿地形"。等距线偏移量一大，锯齿小湾在几何上被直接抹平
# （折线偏移本身就是低通滤波：深度 < 偏移量的凹凸滑过去），也不再频繁
# 触发贴水退让/岬角锁定（真机 11:05 一直卡在锯齿边缘，dist 2↔8 反复）。
# 目标 12：锯齿深度一般 4~8 格，偏移 12 刚好滑过；带内 = 目标-4 ~ +6。
COAST_DIST_COARSE = 8
COAST_DIST_FINE = 12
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
# 海岸本身也有曲率，一步 8 格就能让读数变 4~6 格。带子太窄
# 会变成每段都在"太近→退 / 太远→靠"的来回摆，正是用户说的锯齿。
COAST_BAND_LO = 4.0         # 低于这个才锁定退让（这是水皮，不是"偏近"）
COAST_SEA_MAX = math.radians(42)   # 回岸力度加大，仍不许直冲
COAST_LAND_MAX = math.radians(42)  # 太贴水时朝内陆退的偏角
COAST_SEA_K = 2.0           # 往海靠的 P 系数（目标 12 时代加大：出带 6 格
                            # 要 3~4 段内收回，0.45 在波浪岸收不动）
SEA_SMOOTH = 0.25           # 海法线低通：dir 逐帧跳会带着切线一起跳
MAX_TURN = math.radians(22)  # 带内相邻段限幅
MAX_TURN_WIDE = math.radians(40)  # 出带时限幅
MIN_LAP = 420               # 走够这么远才允许判"绕完一圈"
MIN_SWEEP = math.radians(340)  # 还要真的转满一圈，不能只靠"路过起点"
LAP_TOL = 42                # 回到起点的容差
# ★ 绕行包络跨度门槛（2026-11-06 真机 10:51 教训）：三条件（距离/转角/
#   回起点）全部满足却只是绕着出生点的小湾/小半岛转了一圈（1052 格、
#   sweep 521°、轨迹全程落在 120 格跨度里）——拓扑上"绕了一段封闭岸
#   线"，但用户要的是**绕整张地图**。绕全图一圈的包络对角线几百格，
#   局地特征远达不到。跨度不够时判"小圈"，触发穿越脱圈。
#
# ★★ 320 → 760（2026-11-07 12:20 用户真机截图铁证：「你看这里，没有
#   真正完全绕完，就绕回来了。上面还有一大片迷雾没有探索」）。
#   实测数据：
#     · 世界尺度 1500 x 1500 格（fog.json: 375 tiles x 4）
#     · 当时 tour_bbox 跨度 259 x 342、fog 只探了 **4.6%**（101/2209 格）
#     · 但 span=342 > 320 → 判定"绕完主海岸" → phase 切 settled → 收工
#   320 只有世界尺度的 21%，等于"绕了个小角就算绕完全图"。
#   760 ≈ 世界尺度的一半：真实大陆的绕行包络通常到得了这个量级，
#   而出生点小湾/半岛（一两百格）远达不到。门槛宁高勿低——跨不够
#   只会让它继续绕（多走），判早了则直接停工（少探），后者代价大得多。
MIN_TOUR_SPAN = 760.0
# 穿越脱圈的直行段数：4 格/段 × 20 = 80 格，足够穿过窄半岛/小湾。
ESCAPE_LEGS = 20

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
            # ★★ 退路必须选「陆地扇区中心」，不能是「最近海的反方向」。
            #   真机 2026-11-07 13:10 铁证：人站在极窄半岛尖，sea_rays
            #   从 90° 到 345° **连续 18 个方向全是 2 格海**，只有
            #   0°~75° 是陆地。此时最近海 = 90°，它的正反方向 = 270°，
            #   而 270° 也是 2 格海 —— 于是每段都朝海里退，19 段连续
            #   "卡住"、14 段"走不到（超时）"，失败率 42%，人钉死在
            #   尖角上，海岸线一步都走不动。
            #   陆地扇区中心（_land_center）是把 24 条射线的**陆地部分**
            #   求质心，在只有一条窄出口的地形上它恰好指向那个出口。
            _inland = _land_center(sea_dirs)
            if _inland is None:
                _inland = (sea + math.pi) % (2 * math.pi)
            return _limit_turn(heading, _inland, MAX_TURN_WIDE)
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
        # 单项没涨的连续 tick 数（stocked 的"单项放弃"依据）
        self._gather_zero: dict[str, int] = {}
        # 上轮各核心物资的库存（"没涨"判据的基准，见 update 的 gather 分支）
        self._gather_last: dict[str, int] = {}
        self.fine = False
        # COAST 的锁存状态
        self.side: int | None = None     # -1 海在右手 / +1 海在左手
        self.start: tuple[float, float] | None = None
        self.lap_dist = 0.0
        self.laps = 0
        self.heading: float | None = None
        self.last_sea: float | None = None
        self.last_dist: float | None = None
        # 上一段实际位移方向（位置记忆，供边缘驱动的切向惯性用，
        # 不是角度控制律——见 _edge_track_step 的 4b 步）。
        self.last_move: tuple[float, float] | None = None
        # 离岸距离低通（海法线低通的搭档）：量化档位 8/12/16/24 跳档时
        # 原始 dist 每段跳 4~8，投影岸点跟着跳——折线记录被跳点阈值
        # 整体拒收（真机 11:05 目标 12 后折线冻结 pts=17、pursuit 失效、
        # dist 16↔24 打乒乓）。平滑后的 dist 投出来的岸点是连续的。
        self._dist_s: float | None = None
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
        # 上一轮退让开始时的位置：用来判"这次到底退出去没有"。
        # ★ 不能用 blocked_legs / note_ok 判——goto 成功就会清它们，
        #   于是原地推不动也会被当成"退让成功"（真机 12:00 连续两段
        #   抵达同一个点、位移 0.1 格，却各花 4.3 秒）。
        self._shore_from: tuple[float, float] | None = None
        # GATHER 空转计数：连续这么久背包总量没涨就提前出门找岸。
        self.gather_idle = 0
        self.gather_inv: int | None = None
        # ★ 海岸线折线（用户 08:03 定调）：把每次 coast_near 测量换算成
        # 海岸上的一个估计点，按绕行顺序攒成折线。巡线时沿它的**等距线**
        # 走（前方 look-ahead 点向内陆偏移 target），岸折目标跟着折、
        # 岸凹目标跟着凹——离岸距离由构造保证，不再靠"切线+事后修正"。
        self.coast_pts: list[tuple[float, float]] = []
        # ★ 绕行包络（bbox）：本世巡线轨迹的外接矩形。闭合判定用它区分
        # "绕全图一圈"和"绕出生点的小湾一圈"——三条件 + 回起点对局部
        # 封闭岸线同样成立（真机 10:51 误判过），跨度才是硬区别。
        # 热重启恢复时从 coast_pts 重建近似包络，比丢失好。
        self.tour_bbox: list[float] | None = None
        # 穿越脱圈：小圈绕满被判"不是主海岸"后，朝陆地扇区中心直走
        # 这么多段（每段 4 格）穿过半岛/小湾，再重新贴岸巡线。
        self.escape_legs = 0
        self.escape_dir: float | None = None
        # ★ 诊断：上一段的目标点与来源（ahead / offset / rejected）。
        #   落盘到 mode.json，用来回答"内缩算出的目标到底用没用上"。
        self.last_goal: tuple[float, float] | None = None
        self.last_goal_src: str | None = None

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
                        # 包络从存档恢复（比 coast_pts 重建更准），没有
                        # 存的才从折线近似重建：热重启不该把"绕过多大
                        # 范围"的记忆丢掉，否则小圈误判会重演。
                        tb = d.get("tour_bbox")
                        if (isinstance(tb, (list, tuple)) and len(tb) == 4):
                            self.tour_bbox = [float(v) for v in tb]
                        elif self.coast_pts:
                            xs = [p[0] for p in self.coast_pts]
                            zs = [p[1] for p in self.coast_pts]
                            self.tour_bbox = [min(xs), min(zs),
                                              max(xs), max(zs)]
                except (OSError, ValueError, TypeError, KeyError):
                    pass
        self.ticks += 1

        # 绕行包络每 tick 跟着人长：approach/coast 都是"探图"轨迹。
        # 把人和海岸点一起收进来——岸点比人更贴岸形，包络更接近真实
        # 绕过的大陆轮廓。
        if self.phase in ("approach", "coast"):
            self._grow_bbox(w.pos)
            for q in self.coast_pts[-4:]:
                self._grow_bbox(q)

        cn = w.coast_near
        if cn is not None and cn[1] <= 6:
            self.fine = True        # 细采样档位生效了，可以用 12 格目标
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
                    "tour_bbox": self.tour_bbox,
                    "escape_legs": self.escape_legs,
                    # ★ 诊断字段（2026-11-06 23:35，用户："能勾勒出来运行
                    #   轨迹？我理解如果你能看到海岸线，你应该走的非常稳"）：
                    #   把这一段的目标点/来源落盘，才能回答"内缩算出的目标
                    #   到底用没用上"。图里看到轨迹在岸线外侧兜圈时，
                    #   需要直接对照 goal 落在哪。
                    "goal": ([round(self.last_goal[0], 1),
                              round(self.last_goal[1], 1)]
                             if getattr(self, "last_goal", None) else None),
                    "goal_src": getattr(self, "last_goal_src", None),
                    "branch": getattr(self, "_branch", None),
                }, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

        if self.phase == "gather":
            self.gather_ticks += 1
            # 单项为 0 计数（stocked 的"单项放弃"依据，见其 docstring）。
            # ★ 判据是"没涨"不是"为 0"（用户 13:08 三档定调）：出生地零星
            # 捡到 1 块石头就把计数清零，1/8 欠账永不豁免——又变成死磕。
            # 连续 12 tick 库存没涨 = 这一带就这么多，出门路上再碰。
            for p in CORE_GOALS:
                cur = w.count(p)
                if cur > self._gather_last.get(p, 0):
                    self._gather_zero[p] = 0
                else:
                    self._gather_zero[p] = self._gather_zero.get(p, 0) + 1
                self._gather_last[p] = cur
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
                span = self._tour_span()
                if span >= MIN_TOUR_SPAN:
                    self.laps += 1
                    self.phase = "settled"
                elif self.escape_legs <= 0:
                    # ★ 小圈（真机 10:51）：距离/转角/回起点全达标，但包络
                    # 跨度只有 ~120 格——绕的是出生点附近的小湾/小半岛。
                    # 继续沿着折线走只会原地绕同一圈（look-ahead 的回走
                    # 截断会把折线剪到当前位置）。判"这段岸线不是主海岸"，
                    # 朝陆地扇区中心直穿出去，贴到别的岸再重新巡。
                    sea_dirs = getattr(w, "sea_dirs", None) or []
                    self.escape_dir = (_land_center(sea_dirs)
                                       or self.heading or 0.0)
                    self.escape_legs = ESCAPE_LEGS
                    self._escaping = True
                    self.start = None
                    self.lap_dist = 0.0
                    self.sweep = 0.0
                    self.coast_pts = []
                    self.shore_legs = 0
                    self.cape_legs = 0
                    self.ridge_legs = 0

    def stocked(self, w) -> bool:
        """核心物资是不是都到上限了。

        ★ 单项放弃（真机 12:38 出生沼泽铁证）：rocks 0/40 这一带根本
        没有石头，twigs 慢慢涨 → 总量在涨 → idle 出口永不触发 → 人卡
        在沼泽里被触手反复打断，11 分钟没出门（黄昏了还在采草）。某项
        连续 12 个 tick 一根没攒到 = 这一带没有它，出门路上捡；
        剩余缺口 ≤1 项即视为补货完成（四项全满从来不是探路的合理代价）。

        ★ 三档定调（用户 2026-11-06 13:08）：判据从"为 0"放宽为"没涨"——
        零星捡到 1 块石头不该把放弃计数清零（1/8 欠账永不豁免 = 死磕
        换了个马甲）。建家档目标本身已降（见 GATHER_GOALS 注释），
        这里兜底"视野里真没有"的最后防线。
        """
        try:
            zero_stalled = {p for p, n in self._gather_zero.items()
                            if n >= GATHER_IDLE_TICKS}
            lack = [p for p in CORE_GOALS
                    if w.count(p) < GATHER_GOALS[p]
                    and p not in zero_stalled]
            return len(lack) <= 1
        except Exception:  # noqa: BLE001
            return False

    def abandoned(self, w) -> set[str]:
        """补货放弃项：连续 12 tick 库存没涨的欠账项（判据同 stocked）。

        drive 的 gather_pool 用它构建池子——放弃项留在池子里会让
        gather_pool 持续追"这一带根本没有"的资源（真机 rocks 0/40
        在沼泽里把人拽来拽去），即使 stocked 已判可出门。
        """
        return {p for p, n in self._gather_zero.items()
                if n >= GATHER_IDLE_TICKS and w.count(p) < GATHER_GOALS.get(p, 0)}

    def target_dist(self) -> int:
        return COAST_DIST_FINE if self.fine else COAST_DIST_COARSE

    def _record_gate(self) -> float:
        """折线记录的距离门控：冷启动放宽、攒够收紧（见调用处注释）。"""
        if len(self.coast_pts) < 5:
            return self.target_dist() * 4.0
        return self.target_dist() + 14.0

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

    def _grow_bbox(self, p: tuple[float, float]) -> None:
        """把一个点收进绕行包络。"""
        if self.tour_bbox is None:
            self.tour_bbox = [p[0], p[1], p[0], p[1]]
            return
        b = self.tour_bbox
        b[0] = min(b[0], p[0])
        b[1] = min(b[1], p[1])
        b[2] = max(b[2], p[0])
        b[3] = max(b[3], p[1])

    def _tour_span(self) -> float:
        """绕行包络的对角线长度。没数据算 0。"""
        if self.tour_bbox is None:
            return 0.0
        b = self.tour_bbox
        return math.hypot(b[2] - b[0], b[3] - b[1])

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
        """返回这一段该走到哪。返回 None = 当前形态不接管方向。

        ★★ 用户 2026-11-07 13:4x 定调：「跟你说了，不要看角度。要看边缘，
        贴着边走。把误导你的代码都删了。」
        coast 阶段**只走边缘驱动**（_edge_track_step）：没有任何角度控制律。
        """
        if self.phase == "approach":
            # approach = 还没到海边，朝最近海方向收步到 target 距离。
            # 同样纯位置驱动：直接沿"海质心"方向走到离岸 target 处，
            # 不经过 _limit_turn。
            rays = getattr(w, "sea_rays", None)
            if rays and len(rays) >= 8:
                _sx = _sz = _wsum = 0.0
                _min = 1e18
                for _deg, _r in rays.items():
                    try:
                        _r = float(_r)
                    except (TypeError, ValueError):
                        continue
                    if _r <= 0.0 or _r > 90.0:
                        continue
                    if _r < _min:
                        _min = _r
                    _a = math.radians(float(_deg))
                    _wt = 1.0 / max(_r, 1.0)
                    _sx += math.cos(_a) * _wt
                    _sz += math.sin(_a) * _wt
                    _wsum += _wt
                if _wsum > 0.0 and _min <= 90.0:
                    _nx, _nz = _sx / _wsum, _sz / _wsum
                    _nl = math.hypot(_nx, _nz)
                    if _nl > 1e-6:
                        _nx, _nz = _nx / _nl, _nz / _nl
                        _step = min(leg, max(2.0, _min - self.target_dist()))
                        self.heading = math.atan2(_nz, _nx)
                        return (w.pos[0] + _nx * _step,
                                w.pos[1] + _nz * _step)
            # 老 mod / 主菜单：没有射线，退回旧逻辑
            cn = w.coast_near
            if cn is None:
                return None
            ang = math.radians(cn[0])
            step = min(leg, max(2.0, float(cn[1]) - self.target_dist()))
            return (w.pos[0] + math.cos(ang) * step,
                    w.pos[1] + math.sin(ang) * step)
        if self.phase != "coast":
            return None
        _target = self.target_dist() + min(9.0, self.blocked_legs * 1.8)
        # ★★★ 脱线优先（用户 2026-11-07 14:09 真机铁证 + 场景说明：
        #   「海岸线对面还有一片大陆，隔海相望」）。
        #   真机现场：coast_near 报「海在 225°、72 格」，24 个方向的
        #   sea_rays 全是 72~264 格 —— 人已经**脱离海岸线、走到内陆 72 格
        #   深处**，四周都是"隔海相望的对岸大陆"，没有一个是近岸（≤12 格）。
        #   之前的 edge/offset 分支都假设"人离岸 ≤ target+小余量"，看到
        #   72 格会算 err=72-12=60，朝海质心猛冲 22 格——但海质心是"所有
        #   对岸大陆的加权方向"，会把人往任意方向拉，这就是来回抢方向、
        #   卡死的根源。脱线了必须先"找回海岸"，再谈巡线。
        _cn = w.coast_near
        if _cn is not None and float(_cn[1]) > 40.0:
            # 脱线：交回 _coast_step 的 offline_back 分支（它有成熟的
            # "朝折线最近岸点走"的回岸逻辑）。
            return self._coast_step(w, leg)
        # ★★ 分层主路径（用户 2026-11-07 13:46：「多边形一般研究凸的，我们
        #   实际是凹的」）：
        #   1. 海岸折线攒够（≥6 点）→ _pursuit_target 做**凹多边形内缩**
        #      （miter/bevel/自交剪断），这是"沿海岸等距线走"的正解；
        #   2. 折线还不够 → _edge_track_step 冷启动，边走边攒海岸点；
        #   3. 都没有（老 mod）→ _coast_step 兜底。
        #
        # ★★ 阈值从 3 提到 6（用户 2026-11-07 13:59 真机铁证）：
        #   coast_pts 只有 3 点时 _pursuit_target 内缩出的目标点正好落在
        #   人脚下（目标=当前位置），于是 goto(-35.2,-238.9) 反复发同一个
        #   坐标、mod 每 0.4 秒回执一次「走向」，日志刷屏 40+ 次、人钉死。
        #   3 点只够算一条 2 段的短折线，内缩 + look-ahead 没有空间，
        #   目标退化到原地。6 点 = 至少 5 段折线，内缩才有 look-ahead 余地。
        if len(self.coast_pts) >= 6:
            _p = self._pursuit_target(w.pos, _target)
            if _p is not None and math.hypot(_p[0] - w.pos[0],
                                             _p[1] - w.pos[1]) > 3.0:
                # ★★ 方向一致性守卫（用户 2026-11-07 14:05 真机铁证）：
                #   offset 和 edge 两个分支在**抢方向**，目标点在 (8.9,-411.5)
                #   和 (10.8,-402.4) 之间来回跳 9.3 格，人卡死在两点之间。
                #   同位置实测：_pursuit_target 方向 -55°、_edge_track_step
                #   方向 164°，**相差 219°（约 180°）**。
                #   根因：offset 依赖 coast_pts（历史轨迹，方向朝东南），
                #   edge 依赖当前 sea_rays（海在北+西）——折线过期时两者
                #   给出相反答案。守卫：先算 edge 目标，若与 offset 目标
                #   方向差 >120°，说明折线过期，清空折线让 edge 重新积累。
                _ed = self._edge_track_step(w, leg, _target)
                if _ed is not None:
                    _pa = math.atan2(_p[1] - w.pos[1], _p[0] - w.pos[0])
                    _ea = math.atan2(_ed[1] - w.pos[1], _ed[0] - w.pos[0])
                    _diff = abs((_ea - _pa + math.pi) % (2 * math.pi) - math.pi)
                    if _diff > math.radians(120):
                        self.coast_pts = []     # 折线过期，重攒
                    else:
                        self._branch = "offset"
                        self.coast_legs += 1
                        self.lap_dist += leg
                        self.last_move = (_p[0] - w.pos[0], _p[1] - w.pos[1])
                        return _p
                else:
                    self._branch = "offset"
                    self.coast_legs += 1
                    self.lap_dist += leg
                    self.last_move = (_p[0] - w.pos[0], _p[1] - w.pos[1])
                    return _p
        ed = self._edge_track_step(w, leg, _target)
        if ed is not None:
            self._branch = "edge"
            self.coast_legs += 1
            self.lap_dist += leg
            self.last_move = (ed[0] - w.pos[0], ed[1] - w.pos[1])
            return ed
        return self._coast_step(w, leg)

    def _edge_track_step(self, w, leg: float,
                         target: float) -> tuple[float, float] | None:
        """纯**边缘驱动**的下一步（用户 2026-11-07 13:4x 定调）。

        「跟你说了，不要看角度。要看边缘，贴着边走。」
        「离得边缘远了就靠近一点，离得边缘近了就远一点。」

        ★ 这里**没有任何角度控制律**：没有 heading、没有切线低通、
          没有 corr、没有 _limit_turn 限幅链、没有 _avoid_water 海校验。
          只有两个标量 + 一个固定旋向：

          1. err = 离岸距离 - target        （太远=正=朝海靠，太近=负=朝内陆退）
          2. tang = 沿岸前进量              （贴边时全速，偏离时按比例减弱）
          3. side = 旋向锁                  （一世不变，绝不来回头回翻）

          方向全部由「海质心」（24 条射线按距离加权的质心，天然平滑）
          派生，一次算定，中间不叠加任何角度修正。

        返回 None = 射线数据不够，调用方退回旧逻辑（_coast_step 兜底）。
        """
        rays = getattr(w, "sea_rays", None)
        if not rays or len(rays) < 8:
            return None
        px, pz = w.pos

        # 1. 海质心（稳定朝海方向）+ 最近海距离（离岸距离）
        _sx = _sz = _wsum = 0.0
        _min = 1e18
        for _deg, _r in rays.items():
            try:
                _r = float(_r)
            except (TypeError, ValueError):
                continue
            if _r <= 0.0 or _r > 90.0:
                continue
            if _r < _min:
                _min = _r
            _a = math.radians(float(_deg))
            _wt = 1.0 / max(_r, 1.0)          # 越近的海越重要
            _sx += math.cos(_a) * _wt
            _sz += math.sin(_a) * _wt
            _wsum += _wt
        if _wsum <= 0.0 or _min > 90.0:
            return None
        _nx, _nz = _sx / _wsum, _sz / _wsum
        _nl = math.hypot(_nx, _nz)
        if _nl < 1e-6:
            return None
        # ★ 海质心退化检测：贴水 2 格且 16+ 个方向都是海 = 站在极窄半岛尖，
        #   海四面八方对称，质心向量是"方向相反的权重互相抵消"的结果，
        #   方向和大小都不稳定（真机 2026-11-07 13:45 铁证：20/24 方向
        #   都是 2 格海，人贴水 60 秒，dist 恒 2 退不出去）。
        #   这种地形交给 _coast_step 的岬角脱困（cape_legs / _land_center）
        #   处理，那里有成熟的"陆地扇区中心"逻辑。返回 None 即可。
        _near_sea = 0
        for _deg, _r in rays.items():
            try:
                _r = float(_r)
            except (TypeError, ValueError):
                continue
            if _r <= 2.0:
                _near_sea += 1
        if _near_sea >= 16:
            return None
        _nx /= _nl
        _nz /= _nl
        dist = _min                              # 离岸距离

        # 2. 径向修正：把离岸距离校正到 target
        err = dist - target
        # ★★ 死区（用户 2026-11-07 14:11 真机铁证：方向在 -74°(内陆) 和
        #   +166°(海岸) 之间反复 180° 翻转，就是"离岸 6↔16 格小幅波动
        #   → err 符号翻转 → radial 符号翻转 → 方向 180° 翻转"）。
        #   离岸距离是量化档（6/8/12/16/24），本身就 ±2~4 格抖动；
        #   不设死区，任何微小误差都立刻产生径向修正，方向就跟着翻。
        #   _coast_step 里有 COAST_TOL=2 死区，edge 却漏了。补上：
        #   |err| <= COAST_TOL 时不修正（保持沿岸走），只放大偏差才纠。
        if abs(err) <= COAST_TOL:
            radial = 0.0
        else:
            # 死区外按剩余偏差修正，避免一步冲过头再反向
            err2 = err - math.copysign(COAST_TOL, err)
            radial = max(-leg, min(leg, err2))
        # 3. 沿岸前进：贴边时全速，偏离越远越先修正距离
        tang = leg * max(0.0, 1.0 - abs(err) / max(target, 1.0))

        # 4. 切向 = 海法线旋转 90°，side 定正反（一世不变，不来回翻）
        _side = self.side if self.side is not None else -1
        _tx = -_nz * _side
        _tz = _nx * _side

        # 4b. ★ 切向惯性（用户 2026-11-07 13:39 真机铁证：在两片海夹一条
        #   半岛的地形上，海质心每段在"东侧海"和"西南侧海"之间跳，
        #   切向跟着跳，人就在半岛尖上来回打转）。
        #   这不是角度控制律，是**位置记忆**：上一段实际位移的方向就是
        #   "正在往哪走"，用它做惯性延续；只有当海质心算出的切向与惯性
        #   方向一致时才采纳新切向，否则保持旧方向。这样绕行方向连续，
        #   不会因为海质心在夹击中跳变而翻转。
        if getattr(self, "last_move", None) is not None:
            _lx, _lz = self.last_move
            _ll = math.hypot(_lx, _lz)
            if _ll > 1.0:
                _lu, _lv = _lx / _ll, _lz / _ll
                # 新切向与惯性方向点积：>0 同向（采纳），<0 反向（拒绝）
                if _tx * _lu + _tz * _lv < 0:
                    _tx, _tz = _lu, _lv      # 保持上一段的实际前进方向

        # 5. 合成：径向（调距离）+ 切向（前进）
        gx = px + _nx * radial + _tx * tang
        gz = pz + _nz * radial + _tz * tang

        # ★★ 记录海岸折线（凹多边形内缩的数据源，用户 2026-11-07 13:46
        #   「多边形一般研究凸的，我们实际是凹的」）。
        #   之前 edge 驱动只返回目标点、从不记录 coast_pts —— 折线饿死，
        #   _pursuit_target/_offset_polyline（真正的 polygon inward offset）
        #   永远返回 None。这里补上：海质心方向 _nx,_nz 就是"朝海方向"，
        #   最近海距离 dist 就是"离岸距离"，岸点 = 人 + 质心方向*dist。
        #   记录后，凹多边形的内缩折线就能逐步积累，供 offset 使用。
        if dist <= self._record_gate():
            self._record_coast(px, pz, math.atan2(_nz, _nx), dist)
        return (gx, gz)

    def _coast_step(self, w, leg: float) -> tuple[float, float]:
        px, pz = w.pos
        cn = w.coast_near
        side = self.side if self.side is not None else -1
        # ★ 穿越脱圈（小圈误判的出口）：锁一个方向直走 80 格穿过半岛/
        # 小湾。直走期间不做贴水校验（_avoid_water 会把人推回圈里），
        # 也不重新判岬角/贴水；撞海导致 goto 失败时 blocked_legs 会把
        # 步长拉大，硬穿。走完回正常巡线（start/lap/sweep 已清零，
        # bbox 保留累积——它是"本世探过多大范围"的硬记忆）。
        if self.escape_legs > 0:
            self.escape_legs -= 1
            # 折线记录：同正常分支的分级门控（escape 期间沿用平滑值投影）。
            if cn is not None and cn[1] <= self._record_gate():
                s_dir = self.last_sea if self.last_sea is not None \
                    else math.radians(cn[0])
                s_d = self._dist_s if self._dist_s is not None else float(cn[1])
                self._record_coast(px, pz, s_dir, s_d)
            ang = self.escape_dir
            if ang is None:
                ang = self.heading or 0.0
            # 只有 escape_dir 还在指着水时才换向（走之前已经算过
            # land_center，单帧海方向跳档不改道）。
            ang = _limit_turn(self.heading, ang, math.radians(60))
            if self.heading is not None:
                self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
            self.heading = ang
            self.coast_legs += 1
            self.lap_dist += leg
            if self.escape_legs == 0:
                # 穿越结束：重新记起点巡线。bbox 不清——它是跨圈的。
                self.start = None
                self.lap_dist = 0.0
                self.sweep = 0.0
                self.coast_pts = []
                self._escaping = False
            self._branch = "escape"
            return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
        # 连续撞墙时临时把目标距离放大，让修正向量把人往内陆推；
        # 走通一段就归零，回到用户要的五步。
        target = self.target_dist() + min(9.0, self.blocked_legs * 1.8)
        # ★ 高频重采样 vs 决策开销的平衡：4 格太碎（goto 每段固定开销
        # ~1.5s，arrive 截短后净速 0.8 格/秒，"走一步卡一步"），6 格提速
        # 2.4 倍后仍显慢（用户 12:24"跑得很慢"）。前瞻等距线（sea_rays
        # 看 12~18 格外的岸形）给了提前量，段长可以拉到 8：方向前瞻
        # 弯曲，不会像纯切线 8 格那样在凹岸切弦。pursuit 目标在 2~3 段
        # 外，段内方向一致性也更高。
        #
        # ★★ 8 → 22（用户 2026-11-07 12:58：「你还是走一段，停下来，再走
        #   一段，再停下来。我理解你应该在走的过程中就时时刻刻规划未来的
        #   动作才对。这样你的行为是连贯的，实时的」）。
        #   实测每段：位移中位 7.9 格、耗时中位 1.90 秒，其中纯移动只占
        #   1.32 秒 —— **每段有 0.58 秒是"停下来重新决策/发指令"的固定
        #   开销**，按 8 格一段算，这部分摊掉 30% 的时间。段越短，停顿
        #   越频繁，观感就是"走一段停一下"。
        #   段长拉到 22 格（≈3.3 秒连续移动），固定开销摊薄到 18%；
        #   方向前瞻本来就有 sea_rays 12~18 格的提前量，22 格仍在可控范围。
        #   ★ 只在"方向可信"时才拉长（见下面 goal 分支的 cap 与
        #   _avoid_water）：真贴水/锐角时 leg 由调用方传小值，不受影响。
        leg = min(leg, 22.0)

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
            # ★ 离岸距离低通：量化档 8/12/16/24 跳档时原始 dist 每段跳
            # 4~8 格，投影岸点跟着瞬移，折线记录被跳点阈值整体拒收
            # （真机 11:05 目标 12 后折线冻结 pts=17、pursuit 失效、
            # dist 16↔24 打乒乓）。平滑值投出的岸点才连续。
            if self._dist_s is None or abs(dist - self._dist_s) > 24.0:
                self._dist_s = dist     # 冷启动/真跳海岸：直接跟上
            else:
                self._dist_s += SEA_SMOOTH * (dist - self._dist_s)
            self.last_sea, self.last_dist = sea, dist
            # 折线记录门控（分级）：只记"够近"的测量。旧门控 ≤ 目标+6
            # （12+6=18）在目标 12 下是**死锁**——量化桶序列 8/12/16/24，
            # 真机实测恒为 24，永远进不了门 → 折线饿死 pts=2 → pursuit
            # 永远退回切线 → 方向逐段摆 → "走一步卡一步"+锯齿贴边。
            # 分级：折线还没攒起来（<5 点，冷启动/热重启）放宽到 ×4，
            # 桶 24/48 都能进——投影误差大（dist=48 时横误差 ≤12 格）
            # 但 pursuit 有 look-ahead 平滑，先让折线活起来要紧；
            # 攒够了收紧到 目标+14（26），桶 24 能进、48+ 的远测量拒收。
            if dist <= self._record_gate():
                self._record_coast(px, pz, sea, self._dist_s)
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
            self._branch = "cape"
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
            # ★★ 退让成不成功，必须看**实际走了多远**，不能看 blocked_legs。
            #   真机 2026-11-07 12:00 铁证：escape2 连续两段都是
            #   `抵达(296,62)`（同一个点）、位移只有 0.1 / 0.9 格，各花 4.3 秒。
            #   原因：goto 报的是"动作成功"，note_ok() 会把 blocked_legs 清零，
            #   于是下面的 `else: self.shore_tries = 0` 每轮都把阶梯计数抹掉，
            #   `off` 永远是 0 —— 人一遍遍朝同一个方向推，推不动也不换向。
            #   改用「上一段实际位移」判据：真退了才清零，没退就升级侧移。
            _moved = 0.0
            if (getattr(self, "_shore_from", None) is not None
                    and self.shore_legs == 0):
                _moved = math.hypot(px - self._shore_from[0],
                                    pz - self._shore_from[1])
            if _moved < 3.0:
                # 没退出去（或刚进入退让）：升级阶梯偏移，换一个方向推
                self.shore_tries += 1
            else:
                self.shore_tries = 0      # 真退开了，下次从头开始
            self._shore_from = (px, pz)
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
            # ★★ 退让段必须用**短步长**（用户 2026-11-07 13:25 铁证：
            #   escape2 把离岸从 32 → 8 → 2 → 24 → 32 → **48** 一路推远）。
            #   根因：段长从 8 提到 22 之后，`shore_legs = 3` 相当于"朝内陆
            #   连推 3 × 22 = 66 格"——目标只要退开 4~12 格，结果一口气冲到
            #   48 格，然后又要花十几段才能回来，来回大幅摆动。
            #   退让本质是"离开水皮一点"，一步 6 格足够（3 段 = 18 格）。
            _leg = min(leg, 6.0)
            ang = _limit_turn(self.heading, self.shore_dir, MAX_TURN_WIDE)
            ang = _avoid_water(ang, sea, sea_dirs, self.heading)
            if self.heading is not None:
                self.sweep += (ang - self.heading + math.pi) % (2 * math.pi) - math.pi
            self.heading = ang
            self.coast_legs += 1
            self.lap_dist += _leg
            self._escaping = True
            self._branch = "escape2"
            return (px + math.cos(ang) * _leg, pz + math.sin(ang) * _leg)

        tangent = _coast_tangent(sea, side)
        # ★★★ 位置驱动的等距修正（用户 2026-11-07 13:2x 定调，推翻了
        #   之前所有"算角度"的做法）：
        #   「你想来想去全是角度角度，这就是死路一条。你要足够频繁地调整，
        #     离边缘远了就靠近一点，离近了就远一点。」
        #   旧做法是"用 P 控制算一个 corr 角度，再叠到切线上"——角度是个
        #   中间量，叠加后方向对不对要再经过三重限幅（cap / _avoid_water /
        #   _limit_turn），每层都会改掉它的本意，最后走出来是什么全看运气。
        #   新做法直接给**目标位置**：当前离岸 dist，想站在 target 处，
        #   差多少就沿"海法线"方向移动多少格。方向由位置差自然决定，
        #   不需要任何角度控制律。
        #   因为调用频率是每段一次（≈1 秒，steer 已接到 goto 里），
        #   这个修正天然是"足够频繁"的：dist 每变一格，目标点就跟着挪一格。
        _pos_goal = None
        # ★★★ 位置修正的方向必须来自**折线局部法线**，不能用单帧 sea。
        #   真机 2026-11-07 13:18 铁证：coast_near 的海方向在连续 20 帧里
        #   跳了 255→240→0→225→0→285→210→0→225，单帧最大跳 **150°**。
        #   coast_near 的定义是"24 条射线里最近的那片海"，在半岛/海湾里
        #   这个量本身没有稳定物理意义——哪片海恰好近一点就报哪个。
        #   用它算"往海靠近"的方向，方向就跟着翻，走出来是圆圈而不是
        #   等距线（用户看到的"走着走着走远了，然后改成往上走"）。
        #   折线法线是**对一整段海岸求的方向**，天然平滑。
        _nrm = None
        if len(self.coast_pts) >= 2:
            # 取离人最近的那一段折线的法线
            _bi, _bd = 0, 1e18
            for _i in range(len(self.coast_pts) - 1):
                _ax, _az = self.coast_pts[_i]
                _bx, _bz = self.coast_pts[_i + 1]
                _mx, _mz = (_ax + _bx) * 0.5, (_az + _bz) * 0.5
                _dd = (px - _mx) ** 2 + (pz - _mz) ** 2
                if _dd < _bd:
                    _bd, _bi = _dd, _i
            _ax, _az = self.coast_pts[_bi]
            _bx, _bz = self.coast_pts[_bi + 1]
            _sx, _sz = _bx - _ax, _bz - _az
            _sl = math.hypot(_sx, _sz)
            if _sl > 1e-6:
                # 折线切向 → 法线（两个方向取指向海的那个）
                _tx, _tz = _sx / _sl, _sz / _sl
                _nx, _nz = -_tz, _tx
                # 用 sea 判断哪一侧是海（只取符号，不用它的角度）
                if math.cos(sea) * _nx + math.sin(sea) * _nz < 0:
                    _nx, _nz = -_nx, -_nz
                _nrm = (_nx, _nz)
        if dist is not None and self._dist_s is not None and _nrm is not None:
            _err = self._dist_s - float(target)      # >0 太远(该往海靠) <0 太近(该往内陆退)
            if abs(_err) > COAST_TOL:                # 死区：±2 格内不动，避免抖
                _mv = max(-leg, min(leg, _err))      # 单段最多挪一段的距离
                _pos_goal = (px + _nrm[0] * _mv, pz + _nrm[1] * _mv)
        # 撞墙时 target 会被临时放大，带宽跟着整体往内陆挪。
        # ★ 带宽相对目标定义（目标 12，旧公式按 5 基线硬编码会算出怪带）：
        # 带内 = 目标-4 ~ 目标+6（12 → 8~18）。锯齿小湾深 4~8 格，
        # 带 lo=8 意味着滑过锯齿时根本不触发修正。
        band_lo = max(COAST_BAND_LO + 1.0, target - 4.0)
        band_hi = target + 6.0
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
            # ★ 半径 70→150（用户 11:13：捡物资跑远了要回到离开海岸线的
            # 位置重新边界探索）：折线本身保留 150 半径，守卫半径跟上，
            # 否则补货池跑远一趟回来，折线明明记得岸却判"不可用"，人
            # 只能朝海方向瞎摸。
            back = None
            if len(self.coast_pts) >= 3:
                bpt = min(self.coast_pts,
                          key=lambda q: (q[0] - px) ** 2 + (q[1] - pz) ** 2)
                if math.hypot(bpt[0] - px, bpt[1] - pz) < 150.0:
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
            self._branch = "offline_back"
            return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
        else:
            # ★★ 沿海岸线**等距线**走（用户 08:03 定调："海岸线折你也折，
            # 它凹你也凹，距离严格保持一致"）。目标点 = 岸线折线上前方
            # look-ahead 处的点向内陆偏移 target——岸的形状直接进目标，
            # 不再是"切线+事后距离修正"（后者在岸凹时把弦切进内陆）。
            # ★ 12:24 用户定调"看清未来两三步"：mod 升级后有 sea_rays
            # （24 方向海距），前瞻目标优先——它拿的是**未来**的岸形；
            # 折线 pursuit 只有走过的岸，作兜底。
            #
            # ★★★ 死代码修复（2026-11-06 23:20，用户：「之前说的多边形算法。
            #   你好像完全没实现的样子。」）：`_pursuit_target` 是**多边形
            #   内缩**（polygon inward offset）的实现，260+ 行、miter 求交 +
            #   bevel 限幅 + 自交剪断，但它原来挂在 `self.target_dist() <= 8`
            #   这个闸后面。COAST_DIST_FINE 被提到 12 之后，12<=8 恒假 ——
            #   等距线算法在真机上一次都没跑过，全靠 _ahead_goal 的单点
            #   射线前瞻。用户看到的"根本没实现"就是这条。
            #   现在改为：只要 _ahead_goal 给不出目标就走内缩折线，
            #   与 target 距离无关（target 只是偏移量，哪个档都该能偏移）。
            goal = self._ahead_goal(w, target)
            src = "ahead" if goal is not None else None
            if goal is None:
                goal = self._pursuit_target((px, pz), target)
                src = "offset" if goal is not None else None
            if goal is not None and self.heading is not None:
                # ★ 前向守卫：目标在身后 >120° = 折线噪声造成的回头路，
                # 本段宁可走切线也别调头——切线有海法线低通，方向连续；
                # 真机 11:05 东西向来回折返（每轮 15 秒净进度≈0、
                # sweep 419°/312 格全是无效摆动）就是目标逐轮翻面。
                rel = abs((math.atan2(goal[1] - pz, goal[0] - px)
                           - self.heading + math.pi) % (2 * math.pi) - math.pi)
                if rel > math.radians(120):
                    goal = None
                    src = "rejected"
            if goal is not None:
                # ★★★ 位置修正叠加（用户 2026-11-07 13:2x：远离就靠近、
                #   太近就退开、要足够频繁地调）。look-ahead 目标本身未必
                #   落在"离岸 target 格"那条线上，这里按当前实测离岸距离
                #   差，把目标点沿海法线方向挪过去——位置对了，方向自然对。
                if _pos_goal is not None:
                    _gx, _gz = goal
                    _mv = _pos_goal[0] - px, _pos_goal[1] - pz
                    goal = (_gx + _mv[0] * 0.5, _gz + _mv[1] * 0.5)
                    src = (src or "") + "+pos"
                self.last_goal = goal
                self.last_goal_src = src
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
                self._branch = "goal"
                return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)
            # 折线不可用 / pursuit 停用：切线 + 距离带修正。
            # ★ 死区控制：误差用连续低通 _dist_s（量化桶 16/24 骑在带边
            # 会打出振荡），且**死区 = 目标±4**而不是带边——corr 若等出带
            # 才启动，切线漂移和修正力在带边打平，平衡点悬在 17~20（离线
            # 超带 100+ 段）；从 target+4 就开始收，平衡点落在 ~14。
            #
            # ★★ 用户 2026-11-06 23:5x：「U型掉头也没什么，主要是掉完头
            #   直走，你也得修正方向啊，不能真的走向内陆去了」。
            #
            #   真机归因（新加的 trace.branch 字段，25 段实测）：
            #   7 处 U 型掉头里 **tangent 分支 5 处**、goal 2 处，
            #   且 tangent 那几处掉头后离岸不收敛：
            #     段3  24→24→24→24→24→32（发散）
            #     段14 24→16→24→16→2→24（振荡）
            #     段16 24→16→2→24→24→24（振荡）
            #
            #   ★ 之前走过一条弯路：以为是 `corr`（修正角）不够大，
            #     加大它之后连同 git stash 对比指标**一字不差** —— 因为
            #     corr 算多大，都会被下一行 `_limit_turn(..., cap)` 夹到
            #     MAX_TURN_WIDE(40°)。真正卡住回岸的是 cap，不是 corr。
            #
            #   所以只改 cap：**离岸越远，允许每段转得越多**。
            #   带内仍是 MAX_TURN(22°) 防抖；出带后按超出量放大到 2 倍
            #   （最多 80°），让方向真的能被拉回海岸。
            d_c = self._dist_s if self._dist_s is not None else dist
            if d_c > target + 4.0:
                over = d_c - target - 4.0
                err = min(2.0, over / max(1.0, target))
                corr = min(COAST_SEA_MAX, math.atan(COAST_SEA_K * err))
                if dist > band_hi:
                    _k = min(1.0, over / (2.0 * target))
                    cap = MAX_TURN_WIDE * (1.0 + _k)
                else:
                    cap = MAX_TURN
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
        self._branch = "tangent"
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
        # ★★ 人已经离开这条折线太远 = 这是**另一段海岸**，不是同一段的延续。
        #   此时必须重置折线，否则下面那条"跳点"判据会把每个新点全拒收，
        #   折线永久冻结 —— 而 _pursuit_target 依赖折线，冻住就返回 None，
        #   策略退化成切线漂移，人越漂越远，越远越记录不上：正反馈死锁。
        #   真机 2026-11-07 12:28 铁证：coast_pts 还停在 10 分钟前的
        #   (-185,116)，人已在 (-67.8,-169.8)，**相距 309 格**；期间
        #   coast_near 一直读到「海在 315°、6 格」（人明明贴着海），
        #   但折线一个点都没更新。
        #   判据：人离折线末点 > 120 格（约等于 target*10，远超正常单段
        #   位移 8 格），认定为换了海岸段，清空重攒。
        if pts:
            _lx, _lz = pts[-1]
            if math.hypot(px - _lx, pz - _lz) > 120.0:
                self.coast_pts = []
                pts = self.coast_pts
        if pts:
            lx, lz = pts[-1]
            d = math.hypot(x - lx, z - lz)
            if d < 0.8:
                return          # 同一份 state 快照，别堆重复点
            # 阈值随离岸距离放宽：量化档位步长（8/12/16/24）加上人每段
            # 走 4 格，投影岸点单段最多动 ~14；目标 12 时代固定 12 会把
            # 正常记录整体拒收（折线冻结、pursuit 失效）。1.2×dist 上限
            # 仍然拦得住"岸点瞬移"级别的真噪声。
            if d > max(16.0, dist * 1.4):
                return          # 跳点：快照漂移或射线噪声，岸点不会瞬移
            # ★ 前向单调检查（用户 11:10：目标是探路，锯齿地形要忽略）：
            # 贴岸走时海岸曲率每段（4 格）最多转几十度，新点方向相对上
            # 一段倒退 >100° = 射线跳档造成的折返噪声（真机 11:05 折线
            # 尾部来回横跳的来源）。直接丢弃——折线跟宏观趋势，不跟锯齿，
            # 这正是"等距线偏移抹平锯齿"在数据源头的另一半。
            if len(pts) >= 2 and d >= 1.5:
                ax, az = pts[-2]
                seg_ang = math.atan2(lz - az, lx - ax)
                new_ang = math.atan2(z - lz, x - lx)
                if (abs((new_ang - seg_ang + math.pi) % (2 * math.pi)
                        - math.pi) > math.radians(100)):
                    return
        if len(pts) >= 4:
            best_i, best_d = 0, 1e18
            for i, (qx, qz) in enumerate(pts):
                dd = (qx - x) ** 2 + (qz - z) ** 2
                if dd < best_d:
                    best_d, best_i = dd, i
            # 新点落在折线中段（不在末尾附近）= 在往回走。
            # ★ 离末点 ≤8 格的新点永远当"前进"处理：绕岛时海方向 24
            # 档跳档会让新岸点偶然落回前面某点 6 格内（量化噪声），旧
            # 条件一触发就把半条折线剪秃（离线抓到 pts 24→3），look-
            # ahead 窗口跟着缩、方向噪声放大。真回走时新点离末点至少
            # 几步远，8 格门槛不伤真截断。
            if (best_i < len(pts) - 2 and best_d < 36.0 and d > 8.0):
                # ★ 方向验证（真机 12:52：79 段才 6 个点）。锯齿岸 + dist
                # 桶跳让新投影点**偶然靠近中段**——只看距离就截断，折线
                # 被剪成 2~3 个点的秃尾巴，pursuit 永远没米下锅。真回走
                # 的几何特征：新点朝"最近点→末点"的**后方**偏（人在往
                # 回走）。用新点相对该方向的投影判：负 = 回走才剪；正 =
                # 只是靠近中段的正常前进点，照常追加。
                fx = pts[-1][0] - pts[best_i][0]
                fz = pts[-1][1] - pts[best_i][1]
                L = math.hypot(fx, fz)
                trunc = False
                if L > 4.0:
                    dot = ((x - pts[-1][0]) * fx
                           + (z - pts[-1][1]) * fz) / (L * (d + 1e-6))
                    trunc = dot < -0.2     # 新点明显朝折线后方 = 真回走
                if trunc:
                    del pts[best_i + 1:]
        pts.append((x, z))
        # 只留附近的岸线：太老的点对当前决策无用，还拖慢查找
        while pts and math.hypot(pts[0][0] - px, pts[0][1] - pz) > 150.0:
            pts.pop(0)
        if len(pts) > 320:
            del pts[:80]

    def _ahead_goal(self, w, target: float) -> tuple[float, float] | None:
        """前瞻等距线目标：用 sea_rays（24 方向海距）重建**前方**岸线。

        用户 12:24 定调："并不是走当前的路就看不到未来的路，刚开始就
        能看清楚未来两三步——在这步内折返时，就能预见到接下来要折返
        回去。"数据基础：mod 每 2 秒的射线扫描本来就算出每方向第一块
        海的距离，旧版扔掉只留 coast_near 最近一个，Python 只能"走一截
        看一截"——小凸起收回去时（前方射线距离骤增）人平走着忽然 90°
        拐进内陆，走出去好远才发现要折返。

        实现：射线上的等距线点 = 人 + ray × (r - target)（岸点沿射线
        往回缩 target，因为射线近似垂直岸线）。候选按**与切线的夹角**
        打分（越贴切线越好）——切线由 _coast_tangent(sea, side) 给出，
        绕行语义天然正确，不依赖"sweep 累计符号"这种间接推断（真机
        12:52 曾用 rel*sign 过滤把"指向海的回带目标"全部拒掉，前瞻
        恒 None 退回切线，折线饿死 + sweep 翻正）。

        mod 未升级（sea_rays 空）返回 None，调用方退回折线 pursuit，
        行为与旧版完全一致。
        """
        rays = getattr(w, "sea_rays", None)
        if not rays or len(rays) < 8:
            return None
        px, pz = w.pos
        sea = self.last_sea
        if sea is None or self.heading is None:
            return None
        side = self.side if self.side is not None else -1
        tangent = _coast_tangent(sea, side)
        best = None
        for deg, r in rays.items():
            # 岸在脚下（r-target 无意义）或太远（15° 弧误差被距离放大
            # 到 >15 格）的射线不收；等距线点至少要在人前方 4 格。
            if r < target + 4.0 or r > 60.0:
                continue
            a = math.radians(deg)
            gx = px + math.cos(a) * (r - target)
            gz = pz + math.sin(a) * (r - target)
            # 与切线夹角小（±60°）= 沿岸方向的候选；与 heading 夹角
            # >110° = 身后，不选（掉头由守卫拒绝，这里也不给它机会）。
            ga = math.atan2(gz - pz, gx - px)
            rel_t = abs((ga - tangent + math.pi) % (2 * math.pi) - math.pi)
            rel_h = (ga - self.heading + math.pi) % (2 * math.pi) - math.pi
            # 与 heading 夹角 >75° 也拒：小岛（R=24）的"对面岸"候选会
            # 从人脚下横穿岛心（rel_h~90°），不挡它人就被吸进岛心贴水
            # （离线小岛 19% 贴水 149 的成因）。
            if rel_t > math.radians(60) or abs(rel_h) > math.radians(75):
                continue
            if best is None or rel_t < best[0]:
                best = (rel_t, gx, gz)
        if best is None:
            return None
        return (best[1], best[2])

    def _pursuit_target(self, pos: tuple[float, float],
                        target: float) -> tuple[float, float] | None:
        """海岸线**等距线**上的追踪点（多边形内缩的开放折线版）。

        用户 09:00 定调：「不规则多边形内部如何画一个等比例缩小的新
        多边形，沿海岸线走就是走在这个缩小多边形的边上。」这正是计算
        几何的 polygon inward offset：对海岸折线**逐段**做内陆侧平行
        偏移，相邻偏移线求交点（miter join）串成偏移折线——岸折目标
        跟着折、岸凹目标跟着凹，尖角处 miter 自动外推保持距离。旧版
        只对 look-ahead 单点做法向偏移，折线一拐弯那个法向就过时了。
        miter 长度限幅 2.5d：超过就退化成 bevel（两偏移端点的中点），
        防止量化噪声造成的锐角把交点推到天边。折线不可信返回 None。
        """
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
        # ★ 先估投影点附近的平均点距（24 方向跳档时点距可达 ~10 格）：
        # look-ahead 与窗口预算都按它自适应，保证窗口弧长恒覆盖
        # want = s_pre + la（旧版固定 18 格预算在点距大时不够，插值
        # 恒落窗外、目标逐帧跳到窗口末端，方向跟着摆）。
        pavg = 6.0
        segs = []
        for k in range(best_i, min(len(pts) - 1, best_i + 3)):
            segs.append(math.hypot(pts[k + 1][0] - pts[k][0],
                                   pts[k + 1][1] - pts[k][1]))
        if segs:
            pavg = max(1.0, sum(segs) / len(segs))
        # ★ look-ahead 自适应（用户 12:24："至少能看清楚未来两三步"）：
        # 旧版 6 格 = 1 段，凸起收回去时目标刚过凸包顶点，人已经拐进
        # 内陆了。拉到 2~3 段（12~18 格）：目标点提前落在凸起**之后**
        # 的等距线上，方向提前预弯；miter/bevel 在偏移线里已把尖角
        # 圆滑化，la 长一点反而更稳（目标被多段平均）。
        la = max(12.0, min(18.0, 2.2 * pavg))
        # 偏移窗口：从人投影点往前退 2 个点（保证当前所在段的偏移线
        # 覆盖到人脚下），按"投影前弧长上限 2 点距 + la + 余量"推进。
        i0 = max(0, best_i - 2)
        acc = 0.0
        j = i0
        while acc < 2.0 * pavg + la + 4.0 and j + 1 < len(pts):
            acc += math.hypot(pts[j + 1][0] - pts[j][0],
                              pts[j + 1][1] - pts[j][1])
            j += 1
        if j <= i0:
            return None
        win = pts[i0:j + 1]
        off = self._offset_polyline(win, target)
        if off is None or len(off) < 2:
            return None
        # ★ look-ahead 从**人的投影点**起算，不从窗口起点：窗口比投影
        # 提前 2 个点是为了让偏移线覆盖人脚下，若从窗口起点累计弧长，
        # 目标点会落后约 2 个点距（离岸远时点距 ~8 格），弯道必然内割。
        # 投影点在偏移折线上的对应弧长 = 原折线 i0→best_i 的弧长
        # （凹侧偏移线略短、凸侧略长，6 格 look-ahead 下误差可忽略）。
        s_pre = 0.0
        for k in range(i0, min(best_i, j)):
            s_pre += math.hypot(pts[k + 1][0] - pts[k][0],
                                pts[k + 1][1] - pts[k][1])
        want = s_pre + la
        acc = 0.0
        for i in range(len(off) - 1):
            seg = math.hypot(off[i + 1][0] - off[i][0],
                             off[i + 1][1] - off[i][1])
            if acc + seg >= want:
                if seg < 1e-6:
                    return off[i]
                t = (want - acc) / seg
                return (off[i][0] + (off[i + 1][0] - off[i][0]) * t,
                        off[i][1] + (off[i + 1][1] - off[i][1]) * t)
            acc += seg
        # ★ 折线前方未知（look-ahead 超出已知岸点：湾底起步岸线退让、
        # 或跳点丢弃留下空洞）：沿 offset 末段方向**外推**到 want。
        # 方向连续不跳变、保留法向信息；返回 None 退切线会在弯道走弦
        # （离线：正常海岸 98%→84% 蛇形回潮），返回窗口末端则逐帧跳。
        if len(off) >= 2 and want > acc:
            dx = off[-1][0] - off[-2][0]
            dz = off[-1][1] - off[-2][1]
            L = math.hypot(dx, dz)
            if L > 1e-6:
                ext = min(want - acc, la)
                return (off[-1][0] + dx / L * ext,
                        off[-1][1] + dz / L * ext)
        return None

    def _offset_polyline(self, pts: list[tuple[float, float]],
                         d: float) -> list[tuple[float, float]] | None:
        """把折线向内陆侧平行偏移 d：逐段偏移线 + 相邻求交（miter）。

        这是"多边形等距内缩"在开放折线上的实现。返回与 pts 等长的
        偏移点列；零长段被剔除，法向全部无效时返回 None。
        """
        n = len(pts)
        if n < 2:
            return None
        side = self.side if self.side is not None else -1
        th = side * math.pi / 2      # 内陆法向的旋转角（与切线约定一致）
        # 每段的单位内陆法向（零长段记 None，取点时跳过）
        norms: list[tuple[float, float] | None] = []
        for i in range(n - 1):
            dx = pts[i + 1][0] - pts[i][0]
            dz = pts[i + 1][1] - pts[i][1]
            L = math.hypot(dx, dz)
            if L < 1e-6:
                norms.append(None)
                continue
            tx, tz = dx / L, dz / L
            norms.append((tx * math.cos(th) - tz * math.sin(th),
                          tx * math.sin(th) + tz * math.cos(th)))
        if all(v is None for v in norms):
            return None

        def shifted(i: int) -> tuple[float, float] | None:
            """段 i 的偏移线：起点 pts[i]+d*n_i（None=零长段）。"""
            nv = norms[i]
            return None if nv is None else (
                pts[i][0] + nv[0] * d, pts[i][1] + nv[1] * d)

        out: list[tuple[float, float]] = []
        for i in range(n):
            # 顶点 i 的偏移 = 左侧最近有效段的偏移线 与 右侧最近有效段
            # 的偏移线 的交点；端点没有一侧时直接用另一侧的法向。
            li = next((k for k in range(i - 1, -1, -1) if norms[k]), None)
            ri = next((k for k in range(i, n - 1) if norms[k]), None)
            if li is None and ri is None:
                continue
            if li is None:
                nv = norms[ri]
                out.append((pts[i][0] + nv[0] * d, pts[i][1] + nv[1] * d))
                continue
            if ri is None:
                nv = norms[li]
                out.append((pts[i][0] + nv[0] * d, pts[i][1] + nv[1] * d))
                continue
            # 线1 过 A=pts[li]+d*n_li 方向 t_li；线2 过 B=pts[i]+d*n_ri
            # 方向 t_ri。解 A + s*t_li = B + u*t_ri。
            nv1, nv2 = norms[li], norms[ri]
            ax, az = pts[li][0] + nv1[0] * d, pts[li][1] + nv1[1] * d
            bx, bz = pts[i][0] + nv2[0] * d, pts[i][1] + nv2[1] * d
            dx1 = pts[li + 1][0] - pts[li][0]
            dz1 = pts[li + 1][1] - pts[li][1]
            dx2 = pts[ri + 1][0] - pts[ri][0]
            dz2 = pts[ri + 1][1] - pts[ri][1]
            det = dx1 * (-dz2) - (-dx2) * dz1   # cross(t1, t2) 的 z 分量
            if abs(det) < 1e-9:
                # 近平行：bevel 中点，别让 miter 飞出去
                mx = (ax + bx) / 2
                mz = (az + bz) / 2
            else:
                s = ((bx - ax) * (-dz2) - (bz - az) * (-dx2)) / det
                mx, mz = ax + dx1 * s, az + dz1 * s
                # miter 限幅：交点离原顶点太远 = 尖角，退化成 bevel
                if math.hypot(mx - pts[i][0], mz - pts[i][1]) > 2.5 * d:
                    mx, mz = (ax + bx) / 2, (az + bz) / 2
            # ★ 前进性检查（Clipper 处理自交的最简近似）：凹湾曲率半径
            # 小于偏移距离时，等距线在数学上自交出现尖点，目标点会跳到
            # 人身后，pursuit 从此原地打转（急湾离线 240 段扫出 2226°）。
            # 窗口内相邻 offset 点必须沿原折线前进方向单调推进，倒退的
            # 点 clamp 到"贴着前点沿原方向半格"，等距线在窄处剪断重接。
            # （i=0 是窗口端点，没有前点，跳过。）
            if out and i > 0:
                qx, qz = out[-1]
                fwd = (pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
                L = math.hypot(*fwd)
                if L > 1e-6:
                    fx, fz = fwd[0] / L, fwd[1] / L
                    if (mx - qx) * fx + (mz - qz) * fz < 0.0:
                        mx, mz = qx + fx * 0.5, qz + fz * 0.5
            out.append((mx, mz))
        return out if len(out) >= 2 else None

    # ------------------------------------------------------------ 报告
    def summary(self) -> str:
        name = {"gather": "收集资源", "approach": "走向海岸",
                "coast": "沿海定距巡线", "settled": "探路完成"}.get(self.phase,
                                                                self.phase)
        if self.phase == "coast":
            turn = "逆时针" if self.side == -1 else "顺时针"
            t = self.target_dist()
            return (f"{name} · 锁定{turn} · 保持离岸 "
                    f"{max(COAST_BAND_LO + 1.0, t - 4.0):.0f}~{t + 6.0:.0f} 格"
                    f"（目标 {t}，实测 {self.last_dist}）/ 已走 {self.lap_dist:.0f} 格"
                    f" / 累计转角 {math.degrees(self.sweep):.0f}°"
                    f" / 完成 {self.laps} 圈")
        return name


def _coast_tangent(sea_center: float, side: int) -> float:
    """切线 = 海的法线 ±90°。side 一世不变。"""
    return (sea_center + side * math.pi / 2) % (2 * math.pi)


# drive 和 skills 共享同一个实例
MODE = Mode()
