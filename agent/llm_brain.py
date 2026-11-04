"""把决策拆成两半：程序保底，模型选意图。

分工是刻意的，而且不对称：

    程序层（不可被模型覆盖）
        反射：血少就跑、快饿死就吃
        校验：工具名和参数白名单、坐标合法性
        执行：把意图翻译成一串具体动作，中途随时可以被反射打断

    模型层（只做选择）
        现在该干什么、为什么
        从工具清单里挑一个，附带一句台词

模型永远拿不到"移动"这种底层能力。它说"去砍树"，程序来决定砍哪棵、
怎么走过去、砍几刀。这样模型抽风时最坏的结果是"选了个笨目标"，
而不是"角色卡在石头缝里"。

没有可用密钥、请求超时、返回格式不对——全部退回规则策略器。
直播场景里"它停在那里不动"比"它做了个笨决定"糟得多。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from arbiter import Arbiter
from brain import Plan
from drive import Drive
from llm import LLMClient, LLMError
from tools import build_call, catalog, schema_for_model
from world import World

import knowledge

KNOWLEDGE_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "survival.md"

SYSTEM = """你在《饥荒》单机版里扮演威尔逊。目标只有一个：活得越久越好。

以下是这个游戏的硬数据，来自源码抽取，比你印象里的"饥荒常识"可靠：
{knowledge}

你只能通过调用工具来行动。每次只调用一个工具。
同时给一句台词，二十字以内，像人在自言自语——不要解说你的操作，不要提"工具"。

人格参考：
{persona}

可用工具：
{catalog}
"""


_KNOWLEDGE: str | None = None


def _knowledge() -> str:
    """读一次就缓存。这份文档不会在运行中变，每轮重读只是浪费磁盘。"""
    global _KNOWLEDGE
    if _KNOWLEDGE is None:
        try:
            _KNOWLEDGE = KNOWLEDGE_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            _KNOWLEDGE = "（知识库缺失，只能按常识行动）"
    return _KNOWLEDGE


def _fmt_bag(w: World) -> str:
    counts = w.counts or {}
    if not counts:
        return "空"
    return " ".join(f"{k}×{v}" for k, v in list(counts.items())[:6])


def _fmt_near(w: World, limit: int = 6) -> str:
    """附近有什么，顺带把"值不值/危不危险"标出来。

    只报名字是没用的——模型知道 hound 这个词，但不知道这一只会不会
    在二十秒内把它咬死。伤害值和食物值都是从源码抽出来的真数。
    """
    if not w.entities:
        return "什么都没有"
    parts = []
    for e in w.entities[:limit]:
        name = str(e.get("prefab"))
        dist = e.get("dist")
        d = f" {float(dist):.0f}格" if dist is not None else ""

        tag = ""
        combat = knowledge.threat(name)
        if combat and combat.get("damage"):
            tag = f"⚠{combat['damage']:g}伤"
        else:
            edible = knowledge.food(name)
            if edible and edible.get("hungervalue"):
                tag = f"食+{edible['hungervalue']:g}"
        parts.append(f"{name}{d}{tag}")
    return "、".join(parts)


class LLMBrain:
    """模型决策 + 规则保底。对 kernel 来说它和 Brain/Arbiter 接口一致。"""

    def __init__(self, persona, memory, fallback: Drive | None = None) -> None:
        self.p = persona
        self.m = memory
        # 兜底 = 当前最强的规则策略（drive）。AI 缺席/失败/超时都退回它，
        # 而不是退回上一代的 arbiter——"没有 AI 也要表现好"就落在这里：
        # 模型永远只是可选增益，不是必经路径。
        self.rules = fallback or Drive(persona, memory)
        # 保命判断独立于兜底策略：Arbiter 的 _urgent 只做"威胁/濒死"快判，
        # 不参与"平时干什么"。换成 Drive 兜底后，紧急层不退化。
        self.urgent = Arbiter(persona, memory)
        self.client = LLMClient.load()
        self.recent: list[str] = []
        self.last_error = ""
        self.fallbacks = 0
        self.warnings = 0

    # ------------------------------------------------------------------ 主入口
    def think(self, w: World) -> Plan:
        # 1) 保命永远由程序层拍板，模型不参与。
        #    这一层还兼着"紧急时不等模型"的作用：模型想 5 秒，这 5 秒里
        #    角色正站在黑暗里掉血。
        urgent = self.urgent._urgent(w)
        if urgent is not None:
            self._remember(f"[保命] {urgent}")
            return urgent

        # 2) 没有密钥就老老实实跑规则，不要假装在思考
        if not self.client.available:
            plan = self.rules.think(w)
            self.fallbacks += 1
            return plan

        # 3) 问模型
        try:
            payload = self.client.chat(self._messages(w), schema_for_model())
            name, args, say = self.client.extract_call(payload)
            built = build_call(name, args) if name else None

            if built is None:
                # 模型没有给出可用的工具调用。可能是想说话了，也可能是格式坏了。
                # 不猜它的意思，用规则顶上，把台词保留下来。
                self.warnings += 1
                plan = self.rules.think(w)
                return Plan(plan.skill, plan.args,
                            f"[模型未选工具，规则兜底] {plan.why}", say or plan.say)

            skill, skill_args = built
            why = f"模型选择 {name}"
            line = say or self.p.line("idle")
            plan = Plan(skill, skill_args, why, line)
            self._remember(f"{plan}")
            return plan

        except LLMError as e:
            self.last_error = str(e)
            self.fallbacks += 1
            plan = self.rules.think(w)
            return Plan(plan.skill, plan.args, f"[模型不可用，规则兜底] {plan.why}", plan.say)
        except Exception as e:  # noqa: BLE001 - 模型层的任何异常都不该让角色停住
            self.last_error = f"{type(e).__name__}: {e}"
            self.fallbacks += 1
            plan = self.rules.think(w)
            return Plan(plan.skill, plan.args, f"[模型异常，规则兜底] {plan.why}", plan.say)

    def note_result(self, skill: str, ok: bool) -> None:
        """把结果同时告诉规则层（它要维护失败计数）和历史。"""
        self.rules.note_result(skill, ok)

    def suggest(self, goal) -> None:
        """外部建议（弹幕）转给规则层，模型层暂时不处理。"""
        self.rules.suggest(goal)

    # ------------------------------------------------------------------ 上下文
    def _remember(self, text: str) -> None:
        self.recent.append(text)
        self.recent = self.recent[-6:]

    def _observe(self, w: World) -> str:
        lines = [
            f"[当前] 第 {w.day} 天 {w.phase}",
            f"血 {w.hp:.0%}  饿 {w.hunger:.0%}  理智 {w.sanity:.0%}",
            f"背包 {len(w.inventory)}/15：{_fmt_bag(w)}",
        ]
        if w.equipped:
            fuel = w.hand_fuel
            lines.append(f"手持：{w.equipped}" + (f"（剩余 {fuel:.0%}）" if fuel is not None else ""))
        else:
            lines.append("手持：空")
        if w.fire():
            lines.append("脚边有火。")
        # 把"现在能造什么"直接算出来喂给它。让模型自己比对背包和配方
        # 是纯浪费 token，而且它经常算错。
        # 优先用游戏实测的可造清单（mod 对每个配方调了 builder:CanBuild，
        # 科技 + 材料 + DLC 都判准了）；老 state.json 没有这字段时退回离线。
        can_make = w.buildable()
        if can_make:
            lines.append(f"现在能做：{'、'.join(can_make)}")
        elif not w.recipes:
            can_make = knowledge.craftable(w.counts or {})
            if can_make:
                lines.append(f"现在能做：{'、'.join(can_make)}")
        # 有害食物：吃下去掉血 / 掉大量理智的，提前点名，别等吃了才后悔。
        harmful = w.harmful_food()
        if harmful:
            lines.append(f"⚠ 背包里的有害食物（吃了掉血/掉理智）：{'、'.join(sorted(harmful))}")
        lines.append(f"附近：{_fmt_near(w)}")
        if self.recent:
            lines.append("[最近几轮]")
            lines.extend(f"- {r}" for r in self.recent[-4:])
        # 跨局教训：死过一次的情境必须提前说。不然每一世都要重新死一遍，
        # 记忆文件写得再全也只是给人类看的日记。
        try:
            tips = getattr(self.rules, "lessons", None)
            if tips is not None:
                advice = tips.advice(w)
                if advice:
                    lines.append("[历史教训]")
                    lines.extend(f"- {a2}" for a2 in advice)
        except Exception:  # noqa: BLE001 - 教训拿不到不能挡住决策
            pass
        return "\n".join(lines)

    def _messages(self, w: World) -> list[dict[str, Any]]:
        system = SYSTEM.format(
            persona=self.p.prompt_block(),
            catalog=catalog(),
            knowledge=_knowledge(),
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": self._observe(w)},
        ]

    # ------------------------------------------------------------------ 诊断
    @property
    def status(self) -> str:
        st = self.client.stats
        mode = f"{st['provider']}/{st['model']}" if self.client.available else "规则（无密钥）"
        extra = f" 回退{self.fallbacks} 兜底{self.warnings}" if self.fallbacks or self.warnings else ""
        return f"{mode} 调用{st['calls']} 均延迟{st['avg_latency']}s{extra}"
