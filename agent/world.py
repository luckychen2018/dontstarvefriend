"""state.json 的语义封装。

为什么单独一层：
    世界状态是每 0.4~2 秒刷新的一段扁平 JSON。"能不能摘"写在 caps 里，
    "摘了给什么"写在 product 里，"摘完还能不能再摘"写在 ready 里。
    如果让技能层到处直接读 dict，很快就会写满
    `"pick" in e.get("caps", []) and e.get("ready")` 这种判断。
    这一层把这些判断收敛成方法，技能层只关心意图。
"""

from __future__ import annotations

import math

# 背包里的 prefab 没有 edible 标记（mod 只对地上实体标了 food），
# 所以吃之前得靠名字认。宁可漏判也不要误判——误判会让它拿工具当饭吃。
FOOD_WORDS = (
    "berries", "berry", "carrot", "corn", "pumpkin", "potato", "dragonfruit",
    "mushroom", "egg", "honey", "meat", "morsel", "drumstick", "fish",
    "seeds", "koalefant", "fruit", "veg", "cooked",
    # 沙漠生态的主食：仙人掌（DLC prefab `cactus`，采了掉 `cactus_meat` /
    # `cactus_flower`）。edible 组件 +8 血 +5 理智 VEGGIE。缺这两个词，
    # 整片沙漠地图的食物源被 food_total/_visible_food 全部忽略，角色在
    # 仙人掌丛里活活饿死（L003 第1/2死、以及本轮 D3 活体角色的死循环）。
    "cactus",
    # 森林生态的蘑菇：饥荒里蘑菇的 prefab 是 blue_cap/green_cap/red_cap
    # （采集物以 _cap 结尾），**不是** "mushroom"。上面那个 "mushroom" 匹配
    # 不到任何真机物品。缺 "_cap" 时，bag_food()/food_total() 对 blue_cap/
    # green_cap/red_cap 全部判"不是食物"——而 drive.FOOD_PRODUCTS 里明明有
    # 这三个名（第 40 次死亡 starvation：背包有 blue_cap 回血 +20，却反复
    # cook_and_eat 报"背包里没有吃的"，活活饿死）。用 "_cap" 精确匹配三种
    # 蘑菇，不误伤 backpack（backpack 无 "cap" 子串）。
    "_cap",
)

JUNK = {"poop", "guano", "rot", "spoiled_food", "ash"}

BAG_SLOTS = 15


class World:
    """一次采样快照的只读视图。不做缓存，也不持有连接。"""

    def __init__(self, raw: dict | None) -> None:
        self.raw = raw or {}
        self.player = self.raw.get("player") or {}
        self.info = self.raw.get("world") or {}
        self.entities = self.raw.get("entities") or []
        self.ground = self.raw.get("ground") or {}
        # 食物属性：prefab -> {health, hunger, sanity, type}。由 mod 从
        # edible 组件直接采上来，是"这一口吃下去加/掉多少"的真实数值，
        # 取代之前靠名字猜的 FOOD_WORDS 判定。
        self.food_stats = self.player.get("food_stats") or {}
        # 核心配方可造状态：[{name, ok, locked?, need?}]。由 mod 对每个
        # 配方调 builder:CanBuild / KnowsRecipe 得到，是"现在能造什么"的
        # 真实清单，取代离线 JSON + limit 截断的猜测。
        self.recipes = self.raw.get("recipes") or []

    def __bool__(self) -> bool:
        return bool(self.player)

    @property
    def sea_dirs(self) -> list[int]:
        """周围 8 个方向里，哪几个是海（角度，0/45/.../315）。

        数据来自 mod 的地形采样（GetTileAtPoint == GROUND.IMPASSABLE）。
        这是"看得见地形"的唯一真实来源——没有它，沿海绕只能靠撞墙猜。
        空列表 = 周围没有海（在内陆）或 mod 还没采到地形。
        """
        try:
            return [int(a) for a in self.ground.get("sea") or []]
        except (TypeError, ValueError):
            return []

    @property
    def sea_far(self) -> list[int]:
        """哪些方向（15° 整数角度）上扫到了海。sea 是"贴海岸"（8 格内），
        这个是"海在哪个方向"（射线扫到 340 格）——角色站内陆也能知道
        海岸线朝哪，于是能主动朝海走，而不是等割草机慢慢推到海边。
        """
        try:
            return [int(a) for a in self.ground.get("sea_far") or []]
        except (TypeError, ValueError):
            return []

    @property
    def sea_rays(self) -> dict[int, float]:
        """24 方向各自"第一块海的距离"（15° 步长，0 = 该方向 340 格内没海）。

        mod 每 2 秒的射线扫描本来就算出了每个方向的海距，旧版只输出
        coast_near 全局最近一个——前方岸线的形状信息全被扔掉，Python
        只能"走一截看一截"（小凸起收回去时 90° 拐进内陆）。有了每方向
        海距，mode 能把 dist≤40 的前方岸点拼进海岸折线，等距线提前预弯。

        mod 未升级（旧 state.json）时该字段缺失 → 空表，mode 自动退回
        纯折线 pursuit，行为与旧版一致。
        """
        try:
            rays = self.ground.get("sea_rays")
            if not isinstance(rays, list):
                return {}
            return {i * 15: float(r)
                    for i, r in enumerate(rays)
                    if isinstance(r, (int, float)) and r > 0}
        except (TypeError, ValueError):
            return {}

    @property
    def coast_near(self) -> tuple[int, int] | None:
        """最近的海岸点 (方向角度°, 距离格)，来自 mod 的 24 方向射线扫描。

        比 sea_far 的「哪几个方向有海」更精确：直接给出"朝这个方向走多远
        就能贴岸"。None = 没采到地形，或这一带 340 格内确实全是陆地。
        """
        c = self.ground.get("coast_near")
        if not isinstance(c, dict):
            return None
        try:
            return int(c["dir"]), int(c["dist"])
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def map_ok(self) -> bool | None:
        """地形采样有没有取到 Map 对象。None = 当前世界加载的是旧 mod。"""
        v = self.ground.get("map_ok")
        return None if v is None else bool(v)

    @property
    def tile_samples(self) -> list[str]:
        """原始 tile 采样样本（调试用："方向@半径:tile值"）。"""
        try:
            return [str(x) for x in self.ground.get("tiles") or []]
        except TypeError:
            return []

    # ---------- 时间 ----------

    @property
    def ts(self) -> int:
        return int(self.raw.get("ts") or 0)

    @property
    def boot(self) -> int:
        """世界实例标识。重开世界会重新加载 mod，这个值必然变。

        转世判定只能靠它：死在第 1 天和活到第 1 天，天数一模一样，
        靠天数猜会把"旧世界的尸体"当成"新世界"。
        """
        return int(self.raw.get("boot") or 0)

    @property
    def day(self) -> int:
        return int(self.info.get("day") or 0)

    @property
    def phase(self) -> str:
        return str(self.info.get("phase") or "day")

    @property
    def is_night(self) -> bool:
        return self.phase == "night"

    @property
    def is_dusk(self) -> bool:
        return self.phase == "dusk"

    @property
    def is_day(self) -> bool:
        return self.phase == "day"

    @property
    def season(self) -> str:
        return str(self.info.get("season") or "?")

    # ---------- 身体 ----------

    @property
    def pos(self) -> tuple[float, float]:
        return (float(self.player.get("x") or 0.0), float(self.player.get("z") or 0.0))

    def _ratio(self, key: str) -> float:
        try:
            cur = float(self.player.get(key) or 0.0)
            mx = float(self.player.get(f"{key}_max") or 1.0)
        except (TypeError, ValueError):
            return 1.0
        return cur / mx if mx else 1.0

    @property
    def hp(self) -> float:
        return self._ratio("health")

    @property
    def hunger(self) -> float:
        return self._ratio("hunger")

    @property
    def sanity(self) -> float:
        return self._ratio("sanity")

    # ---------- 背包 ----------

    @property
    def inventory(self) -> list[str]:
        return list(self.player.get("inventory") or [])

    @property
    def equipped(self) -> str | None:
        return self.player.get("equipped")

    @property
    def hand_fuel(self) -> float | None:
        """手里那件燃料还剩多少（0~1）。火把烧完是静默的，必须能提前看见。"""
        v = self.player.get("hand_fuel")
        return None if v is None else float(v)

    @property
    def bag_slots(self) -> int:
        """当前背包总格数。state.json 没有容量字段，只能靠有没有背包推断。

        造出/背上 backpack 后是 20 格，否则 15。以前 is_full 写死 15，
        造了背包也照样在 15 格就停手——多出来的 5 格等于白造，
        接着又"捡不下"，正好是用户看到的"路上东西没捡多少"。
        """
        if self.equipped == "backpack" or self.count("backpack") > 0:
            return 20
        return BAG_SLOTS

    @property
    def is_full(self) -> bool:
        return len(self.inventory) >= self.bag_slots

    @property
    def counts(self) -> dict[str, int]:
        """每种物品的数量。

        必须优先读 `counts`：背包是"每格一项"，一堆 20 根草只占一个格子、
        在 inventory 里只出现一次。按 inventory.count() 数出来的是"有几格有草"，
        拿这个去判断"够不够做火把"，会一直以为材料不足。
        老版本 state.json 没有 counts 字段时退回按格子数——至少不会崩。
        """
        raw = self.player.get("counts")
        if isinstance(raw, dict) and raw:
            out: dict[str, int] = {}
            for k, v in raw.items():
                try:
                    out[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            return out
        out = {}
        for x in self.inventory:
            out[x] = out.get(x, 0) + 1
        return out

    def count(self, prefab: str) -> int:
        n = self.counts.get(prefab, 0)
        if self.equipped == prefab and n == 0:
            n = 1  # 手上的东西不在背包格子里
        return n

    # ★ 只能下锅、绝不能生吃/烤了吃的肉（用户 17:31「打蜘蛛获取肉，做肉丸吃」）。
    #   FOOD_WORDS 里有 "meat" 子串，会把 monstermeat 也算进 bag_food()，
    #   cook_and_eat 于是拿它当救命粮吃下去（-20血 -15智）。怪物肉的
    #   唯一正确用途是 cookpot → 肉丸，见 knowledge/strategy/progression.md。
    POT_ONLY = ("monstermeat", "monstermeat_cooked")

    def _is_food(self, name: str) -> bool:
        return (name not in JUNK and name not in self.POT_ONLY
                and any(w in name for w in FOOD_WORDS))

    def bag_food(self) -> list[str]:
        """背包里的食物（按格子去重）。

        注意这是"有哪些格子装着食物"，不是"有几个食物"。
        要数量用 food_total()——一堆 4 颗浆果只占一个格子。
        """
        return [x for x in self.inventory if self._is_food(x)]

    @property
    def food_total(self) -> int:
        c = self.counts
        return sum(n for name, n in c.items() if self._is_food(name))

    def food_effect(self, prefab: str) -> dict | None:
        """这件食物的真实效果 {health, hunger, sanity, type}。

        数据来自 mod 采上来的 edible 组件（真实数值），不是靠名字猜。
        老版本 state.json 没有 food_stats 字段时返回 None——调用方应退回
        strategy.FOODS 的静态表，而不是据此判"这不能吃"。
        """
        return self.food_stats.get(prefab)

    def harmful_food(self) -> set[str]:
        """背包里"吃了会掉血 / 掉大量理智"的食物名。

        ★ 判据统一走策略知识层 strategy.is_harmful_food()，别在这里另写一份
          阈值——注释里那句"阈值和 strategy 一致"以前是句空话：这里写死
          `health<0 or sanity<-10`，而 strategy.py 早就放宽到 -5/-10 且给
          回血食物开了豁免（blue_cap +20血/-15智 不该被判有害）。两处打架时
          真机会拿着"有害"名单把回血食物排除掉（第 40 次死亡 starvation 的
          同类根因）。food_stats 是 mod 采上来的真实数值，优先用它，缺失才
          按名字查知识库。
        """
        import strategy
        out: set[str] = set()
        for name, st in self.food_stats.items():
            try:
                if (float(st.get("health") or 0) < -5
                        or float(st.get("sanity") or 0) < -10):
                    # 明显回血的食物容忍轻度掉理智（与 strategy.is_harmful_food 对齐）
                    if float(st.get("health") or 0) >= 5 \
                            and float(st.get("sanity") or 0) >= -20:
                        continue
                    out.add(str(name))
                continue
            except (TypeError, ValueError):
                pass
            if strategy.is_harmful_food(str(name)):
                out.add(str(name))
        # food_stats 没覆盖到的背包食物也要判（老 mod / 新物品）
        for name in self.inventory:
            if name not in self.food_stats and strategy.is_harmful_food(name):
                out.add(name)
        return out

    # ---------- 可造物（mod 实测，取代离线 JSON 猜测） ----------

    def _recipe(self, name: str) -> dict | None:
        for r in self.recipes:
            if r.get("name") == name:
                return r
        return None

    def can_build(self, name: str) -> bool:
        """游戏实测：这个配方现在能不能造（材料 + 科技 + 解锁都满足）。

        老 state.json 没有 recipes 字段时返回 False——调用方要据此退回
        离线判断，而不是把它当成"配方不存在"。
        """
        r = self._recipe(name)
        return bool(r and r.get("ok"))

    def buildable(self) -> list[str]:
        """游戏实测：现在能造的配方名列表。

        这是"能看到草帽 / 陷阱 / 长矛"的关键——不是离线 JSON 里前 12 个，
        而是游戏按当前材料 + 科技逐条算出来的真实清单。
        """
        return [str(r["name"]) for r in self.recipes if r.get("ok")]

    def recipe_need(self, name: str) -> list[str]:
        """造不出时缺什么料（游戏实测），如 ["log x4", "rocks x4"]。"""
        r = self._recipe(name)
        return list(r.get("need") or []) if r else []

    def recipe_locked(self, name: str) -> bool:
        """是不是科技还没解锁（而非缺料）。"""
        r = self._recipe(name)
        return bool(r and r.get("locked"))

    # ---------- 空间 ----------

    def nearest(self, cap: str | None = None, prefab: str | None = None,
                max_dist: float = 64.0, ready_only: bool = False) -> dict | None:
        best, best_d = None, max_dist
        for e in self.entities:
            d = float(e.get("dist") or 9999)
            if d > best_d:
                continue
            if cap is not None and cap not in (e.get("caps") or []):
                continue
            if prefab is not None and e.get("prefab") != prefab:
                continue
            if ready_only and e.get("ready") is False:
                continue
            best, best_d = e, d
        return best

    def threats(self, radius: float = 10.0) -> list[dict]:
        """谁会主动咬我。

        只看 caps 里的 "attack" 是错的：兔子、蝴蝶也能攻击，
        按这个判断，AI 会被一只兔子吓得到处跑。
        交给知识库判定——有 hostile 标签才算威胁；
        知识库里没有记录的（陌生物种）保守处理，仍算威胁。

        但 hostile 标签覆盖不全：引擎只给"无条件敌对"的（hound/spider）打
        hostile；高脚鸟 tallbird 是"护巢才主动攻击"、没有 hostile 标签，
        却会主动追打路过的玩家。这种漏在下面的 AGGRESSIVE 名单里补。
        """
        import knowledge
        import strategy

        # 知识库抽不到的物种走这条兜底。但"保守起见当威胁"在鸟身上是错的：
        # robin/crow/butterfly 是工厂函数（MakeSmallBird 等）生成的，
        # 静态抽取抓不到它们，结果 AI 整局都在被知更鸟追着跑。
        # ★ 白名单查策略知识层 strategy.is_passive()，别在这里另写一份
        #   HARMLESS——以前那份和 huntables 的清单分叉，rabbit 一边被追、
        #   一边又出现在威胁表里，两处知识互相打架。
        # 会主动攻击玩家、但引擎没打 hostile 标签的（护巢/领地型）。高脚鸟
        # tallbird 就是典型——不识别就会被活活打死、既不躲也不反击。
        # frog（青蛙）同理：没 hostile 标签，但会主动跳咬靠近的玩家，
        # 蛙雨时成群出现，不识别就是站着被一群青蛙磨死（第 32 次死亡
        # L001 D2，hp 100%→73%→0，snap cause=frog，全程 threat=false）。
        # 领地型/主动型：引擎没打 hostile 标签，但会主动咬靠近的人。
        # 真机一个个补出来的：
        #   tallbird（高脚鸟，护巢 DEFEND_DIST=12 格，每下 50 血）
        #   frog（青蛙，主动跳咬，第 3 世 D3 被围）
        #   merm（鱼人，沼泽巡逻，第 2 世 D3 hp38%→18%→0 就是它）
        # 其余是同类"看着温顺其实会主动开打"的：海象、杀人蜂、发条三兄弟、
        # 蝙蝠、蚊子、浣熊、坎普斯。宁可多躲一次，别拿命试。
        AGGRESSIVE = {
            "tallbird", "frog", "merm", "walrus", "killerbee",
            "bishop", "knight", "rook", "bat", "batwing",
            "mosquito", "catcoon", "krampus", "spider_warrior",
            "spiderqueen", "mermhouse",
        }

        # ★ 结构物不是威胁（用户 2026-11-07 11:59 真机铁证：角色反复
        #   「反射层接管：被 wall_stone 威胁」——墙不会动，更不会咬人，
        #   却让 AI 一路逃跑，既拖慢探图又打断决策）。
        #   成因：mod 给任何带 combat 组件的实体都打 "attack" cap
        #   （墙有 combat 所以被标），而知识库查不到 wall_stone 就走
        #   「未知物种保守当威胁」的兜底分支。
        #   判据两层：
        #     1. 知识库 tags 里有 "structure"/"hive" → 静止结构物，跳过；
        #     2. 有 "work" cap（可砍/可锤的建造物）而没有移动能力 → 同理。
        #   merm/tallbird 这类没有 structure 标签的活物不受影响。
        _STRUCT_TAGS = {"structure", "hive", "wall", "treetosnow"}
        _STRUCT_NAMES = {"wall_stone", "wall_wood", "wall_ruins_item",
                         "pighouse", "mermhouse", "spiderden", "tent",
                         "treasurechest", "cookpot", "icebox", "beebox"}
        out = []
        for e in self.entities:
            if "attack" not in (e.get("caps") or []):
                continue
            if float(e.get("dist") or 99) > radius:
                continue
            name = str(e.get("prefab"))
            if name in _STRUCT_NAMES:
                continue
            info = knowledge.prefab(name)
            if info is not None:
                if _STRUCT_TAGS & set(info.get("tags") or []):
                    continue
                if "hostile" not in (info.get("tags") or []) and name not in AGGRESSIVE:
                    continue
            elif strategy.is_passive(name):
                continue
            out.append(e)
        return out

    def huntables(self, radius: float = 14.0) -> list[dict]:
        """附近可以猎来吃的动物（无害、能打、打死掉肉）。

        ★ 白名单**必须查策略知识层** strategy.is_huntable()，别在这里另写
          一份清单。用户 2026-11-05 的教训：兔子跑得快追不上，正确抓法是
          草陷阱；知识库 creatures.md 写了"绝不追兔子"，但这里曾经硬编码
          把 rabbit 列进 HARMLESS，于是决策层照样追。两处清单打架时，
          知识库永远是唯一真源。
        """
        import strategy
        out = []
        for e in self.entities:
            if "attack" not in (e.get("caps") or []):
                continue
            name = str(e.get("prefab") or "")
            # ★ 伙伴一律不是猎物（用户 2026-11-07「彻斯特，是伙伴，不要
            #   打他」）：Chester/ro_bin/packim/glommer/abigail/beefalo/
            #   smallbird/doydoy 带 combat 组件但无 hostile，mod 的 hunt=1
            #   「非 hostile 就打」会砍最近的 Chester（真机 2.13 格、450血
            #   打不死、不掉肉 → hunt 循环空转）。引擎标签 companion/chester
            #   是唯一真源，与 mod 侧保护判据同源。
            if strategy.is_companion(name, e.get("tags")):
                continue
            if not strategy.is_huntable(name):
                continue
            if float(e.get("dist") or 99) > radius:
                continue
            out.append(e)
        out.sort(key=lambda e: float(e.get("dist") or 99))
        return out

    def nearest_huntable(self, radius: float = 14.0) -> dict | None:
        hs = self.huntables(radius)
        return hs[0] if hs else None

    def gold_rocks(self, radius: float = 20.0) -> list[dict]:
        """附近的金矿（prefab=rock2，挖了掉 goldnugget）。

        金块是科技链硬通货（一本要 1 金、冰箱要 2 金），而金矿比普通石头
        （rock1）稀有得多，看到就该挖——之前只在"造科技缺金"时才挖，平时
        路过金矿看都不看，用户抓到的"碰到金矿也不挖一下"。
        """
        out = []
        for e in self.entities:
            if str(e.get("prefab")) != "rock2":
                continue
            if float(e.get("dist") or 99) > radius:
                continue
            out.append(e)
        out.sort(key=lambda e: float(e.get("dist") or 99))
        return out

    def rock_boulders(self, radius: float = 18.0) -> list[dict]:
        """附近可挖的岩石矿（rock1 普通/rock2 金矿/rock_ice 冰矿）。

        "石地图"判定用：视野内有 ≥2 块岩石 ≈ 路过矿区，值得停一站把
        建家档石头挖满；视野内没有 = 这一带不是石地图，挖矿选项直接
        让位给探图（用户 2026-11-06 13:08 定调：碰到石头地图有很多就
        一直采，没有也不影响探图，不死磕）。
        """
        out = []
        for e in self.entities:
            pf = str(e.get("prefab") or "")
            if pf not in ("rock1", "rock2", "rock_ice"):
                continue
            if float(e.get("dist") or 99) > radius:
                continue
            out.append(e)
        out.sort(key=lambda e: float(e.get("dist") or 99))
        return out

    def hostile_speed(self, e: dict) -> float | None:
        """这只东西追得上我吗。

        关键数字：逃速 WILSON_RUN_SPEED=6。hound 10、rook 冲锋 16——
        比 6 快的东西，"它咬到我了才跑"等于"我死"。速度查不到
        （陌生物种）必须按"可能是快的"处理：返回 None，调用方保守。
        """
        import knowledge
        return knowledge.speed_of(str(e.get("prefab")))

    def nearest_threat(self, radius: float = 10.0) -> dict | None:
        """最近的威胁（threats 已按距离排序，取第一个即可）。

        逃跑的扫描半径必须比常用威胁圈大一截：状态每 0.4s 才刷新一次，
        快 10 格/秒的东西在采样滞后里能闭 4 格。半径给小了，
        flee 技能进场时威胁已经"看不见"，它返回成功，角色原地挨打。
        """
        ts = self.threats(radius)
        return ts[0] if ts else None

    def fire(self) -> dict | None:
        """点着的火。campfire 熄灭后 cooker 组件会被移除，所以 cooker 就是"还在烧"。

        兜底：世界快照里有个布尔 `fire`。真实游戏靠实体扫得到，
        但离线模拟器只维护这个布尔（它没有实体系统），两条都认才不会
        "明明点着了却说没火"——那会让生火目标永远失败、反复重造。
        """
        near = self.nearest(cap="cookstation", max_dist=18.0)
        if near is not None:
            return near
        if self.info.get("fire"):
            return {"prefab": "campfire", "dist": 0.0, "caps": ["cookstation"]}
        return None

    def pickables(self, product: str | None = None, allow_thorns: bool = False) -> list[dict]:
        """视野里现在真能采的植物。

        ★ 三道闸，缺一不可：
          1. `ready`（mod 上报的 canbepicked && caninteractwith）——
             非采集时段的蘑菇缩在地下，引擎拒绝 Pick（真机 21:26 白天
             采 green_mushroom 白跑一趟）。
          2. **时段闸 strategy.can_harvest_now()** —— 知识库 creatures.md
             写明"绿蘑菇=黄昏、蓝蘑菇=夜晚"，即使 mod 是旧版（ready 只报
             canbepicked）也不该把白天的绿蘑菇当目标。两道闸是双保险：
             知识层是唯一真源，mod 的 ready 是引擎实况。
          3. **带刺闸 strategy.can_pick_safely()** —— 采了扣血的植物
             （marsh_bush tags=thorny，MARSHBUSH_DAMAGE=3.0）默认不采。
             用户 2026-11-07 15:06 真机：饿肚子反复采 marsh_bush 一路掉血，
             twigs 早够了还在采。allow_thorns=True 由"血够且真缺"的调用方
             显式放行；普通采集合调用方一律默认排除。
        """
        import strategy
        phase = self.phase
        out = []
        for e in self.entities:
            if "pick" not in (e.get("caps") or []):
                continue
            if e.get("ready") is False:
                continue
            name = str(e.get("prefab") or e.get("product") or "")
            if not strategy.can_harvest_now(name, phase):
                continue
            if not allow_thorns and not strategy.can_pick_safely(name, self.hp or 1.0):
                continue
            if product is not None and e.get("product") != product:
                continue
            out.append(e)
        out.sort(key=lambda e: float(e.get("dist") or 999))
        return out

    def dropped(self, prefab: str | None = None) -> list[dict]:
        out = [e for e in self.entities
               if "pickup" in (e.get("caps") or [])
               and (prefab is None or e.get("prefab") == prefab)]
        out.sort(key=lambda e: float(e.get("dist") or 999))
        return out

    def trees(self) -> list[dict]:
        out = [e for e in self.entities
               if "work" in (e.get("caps") or []) and (e.get("work") or 0) > 0]
        out.sort(key=lambda e: float(e.get("dist") or 999))
        return out

    def hammerables(self, max_dist: float = 14.0) -> list[dict]:
        """能锤掉的结构（猪头棒、猪人房、箱子…）。

        和树一样有 workable，区别在动作是 HAMMER，所以单独一列。
        """
        out = [e for e in self.entities
               if "hammer" in (e.get("caps") or [])
               and float(e.get("dist") or 999) <= max_dist]
        out.sort(key=lambda e: float(e.get("dist") or 999))
        return out

    def activatables(self, max_dist: float = 20.0) -> list[dict]:
        """还没激活、可以激活的结构（复活石这类）。"""
        out = [e for e in self.entities
               if "activate" in (e.get("caps") or [])
               and float(e.get("dist") or 999) <= max_dist]
        out.sort(key=lambda e: float(e.get("dist") or 999))
        return out

    # ---------- 输出 ----------

    def brief(self) -> str:
        px, pz = self.pos
        return (f"D{self.day} {self.phase} ({px:.0f},{pz:.0f}) "
                f"hp{self.hp:.0%} 饱{self.hunger:.0%} 智{self.sanity:.0%} "
                f"包{len(self.inventory)}/{self.bag_slots}")

    def __repr__(self) -> str:
        return f"<World {self.brief()}>"


def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])
