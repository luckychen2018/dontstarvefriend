"""驱动力：不列清单，只声明"每个动作能补哪项缺口、代价多少"。

唯一的驱动是**三项状态要满**（血 / 饱食 / 理智）。所有行为——吃饭、生火、
逃跑、战斗、造工具、探图——都只是"补缺口"的不同手段，由下面的打分选出来：

    分数 = 能补的缺口 × 紧迫度 / (1 + 代价)

这样加新能力（种田、造装备、升科技）时，**不需要改决策逻辑**：
给它写一条 Option，声明它补什么、代价多少，它自己会在合适的时候被选中。
旧的写法是一条 if 链，每加一件事就要重排优先级，排错一次就空转一晚上。

代价是"时间 + 资源"的粗估：一次采集 0.3~0.5，一次战斗 0.5（可能掉血），
探索 0.3（走得远、收益不确定）。数字不求精确，只求相对关系对。
"""
from __future__ import annotations

from dataclasses import dataclass

from brain import Plan
from world import World, FOOD_WORDS

import desires
import experience
import mode as _mode
import strategy


# ---------------------------------------------------------------- 补货滞回
# 用户点破的"东张西望、左走右走"：以前 `grass < 20 就 gather`，于是
# 6→7→8 每轮回来补一格，中间还被探索/科技抢走，采一点走开、回来再采一点。
# 真机量化：总路程 1441 格、净位移 509 格（推进效率 35.3%），
# 59 段里 15 段在掉头（>120°），占 25.4%。
#
# 正确的做法就是用户说的：**补就一次补到一组，够了就彻底不管，
# 等消耗到下限再补一次**。两档阈值形成滞回，中间区间不产生采集选项，
# 滚去干正事（探索 / 科技）。补货任务一旦启动就锁定高收益直到达标，
# 只有保命（黄昏生火）和"一本材料齐了"这种更高级别的事能打断。
# ★ 补货阈值查策略知识层，不在这里另写一份"该囤多少"的清单。
#   ITEM_VALUE 里每样东西的 target 就是一组(20)或命门料的建议库存；
#   低阈值取"够过夜的安全线"（火把×2 + 营火 = 草6枝3），与知识库
#   items.md「一组=20」对齐。改知识库就能调，不用碰决策层。
RESTOCK_LOW = 6        # 跌破这个才启动补货（够造 2 把火把/1 堆营火的安全线）
RESTOCK_HIGH = 20      # 一次补到这个量（1 组），补完立刻撒手
RESTOCK_MAX_TICKS = 30 # 补不到就放弃（附近没资源），别死磕成新的空转
RESTOCK_COOLDOWN_TICKS = 12  # 采不到放弃后，这 product 冷却几轮才允许重启补货


def _stock_high(product: str) -> int:
    """该把这东西补到多少（查策略知识库 ITEM_VALUE）。

    知识库里没有的（比如新加的产物）退回一组 20，别写死。
    """
    t = strategy.stock_target(product)
    return t if t > 0 else RESTOCK_HIGH


def _pool_high(product: str) -> int:
    """补货池里该把这项追到多少（三档需求，用户 2026-11-06 13:08 定调）。

    最低需求（草/枝，出生地一定有）追到**出门门槛**（mode.GATHER_GOALS）；
    建家需求（石/燧/金，出生地一般没有 rock）只追到建家档——最好档
    （囤满一组 40/20）只在顺路（视野内有矿/掉落物）时实现，池子永不
    专程追它，否则就是"没有石头也不影响探图"的反面。

    ★★ 草/枝从 _stock_high（40）改成 mode.GATHER_GOALS（12，2026-11-07
    12:15 定的出门门槛）。之前这里追 40，跟出门门槛（GATHER_GOALS=12）
    是两套独立数值：mode 判"草够 12 就能出门"，但 gather_pool 的池子
    还在追 40，只要草没到 40，gather_pool 选项就一直存在、形态永远
    出不了门。真机日志铁证：`cutgrass4/40 twigs.../40` 采了 2 分多钟
    还在出生点。出门门槛和采集目标必须同一个数，否则门槛改了白改。
    """
    if product in ("cutgrass", "twigs"):
        import mode as _mode
        _g = _mode.GATHER_GOALS.get(product)
        if _g and _g > 0:
            return _g
        return _stock_high(product)
    t = strategy.home_target(product)
    return t if t > 0 else _stock_high(product)


@dataclass
class Option:
    """一个可选动作，以及它"补哪项、值多少"。"""
    skill: str
    args: dict
    gain: float          # 能补多少缺口（0~1，1 = 直接解决一个致命问题）
    cost: float          # 代价（时间/资源/风险）
    why: str

    @property
    def score(self) -> float:
        return self.gain / (1.0 + self.cost)


# 能被采到的食物（产物名）。从游戏数据里挑的常见项，不是全部——
# 目的是"眼前有什么能填肚子"，不是穷举。
#
# 注意：这个集合必须和 world.FOOD_WORDS 对齐——后者决定 `food_total`
# 把什么算作"背包里的食物"，而 `food_total` 又决定会不会进入 cook_and_eat
# 分支。两者不一致 = 死锁：_visible_food 指着一个"不算食物"的东西让角色
# 去采（比如花瓣 petals），采完 gather 报"已够"，但 food_total 永远数不到
# 它，于是 cook_and_eat 永远不触发，角色就在"采→已够→再采"里活活饿死。
# 用户抓到的第 2 次死亡（starvation）就是这个：饱食 0% 还在反复采花瓣。
# 所以 petals 必须从这里拿掉——它只回 1 饱食还掉理智/血，不是救命食物。
FOOD_PRODUCTS = {
    "berries", "carrot", "corn", "pumpkin", "eggplant", "dragonfruit",
    "red_cap", "green_cap", "blue_cap", "mushroom", "seeds",
    "meat", "morsel", "drumstick", "fish", "eel", "froglegs",
    "honey", "butter", "butterfly",
    # 沙漠生态主食：仙人掌（采 cactus 掉 cactus_meat，+8血+5理智 VEGGIE）。
    # 缺它时 _visible_food 在沙漠里永远返回 None，饥饿只能盲目 explore 饿死。
    "cactus_meat", "cactus_flower",
}


class Drive:
    name = "drive"

    # 状态"满了"的标准。留一点缓冲：补满的最后一段往往要跑很远，
    # 性价比低；而 70% 以下才开始补，又常常来不及。
    FULL = {"hp": 0.75, "hunger": 0.65, "sanity": 0.55}
    # 火把不在这里：它是光源不是武器。把它算进"武装"会让角色在夜里
    # 举着火把去跟猎犬硬拼——那等于先把光扔掉再送死。
    WEAPONS = ("axe", "spear", "pickaxe")

    def __init__(self, persona, memory) -> None:
        self.p = persona
        self.memory = memory
        self.last = ""
        self.streak = 0
        # 本局已经试过的配方。台账是跨局的，但只有在"内核"里才会写；
        # 离线模拟/写入失败时它就靠这个兜底，否则同一个实验会被反复触发。
        self.tried: set[str] = set()
        # 本世已造的草陷阱数。craft 技能判的是"背包里有没有 trap"，
        # 而陷阱放下地/被兔子触发后 count 归零——没有这个计数会无限重造。
        self._traps_built = 0
        # 科技等级 / 家有没有建。都是"看过就知道"的事实：
        # 每轮从视野里的实体刷新，没看见就保持上一次的判断。
        # 用不上持久化——进程重启后重新看一遍就是对的，反而更不容易错。
        self.tech_rank = 0
        self.base_built = False
        # 自强化 L0 的经验表：tools/refine.py 从台账归纳的"降权/跳过"约束。
        # 进程每次重启都重读——改 experience.json 就能让策略变好，不碰代码。
        self.exp = experience.load()
        # 欲望清单：当前聚焦的多步目标、本世已达成锁存、聚焦时长。
        # 这是"清单驱动"的核心状态——让角色记得"我正推进科技，别被过夜
        # 备火把抢走"，而不是每 0.4 秒从零重算、目标来回跳。
        self.focus: str | None = None
        self.done: set[str] = set()
        self.focus_ticks = 0
        # 全图探索进度：读 fog.json 里“已知是陆地但 rev 还没探”的 cell 数。
        # 海岸绕完一圈（mode=settled）不等于全图探完；还有存量就继续扫内圈。
        self._fog = None
        self._fog_at = 0.0
        # 补货任务（滞回 + 聚焦）：当前正在补哪样、已持续几轮、连续失败几次。
        # 一旦启动就一口气补到 RESTOCK_HIGH，中途不因"别的动作分更高"而
        # 被拆成碎片；补不到（连续失败）就及时放手，交给探索去找新资源。
        self.restock: str | None = None
        self.restock_ticks = 0
        self.restock_fails = 0
        # 这个失败计数是**哪一样**的。重启补货时只有换了 product 才清零，
        # 同一 product 接着数——否则"连续 3 次采不到"永远数不到 3。
        self.restock_fail_product: str | None = None
        # 补货冷却：某产品因"这一带采不到"被放弃后，记录放弃的 tick，
        # 冷却期内不再为它重启补货任务。否则 restock=None 的下一轮，
        # grass 仍 < RESTOCK_LOW，_options 会立刻重启 cutgrass 补货，
        # 又变回"采不到 → 放弃 → 立刻重启"的空转，修复等于没修。
        self.restock_cooldown: dict[str, int] = {}
        self._tick = 0
        # 探索惯性（"心无旁骛"的打分版）：连续成功探图会累积复利，
        # 一旦被打断归零。用户的原话是"资源收集够了之后就可以坚持很长时间
        # 去探图，不会被打断"——顶层每轮重新打分是打断的源头，而打分本身
        # 又只看单轮收益。给"已经在走"这件事一点惯性，才走得长。
        self.explore_streak = 0
        self.last_skill = ""

    def note_result(self, skill: str, ok: bool, args: dict | None = None) -> None:
        self.streak = 0 if ok else self.streak + 1
        # 草陷阱计数：craft(trap) 成功一次 +1，本世上限 2。
        # "已经有 trap" 也算造过（说明之前那几个还在世上某处）。
        if skill == "craft" and ok and (args or {}).get("name") == "trap":
            self._traps_built += 1
        # 探索惯性：探图连续成功就累加（上限在 _options 里截），
        # 任何别的动作（采集/造物/吃喝）成功都会把它清零——那不是打断，
        # 那是"这一次真有事要做"。真正要防的是"每走两段就回来一下"。
        if skill == "explore" and ok:
            self.explore_streak = min(self.explore_streak + 1, 6)
        elif skill and skill != "explore":
            self.explore_streak = 0
        self.last_skill = skill
        if self.restock is None:
            return
        if ok:
            # 只有补货任务本身的采集成功才重置"连续失败"计数。
            # 旧版对任何成功都清零：_guard 连续 3 次采不到后强制切 explore，
            # explore 走通了就 note_result("explore", True) 把 restock_fails
            # 洗白——于是"采不到就放弃补货"永远触发不了，restock 一直锁着
            # cutgrass，角色陷进 gather 超时 → explore 换向 → gather 超时的
            # 碎片化空转（推进效率个位数、掉头率 20%+ 的直接来源）。
            # 无关动作成功不该为补货任务"续命"。
            # ★ 判定必须覆盖 gather_pool：补货任务的资源池实际执行的
            #   就是 gather_pool（见 _options 里 Option("gather_pool", …)），
            #   只认 "gather" 会让池子采不到的失败永远进不了 restock_fails。
            #   连带后果：restock_cooldown 永不写入 → _cooling() 恒假 →
            #   RESTOCK_MAX_TICKS 一超时立刻重启同一片秃地，配额零增长。
            if skill in ("gather", "gather_pool"):
                self.restock_fails = 0
        elif skill in ("gather", "gather_pool"):
            self.restock_fails += 1
            if self.restock_fails >= 3:
                # 这一带采不到（资源枯竭/被卡住）。别把补货任务变成新的
                # 死循环，放手让 explore 换地方——它本来就是找资源的手段。
                # 记下冷却：这 product 短时间内不再重启补货，避免
                # "放弃 → 草仍 <LOW → 立刻重启 → 又失败"的空转。
                self.restock_cooldown[self.restock] = self._tick + RESTOCK_COOLDOWN_TICKS
                self.restock_fail_product = self.restock
                self.restock = None
                self.restock_ticks = 0
                self.restock_fails = 0

    # ------------------------------------------------------------------
    def think(self, w: World) -> Plan:
        # 记住当前世界：_guard 判断"能不能换方向"要用它。
        # 夜里没光的时候换方向等于送死，这个信息只有这里拿得到。
        self._w = w
        self._tick += 1
        # 形态机每轮推进：补货够了 → 找岸 → 贴岸巡线 → 走完一圈。
        # 放在最前面，_options() 才能按当前形态调权重。
        _mode.MODE.update(w)
        # 补货任务收尾：补到上限就撒手（去做下一件事），或超时放弃。
        # 放在 _options() 之前，保证这一轮就能看到"任务已结束"，
        # 不会多采一格、然后又因为别的动作分更高而半途折返。
        if self.restock is not None:
            self.restock_ticks += 1
            _done = w.count(self.restock) >= _stock_high(self.restock)
            _timeout = self.restock_ticks > RESTOCK_MAX_TICKS
            if _done or _timeout:
                # ★ 超时放弃 ≠ 达标收工。旧代码两条路径共用这一个收尾块：
                #   只把 restock 置 None，既不写冷却、又把 restock_fails 清零。
                #   后果是 RESTOCK_COOLDOWN_TICKS 成了没人读的死常量——
                #   note_result 里"连续 3 次采不到 → 冷却 12 轮"那条路径
                #   **永远不可达**（计数每 30 轮被抹一次），而下一 tick
                #   _options 看到 restock is None 就立刻重启同一个 product，
                #   又变回"超时 → 重启 → 再超时"的空转。
                #   超时必须落冷却，让 explore 先走出这片秃地。
                if _timeout and not _done:
                    self.restock_cooldown[self.restock] = (
                        self._tick + RESTOCK_COOLDOWN_TICKS)
                    self.restock_fail_product = self.restock
                self.restock = None
                self.restock_ticks = 0
                # 只有达标收工才清零。超时放弃保留计数，交给 note_result 继续累加。
                if _done:
                    self.restock_fails = 0
        # 视野里有什么机器、有没有火坑：看到了就更新，看不到就保持上一次。
        # 单靠"当前可见"会让它走远一点就又想造一台——地表只采样二十几格。
        for e in w.entities:
            pf = e.get("prefab")
            if pf == "sciencemachine":
                self.tech_rank = max(self.tech_rank, 1)
            elif pf == "alchemymachine":
                self.tech_rank = max(self.tech_rank, 2)
            elif pf == "firepit":
                self.base_built = True
        opts = self._options(w)
        # GATHER 形态必须**有活干**：真机 00:04 出现"采 berries 超时 →
        # 补货进 cooldown → 选项池里只剩 explore → 形态明明还在收集资源，
        # 人却跑去探路"。压低 explore 不够，没有补货选项时它照样是 max。
        # 所以补一个补货选项，让形态真的专心得起来。
        # ★ 资源池（用户 11:13 定调）：不再"采草就光采草"——池子一次带上
        # 所有欠配额的资源（草/枝/石/燧石），谁近采谁，路过就捡，全采满
        # 才出门。单项轮流补 = 每一项都走一遍远路，路过的不捡全浪费。
        if _mode.MODE.phase == "gather" and not any(
                o.skill in ("gather", "gather_pool", "chop", "mine",
                            "pickup", "collect")
                for o in opts):
            _core, _goals = _mode.CORE_GOALS, _mode.GATHER_GOALS
            # ★ 池子要剔除 mode 已放弃的项（rocks 在沼泽里 12 tick 没着落
            # 还在池子里 = gather_pool 持续被它拽着跑， stocked 判了可出门
            # 也没用——选项一直存在，形态永远进不去 approach）。
            _drop = _mode.MODE.abandoned(w)
            _pool = [[q, _goals[q]] for q in _core
                     if w.count(q) < _goals[q] and q not in _drop]
            # ★ 饿着肚子不补货——这条兜底池也必须遵守。它是 gain 1.0 /
            #   cost 0.15 ≈ 0.87 的强项，而进食链 cook_and_eat 在饱食
            #   20% 时只有 (0.55+0.45*0.8)/1.15 ≈ 0.79，饿到濒死时补货池
            #   依然稳赢，人就在原地清石头配额把命换掉。和第 646 行补货分支
            #   的守卫保持同一门槛（0.35）。
            if w.hunger < 0.35:
                _pool = []
            if _pool:
                opts.append(Option(
                    "gather_pool", {"pool": _pool}, 1.0, 0.15,
                    "形态：在家清资源池（"
                    + " ".join(f"{q}{w.count(q)}/{_goals[q]}"
                               for q, _g in _pool) + "）"))
        # 自强化 L0：经验表（refine 归纳、数据驱动）先过一遍——
        # "从未成功"的组合直接跳过，"反复失败"的降权。程序自己就能避开
        # 重踩同一个坑，不需要 AI、不需要改代码。全被跳过才落到下面的
        # explore 兜底，不会空转。
        if opts and self.exp:
            live = []
            for o in opts:
                key = str(o.args.get("name") or o.args.get("product")
                          or o.args.get("kind") or "")
                if experience.skip_never(self.exp, o.skill, key):
                    continue
                o.cost += experience.demote_cost(self.exp, o.skill, key)
                live.append(o)
            opts = live
        if not opts:
            return Plan("explore", {"legs": 3}, "没有缺口也没有事做，去看看世界",
                        self.p.line("explore"))
        # 台账里反复失败的组合降权。这是"记得自己试过"的地方：
        # 没有它，同一个失败（比如材料不足）可以重犯一晚上。
        for o in opts:
            key = str(o.args.get("name") or o.args.get("product") or o.args.get("kind") or "")
            reason = self._failed_before(o.skill, key)
            if reason:
                o.cost += 1.0
                o.why = f"{o.why}（之前失败：{reason[:18]}）"

        # ---- 欲望清单：聚焦 + 锁存（"清单驱动"的核心）----
        # 聚焦的目标达成了 → 锁存，本世不再碰（不因材料被后续步骤消耗而重启）。
        if self.focus is not None:
            self.focus_ticks += 1
            if desires.satisfied(self.focus, self, w):
                self.done.add(self.focus)
                self.focus = None
                self.focus_ticks = 0
            elif self.focus_ticks > 30:
                # 聚焦太久没达成（缺料卡死等）→ 放弃聚焦，交给经验表降权，
                # 角色改去灵活处理，而不是死磕一个当下推不动的目标。
                self.focus = None
                self.focus_ticks = 0
        # 聚焦期内：无关的目标/背景动作降权，让角色持续推进当前这一件事。
        # 储备（gather/chop/mine/craft）和紧急（光/威胁/濒死）都不降权——
        # 前者是目标的前置手段、后者是保命，永远优先。
        if self.focus is not None and self.focus in desires.GOALS:
            exc = desires.GOALS[self.focus]["exclude"]
            for o in opts:
                if o.skill in exc:
                    o.cost += 2.0

        # ---- 形态机：切换的是"主任务"，不是给方向打分 ----
        # GATHER 阶段压低探图、让补货赢；APPROACH/COAST 阶段把探图顶到
        # 最高，并把采集类压到"只有快饿死/保命才可能赢"——用户要的是
        # "顺手补足上限，但别把一直走打断"。
        # 保命类（eat / ensure_light / flee）一个都不动。
        _ph = _mode.MODE.phase
        if _ph == "gather":
            # 真机 00:02 抓到：GATHER 阶段被 hunt / tech_up / explore 抢走，
            # 2 分钟里只在补货 6 次，另外 7 次在打猎/造科技/瞎走——
            # 用户要的是"先在家把资源收完整，收完整了再切形态"。
            # 所以这里把非补货、非保命的选项整体压到地板，只留补货动作。
            _keep = {"gather", "gather_pool", "chop", "mine", "pickup",
                     "collect", "cook_and_eat", "eat", "ensure_light",
                     "flee", "drop"}
            for o in opts:
                if o.skill not in _keep:
                    o.gain = min(o.gain, 0.12)
                    o.cost += 0.8
        elif _ph in ("approach", "coast"):
            # ★★ 饥饿时巡线必须给觅食让路。真机 07:43 铁证：饱 0%、血
            # 27%→21% 每秒掉 1%，_options() 明明已把 explore 压到 0.22
            # （hunger<0.35 降权），但那段调整在**这里之前**算完，形态
            # 提权 max(gain,1.25) 又把它顶回去，还把 gather 压到 0.30——
            # explore 被选中后自己拒绝执行（饱<12% 拒走），hunt/gather/
            # pickup 全被埋没，人站在原地掉血饿死。两套调整打架时，
            # 保命必须赢。
            _starving = w.hunger < 0.35
            # ★★ 夜里没光同理（L001 D0 night 铁证）：ensure_light gain
            # 1.00/cost 0.1 ≈ 0.91，被提权 explore 1.25/0.12 ≈ 1.12 压死，
            # 人整夜站桩每 0.4 秒重发一条"explore→天黑了不能乱走"，
            # 被查理摸死。dark 时 explore 不但停止提权，还要压到地板，
            # 让 ensure_light 稳赢。
            _dark = w.is_night and not (w.fire() or w.equipped == "torch")
            for o in opts:
                if o.skill == "explore":
                    if _dark:
                        o.gain = min(o.gain, 0.20)
                        o.cost += 0.8
                    elif not _starving and w.is_day:
                        # 提权只在白天。黄昏提权会把知识库的"黄昏收尾"
                        # （should_head_home 压 explore 到 0.35）整个盖掉，
                        # 过夜预算（craft torch 0.86 / campfire 0.88）也
                        # 全输给它——L001 整个黄昏都在狂奔，一根火把没备，
                        # 进夜直接黑屏。黄昏赶路走正常评分。
                        o.gain = max(o.gain, 1.25)
                        o.cost = min(o.cost, 0.12)
                elif o.skill in ("chop", "mine"):
                    # 木头石头不救人，任何时候都别打断巡线去砍挖
                    o.gain = min(o.gain, 0.30)
                elif o.skill in ("gather", "gather_pool", "pickup", "collect"):
                    # 顺手采集照旧压着（路上 _harvest_passing 会捡，巡线
                    # 中途不许被补货池拽离海岸线）；饥饿时放开——采集
                    # 食物就是保命动作
                    if not _starving:
                        o.gain = min(o.gain, 0.30)
        elif _ph == "settled":
            # 海岸一圈完成 ≠ 全图完成（用户 2026-11-27：沿着海岸线探索全图）。
            # 只要还有“已知陆地但没探”的 cell，且是白天/不饿，就让 explore
            # 继续用 fog 航点扫内圈。fog 规划器现在按全图已知海排环序
            # （0 环海岸→内圈），不会像旧版那样 98 格大跳。
            _unk_land = self._fog_unknown_land(w)
            _can_sweep = (_unk_land is not None and _unk_land > 2
                          and w.is_day and w.hunger >= 0.35
                          and (w.fire() or w.equipped == "torch" or not w.is_night))
            for o in opts:
                if o.skill == "explore":
                    if _can_sweep:
                        o.gain = max(o.gain, 1.15)
                        o.cost = min(o.cost, 0.15)
                    else:
                        o.gain = min(o.gain, 0.10)
                        o.cost += 1.0

        best = max(opts, key=lambda o: o.score)
        # 选中了多步目标 → 设为聚焦，下一轮起享受聚焦保护。
        if best.skill in desires.GOALS and best.skill not in self.done:
            self.focus = best.skill
            self.focus_ticks = 0
        # 台词只在"有意义"的节点说，日常采集/探索/砍挖保持安静。
        # 用户反馈：小人每条决策都冒一句，像跑马灯刷屏。这些是高频、
        # 无信息量的动作，闭嘴干活；危险/造东西/推科技/建家才开口。
        # （Ctx.say 里还有 25 秒节流兜底，双保险。）
        _quiet = {"gather", "chop", "mine", "pickup", "collect", "explore",
                  "cook", "hunt", "cook_and_eat"}
        _say = "" if best.skill in _quiet else self.p.line(best.skill, "")
        return self._guard(Plan(best.skill, dict(best.args), best.why, _say))

    def _fog_unknown_land(self, w: World | None = None) -> int | None:
        """已知陆地但 rev 还没探的 cell 数；None = 雾图不可用。

        只数 `ter=='0'`（已知陆地），不把永远走不到的远海算进来——
        否则“全图探完”永远达不到，AI 会一直往海里找边界。
        新世界 boot 之后的雾图才算数，上一局的文件先当不可用。
        """
        import time as _time
        now = _time.time()
        if self._fog is None:
            try:
                from fog import Fog
                from bridge import GAME_MOD_DIR
                self._fog = Fog(GAME_MOD_DIR)
            except Exception:
                return None
        if now - self._fog_at >= 1.0:
            try:
                self._fog.load()
            except Exception:
                pass
            self._fog_at = now
        if not getattr(self._fog, "ok", False):
            return None
        if w is not None:
            boot = int(getattr(w, "boot", 0) or 0)
            if (boot and float(getattr(self._fog, "mtime", 0.0) or 0.0)
                    < boot - 2):
                return None
        try:
            n = 0
            for gz in range(self._fog.gh):
                tr = self._fog.ter[gz]
                rr = self._fog.rev[gz]
                for gx, ch in enumerate(tr):
                    if ch == "0" and rr[gx] == "0":
                        n += 1
            return n
        except Exception:
            return None

    def _options(self, w: World) -> list[Option]:
        out: list[Option] = []
        dark = w.is_night and not self._lit(w)
        dusk_dark = w.is_dusk and not self._lit(w)
        # ---- 威胁：看广（感知 40 格）、动近（15 格内才反应）----
        # 采样半径已扩到 60 格，威胁在 40 格内都能看见。但"跑/打"只在威胁
        # 靠近到 15 格内才触发——远处的高脚鸟只是"知道它在哪"，它还没追过来，
        # 不必现在就丢下手里的活。这是"看广、动近"在威胁上的体现：眼睛看得
        # 远，动作只在眼前。
        threats = w.threats(40.0)
        near = [t for t in threats if float(t.get("dist") or 99) < 15.0]
        threat = near[0] if near else None
        hd = max(0.0, 1.0 - w.hunger)      # 饥饿缺口
        pd = max(0.0, 1.0 - w.hp)          # 血量缺口
        sd = max(0.0, 1.0 - w.sanity)      # 理智缺口

        # ---- 光：夜里没光 = 直接死，gain 拉满 ----
        # 只有真正的夜晚（night）才需要点火把/生营火。黄昏天没黑、不会掉血，
        # 用户点破"火把黄昏就点了"——黄昏不触发 ensure_light，留给干正事。
        # ★ 燃料余量也算"没光"（L002 D2 darkness 铁证）：换上 25% 的备用
        # 火把只撑 15 秒，下一轮 craft axe / 濒死觅食抢了方向盘，10 秒后
        # 残渣烧尽黑屏。火把将尽时除了续光什么都别干——草 27 枝 4 完全
        # 造得起新火把，先保命再觅食。
        low_flame = (w.is_night and w.equipped == "torch"
                     and w.hand_fuel is not None and w.hand_fuel < 0.35)
        if dark or low_flame:
            out.append(Option("ensure_light", {}, 1.00 if dark else 0.98, 0.05,
                              f"夜里没光（手 {w.equipped or '空'}，包 {w.count('torch')} 火把，"
                              f"草 {w.count('cutgrass')} 枝 {w.count('twigs')}）"
                              if dark else
                              f"夜里火把快烧尽（燃料 {w.hand_fuel:.0%}），立刻续光别干别的"))
        # （旧的 elif hand_fuel<0.30 gain 0.92 分支已并入上面：0.35 门槛
        #   更早触发，夜里残渣火把时 hunt/gather/craft 全都抢不过它。）

        # ---- 威胁：打得过就打，打不过就跑 ----
        if threat is not None:
            name = str(threat.get("prefab"))
            armed = w.equipped in self.WEAPONS or any(w.count(x) for x in self.WEAPONS)
            spd = w.hostile_speed(threat)
            faster = spd is not None and spd >= self._my_speed()
            # 只在一对一、血够高时才硬拼。两只猎犬一起上，
            # 五下砍死一只的十秒里，另一只会把血磨掉一截——那不是勇敢，是算术不划算。
            if (armed and w.hp >= 0.80 and len(near) == 1
                    and (faster or float(threat.get("dist") or 99) < 6)):
                # 硬拼的前提：血够、有武器。赢了不但解围，还掉肉（补饥饿）。
                out.append(Option("fight", {}, 0.55 + 0.35 * pd, 0.5,
                                  f"{name} 追得上我，只有打（血 {w.hp:.0%}）"))
            else:
                out.append(Option("flee", {}, 0.45 + 0.45 * pd, 0.15, f"{name} 在附近"))

        # ---- 主动打蜘蛛（用户 17:31「要素打蜘蛛获取肉」）----
        # 蜘蛛掉 monstermeat / silk / spidergland，怪物肉是肉丸的原料。
        # 上面的 threat 分支只在"已经贴脸且血>=80%"才打，蜘蛛成群时永远
        # 选 flee；这里给一条独立的"看见了就去打"主线，让打蜘蛛成为
        # 获取肉的常规手段，而不是被动挨打。
        # 前提仍是别送死：血太低、夜里没光、手上没武器时不主动招惹。
        spiders = [e for e in w.entities
                   if str(e.get("prefab")) in ("spider", "spider_warrior",
                                              "spiderqueen")
                   and float(e.get("dist") or 99) <= 14.0]
        if spiders and w.hp >= 0.55 and (not w.is_night or self._lit(w)):
            has_weapon = w.equipped in self.WEAPONS or any(
                w.count(x) for x in self.WEAPONS)
            if has_weapon:
                out.append(Option("fight_spiders", {}, 0.62, 0.30,
                                  f"看见 {len(spiders)} 只蜘蛛，打来取肉（做肉丸）"))

        # ---- 食物储备：饱食掉到 60% 就主动补，别等饿到濒死才找 ----
        # 用户点破"没提前准备食物"：之前不饿（饱食>80%）时一颗食物都不采，
        # 等饿（<80%）才现找，来不及。60%~80% 是"储备"窗口，顺手囤食物。
        if 0.60 <= w.hunger < 0.80 and w.food_total < 6:
            near = self._visible_food(w)
            if near is not None:
                out.append(Option("gather", {"product": near[0], "target": 6},
                                  0.42, 0.35,
                                  f"饱食 {w.hunger:.0%}，顺手采 {near[0]} 囤着（食物 {w.food_total}）"))
            elif self._armed(w) and w.nearest_huntable(14.0) is not None:
                out.append(Option("hunt", {}, 0.42, 0.35, "有猎物，打点肉囤着"))

        # ---- 饥饿 ----
        if hd > 1.0 - self.FULL["hunger"]:
            # 狩猎只在猎物很近时才打：鸟(robin/crow)受惊会飞，14 格外追着打
            # 全是白费（真机一晚上 hunt 13 次全"猎物跑了/没打中"）。8 格内
            # 还有可能追上，远了就放弃，把时间留给砍树挖矿推科技。
            # 但兔子（rabbit）不会飞、能追上，14 格内都值得打——这是温带
            # 稀疏地图最可靠的肉源，别和鸟一刀切只认 8 格。
            if self._armed(w) and (
                    w.nearest_huntable(8.0) is not None or
                    any(str(e.get("prefab")) == "rabbit"
                        for e in w.huntables(14.0))):
                out.append(Option("hunt", {}, 0.55 + 0.35 * hd, 0.35,
                                  f"饱食 {w.hunger:.0%}，猎物就在跟前，打来吃"))
            # 只把"能安全吃下"的食物算作可吃的库存。food_total 把红蘑菇、
            # 怪物肉、生肉这些"掉血/掉理智"的有害食物也数进去了，于是角色
            # 以为"有吃的"、反复 cook_and_eat，实际 eat 被 Lua 层拒绝（allow_harm
            # 只在 hunger<0.25 才放行），形成"假装有粮、越吃越空转"的死循环
            # （第 30 次死亡 L001 D3：饱食 29% 但背包里只有有害食物，cook_and_eat
            # 20+ 次全"没有不掉血的吃的"，夜里黑暗+饥饿扣到 0）。安全食物库存
            # 用 strategy.is_safe_food 判，别把毒粮当救命粮。
            safe_food = sum(q for n, q in (w.counts or {}).items()
                            if any(fw in n for fw in FOOD_WORDS)
                            and n not in ("petals",)
                            and strategy.is_safe_food(n))
            if safe_food >= 2:
                out.append(Option("cook_and_eat", {"keep": 1}, 0.55 + 0.45 * hd, 0.15,
                                  f"饱食 {w.hunger:.0%}，先吃"))
            elif safe_food >= 1 and w.hunger < 0.55:
                # 只剩一份也吃：留着最后一口然后饿死，是真实发生过的死法
                out.append(Option("cook_and_eat", {"keep": 0}, 0.70 + 0.30 * hd, 0.15,
                                  f"饱食 {w.hunger:.0%}，最后一份也吃"))
            else:
                # 采什么由眼前有什么决定，不写死 berries。
                # 写死的结果是：附近没有浆果丛时，半径一路放大到 60 格还在找，
                # 满屏"半径 X 内没有可采集的 berries"——而旁边可能就有一丛胡萝卜。
                # 濒死时把"可见食物"的搜索半径拉大：30 格内没有，不代表
                # 60 格外没有——第 7 次死亡（D4 饥饿）里就是 30 格视野内空、
                # 却不去看更远的浆果丛/胡萝卜，一路乱走饿死。
                scan = 60.0 if w.hunger < 0.30 else 30.0
                near = self._visible_food(w, max_dist=scan)
                if near is not None:
                    out.append(Option("gather", {"product": near[0], "target": 4},
                                      0.55 + 0.50 * hd, 0.40,
                                      f"饱食 {w.hunger:.0%}，去采 {near[0]}（{near[1]:.0f} 格外）"))
                else:
                    # 视野里没有吃的：走到别处找，而不是原地放大搜索半径。
                    # 但濒死（饱食 <20%）时不能纯随机 explore——explore 是
                    # 随机选方向，明知地图里更远的地方有浆果丛也不去，只会
                    # 原地乱走直到饿死（第 6 次死亡，D2 饥饿：饱食 15% 一路
                    # explore 到 0，全程没触发一次采集）。濒死改走 gather 兜底：
                    # gather 技能内部会用 map.find 导航到已探明的最近食物点，
                    # 而不是靠运气乱走。
                    if w.hunger < 0.30:
                        # 第 7 次死亡（D4 饥饿→猎犬补刀）：濒死时把 berries
                        # 当唯一兜底是错的——浆果是可再生周期长的资源，这世
                        # 早期已把地图上有限的浆果丛采秃，濒死时 map.find 找不到、
                        # _visible_food 也没有，gather 只能 fallback explore 乱走，
                        # 活活饿死。而 robin/crow/rabbit 是可再生、分布广的稳定
                        # 肉源。所以濒死兜底改成：先狩猎（扩大搜索半径），
                        # 采浆果降为次选，两条都上，谁分高选谁。
                        #
                        # 但狩猎要**真能打到**才值：robin/crow 受惊即飞，超过
                        # 8 格追打全是白费（第 13 次死亡 D4 濒死，28 格内"有
                        # 猎物"就反复选 hunt，一下午 20+ 次全"猎物跑了/没打中"，
                        # 饱食 19%→0% 活活饿死）。濒死时猎物得**贴脸**（<6 格）
                        # 才值得赌一枪，远了就老实去采已知食物点——那才是
                        # 稳定不跑的食物，不会浪费濒死的时间。
                        # 12 格而不是 6 格（真机 07:43 饿死复盘）：蝴蝶是
                        # 沼泽边唯一稳定的食物源，翅膀 8 饱食、一碰就死，
                        # 飞得慢完全追得上——但它们在花丛间 10~25 格游荡，
                        # 6 格阈值等于永远够不着，人站在三只蝴蝶中间饿死。
                        # 鸟（robin/crow）受惊即飞的老教训仍在：hunt 技能
                        # 追丢一次只费一 tick，比站着饿死强。
                        if self._armed(w) and w.nearest_huntable(12.0) is not None:
                            out.append(Option("hunt", {}, 0.82 + 0.50 * hd, 0.40,
                                              f"饱食 {w.hunger:.0%} 濒死，猎物就在跟前，打来吃"))
                        out.append(Option("gather", {"product": "berries", "target": 4},
                                          0.66 + 0.50 * hd, 0.45,
                                          f"饱食 {w.hunger:.0%} 濒死，去已知食物点找 berries"))
                    else:
                        # 视野里没有可采食物，不代表附近没有能打的猎物。这张
                        # 温带地图食物源极稀（50 实体里才 1 浆果丛 1 胡萝卜），
                        # 兔子（rabbit）是不会飞、能追上的稳定肉源——比鸟（robin/
                        # crow 受惊即飞、8 格外白追）好打得多。第 36 次死亡
                        # （D2 饱 33%→26%，_visible_food 一直 None，角色只会
                        # explore 随机乱走，撞不到那仅有的食物点，夜里黑暗+饥饿
                        # 双杀）就是漏了"附近有兔子可以打"。兔子 14 格内追得上，
                        # 有就打，别傻乎乎乱走等饿死。
                        rabbits = [e for e in w.huntables(14.0)
                                   if str(e.get("prefab")) == "rabbit"]
                        if rabbits and self._armed(w):
                            out.append(Option("hunt", {}, 0.66 + 0.50 * hd, 0.40,
                                              f"饱食 {w.hunger:.0%}，附近有兔子，打来吃"))
                        out.append(Option("explore", {"legs": 2},
                                          0.55 + 0.50 * hd, 0.40,
                                          f"饱食 {w.hunger:.0%}，附近没吃的，得走出去找"))

        # ---- 理智 ----
        # sanity 低不只是"状态差"——低于一定线会刷 crawlinghorror（会追着人
        # 打），等于一个随时会出现的死亡威胁。所以回理智的 gain 要随理智缺口
        # 非线性抬升：掉到 30% 以下时，采花回理智的优先级必须压过"找吃的"
        # 甚至"探索"。用户抓到的第 2 次死亡（combat，D7）就是 sanity 掉到
        # 13% 刷出 crawlinghorror，而当时所有精力都在"找不掉血的吃的"上，
        # 采花的 gain（0.64）被 cook_and_eat（0.86）压过，等意识到已经晚了。
        if sd > 1.0 - self.FULL["sanity"]:
            # 理智越空越要命：sd 从 0.45 涨到 1.0，gain 从 0.45 冲到 1.05，
            # 压过 cook_and_eat 和 explore，逼它先回头采花把理智稳住。
            sanity_gain = 0.30 + 0.75 * sd
            if w.sanity < 0.30:
                sanity_gain += 0.25      # 濒临刷怪线，额外加码
            # 吃能回理智的食物（烤绿蘑菇 +15 等），从策略知识库查——比摘花（+5）
            # 高效得多。绿蘑菇生吃 -50 理智，知识库里记的是"烤熟才回"。
            for f in strategy.sanity_food():
                if w.count(f) > 0:
                    out.append(Option("eat_sanity", {"kind": f}, sanity_gain + 0.10, 0.10,
                                      f"理智 {w.sanity:.0%}，吃 {f}（回理智）"))
                    break
            # 造花环已移到通用段（凑够 12 片就造，**不等理智低**）。
            # ★ 用户 17:31「花不要捡太多」：target 一律封顶 12，且已有
            #   花环（或花瓣已够 12）就**不再采**——真机 17:32 背包已有
            #   flowerhat 还挂着 petals/petals_evil，就是这里无限采。
            petals_cap = int((strategy.item_info("petals") or {}).get("cap", 12))
            have_petals = w.count("petals")
            if (have_petals < petals_cap
                    and w.equipped != "flowerhat"
                    and w.count("flowerhat") == 0):
                out.append(Option("gather", {"product": "petals",
                                             "target": max(1, petals_cap - have_petals)},
                                  sanity_gain * 0.6, 0.35,
                                  f"理智 {w.sanity:.0%}，采花补到 {petals_cap} 片就停"))
            # 附近有绿蘑菇就挖：烤熟吃回 15 理智，是比花瓣更值的好东西。
            # ★ 但只有**绿蘑菇的 open_time（黄昏）** 才能采——白天它缩在地下，
            #   引擎直接拒绝 Pick。这里查策略知识层，别发注定失败的意图
            #   （用户 21:26 真机："白天去采蘑菇，没冒出来"）。
            if (strategy.can_harvest_now("green_cap", w.phase)
                    and any(str(e.get("product")) == "green_cap" for e in w.entities)):
                out.append(Option("gather", {"product": "green_cap", "target": 3},
                                  sanity_gain + 0.05, 0.40,
                                  f"理智 {w.sanity:.0%}，挖绿蘑菇（烤熟回理智）"))

        # ---- 能力储备：火把 ----
        # 收益必须给得高。储备是"延迟收益"，纯按即时缺口算永远输给探索——
        # 模拟里连续三个种子全死在天黑，因为整个白天都拿去探图了。
        # 越接近黄昏越急：黄昏备料已经晚了，收益再抬一档。
        # 注意要把"手上举着的"算进来：造完火把会立刻装备，
        # 而装备后它就不在背包列表里了。只数背包会以为没有火把，
        # 于是一根接一根地造——材料就这么被吃光，然后夜里没东西可点。
        # ---- 过夜硬需求 + 常备底仓（滞回补货） ----
        # 草枝各 1 组（RESTOCK_HIGH=20）够周转；跌破 RESTOCK_LOW=6 才启动
        # 一次补货，补到 20 后彻底撒手去做正事。两档阈值形成滞回，详见文件头。
        # 两档优先级：
        #   - 过夜硬需求：黄昏没光一定死，gain 最高，独立于补货任务
        #   - 补货任务：启动后锁定，直到补满 / 超时 / 连续失败才放手
        torch_have = w.count("torch") + (1 if w.equipped == "torch" else 0)
        if not w.is_night and not w.fire():
            dusk = w.is_dusk
            grass = w.count("cutgrass")
            twigs = w.count("twigs")
            # 黄昏倒计时：天要黑了，此刻唯一重要的事是"今晚有光"。
            # 旧版草不足时会落到"草见底预警 target 6"再一层层补，黄昏
            # 只有几十秒根本来不及，火把一烧完就黑暗扣死
            # （第 1 世 D8 darkness：火把 24%→13%→5%→0，草 0 枝 1）。
            # 黄昏的算法只有一个：**用最短的路凑出今晚的光**。
            # 有木有草先上营火（烧 270 秒，撑得过整夜）；否则凑火把的 2+2。
            # 黄昏的 gain 给到 0.86~0.90，压过一切其他动作——没光必死，
            # 这时候还在挖矿砍树就是本末倒置。
            if dusk and torch_have == 0:
                logs = w.count("log")
                if logs >= 2 and grass >= 3:
                    out.append(Option("craft", {"name": "campfire"}, 0.90, 0.28,
                                      f"黄昏了，先上营火（木 {logs}/2 草 {grass}/3，烧 270 秒比火把稳）"))
                elif logs >= 2:
                    out.append(Option("gather", {"product": "cutgrass", "target": 3}, 0.88, 0.28,
                                      f"黄昏倒计时：草 {grass}/3（生营火要它，比火把撑得久）"))
                elif grass >= 2 and twigs >= 2:
                    out.append(Option("craft", {"name": "torch"}, 0.86, 0.15,
                                      "黄昏了，先把火把做出来保命"))
                elif twigs < 2:
                    out.append(Option("gather", {"product": "twigs", "target": 2}, 0.88, 0.28,
                                      f"黄昏倒计时：枝 {twigs}/2（火把底线）"))
                else:
                    out.append(Option("gather", {"product": "cutgrass", "target": 2}, 0.88, 0.28,
                                      f"黄昏倒计时：草 {grass}/2（火把底线）"))
            else:
                # ---- 常备底仓：滞回补货（用户点破的"左走右走"）----
                # 旧逻辑是三档各自判断、`grass < 20 就 gather(target=20)`：
                # 只要没满，每轮都回来补一格；而 gather 一次只采到几根就
                # 超时返回，于是"采一点 → 被探索/科技抢走 → 回来再采一点"。
                # 真机量化：1441 格路程只推进 509 格，59 段里 15 段在掉头。
                #
                # 现在两档阈值：跌破 LOW 才启动一次"补到 HIGH"的任务；
                # 任务期间给 0.80 的高收益一路做到达标；LOW~HIGH 之间
                # **完全不产生采集选项**，角色去干正事（沿海绕圈 / 推科技）。
                # 这就是用户说的"满足一组就去做下一件事，消耗到一定程度再补"。
                if self.restock is None:
                    # 冷却期内不重启：这 product 刚因"采不到"被放弃过，
                    # 立刻重启只会重蹈覆辙。让 explore 先走出这片秃地。
                    def _cooling(product: str) -> bool:
                        until = self.restock_cooldown.get(product)
                        return until is not None and self._tick < until

                    # 两样都缺时先补更缺的那一样，避免"草 20 枝 0"的失衡
                    # （旧版草采满才轮到枝，夜里造不出火把死过好几次）。
                    if grass < RESTOCK_LOW and twigs < RESTOCK_LOW:
                        # ★ 两样都缺也要看冷却。旧版这条分支直接挑更缺的那一样，
                        #   完全跳过 _cooling()——而"两样都缺"正是最常见的局面
                        #   （草和枝总是一起被消耗），于是冷却形同虚设：
                        #   超时/连败写进去的 restock_cooldown 一次都不会被读到。
                        _g_ok = not _cooling("cutgrass")
                        _t_ok = not _cooling("twigs")
                        if _g_ok and _t_ok:
                            self.restock = "twigs" if twigs <= grass else "cutgrass"
                        elif _g_ok:
                            self.restock = "cutgrass"
                        elif _t_ok:
                            self.restock = "twigs"
                        else:
                            self.restock = None
                    elif grass < RESTOCK_LOW and not _cooling("cutgrass"):
                        self.restock = "cutgrass"
                    elif twigs < RESTOCK_LOW and not _cooling("twigs"):
                        self.restock = "twigs"
                    elif grass < RESTOCK_LOW or twigs < RESTOCK_LOW:
                        # 两样都欠底仓但都在冷却（附近真没资源）→ 不锁补货，
                        # 落到底下的 explore 兜底去换地方，等冷却过了再补。
                        self.restock = None
                    else:
                        self.restock = None
                    if self.restock is not None:
                        self.restock_ticks = 0
                        # ★ 只有换了 product 才清零失败计数。旧代码每次重启
                        #   都清零，于是"连续 3 次采不到"这条路径同样永远
                        #   数不到 3——冷却机制等于没有。同一 product 的重启
                        #   是接着数：它记的是"这一带这个资源采不到"，
                        #   不是"这一轮这个任务失败了几次"。
                        if self.restock != self.restock_fail_product:
                            self.restock_fails = 0
                if self.restock is not None:
                    cur = w.count(self.restock)
                    # 黄昏让位给保命（0.86~0.90）；白天 0.80/1.22=0.656 压过
                    # collect flint(0.536) / mine(0.523) / explore(0.477)，
                    # 只有"一本材料齐了"的 tech_up(0.952) 能打断——合理。
                    # ★ 资源池（用户 11:13 定调）：任务一次带上**所有**欠
                    # 配额的资源（草/枝/燧石/碎石），谁近采谁、路过就捡，
                    # 全部达标才收工——不再"采草就光采草"，也不为单项
                    # 资源专门跑一趟远路。触发/冷却记账仍按触发项走。
                    # ★ 目标分三档（用户 13:08）：草/枝追囤货档，石/燧/金
                    # 只追建家档（_pool_high）——出生地没有 rock，池子里
                    # 对石头开 40 的单子就是死磕。
                    pool = [[q, _pool_high(q)]
                            for q in ("cutgrass", "twigs", "flint", "rocks")
                            if w.count(q) < _pool_high(q)]                    # ★ 饿着肚子不补货。补货是"为未来囤料"，眼前快饿死了还去
                    #   清石头配额，就是把命换成几块燧石。第 1 世死亡档
                    #   （logs/deaths/death_L001_20261126_045555.json）的
                    #   trail 逐帧记录了这一幕：饱食 0.2% 时 18 帧同一
                    #   gather_pool(flint/rocks)，血量线性掉到 0。
                    #   这里直接不生成选项、并把 restock 任务作废，让位给进食链。
                    if w.hunger < 0.35:
                        self.restock = None
                        pool = []
                    if pool:
                        # ★ 文案里的目标数必须是池子真正追的那个数（_pool_high），
                        #   不是补货任务的 _stock_high。旧版写 `{cur}→{_stock_high}`
                        #   于是同一句 why 自相矛盾：`0→40 触发，全池一起清
                        #   （cutgrass0/12 twigs4/12）`——40 和 12 是两个目标。
                        #   日志是排查唯一依据，不能自己跟自己打架。
                        _th = _pool_high(self.restock)
                        out.append(Option("gather_pool", {"pool": pool},
                                          0.70 if dusk else 0.80, 0.22,
                                          f"补货池：{cur}→{_th}"
                                          " 触发，全池一起清（"
                                          + " ".join(f"{q}{w.count(q)}/{h}"
                                                     for q, h in pool) + "）"))

        # ---- 世界交互：能激活的先激活，能锤的锤掉 ----
        # 复活石激活后死一次能原地复活，等于多一条命。看到就先去点。
        act_targets = w.activatables(20.0)
        if act_targets:
            out.append(Option("activate", {}, 0.62, 0.25,
                              f"有 {act_targets[0].get('prefab')}，先去激活（多一条命）"))

        hammer_targets = w.hammerables(14.0)
        if hammer_targets and w.is_day:
            if w.count("hammer") > 0:
                out.append(Option("hammer", {}, 0.40, 0.35,
                                  f"{hammer_targets[0].get('prefab')} 能锤，拆了拿材料"))
            elif (w.count("twigs") >= 3 and w.count("rocks") >= 3
                  and w.count("cutgrass") >= 6):
                out.append(Option("craft", {"name": "hammer"}, 0.42, 0.30,
                                  "附近有能锤的东西，先造把锤子"))

        # ---- 资源：木头。营火、工具、建筑都要它 ----
        # 这条以前完全没有：AI 从不砍树，于是"造营火"这个选项永远凑不齐材料，
        # 建筑与烹饪整条链都是死的。资源不是状态，是"以后能做的事"的原料。
        # 只白天砍：黄昏/夜里手上要么举火把、要么在火堆旁，换斧头会丢光，
        # 用户抓到过"举着火把砍树"——就是这里放开了 dusk。
        # 木头目标：科技没起来时"够一本"就够了——researchlab 只要 4 木，
        # 砍到 8 等于在同一片林子里多耗一倍时间，而这些时间本该用来找矿。
        # 一本立住（tech_rank>=1）之后再按 8 囤（火坑 2 + 营火 2 + 后续建筑）。
        log_target = 4 if self.tech_rank == 0 else 8
        if (w.is_day and w.count("log") < log_target
                and (w.count("axe") > 0 or w.equipped == "axe")):
            # 木头是一本/火坑/营火的硬材料。gain 抬到压过"常备底仓采草"——
            # 否则 AI 在 D0 死磕采草到 40，科技链（砍树→造一本）永远排不上
            # （真机：D0 17 次 gather 采草，chop 一次没轮到，一本缺 log×4）。
            # cost 也从 0.45 降到 0.30：光抬 gain 不够——score=gain/(1+cost)，
            # 0.68/1.45=0.47 还是输给采草的 0.66/1.32=0.50，有斧头也不砍树。
            out.append(Option("chop", {"target": log_target},
                              0.68 if w.count("log") < 4 else 0.50,
                              0.30,
                              f"木头 {w.count('log')}/{log_target}"
                              + ("（一本要 4）" if self.tech_rank == 0 else "（火坑2+营火2）")))

        # ---- 金矿：稀有资源，看到就挖 ----
        # 金块是科技链硬通货（一本 1 金、冰箱 2 金），金矿（rock2）比普通
        # 石头稀有得多。之前只在"造科技缺金"时才挖，平时路过金矿看都不看，
        # 用户抓到的"碰到金矿也不挖一下"。看到就挖，收益压过普通石头。
        #
        # ★ 用户 2026-11-06 23:47「路上的燧石、金矿，你要捡一下」：
        #   旧条件是 `w.is_day`，夜里/黄昏看到金矿一律无视。夜里举着火把
        #   路过金矿是能挖的（有光源就不掉血），只把"看得到且安全"作为
        #   闸门，不拿白天当唯一窗口。夜里额外要求手上有光，否则黑暗扣血。
        _can_work = w.is_day or self._lit(w)
        if _can_work and w.gold_rocks(20.0):
            # 金矿稀有，看到就挖，优先级压过草枝/石头这些普通储备（0.47/0.31）。
            # 但金矿是"为未来囤料"，不解决眼前的饿——第 8 次死亡（lived 11 天，
            # cause=unknown 实为饥饿）：D6 饱食 28% 还在执着挖金矿（gain 固定
            # 0.72，饥饿濒死降权 +0.167 压不住），缺镐子挖不动、反复失败，
            # 被钉在矿区活活饿死。让金矿收益随饥饿衰减：饱食越低，挖金越不值，
            # 让觅食/吃压过囤料。
            # 第 22 次死亡（life2 D1 tallbird，lived 1 天）：day1 白天 hp100%
            # 冲去挖金矿，被护巢型高脚鸟打死。金矿（rock2）在饥荒地图里常与
            # 高脚鸟巢（tallbirdnest）同区生成，高脚鸟护巢（DEFEND_DIST=12 格）
            # 主动追打、每下 50 血（2 秒一咬，3 口秒杀）。挖矿连挥的十几秒里
            # 人站矿边不动，reflex 每 0.6s 才让位一次，而高脚鸟 walk=6 与人
            # 同速、flee 拉不开距离——等 flee 跑起来血已经掉到死线。看到金矿
            # 就冲，等于拿命换金块。金矿旁 18 格内有 tallbird 就整项跳过，
            # 宁可这趟不挖，也别贴脸挨 50 血。
            if not any(str(t.get("prefab")) == "tallbird"
                       and float(t.get("dist") or 99) < 18.0
                       for t in threats):
                gold_gain = 0.72 * min(1.0, w.hunger / 0.60)   # 饱食≥60% 全额，越低越折
                # 没镐子挖不动——看到金矿也只能先记着，让位去凑燧石（同 mine rocks）。
                if w.count("pickaxe") == 0 and w.equipped != "pickaxe":
                    gold_gain = 0.25
                # target：一本只要 1 块金。以前固定 8，看到金矿就要挖到 8 块，
                # 一本永远"在挖金的路上"。科技没起来时只挖够用的量，
                # 等一本立住再谈为二本囤料（二本要 4 金）。
                gold_target = 2 if self.tech_rank == 0 else 8
                out.append(Option("mine", {"kind": "goldnugget", "target": gold_target},
                                  gold_gain, 0.30,
                                  f"附近有金矿，挖了（金块稀有，一本差 {max(0, 1 - w.count('goldnugget'))} 块）"))
            # else: 金矿旁有高脚鸟，跳过，留给 flee/其他目标处理

        # 一本的硬门槛：1 个金块。附近视野里没金矿也不能干等——主动去找。
        # mine 技能在"附近没有可挖的"时会 explore 一段再找（skills.py），
        # 正好和"死磕全图探索"同一条腿。没有这条，角色只会挖石头囤到 20，
        # 然后 tech_up 反复报"goldnugget 差 1"，一本永远差那一块金。
        # ★ 但没镐子时同样必须让位（和 mine rocks 一个道理）：挖金矿也要镐子，
        #   pickaxe = 枝×2 + flint×2。真机新世界 D0 就是死在这：
        #   mine(gold) 一直拿 0.75 的分，反复"没有镐子：flint 差 2"失败，
        #   而旁边 2 个 rock1 干看着，explore 找燧石的路一直被压着。
        if (w.is_day and self.tech_rank == 0 and w.count("goldnugget") < 1
                and not w.gold_rocks(20.0)):
            has_pick = w.count("pickaxe") > 0 or w.equipped == "pickaxe"
            out.append(Option("mine", {"kind": "goldnugget", "target": 1},
                              0.75 if has_pick else 0.25, 0.30,
                              "一本差 1 个金块，主动去找金矿"
                              + ("" if has_pick else "（还没镐子，先找燧石）")))

        # ---- 背包维护：满了先清一格 ----
        # 15 格塞满之后**什么都捡不进来**：石头、金块躺在地上也拿不了，
        # 一本的 4 石 1 金永远凑不齐。真机第 2 世 D2：包 15/15（pinecone 6、
        # petals 6、红蘑菇…全是顺手捡的边角料），人还在专心砍树找矿，
        # 就算走到矿区也是空手回来。缺料时清包压到 0.92，先腾出格子再谈别的。
        if w.is_full:
            need_mat = (w.count("rocks") < 4 or w.count("goldnugget") < 1
                        or w.count("log") < 4)
            out.append(Option("drop_junk", {}, 0.92 if need_mat else 0.40, 0.10,
                              "背包满了，捡不进材料，先清一格垃圾"))

        # ---- 资源储备：石头。火坑 12 石、科技 4 石、墙和工具都要它 ----
        # 石头是"建家"和"科技"的硬通货。常备 1 组（20），不满才挖、满了就停。
        # 不提前储备，等要造火坑才发现 0 石头、再满地图找矿就太晚了。
        # gain 抬到压过"常备底仓采草"：石头是一本(4)/火坑(12)/二本砖(6)的
        # 硬材料，优先级不该低于"多囤几根草"。真机上 D0 采草 17 次、mine 一次
        # 没轮到，一本缺 rocks×4，就是这里 gain 太低被采草压死。
        # mine 技能内部会先造镐子（枝+燧石），没燧石就失败降权，回到捡燧石。
        # 石头目标同理：一本只要 4 石，挖到 20 是在同一片矿区多耗五倍时间。
        #
        # ★ 三档需求（用户 2026-11-06 13:08 定调：「碰到石头地图有很多就
        #   一直采，没有也不影响探图，不死磕」）：
        #   - 一本底线 4（最低需求）：有镐就挖，路过矿区抬分插队；
        #   - 建家档 20：**只有视野内有岩石（rock1/rock2，≈ 石地图）时**
        #     停一站就地挖满——这时候挖矿效率高、不算打断主线；
        #   - 荒地（视野内没矿）一律压到 0.15 让位探图：石头靠补货池
        #     顺路 + 路过矿区再补，绝不为它绕路。
        rocks_target = 4 if self.tech_rank == 0 else 20
        if w.is_day and w.count("rocks") < rocks_target:
            # cost 0.45→0.30：光抬 gain 不够，0.68/1.45=0.47 还是输给
            # 采草的 0.66/1.32=0.50，有镐子也不挖石头、一本永远缺 rocks×4。
            #
            # ★ 但"没有镐子"时必须让位。真机 events 里全是这个死循环：
            #   mine(0.523) → 没有镐子：pickaxe 缺 flint×2 → 失败 → explore
            #   → 又 mine → 又没有镐子……一天烧完，石头还是 0。
            #   镐子 = 枝×2 + flint×2，flint 只能捡/靠探索发现。没镐子时
            #   挖矿这条根本走不通，得把位子让给 explore（发现燧石的手段）
            #   和 collect flint。判定用"手边/背包有没有镐子"，而不是猜。
            has_pick = w.count("pickaxe") > 0 or w.equipped == "pickaxe"
            boulders = w.rock_boulders(18.0)
            if has_pick and boulders:
                # 矿区就在眼前：一本档 1.30（1.0 分）、建家档 1.50
                # （1.15 分），都压过白天提权 explore（~1.12）——顺路
                # 停一站挖满，正是"碰到石地图就一直采"。
                mine_gain = 1.30 if self.tech_rank == 0 else 1.50
            else:
                # 没镐子 / 这里不是石地图：让位（同 collect flint 的
                # "视野内没有就压下去"，扫图本身就是遇见矿的手段）。
                mine_gain = 0.68 if has_pick else 0.25
                if not boulders:
                    mine_gain = min(mine_gain, 0.15)
            out.append(Option("mine", {"kind": "rocks", "target": rocks_target}, mine_gain, 0.30,
                              f"石头 {w.count('rocks')}/{rocks_target}"
                              + ("（一本要 4）" if self.tech_rank == 0 else "（火坑12+二本砖6）")
                              + (f"（视野内 {len(boulders)} 块矿，就地挖）" if boulders and has_pick
                                 else "" if has_pick else "（还没镐子，先找燧石）")))

        # ---- 资源储备：燧石。斧头/镐子的命门 ----
        # 燧石是"镐子"的原料（枝+燧石），镐子是"挖石头"的前提，石头是
        # "科技机器"的原料——燧石断了，整条科技链从第一步就卡死。第 11/12 次
        # 死亡（D1 夜里）surface 上是黑暗，但根子在白天：tech_up 反复报
        # "没有镐子：造 pickaxe 失败（材料不足，还缺 flint x2）"，白天只顾
        # 探图/推科技，从没主动捡过燧石。燧石是地上掉落物、靠 pickup，之前
        # 没有任何 Option 去捡，只有饿时（food=True）的 _pickup_nearby 顺手
        # 带一下——不饿时燧石躺在脚边也没人捡。补一个"捡燧石"的底仓项，
        # 让它像草枝石头一样成为常备，科技链才推得动。
        #
        # 但 flint 只能靠 pickup、不能 gather，它是否在附近取决于地图生成——
        # 森林生态图（第 37/38/39 死）视野内根本没有 flint 掉落物，collect
        # 反复"没捡够（0/4）"、然后 explore 2 段又回来 collect，一整天烧在这
        # 个不存在的资源上，既不找食物（seeds 很快吃光）也不备过夜材料（草枝
        # 归零），夜里黑暗/spider 收场。视野内没有 flint 时 collect 必败，该把
        # gain 压到 explore 之下——扫图（explore）本身就是发现 flint 的手段，
        # 让它去"路过发现"而不是"原地死磕"。
        #
        # ★ 目标 4→8（建家档，用户 13:08 三档定调）：4 是镐斧底线（最低
        # 需求），8 是出门充裕量；囤到 20 属于最好档，只靠路过矿区挖
        # rock1 顺手掉、永不专程追。眼前没有燧石时同样压 0.15 让位探图。
        flint_home = strategy.home_target("flint") or 8
        if w.is_day and w.count("flint") < flint_home:
            has_flint_nearby = bool(w.dropped("flint"))
            flint_gain = 0.75 if has_flint_nearby else 0.15
            out.append(Option("collect", {"kind": "flint", "target": flint_home},
                              flint_gain, 0.40,
                              f"常备底仓：燧石 {w.count('flint')}/{flint_home}（镐子斧头都要它）"))

        # ---- 天没黑就把手上的火把收起来（day + dusk）----
        # 火把装备在手上就持续烧燃料（一根只烧 75 秒）。黄昏造出来时引擎
        # 会自动装备，若不主动收，一整个下午/黄昏白烧掉大半根。
        #
        # ★ 旧版这条 gain 只有 0.22 → 后来 0.95，仍输给白天提权的 explore：
        # score = gain/(1+cost)，unequip 0.95/1.02=0.93 < explore
        # 1.25/1.12=1.12——整个白天一根白烧，用户 11:43 又抓到一次。
        # 收火把是零风险单动作（一轮完成、省 75 秒燃料），gain 给 1.40：
        # 1.40/1.02=1.37 > 白天提权 explore 1.13，稳赢一轮后 equipped=None
        # 选项自动消失，巡线无缝续上。
        # 夜里没光那条 1.00 只在 is_night 触发，两者条件互斥不冲突。
        # 范围用 not is_night：黄昏天也没黑，同样不需要光。
        if not w.is_night and w.equipped == "torch":
            fuel = f"（燃料剩 {w.hand_fuel:.0%}）" if w.hand_fuel is not None else ""
            out.append(Option("unequip", {}, 1.40, 0.02,
                              f"{w.phase} 天没黑，火把收进包别白烧{fuel}"))

        # ---- 生火堆：夜里既能照明又能烤东西，是"能生火"这个目标的落点 ----
        # 火把只烧 75 秒、只能照明；火堆能烧 270 秒、能烤、能取暖。
        # 分两档触发：
        #   - 黄昏/夜里：有木有草就生火堆（照明+取暖+省火把），不要求有吃的；
        #     以前这里加了 raw_food_n>=2 的门槛，结果"夜里没东西烤就不生火、
        #     只举火把"，用户要的"能生火"迟迟落不了地。
        #   - 白天：只有有生食要烤才生，否则白天生火纯浪费。
        # 数"份数"不是"种类数"：3 颗浆果是 3 份，不是 1 份。
        if not w.fire() and w.count("log") >= 2 and w.count("cutgrass") >= 3:
            if w.is_dusk or w.is_night:
                # 营火是过夜的正解：烧 270 秒 ≥ 黄昏+夜（约 180 秒），
                # 火把只烧 75 秒，一根绝对撑不过整夜——靠火把"续光"是死路，
                # 续不上的那一晚就是 darkness（第 1 世 D8 就是这么死的）。
                # 所以黄昏/夜里只要木草够，宁可花材料上营火，别赌火把。
                out.append(Option("craft", {"name": "campfire"},
                                  0.88 if w.is_dusk else 0.80, 0.28,
                                  "天黑生火堆：烧 270 秒，比火把稳，还能烤东西"))
            else:
                # ★ 哪些东西"烤了有增益"查 strategy.cook_to()，别在这里硬编码
                #   食物名清单——知识库 FOODS 里有 cooked 映射的都算，新增食物
                #   （仙人掌肉等）自动生效，不用改决策层。
                raw_food_n = sum(q for n, q in (w.counts or {}).items()
                                 if q > 0 and strategy.cook_to(n) is not None)
                if raw_food_n >= 2:
                    out.append(Option("craft", {"name": "campfire"}, 0.30, 0.30,
                                      "生个火堆：能烤东西，也省火把"))

        # ---- 火在烧 + 有生食 → 顺手烤了 ----
        # 生火是第一步，烤是第二步。以前"烤"绑在 cook_and_eat 里、只在饿的时候
        # 触发，于是夜里生了一堆火、手里有生食却站着不烤——等饿了才想起来，
        # 火早灭了。用户抓到"放下火堆不烤食物"就是这里断的链。
        # 烤食纯赚（饱食 +33%、还回理智），火已经在烧，不烤就是浪费这堆火。
        if w.fire() and any(strategy.cook_to(x) is not None for x in w.bag_food()):
            out.append(Option("cook", {}, 0.30, 0.10, "火在烧，把生食烤了"))

        # ---- 怪物肉 → 锅 → 肉丸（用户 17:31「打蜘蛛获取肉，做肉丸吃」）----
        # 怪物肉生吃 -20血-15智、烤熟仍掉理智，唯一正确吃法是下 cookpot。
        # 肉丸是锅的烹饪产物（preparedfoods.lua:148），不是 craft 配方。
        # 有锅在附近就投料；没有锅则把"造锅"推成科技目标（需一本）。
        if strategy.needs_cookpot(w.counts):
            pot_near = any(str(e.get("prefab")) == "cookpot"
                           and float(e.get("dist") or 99) <= 12.0
                           for e in w.entities)
            if pot_near:
                ing = strategy.meatball_ingredients(w.counts)
                if ing:
                    out.append(Option("cook_meatballs", {"slots": ",".join(ing)},
                                      0.72, 0.15,
                                      f"有怪物肉，下锅做肉丸（{'+'.join(ing)}）"))
            elif self.tech_rank >= 1:
                out.append(Option("ensure", {"name": "cookpot"}, 0.58, 0.45,
                                  "有怪物肉但没锅，先造一口 cookpot 做肉丸"))
        # 锅煮好了就收（stewer.done）：不收的话食材一直占着锅，下一轮
        # needs_cookpot 还会推 cook_meatballs，形成空转。
        if any(str(e.get("prefab")) == "cookpot"
               and e.get("done") for e in w.entities):
            out.append(Option("harvest_pot", {}, 0.70, 0.10,
                              "锅煮好了，收肉丸"))

        # ---- 造长矛 / 草甲：别拿斧头挨打（用户 17:31「不会造长矛」）----
        # WEAPONS 里列了 spear 却从来没有"造长矛"的 Option，真机一直
        # 拿 axe 当武器，D5 hp21% 掉十几秒不回升。长矛需 SCIENCE_ONE，
        # 所以必须先有一本；材料 2枝+1绳+1燧（base.json）。
        if (self.tech_rank >= 1 and w.count("spear") == 0
                and w.equipped != "spear" and not w.is_night):
            out.append(Option("craft", {"name": "spear"}, 0.60, 0.20,
                              "造长矛：打蜘蛛/猎犬比斧头疼得多"))
        if w.count("spear") > 0 and w.equipped != "spear":
            out.append(Option("equip", {"name": "spear"}, 0.55, 0.10,
                              "把长矛装上，别空手挨打"))

        # ---- 物品用途：攒够材料就该把它变成装备 ----
        # 知识在 strategy.CRAFT_FROM / ITEM_VALUE，不在这里硬编码"花环干嘛用"。
        # 花环 = 12 花瓣，戴上**持续回理智**；攒够就造，不看当前理智高低
        # （用户："花我会造一个花环，能提升 sanity 回复"）。
        # 旧版只在理智低时才造，而理智低时采花 target=6 永远凑不到 12，
        # 清背包又把 <12 的花瓣丢掉——三处打架，台账里花环 0 次。
        if strategy.flowerhat_ready(w.counts, w.equipped):
            out.append(Option("craft", {"name": "flowerhat"}, 0.78, 0.18,
                              f"花瓣 {w.count('petals')}/12，造花环戴上持续回理智"))

        # ★ 通用"攒够材料 → 造对应装备"：查 strategy.craft_from()，
        #   别只认花环一个。知识库里 cutgrass→strawhat（草帽）、
        #   twigs→trap（草陷阱）以前是孤儿条目，决策层从没查过。
        #   只有在本世没造过、材料达到知识库 target、且该装备不在身上时才推。
        for mat in ("petals", "cutgrass", "twigs"):
            item_name = strategy.craft_from(mat)
            if not item_name or mat == "petals" or item_name in self.tried:
                continue          # 花环上面单独处理；陷阱有自己的分支
            need = strategy.stock_target(mat)
            if need <= 0 or w.count(mat) < need:
                continue
            if w.count(item_name) > 0 or w.equipped == item_name:
                continue
            out.append(Option("craft", {"name": item_name}, 0.40, 0.30,
                              f"{mat} 攒够 {need}，造 {item_name}（知识库用途）"))

        # ---- 初始工具集：1 镐子 + 1 斧子（用户 2026-11-07 13:58 定调）----
        # 「先做 1 个砍石头的镐子，1 个砍木头的斧子。-- 初始工具集」
        # 这两个是全部资源采集的入口（镐子挖石/金，斧子砍树），开局就该
        # 各备一把，而不是等挖矿/砍树时才临时造（那时往往已经缺 flint）。
        # 配方都是 NONE（无需科技）：axe = 枝1+燧1，pickaxe = 枝2+燧2。
        # gain 抬到 0.5：初期"有工具"比"多囤几根草"重要，但别压过生存
        # （濒死觅食/夜里续光仍是最高优先）。
        if (w.count("pickaxe") == 0 and w.equipped != "pickaxe"
                and w.count("twigs") >= 2 and w.count("flint") >= 2):
            out.append(Option("craft", {"name": "pickaxe"}, 0.50, 0.20,
                              "初始工具：造 1 把镐子（挖石头/金矿的入口）"))
        # ---- 能力储备：斧头。它不是状态，是"以后能做的事"的门票 ----
        if (w.count("axe") == 0 and w.equipped != "axe"
                and w.count("twigs") >= 1 and w.count("flint") >= 1):
            out.append(Option("craft", {"name": "axe"}, 0.50, 0.20,
                              "初始工具：造 1 把斧头（砍树的入口）"))

        # ---- 草陷阱：兔子的正确抓法（用户教训：追兔子是白费劲）----
        # 兔子跑得快追不上，草陷阱（6草2枝、无需科技）放兔子洞旁等它自己进。
        # 食物储备少 + 材料够 + 本世没造过几个时才造，排在生存压力之后。
        # 见 knowledge/strategy/creatures.md。
        # ★ 陷阱名查 strategy.trap_for("rabbit")，不硬编码；本世最多造 2 个
        #   （craft 技能看 count("trap")，陷阱放下地 count 归零会无限重造）。
        trap_name = strategy.trap_for("rabbit")
        rabbit_seen = any(str(e.get("prefab")) == "rabbit" for e in w.entities)
        if (trap_name and rabbit_seen and self._traps_built < 2
                and w.food_total < 6
                and w.count("cutgrass") >= 6 and w.count("twigs") >= 2):
            out.append(Option("craft", {"name": trap_name}, 0.52, 0.20,
                              "食物少，造草陷阱抓兔子（追是追不上的）"))

        # ---- 好奇心：做没做过的事 ----
        # 这不是"探索"的同义词：探索是走没走过的路，这是**做没做过的事**。
        # 只挑材料有富余（≥2 倍）的、且从没造过的配方，避免为了好奇
        # 把过夜的火把材料花掉。每一笔都进台账，跨局累积。
        if not w.is_night:
            fresh = self._untried_recipes(w)
            if fresh:
                name = fresh[0]
                # 立刻记下：一个配方一局只"好奇"一次。试完不管成败都不再重复——
                # 失败也是知识，重试只是浪费材料。
                self.tried.add(name)
                out.append(Option("craft", {"name": name}, 0.48, 0.30,
                                  f"没造过 {name}，材料有富余，试试看"))

        # ---- 发展：科技 / 建家 ----
        # 和"活着"不一样：这两件事的收益不在当下，而在后面几十天。
        # 所以 gain 不按缺口算，而按"这一步解锁了什么"算。
        # 顺序：科技 → 家 → 更远的科技。背包挂在科学机器上，火坑要 12 块石头。
        #
        # 只白天做：科技/建家要砍树挖矿（手持工具，白天才安全），而且它们是
        # 多材料的多步项目。黄昏该把时间留给"备火把/生火"的过夜准备，别两头
        # 都做、互相抢材料——用户抓到的现场：造科技机器缺镐子、镐子缺燧石，
        # 正该去找燧石，结果黄昏的"过夜预算"抢了先造火把，把树枝吃掉了，
        # 镐子更造不出来。把时段切开，这种冲突就没了。
        if w.is_day:
            if self.tech_rank == 0:
                # 科技优先级要压过"采花回理智/找吃"——否则三围永远在补、科技
                # 永远排不上（真机 D8 木头 0、一本未造，就是被理智40%采花+饱食
                # 59%找吃长期压着）。0.72 让它在三围"还凑合"(理智>55%)时就推科技，
                # 只在理智<50%(有影怪)时才先回理智。
                #
                # 但科技不能"缺料硬试"：researchlab = 1金 + 4木 + 4石，
                #   4木 要 axe（枝+燧石），4石 要 pickaxe（枝+燧石），
                #   所以整条链的命门是 **flint（燧石）**。燧石不足时，axe/pickaxe
                #   都造不出，砍不了树挖不了矿，tech_up 只会反复报
                #   "log 差 4 / rocks 差 4 / 没有镐子：pickaxe 缺料（flint 差 N）"。
                #   真机一天 tech_up 试 20+ 次全失败（第 13~16 次死亡、以及本轮
                #   4 个未分析死亡里的 L001/L002/L003 全都是这个空转）。修复：
                #   tech_up 的 gain 随"原料缺口"衰减——燧石/木头/石头没就绪时，
                #   让"备料"（collect flint / chop / mine）压过它，先把命门补上，
                #   再回来一次推成，而不是在"试→失败→explore→再试"里空转一整天。
                tech_gain = 0.72
                tech_cost = 0.48
                # researchlab = goldnugget×1 + log×4 + rocks×4（真机 recipes 实测）。
                # 三种状态分开算，别用一串 elif 互相掩盖：
                ready = (w.count("log") >= 4 and w.count("rocks") >= 4
                         and w.count("goldnugget") >= 1)
                if ready:
                    # ★ 材料齐了：这是"死磕一本"的关键一刀。
                    # 之前材料齐了也只是 gain 0.72 / cost 0.48 → score 0.486，
                    # 还是输给 chop 的 0.523（而 chop 的 target 是 8），于是
                    # 角色砍到 8 木、挖到 20 石，一本永远"差一步没造"。
                    # 材料齐 = 造一本只差一个动作，cost 应该几乎为 0、
                    # gain 给到顶格，压过一切囤料/探索/好奇。
                    tech_gain, tech_cost = 1.00, 0.05
                elif w.count("flint") < 2:
                    # 没燧石 → 斧头/镐子都造不出 → 料也备不了，科技必卡。
                    # gain 压到 0.30，让 collect flint 稳稳压过它先去找燧石。
                    tech_gain = 0.30
                else:
                    # 有工具、但木头/石头/金子还差：降权让 chop/mine 先跑，
                    # 别在原地"试→失败→explore→再试"空转一整天。
                    tech_gain = 0.55
                out.append(Option("tech_up", {"rank": 1}, tech_gain, tech_cost,
                                  "还没有科技机器：背包、箱子、二本全挂在它后面"))
            elif self.tech_rank == 1:
                # 二本（researchlab2 = 4板2砖2晶体管 = 16木12石4金，晶体管是配方
                # 2金+1石砖，不是打怪掉落）。一本有了就接着升——冰箱、锅、长矛、
                # 木甲、猪头帽全挂在二本后面，这是"建家+科技"的核心里程碑。
                out.append(Option("tech_up", {"rank": 2}, 0.66, 0.48,
                                  "一本有了，升二本：冰箱/锅/装备全挂在它后面"))
            # 火坑（firepit = 2木12石）无科技门槛（tech=NONE），不用等科技机器。
            # 之前错误地挂在 tech_rank>=1 后面，逼角色先找金子造科技机器才能安家，
            # 结果"没早点建家"——火坑是家的核心（永久光源、省火把），第 2 天就该立。
            # 箱子（需科技）由 build_base 技能内部自行处理：没科技就只造火坑。
            if not self.base_built and w.day >= 2:
                out.append(Option("build_base", {}, 0.45, 0.60,
                                  "该有个落脚点了：火坑省火把，箱子省格子"))

        # ---- 背包：只要草和枝、不占手，黄昏也能做（有科技机器就行）----
        # 背包是最实用的装备（8 格 → 15 格），用户明确"抓紧造"。一本一立起来
        # 就马上做，优先级压过建家（0.45），仅次于科技机器。
        if not dark and self.tech_rank >= 1 and w.equipped != "backpack" \
                and w.count("backpack") == 0:
            # gain 0.58→0.75、cost 0.35→0.20：背包是"能多带多少东西"的地基，
            # 一本一立起来就该立刻做。以前 score 只有 0.43，容易被囤料/探索
            # 压住，结果一本都有了还长期 15 格，路上东西一直捡不下
            # （用户："没有建造过背包，路上材料食物没捡很多"）。
            out.append(Option("make_backpack", {}, 0.75, 0.20,
                              "背包还没造：格子不够周转，先造（4 草 4 枝）"))

        # ---- 夜里：举着火把就继续干，别站着 ----
        # 以前这里有个 rest 选项，结果是"天一黑就杵着不动"。
        # 火把能烧 75 秒、夜里只有 60 秒——举着火把的每一秒都是资源，
        # 站在那儿等天亮等于白烧。而且 DS 里 rest 根本不回血，纯浪费。
        # 所以夜里只在"看不见"或"血低"时才停，其余照常探索/采集。

        # ---- 探索：状态都满时才冒头的溢出行为 ----
        # 夜里只要手里有光就照样走：这是用户明确要求的（举着火把还能动）。
        if not w.is_night or not dark:
            calm = 1.0 - max(hd, pd, sd)
            explore_gain = 0.20 + 0.25 * calm
            explore_cost = 0.45
            # ★ 死磕全图探索：科技还卡在"命门料"上、而视野里又没有时，
            # 探索不只是"把地图推开"，它是**唯一能发现燧石/金矿的路**。
            # 之前 explore 最高只有 0.31（0.45/1.45），被采草(0.50)和
            # mine(0.52)死死压着，于是角色靠"反复试 mine 失败"假装干活，
            # 地图永远是视野那一小块，燧石/金子永远找不到。
            # 缺料时把探索抬到备料档，并且降时间成本（探索不花材料）。
            #
            # ★ 黄昏收尾（knowledge/survival.md）：黄昏只有 120 秒，只够在
            #   附近收尾，不该再发 6 段远征。知识库写明了，决策层以前从没
            #   查过——真机黄昏照样派 legs=6 的探索，跑出去天就黑了，
            #   材料没备齐直接 darkness（21:26 那次死亡）。
            if strategy.should_head_home(w.phase):
                explore_gain = min(explore_gain, 0.35)
                explore_cost = max(explore_cost, 0.55)
            # ★ 火把 75 秒 vs 夜 60 秒（strategy.torch_outlasts_night()）：
            #   一根火把刚好撑一夜，所以夜里"续光"优先级必须高于一切探索。
            #   这个数字以前只写在注释里，现在查知识层。
            if w.is_night and not strategy.torch_outlasts_night():
                explore_gain = min(explore_gain, 0.25)
            # ★ 时段剩余时间（strategy.phase_seconds）：黄昏/夜里的探索
            #   段数按剩余秒数缩，别把 6 段（~90 秒）塞进 60 秒的夜里。
            phase_budget = strategy.phase_seconds(w.phase)
            if self.tech_rank == 0:
                if w.count("flint") < 2 and not w.dropped("flint"):
                    explore_gain = max(explore_gain, 0.62)
                    explore_cost = 0.30
                elif w.count("goldnugget") < 1 and not w.gold_rocks(20.0):
                    explore_gain = max(explore_gain, 0.60)
                    explore_cost = 0.30
            # ★ 已贴到海岸线：绕圈是「死磕全图探索」的主任务，必须压过
            # 补货(≈0.61)/囤料/捡燧石(≈0.54)，否则每走一段就被拉回去采草
            # ——真机绕圈段推进效率只有 5%，就是这么来的。
            # 只在**贴岸**(8 格内有海)时抬：站内陆仍让备料正常竞争，
            # 一本的 4 石 1 金才凑得齐。保命(0.86~1.00)仍压过它。
            if w.sea_dirs:
                explore_gain = max(explore_gain, 0.84)
                explore_cost = 0.25
            # ★ 用户的原话：「资源收集够了之后，就可以坚持很长时间去探图，
            # 就不会被打断」。这句话给的是**启动条件**：草、枝、吃的都在
            # 安全线以上时，探图不再是"没事干的溢出行为"，而是当前主任务。
            # 以前 explore 的分数上限是 0.45/(1.45)=0.31，随便一个 gather
            # （≈0.5）就能把它挤掉——于是永远走两段就回来采一格草。
            #
            # ★★ 用户 2026-11-05 晚的死亡教训（D0 夜里黑暗致死）：
            #   「先收集，草、树枝、燧石，然后开始顺着海岸线探索。」
            #   资源没备齐就出门，天一黑既没草生火也没枝做火把，直接死。
            #   所以 stocked 现在是**硬门槛**而不是加分项：草/枝/燧石不够时
            #   探索显著降权——宁可先在出生点附近把资源刮干净再出发，
            #   也不要空着手走进第一个黑夜。
            stocked = (w.count("cutgrass") >= RESTOCK_LOW
                       and w.count("twigs") >= max(2, RESTOCK_LOW // 2)
                       and w.food_total >= 3)
            if stocked:
                explore_gain = max(explore_gain, 0.74)
                explore_cost = 0.28
            else:
                # 缺口越大降得越狠。燧石单独算：镐子/斧头的命门，2 个起步。
                missing = (max(0, RESTOCK_LOW - w.count("cutgrass"))
                           + max(0, RESTOCK_LOW // 2 - w.count("twigs")))
                if w.count("flint") < 2:
                    missing += 4          # 没燧石 = 工具链断，最重
                explore_gain = min(explore_gain, max(0.18, 0.40 - 0.04 * missing))
                explore_cost = 0.55
            # 探索惯性：已经在走，就再给一点。断了自然清零（见 note_result）。
            # 这不是死锁——保命(0.86+)、饿死线、天黑无光都还在它上面。
            if self.explore_streak:
                explore_gain += min(0.05 * self.explore_streak, 0.25)
            # ★ 饿到 35% 以下：探图必须给觅食让路。explore 内部在 hunger<25%
            # 会拒绝执行（"体力撑不住了"），如果这里还靠惯性顶着不降权，
            # 就是"选中→拒绝→再选中"的无限空转——真机饱食 14% 连刷 7 次
            # explore 全是"未完成：体力撑不住了"，人站在那儿准备饿死。
            # 拒绝条件和选它的条件必须咬合：内部会拒，外部就别抬它。
            if w.hunger < 0.35:
                explore_gain = min(explore_gain, 0.22)
                explore_cost = 1.2
            # 连续失败的空转保险：同一个 explore 连试两次都没进展，别再顶。
            if self.streak >= 2:
                explore_gain *= 0.6
            # ★ 段数按当前时段剩余时间缩（strategy.phase_seconds）：
            #   一段约 15 秒，夜里只有 60 秒 → 最多 3 段，别把人扔在
            #   天黑后的野地里。白天 300 秒 → 8 段：用户 11:06 定调
            #   "边走边规划，脚步不要停"——每段方向本来就逐段重算
            #   （mode 逐段给目标），plan 级重规划越少，纯赶路占比越高。
            legs = 8 if phase_budget >= 240.0 else max(2, int(phase_budget / 20.0))
            out.append(Option("explore", {"legs": legs}, explore_gain, explore_cost,
                              f"去把地图推开（{w.phase} 限 {legs} 段，顺便找燧石/金矿）"))

        # ---- 低血避险：血掉到一半以下，缩回安全区、优先吃回血食物 ----
        # 血量缺口 pd 在此之前没有任何选项使用它——血 39% 还在砍树、找吃、
        # 探图，猎犬潮（hound，20 伤/2 秒）一贴脸，两口就把半血带走
        # （第 5 次死亡，combat/hound，D5；lessons 里同类 combat 反复出现）。
        # DS 回血主要靠吃熟食（+1~3 血），所以低血时：① 抬高"吃"的收益
        # （吃熟食回血），② 压低一切"外出冒险"的收益，让它缩在安全处
        # 而不是继续往危险里钻。血越空，避险越强。
        if pd > 0.5:  # hp < 50%
            risky = {"explore", "chop", "mine", "tech_up", "build_base",
                     "make_backpack", "activate", "hammer"}
            for o in out:
                if o.skill in risky:
                    o.cost += 1.5 + 1.5 * pd   # 低血时冒险代价陡增
                elif o.skill == "cook_and_eat":
                    o.gain += 0.35 * pd        # 吃熟食能回血，血越空越要吃
            # 低血时"采集不回血的杂料"也要降权：第 6 次死亡（combat/hound，
            # D5）就是 hp 只剩 33% 还去挖绿蘑菇（理智 50% 触发的 gather），
            # 猎犬贴脸两口带走。绿蘑菇是回理智的、花瓣是造花环的，都不回血，
            # 血快没了还低头挖这些，是把命押在"猎犬不出现"上。采能回血的东西
            # （blue_cap 生吃 +20 血）不降权，其余采集一律压低。
            heal_food = set(strategy.health_food())
            for o in out:
                if o.skill == "gather":
                    prod = (o.args or {}).get("product")
                    if prod not in heal_food:
                        # 草、枝是生火/造火把的保命材料，低血时**不能**降权——
                        # 夜里没光 = 必死，比低血更致命。第 33 次死亡（D3 dusk
                        # hp33%）就是低血避险把"采草"压死，草归零、夜里生不了火，
                        # 黑暗扣血到 0。采草采枝是"保光"，和"吃回血食物"一样是
                        # 救命动作，豁免降权。
                        if prod in ("cutgrass", "twigs"):
                            continue
                        o.cost += 0.8 + 1.0 * pd
            # 背包里若有能回血的食物，血越低越要先吃——策略知识库里蓝蘑菇
            # （生吃 +20 血）、熟肉（+3 血）都记了，这里直接查，不硬编码。
            for f in strategy.health_food():
                if w.count(f) > 0:
                    out.append(Option("cook_and_eat", {"keep": 0}, 0.60 + 0.40 * pd, 0.15,
                                      f"血 {w.hp:.0%}，吃 {f} 回血"))
                    break

        # 饥饿濒死时，挖矿/砍树这类"为未来囤料"的动作要显著降权——它们不
        # 解决眼前的饿，却把角色钉在矿边/树边挨饿、被护巢怪（tallbird）贴脸。
        # 第 7 次死亡（tallbird）：饱食 19% 还在执着挖金矿（"金块稀有"），
        # 而不是先觅食，最后饿着肚子死在矿区。饥饿越深，囤料越不值。
        if w.hunger < 0.30:
            # ★ gather_pool 一起降权：补货池（草/枝/燧石/碎石）本质就是囤料，
            #   和 mine/chop 同一类。旧版漏了它，于是第 1 世饿死时
            #   gather_pool(flint/rocks) 以 0.656 的高分压过被压制的进食链，
            #   角色站在原地一直"补货"直到饱食度归零。
            hoard = {"mine", "chop", "tech_up", "build_base", "make_backpack",
                     "gather_pool"}
            for o in out:
                if o.skill in hoard:
                    # 饱食 30%→0%，cost 从 0 线性涨到 2.5，把囤料压到觅食/吃之下
                    o.cost += 2.5 * (0.30 - w.hunger) / 0.30
        return out

    # ------------------------------------------------------------------
    def _untried_recipes(self, w: World) -> list[str]:
        """材料有富余、且从没造过的配方。"""
        try:
            import knowledge
            import ledger
        except Exception:  # noqa: BLE001
            return []
        out: list[str] = []
        # 候选来源：优先游戏实测的"现在能造"清单（mod 对每个配方调了
        # builder:CanBuild，科技 + 材料 + DLC 都判准了，草帽/陷阱/长矛这些
        # 都能进来）；旧 state.json 没有 recipes 字段时退回离线 JSON——
        # 而离线 JSON 之前 limit=12 按源码顺序取前 12 个就停，草帽排在
        # 几百名开外永远轮不到，现在 craftable() 已改为全量返回。
        candidates = w.buildable() if w.recipes else knowledge.craftable(w.counts)
        for name in candidates:
            if name in ("torch", "campfire", "axe", "pickaxe"):
                continue   # 这些是保命的，不能拿来做实验
            ing = knowledge.ingredients(name)
            if not ing:
                continue
            # 富余标准：每样材料都有 2 倍，试错成本可承受
            if not all(w.count(k) >= v * 2 for k, v in ing.items()):
                continue
            if name in self.tried:
                continue
            if ledger.tries("craft", name) > 0:
                continue
            out.append(name)
        return out

    def _failed_before(self, action: str, target: str) -> str | None:
        try:
            import ledger
            return ledger.failed_before(action, target, 3)
        except Exception:  # noqa: BLE001
            return None

    def _visible_food(self, w: World, max_dist: float = 30.0) -> tuple[str, float] | None:
        """视野内最近的可采食物。返回 (产物名, 距离)。

        用实体的 product 字段而不是实体名：浆果丛的 prefab 是 berrybush，
        产物才是 berries；胡萝卜是 carrot_planted → carrot。

        关键约束：这里挑出来的产物，必须能被 world.food_total 识别成食物。
        否则采完东西 gather 报"已够"，food_total 却数不到它，cook_and_eat
        永远不触发，角色就饿死在"采→已够→再采"的死循环里（第 2 次死亡）。
        所以判据要和 world 的 FOOD_WORDS 对齐，而不是另起一个 FOOD_PRODUCTS。
        """
        best: tuple[str, float] | None = None
        for e in w.pickables():
            prod = str(e.get("product") or "")
            if not prod:
                continue
            # 判据：产物名本身能被 world 认作食物。只认 mod 的 food 标志不够——
            # 离线模拟器没有这个字段；而 FOOD_PRODUCTS 又可能和 food_total 的
            # FOOD_WORDS 不一致（花瓣就是前车之鉴）。这里直接问 world 的判据。
            if not (any(fw in prod for fw in FOOD_WORDS) and prod in FOOD_PRODUCTS):
                continue
            d = float(e.get("dist") or 99)
            if d > max_dist:
                continue
            if best is None or d < best[1]:
                best = (prod, d)
        return best

    def _lit(self, w: World) -> bool:
        """夜里举着火把才算有光——背包里的火把不发光。"""
        return bool(w.fire()) or w.equipped == "torch"

    def _armed(self, w: World) -> bool:
        """手上有武器吗（用户 2026-11-07 00:04：「你连武器都没有，就想打怪」）。

        空手伤害 10、crow 血 25 —— 要 3 下才打死，而鸟受击后大概率直接飞走，
        没有武器时打猎成功率极低，纯耗时间。真机日志实锤：饱食 7% 反复
        hunt()，`攻击 crow（距离 11.5，血 25）` 打空 → `半径内没有可猎的动物`
        → 再走向同一个点 → 循环十几轮耗光 dusk，最后还是饿死。
        所以 hunt 选项必须过这道闸：没武器时让位给采集/找食物。
        """
        return (w.equipped in self.WEAPONS
                or any(w.count(x) for x in self.WEAPONS))

    def _my_speed(self) -> float:
        try:
            import knowledge
            return float(knowledge.player_speed())
        except Exception:  # noqa: BLE001
            return 6.0

    def _guard(self, plan: Plan) -> Plan:
        """同一动作连做多次没进展就换件事做，别死磕。

        效用制解决了"优先级排错"，但没解决"技能一直失败还一直被选"——
        失败的代价没有反馈到打分里。这条是补丁，等技能自己会报告
        "成功概率"之后可以换成动态代价。
        """
        key = f"{plan.skill}:{plan.args}"
        if key == self.last:
            self.streak += 1
        else:
            self.last, self.streak = key, 0
        # GATHER 阶段不许"连续失败 3 次就换去 explore"：补货本来就是
        # 一轮采几个、几十轮才凑满两组，换方向等于每次刚起步就被打断。
        # 补货自己有 RESTOCK_MAX_TICKS / cooldown 兜底，不会真卡死。
        #
        # ★ 但"只豁免补货类"不等于"GATHER 阶段一律不换向"。旧写法
        #   `and phase != "gather"` 把整个形态都豁免了，于是形态没切走的
        #   那段时间里进食链也能连撞 3 次不换——真机饿死档就是这么掉的：
        #   cook_and_eat 连发 3 帧"背包里没有不掉血的吃的"，第 4 帧
        #   还是 cook_and_eat，饱食度一路 0.305→0.259→0。补货可以死磕，
        #   保命动作死磕就是拿命赌一个必然的失败。
        _stuck_ok = plan.skill in ("gather", "gather_pool", "chop", "mine")
        if self.streak >= 3 and plan.skill != "explore" and (
                _mode.MODE.phase != "gather" or not _stuck_ok):
            w = getattr(self, "_w", None)
            # 夜里没光时**不能**换方向：explore 在黑暗里会被直接拒绝，
            # 换过去就是"站着等死"。宁可继续摸黑找材料——那是唯一还有意义的事。
            # 用户贴的那段日志就是这个死循环：ensure_light 失败 3 次 → explore →
            # "天黑了，不能继续乱走" → 再回来，直到血掉光。
            if w is not None and w.is_night and not (w.fire() or w.equipped == "torch"):
                self.streak = 0
                return plan
            self.last, self.streak = "explore:", 0
            return Plan("explore", {"legs": 4},
                        f"{plan.skill} 连续 3 次没有进展，换个方向", "")
        return plan
