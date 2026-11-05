"""技能层：把「意图」翻译成动作序列。

为什么不让 LLM 直接输出坐标：
    模型会在关键时刻编一个走不到的点，或者把 gcd 算错。让它输出
    「采 6 根草」这种意图，由这里负责找目标、绕路、卡住重试，
    模型的错误就只影响"想做什么"，不影响"能不能做到"。

每个技能都是普通函数，内部用 ctx.act 下发指令。技能运行期间会不断
调用 ctx.reflex() 让位给反射层——反射层一旦接管就抛 Interrupted，
整条序列作废，由上层重新规划。这是"活着"比"完成任务"优先级更高的实现方式。
"""

from __future__ import annotations

import math
import random
import time
from pathlib import Path

import knowledge
import recipes
import strategy
from fog import TILE_SIZE, Fog
from world import World, dist
from worldmap import REVEAL, WorldMap

SKILLS: dict[str, object] = {}

# 探图成果的存档路径。热重启（改代码触发的内核重启）会清掉内存里的
# explored/resource 记忆，角色就"忘了自己探过哪"、从头扫——落盘后重启也能接着扫。
ROOT = Path(__file__).resolve().parent.parent
WORLDMAP_STATE = ROOT / "logs" / "worldmap_state.json"

# 往返扫描的单列长度（段数）：扫满这么多段（×leg≈14 格）就折返横移。
# 6 段≈84 格时折返太频繁，一到 84 格就横移换列，"往前走"这件事老是打断，
# 半天走不出一个 biome（真机第 2 世走了 300+ 格还在森林里，一块石头都没见）。
# 10 段≈140 格：走得更远才折返，更容易一头撞到海岸线（撞到就自动转
# 沿海绕圈——那才是"沿地图边缘画大圈"）。撞海不会丢：goto 失败会记 blocked
# 并切 coastal，折返逻辑自动让位。
SCAN_LEN = 10

# 远征长度（段数）：没见过海时，强制沿同一方向连续走这么多段再考虑换向。
# 起因：worldmap_state.json 是**跨世累积**的（真机已有 14064 个已探格子），
# 新一开局周围全被标成"已探"，freshness 恒为 0，于是 _heading 每段都走
# "掉头 + 横移"分支——自检报告实测 64 次 explore 只在 160×114 的小块里
# 打转，965 格路程只推进 33 格（效率 3.4%）。没见过海时探图记忆不可信，
# 就别问"探过没"，一路走出去撞到海岸自然切沿海绕。
#
# ★ 13→36（≈500 格）：12 段只有 168 格，真机第 4 世的铁证是——
#   总路程 3322 格、净位移 193 格（推进效率 5.8%），17 次 >120° 大掉头。
#   它每次都走满 168 格就 180° 原路退回，把刚探过的地带又走一遍，
#   于是整世都在 150×200 的同一块地里来回穿越（用户看到的"走一段又回去"）。
#   走到海为止不是"走一段"的事：DS 大陆半径常超 200 格，射线必须够长。
EXPEDITION_LEN = 36

# 远征射线走满 EXPEDITION_LEN 仍没见到海时，横移这么多格换一条平行线继续
# **同方向**推进（不是掉头）。掉头会让路径与原路重合 100%，横移则是新地带。
EXPEDITION_SHIFT = REVEAL * 2

# 放置型建筑：造完**不进背包**，而是在附近生成一个场景实体。
# 此前 craft 只把 campfire/firepit 当建筑（判"火点着了没"），其余全用
# `count(name) > 0` 判定——而一本、二本、锅、冰箱、箱子、农田永远是
# count==0，于是每造一次就被判"没造出来"，drive 再来一次，材料反复烧，
# tech_rank 永远起不来。这就是"死磕一本"死死卡住的底层原因。
#
# 注意配方名 ≠ prefab 名：科技机器的配方叫 researchlab，场景里那个实体
# 叫 sciencemachine；二本的配方叫 researchlab2，实体叫 alchemymachine。
PLACEABLE = {
    "campfire": "campfire",
    "firepit": "firepit",
    "researchlab": "sciencemachine",
    "researchlab2": "alchemymachine",
    "cookpot": "cookpot",
    "icebox": "icebox",
    "treasurechest": "treasurechest",
    "tent": "tent",
    "pighouse": "pighouse",
    "birdcage": "birdcage",
}

# 台词最小间隔（秒）。用户反馈：小人每条决策都冒一句台词，像跑马灯刷屏，
# 但台词本身没问题，是"频率"有问题。台词该在状态变化时（造出东西/逃跑/
# 生火/濒死）才说，不是每个动作都说。这里做兜底节流：不管哪条路径调 say，
# 25 秒内最多一句，日常采集/探索自然安静下来。
SAY_MIN_INTERVAL = 25.0


def skill(fn):
    SKILLS[fn.__name__] = fn
    return fn


class Interrupted(Exception):
    """反射层接管，当前计划作废。"""


class Ctx:
    """技能执行上下文：读世界、下指令、说话、让位。"""

    def __init__(self, bridge, persona, memory) -> None:
        self.b = bridge
        self.persona = persona
        self.memory = memory
        self.world: World | None = None
        self.trail: list[tuple[float, float]] = []
        self.home: tuple[float, float] | None = None
        # 最近去过的目标点。没有这个，探图会在两个点之间来回横跳：
        # 打分只惩罚"离走过的路远"，不区分"刚从那回来"。
        self.recent_targets: list[tuple[float, float]] = []
        # 走不通的方向（弧度）。海边、密林边缘都会让 goto 失败，
        # 记下来下次打分时避开，AI 就会自己沿着障碍的切线绕——
        # 这就是"沿着海岸线把图探完"的实现方式，不需要真懂地形。
        self.blocked: list[float] = []
        # 连续撞墙次数。困在海岸凹角/半岛尖时，四面八方都是海，光靠
        # 打分避让走不出来——达到阈值就强制回撤内陆（朝 home），
        # 而不是继续往边角里钻。"看不到边角"的根子就是缺这一手。
        self.stuck_streak = 0
        # 沿海绕圈（探索主策略）：撞到海后，贴海岸走一整圈，摸清大陆轮廓。
        # coast_walk = 沿海走的切线方向（弧度）；coast_start = 开始绕圈的位置，
        # 走回它附近 = 一圈闭合；coast_dist = 累计绕行距离（走够远才可能闭合）。
        self.coast_walk: float | None = None
        self.coast_start: tuple[float, float] | None = None
        self.coast_dist = 0.0
        # 绕行旋向：-1 = 海在右手边（逆时针），+1 = 海在左手边（顺时针）。
        # 只在第一次见到海时按当时的朝向定一次，之后绝不翻转——否则切线
        # 会差 180°，人沿着海岸走一段就被拽回去重走一遍。
        self.coast_side = -1
        # 刚逃离的危险方位。逃开不等于安全：探索挑方向时如果又朝那边走，
        # 就是"跑一段、被追上、再跑一段"——血就是这么一格一格磨掉的。
        # 用"还剩几段路"计数而不是时间戳，离线模拟里时钟不走。
        self.danger: tuple[float, float] | None = None
        self.danger_legs = 0
        # 上一段走的朝向。挑方向时给它加权，让连续几段大致同向，
        # 而不是每四秒重摇一次、走出锯齿线在原地打转。
        self.last_heading: float | None = None
        # 往返扫描（割草机式覆盖）：内陆探索不再"原路折返"，而是持续扫一列、
        # 到头横移一列、反向再扫，把整片区域铺满。没有它，角色每次都是一条
        # 直线穿到海边再绕一圈，地图中间的大片内陆永远扫不到。
        # scan_dir = 扫描方向；scan_shift = 横移方向（垂直扫描轴）；横移步长 =
        # 2×视野宽，保证相邻两列扫描带不露缝（视野半径 20，两列中心距 40）。
        self.scan_dir: float | None = None
        # 横移的**绝对方向**（世界坐标里的固定角度，如"北"）。第一次折返时定，
        # 之后固定不变——保证 Z 字形往同一侧推进。不能存"相对扫描轴的侧向"
        # （+1/-1），因为扫描轴每次折返都反转，相对侧向会跟着翻，横移就
        # 变成"北、南、北、南"来回，覆盖退化成一条线。
        self.scan_shift: float | None = None
        self.scan_shift_remain = 0.0
        # 当前扫描列已走的段数。扫满 SCAN_LEN 段就折返横移——光靠"前方已探"
        # 触发折返不够：单一大陆上角色扫到头是海（撞墙转沿海绕），内陆
        # "前方已探"很少发生，扫满一定长度主动折返才能铺开成"面"。
        self.scan_legs = 0
        # 见过海岸线没有。没见过的时候探索不该折返——割草机式来回扫是把
        # 时间花在"已经探过的草原"上，而石头/金子都在别的 biome 里。
        # 真机第 2 世：走了 300+ 格、砍了 7 个木头，视野里一块石头都没有，
        # 因为一直在一片森林里横着扫。必须先"走出去"到海岸，再沿海绕圈
        # 遍历所有 biome（那才是用户要的"沿地图边缘画大圈"）。
        self.sea_seen = False
        # ★ 远征射线：没见过海时锁定的推进方向（弧度）。设了它，_heading
        # 就不再每段重摇 12 方向——那是"走一段拐个弯、走一段又回头"的根。
        # 只有撞墙（真过不去）、危险、或走满预算才解锁。
        self.expedition: float | None = None
        self.expedition_legs = 0
        # 远征被中途打断（保命/天黑）后，冷却几轮内不重新起远征，
        # 避免"刚起步就被打断→再起步→再被打断"的抖动。
        self.expedition_cooldown = 0
        # 世界地图记忆：哪片区域有什么资源、哪些采空了。这是
        # "缺石头去矿区、缺树枝去树林"的基础——没有它，AI 只会走到哪采到哪。
        self.map = WorldMap()
        # 读回上次的探图成果（热重启不丢）。存档坏/没有就空手开始。
        self.map.load(WORLDMAP_STATE)
        self._map_save_at = 0.0
        # ★ 引擎迷雾栅格（fog.json）。这是"看还有哪块黑"的唯一依据：
        # 它来自 Map 的 explored 位图，不是我们按视野半径估算的 explored 集合。
        # 拿不到（老 mod / 主菜单 / 游戏没跑）就是 None，探索自动退回旧策略。
        self.fog = Fog(getattr(bridge, "root", None))
        self._fog_load_at = 0.0
        # 锁定的 frontier 目标（世界坐标）。同一个目标连走几段，不在相邻格
        # 之间来回抖——这就是用户要的"一口气绕到底"。
        self.fog_target: tuple[float, float] | None = None
        self.fog_legs = 0
        # 这块大陆的连通区域里已经没有未探边界了。这时再"探索"就是沿海岸
        # 空转，应该去做别的（找资源/建家/补科技）。
        self.fog_done = False
        self.utterances: list[str] = []
        self.stats = {"acts": 0, "ok": 0, "fail": 0}
        self._last_flee = 0.0
        self._last_eat = 0.0
        self._last_say = 0.0
        # 死亡闸门。真机踩过：小人 hp=0 死了，mod 的 pickup 对尸体照样回
        # "成功"，技能内层循环（collect/_pickup_kind 最多 6×4 轮）就一直
        # 重发同一句 pickup，主循环的死亡检测根本没机会跑，内核卡死几十分钟
        # （probe_log 里 seq 49436~49450 全是"拾取 twigs 成功：距离 4.8"）。
        # 一旦 refresh 看出 hp<=0 就置位，act 直接拒发、循环体自然退出。
        self.dead = False
        # 可注入的休眠。真机是 time.sleep，离线模拟时换成空函数，
        # 否则跑一天游戏要等一天真实时间。
        self._sleep = time.sleep

    # ---------- 世界 ----------

    def refresh(self, force: bool = False) -> World | None:
        w = World(self.b.read_state(force=force))
        self.world = w if w else None
        if w:
            # 死亡闸门：一看到 hp<=0 就置位，让所有技能内层循环立刻退出来，
            # 把控制权交回 kernel 主循环（那里才有死亡信封/重试流程）。
            # 复位只在真的复活时发生（hp>0），否则尸体状态会一直按着闸门。
            self.dead = float(w.hp or 0) <= 0
            # 顺手把视野里的资源记进地图。每次采样都记，set 去重，
            # 探过的区域越多，地图越全，缺料时导航越准。
            self.map.observe(w)
            # 每隔 30 秒把探图成果落一次盘，热重启不丢。不每 0.4 秒写——
            # 写 JSON 是毫秒级但架不住频率，节流一下。
            now = time.monotonic()
            if now - self._map_save_at > 30.0:
                self.map.save(WORLDMAP_STATE)
                self._map_save_at = now
        return self.world

    # ---------- 表达 ----------

    def say(self, text: str, force: bool = False) -> None:
        if not text:
            return
        now = time.monotonic()
        # 节流：日常动作别一句接一句地刷。force=True 留给真正关键的时刻
        # （开局、濒死）突破间隔，其余一律 25 秒内最多一句。
        if not force and now - self._last_say < SAY_MIN_INTERVAL:
            return
        self._last_say = now
        self.utterances.append(text)
        print(f"  「{text}」", flush=True)
        w = self.world
        if w:
            self.memory.event("say", text, w.day)

    # ---------- 指令 ----------

    def act(self, cmd: str, wait: float = 1.5, **fields) -> tuple[bool, str]:
        # 死了就别再发指令了。mod 侧对尸体往往仍回"成功"（它只验证动作
        # 排进了队列，不验证真的生效），一发就"成功"、循环就不肯退。
        if self.dead:
            return False, "已经死了，不再发指令"
        c = self.b.send(cmd, **fields)
        t0 = time.monotonic()
        self.stats["acts"] += 1
        while True:
            if time.monotonic() - t0 > wait:
                return False, "无回执（游戏可能卡住或已暂停）"
            ack = self.b.read_ack()
            if ack and ack[0] == c.seq:
                ok = ack[1] == "ok"
                self.stats["ok" if ok else "fail"] += 1
                return ok, ack[2]
            self._sleep(0.04)

    def wait(self, secs: float, check: bool = True) -> None:
        """可中断等待。按固定步数走，不依赖墙上时钟——
        否则休眠被换掉之后（离线模拟）会变成空转死循环。"""
        for _ in range(max(1, int(secs / 0.25))):
            self._sleep(0.25)
            if check:
                w = self.refresh()
                if w:
                    self.reflex(w)

    # ---------- 反射层 ----------

    def reflex(self, w: World) -> bool:
        """危险动作插队。返回 True 表示做过干预。

        只有两条规则，因为这两条不需要思考：
          1. 血少 + 身边有敌人 → 转身跑（不是"规划逃跑"，是立刻跑）
          2. 饿到灾难线 + 背包有吃的 → 立刻吃
        天黑没光不在这里处理：造火需要材料，属于需要规划的事，交给 brain。
        """
        now = time.monotonic()

        # 半径 18 与 arbiter.THREAT_RADIUS 同源。快 10 格/秒的东西在
        # 0.4s 采样滞后里能闭 4 格，9 格的圈看见它时它已经到脸上了。
        t = w.nearest_threat(18.0)
        if t is not None:
            spd = w.hostile_speed(t)
            fast = spd is None or spd > knowledge.player_speed()
            # 快速威胁：无视血量门和墙钟冷却。血量门 0.55 对 hound 是
            # 死人门槛——它每 2 秒咬 20，第一口之后你还有 0.87，等门开
            # 已经被咬到 0.4。冷却用墙钟在模拟器里（sleep 被替换）也永远
            # 不生效，等于没有。跑不过的东西在场，逃就是唯一正确动作。
            slow_ok = (w.hp < self.persona.get("flee_hp", 0.5)
                       and now - self._last_flee > 7.0)
            # 再入保护：flee 内部的 goto 会回调 reflex，不挡住就是
            # reflex→flee→goto→reflex→flee……一次逃跑递归上千层，
            # 每层还各发一条指令。已经在逃就让 flee 自己跑完。
            if (fast or slow_ok) and not getattr(self, "_fleeing", False):
                self._last_flee = now
                self.memory.event("flee", f"被 {t.get('prefab')} 威胁，血量 {w.hp:.0%}", w.day)
                # 直接交给 flee 技能做“多段变向拉开”，而不是单段直线。
                # 旧版这里只反向走 18 格——rook 16 格/秒，两秒不到就追平，
                # 然后反射层交还控制权继续采草。日志里那局就是 40%→10%→0%。
                flee(self)
                raise Interrupted(f"被 {t.get('prefab')} 威胁")

        if w.hunger < self.persona.get("panic_hunger", 0.28) and w.bag_food():
            if now - self._last_eat > 5.0:
                self._last_eat = now
                self.say(self.persona.line("hungry"))
                self.act("eat", kind="any", wait=2.5)
                return True

        return False

    # ---------- 移动 ----------

    def goto(self, x: float, z: float, timeout: float = 10.0,
             arrive: float = 2.0) -> tuple[bool, str]:
        target = (float(x), float(z))
        self.recent_targets.append(target)
        if len(self.recent_targets) > 4:
            self.recent_targets.pop(0)
        ok, detail = self.act("goto", x=round(target[0], 1), z=round(target[1], 1))
        if not ok:
            return False, detail

        t0 = time.monotonic()
        # hist 只收"新快照"：(state_ts, x, z)
        hist: list[tuple[float, float, float]] = []
        last_ts = None
        fresh_at = time.monotonic()
        for _ in range(int(timeout / 0.3) + 2):
            if time.monotonic() - t0 > timeout:
                return False, "走不到（超时）"
            self._sleep(0.3)
            w = self.refresh()
            if not w:
                continue
            if dist(w.pos, target) <= arrive:
                self.trail.append(w.pos)
                return True, f"抵达({target[0]:.0f},{target[1]:.0f})"

            self.reflex(w)

            # 卡住判定必须按"状态快照"数，不能按采样次数数。
            # 旧版 0.3 秒轮询一次，而 state.json 每 0.4 秒才写一次：
            # 同一份快照被数了三四遍，1.2 秒就凑满"2.4 秒没动"，
            # 真机上就是走两步自己停下、嘴上说"我的腿在动，人没动"。
            # 现在只有 ts 变了才算一份新样本。
            if w.ts == last_ts:
                if time.monotonic() - fresh_at > 4.0:
                    return False, "状态不更新（游戏可能暂停或卡死）"
                continue
            last_ts = w.ts
            fresh_at = time.monotonic()
            hist.append((float(w.ts), *w.pos))
            hist = [h for h in hist if w.ts - h[0] <= 3.0]
            if len(hist) >= 3 and (hist[-1][0] - hist[0][0]) >= 2.0:
                if dist((hist[0][1], hist[0][2]), w.pos) < 1.0:
                    self.act("stop", wait=0.5)
                    self.say(self.persona.line("stuck"))
                    return False, "卡住"
        return False, "走不到（步数用尽）"


# ---------------------------------------------------------------- 技能

@skill
def gather(ctx: Ctx, product: str = "cutgrass", target: int = 6,
           radius: float = 16.0) -> tuple[bool, str]:
    """采到 target 个为止。

    找不到时的顺序很关键：**先放大搜索半径，最后才是走一段**。
    真机上走一段要十几秒（goto 超时 9 秒 + 沿途捡东西），
    二十四次循环就能把一个决策卡五分钟——表现出来就是"AI 站着不动"。
    而扩大半径只是让游戏多查几个实体，几十毫秒就有结果。
    """
    w = ctx.refresh()
    if w and w.count(product) >= target:
        # "已够"秒返回这条路径以前不 reflex：花瓣采够 6 朵后 gather 每次
        # 都秒返回 True，kernel 下一轮又因理智还低再产出 gather(petals)，
        # 形成"采→已够→再采"的每秒一轮空转，期间 threat（hound）贴脸
        # 也没人让位（第 9 次死亡 combat/hound，D10 采花被咬死）。补上让位。
        ctx.reflex(w)
        return True, f"{product} 已够（{w.count(product)}）"

    # 最多 4 轮。找不到时不再"原地放大半径"（那是旧毛病：半径 61 内没有
    # 可采集的 berries 刷屏，人一步不动），而是先查地图——知道更远的地方有，
    # 就导航过去；地图里也没有（没见过 / 都采空了），才探索新区域。
    for i in range(4):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        if w.count(product) >= target:
            ctx.reflex(w)
            return True, f"{product} 已够（{w.count(product)}）"
        if w.is_full:
            ctx.say(ctx.persona.line("bag_full"))
            return False, "背包满"

        # 附近没有可采的（ready=true 的都秃了）→ 把这片标记耗尽，
        # 再决定下一步去哪。资源不是无限的，采完就该换地方。
        if not w.pickables(product):
            for e in w.entities:
                if e.get("product") == product:
                    ctx.map.mark_depleted(float(e.get("x") or 0), float(e.get("z") or 0))
            dest = ctx.map.find(product, w.pos, max_dist=200.0)
            if dest is not None and dist(dest, w.pos) > 6:
                # 地图里记得更远的地方有 → 直接走过去采，不再原地放大半径
                ok2, _ = ctx.goto(dest[0], dest[1], timeout=14.0, arrive=5.0)
                if not ok2:
                    ctx.map.mark_depleted(dest[0], dest[1])
                continue
            # 地图里没有（没见过，或见过的都采空了）→ 探索新区域，边走边记
            explore(ctx, legs=1)
            continue

        r = min(40.0, radius + 9 * i)   # 14 → 23 → 32 → 40（封顶）
        before = w.count(product)
        ok, detail = ctx.act("gather", kind=product, radius=r, wait=2.0)
        if not ok:
            # 竞态：刚才 pickables 非空，但发指令时被采秃/够不着。
            # 走地图导航兜底；地图也没有才在第 4 轮换地方。
            dest = ctx.map.find(product, w.pos, max_dist=200.0)
            if dest is not None and dist(dest, w.pos) > 6:
                ok2, _ = ctx.goto(dest[0], dest[1], timeout=14.0, arrive=5.0)
                if not ok2:
                    ctx.map.mark_depleted(dest[0], dest[1])
                continue
            if i >= 3:
                explore(ctx, legs=1)
            continue
        # 指令"已受理"不等于东西到手：目标可能在四十格开外，要先走过去再采。
        # 之前固定等 3 秒就重发下一条，人到不了、数量不涨、六轮全空转，
        # 最后报"超时"——真机上表现为"一直在采，背包不增加"。
        # 现在按"数量有没有涨"来等。
        got = False
        for _ in range(22):          # 最多约 13 秒，够走到 60 格外再采一次
            ctx._sleep(0.6)
            w2 = ctx.refresh(force=True)
            # 等采集的这十几秒里角色站着不动，是猎犬贴脸的空窗——之前这里
            # 只 refresh 不 reflex，hound 咬到脸上了也不跑（第 7 次死亡 D4：
            # 濒死采浆果时被猎犬带走）。补上让位，威胁在场立刻逃。
            if w2:
                ctx.reflex(w2)
            if w2 and w2.count(product) > before:
                got = True
                break
        # 顺手捡地上的东西。采浆果的路上有燧石就该弯腰——斧头就等着这颗燧石。
        # 但只捡**掉落的**，不去采植物：采植物会另起一条 gather 指令，
        # 把外面这个循环的目标挤掉。
        _pickup_nearby(ctx, limit=1, food=False)
        if not got:
            ctx.wait(0.4)
            continue
    return False, f"采 {product} 超时"


def _torch_conflict(w: World) -> str | None:
    """举着火把且非白天时，手上没有工具位，返回冲突原因；否则 None。

    火把占了手（equipped 槽）。这时候换斧头/镐子/锤子/武器，等于把光扔了——
    夜里直接送死。真人绝不会这么做：天黑前要么先找好安全点，要么宁可
    不干这趟活。所有需要"手持工具"的技能（chop/mine/hammer/fight）开工前
    都要过这一道闸。
    """
    # 只有真正的夜晚才需要护住手里的光。旧版用 `not is_day`（含 dusk），
    # 黄昏天还没黑、光本来就无用，误举的火把反而会把砍树/挖矿全挡住。
    if w is not None and w.equipped == "torch" and w.is_night:
        return "夜里举着火把，换工具会丢光"
    return None


@skill
def chop(ctx: Ctx, target: int = 4, radius: float = 16.0) -> tuple[bool, str]:
    """砍到 target 个木头。没有斧头就先造。

    一条 chop 指令 = mod 侧连挥整棵树（每 0.55s 一斧）。
    之前是一条指令一斧、Python 等 1.7s 再发下一条，15 斧的树要 30 秒；
    现在等树倒就行，15 斧约 9 秒。等待时长按树的剩余工作量估算，
    砍倒后地上的原木要捡——树倒掉落的是地面物品，不会自己进背包。
    """
    fails = 0
    for _ in range(32):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        if _torch_conflict(w):
            return False, f"{_torch_conflict(w)}，先不砍树"
        if w.count("log") >= target:
            _pickup_nearby(ctx)
            if w.count("log") >= target:
                return True, f"木头 {w.count('log')}"
        if not w.trees():
            explore(ctx, legs=1)
            continue

        if w.count("axe") == 0 and w.equipped != "axe":
            if w.count("twigs") < 1 or w.count("flint") < 1:
                return False, "缺少做斧头的材料（树枝/燧石）"
            ok, _ = ctx.act("craft", name="axe")
            if ok:
                ctx.act("equip", name="axe")
                ctx.say(ctx.persona.line("craft"))

        work = int(w.trees()[0].get("work") or 5)
        ok, detail = ctx.act("chop", radius=radius)
        if not ok:
            # "半径内没有可砍的树"不是失败，是"看得见但够不着"——
            # 之前把它当失败累计，三次就放弃，于是木头永远凑不齐，
            # 整条科技链（4 木 + 12 木）从第一步就断掉。
            # 正确反应是走过去，而不是把这次当成"砍不动"。
            if "没有可砍" in str(detail) or "没有树" in str(detail):
                trees = w.trees()
                if trees:
                    t = trees[0]
                    ctx.goto(float(t.get("x") or 0), float(t.get("z") or 0),
                             timeout=12.0, arrive=3.0)
                    continue
            # 单次失败很常见：树在晃、走位被打断、斧头刚好挥空。
            fails += 1
            if fails >= 3:
                return False, detail
            ctx.wait(1.2)
            continue
        fails = 0
        # 连挥 = mod 侧任务链（每 0.55s 一斧）。轮询等待，树一倒就走，
        # 不盲等也不一刀一问。判定"倒没倒"看原地还有没有带工作量的树。
        tree = w.trees()[0]
        tx, tz = float(tree.get("x") or 0), float(tree.get("z") or 0)
        deadline = min(24.0, 2.0 + 0.65 * work)
        waited = 0.0
        while waited < deadline:
            ctx._sleep(0.6)
            waited += 0.6
            w2 = ctx.refresh(force=True)
            if w2 is None:
                break
            still_there = any(
                (e.get("work") or 0) > 0
                and abs(float(e.get("x") or 0) - tx) < 1.5
                and abs(float(e.get("z") or 0) - tz) < 1.5
                for e in w2.entities)
            if not still_there:
                break
        # 树倒后原木掉在地上，不会自己进背包——必须弯腰捡。
        # 专门捡 log 捡干净（掉得远/多也不会漏），再顺手捡其他杂料。
        _pickup_kind(ctx, "log")
        _pickup_nearby(ctx, limit=4, food=False)
    return False, "砍树超时"


def _sea_center(sea_dirs: list[int]) -> float | None:
    """海方向的平均方位（弧度，处理角度环绕）。无海返回 None。

    数据来自 mod 的地形采样（GetTileAtPoint == GROUND.IMPASSABLE），是
    "看得见地形"的唯一真实来源。没有它时，沿海绕只能靠"撞墙"反推，而撞墙
    也可能是撞树/石头——切线方向于是跑偏（用户看到的"顺着海岸走却折返向下"）。
    """
    if not sea_dirs:
        return None
    sx = sum(math.cos(math.radians(a)) for a in sea_dirs)
    sz = sum(math.sin(math.radians(a)) for a in sea_dirs)
    return math.atan2(sz, sx)


def _angle_diff(a: float, b: float) -> float:
    """两个方位角的最小夹角（0~pi）。"""
    return abs((a - b + math.pi) % (2 * math.pi) - math.pi)


def _sea_span(sea_dirs: list[int]) -> float:
    """海方向覆盖的角跨度（0~360°）。

    **不能用"海方向个数"判岬角**：站在正常海岸线上，8 格内看到一整片海是
    常态——`sea` 一次亮 8 个连续方向（如 195~300），跨度只有 105°。
    旧版 `len(sea_dirs) >= 8` 就判"三面环海"，于是把 coast_walk 直接设成
    海的反方向（180° 掉头）退向内陆。真机轨迹里 coast 从 285° 一夜跳到
    120°、人立刻原路往回走，就是这么来的。
    真正的岬角是"陆地只占很窄一条"：海跨度 > 210°（陆地 < 150°）。
    """
    if len(sea_dirs) < 2:
        return 0.0
    a = sorted(math.radians(x) % (2 * math.pi) for x in sea_dirs)
    n = len(a)
    gaps = [(a[(i + 1) % n] - a[i]) % (2 * math.pi) for i in range(n)]
    return math.degrees(2 * math.pi - max(gaps))


def _coast_tangent(sea_center: float, side: int) -> float:
    """沿海切线 = 海中心 ± 90°。side=-1 海在右（逆时针），+1 海在左。"""
    return (sea_center + side * math.pi / 2) % (2 * math.pi)


def _tune_coast(ctx: "Ctx", sea_center: float) -> None:
    """按"海始终在同一侧"更新沿海切线。

    ★ 关键：切线 = 海中心 **±90°**，符号由 ctx.coast_side 固定，只在第一次
    见到海时按当前朝向定一次，之后绝不翻转。旧版写死 -90°（只支持逆时针、
    海在右侧），角色一旦顺时针绕（海在左），切线就差了整整 180°——每段都
    被拽向反方向、撞墙、再拽，于是"走到某处又沿原路回来"。
    真机铁证：方向 112° 稳定走了 6 段后撞墙，下一段直接变成 285°，
    173° 反向，把刚走过的 90 格重走了一遍。

    另外拒绝噪声：sea 是 8 格瞬时采样，某次可能只看到身后的内陆湖，
    _sea_center 算出的切线凭空跳 180°。夹角 >120° 一律丢掉，
    剩下的限幅每段最多 60°。
    """
    if ctx.coast_walk is None:
        minus = _coast_tangent(sea_center, -1)
        plus = _coast_tangent(sea_center, +1)
        if ctx.last_heading is not None:
            # 上一段朝哪边，就选那条更顺的切线——等于"保持原来的绕行旋向"。
            ctx.coast_side = (-1 if _angle_diff(minus, ctx.last_heading)
                              <= _angle_diff(plus, ctx.last_heading) else 1)
        ctx.coast_walk = _coast_tangent(sea_center, ctx.coast_side)
        return
    tangent = _coast_tangent(sea_center, ctx.coast_side)
    d = (tangent - ctx.coast_walk + math.pi) % (2 * math.pi) - math.pi
    if abs(d) > 2.1:              # >120°：背后有海/内陆湖，不是拐弯
        return
    d = max(-math.pi / 3, min(math.pi / 3, d))
    ctx.coast_walk = (ctx.coast_walk + 0.35 * d) % (2 * math.pi)


def _fog_step(ctx: Ctx, w: World, fog: Fog,
              leg: float) -> tuple[float, float] | None:
    """朝最近的一块"迷雾边界"走一段；没有边界了返回 None。

    边界（frontier）= 未探明、但紧挨着已探明陆地的格子。只认这种格子，
    深海里的未探格永远不会被选中。目标一旦锁定就连走几段，不在相邻格
    之间来回抖——这是"一口气绕到底"和"走一段又回去"的分水岭。
    """
    px, pz = w.pos
    # route_step 每段重算，但它是**确定性**的 BFS：位图没变、位置没变，
    # 结果就不变。所以不需要"锁目标"也不会抖——锁反而会锁在一条被海
    # 挡死的路上。位图 5 秒才刷新一次，这段时间里它走的就是同一条路。
    hit = fog.route_step(px, pz)
    if hit is None:
        return None
    wx, wz, _d = hit
    ctx.fog_target = (wx, wz)
    ctx.fog_legs += 1
    ang = math.atan2(wz - pz, wx - px)
    ctx.last_heading = ang
    return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)


def _heading(ctx: Ctx, w: World, leg: float) -> tuple[float, float]:
    """挑方向：既要有新鲜度，也要有东西可捡。

    两条经验都是用血换的：
      1. 只看"没去过"会让它一路走进空地，越走越荒。所以把视野内的实体密度算进去。
      2. 十二向打分很容易平手（周围什么都没有时，每个方向都一样新），
         平手时如果按索引取第一个，它就永远朝正东走成一条直线——
         模拟里它就这样一路走到坐标 (504,-98) 然后饿死。
         所以平手要随机，而且离出发点太远必须往回走。
    """
    px, pz = w.pos
    if ctx.home is None:
        ctx.home = (px, pz)

    hx, hz = ctx.home
    away = math.hypot(px - hx, pz - hz)

    # 沿海绕圈时，离家远是正常的（绕大陆一整圈本来就要走远）。但**连续撞墙**
    # 不是——海岸拐弯是偶发撞一下，半岛尖/凹角是三面海、绕不过去、连撞。
    # 所以 stuck_streak（连续撞墙）回撤在沿海绕时也必须生效：脱离沿海绕，
    # 回撤内陆绕过这个尖角，再重新沿海绕。上一版把这条在沿海绕时关掉了，
    # 结果角色在半岛尖端反复撞海、卡死不动。
    coastal = ctx.coast_walk is not None

    # 连续撞墙太多次 = 困在海岸边角/死角，四面八方都是海。别再按 novelty
    # 打分往边角里钻，直接回撤内陆，走出去再重新探（或重新沿海绕）。
    if ctx.stuck_streak >= 3:
        # 先把上一段的朝向存下来，下面 ctx.scan_dir 会被清空。
        prev_dir = ctx.scan_dir if ctx.scan_dir is not None else (
            ctx.last_heading if ctx.last_heading is not None else 0.0)
        if coastal:
            ctx.coast_walk = None
            ctx.coast_start = None
            ctx.coast_dist = 0.0
        ctx.scan_dir = None  # 卡死打乱了扫描轴，重新选
        ctx.scan_shift = None
        # 计数器必须清零。以前没清，一旦连续撞 3 次，之后每一段都走这个分支
        # ——真机第 2 世一路往北推了 247 格，就在这儿被拖回开局点附近，
        # 前面探的全白费（"走两步回撤一步"的元凶之一）。
        ctx.stuck_streak = 0
        # 还没见过海的探索期：撞墙就**固定顺时针转 45°**接着走，不要朝
        # home 撤（home 是开局点，走两百格再回撤等于把探过的路重走一遍）。
        # 也不用 freshness 挑"最空"方向——跨世累积的地图里 freshness 全是 0，
        # 挑出来永远是同一个 0°（正东），于是反复撞同一堵墙、原地打转。
        # 固定角度换方向才有系统性，转满一圈总能找到出口。
        if not ctx.sea_seen:
            ctx.scan_dir = (prev_dir + math.pi / 4) % (2 * math.pi)
            ctx.scan_legs = 0
            ctx.last_heading = ctx.scan_dir
            # ★ 远征射线也要跟着转，否则下一段又按老方向撞同一堵墙——
            # 真机第 4 世就是这样在同一个凹角连撞、原地打转。
            ctx.expedition = ctx.scan_dir
            ctx.expedition_legs = 0
            return (px + math.cos(ctx.scan_dir) * leg,
                    pz + math.sin(ctx.scan_dir) * leg)
        ang = math.atan2(hz - pz, hx - px)
        return (px + math.cos(ang) * leg, pz + math.sin(ang) * leg)

    # ★★★ 迷雾导航（最高优先级）：有引擎的探索位图，就不再"猜方向"。
    #
    # 用户的原话："你要沿着海岸线走，而不是瞎猜一个方向。最本质的是看
    # 还有哪些未探明的地方。" 完全正确。而且贴着海岸走有个致命缺陷：
    # 两块大陆之间常常只有一条窄窄的地峡相连，沿这块大陆的海岸绕一圈，
    # 很可能从地峡口旁边擦过去——整块新大陆就再也看不见了。
    #
    # fog.json 每 2 秒刷一次（mod 把 Map 的 explored 降采样成 cell=8 位图）。
    # 这里锁一个 frontier 连走几段把它吃掉，再换下一个：哪块黑补哪块，
    # 连通的陆地一块都漏不了。
    fog = ctx.fog
    if fog is not None:
        now = time.time()
        if now - ctx._fog_load_at >= 2.0:
            ctx._fog_load_at = now
            fog.load()
        if fog.usable(now):
            step = _fog_step(ctx, w, fog, leg)
            ctx.fog_done = step is None
            if step is not None:
                # 迷雾接管时，旧的三套方向状态（远征射线/割草机扫描/沿海
                # 切线）全部作废。留着它们会在下一段和 frontier 抢方向，
                # 又退化成"走一段拐一次"。
                ctx.expedition = None
                ctx.expedition_legs = 0
                ctx.scan_dir = None
                ctx.scan_legs = 0
                ctx.coast_walk = None
                ctx.coast_start = None
                ctx.coast_dist = 0.0
                return step

    # ★★ 远征射线：方向一旦锁定就直着走，不再每段重摇 12 方向。
    #
    # 用户的原话是「资源够了之后就可以坚持很长时间去探图，不会被打断」。
    # 旧版做不到，不是因为没资源，而是因为**每段都在重新做一次方向决策**：
    # 12 个方向每段重摇，动量只给 +12，freshness/novelty/密度一加权，
    # 下一段就能拐 60~180°。再叠加"扫满 12 段强制掉头"，真机第 4 世
    # 总路程 3322 格、净位移 193 格（推进效率 5.8%）、17 次 >120° 掉头，
    # 整世都在同一块 150×200 的地里来回穿越。
    #
    # 真人的开图不是这样：认准一个方向，一路走到撞海，然后沿海绕。
    # 所以这里把"远征"做成一条**射线**：锁定方向、每段只走不选。
    if not coastal and ctx.expedition is not None:
        # 换平行线的那 40 格横移还没走完，先走完再继续同向。
        if ctx.scan_shift_remain > 0 and ctx.scan_shift is not None:
            step = min(leg, ctx.scan_shift_remain)
            ctx.scan_shift_remain -= step
            ctx.last_heading = ctx.scan_shift
            return (px + math.cos(ctx.scan_shift) * step,
                    pz + math.sin(ctx.scan_shift) * step)
        if ctx.expedition_legs >= EXPEDITION_LEN:
            # 一条射线走满还没见到海：横移一条平行线，**同方向**继续推。
            # 绝不掉头——掉头就是把刚走过的路再走一遍（推进效率的直接杀手）。
            ctx.expedition_legs = 0
            f1 = ctx.map.freshness(px, pz, ctx.expedition + math.pi / 2)
            f2 = ctx.map.freshness(px, pz, ctx.expedition - math.pi / 2)
            side = ctx.expedition + (math.pi / 2 if f1 >= f2 else -math.pi / 2)
            ctx.scan_shift = side
            ctx.scan_shift_remain = max(0.0, EXPEDITION_SHIFT - leg)
            ctx.last_heading = side
            return (px + math.cos(side) * leg, pz + math.sin(side) * leg)
        ctx.expedition_legs += 1
        ctx.last_heading = ctx.expedition
        return (px + math.cos(ctx.expedition) * leg,
                pz + math.sin(ctx.expedition) * leg)

    if ctx.expedition_cooldown > 0:
        ctx.expedition_cooldown -= 1

    # ★★ 沿海绕圈：方向已由 coast_walk 锁定，**不再交给 12 方向打分**。
    #
    # 以前贴岸后仍走 12 方向打分：切线只是 +16 的一项奖励，而 freshness×14、
    # novelty（最高 14）、密度×2.5、back_track×30 都在同一个池子里抢。
    # 真机表现就是"贴着海岸走三步，又被'那边没探过'拽进内陆三格，再回来"
    # ——用户说的"深入某地采草、然后回去、走一段又往那里"。
    # 绕圈本身就是一个**方向**问题，不需要每 14 格重新投票：走吧，
    # 拐弯交给上面每段更新一次的 coast_walk（抗噪 + 限幅 + 撞海转 45°）。
    if coastal:
        ctx.last_heading = ctx.coast_walk
        return (px + math.cos(ctx.coast_walk) * leg,
                pz + math.sin(ctx.coast_walk) * leg)

    # 往返扫描（割草机式全覆盖）：内陆探索的主策略。角色持续朝 scan_dir 扫，
    # 扫满 SCAN_LEN 段（或前方已探）就掉头、横移一列（2×视野宽）、反向再扫。
    # 这取代了旧的 "away>90 原路返回 home"——原路返回只会反复扫同一条直线，
    # 覆盖面积是一条带，而不是一个面。这是"往没视野的地方走"的关键。
    if not coastal:
        if ctx.scan_dir is None:
            # 还没开始扫：选"前方最空"的方向作为扫描轴
            best_a, best_f = 0.0, -1.0
            for i in range(8):
                a = i * math.pi / 4
                f = ctx.map.freshness(px, pz, a)
                if f > best_f:
                    best_a, best_f = a, f
            # 平手（跨世地图 freshness 恒 0）时不要永远选到 0° 正东——
            # 那样每世都朝同一个方向出发，撞到同一片海。用一个跟 home 相关
            # 的确定性偏置：起点格坐标的哈希决定初始象限，至少不同局会换向。
            if best_f <= 0.0:
                best_a = (hash((int(px) // 64, int(pz) // 64)) % 8) * math.pi / 4
            ctx.scan_dir = best_a
            ctx.scan_legs = 0
            # ★ 没见过海：把这个方向升格成远征射线，一路走到海岸为止。
            # 见过海之后才启用割草机（那种往返覆盖是为"扫清内陆"服务的，
            # 在还没出过门的时候用它，等于在出生点附近反复犁地）。
            if not ctx.sea_seen and ctx.expedition is None \
                    and ctx.expedition_cooldown <= 0:
                ctx.expedition = best_a
                ctx.expedition_legs = 0
        # 横移阶段：沿垂直方向走完剩余横移距离，再进入下一列扫描
        if ctx.scan_shift_remain > 0 and ctx.scan_shift is not None:
            step = min(leg, ctx.scan_shift_remain)
            ctx.scan_shift_remain -= step
            ctx.last_heading = ctx.scan_shift
            return (px + math.cos(ctx.scan_shift) * step,
                    pz + math.sin(ctx.scan_shift) * step)
        # 扫描阶段：前方还有空白、且这一列没扫满，就继续扫。
        # ★ 远征模式（没见过海）：**无视 freshness、也绝不折返**。
        # 跨世累积的世界地图让 freshness 恒为 0，旧写法于是每 12 段就
        # 掉头 180° + 横移，走出来的是一条来回重合的线——真机第 4 世
        # 净位移只占总路程的 5.8%。没见过海时唯一的目标是"走到海岸"，
        # 走到之前所有"前方探过没"的判断都不可信，一律同向推进。
        # 撞墙（真过不去）由 explore 的失败分支转 45°，那是唯一该换向的时机。
        ctx.scan_legs += 1
        if not ctx.sea_seen:
            ctx.last_heading = ctx.scan_dir
            return (px + math.cos(ctx.scan_dir) * leg,
                    pz + math.sin(ctx.scan_dir) * leg)
        if (ctx.map.freshness(px, pz, ctx.scan_dir) > 0.1
                and ctx.scan_legs < SCAN_LEN):
            ctx.last_heading = ctx.scan_dir
            return (px + math.cos(ctx.scan_dir) * leg,
                    pz + math.sin(ctx.scan_dir) * leg)
        # 这一列扫到头了：掉头 + 横移一列（横移步长 = 2×视野宽，不漏缝）
        ctx.scan_dir = (ctx.scan_dir + math.pi) % (2 * math.pi)
        ctx.scan_legs = 0
        if ctx.scan_shift is None:
            # 第一次折返：确定横移的绝对方向（更空的一侧），之后固定不变。
            f1 = ctx.map.freshness(px, pz, ctx.scan_dir + math.pi / 2)
            f2 = ctx.map.freshness(px, pz, ctx.scan_dir - math.pi / 2)
            ctx.scan_shift = ctx.scan_dir + (math.pi / 2 if f1 >= f2 else -math.pi / 2)
        ctx.scan_shift_remain = REVEAL * 2
        step = min(leg, ctx.scan_shift_remain)
        ctx.scan_shift_remain -= step
        ctx.last_heading = ctx.scan_shift
        return (px + math.cos(ctx.scan_shift) * step,
                pz + math.sin(ctx.scan_shift) * step)

    angles = [i * math.pi / 6 for i in range(12)]
    random.shuffle(angles)

    # 动量奖要"唯一"。12 个方向间隔 30°，旧写法"diff<0.3rad(17°) 都 +12"
    # 在 last_heading 恰好落在两个方向正中（各差 15°）时会让两个方向打平，
    # 平手随机 → 用户看到的"走两步拐个弯"。这里先把每个方向与上一段朝向的
    # 夹角算好，只给**最接近的那一个**全额动量，次近的给零头。
    mom_bonus: dict[float, float] = {}
    if ctx.last_heading is not None:
        ds = sorted(
            ((abs((a - ctx.last_heading + math.pi) % (2 * math.pi) - math.pi), a)
             for a in angles),
            key=lambda t: (t[0], t[1]),
        )
        mom_bonus[ds[0][1]] = 12.0
        for d, a in ds[1:]:
            if d < 0.55:          # 次近（约 31° 内）给个零头，避免急转
                mom_bonus[a] = 3.0

    best, best_score = (px, pz), -1e9
    for ang in angles:
        tx, tz = px + math.cos(ang) * leg, pz + math.sin(ang) * leg
        novelty = min((dist((tx, tz), t) for t in ctx.trail), default=leg)
        # 全局覆盖："这个方向前方探过没"。没探过的区块越多越值得去——这是
        # "把全图扫开"的根。之前只有 novelty（离最近走过的点远），没有全局
        # 覆盖概念，所以角色只躲开刚走的路、却不去找空白区，看起来就是瞎走。
        freshness = ctx.map.freshness(px, pz, ang)

        density = 0
        for e in w.entities:
            ex, ez = float(e.get("x") or 0), float(e.get("z") or 0)
            if math.hypot(ex - px, ez - pz) > 26:
                continue
            ea = math.atan2(ez - pz, ex - px)
            if abs((ea - ang + math.pi) % (2 * math.pi) - math.pi) < 0.45:
                density += 1

        # 离家越远越不划算，给一个很轻的回头倾向
        home_pull = -away / 200.0
        back_track = sum(1 for lt in ctx.recent_targets if dist((tx, tz), lt) < 7)
        # 撞过墙的方向扣大分。扣的是"方向相近"而不是"那个点"——
        # 海岸线是一整条，撞一次说明整个朝向都进不去。
        blocked = sum(1 for ba in ctx.blocked
                      if abs((ang - ba + math.pi) % (2 * math.pi) - math.pi) < 0.6)
        # 海岸记忆必须用持久地图（ctx.map.coast），不能只用 ctx.blocked——
        # blocked 在"走通一段"后就被 clear 了，等于撞完海转头就忘，下一轮
        # novelty 又把人拉回海边。"看不到边角"就是它反复钻海的根子。
        # coast_avoid：朝海的方向（撞墙方向 ±52°）扣分；coast_parallel：
        # 与海岸垂直的切线方向加分，贴着海岸线绕图。
        coast_avoid = ctx.map.coast_avoid(ang)
        coast_parallel = ctx.map.coast_parallel(ang)
        score = (novelty + freshness * 14.0 + density * 2.5 + home_pull - back_track * 30
                 - blocked * 8 - coast_avoid * 12.0 + coast_parallel * 6.0)
        # 刚逃开的方向别再回去。扣分而不是禁止：被逼到死角时仍可走，
        # 但只要有别的选择就选别的。
        if ctx.danger is not None and ctx.danger_legs > 0:
            da = math.atan2(ctx.danger[1] - pz, ctx.danger[0] - px)
            if abs((da - ang + math.pi) % (2 * math.pi) - math.pi) < 1.0:
                score -= 25
        # 动量：顺着上一段的方向走（唯一奖励，见上方 mom_bonus）。十二向每段
        # 重摇一次、又没有唯一动量时，相邻两段能差 180°，走出来的是一条来回
        # 摆的锯齿线——这就是"走两步回撤一步"的来源。
        score += mom_bonus.get(ang, 0.0)
        # 沿海绕圈（探索主策略）：撞海后贴海岸走一整圈，摸清大陆拓扑轮廓。
        # 切线方向给最高红利，压过动量（+12）和 freshness（+10），让角色
        # 贴着海岸线绕，而不是被"往没探过的内陆钻"拉走。这是真人开图第一步：
        # 先沿海绕一圈，知道地图大概多大、什么形状，再进内陆扫。
        if ctx.coast_walk is not None:
            diff = abs((ang - ctx.coast_walk + math.pi) % (2 * math.pi) - math.pi)
            if diff < 0.3:
                score += 16.0
            elif diff < 0.9:
                score += 6.0
        if score > best_score:
            best, best_score = (tx, tz), score
    ctx.last_heading = math.atan2(best[1] - pz, best[0] - px)
    # 每挑一次方向算走过一段，危险记忆自然衰减
    if ctx.danger_legs > 0:
        ctx.danger_legs -= 1
        if ctx.danger_legs == 0:
            ctx.danger = None
    return best


def _trace_leg(w: World, target: tuple[float, float], ok: bool,
               detail: str, ctx: "Ctx") -> None:
    """把每一段探索的"起点→目标→实际落点"记成一行 jsonl。

    没有这个，只能靠日志里两次决策的位置反推——而一次决策是 6 段，
    根本看不出是哪一段拐的、拐了多少。用户问"为什么不心无旁骛"，
    要回答就得有每段的方向记录。文件只在 logs/ 下，写失败静默。
    """
    try:
        import json as _json
        import time as _time
        root = Path(__file__).resolve().parent.parent / "logs"
        root.mkdir(parents=True, exist_ok=True)
        f = root / "explore_trace.jsonl"
        if f.exists() and f.stat().st_size > 1_500_000:
            lines = f.read_text(encoding="utf-8").splitlines()[-3000:]
            f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        rec = {
            "t": round(_time.time(), 1),
            "ts": w.ts,
            "x": round(w.pos[0], 1), "z": round(w.pos[1], 1),
            "tx": round(target[0], 1), "tz": round(target[1], 1),
            "ok": bool(ok),
            "d": detail[:40],
            "coast": None if ctx.coast_walk is None else round(math.degrees(ctx.coast_walk) % 360, 1),
            "exp": None if ctx.expedition is None else round(math.degrees(ctx.expedition) % 360, 1),
            "sea": list(w.sea_dirs)[:8],
            "cn": w.coast_near,
        }
        with f.open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


@skill
def explore(ctx: Ctx, legs: int = 3, leg_dist: float = 14.0) -> tuple[bool, str]:
    """朝一个方向连续推进，而不是每四秒重摇一次方向。

    旧版有两处让"探图"退化成原地打转：
      1. 每一段都从当前点重新挑方向——十二向随机打分，相邻两段能差 180°；
      2. goto 失败也算"探索完一段"并返回成功——上层以为图推开了，
         于是无限重复"探索"，实际人一直在一小圈里来回。
    现在只有真正走通的段才计数，一段都没走通就如实报失败，让上层换目标。
    """
    done = 0
    reason = ""
    for _ in range(legs):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        # 迷雾图上已经没有未探边界了：这块大陆看光了。继续走旧切线就是
        # 沿着海岸空转烧时间，如实报完，让上层去干别的。
        if ctx.fog_done:
            return (done > 0), ("这块大陆已经探完（迷雾图上没有边界了）"
                                if done == 0 else "这一段走完，迷雾也见底了")
        if w.is_night and not w.fire():
            if w.equipped != "torch":
                return False, "天黑了，不能继续乱走"
            # 火把是消耗品，只烧 75 秒。举着火把乱走时烧完了不会报警，
            # equipped 字段还停在 "torch"（残渣），人就继续摸黑走、黑暗扣血
            # 致死（第 5 次死亡，D4 夜里举火把 explore 找吃的，火把烧尽）。
            # 燃料剩不到三成就别再赶路了：停下来让上层重新 ensure_light。
            if w.hand_fuel is not None and w.hand_fuel < 0.30:
                return False, "火把快烧尽了，先停下来续光"
        # ★ 远征不轻易打断（用户："资源够了就该坚持很长时间去探图"）。
        # 只在**真的会死**的时候收工：血快见底 / 快饿死。其余一切
        # （缺草、缺燧石、看见浆果、理智掉了一点）都不许把远征叫停——
        # 那些正是把"绕海岸一圈"碎成一格一格折返的元凶。
        #
        # 饥饿阈值只到 12%：走动本身就是找食物的手段，饿到 25% 就停步
        # 等于"站在原地等饿死"。真机踩过——饱食 14% 时 explore 每轮都返回
        # "体力撑不住"，而 drive 又没有别的可选项，连刷 7 次空转。
        # 血是另一回事：血低时走动会被打死，硬停。
        if w.hp < 0.35 or w.hunger < 0.12:
            return False, (f"体力撑不住了（饱 {w.hunger:.0%} 血 {w.hp:.0%}），"
                           f"先停下处理再走")
        # 主动看海：mod 采到了周围地形，海在哪个方向是算出来的，不是撞出来的。
        # 周围 8 格内有海 → 直接贴海岸绕，切线方向 = 海中心方向 - 90°（逆时针、
        # 海在右侧）。这取代了旧版"撞到海才沿海绕"——提前看到海岸线就不会
        # 撞上去再折返，切线方向也不会被"撞树误判成海"带偏。
        sea_center = _sea_center(w.sea_dirs)
        approach = None
        if sea_center is not None and _sea_span(w.sea_dirs) > 210:
            # ★ 三面环海 = 岬角/小岛。真机 sea 一次亮 9~14 个方向，角色
            # 站在伸进海里的尖角，切线往哪边都是水，于是在 80×60 的小湾里
            # 反复打转（总路程 122 格 / 净位移 46 格）。这种地形必须**先退回
            # 主陆**，再继续沿岸绕，否则永远绕不出一整圈。
            inland = (sea_center + math.pi) % (2 * math.pi)
            ctx.sea_seen = True
            ctx.coast_walk = inland
            approach = (int(math.degrees(inland) % 360), 40)
        elif sea_center is not None:
            ctx.sea_seen = True
            # 贴岸 → 沿海切线绕一整圈。**切线必须保持稳定**：海岸是曲折的，
            # 每段都用 sea_center-90° 重算会左右摆，走成"顺着海岸又折返"。
            # 只有出现明显拐角（>60°）才更新切线，否则沿用上一段的方向。
            if ctx.coast_start is None:
                ctx.coast_start = w.pos
                ctx.coast_dist = 0.0
            _tune_coast(ctx, sea_center)
            # 硬规则：切线正前方就是海 → 往内陆侧转 45°，别撞上去。
            # 转向要跟旋向一致（side=-1 逆时针往 -45°，+1 往 +45°），
            # 否则顺时针绕时"躲海"会和绕行方向打架，一步一摆。
            if any(_angle_diff(math.radians(a), ctx.coast_walk) < 0.5
                   for a in w.sea_dirs):
                ctx.coast_walk = (ctx.coast_walk + ctx.coast_side * math.pi / 4) % (2 * math.pi)
        else:
            # 不贴岸：用射线扫描给出的**精确方向 + 距离**直线朝最近的海走。
            # 旧版只有 8 方向圆环采样，站内陆时 sea_far 恒空 → coast_walk
            # 永远 None → _heading 里那段沿海切线打分从来没执行过。现在
            # coast_near 直接给出"哪个方向、多远有海"，目标明确就直线推进，
            # 不能交给 12 方向打分（freshness/novelty 会把人拉回内陆）。
            cn = w.coast_near
            if cn is not None:
                ctx.sea_seen = True
                # ★ 海岸线走的是**切线**，不是"朝海的方向"。
                # 这两行旧版写的是 `ctx.coast_walk = radians(cn[0])`，把"海在
                # 正东 8 格"直接当成"就该往正东走"——于是人一头扎进海里，
                # goto 失败 → 转 45° → 又走回来，在岸边来回摆。上面
                # sea_center 分支是 `sea_center - 90°`，这里漏了这 90°。
                # 真机现场：coast_near={dir:0,dist:8}，sea=[0,15,300,345]；
                # sea_dirs 一旦瞬时为空（4 个方向是 8 格内采样，很容易丢），
                # 就掉进这个分支把切线污染成"朝海"——这就是"走一段又回去"。
                sea_center_cn = math.radians(cn[0])
                first_sight = ctx.coast_walk is None
                if first_sight:
                    # 绕圈起点必须记在**真正贴岸**的位置。以前只要"看见海"
                    # 就记，而海岸射线能看到 48 格外，于是起点记在离岸几十格
                    # 的内陆，绕完一圈回到岸边时 dist 还有 40+ 格，闭合判定
                    # 永远不触发——同一圈绕了 2 遍（真机 1255 格路程 / 净位移
                    # 14 格 / 覆盖只有 197×137）。
                    if ctx.coast_start is None and cn[1] <= 12:
                        ctx.coast_start = w.pos
                        ctx.coast_dist = 0.0
                _tune_coast(ctx, sea_center_cn)
                if cn[1] > 12 and first_sight:
                    # 只有"还没开始绕圈"才值得直线走向海。一旦已经在沿岸绕，
                    # 每段都朝"最近的海"扑一次 = 每段都可能掉头——
                    # 真机上 cn 的方向在 0/195/240/75 之间反复跳，
                    # 因为人站在海湾里，前后都有海。
                    approach = cn
                # （曾在这里加过"离岸 >24 格就朝海走一段回岸边"。真机证明
                # 这是个锯齿制造机：cn 的距离在 16~32 格之间抖动，一旦越过
                # 24 就插一段朝海走（方向 15°），下一段又回切线（285°），
                # 于是每两段就掉一次头——比绕飘本身更糟。离岸远时按切线走
                # 本来就是合理的"大致沿海岸"运动，闭合判定靠 40 格容差兜住。）
            else:
                far_center = _sea_center(w.sea_far)
                if far_center is not None:
                    ctx.sea_seen = True
                    # 同理：远处有海 ≠ 朝海走，沿岸走的是它的切线。
                    _tune_coast(ctx, far_center)
        if approach is not None:
            a = math.radians(approach[0])
            # 停在离海约 6 格处，别一脚踩进 IMPASSABLE
            step = min(leg_dist, max(6.0, approach[1] - 6.0))
            tx, tz = (w.pos[0] + math.cos(a) * step,
                      w.pos[1] + math.sin(a) * step)
            ctx.last_heading = a
        else:
            tx, tz = _heading(ctx, w, leg_dist)
        ok, detail = ctx.goto(tx, tz, timeout=12.0)
        _trace_leg(w, (tx, tz), ok, detail, ctx)
        if ok:
            done += 1
            # 走通了就清掉"即时"障碍记忆（blocked）。海岸方向已经由
            # ctx.map.coast 持久记着（带 90 秒时效），不会因为这里 clear
            # 而忘掉——这是和旧版的本质区别：旧版撞完海转头就忘。
            ctx.blocked.clear()
            ctx.stuck_streak = 0
            # 沿海绕：累计绕行距离；绕回起点（走了足够远 + 回到起点附近）
            # 就是一圈走完了，转内陆扫，别一直贴着海岸空转。
            if ctx.coast_walk is not None and ctx.coast_start is not None:
                ctx.coast_dist += leg_dist
                # 绕完一圈的判定：走够了 + 回到起点附近。300 格是下限
                # （防止刚出门就被判闭合），40 格是"回到起点"的容差——
                # 20 格太严，岸边绕一圈本来就落在起点前后十几格。
                if ctx.coast_dist > 320 and dist(w.pos, ctx.coast_start) < 40:
                    ctx.coast_walk = None
                    ctx.coast_start = None
                    ctx.coast_dist = 0.0
        else:
            reason = detail
            px, pz = w.pos
            ctx.trail.append(w.pos)
            ang = math.atan2(tz - pz, tx - px)
            ctx.blocked.append(ang)
            ctx.blocked = ctx.blocked[-6:]
            # 撞墙 ≈ 海。记进持久地图，_heading 会据此：朝海方向扣分、
            # 沿海切线方向加分。连续撞墙（stuck_streak）达到阈值就回撤内陆。
            ctx.map.record_coast(ang)
            ctx.stuck_streak += 1
            # 主动沿海绕：撞到海就贴海岸走（逆时针、海在右侧），摸清大陆轮廓。
            # 这是探索主策略——先沿海绕一整圈，知道地图大概多大、什么形状，
            # 再进内陆扫。起点只在第一次撞海时记，走回它附近 = 一圈闭合。
            # ★ 撞海**不再整个重设切线**：那等于每次撞一下就换一个方向，
            # 在曲折海岸上来回摆。只朝内陆侧小转 45°，绕行方向保持连续。
            if ctx.coast_start is None:
                ctx.coast_start = (px, pz)
                ctx.coast_dist = 0.0
            if ctx.coast_walk is None:
                # 切线 = 撞墙方向 ±90°（按已定旋向），不是固定 -90°
                ctx.coast_walk = (ang + ctx.coast_side * math.pi / 2) % (2 * math.pi)
            else:
                ctx.coast_walk = (ctx.coast_walk + ctx.coast_side * math.pi / 4) % (2 * math.pi)
            # 远征撞墙：这条射线走到头了。别原地再撞——把射线转 45° 换条
            # 路继续（不是掉头），下一段从新方向接着推。
            if ctx.expedition is not None:
                ctx.expedition = (ctx.expedition - math.pi / 4) % (2 * math.pi)
                ctx.expedition_legs = 0
            # 撞海打断了往返扫描的扫描轴：沿海绕结束后重新选方向，而不是
            # 还朝老方向（很可能又指向海）扫。
            ctx.scan_dir = None
            ctx.scan_legs = 0
            ctx.scan_shift = None
        # 路过就伸手。真人不会空手走过一丛浆果、一块燧石。
        # 把**本段前进方向**传下去：顺手函数只处理前方扇区内的目标，
        # 于是可以放心把半径从 4/6 格放宽到 10/16 格而不产生折返。
        # 旧版 6 格 + limit=2 让 94 次 explore 几乎零捡拾，一路的
        # flint/rocks/log/食物全漏——一本也因此永远凑不齐材料。
        px, pz = w.pos
        heading = math.atan2(tz - pz, tx - px)
        hungry = w.hunger < 0.5
        # ★ 远征/贴岸绕圈时"顺手"要收得更紧：这是"走路"不是"采集作业"。
        # 以前 limit=2 + 半径 16，一段 14 格的路会被两侧各 14 格的采集
        # 拽着横着走，看起来就是用户说的"深入某地采草、然后回去"。
        # 远征只带走位正前方、限量 1 件的便宜货，其余留给专门的采集任务。
        marching = ctx.expedition is not None or ctx.coast_walk is not None
        _harvest_passing(ctx, limit=1 if marching else 2, heading=heading)
        # limit=None：捡多少交给策略知识层按稀有度/缺口/背包余量算，
        # 不再写死"只捡四个"（用户明确反对这个常数）。
        _pickup_nearby(ctx, limit=2 if marching else None,
                       food=hungry, heading=heading)
    w = ctx.refresh()
    if done == 0:
        return False, f"一段也没走通（{reason or '未知'}）"
    return True, f"走了 {done}/{legs} 段，现在 {w.brief() if w else '?'}"


def _ahead(w: World, e: dict, heading: float | None,
           tol: float = 1.05) -> bool:
    """只处理**前进方向扇区内**的目标（约 ±60°）。

    「顺手捡」曾经为了躲折返把半径收到 4~6 格，代价是走 2569 格一路
    东西全漏（自检报告：explore 94 次、pickup/collect 几乎为 0）。
    正确的折中点不是缩短距离，而是**只捡前方的**：顺路弯腰不算折返，
    回头捡才算。没传 heading 时（技能内部调用）不做过滤，保持原行为。
    """
    if heading is None:
        return True
    ex, ez = float(e.get("x") or 0), float(e.get("z") or 0)
    if ex == 0.0 and ez == 0.0:
        return True   # 实体没带坐标就别过滤，宁可多捡
    ea = math.atan2(ez - w.pos[1], ex - w.pos[0])
    return abs((ea - heading + math.pi) % (2 * math.pi) - math.pi) <= tol


def _harvest_passing(ctx: Ctx, limit: int = 1, within: float = 4.0,
                     heading: float | None = None) -> int:
    """走路顺手采。真人不会空手走过一棵树枝苗。

    只采一两种、限次数：N 段路不该变成一场采集作业，但一路什么都
    不碰就完全学不到东西——没树枝没草，火把和营火永远凑不齐。
    半径从 7 收到 4 是为了躲折返，现在有了 heading（前进方向）就
    可以放宽到 10 格：只采前方扇区内的，不会"走一段→折返去采"。
    技能内部没传 heading 时仍保持 4 格的保守值。
    """
    w = ctx.refresh()
    if not w or w.is_full:
        return 0
    radius = 10.0 if heading is not None else within
    got = 0
    seen: set[str] = set()
    for e in w.pickables():
        if got >= limit:
            break
        if float(e.get("dist") or 99) > radius:
            continue
        # tol 0.6rad(±34°)：只捡真正"前方"的。1.05rad(±60°) 会让
        # 16 格半径的一侧偏出 14 格，走过去再回来 = 一次隐形折返。
        if not _ahead(w, e, heading, tol=0.6):
            continue
        product = e.get("product")
        prefab = e.get("prefab")
        if not product:
            # 无 product 但可 pick 的（如 tumbleweed 风滚草）：采了掉随机物品
            # （草/枝/燧石/食物/宝石），用 prefab 名去 gather，采完顺手捡掉出来的。
            # 之前 `if not product` 直接跳过它们——沙漠生态里风滚草是主要资源来源，
            # 忽略等于放弃整片沙漠，也是"持续饥饿找不到食物"的一部分原因。
            if prefab and prefab not in seen:
                seen.add(prefab)
                if ctx.act("gather", kind=prefab, radius=int(radius) + 2, wait=1.5)[0]:
                    got += 1
                    _pickup_nearby(ctx, limit=2, food=False)
            continue
        if product in seen:
            continue
        seen.add(product)
        before = w.count(product)
        if not ctx.act("gather", kind=product, radius=int(radius) + 2, wait=1.5)[0]:
            continue
        # 采完立刻走开等于白采：PICK 有动画，物品要一两秒才进包。
        # 按"数量有没有涨"等，而不是固定睡一觉。
        for _ in range(6):
            ctx._sleep(0.5)
            w2 = ctx.refresh(force=True)
            if w2 and w2.count(product) > before:
                got += 1
                break
    return got


def _pickup_nearby(ctx: Ctx, limit: int | None = 3, food: bool = True,
                   heading: float | None = None) -> None:
    """路过顺手采/捡。真人不会空手走过一丛浆果。

    这是"活下去"的关键补充：如果只在饿的时候才找吃的，等饿到 60%
    再出发，往往已经来不及走到食物边上。

    food=False 时只捡地上的掉落物，不再去采吃的——采东西的技能里
    必须这么调：否则"顺手采浆果"会把指令流和计时全抢走，
    外面的目标一个也完不成（真机上表现为"采 cutgrass 超时"，
    而 mod 日志里草一颗颗都在进包）。
    """
    w = ctx.refresh()
    if not w or w.is_full:
        return

    # 先薅能吃的。注意不能先取最近 N 个再筛食物——浆果往往排在草和树枝后面，
    # 先截断就永远轮不到它。
    if food:
        for e in w.pickables():
            if not e.get("food"):
                continue
            if float(e.get("dist") or 99) > 9:
                continue
            if ctx.act("gather", kind=e.get("product") or e["prefab"],
                       radius=10, wait=1.2)[0]:
                return

    # 不再因为「只剩 3 格」就整体放弃顺路捡。用户明确：只要背包不满，
    # 东西都可以一直放在身上，不存在主动扔；只有满了才考虑丢没用的。
    # 格子紧时由 pickup_score 的「free<=2 且 tier<4 重罚」把低价值物
    # 筛掉，金子/食物/燧石这些高价值照样捡——那正是快满时最该捡的。
    # 旧版在这里提前 return，把最后 3 格白白空着。

    # 掉落物距离阈值：饿时放宽到 22（seeds 常在 15~20 格外）；
    # explore 传了 heading 时放宽到 16，但**只捡前方扇区**，所以不会折返；
    # 技能内部没传 heading 时仍保持 6 格的保守值。
    # 旧版不饿时只有 6 格 + limit=2，走 2569 格一路的材料/食物全漏在
    # 6 格外——用户亲眼看到的"路上能捡的没捡很多"就是这里。
    max_dist = 22 if food else (16 if heading is not None else 6)
    # 排序不再靠硬编码的"重要原料集合"，而是查策略知识层：
    # 稀有度(tier) × 库存缺口 + 饥饿/理智加权 - 背包压力。
    # 用户原话：「草、木头、石头收集两组或背包快满就不捡，没达到就多捡；
    # 食物要捡；花攒着造花环」，以及「只会捡四个太死板」。
    counts = w.counts or {}
    free = max(0, w.bag_slots - len(w.inventory))
    hungry = 1.0 - float(w.hunger or 0.0)      # 0~1 缺口，1=快饿死
    low_sanity = 1.0 - float(w.sanity or 1.0)
    scored: list[tuple[float, float, str]] = []
    for e in w.dropped():
        if float(e.get("dist") or 99) > max_dist:
            continue
        # tol 0.6rad(±34°)：只捡真正"前方"的。1.05rad(±60°) 会让
        # 16 格半径的一侧偏出 14 格，走过去再回来 = 一次隐形折返。
        if not _ahead(w, e, heading, tol=0.6):
            continue
        name = str(e.get("prefab"))
        score = strategy.pickup_score(name, counts, free, hungry, low_sanity)
        if score < 0:            # 垃圾 / 已囤够 / 背包满了
            continue
        scored.append((score, float(e.get("dist") or 99), name))
    scored.sort(key=lambda t: (-t[0], t[1]))

    # 捡多少**随背包余量变**，不是写死的 3 或 4：留 1 格给食物，
    # 上限 6 件；调用方给了 limit 时只作为上限（技能内部仍可保守）。
    budget = max(0, min(free - 1, 6))
    if limit is not None:
        budget = min(budget, limit)
    picked = 0
    for score, d, name in scored:
        if picked >= budget or score < 8.0:
            break
        if ctx.act("pickup", kind=name, radius=int(max_dist), wait=1.2)[0]:
            picked += 1


@skill
def collect(ctx: Ctx, kind: str = "flint", target: int = 4) -> tuple[bool, str]:
    """捡地上的掉落物（flint/rocks/goldnugget 等）到 target 个。

    flint（燧石）是镐子/斧头的命门，而它只能靠 pickup——不是植物、不能
    gather。之前整个 drive 没有一条 Option 主动捡它，只有饿时 _pickup_nearby
    顺手带一下，结果白天不饿时燧石躺在脚边也没人捡，镐子造不出来、科技链
    卡死（第 11/12 次死亡的深层根因）。专门一条技能，找不到就挪几步再捡——
    燧石在岩石区是成片掉的，走几步大概率踩到。
    """
    for _ in range(6):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        if w.count(kind) >= target:
            ctx.reflex(w)
            return True, f"{kind} 已够（{w.count(kind)}）"
        got = _pickup_kind(ctx, kind, max_dist=16.0, budget=4)
        if w.count(kind) >= target:
            return True, f"捡够 {kind}×{w.count(kind)}"
        # 这一片没有 → 挪一段再捡（岩石区燧石成片掉，走走就能碰到）
        ok2, _ = ctx.goto(w.pos[0] + 8.0, w.pos[1] + 8.0, timeout=8.0)
        if not ok2:
            break
    w = ctx.refresh()
    return False, f"没捡够 {kind}（{w.count(kind) if w else 0}/{target}）"


def _pickup_kind(ctx: Ctx, kind: str, max_dist: float = 12.0, budget: int = 10) -> int:
    """把地上的 kind 掉落物捡进背包，捡到这一片没有/预算用完为止。

    砍树/挖矿的产物是"掉在地上"的，不捡进背包 count 就不涨。通用的
    _pickup_nearby 按"食物>重要原料>杂料"排序、limit 小，而且 food=False 时
    只捡 6 格内——目标产物（尤其金块）掉得稍远、或数量一多，就排在后面
    被漏掉。这就是"挖完金矿没捡完就走"的根子。这里专门捡 kind、捡干净。
    """
    got = 0
    # 连续"报成功但包没涨"的次数。真机踩过：mod 对拾取回的 ok 只代表
    # 动作排进队列，东西可能压根没进包（尸体/卡在障碍后/不可拾），
    # 于是同一件掉落物被反复"成功拾取"十几次、距离一直 4.8。
    # 只要包不涨就说明这次拾取是空的，连着两次就认定捡不动、退出。
    misses = 0
    for _ in range(budget):
        w = ctx.refresh()
        if not w or w.is_full:
            break
        # 弯腰捡掉落物时角色同样站桩，是威胁贴脸空窗（与 mine 连挥同款，
        # 第 7 次死亡 tallbird 就是在这一片捡金块时摸上来的）。捡之前先让位。
        ctx.reflex(w)
        best, best_d = None, max_dist
        for e in w.dropped():
            if e.get("prefab") != kind:
                continue
            d = float(e.get("dist") or 99)
            if d < best_d:
                best, best_d = e, d
        if best is None:
            break
        before = w.count(kind)
        if not ctx.act("pickup", kind=kind, radius=int(max_dist), wait=1.2)[0]:
            break
        w2 = ctx.refresh()
        after = w2.count(kind) if w2 else before
        if after <= before:
            misses += 1
            if misses >= 2:
                # 这一片捡不动（远处/卡住/不是可拾状态），别再空转。
                break
            continue
        misses = 0
        got += 1
    return got


# ---------------------------------------------------------------- 背包维护
# 背包只有 15 格。塞满之后**什么都捡不进来**：石头、金块全在地上也拿不了，
# 一本的 4 石 1 金永远进不来（真机第 2 世 D2 包 15/15，塞的是 pinecone 6 /
# petals 6 / 毒蘑菇这类占位物，还在一路砍树找矿）。
# 这些"顺手捡的东西"单件都不亏，但堆起来会把科技链的命门材料挤掉。

# 清背包的判断全部收归策略知识层 strategy.is_junk() / ITEM_VALUE，
# 这里不再另写一份"能丢/不能丢"的硬编码清单。
# 教训：旧版把 petals(<12) 当垃圾丢，而花环要 12 片——花瓣永远攒不够，
# 真机花环 0 次。知识必须只有一份，而且要写清"这东西拿来干嘛"。


@skill
def unequip(ctx: Ctx) -> tuple[bool, str]:
    """把手上的东西收回背包。

    drive 一直在发 `Option("unequip", ...)`（天亮了把火把收起来，别白烧 75 秒
    耐久），但 skills 里从来没有这个函数——日志里满是
    `!! 未知技能 unequip`，白亮三次之后被 _guard 判"连续没有进展"换方向，
    每过一个白天就浪费一轮决策。
    """
    w = ctx.refresh()
    if w is not None and w.equipped is None:
        return True, "手上本来就是空的"
    ok, detail = ctx.act("unequip", wait=1.0)
    if ok:
        return True, "收进背包了"
    return False, f"收不起来（{detail}）"


@skill
def drop_junk(ctx: Ctx, keep_petals: int = 12) -> tuple[bool, str]:
    """背包满了才清一格垃圾出来（判断全查策略知识层）。

    用户定调：物品可以一直放在身上，**只要背包不满就不存在"扔"这回事**；
    只有满了才考虑丢最没用的。所以这里是全项目唯一允许发 drop 的地方，
    且第一道闸就是 is_full——"某种材料囤够了"从来不是丢的理由。

    丢一整堆（mod 的 drop 丢整 stack）。keep_petals 保留只为兼容旧调用；
    花瓣是否有用由 strategy.is_junk 统一判断——攒着造花环时**绝不丢**。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if not w.is_full:
        return True, "背包还有空位，不用清（不满就一直带在身上）"
    counts = w.counts or {}
    has_hat = (w.equipped == "flowerhat" or counts.get("flowerhat", 0) > 0)
    # 越没用（tier 越低）越先丢
    names = sorted(counts,
                   key=lambda n: (strategy.item_info(n) or {}).get("tier", 3))
    for name in names:
        n = int(counts.get(name, 0))
        if n <= 0 or not strategy.is_junk(name, counts, has_hat):
            continue
        ok, _ = ctx.act("drop", name=name, wait=1.0)
        if ok:
            ctx.memory.event("drop", f"背包满，丢了 {name}×{n}", w.day)
            return True, f"背包满，丢了 {name}×{n}"
    return False, "背包满了，但没有可以丢的边角料"


# ---------------------------------------------------------------- 从零到有
# 这一组解决的是"目标离手边很远"的问题：想背背包，得先有科技机器；
# 想有科技机器，得先有 4 块石头；想有石头，得先有镐子。
# 四层依赖，用 if 写不完，所以交给配方图（recipes.py）算，这里只负责执行。


def _near_prefab(w: World, names: set[str], within: float = 9.0) -> dict | None:
    for e in w.entities:
        if e.get("prefab") in names and float(e.get("dist") or 99) <= within:
            return e
    return None


@skill
def mine(ctx: Ctx, kind: str = "rocks", target: int = 4,
         radius: float = 18.0) -> tuple[bool, str]:
    """挖到 target 个 kind（rocks / goldnugget）为止。

    三件必须按顺序做的事，少一步都白挖：
      1. 先有镐子——没有就现造。镐子只要枝和燧石，不构成循环依赖。
      2. 把镐子装上——引擎在执行 MINE 时才校验工具，提前装省一次空挥。
      3. 石头碎成一地要弯腰捡——掉落物不会自己进包。
    """
    w = ctx.refresh()
    if w and w.count(kind) >= target:
        # 与 gather 同款：挖矿"已够"秒返回路径以前不 reflex，空转期间
        # 威胁贴脸没人让位。补上。
        ctx.reflex(w)
        return True, f"{kind} 已够（{w.count(kind)}）"
    if _torch_conflict(w):
        return False, f"{_torch_conflict(w)}，先不挖矿"

    ok, detail = ensure(ctx, "pickaxe")
    if not ok:
        return False, f"没有镐子：{detail}"
    ctx.act("equip", name="pickaxe", wait=1.2)

    for _ in range(8):
        w = ctx.refresh()
        if w and w.count(kind) >= target:
            return True, f"挖到 {kind}×{w.count(kind)}"
        # 挖金块时让 mod 只挖金矿（rock2），否则会挖到普通石头（只掉 rocks）。
        ok, detail = ctx.act("mine", gold=(1 if kind == "goldnugget" else 0),
                              radius=radius, wait=3.0)
        if not ok:
            # 附近没有可挖的石头/金矿。以前这里 explore(legs=1) 连着做满
            # 8 次循环——八段各自随机挑方向，加起来是 112 格的乱麻。真机
            # 坐标就在 -344 / -362 / -269 之间来回横跳，一整天没离开这片
            # 森林，还占掉了本该用来扫图的时间。
            # 探索是**上层统一的决策**（explore Option 有往返扫描、沿海切线、
            # sea_far 远采样），技能内部不该抢着做。这里只补一次"往边上挪
            # 一挪"（可能是小障碍挡住了），挪不到就如实失败、把位子让出去。
            if _ == 0:
                explore(ctx, legs=1)
                continue
            return False, f"附近没有可挖的 {kind}"
        before = w.count(kind) if w else 0
        for _ in range(18):
            ctx._sleep(0.6)
            w2 = ctx.refresh(force=True)
            # 挖矿连挥的这十几秒角色站在矿边不动，是威胁贴脸的空窗——之前
            # 这里只 refresh 不 reflex，tallbird（护巢型，金矿/冰矿区常有）
            # 摸到脸上也不跑（第 7 次死亡：挖 rock_ice 时被 tallbird 打死）。
            # 与 gather 第 7 死同款漏洞，补上让位，威胁在场立刻逃。
            if w2:
                ctx.reflex(w2)
            if w2 and w2.count(kind) > before:
                break
        # 石头碎成一地要弯腰捡——专门捡 kind（金块/石头）捡干净，再顺手捡杂料。
        # 只靠 _pickup_nearby(limit=4, food=False) 会漏：金块和燧石/石头同级、
        # 按距离排，掉得远就轮不到，count 不涨，mine 以为没挖够就走了。
        _pickup_kind(ctx, kind)
        _pickup_nearby(ctx, limit=4, food=False)
    w = ctx.refresh()
    return False, f"没挖够 {kind}（{w.count(kind) if w else 0}/{target}）"


def _acquire(ctx: Ctx, raw: str, need: int) -> tuple[bool, str]:
    """再弄 need 个 raw（need 是"还差多少"，不是"总共要多少"）。

    这个区分踩过一次：need=2 而包里已经有 2 根木头时，直接把 2 当目标传下去，
    chop 一看"已经 2 根了"就立刻返回成功，一块木头都没砍，
    上层拿着"料齐"去 craft，被引擎一句"缺 log"打回来，来回十几次。
    所以目标一律换算成绝对值：现有 + 还差。
    """
    src = recipes.source_of(raw)
    if src is None:
        return False, f"不知道怎么弄 {raw}"
    how, arg = src

    w = ctx.refresh()
    have = w.count(raw) if w else 0
    want = have + max(1, need)

    if how == "chop":
        # 半径给大一点：树往往在 16~22 格外，肉眼可见但不在砍的范围里。
        return chop(ctx, target=want, radius=22.0)
    if how == "mine":
        return mine(ctx, kind=arg or raw, target=want)
    if how == "gather":
        return gather(ctx, product=arg or raw, target=want, radius=20.0)
    if how == "pickup":
        # 地上零散的东西（燧石、种子）：捡不到就挪一段再捡，
        # 而不是"这一格没有"就认定"弄不到"。
        for _ in range(3):
            ctx.act("pickup", kind=arg or raw, radius=25)
            w = ctx.refresh()
            if w and w.count(raw) >= want:
                return True, f"{raw} {w.count(raw)}"
            if w and w.count(raw) > have:
                have = w.count(raw)
                if have >= want:
                    return True, f"{raw} {have}"
            explore(ctx, legs=1)
        w = ctx.refresh()
        return False, f"只捡到 {raw} {w.count(raw) if w else 0}/{want}"
    return False, f"{raw} 没有获取手段"


def _stock(ctx: Ctx, name: str) -> tuple[bool, str]:
    """保证造 name 的**原料**到位。中间产物不在这里管——它们由 craft 步骤造。"""
    for _ in range(3):
        w = ctx.refresh()
        if w is None:
            return False, "读不到状态"
        needs = recipes.leaf_needs(name, w.counts)
        missing = {k: v - w.count(k) for k, v in needs.items() if w.count(k) < v}
        if not missing:
            return True, "料齐"
        # 先补缺得最多的那种，一次跑一趟把大头解决掉
        item, shortage = max(missing.items(), key=lambda kv: kv[1])
        ok, detail = _acquire(ctx, item, shortage)
        if not ok:
            return False, f"{item} 差 {shortage}：{detail}"
    return True, "料齐"


def _ensure_tech(ctx: Ctx, rank: int) -> tuple[bool, str]:
    """要让 rank 级配方可造：附近得有一台对应机器，没有就现造一台。"""
    w = ctx.refresh()
    if w is None:
        return False, "读不到状态"

    prefabs: set[str] = set()
    for r in range(1, rank + 1):
        prefabs |= recipes.tech_prefabs(r)
    # 三级判定，缺一级就补一级：
    #   9 格内 → 直接用；40 格内 → 走回去（机器不会跑，走一趟比再造一台便宜）；
    #   40 格内都没有 → 这一带真没有，现造一台。
    # 之前只有第一档和第三档：人一走开就当机器不存在，一局里造了三四台
    # researchlab，每台都吃 1 金 4 木 4 石——第二台开始全是白扔。
    near = _near_prefab(w, prefabs, 9.0)
    if near is not None:
        return True, "机器就在旁边"
    near = _near_prefab(w, prefabs, 40.0)
    if near is not None:
        ctx.goto(float(near.get("x") or 0), float(near.get("z") or 0),
                 timeout=12.0, arrive=4.0)
        w = ctx.refresh()
        if w is not None and _near_prefab(w, prefabs, 9.0) is not None:
            return True, "走回机器旁"
        return False, "机器走不过去"

    machine = recipes.tech_machine_for(rank)
    if machine is None:
        return False, f"{rank} 级科技没有对应机器"
    ok, detail = ensure(ctx, machine, 1)
    if not ok:
        return False, f"{machine}：{detail}"

    w = ctx.refresh()
    near = _near_prefab(w, prefabs, 40.0) if w else None
    if near is not None:
        # 造完得站过去：合成动作要在机器范围内才算数
        ctx.goto(float(near.get("x") or 0), float(near.get("z") or 0),
                 timeout=10.0, arrive=3.0)
    return True, f"已造 {machine}"


@skill
def ensure(ctx: Ctx, name: str, count: int = 1) -> tuple[bool, str]:
    """把 name 弄到手：已有就算过，能造就按依赖序造，缺料就去弄。

    为什么做成通用函数而不是三个技能：科技、建家、背包缺的是**同一种能力**，
    即"把目标拆成依赖并按序执行"。分开写会得到三份差不多的递归，
    改一处漏两处——这项目已经在 walk_to 上付过一次这种学费。
    """
    depth = getattr(ctx, "_ensure_depth", 0)
    if depth > 4:
        return False, "依赖太深，放弃"

    w = ctx.refresh()
    if w is None:
        return False, "读不到状态"
    if w.count(name) >= count:
        return True, f"已有 {name}×{w.count(name)}"

    rec = recipes.get(name)
    if rec is None:
        return False, f"知识库里没有 {name} 的配方"

    ctx._ensure_depth = depth + 1
    # 放置型建筑造完不进背包，只能靠"附近多出一个同名实体"来确认。
    # 注意配方名≠prefab名：researchlab → sciencemachine。
    prefab = PLACEABLE.get(name)
    have_before = 0
    if prefab:
        have_before = sum(1 for e in w.entities if e.get("prefab") == prefab)
    try:
        if rec.rank >= 1:
            ok, detail = _ensure_tech(ctx, rec.rank)
            if not ok:
                return False, f"科技不够（{detail}）"

        steps = recipes.plan(name, ctx.refresh().counts)
        if not steps:
            steps = [name]
        for step in steps:
            ok, detail = _stock(ctx, step)
            if not ok:
                return False, f"{step} 缺料（{detail}）"
            w1 = ctx.refresh()
            if step != name and w1 is not None and w1.count(step) > 0:
                continue      # 前置步骤顺带造出来了，别造重
            ok, detail = ctx.act("craft", name=step, wait=2.5)
            if not ok:
                return False, f"造 {step} 失败（{detail}）"
            ctx._sleep(0.5)
    finally:
        ctx._ensure_depth = depth

    w2 = ctx.refresh()
    if w2 is not None and w2.count(name) >= count:
        return True, f"{name} 到手（{w2.count(name)}）"
    # 放置型：以前这里对 researchlab/researchlab2/firepit/cookpot 无条件
    # 返回"已放置"——**造失败也报成功**。tech_up 于是以为成了，drive 却
    # 看不到机器、tech_rank 起不来，下一轮再 tech_up，材料白烧。
    # 现在只认"附近真的多出一个实体"，诚实报失败。
    if prefab and w2 is not None:
        have_now = sum(1 for e in w2.entities if e.get("prefab") == prefab)
        if have_now > have_before:
            return True, f"{name} 已放置"
        return False, f"{name} 没造出来（附近没有新的 {prefab}）"
    return False, f"{name} 造了但没进包"


@skill
def tech_up(ctx: Ctx, rank: int = 1) -> tuple[bool, str]:
    """把科技推到 rank 级。1 级 = sciencemachine，2 级 = alchemymachine。"""
    ok, detail = _ensure_tech(ctx, rank)
    if not ok:
        return False, detail
    return True, f"科技到 {rank} 级（{detail}）"


@skill
def make_backpack(ctx: Ctx) -> tuple[bool, str]:
    """背包：15 格 → 20 格。所有"多带一点"的地基。"""
    w = ctx.refresh()
    if w and w.equipped == "backpack":
        return True, "已经背着背包"
    if w and w.count("backpack") > 0:
        ctx.act("equip", name="backpack", wait=1.2)
        return True, "背上背包"
    ok, detail = ensure(ctx, "backpack")
    if not ok:
        return False, detail
    ctx.act("equip", name="backpack", wait=1.2)
    return True, "造好并背上背包"


@skill
def build_base(ctx: Ctx) -> tuple[bool, str]:
    """建家：先火坑（永久光源），再箱子（存料）。

    顺序有讲究：火把要一直烧，火坑只烧一次。夜里能省下的草，
    等于白天少跑几趟——这是"建家"真正的收益，不是好看。
    """
    w = ctx.refresh()
    if w is None:
        return False, "读不到状态"

    built: list[str] = []
    if _near_prefab(w, {"firepit"}, 60.0) is None:
        ok, detail = ensure(ctx, "firepit")
        if not ok:
            return False, f"火坑：{detail}"
        built.append("火坑")
    ok, detail = ensure(ctx, "treasurechest")
    if ok:
        built.append("箱子")
    if not built:
        return True, "家已经在（火坑、箱子都有）"
    return True, "建好：" + "、".join(built)


@skill
def craft(ctx: Ctx, name: str = "axe", count: int = 1) -> tuple[bool, str]:
    """造一件东西，并且确认它真的进了背包。

    这个技能之前根本不存在，而 arbiter 会往它这里派单——
    结果就是"造斧头"这个目标被选中几百次，一次也没执行过。
    所以这里最关键的是**回执不等于成功**：mod 说"指令已受理"，
    只代表动作排进了队列，材料够不够、背包满没满都还没验证。
    必须回读背包，看见东西才算造出来。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if w.count(name) > 0:
        return True, f"已经有 {name}"

    ok, detail = ctx.act("craft", name=name, count=count)
    if not ok:
        return False, detail

    # 建筑不进背包：营火/火坑/科技机器/锅/箱子都是"放在地上"的，count() 永远
    # 读不到。判定要换成"附近多出一个同名实体没"。建筑必须多等一会儿：
    # MakeRecipe 只是"排进建造动作"，放置要几秒，2.4 秒常常不够——判失败→
    # drive 又造一个，真机一夜连造 4~6 个营火烧掉 8+ 木头就是这个原因。
    prefab = PLACEABLE.get(name)
    building = prefab is not None
    have_before = 0
    if building:
        have_before = sum(1 for e in w.entities if e.get("prefab") == prefab)
    for _ in range(20 if building else 8):
        ctx._sleep(0.3)
        w2 = ctx.refresh(force=True)
        if not w2:
            continue
        # 造出来有三条去向：
        #   1. 进背包 → count(name) > 0
        #   2. 可装备物品（torch/axe/pickaxe）被引擎**自动装备到手上**
        #      （builder 造完的默认行为）→ count=0 但 equipped == name。
        #   3. 放置型建筑 → 附近**多出**一个 prefab 实体（是"多出"而不是
        #      "存在"：旁边本来就有一台旧科技机器时，不能当成这次造成功）。
        # 只认 count 会把第 2、3 种判成"没造出来"，于是一本造一次判失败一次。
        have_now = sum(1 for e in w2.entities if e.get("prefab") == prefab) if building else 0
        made = ((building and (have_now > have_before or w2.fire()))
                or w2.count(name) > 0 or w2.equipped == name)
        if made:
            # 工具造出来就立刻拿手上：不装备的话，下一步"砍树"前置条件
            # 还是不满足，会再绕一圈回来。
            # 火把例外：黄昏天还没黑、不会掉血，举着就是干烧 75 秒耐久。
            # 用户点破"火把黄昏就点了"——只在真正的夜晚（night）才点火把。
            want_equip = name in ("axe", "pickaxe", "flowerhat") or (
                name == "torch" and w2.is_night)
            # 已经自动装备了就不用再 equip（再 equip 会在背包里找不到，白报错）。
            if want_equip and w2.equipped != name:
                ctx.act("equip", name=name)
            # ★ 火把例外：引擎 builder 造完可装备物品会**自动装备到手上**。
            # 黄昏备的火把一造出来就举着开始烧（一根只烧 75 秒），等真正
            # 天黑时燃料已经烧掉一大半甚至烧光——用户看到的「下午就把火把
            # 点上了」正是这里。天没黑一律立刻收进背包，等 night 到了再由
            # ensure_light 举起来。want_equip=False 只是"不主动装备"，
            # 挡不住引擎的自动装备，必须显式 unequip。
            if name == "torch" and not w2.is_night and w2.equipped == "torch":
                ctx.act("unequip", wait=1.0)
            ctx.say(ctx.persona.line("craft", f"{name}。好了。"))
            ctx.memory.event("craft", f"造了 {name}", w2.day)
            return True, f"造了 {name}"
    return False, f"造 {name} 没进背包（{detail}）"


@skill
def ensure_light(ctx: Ctx) -> tuple[bool, str]:
    """保证有光。优先火把（能带走），其次营火（能过夜）。"""
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if w.fire():
        return True, "已有火"

    # 火把是消耗品，烧完不报警。手里这根剩不到四分之一时就要换，
    # 等它灭了再动手，中间那几个动作就是纯黑的。
    low = w.hand_fuel is not None and w.hand_fuel < 0.25

    # 白天/黄昏天都没黑、不会掉血，举火把纯属浪费耐久。
    # 只有真正的夜晚（night）才需要光。用户点破"火把黄昏就点了"——
    # 黄昏该干活/赶路，而不是烧着一根火把等天黑。
    daytime = w.phase != "night"  # day 和 dusk 都不需要光
    if daytime:
        if w.equipped == "torch":
            # ★ 旧版这里是 `return True, "天没黑，火把先留着"`——**根本没收**，
            # 火把装备在手上就持续烧燃料，一整个下午/黄昏白烧掉一根。
            # 用户原话：「你的火把从来不会主动收起来…下午有时候就点上了」。
            # 必须真的发 unequip 把火把收回背包（fueled 组件在卸下时停止消耗）。
            ok, detail = ctx.act("unequip", wait=1.0)
            return (True, "天没黑，把火把收进包了，别白烧燃料") if ok \
                else (False, f"火把没收起来（{detail}）")
        # 天没黑就不需要光。备火把是 drive 黄昏那条 craft Option 的事，
        # 这里绝不能往下走去"造火把/生营火"——那是白烧材料。
        return True, "天没黑，不需要光"

    if w.equipped == "torch" and not low:
        return True, "手持火把"

    # 夜里优先生营火，而不是造火把。火把只烧 75 秒，一个夜晚要连造 6~7 把
    # 才是"一直刷火把"的观感；营火烧 270 秒、还能取暖烤食物，一堆火顶三四把。
    # 没木头（log）才退而求其次举火把。之前顺序是反的：先造火把后生营火，
    # 结果夜里没木头也只会不停搓火把。
    if not daytime and w.count("log") >= 2 and w.count("cutgrass") >= 3:
        ok, detail = ctx.act("craft", name="campfire")
        if ok:
            ctx.say(ctx.persona.line("fire_ok"))
            ctx.memory.event("light", "生了营火", w.day)
            return True, "营火已生"

    # 背包里有备用的就先换上：换只需要一个动作，重造要好几个。
    # 但同样只在需要光的时候换——白天备着就行。
    spare = w.count("torch") - (1 if w.equipped == "torch" else 0)
    if spare > 0 and not daytime:
        ok, _ = ctx.act("equip", name="torch")
        if ok:
            # 换完要验货：换上的这根如果也是残渣（燃料还是 <25%），那换是
            # 无效的——继续留着会下一轮又判 low、又回来换，两根残渣火把
            # 在手里和背包之间来回切，角色被钉在原地空转换火把（第 35 次
            # 死亡：夜里 22 秒原地换了 30+ 次火把，既没走也没找吃，天亮
            # 饱 36% 出去找食被猎犬带走）。换完燃料没涨就往下走，去生营火
            # 或造新火把，别在这个分支上打转。
            w2 = ctx.refresh(force=True) or w
            new_fuel = w2.hand_fuel
            if new_fuel is None or new_fuel >= 0.25:
                return True, "换上备用火把"
            # 备用也是残渣，无效换，落回下面造新火把/生营火。

    # 火把不堆叠，一把占一格。囤到 3 把就是白白吃掉 3 格背包——真机第 2 世
    # 包里 twigs/cutgrass/axe/seeds/petals/red_cap/log/pinecone/flint + torch×3，
    # 15 格塞满后石头金块全捡不进来。留两把（手里一把、备用一把）足够。
    if (w.count("cutgrass") >= 2 and w.count("twigs") >= 2
            and w.count("torch") < 2):
        ok, _ = ctx.act("craft", name="torch")
        if ok:
            ctx.memory.event("light", "造了火把", w.day)
            if daytime:
                return True, "造了火把（放包里，天黑再举）"
            # 造出来可能被引擎自动装备到手上（builder 默认行为）。已经举着
            # 就别再 equip——否则 do_equip 在背包里找不到，白报一个失败，
            # 日志里"craft torch 成功 + equip 失败"成对出现就是这么来的。
            w2 = ctx.refresh(force=True) or w
            # ★ 但手里那根是**残渣**时必须换。之前只判 "equipped != torch"，
            # 而残渣火把的 equipped 也是 "torch"，于是新造的这根永远进不了手：
            # 下一轮又判 low、又造一把，草枝白烧。真机日志就是连续两次
            # "火把已点"、燃料 24%→22%（造了两把，手上还在烧旧的）。
            if (w2.equipped != "torch"
                    or (w2.hand_fuel is not None and w2.hand_fuel < 0.30)):
                ctx.act("equip", name="torch")
            ctx.say("火把。光。安全感。")
            return True, "火把已点"

    if w.count("cutgrass") >= 3 and w.count("log") >= 2:
        ok, detail = ctx.act("craft", name="campfire")
        if ok:
            ctx.say(ctx.persona.line("fire_ok"))
            ctx.memory.event("light", "生了营火", w.day)
            return True, "营火已生"
        return False, detail

    # ---- 黑暗里的最后一条路：摸黑捡材料 ----
    # 到这一步说明手里没火把、也没材料，天已经黑了。站着必死，而
    # pickup 不需要光、制作是瞬时的：地上只要有草和树枝，就还能点起来。
    # 真机上这一步常常真能救命——白天采的草掉在地上没捡，天黑正好用上。
    got = 0
    for kind, want in (("cutgrass", 2), ("twigs", 2)):
        while w.count(kind) < want:
            ok, _ = ctx.act("pickup", kind=kind, radius=14.0, wait=1.2)
            if not ok:
                break
            got += 1
            w = ctx.refresh(force=True) or w
    if got and w.count("cutgrass") >= 2 and w.count("twigs") >= 2:
        ok, _ = ctx.act("craft", name="torch")
        if ok:
            ctx.act("equip", name="torch")
            ctx.say("摸黑翻了点材料出来。")
            ctx.memory.event("light", "摸黑做了火把", w.day)
            return True, "摸黑捡到材料，火把点上了"

    if got:
        return False, f"摸黑捡了 {got} 样材料，但还是凑不出火把"

    # 脚下没有材料可捡：原地空转必死。摸黑挪一段换地方捡——黑暗扣血是
    # 按秒算的，走 6~10 格十几秒掉的血，比原地站一整夜掉的血少得多；
    # 而且草、树枝是连续分布的，走几步大概率能踩到可捡的东西。
    # 这是第 11/12/13 次死亡（D1 夜里材料不够、ensure_light 原地空转、
    # 黑暗活活扣死）逼出来的最后一张牌：就算要摸黑，也得动起来。
    dark_got = 0
    for _ in range(3):
        ok2, _ = ctx.goto(w.pos[0] + 9.0, w.pos[1] + 9.0, timeout=6.0)
        if not ok2:
            break
        for kind, want in (("cutgrass", 2), ("twigs", 2)):
            while w.count(kind) < want:
                p, _ = ctx.act("pickup", kind=kind, radius=16.0, wait=1.2)
                if not p:
                    break
                dark_got += 1
                w = ctx.refresh(force=True) or w
        if w.count("cutgrass") >= 2 and w.count("twigs") >= 2:
            ok, _ = ctx.act("craft", name="torch")
            if ok:
                ctx.act("equip", name="torch")
                ctx.say("摸黑挪了挪，翻出点材料。")
                ctx.memory.event("light", "摸黑换地方做了火把", w.day)
                return True, "摸黑挪地方捡到材料，火把点上了"
    if dark_got:
        return False, f"摸黑挪了地方捡 {dark_got} 样，还是凑不出火把"
    return False, "材料不够生火（需草×2+枝×2 或 草×3+木×2），地上也没得捡"


@skill
def cook(ctx: Ctx) -> tuple[bool, str]:
    """把背包里的生食烤熟。不负责吃——吃由 cook_and_eat 在饿的时候做。

    为什么单独一条：生火和吃之间还有"烤"这一步。以前烤食绑在 cook_and_eat 里、
    只在饿的时候触发，于是夜里生了一堆火、手里有生食，却站在旁边不烤——
    等饿了才想起来，火早灭了。烤食是纯赚（饱食+33%、回理智），火已经烧着，
    不烤就是浪费。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    raw = [x for x in w.bag_food() if "cooked" not in x]
    if not raw:
        return False, "没有生食可烤"

    fire = w.fire()
    if not fire and w.count("log") >= 2 and w.count("cutgrass") >= 3:
        ok, _ = ctx.act("craft", name="campfire", wait=2.0)
        if ok:
            ctx.wait(1.2)
            w = ctx.refresh(force=True) or w
            fire = w.fire()
    if not fire:
        return False, "没有火（也没有木/草生火）"

    cooked = 0
    for name in raw[:4]:
        for _ in range(4):
            w2 = ctx.refresh(force=True)
            if not w2 or w2.count(name) == 0:
                break
            ok, _ = ctx.act("cook", kind=name, wait=3.0)
            if not ok:
                break
            cooked += 1
            ctx.wait(0.6)
    ctx.wait(0.5)
    return cooked > 0, (f"烤了 {cooked} 份" if cooked else "没烤成")


@skill
def eat_sanity(ctx: Ctx, kind: str = "green_cap_cooked") -> tuple[bool, str]:
    """吃能回理智的食物（烤绿蘑菇 +15 等）。绿蘑菇生吃 -50 理智，必须烤熟才回。

    吃哪种由 drive 从策略知识库（strategy.sanity_food()）查出来传进来，
    这里只管执行。用户点破"绿蘑菇是好东西"——正确用法是烤熟吃，不是生吃。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if w.count(kind) <= 0:
        return False, f"没有 {kind}"
    ok, detail = ctx.act("eat", kind=kind, wait=2.0)
    if not ok:
        return False, detail
    return True, f"吃了 {kind}，回理智"


@skill
def cook_and_eat(ctx: Ctx, until: float = 0.9, keep: int = 1) -> tuple[bool, str]:
    """吃到饱为止，不是吃一口就停。

    早期版本只吃一次，饱食从 75% 回到 83% 就以为完事，然后继续干活，
    半小时后又饿。真人会把肚子填满，然后再出门。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if not w.bag_food():
        return False, "背包里没有吃的"

    fire = w.fire()
    raw = [x for x in w.bag_food() if "cooked" not in x]
    # 有生食却没有火：先自己生一个。真机里烤过的浆果饱食 +33% 还回理智，
    # 生吃等于把到手的资源折价。
    if not fire and raw and w.count("log") >= 2 and w.count("cutgrass") >= 3:
        ok, _ = ctx.act("craft", name="campfire", wait=2.0)
        if ok:
            ctx.wait(1.2)
            w = ctx.refresh(force=True) or w
            fire = w.fire()
    if fire and raw:
        # 把生的都烤了，不只烤一个。烤过的食物饱食 +33%、还回理智，
        # 只烤一个等于把剩下的生吃，等于白生这堆火。
        for name in raw[:4]:
            for _ in range(4):
                w2 = ctx.refresh(force=True)
                if not w2 or w2.count(name) == 0:
                    break
                ok, _ = ctx.act("cook", kind=name, wait=3.0)
                if not ok:
                    break
                ctx.wait(0.6)
        ctx.wait(0.8)

    eaten = 0
    last = ""
    for _ in range(5):
        w = ctx.refresh()
        if not w or w.hunger >= until:
            break
        # 留一份不吃，免得下次饿的时候刚好断粮。但快饿死的时候这条规矩作废——
        # 留着最后一口不吃然后饿死，是模拟里真实发生过的死法。
        k = 0 if w.hunger < 0.2 else keep
        if w.food_total <= k:
            break
        before = w.hunger
        hp_before = w.hp
        # 快饿死时才允许吃"掉血的东西"（红蘑菇、怪物肉）——
        # 引擎让吃，但玩家的常识是"宁可饿一点也别把血吃没"。
        allow = 1 if w.hunger < 0.25 else 0
        ok, detail = ctx.act("eat", kind="any", allow_harm=allow, wait=2.5)
        if not ok:
            last = detail
            break
        # 等饥饿真的涨上去才算吃了一口，否则就停——
        # 一条没生效的进食指令会引来无限重发，一口没吃、草倒被刷光了。
        rose = False
        for _ in range(10):
            ctx._sleep(0.3)
            w2 = ctx.refresh(force=True)
            # hunger 是 0~1 的比值，不是百分比。吃一份浆果只涨 0.06 左右，
            # 阈值写成 0.4 相当于要求"一口涨四成"，永远判定失败。
            if w2 and w2.hunger > before + 0.01:
                rose = True
                break
        if not rose:
            # 吃下去 hunger 没涨 = 这一口根本没吃成（移动中被取消 / 没有
            # 能吃的 / 引擎拒绝）。绝不能当"吃成了"返回 True——那样 drive 会
            # 以为进食在正常工作，下一轮继续选 cook_and_eat，形成"假装在吃、
            # 饱食却一路掉到 0"的死循环。用户抓到的第 1 次死亡（starvation）
            # 就是这样：夜里 hunger=0，30 多条"吃了但没见效"，hp 一路掉光。
            # 必须如实报失败，让上层换"去采/去找"而不是死磕吃。
            return False, "吃了但没见效（多半在移动中被取消）"
        eaten += 1
        last = detail
        # 血掉了 = 这东西有毒（红蘑菇、怪物肉）。引擎允许吃，但不该连吃。
        # 用户看到的就是"吃着吃着血往下掉，它还在吃"。
        if w2 is not None and w2.hp < hp_before - 1.0:
            try:
                import ledger
                ledger.note("eat", "harmful", False,
                            f"吃 {detail} 掉了 {hp_before - w2.hp:.0f} 血",
                            w2.day, w2.phase, float(w2.hunger), float(w2.hp))
            except Exception:  # noqa: BLE001
                pass
            return True, f"吃了会掉血（{hp_before - w2.hp:.0f}），停口（{detail}）"
        ctx.wait(0.6)

    if eaten:
        ctx.say(ctx.persona.line("eat"))
        ctx.memory.event("eat", f"吃了 {eaten} 份，{last}", w.day if w else 0)
        return True, f"吃了 {eaten} 份（{last}）"

    # 只是"按留粮规则主动不吃"，不是失败。判成失败会触发任务层的重试，
    # 而这个技能每轮的结果都一样，于是空转。
    if w is not None and w.food_total <= keep and w.hunger >= 0.2:
        return True, "只剩一份粮，留着不吃"
    return False, last or "没吃成"


@skill
def rest(ctx: Ctx, secs: float = 24.0) -> tuple[bool, str]:
    """在火边待着。夜里不冒险，活着就是成绩。"""
    for _ in range(max(1, int(secs / 4))):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        if not w.is_night:
            return True, "天亮了"
        if not w.fire() and w.equipped != "torch" and w.count("torch") == 0:
            return False, "火灭了，得重新点"
        ctx.wait(4.0)
    return True, "歇够了"


@skill
def hunt(ctx: Ctx, radius: float = 14.0, max_kills: int = 2) -> tuple[bool, str]:
    """猎杀无害动物得肉（稳定食物来源）。

    robin/crow/rabbit 掉 morsel（肉）。这地图常规食物（浆果/胡萝卜）稀少，
    打鸟是最可靠的肉来源——之前 attack 只打 hostile，角色饿死在知更鸟旁边
    也不会动手。mod 的 attack 加 hunt=1 参数后，才能打"无害可猎"目标。
    """
    killed = 0
    for _ in range(10):
        w = ctx.refresh()
        if not w:
            return False, "读不到状态"
        if _torch_conflict(w):
            return False, f"{_torch_conflict(w)}，先不打"
        t = w.nearest_huntable(radius)
        if t is None:
            break
        before = w.count("morsel")
        ok, detail = ctx.act("attack", hunt=1, radius=radius, wait=2.0)
        if not ok:
            break
        ctx.wait(0.6)
        # 鸟/兔子死了掉肉，弯腰捡起来。
        _pickup_nearby(ctx, limit=1, food=True)
        w2 = ctx.refresh(force=True)
        if w2 and w2.count("morsel") > before:
            killed += 1
        if killed >= max_kills:
            break
    if killed == 0:
        return False, "没猎到（猎物跑了/没打中）"
    return True, f"猎到 {killed} 只，得肉"


@skill
def fight(ctx: Ctx, radius: float = 10.0, retreat_at: float = 0.4) -> tuple[bool, str]:
    """打1走1（kiting）对付近战怪；血掉到 retreat_at 就撤。

    猎犬 10 格/秒，人 6 格/秒——打不过也跑不掉，只能打。但站桩硬拼会被咬掉
    大半管血。kiting：打一下 → 后退躲它这一口 → 再翻身打，mod 侧循环执行，
    这里只发一次 kite 指令然后监控（狗死收工 / 血低就逃）。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if _torch_conflict(w):
        flee(ctx)
        return False, f"{_torch_conflict(w)}，打不了，先跑"
    t = w.nearest_threat(radius)
    if t is None:
        return True, "没有威胁"
    # 发一次 kite：mod 侧会打1走1循环，直到狗死或被新指令（如 flee）打断。
    ok, detail = ctx.act("kite", radius=radius, wait=1.0)
    if not ok:
        return False, detail
    # 监控：血低就逃，狗死就收工。
    for _ in range(60):
        w = ctx.refresh()
        if not w:
            continue
        if w.hp < retreat_at:
            flee(ctx)
            return False, f"血 {w.hp:.0%}，撤了"
        if w.nearest_threat(radius) is None:
            return True, "威胁清掉了（打1走1）"
        ctx.wait(0.6)
    return False, "打了 30 秒还没解决"


@skill
def hammer(ctx: Ctx, radius: float = 14.0, max_swings: int = 4) -> tuple[bool, str]:
    """锤掉附近的可锤结构（猪头棒、猪人房、箱子）。

    为什么单独一条：这些结构也有 workable，但动作是 HAMMER 不是 CHOP。
    以前没有这个动作，AI 看到猪头棒（掉猪皮）只会绕着走。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    if _torch_conflict(w):
        return False, f"{_torch_conflict(w)}，先不锤"
    targets = w.hammerables(radius)
    if not targets:
        return False, "附近没有可锤的东西"
    target = targets[0]
    ok, detail = ctx.act("hammer", radius=radius, wait=2.0)
    if not ok:
        return False, detail
    # 连锤在 mod 侧执行（3~4 下），这里等它锤完再捡战利品
    ctx._sleep(min(6.0, 0.7 * max_swings + 1.5))
    _pickup_nearby(ctx)
    return True, f"锤了 {target.get('prefab')}（{detail}）"


@skill
def activate(ctx: Ctx, radius: float = 20.0) -> tuple[bool, str]:
    """激活附近还没激活的结构——复活石是最重要的一个。

    复活石激活后，死一次会在原地复活（引擎的 resurrector 组件负责），
    等于多一条命。以前完全没有这个动作，看到它只会绕过去。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    targets = w.activatables(radius)
    if not targets:
        return False, "附近没有可激活的东西"
    ok, detail = ctx.act("activate", radius=radius, wait=2.5)
    if not ok:
        return False, detail
    ctx.wait(0.8)
    return True, f"激活了 {targets[0].get('prefab')}"


@skill
def flee(ctx: Ctx, speed: float | None = None) -> tuple[bool, str]:
    """逃命不是“走开 20 格”，是“拉开并保持距离直到安全”。

    三个用血换来的结论：
    1. 旧版单段 goto。rook 冲锋 16 格/秒、我 6——20 格它 2 秒就追平，
       “到达”那一刻正是被咬的那一刻。段数必须按速度差算。
    2. 旧版用 12 格圈判“没威胁就收工”。0.4s 采样滞后 × 10 格/秒，
       威胁“出圈”可能只是快照旧了。收工圈必须含滞后追近量。
    3. 直线逃最容易撞死角、也最容易被预判。奇数段随机转 ±60°。
    """
    w = ctx.refresh()
    if not w:
        return False, "读不到状态"
    t = w.nearest_threat(20.0)
    if t is None:
        return True, "附近没有威胁"
    spd = speed if speed is not None else w.hostile_speed(t)
    if spd is None:
        spd = 10.0   # 陌生生物按 hound 量级处理，逃命宁可过量
    mine = knowledge.player_speed()
    gap = max(0.0, spd - mine)

    # 收工圈：既然跑不过它，就退到它“横竖追不上”的距离之外。
    # rook(gap10)≈26 格，hound(gap4)≈19 格，蜘蛛(比人慢)≈14 格。
    # 但收工判定必须在感知半径内可验证——mod 只报 20 格内的实体，
    # 一个 26 格的“安全圈”永远等不到判定成立，只会白白跑满段数。
    safe = min(14.0 + gap * 1.2, 19.0)
    legs_cap = 2 if gap <= 0 else min(9, 3 + int(gap))   # 蜘蛛2段 hound7段 rook9段
    seg = 15.0 + gap                  # 段长也跟着速度差走

    if getattr(ctx, "_fleeing", False):
        return True, "逃跑已在进行"
    # 记下危险方位：接下来几段路都别往那边走
    try:
        ctx.danger = (float(t.get("x") or 0), float(t.get("z") or 0))
        ctx.danger_legs = 8
    except Exception:  # noqa: BLE001
        pass
    ctx._fleeing = True
    try:
        ctx.say(ctx.persona.line("flee"))
        return _flee_body(ctx, t, spd, safe, legs_cap, seg, mine)
    finally:
        ctx._fleeing = False


def _flee_body(ctx: Ctx, t: dict, spd: float, safe: float, legs_cap: int, seg: float,
               mine: float) -> tuple[bool, str]:
    for leg in range(legs_cap):
        w = ctx.refresh() or w
        t2 = w.nearest_threat(24.0)
        # 至少撤 3 段才认"安全"。猎犬 10 格/秒、人 6——它一旦掉出感知圈，
        # 实际还在 20 格外追，1 段就收工等于原地等它回来。
        # （真正跑不过的东西得靠打或火，这条只是别让逃跑变自杀。）
        if leg >= 3 and (t2 is None or float(t2.get("dist") or 0) >= safe):
            ctx.memory.event("flee", f"拉开到安全距离（{leg} 段）", w.day)
            return True, f"威胁已拉开（{leg} 段）"
        if t2 is None:
            # 已经看不见了：朝着最后已知的危险方位背面继续撤
            dx, dz = ctx.danger if ctx.danger else (w.pos[0], w.pos[1] + 1)
            base = math.atan2(w.pos[1] - dz, w.pos[0] - dx)
        else:
            base = math.atan2(w.pos[1] - float(t2.get("z") or 0),
                              w.pos[0] - float(t2.get("x") or 0))
        ang = base + (random.choice((-1, 1)) * math.pi / 3 if leg % 2 else 0.0)
        tx, tz = w.pos[0] + math.cos(ang) * seg, w.pos[1] + math.sin(ang) * seg
        # 卡住不放弃：换段换方向继续，逃命不能被一棵树终结
        ctx.goto(tx, tz, timeout=max(4.0, seg / max(mine, 1.0) * 1.6 + 2.0))
    ctx.memory.event("flee", "拉不开距离，段数用尽", w.day)
    return False, "拉不开距离（段数用尽）"
