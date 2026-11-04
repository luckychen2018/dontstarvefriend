"""策略器：目标栈 + 阶段树。

这个文件不是从头设计的，三个关键结构直接来自开源实现，各有各的血泪：

1. **阶段分离** —— 来自 `KingofTown/DS-AI`（纯行为树，单机版平均活 8.9 天，
   比 19 条规则的 FAtiMA-Walter 的 1.8 天高一个量级）。
   它是 `WhileNode(IsDay)` / `IsDusk` / `IsNight` 三个独立的 PriorityNode，
   而不是一棵树里加 `if night`。原因是三种时段的失效方式不同：白天犯错是
   "效率低"，夜晚犯错是"死"。混写在一起，一个夜间分支插错位置，整晚都会
   执行白天规则——v1 就真的这样饿着肚子守了一整夜。

2. **目标持有** —— 来自同一个项目的 gather list。决策一旦选定就持有到完成或
   失效，不是每轮重新投票。v1 每轮从零算，于是采两个草就被"该探图了"打断，
   走两步又回头，一整天耗在同一条线上。

3. **搜索半径递增** —— 来自它的 `CurrentSearchDistance`。找不到就扩大范围，
   到上限才换策略。固定半径的表现是在一小片空地里反复转圈。

第 4 个模式来自 `PhyAgentOS` 的实测：纯 LLM 直连玩饥荒平均活 1.02 天，
90% 死于第一夜黑暗；加了"把死亡原因固化成规则"的外壳后变成 2.10 天。
结论不是"LLM 聪明"，而是**存活的关键路径不该交给 LLM 现场推理**。
所以这个策略器里没有一次模型调用，LLM 的位置在它上面（见 docs/strategist-v2.md）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import knowledge
from lessons import Lessons
from world import BAG_SLOTS, World


# 每种目标最多活多少轮。超过就强制重选。
# 没有这个上限，一个做不到的目标（比如背包满时还想去采草）会把整局卡死。
TTL = {
    "light": 50,
    "eat": 30,
    "food": 110,
    "stock": 140,
    "explore": 45,
    "rest": 600,
}


@dataclass
class Plan:
    skill: str
    args: dict = field(default_factory=dict)
    why: str = ""
    say: str = ""

    def __str__(self) -> str:
        a = " ".join(f"{k}={v}" for k, v in self.args.items())
        return f"{self.skill}({a}) —— {self.why}"


@dataclass
class Goal:
    """一个持有中的目标。

    刻意做成纯数据（没有闭包），因为它以后要能存盘、要能进记忆、
    要能被复盘成"那天它到底想干什么"。
    """

    kind: str
    args: dict = field(default_factory=dict)
    why: str = ""
    born: int = 0
    ttl: int = 0
    gains: int = 0  # 这个目标期间拿到了多少东西
    tries: int = 0  # 这个目标被执行过多少轮

    def __str__(self) -> str:
        return f"{self.kind}{self.args}"


class Arbiter:
    """和 Brain 同接口，可以直接替换。"""

    def __init__(self, persona, memory) -> None:
        self.p = persona
        self.m = memory
        self.tick = 0
        self.goal: Goal | None = None

        self.fails: dict[str, int] = {}
        self.last_fail: dict[str, int] = {}

        # 搜索半径。采不到东西就放大，放大到上限才承认"这片真的没有"。
        self.radius = 14.0
        self.radius_cap = 64.0

        self.switches = 0
        self.preempts = 0
        self.tabu: dict[str, int] = {}
        self.light_tries = 0
        # 生火类目标做完后的冷却。没有它，"以为要换火把"和"其实不用换"
        # 会因为两次快照不一致来回抖动——线上看到的是 ensure_light 和
        # explore 每 3 秒交替一次，转二十多轮什么也不干。
        self.light_ok_until = 0

        # 外部建议（模型/弹幕）。默认空，纯规则时行为完全不变。
        self.external: Goal | None = None
        self.external_until = 0
        self.goal_log: list[str] = []

        # 跨局教训：上一世怎么死的，这一世的决策层得有账可查。
        # 没有这一步，lessons.json 就只是一份写给人类看的验尸报告。
        self.lessons = Lessons(
            Path(__file__).resolve().parent.parent / "experiments" / "lessons.json")

    # ------------------------------------------------------------ 对外

    def think(self, w: World) -> Plan:
        self.tick += 1

        # 紧急情况不看目标。保命优先于一切计划。
        urg = self._urgent(w)
        if urg is not None:
            return urg

        # 外部建议（模型/弹幕）：能打断当前目标，否则"提了也不听"。
        # 但保命场景不许打断——观众让你去看风景，你不能在着火的房子里答应。
        if (self.external is not None and self.tick <= self.external_until
                and not self._critical(w)):
            self.goal = self.external
            self.external = None
            self.goal.born = self.tick
            self.goal.ttl = TTL.get(self.goal.kind, 80)
            self.switches += 1
            self.preempts += 1

        # 最多连换三次目标，防止"选出来立刻失效"造成的死循环。
        # 模拟里不设这个，一旦条件写错就会空转上万轮。
        for _ in range(3):
            if self.goal is not None and not self._alive(w):
                # 放弃的目标记一笔禁忌，短时间内不再选。
                # 没有这一步，"放弃 -> 条件没变 -> 又选它"会无限循环，
                # tries 每次都从 0 开始数，那个"无进展就放弃"的判断永远不生效。
                self.tabu[str(self.goal)] = self.tick + 30
                self.goal_log.append(str(self.goal))
                self.goal_log = self.goal_log[-8:]
                self.goal = None

            if self.goal is None:
                self.goal = self._pick(w)
                if self.goal is None:
                    return Plan("rest", {"secs": 6}, "没有可选目标", "")
                self.goal.born = self.tick
                self.goal.ttl = TTL.get(self.goal.kind, 80)
                self.switches += 1

            plan = self._exec(w, self.goal)
            if plan is not None:
                return plan
            # _exec 返回 None 表示这个目标刚刚完成，重选

        return Plan("rest", {"secs": 4}, "目标反复失效，缓一下", "")

    def note_result(self, skill: str, ok: bool) -> None:
        if ok:
            self.fails.pop(skill, None)
            self.last_fail.pop(skill, None)
            if self.goal is not None:
                self.goal.gains += 1
                self.goal.tries = 0
            if skill == "ensure_light":
                self.light_tries = 0
                self.light_ok_until = self.tick + 24
            # 成功一次就把搜索半径收回来，它只是应急用的
            self.radius = max(14.0, self.radius * 0.85)
            return

        self.fails[skill] = self.fails.get(skill, 0) + 1
        self.last_fail[skill] = self.tick

        # 采集类失败 = 这片区域没什么可采的，放大搜索范围。
        # 固定半径是在空地上反复转圈的根因。
        if skill in ("gather", "chop", "pickup"):
            self.radius = min(self.radius_cap, self.radius * 1.6)

        # 同一个目标连续三次做不成，就认了。
        # 没有这一条，会出现在同一秒里把同一个动作重试几十次：
        # eat / light 这类目标只在世界状态变化后才"完成"，
        # 而状态文件慢半拍，于是目标永远活着、动作永远失败。
        if self.goal is not None:
            self.goal.tries += 1
            if self.goal.tries >= 3:
                self.tabu[str(self.goal)] = self.tick + 40
                self.goal_log.append(str(self.goal) + " ×3 放弃")
                self.goal_log = self.goal_log[-8:]
                self.goal = None

    # ------------------------------------------------------------ 紧急层

    # 威胁扫描半径。旧值 9 是拍脑袋的：状态 0.4s 才刷新一次，hound 10 格/秒、
    # rook 冲锋 16 格/秒，采样滞后就能闭 4 格——9 格的圈意味着“看到它时它已经
    # 到脸上了”，flee 技能进场再一看（旧快照），威胁已经“出圈”，于是返回成功、
    # 角色原地挨打。半径必须按 (威胁速度-我速度)×采样滞后×安全系数 往大了取。
    THREAT_RADIUS = 18.0

    def _urgent(self, w: World) -> Plan | None:
        ts = w.threats(self.THREAT_RADIUS)
        if ts:
            mine = knowledge.player_speed()
            # 扫圈里**每一只**，不是只看最近：最近的可能是贴脸蜘蛛（追不上你），
            # 后面 8 格的 hound 正以 10 格/秒闭近——逃错对象等于没逃。
            # 速度是保命判断的核心变量，不是补充信息：逃速 6，hound 10、
            # rook 16，跑不过的东西必须提前跑；查不到的按“可能是快的”处理。
            fast_hits = []
            slow_hits = []
            for t in ts:
                spd = w.hostile_speed(t)
                if spd is None or spd > mine:
                    fast_hits.append((t, spd))
                else:
                    slow_hits.append((t, spd))
            if fast_hits:
                # 跑不过的东西：进圈就逃，不看血量。45 伤的 rook 不给
                # “挨一下长记性”的机会；等血量说话，命已经没了。
                t, spd = fast_hits[0]
                tag = "?" if spd is None else f"{spd:g}"
                return Plan("flee", {"speed": spd},
                            f"{t.get('prefab')}(速{tag}) 距 {float(t.get('dist') or 99):.0f} 格，血 {w.hp:.0%}",
                            self.p.line("flee"))
            # 跑得过的：真被咬出血了再走，别为一只蜘蛛放弃手头的活
            t, spd = slow_hits[0]
            if w.hp < 0.45 and float(t.get("dist") or 99) < 8.0:
                return Plan("flee", {"speed": spd},
                            f"{t.get('prefab')} 贴脸开咬，血 {w.hp:.0%}",
                            self.p.line("flee"))

        # 饿到快死了：什么都别管，先吃或者先找吃的
        if w.hunger < 0.18:
            if w.bag_food():
                return Plan("cook_and_eat", {}, f"饱食 {w.hunger:.0%}", self.p.line("hungry"))
            return Plan("gather", {"product": "berries", "target": 3, "radius": self.radius},
                        f"饱食 {w.hunger:.0%}，背包空", self.p.line("hungry"))

        # 已经黑透了还没有光：这是饥荒里最经典的死法（PhyAgentOS 里 90% 死因）
        if w.is_night and not self._has_light(w):
            self.light_tries += 1
            if self.light_tries <= 3:
                self.preempts += 1
                return Plan("ensure_light", {}, "天黑没光，几秒内就会死", self.p.line("night"))

            # 连造三次都造不出来，说明材料是真的不够，不是手滑。
            # 这时候继续喊"快生火"就是空转——一晚上能刷上千条日志，
            # 角色却站在原地一步没挪。
            self.light_tries = 0
            if w.count("cutgrass") < 2:
                return Plan("gather", {"product": "cutgrass", "target": 4, "radius": 34},
                            "没光也没草，摸黑去找草", "看不见也得多摸几把草。")
            if w.count("twigs") < 2:
                return Plan("gather", {"product": "twigs", "target": 3, "radius": 34},
                            "没光也没树枝，摸黑去找", "树枝。随便哪根都行。")
            return Plan("rest", {"secs": 8}, "光造不出来，只能硬熬", "就这么熬着吧。")

        return None

    # ------------------------------------------------------------ 目标生命周期

    def _alive(self, w: World) -> bool:
        g = self.goal
        assert g is not None
        if self.tick - g.born > g.ttl:
            return False  # 超时
        # 试了很多轮，一点进展都没有：这个目标做不到。
        # 光有 TTL 不够——TTL 是按时钟算的，而卡住的时候时钟往往
        # 根本没往前走（采集失败不消耗时间），于是一个做不到的目标能
        # 死磕一整天。这条是"按产出"判死，不是"按时间"判死。
        if g.tries >= 8 and g.gains == 0:
            return False
        if self._void(w, g):
            return False  # 前提没了
        return not self._done(w, g)

    def _done(self, w: World, g: Goal) -> bool:
        k = g.kind
        if k == "light":
            return self._has_light(w)
        if k == "craft":
            return w.count(str(g.args.get("name") or "")) > 0
        if k == "eat":
            return w.hunger >= self.p.get("eat_hunger", 0.78) or w.food_total == 0
        if k == "food":
            return w.food_total >= int(g.args.get("target", 3))
        if k == "stock":
            return w.count(g.args["product"]) >= int(g.args["target"])
        if k == "explore":
            return g.gains >= int(g.args.get("legs", 3))
        if k == "rest":
            return not w.is_night
        return True

    def _void(self, w: World, g: Goal) -> bool:
        k = g.kind
        # 背包满了：除了吃和过夜，别的都干不成
        if k in ("food", "stock") and len(w.inventory) >= BAG_SLOTS - 1:
            return True
        if k == "explore" and (w.is_night or w.is_dusk):
            return True  # 天黑不该在外面逛
        if k == "eat" and w.food_total == 0:
            return True
        if k == "light" and w.is_day and w.count("torch") > 0:
            return True
        return False

    def _pick(self, w: World) -> Goal | None:
        """从候选里取第一个没被禁忌的。

        全被禁忌说明这一阶段确实没得选（比如夜里没火也没材料），
        那就清空禁忌重来——不能把自己锁死。
        """
        # 模型给的建议优先于规则，但过期就作废。
        # 这里是接 LLM 的唯一入口：模型不接管候选列表，只往前面插一条。
        if self.external is not None:
            if self.tick <= self.external_until:
                g, self.external = self.external, None
                return g
            self.external = None

        cands = self._choose(w)
        if not cands:
            return None
        for g in cands:
            if self.tabu.get(str(g), 0) <= self.tick:
                return g
        self.tabu.clear()
        return cands[0]

    def suggest(self, goal: Goal, ttl: int = 40) -> None:
        """外部（模型 / 弹幕）给的目标。

        刻意做成"插一条建议"而不是"替换决策"：模型不知道"天黑前必须有光"
        这种硬约束，让它接管整棵树，就会退化成 PhyAgentOS 测出来的 1.02 天。
        让它只负责"想干什么"，保命的事仍然归反射层和规则。
        """
        self.external = goal
        self.external_until = self.tick + ttl

    # ------------------------------------------------------------ 阶段树

    def _choose(self, w: World) -> list[Goal]:
        """按阶段分派，返回**按优先级排好的候选**。

        返回列表而不是单个目标，是为了让"刚放弃的目标"能被跳过：
        放弃之后条件没变，重新选还是选它，于是 tries 归零、再放弃，
        陷入死循环。有候选列表就能往后取一个。
        """
        if w.is_night:
            return self._choose_night(w)
        if w.is_dusk:
            return self._choose_dusk(w)
        return self._choose_day(w)

    def _choose_day(self, w: World) -> list[Goal]:
        """白天：为晚上做准备，顺带把自己喂饱。

        白天基本不会死（除非被怪打），所以这里的排序是"划算"，不是"保命"。
        """
        mult = self.p.get("stockpile_mult", 1.0)
        eat_at = self.p.get("eat_hunger", 0.78)
        out: list[Goal] = []

        # 过夜的火把是硬需求。白天不备，黄昏就来不及了。
        if not self._has_light(w) or (self._light_low(w)
                                              and self.tick >= self.light_ok_until):
            if w.count("cutgrass") < 3:
                out.append(Goal("stock", {"product": "cutgrass", "target": 4},
                                f"草 {w.count('cutgrass')} 根，不够做火把"))
            if w.count("twigs") < 2:
                out.append(Goal("stock", {"product": "twigs", "target": 3},
                                f"树枝 {w.count('twigs')} 根，不够做火把"))
            if w.count("cutgrass") >= 2 and w.count("twigs") >= 2:
                out.append(Goal("light", {}, "材料齐了，把火把做出来"))

        if w.hunger < eat_at * 0.75:
            # 只留一份粮的时候"吃"和"不吃"是同一件事：
            # 吃完就没有了，留一份又永远吃不到 78%。这种情况直接去采集。
            if w.food_total >= 2:
                out.append(Goal("eat", {}, f"饱食 {w.hunger:.0%}"))
            out.append(Goal("food", {"target": 4}, f"饱食 {w.hunger:.0%}，得找吃的"))

        # 存粮缓冲：等饿了才找食物，等于把命交给运气。
        if w.food_total < 2:
            out.append(Goal("food", {"target": 4}, f"存粮 {w.food_total} 份"))

        # 背包快满：去探图顺便消耗掉
        if len(w.inventory) >= BAG_SLOTS - 2:
            out.append(Goal("explore", {"legs": 2},
                            f"背包 {len(w.inventory)}/{BAG_SLOTS}，装不下了"))

        grass_need = int(6 * mult)
        if w.count("cutgrass") < grass_need:
            out.append(Goal("stock", {"product": "cutgrass", "target": grass_need},
                            f"草 {w.count('cutgrass')}，目标 {grass_need}"))

        twigs_need = int(4 * mult)
        if w.count("twigs") < twigs_need:
            out.append(Goal("stock", {"product": "twigs", "target": twigs_need},
                            f"树枝 {w.count('twigs')}，目标 {twigs_need}"))

        # 工具是"能做更多事"的前提，而这里有个很容易忽略的死锁：
        # 砍树要求手里有斧头，可造斧头又只写在 chop 技能里——
        # 于是"没斧头 → 不选砍树 → 永远不造斧头"，一步也动不了。
        # 所以工具制造必须独立成目标，排在采集之后、砍树之前。
        for tool, mat in (("axe", {"twigs": 1, "flint": 1}),
                          ("pickaxe", {"twigs": 2, "flint": 2})):
            if w.count(tool) > 0:
                continue
            if not all(w.count(k) >= v for k, v in mat.items()):
                continue
            # 镐子要排在有富余之后：它和斧头抢燧石，而燧石前期只够做一把。
            # 没斧头就先做斧头，斧头坏了连木头都砍不了。
            # （另外目前还没有挖矿目标，造了镐子暂时也用不上。）
            if tool == "pickaxe" and (w.count("axe") == 0 or w.count("flint") < 4):
                continue
            out.append(Goal("craft", {"name": tool},
                            f"没有{tool}，材料够了"))

        log_need = int(4 * mult)
        if (w.count("log") < log_need
                and (w.count("axe") > 0 or w.equipped == "axe")):
            out.append(Goal("stock", {"product": "log", "target": log_need},
                            f"木头 {w.count('log')}，目标 {log_need}"))

        out.append(Goal("explore", {"legs": int(self.p.get("explore_legs", 3))},
                        "该备的都备了，去看看世界"))
        return out

    def _choose_dusk(self, w: World) -> list[Goal]:
        """黄昏：最后的准备窗口，只剩几十秒。

        和白天最大的区别是**不再跑远**。黄昏出去探图是新手最常见的死法。
        """
        out: list[Goal] = []
        if not self._has_light(w) or (self._light_low(w)
                                              and self.tick >= self.light_ok_until):
            if w.count("cutgrass") >= 2 and w.count("twigs") >= 2:
                out.append(Goal("light", {}, "天要黑了，赶紧做火把"))
            else:
                if w.count("cutgrass") < 2:
                    out.append(Goal("stock", {"product": "cutgrass", "target": 3},
                                    "摸黑前先凑草"))
                else:
                    out.append(Goal("stock", {"product": "twigs", "target": 3},
                                    "摸黑前先凑树枝"))

        if w.hunger < self.p.get("eat_hunger", 0.78) and w.food_total >= 2:
            out.append(Goal("eat", {}, f"天黑前吃点，饱食 {w.hunger:.0%}"))

        # 有材料就点篝火：夜里火比火把持久。
        # 但手里已经有亮（火把）时不要再提这个目标——ensure_light 会直接
        # 返回"手持火把"，篝火从头到尾没生，目标永远算没完成，
        # 于是"点篝火 → 手持火把 → 探索 → 点篝火"每 6 秒转一圈，
        # 线上就是这么空转了二十多轮。
        if (not w.fire() and not self._has_light(w)
                and w.count("log") >= 2 and w.count("cutgrass") >= 3):
            out.append(Goal("light", {}, "黄昏了，把篝火点了"))

        out.append(Goal("explore", {"legs": 1}, "天还没全黑，就近看一眼"))
        return out

    def _choose_night(self, w: World) -> list[Goal]:
        """夜晚：唯一目标是活到天亮。

        eat 必须排在 rest 前面——v1 在这里踩过坑：夜间分支先返回 rest，
        结果它饿着肚子在火边坐了一整夜。
        """
        out: list[Goal] = []
        if not self._has_light(w) or (self._light_low(w)
                                              and self.tick >= self.light_ok_until):
            out.append(Goal("light", {}, "没有光，撑不过今晚"))

        if w.hunger < self.p.get("eat_hunger", 0.78) and w.food_total >= 2:
            out.append(Goal("eat", {}, f"夜里饿，饱食 {w.hunger:.0%}"))

        out.append(Goal("rest", {}, "守着火等天亮"))
        return out



    def _exec(self, w: World, g: Goal) -> Plan | None:
        k = g.kind
        g.tries += 1

        if k == "craft":
            name = str(g.args.get("name") or "")
            if name == "" or w.count(name) > 0:
                return None  # 已经做出来了，换下一个目标
            return Plan("craft", {"name": name}, g.why, "")

        if k == "light":
            return Plan("ensure_light", {}, g.why, self.p.line("night"))

        if k == "eat":
            return Plan("cook_and_eat", {}, g.why, self.p.line("eat"))

        if k == "food":
            # gather 的 target 是"背包里总数要达到多少"，不是"还差多少"。
            # 传差值的话，它一看现有库存已经超过差值就立刻返回成功，
            # 目标又没完成——上一版就在这里空转了四千多轮，一条指令都没发。
            want = int(g.args["target"])
            if w.food_total >= want:
                return None
            need = want - w.food_total
            return Plan("gather",
                        {"product": "berries",
                         "target": w.count("berries") + need,
                         "radius": self.radius},
                        g.why, self.p.line("hungry"))

        if k == "stock":
            product = g.args["product"]
            total = int(g.args["target"])
            if w.count(product) >= total:
                return None
            if product == "log":
                return Plan("chop", {"target": total, "radius": self.radius},
                            g.why, self.p.line("stock"))
            return Plan("gather",
                        {"product": product, "target": total, "radius": self.radius},
                        g.why, self.p.line("stock"))

        if k == "explore":
            if self._blocked("explore"):
                return None
            return Plan("explore", {"legs": 1}, g.why, self.p.line("explore"))

        if k == "rest":
            # 火边烤点东西是夜里唯一有产出的事
            raw = [x for x in w.bag_food() if "cooked" not in x]
            if w.fire() and raw:
                return Plan("cook_and_eat", {}, f"守着火，把 {raw[0]} 烤了", "")
            return Plan("rest", {"secs": 24}, g.why, "")

        return None

    # ------------------------------------------------------------ 工具

    def _has_light(self, w: World) -> bool:
        # 白天有太阳，不需要举火把——包里备着就算"有光"。
        # 不做这个区分的话，白天没光的目标会造了火把就举着，
        # 75 秒的耐久在太阳底下白白烧完，真到天黑反而没得用。
        if w.fire():
            return True
        if w.phase == "day":
            # 举在手上也算备好了。少了这一条会出事：craft 技能造完火把会顺手
            # 装备（黄昏/夜晚才是对的），而装备后它就不在背包列表里了，
            # 判定读不到 → 又选一次"做火把" → 材料已经被消耗 → "材料不够生火"。
            return w.count("torch") > 0 or w.equipped == "torch"
        # 黄昏和夜晚：火把必须**举在手上**。
        # 之前这里写的是 `or w.count("torch") > 0`——背包里的火把不发光！
        # 结果 AI 举着斧头、包里躺着火把走进黑夜，grue 一口把它带走。
        return w.equipped == "torch"

    def _light_low(self, w: World) -> bool:
        """手里的火把快烧完了，或者该举火把了却还举着别的东西。

        这不是"没光"，但离没光只剩几十秒。火把烧完是静默的——
        没有提示、没有动画，人只会突然站在黑暗里，然后二十秒内死掉。
        D0 那次就是这么死的：饱食还有 84%，血却是 0。
        """
        if w.equipped == "torch":
            f = w.hand_fuel
            return f is not None and f < 0.25
        # 手上不是火把：天色已晚而包里有存货，就是"该换了"。
        # 白天不算——白天举火把是纯浪费。
        return (w.is_dusk or w.is_night) and w.count("torch") > 0

    def _critical(self, w: World) -> bool:
        """正在处理生死问题，不接受任何外部建议。"""
        if w.hunger < 0.25:
            return True
        if w.is_night and not self._has_light(w):
            return True
        mine = knowledge.player_speed()
        for t in w.threats(self.THREAT_RADIUS):
            spd = w.hostile_speed(t)
            # 快速威胁在场就是紧急状态，和血量无关——等血量说话就来不及了
            if spd is None or spd > mine:
                return True
        return bool(w.threats(9.0)) and w.hp < 0.45

    def _blocked(self, skill: str, limit: int = 3, cooldown: int = 40) -> bool:
        n = self.fails.get(skill, 0)
        if n < limit:
            return False
        if self.tick - self.last_fail.get(skill, 0) > cooldown:
            self.fails[skill] = 0
            self.last_fail.pop(skill, None)
            return False
        return True
