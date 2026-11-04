"""死亡归因。

抄的是 PhyAgentOS 的 LESSONS.md（arXiv:2607.16636）：它把裸 LLM 的存活从
1.02 天提到 2.10 天，靠的就是"死一次，把死因固化成一条规则"。

但它的归因方式是把死因写成自然语言丢回 prompt，模型下次自己想起来。我们这里
做得更硬一点：**归因必须指到某一层**，因为只有指到层，才知道该改什么。

    死于黑暗 + 身上有草有枝   → 战术层失职（材料够了却没有把火把做出来）
    死于黑暗 + 身上没材料     → 策略层失职（白天没把过夜的东西备齐）
    死于饥饿 + 背包里有食物   → 反射层失职（饿了没吃，阈值或判断出错）
    死于饥饿 + 背包是空的     → 策略层失职（没有安排采集，或者存粮缓冲太薄）
    死于怪物                  → 反射层失职（没跑）

这个分类不是为了写报告好看。它决定了下一步改哪里：如果十条教训里有七条是
"策略层没安排"，那再怎么调反射阈值都没用。
"""

from __future__ import annotations

import json
from pathlib import Path

FOOD_WORDS = ("berries", "carrot", "seeds", "meat", "morsel", "cooked")


def _has_food(inv: dict) -> bool:
    return any(any(f in k for f in FOOD_WORDS) and v > 0 for k, v in inv.items())


def _has_light(snap: dict) -> bool:
    return bool(snap.get("fire")) or snap.get("equipped") == "torch" \
        or snap.get("counts", {}).get("torch", 0) > 0


class Lessons:
    """一份跨局累积的死因清单。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.items: list[dict] = []
        if self.path.exists():
            try:
                self.items = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.items = []

    # ------------------------------------------------------------ 归因

    def autopsy(self, snap: dict, goal: str = "") -> dict:
        """从死亡瞬间的快照反推死因和责任人。

        判定顺序是有讲究的：黑暗排第一，因为饥荒里"夜里没光"会直接
        扣血致死，而这时候饱食度往往还有一大截。先判饥饿会把这类死亡
        误诊成饿死。
        """
        inv = snap.get("counts") or {}
        night = snap.get("phase") == "night"
        hr = float(snap.get("hunger", 1.0))
        light = _has_light(snap)
        food = _has_food(inv)

        if night and not light:
            cause = "darkness"
            if inv.get("cutgrass", 0) >= 2 and inv.get("twigs", 0) >= 2:
                fault = "tactics"   # 材料在手上，就是没做
                note = "有草有枝却没做出火把"
            else:
                fault = "strategy"  # 白天没备
                note = "天黑前没把过夜的材料备齐"
        elif hr <= 3.0:
            cause = "starvation"
            if food:
                fault = "reflex"
                note = "背包里有吃的却没吃"
            else:
                fault = "strategy"
                note = "存粮断了，采集安排得不够"
        elif snap.get("threat"):
            cause = "combat"
            fault = "reflex"
            note = "身边有威胁时没撤"
        else:
            cause = "unknown"
            fault = "unknown"
            note = "需要更多现场信息"

        return {
            "day": snap.get("day"),
            "phase": snap.get("phase"),
            "cause": cause,
            "fault": fault,
            "note": note,
            "goal": goal,
            "hunger": round(hr, 1),
            "hp": round(float(snap.get("hp", 0)), 1),
            "inv": inv,
            "pos": snap.get("pos"),
        }

    def record(self, lesson: dict) -> None:
        self.items.append(lesson)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8")

    # ------------------------------------------------------------ 反查

    def advice(self, w) -> list[str]:
        """当前情境命中过哪些教训。

        只返回"这个情境上次死过"的提示，具体怎么改由策略层决定。
        """
        out: list[str] = []
        if w.is_dusk and not _has_light({
            "fire": bool(w.fire()), "equipped": w.equipped, "counts": w.counts,
        }):
            if self._seen("darkness", "dusk_or_night"):
                out.append("上次就是天黑没光死的，现在立刻解决光源")
        if w.hunger < 0.4 and not w.bag_food():
            if self._seen("starvation", None):
                out.append("上次是饿死的，存粮不能再断了")
        # 死于战斗的教训必须有回查出口，否则“死于怪物→反射层”的归因
        # 永远只是一份写给人类看的验尸报告。
        try:
            t = w.nearest_threat(18.0)
        except AttributeError:
            t = None
        if t is not None and self._seen("combat", None):
            out.append(f"上次死于战斗。{t.get('prefab')} 这种跑不过的，别等第一口")
        return out

    def _seen(self, cause: str, _tag: str | None) -> bool:
        return any(i.get("cause") == cause for i in self.items)

    # ------------------------------------------------------------ 报告

    def report(self) -> str:
        if not self.items:
            return "还没有死亡记录。"
        lines = [f"共 {len(self.items)} 次死亡："]
        by_fault: dict[str, int] = {}
        for i in self.items:
            by_fault[i["fault"]] = by_fault.get(i["fault"], 0) + 1
        name = {"reflex": "反射层", "tactics": "战术层",
                "strategy": "策略层", "unknown": "未定"}
        for k, v in sorted(by_fault.items(), key=lambda kv: -kv[1]):
            lines.append(f"  {name.get(k, k):<5} {v} 次")
        lines.append("  明细：")
        for i in self.items:
            lines.append(
                f"    第 {i['day']} 天 {i['phase']} · {i['cause']} · "
                f"{i['note']}（当时在执行 {i['goal'] or '无'}）")
        return "\n".join(lines)
