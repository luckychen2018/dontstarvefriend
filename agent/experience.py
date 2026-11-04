"""经验规则表：自强化 L0 的产物，数据驱动、可回滚。

无 AI 的自强化闭环（这是二元性的地基）：

    真机跑 → interactions.jsonl 记下每次"试了什么、成没成"
        → tools/refine.py 归纳出"反复失败/从未成功"的组合
        → knowledge/experience.json（纯数据）
        → drive 加载，把这些组合降权或跳过
        → 表现变好，且下一轮又从更干净的数据里继续学

关键区别：
  - 硬编码规则（skills._torch_conflict 之类）是"人从一次事故里总结的铁律"，
    写在代码里，改它要改代码。
  - 这里的经验规则是"程序从台账里自己归纳的"，写在一个 JSON 里，
    改它 = 改数据，回滚 = 删文件，都不需要碰代码，也不需要 AI。

AI（L1）可以读同一份台账做更强的语义归纳——发现"这地图没有 cutgrass
只有 reeds"这类非显然模式——但它产出的也是同一张表，只是更聪明；
AI 缺席时 L0 照常工作。这就是"没有 AI 也表现好，有 AI 做得更好"。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "knowledge" / "experience.json"


def load() -> dict:
    if not PATH.exists():
        return {}
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 经验表坏了不影响决策
        return {}


def demote_cost(exp: dict, action: str, target: str) -> float:
    """该 (action,target) 组合的额外代价；没记录则 0。

    由 refine 归纳：最近若干次里失败率越高，代价越高——失败率 0.6 就加
    0.6 的代价，让打分自然倾向别的选项，而不是靠一条 if 硬拦。
    """
    rec = (exp.get("demote") or {}).get(_key(action, target))
    return float(rec.get("cost", 0.0)) if isinstance(rec, dict) else 0.0


def skip_never(exp: dict, action: str, target: str) -> bool:
    """从未成功、且失败到阈值的组合 → 直接跳过（不是降权，是别试了）。

    典型场景：researchlab 缺料造不出来，却被反复选中。降权只是"少试几次"，
    跳过才是"这个当前条件根本不可能成，别再浪费一轮"。
    """
    rec = (exp.get("demote") or {}).get(_key(action, target))
    return bool(isinstance(rec, dict) and rec.get("skip"))


def insights(exp: dict) -> list[dict]:
    """死亡归因摘要，供 AI(L1) 读，不直接改行为。"""
    return list((exp or {}).get("insights") or [])


def _key(action: str, target: str) -> str:
    return f"{action}:{target}" if target else str(action)
