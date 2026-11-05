"""策略知识查询层：brain 决策时查这里，而不是把游戏知识硬编码进 if 分支。

数据源：
  - knowledge/strategy/*.md  （策略知识，从 wiki + 源码整理）
  - knowledge/game/*.json    （硬数据：配方、数值、组件）

为什么要有这层：用户的目标是"训练本地 brain 让他都知道"。知识如果散在
drive.py/skills.py 的注释和 if 里，既查不到、也改不动、更没法让 brain
自己积累。抽成结构化数据 + 查询接口，知识才"活"起来。

当前覆盖：食物。后续按路线图扩：战斗（kiting 打法）、资源（稀有度）、
科技（建筑链）、季节（保暖/雨季）。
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
    "petals":           {"health": 0, "hunger": 0, "sanity": -5, "note": "花瓣，掉理智，别当饭吃（health 记 0：它不是回血食物，health_food 不该返回它）"},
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
    """能不能放心吃：不大量掉血、不大量掉理智。"""
    e = FOODS.get(name)
    if e is None:
        return True  # 未知食物默认当安全（避免漏吃）
    return e.get("health", 0) >= -5 and e.get("sanity", 0) >= -10


def is_harmful_food(name: str) -> bool:
    """是不是有害食物（掉大量血或大量理智），濒死才吃。

    阈值放宽到 -5：烤绿蘑菇 health=-1 但回 15 理智，是"好东西"不算有害；
    怪物肉 -20 血、生肉 -20 血 -15 理智才是真有害。
    """
    e = FOODS.get(name)
    if e is None:
        return False
    return e.get("health", 0) < -5 or e.get("sanity", 0) < -10


def cook_to(name: str) -> str | None:
    """生食烤熟后的名字（如 green_cap -> green_cap_cooked）。"""
    e = FOODS.get(name)
    return e.get("cooked") if e else None


def sanity_food() -> list[str]:
    """能回理智的食物（烤熟优先），供"理智低"决策用。"""
    return [n for n, e in FOODS.items() if e.get("sanity", 0) > 0]


def health_food() -> list[str]:
    """能回血的食物，供"血低"决策用。"""
    return [n for n, e in FOODS.items() if e.get("health", 0) > 0]
