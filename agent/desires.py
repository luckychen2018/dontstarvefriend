"""欲望清单：程序维护的持久目标，drive 的"聚焦"依据。

drive 以前是"每 0.4 秒从状态重算的纯打分器"——它不记得上一轮在推进什么，
所以"造镐子路上被火把抢材料""草满了还采""一直 explore 瞎走"全是它的症状：
不是打分算错了，是**没有"我当前在干哪一件事"这个记忆**。

这里把它升级成"清单驱动"：

    清单决定"现在该干哪一件事"（选目标、聚焦、锁存）
    打分器只决定"这件事内部怎么走"（选动作）

三层欲望，聚焦规则不同：

    urgent      光 / 威胁 / 濒死 —— 永远插队，打断任何聚焦。
                保命不能被"聚焦科技"压住，所以它们不在任何 exclude 清单里。
    goal        多步目标（科技/建家/背包）—— 可聚焦，达成即锁存，
                聚焦期内无关动作降权，让角色持续推进这一件事。
    stock       储备（草/枝/石头/斧头/火把）—— goal 的前置手段，也是生存
                基础，不单独聚焦、不被降权，顺路补。
    background  探索 / 好奇 / 激活 / 锤 —— 状态都稳时的溢出行为。

二元性：清单由程序维护（确定性规则，无 AI 也照常工作）；AI 只做一件可选的
事——建议重排 goal 的优先级。AI 缺席时清单零变化。
"""
from __future__ import annotations


def _tech_done(d, w) -> bool:
    return d.tech_rank >= 1


def _base_done(d, w) -> bool:
    return d.base_built


def _pack_done(d, w) -> bool:
    return w.count("backpack") > 0 or w.equipped == "backpack"


# 多步目标注册表。key 就是 drive 里 Option 的 skill 名。
#   done    —— 达成判定（drive, world) -> bool
#   exclude —— 聚焦期内要降权的"无关"动作：另一个 goal + 纯背景（探索/激活/锤）。
#              储备（gather/chop/mine/craft）不在里面，因为它们是 goal 的前置
#              手段、也是生存基础，聚焦时照样要维持。
GOALS = {
    "tech_up": {
        "name": "造科技机器",
        "done": _tech_done,
        "exclude": {"explore", "activate", "hammer", "build_base", "make_backpack"},
    },
    "build_base": {
        "name": "建家（火坑+箱子）",
        "done": _base_done,
        "exclude": {"explore", "activate", "hammer", "tech_up", "make_backpack"},
    },
    "make_backpack": {
        "name": "造背包",
        "done": _pack_done,
        "exclude": {"explore", "activate", "hammer", "tech_up", "build_base"},
    },
}


def satisfied(goal: str, d, w) -> bool:
    """这个多步目标达成没有。"""
    g = GOALS.get(goal)
    return bool(g and g["done"](d, w))
