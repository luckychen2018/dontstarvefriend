"""策略知识查询层：brain 决策时查这里，而不是把游戏知识硬编码进 if 分支。

数据源：
  - knowledge/strategy/*.md  （策略知识，从 wiki + 源码整理）
  - knowledge/game/*.json    （硬数据：配方、数值、组件）

为什么要有这层：用户的目标是"训练本地 brain 让他都知道"。知识如果散在
drive.py/skills.py 的注释和 if 里，既查不到、也改不动、更没法让 brain
自己积累。抽成结构化数据 + 查询接口，知识才"活"起来。

当前覆盖：食物、物品价值/稀有度/用途（捡拾与清背包的唯一依据）。
后续按路线图扩：战斗（kiting 打法）、科技（建筑链）、季节（保暖/雨季）。

详见 knowledge/strategy/items.md。用户定的原则：基础料囤到两组(40)或背包
快满就不捡，没达到就多捡；食物按饥饿加权；花瓣攒到 12 造花环回理智；
**捡多少不是常数**，随稀有度、库存缺口、背包余量变。
"""
from __future__ import annotations


# 食物效果表：name -> {health, hunger, sanity, cooked(熟食名), note}
# 数值来自 wiki + prefabs/*.lua 的 edible 组件。正数=回、负数=掉。
FOODS: dict[str, dict] = {
    # ---- 蘑菇（生吃 vs 熟吃差别极大）----
    "green_cap":        {"health": 0, "hunger": 12.5, "sanity": -50, "cooked": "green_cap_cooked",
                          "note": "绿蘑菇生吃，掉 50 理智"},
    "green_cap_cooked": {"health": -1, "hunger": 0, "sanity": 15,
                          "note": "绿蘑菇熟吃，回 15 理智"},
    "blue_cap":         {"health": 20, "hunger": 12.5, "sanity": -15, "cooked": "blue_cap_cooked",
                          "note": "蓝蘑菇生吃，回 20 血"},
    "blue_cap_cooked":  {"health": -3, "hunger": 0, "sanity": 10,
                          "note": "蓝蘑菇熟吃，回 10 理智"},
    "red_cap":          {"health": -20, "hunger": 12.5, "sanity": 0, "cooked": "red_cap_cooked",
                          "note": "红蘑菇生吃，掉 20 血"},
    "red_cap_cooked":   {"health": 1, "hunger": 0, "sanity": -10,
                          "note": "红蘑菇熟吃，掉 10 理智，最差"},
    # ---- 常见食物 ----
    "berries":          {"health": 0, "hunger": 9.375, "sanity": 0, "cooked": "berries_cooked",
                          "note": "浆果，熟吃更好"},
    "berries_cooked":   {"health": 1, "hunger": 12.5, "sanity": 0, "note": "熟浆果"},
    "carrot":           {"health": 1, "hunger": 12.5, "sanity": 0, "cooked": "carrot_cooked",
                          "note": "胡萝卜"},
    "meat":             {"health": -20, "hunger": 25, "sanity": -15, "cooked": "meat_cooked",
                          "note": "生肉，掉血掉理智，必须烤"},
    "meat_cooked":      {"health": 3, "hunger": 25, "sanity": 0, "note": "熟肉"},
    "morsel":           {"health": -1, "hunger": 12.5, "sanity": -10, "cooked": "morsel_cooked",
                          "note": "小肉，烤熟吃"},
    "morsel_cooked":    {"health": 1, "hunger": 12.5, "sanity": 0, "note": "熟小肉"},
    "monstermeat":      {"health": -20, "hunger": 25, "sanity": -15, "cooked": "monstermeat_cooked",
                          "note": "怪物肉，有毒"},
    "monstermeat_cooked": {"health": -3, "hunger": 25, "sanity": -15, "note": "熟怪物肉，仍掉理智"},
    "seeds":            {"health": 0, "hunger": 4.6875, "sanity": 0, "note": "种子，应急粮"},
    "petals":           {"health": 0, "hunger": 0, "sanity": -5,
                          "note": "花瓣生吃掉理智、别当饭吃；真正用途是攒 12 片造 flowerhat 花环，戴上持续回理智（见 ITEM_VALUE/CRAFT_FROM）"},
    # 沙漠生态主食：仙人掌肉（DLC prefab cactus 采下，edible +8血 +5理智 VEGGIE）。
    # 是低血/饥饿时的优质食物，缺它时低血决策查 health_food() 找不到任何回血食，
    # 只能空转 cook_and_eat"背包里没有吃的"（L003 第1死、本轮 D3 活体死循环）。
    "cactus_meat":      {"health": 8, "hunger": 12.5, "sanity": 5, "note": "仙人掌肉，回血回理智"},
    "cactus_flower":    {"health": 8, "hunger": 12.5, "sanity": 5, "note": "仙人掌花，回血回理智"},
}


def food_effect(name: str) -> dict | None:
    """某食物的效果 {health, hunger, sanity}，未知返回 None。"""
    return FOODS.get(name)


def is_safe_food(name: str) -> bool:
    """能不能放心吃：不大量掉血、不大量掉理智。

    关键：蓝蘑菇 blue_cap 生吃 **回 20 血**（health=+20），却同时掉 15 理智
    （sanity=-15）。旧的 `sanity >= -10` 把它一票否决成"不安全"，导致它在
    森林生态（只有蘑菇、没浆果/胡萝卜）里被 drive 的 safe_food 过滤掉，
    角色背着回血 20 的蓝蘑菇活活饿死（第 40 次死亡 starvation）。规则改为：
    只要"明显回血"（health >= +5），sanity 的轻微负值（>= -20）就不构成否决
    ——回血食物在缺血/饥饿时就是救命粮，掉 15 理智完全无所谓。绿蘑菇（-50
    理智会刷影怪）、红蘑菇（-20 血）仍按原阈值判为有害。
    """
    e = FOODS.get(name)
    if e is None:
        return True  # 未知食物默认当安全（避免漏吃）
    health = e.get("health", 0)
    sanity = e.get("sanity", 0)
    if health >= -5 and sanity >= -10:
        return True
    # 明显回血的食物，容忍轻度掉理智（blue_cap +20 血 / -15 智）
    return health >= 5 and sanity >= -20


def is_harmful_food(name: str) -> bool:
    """是不是有害食物（掉大量血或大量理智），濒死才吃。

    阈值放宽到 -5：烤绿蘑菇 health=-1 但回 15 理智，是"好东西"不算有害；
    怪物肉 -20 血、生肉 -20 血 -15 理智才是真有害。
    蓝蘑菇 +20 血 / -15 智是回血食物，不算有害（与 is_safe_food 对齐）。
    """
    e = FOODS.get(name)
    if e is None:
        return False
    health = e.get("health", 0)
    sanity = e.get("sanity", 0)
    if health < -5 or sanity < -10:
        # 明显回血的食物不算有害，哪怕轻度掉理智
        return not (health >= 5 and sanity >= -20)
    return False


def cook_to(name: str) -> str | None:
    """生食烤熟后的名字（如 green_cap -> green_cap_cooked）。"""
    e = FOODS.get(name)
    return e.get("cooked") if e else None


def sanity_food() -> list[str]:
    """能回理智的食物（烤熟优先），供"理智低"决策用。"""
    return [n for n, e in FOODS.items() if e.get("sanity", 0) > 0]


# ---------------------------------------------------------------- 物品价值
# name -> {tier(0~5 稀有/有用程度), target(目标库存，一组=20), uses(用途)}
# 这是"路上捡不捡 / 清背包丢不丢"的**唯一数据源**，别在 skills.py 里另写一份。
# 数值与理由见 knowledge/strategy/items.md。
ITEM_VALUE: dict[str, dict] = {
    # tier 5：稀有 / 科技命门，见就捡
    # 用户 23:20 定的出门储备口径："一组碎石、一组金子"，一组=20。
    # 原来写 8 会让 GATHER 形态永远差一口气、卡到超时才肯出门。
    "goldnugget":     {"tier": 5, "target": 20, "uses": "一本1、晶体管2（二本共4金）"},
    "gears":          {"tier": 5, "target": 4,  "uses": "冰箱、雪球发射器"},
    "livinglog":      {"tier": 5, "target": 4,  "uses": "魔法物品"},
    "nightmarefuel":  {"tier": 5, "target": 8,  "uses": "暗影装备"},
    # tier 4：工具/装备关键料 + 优质食物
    "flint":          {"tier": 4, "target": 20, "uses": "斧头1、镐子2，科技链第一道门"},
    "charcoal":       {"tier": 4, "target": 12, "uses": "锅2、火坑、药膏"},
    "silk":           {"tier": 4, "target": 8,  "uses": "帐篷、钓竿、高礼帽"},
    "spider_gland":   {"tier": 4, "target": 4,  "uses": "回血药膏"},
    "berries":        {"tier": 4, "target": 8,  "uses": "食物", "food": True},
    "carrot":         {"tier": 4, "target": 8,  "uses": "食物", "food": True},
    "cactus_meat":    {"tier": 4, "target": 8,  "uses": "沙漠食物 +8血+5智", "food": True},
    "cactus_flower":  {"tier": 4, "target": 8,  "uses": "沙漠食物", "food": True},
    "meat":           {"tier": 4, "target": 6,  "uses": "烤熟吃", "food": True},
    "morsel":         {"tier": 4, "target": 6,  "uses": "烤熟吃", "food": True},
    # tier 3：基础建材 / 有明确配方的消耗品
    "log":            {"tier": 3, "target": 40, "uses": "营火2、一本4、木板"},
    "rocks":          {"tier": 3, "target": 40, "uses": "火坑12、一本4、石砖"},
    "nitre":          {"tier": 3, "target": 20, "uses": "火药、肥料"},
    "petals":         {"tier": 3, "target": 12, "uses": "12片造 flowerhat 花环，戴上持续回理智",
                       "sanity_item": True},
    "green_cap":      {"tier": 3, "target": 6,  "uses": "烤熟 +15理智", "food": True},
    "blue_cap":       {"tier": 3, "target": 6,  "uses": "生吃 +20血", "food": True},
    "seeds":          {"tier": 3, "target": 6,  "uses": "应急粮、种田", "food": True},
    # tier 2：量大易得
    "cutgrass":       {"tier": 2, "target": 40, "uses": "火把2、营火3、绳子、背包4、草帽12"},
    "twigs":          {"tier": 2, "target": 40, "uses": "工具、火把2、背包4、陷阱2"},
    "pinecone":       {"tier": 2, "target": 2,  "uses": "种树，留2个够"},
    "houndstooth":    {"tier": 2, "target": 6,  "uses": "陷阱、吹箭"},
    "butterflywings": {"tier": 2, "target": 4,  "uses": "种花、食物"},
    "cutreeds":       {"tier": 2, "target": 12, "uses": "纸、鸟笼"},
    # tier 1：有害 / 几乎无用
    "red_cap":        {"tier": 1, "target": 0,  "uses": "生吃 -20血，别捡来吃"},
    "monster_meat":   {"tier": 1, "target": 0,  "uses": "有毒"},
    # tier 0：垃圾，永不捡
    "poop":           {"tier": 0, "target": 0,  "uses": "垃圾"},
    "guano":          {"tier": 0, "target": 0,  "uses": "垃圾"},
    "rot":            {"tier": 0, "target": 0,  "uses": "垃圾"},
    "spoiled_food":   {"tier": 0, "target": 0,  "uses": "垃圾"},
    "ash":            {"tier": 0, "target": 0,  "uses": "垃圾"},
}

# 攒够就能造的东西（用途知识，不只是数值）
CRAFT_FROM: dict[str, str] = {
    "petals": "flowerhat",     # 12 片 → 花环，持续回理智
    "cutgrass": "strawhat",    # 12 根 → 草帽
    "twigs": "trap",           # 2 枝 + 6 草 → 陷阱
}

# 清背包时绝不丢：科技命门、工具、能立刻换安全的消耗品
PROTECT: set[str] = {
    "log", "rocks", "flint", "goldnugget", "cutgrass", "twigs", "charcoal",
    "nitre", "gears", "silk", "spider_gland", "livinglog", "nightmarefuel",
    "axe", "pickaxe", "torch", "hammer", "backpack", "flowerhat",
    "green_cap", "blue_cap", "cactus_meat",
}


def item_info(name: str) -> dict | None:
    return ITEM_VALUE.get(name)


def stock_target(name: str) -> int:
    """这东西该囤到多少（0 = 不值得捡）。"""
    e = ITEM_VALUE.get(name)
    return int(e["target"]) if e else 0


def craft_from(name: str) -> str | None:
    """攒够这个材料能造什么（用途知识）。"""
    return CRAFT_FROM.get(name)


def flowerhat_ready(counts: dict, equipped: str | None) -> bool:
    """花瓣够 12 且还没戴花环 —— 该造了。"""
    return (int(counts.get("petals", 0)) >= 12
            and int(counts.get("flowerhat", 0)) == 0
            and equipped != "flowerhat")


def pickup_score(name: str, counts: dict, free_slots: int,
                 hungry: float = 0.0, low_sanity: float = 0.0) -> float:
    """该不该顺手捡这一件：分数越高越该捡，负数=别捡。

    hungry / low_sanity 都是 0~1 的「缺口程度」（1 = 最急）。
    用户定调：只要背包不满，东西可以一直带在身上，**不存在主动扔**；
    「两组」只是停止「专门去采」的阈值，不是拒绝顺路捡、更不是丢。
    食物随饥饿加权；花瓣随理智缺口加权；捡多少不能写死。
    """
    if free_slots <= 0:
        return -1.0
    e = ITEM_VALUE.get(name)
    if e is None:
        return 5.0            # 未知物品：中性偏低，别完全忽略
    tier = int(e["tier"])
    target = int(e["target"])
    if tier <= 0 or target <= 0:
        return -1.0
    have = int(counts.get(name, 0))
    # ★「够了」只是**不再专门去采**（gather/mine 的 target 由 drive 管），
    # 不等于顺路看到也不捡、更不等于丢。用户明确：只要背包不满，东西可以
    # 一直放在身上，不存在主动扔；只有满包才考虑丢最没用的。
    # 所以够了仍给 tier 基础分（会顺手捡，但排在缺料后面），缺口加成归零。
    # 背包紧时下面的「free<=2 且 tier<4 重罚」自然把低价值物筛掉。
    shortage = max(0.0, 1.0 - have / max(target, 1))
    score = tier * 10.0 + shortage * 10.0
    if e.get("food"):
        score += hungry * 16.0
    if e.get("sanity_item"):
        score += low_sanity * 14.0
    # 背包只剩 ≤2 格时只留给高价值物品
    if free_slots <= 2 and tier < 4:
        score -= 22.0
    return score


def is_junk(name: str, counts: dict, has_flowerhat: bool = False) -> bool:
    """清背包时能不能丢。旧版把攒花环中的花瓣当垃圾丢，是花环 0 次的元凶。"""
    if name in PROTECT:
        return False
    if name == "petals":
        # 攒到 12 造花环之前绝不丢；已有花环才可能算多余
        return has_flowerhat and int(counts.get("petals", 0)) > 0
    e = ITEM_VALUE.get(name)
    if e is None:
        return False
    if int(e["tier"]) <= 0:
        return True
    have = int(counts.get(name, 0))
    if name == "pinecone":
        return have > 2
    if name == "torch":
        return have > 1       # 火把不堆叠，留一把照明
    return have > int(e["target"])


def health_food() -> list[str]:
    """能回血的食物，供"血低"决策用。"""
    return [n for n, e in FOODS.items() if e.get("health", 0) > 0]


# ===========================================================================
# 生物交互知识（knowledge/strategy/creatures.md）
#
# 用户 2026-11-05 的两次真机教训：
#   1. 白天去采绿蘑菇 —— 蘑菇只在自己的 open_time 冒出地面，其它时段
#      Pick 被引擎拒绝（caninteractwith=false）。知识库写了"绿=黄昏"，
#      但 gather 从来没查过，白跑一趟还饿了一天。
#   2. 追兔子 —— 兔子跑得快追不上，白费探索路线。正确抓法是草陷阱。
#      知识库写了"绝不追兔子"，但 huntables 白名单里照样列着 rabbit。
# 根子都是同一条：**知识写进了 md，决策层没查**。下面这组接口把 md
# 变成可查询的数据，任何"能不能采/该不该追/什么时候能采"都必须走这里。
# ===========================================================================

# 蘑菇/时段性采集物：prefab(或产物) -> 只有在这些 phase 才采得到
# 依据 prefabs/mushrooms.lua:285-289 的 open_time。
TIME_GATED: dict[str, set[str]] = {
    "red_mushroom":   {"day"},
    "red_cap":        {"day"},
    "green_mushroom": {"dusk"},
    "green_cap":      {"dusk"},
    "blue_mushroom":  {"night"},
    "blue_cap":       {"night"},
}


def harvest_phase(name: str) -> set[str] | None:
    """这东西只在哪些时段采得到？None = 不受时段限制。

    传 prefab 名或产物名都行（mod 的 entity 用 prefab、gather 用 product）。
    """
    return TIME_GATED.get(name)


def can_harvest_now(name: str, phase: str) -> bool:
    """现在这个 phase 能不能采它。phase ∈ day/dusk/night。

    ★ 决策层每个"去采 X"的意图发出前都必须先过这一道闸——
      不然又会出现"白天去采绿蘑菇"（真机 21:26 那次）。
    """
    phases = harvest_phase(name)
    return phases is None or phase in phases


# 可猎动物（无害、能打、打死掉肉）。rabbit 明确排除：跑得快追不上，
# 正确抓法是草陷阱（CRAFT_FROM: twigs -> trap）。
# 依据 knowledge/strategy/creatures.md + survival.md 的战斗表。
HUNTABLE: set[str] = {
    "robin", "crow", "bird", "mole", "puffin", "seagull",
    "wobster", "butterfly",
}


def is_huntable(prefab: str) -> bool:
    """这个值不值得追着打？False = 别追（追不上/不划算）。"""
    return prefab in HUNTABLE


# 不会主动攻击玩家的野生动物（威胁识别的兜底白名单）。
# 与 HUNTABLE 刻意分开：mole/butterfly 可猎，rabbit 不可猎但都不攻击人；
# fireflies 不攻击人也不可猎。以前 world.threats() 里另写了一份 HARMLESS，
# 和这里分叉——现在统一收归知识层。
PASSIVE: set[str] = {
    "robin", "crow", "butterfly", "rabbit", "bird",
    "fireflies", "mole", "puffin", "seagull", "wobster",
}


def is_passive(prefab: str) -> bool:
    """这生物不会主动攻击人（知识库抽不到物种时的兜底判据）。"""
    return prefab in PASSIVE


def trap_for(prefab: str) -> str | None:
    """该用什么陷阱抓它（而不是追）。None = 没有对应陷阱。

    目前只有兔子：trap（草陷阱，6草2枝、无需科技）。
    """
    return {"rabbit": "trap"}.get(prefab)


# ===========================================================================
# 生存时序硬数字（knowledge/survival.md）
# 之前散在 drive.py 的注释里，决策层从没查过——黄昏该收尾、夜里必须
# 有光、火把 75 秒撑不过整夜，这些是硬约束不是经验值。
# ===========================================================================
PHASE_SECONDS: dict[str, float] = {
    "day": 300.0, "dusk": 120.0, "night": 60.0,
}
DAY_SECONDS = 480.0
HUNGER_PER_DAY = 75.0
TORCH_SECONDS = 75.0
CAMPFIRE_SECONDS = 270.0
CAMPFIRE_BASE_SECONDS = 135.0


def phase_seconds(phase: str) -> float:
    """这个时段总共多少秒（用于"还够不够跑一趟"的判断）。"""
    return PHASE_SECONDS.get(phase, 0.0)


def torch_outlasts_night() -> bool:
    """一根火把够不够撑一整夜。False → 过夜必须营火/备两根。"""
    return TORCH_SECONDS >= PHASE_SECONDS["night"]


def should_head_home(phase: str) -> bool:
    """该收尾别跑远了吗？黄昏 120 秒只够在附近收尾。"""
    return phase == "dusk"
