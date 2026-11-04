"""决策层：决定"接下来干什么"。

现在只有规则版。它的职责不是玩得漂亮，而是证明「技能层 + 反射层」这套骨架
能连续运转几十个小时不出致命错误。接上 LLM 后，这里换掉 `_rule_think` 即可，
其它层完全不用动——这也是分层的意义。

规则版的排序逻辑就是饥荒的生存优先级：
    别死 > 有光 > 有吃的 > 有材料 > 去看看世界
"""

from __future__ import annotations

from dataclasses import dataclass, field

from world import BAG_SLOTS, World


@dataclass
class Plan:
    skill: str
    args: dict = field(default_factory=dict)
    why: str = ""
    say: str = ""

    def __str__(self) -> str:
        a = " ".join(f"{k}={v}" for k, v in self.args.items())
        return f"{self.skill}({a}) —— {self.why}"


class Brain:
    def __init__(self, persona, memory) -> None:
        self.p = persona
        self.m = memory
        self.fails: dict[str, int] = {}
        self.last_fail: dict[str, int] = {}
        self.tick = 0

    def think(self, w: World) -> Plan:
        self.tick += 1
        return self._rule_think(w)

    def note_result(self, skill: str, ok: bool) -> None:
        """只有失败才计数。连续选同一个技能是正常的——
        采完草接着采树枝，技能名一样但不是失败。"""
        if ok:
            self.fails.pop(skill, None)
            self.last_fail.pop(skill, None)
        else:
            self.fails[skill] = self.fails.get(skill, 0) + 1
            self.last_fail[skill] = self.tick

    def _blocked(self, skill: str, limit: int = 3, cooldown: int = 40) -> bool:
        """失败太多次的技能先放一放，避免原地打转。

        必须带冷却：被封禁的技能再也不会被选中，也就再没机会成功，
        没有冷却就成了永久封禁——模拟里这直接导致了饿死。
        """
        n = self.fails.get(skill, 0)
        if n < limit:
            return False
        if self.tick - self.last_fail.get(skill, 0) > cooldown:
            self.fails[skill] = 0
            self.last_fail.pop(skill, None)
            return False
        return True

    # ---------------------------------------------------------------- 规则

    def _rule_think(self, w: World) -> Plan:
        mult = self.p.get("stockpile_mult", 1.0)
        eat_at = self.p.get("eat_hunger", 0.75)
        has_light = bool(w.fire()) or w.equipped == "torch" or w.count("torch") > 0

        # 1) 危险：血掉了一半以上，身边还有能打人的东西
        threats = w.threats(9.0)
        if threats and w.hp < 0.7:
            t = threats[0]
            return Plan("flee", {},
                        f"{t.get('prefab')} 在 {t.get('dist')} 格外，血量 {w.hp:.0%}",
                        self.p.line("flee"))

        # 2) 已经天黑/黄昏还没光：先解决光，这是当晚能不能活的问题
        if (w.is_night or w.is_dusk) and not has_light:
            if not self._blocked("ensure_light"):
                return Plan("ensure_light", {}, f"{w.phase}，需要光源",
                            self.p.line("night"))
            # 造不出光说明材料不够。死磕 ensure_light 就是空转，
            # 得退回去摸黑找材料，哪怕天已经黑了。
            if w.count("cutgrass") < 2:
                return Plan("gather", {"product": "cutgrass", "target": 4},
                            "没光也没草，摸黑找草", "看不见也得多摸几把草。")
            if w.count("twigs") < 2:
                return Plan("gather", {"product": "twigs", "target": 4},
                            "没光也没树枝", "树枝。随便哪根都行。")
            return Plan("rest", {"secs": 8}, "光造不出来，只能硬熬", "就这么熬着吧。")

        # 3) 夜里有着落：先吃，再守着。
        #    这一步必须在 rest 之前——否则会出现"凌晨四点饿死在火堆边"，
        #    因为它整晚都在执行"天黑就休息"，从来没检查过自己饿不饿。
        if w.is_night:
            if w.bag_food() and w.hunger < eat_at:
                return Plan("cook_and_eat", {}, f"天黑前没吃饱，饱食 {w.hunger:.0%}",
                            self.p.line("hungry"))
            if w.fire():
                raw = [x for x in w.bag_food() if "cooked" not in x]
                if raw:
                    return Plan("cook_and_eat", {}, f"守着火，把 {raw[0]} 烤了",
                                "烤一下。热的比冷的好。")
            return Plan("rest", {"secs": 24}, "天黑，待在火边等天亮", "")

        # 4) 饿到影响判断：先吃，吃不到就找。
        #    这一步刻意不看 _blocked——饿死比"重复执行一个失败过的技能"严重得多。
        #    gather 内部本来就会边走边找，不会原地打转。
        if w.hunger < eat_at * 0.7:
            if w.bag_food():
                return Plan("cook_and_eat", {}, f"饱食 {w.hunger:.0%}，很危险",
                            self.p.line("hungry"))
            return Plan("gather", {"product": "berries", "target": 4},
                        f"饱食 {w.hunger:.0%}，背包没吃的", self.p.line("hungry"))

        # 5) 过夜底线：火把 = 2 草 + 2 枝。这一步刻意放在背包余量检查之前——
        #    否则会出现"因为背包快满所以不去采最后一根树枝"，然后天黑等死。
        if not has_light:
            if w.count("cutgrass") < 3 and not self._blocked("gather"):
                return Plan("gather", {"product": "cutgrass", "target": 4},
                            f"过夜要火把，草只有 {w.count('cutgrass')}",
                            self.p.line("stock"))
            if w.count("twigs") < 2 and not self._blocked("gather"):
                return Plan("gather", {"product": "twigs", "target": 3},
                            f"过夜要火把，树枝只有 {w.count('twigs')}",
                            self.p.line("stock"))

        # 6) 有点饿：有吃的就吃，没有就去找
        if w.hunger < eat_at:
            if w.bag_food():
                return Plan("cook_and_eat", {}, f"饱食 {w.hunger:.0%}",
                            self.p.line("hungry"))
            if not self._blocked("gather"):
                return Plan("gather", {"product": "berries", "target": 3},
                            f"饱食 {w.hunger:.0%}，该补充了", self.p.line("hungry"))

        # 6.5) 存粮低于两份就补。等饿了才找食物，等于把命交给运气。
        if w.food_total < 2 and not self._blocked("gather"):
            return Plan("gather", {"product": "berries", "target": 4},
                        f"存粮只剩 {w.food_total} 份", "多备一点。多备一点总没错。")

        # 7) 背包快满：再去采就装不下了，改成边探边吃
        if len(w.inventory) >= BAG_SLOTS - 2:
            return Plan("explore", {"legs": 2},
                        f"背包 {len(w.inventory)}/{BAG_SLOTS}，装不下了",
                        self.p.line("bag_full"))

        # 8) 白天攒材料：草 → 树枝 → 木头
        grass_need = int(6 * mult)
        if w.count("cutgrass") < grass_need and not self._blocked("gather"):
            return Plan("gather", {"product": "cutgrass", "target": grass_need},
                        f"草只有 {w.count('cutgrass')}，目标 {grass_need}",
                        self.p.line("stock"))

        twigs_need = int(4 * mult)
        if w.count("twigs") < twigs_need and not self._blocked("gather"):
            return Plan("gather", {"product": "twigs", "target": twigs_need},
                        f"树枝只有 {w.count('twigs')}，目标 {twigs_need}",
                        self.p.line("stock"))

        log_need = int(4 * mult)
        has_axe = w.count("axe") > 0 or w.equipped == "axe"
        if w.count("log") < log_need and has_axe and not self._blocked("chop"):
            return Plan("chop", {"target": log_need},
                        f"木头只有 {w.count('log')}，目标 {log_need}", self.p.line("stock"))

        # 9) 什么都不缺：出去看世界
        if not self._blocked("explore"):
            return Plan("explore", {"legs": int(self.p.get("explore_legs", 3))},
                        "资源够了，去探图", self.p.line("explore"))

        # 10) 全被封了：清空计数，歇一会重来
        self.fails.clear()
        self.last_fail.clear()
        return Plan("rest", {"secs": 6}, "什么都做不成，先缓一缓", self.p.line("idle"))
