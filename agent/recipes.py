"""配方图：把知识库里抽出来的配方，变成"能不能造、还缺什么、先造什么"。

为什么要有它：
  策略层原来只会"材料够就造，不够就算了"。这等于把科技树砍掉了——
  想造背包（4 草 4 枝）得先有科技机器，想有科技机器得先有 4 石头，
  想有石头得先有镐子，想有镐子得有 2 燧石。四层依赖，凭 if 写不完。

  所以把依赖关系的计算从策略里剥出来，放进这个纯数据模块：
  策略只需要问"造 X 还缺什么、按什么顺序造"，不再关心配方细节。

两条来自源码的硬事实（不看源码一定会错）：
  1. 科技机器的配方名是 **researchlab**，prefab 才叫 sciencemachine。
     按 prefab 名去查配方，查不到，科技树就永远是空的。
  2. 二级科技同理是 researchlab2。它自己的门槛是 SCIENCE_ONE，
     即"先造一级，再造二级"——依赖是链式的，不是并列的。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge" / "game"

# 科技层级。数字只用来比较"够不够"，不表达具体是什么机器。
TECH_RANK = {
    "NONE": 0,
    "SCIENCE_ONE": 1, "MAGIC_ONE": 1,
    "SCIENCE_TWO": 2, "MAGIC_TWO": 2,
    "SCIENCE_THREE": 3, "MAGIC_THREE": 3, "ANCIENT_ONE": 2,
    "ANCIENT_TWO": 3, "ANCIENT_THREE": 4, "ANCIENT_FOUR": 5,
}

# 一把能撑起整棵树的机器：rank 1 靠 sciencemachine，rank 2 靠 alchemymachine
TECH_MACHINE = {1: "researchlab", 2: "researchlab2"}
# 造出来之后场上的 prefab 名（recipe 名和 prefab 名不一样，这里必须分开）
TECH_PREFAB = {1: {"sciencemachine"}, 2: {"alchemymachine"}}


@dataclass(frozen=True)
class Recipe:
    name: str
    ingredients: dict[str, int]
    tab: str
    tech: str

    @property
    def rank(self) -> int:
        return TECH_RANK.get(self.tech, 0)


_CACHE: dict[str, Recipe] | None = None


def all_recipes() -> dict[str, Recipe]:
    """合并 base / sw / hamlet 三份配方表。后出现的覆盖同名（DLC 会改数值）。"""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    out: dict[str, Recipe] = {}
    for dlc in ("base", "sw", "hamlet"):
        p = KB_DIR / f"{dlc}.json"
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for item in data.get("recipes") or []:
            name = item.get("name")
            if not name:
                continue
            try:
                ing = {str(k): int(v) for k, v in (item.get("ingredients") or {}).items()}
            except (TypeError, ValueError):
                continue
            out[str(name)] = Recipe(
                name=str(name), ingredients=ing,
                tab=str(item.get("tab") or ""),
                tech=str(item.get("tech") or "NONE"),
            )
    _CACHE = out
    return out


def get(name: str) -> Recipe | None:
    return all_recipes().get(name)


def craftable(name: str) -> bool:
    """能不能"造"出来，而不是必须出去弄。

    有些名字既是配方又是原料：金块可以用船难币（dubloon）换，草可以合成
    rope、rope 又能拆回草。把它们当可造物，依赖图就会拐进"换币""拆解"
    这种我们根本没有的能力里。所以凡是 SOURCE 里登记了来源的，一律
    当原料——"去弄"永远比"去合成"可靠。
    """
    return name in all_recipes() and name not in RAW


def plan(name: str, counts: dict[str, int] | None = None,
         _path: tuple[str, ...] = ()) -> list[str]:
    """返回"造出 name 需要按顺序执行哪些 craft"，依赖在前，自己在最后。

    counts 是背包里现有数量：已有的中间产物不会再造一遍。
    循环依赖（极少见）直接截断，宁可少造一步也不要无限递归。
    """
    counts = counts or {}
    rec = get(name)
    if rec is None:
        return []
    if name in _path:
        return []
    if counts.get(name, 0) > 0:
        return []          # 已经有了，不造

    steps: list[str] = []
    for ing, need in rec.ingredients.items():
        if counts.get(ing, 0) >= need:
            continue
        # 中间产物（能自己造）先递归；原料（不能造）留给采集
        if craftable(ing):
            for s in plan(ing, counts, _path + (name,)):
                if s not in steps:
                    steps.append(s)
    steps.append(name)
    return steps


def leaf_needs(name: str, counts: dict[str, int] | None = None,
               _path: tuple[str, ...] = ()) -> dict[str, int]:
    """把依赖一路展开，算"最终还得出去弄多少原料"。

    中间产物不出现——它们会被 craft 掉。这个数用来决定"还值不值得跑一趟"，
    比如造一个 boards 要先砍 4 根木头，策略据此判断要不要现在去砍。
    """
    counts = dict(counts or {})
    rec = get(name)
    if rec is None or name in _path:
        return {}

    out: dict[str, int] = {}
    for ing, need in rec.ingredients.items():
        have = counts.get(ing, 0)
        short = need - have
        if short <= 0:
            continue
        if craftable(ing):
            # 已有的先扣掉，再把剩下的按"份数"展开成原料。
            # 必须乘 short：一个箱子要 3 块木板，每块木板 4 根木头 = 12 根。
            # 早先漏了乘数，算出来是 4 根，于是策略每次只砍 4 根就以为够了。
            counts[ing] = 0
            sub = leaf_needs(ing, {}, _path + (name,))
            for k, v in sub.items():
                out[k] = out.get(k, 0) + v * short
        else:
            out[ing] = out.get(ing, 0) + short
    return out


def tech_machine_for(rank: int) -> str | None:
    """要满足 rank 级科技，需要哪一台机器（已经是 recipe 名）。"""
    return TECH_MACHINE.get(rank)


def tech_prefabs(rank: int) -> set[str]:
    return TECH_PREFAB.get(rank, set())


# 原料从哪来。值是（技能名, 参数），技能名都能在 skills.py 里找到。
# 没列在这里的原料说明我们还没有获取手段——策略应该老实报"弄不到"，
# 而不是反复尝试一个不存在的技能。
SOURCE: dict[str, tuple[str, str]] = {
    "log": ("chop", ""),
    "rocks": ("mine", "rocks"),
    "goldnugget": ("mine", "goldnugget"),
    "flint": ("pickup", "flint"),
    "cutgrass": ("gather", "cutgrass"),
    "twigs": ("gather", "twigs"),
    "cutreeds": ("gather", "cutreeds"),
    "petals": ("gather", "petals"),
    "berries": ("gather", "berries"),
    "carrot": ("gather", "carrot"),
    "reeds": ("gather", "cutreeds"),
}


def source_of(name: str) -> tuple[str, str] | None:
    return SOURCE.get(name)


# 只当原料、永不"合成"的名字。由 SOURCE 派生，再加几个只能捡/打的。
RAW: set[str] = set(SOURCE) | {"charcoal", "silk", "seeds", "honey", "ice"}
