"""交互台账：记下每一次"我试了什么、结果如何"。

为什么需要它：
  现在的技能日志是**会话内**的，重启就没了；而"这个配方能不能造""这个动作
  在这里行不行"是**跨局**的知识。没有台账，同一个失败可以重犯一百次，
  看起来就像"不记得自己试过"——因为确实不记得。

  一行一条，只追加：

    {"ts":..., "action":"craft", "target":"axe", "ok":true, "detail":"...",
     "day":3, "phase":"day", "hunger":0.72}

  读取时按 (action, target) 聚合：试了几次、成几次、最近一次为什么失败。

设计取舍：
  - **不做复杂索引**，文件小（几千行）时直接全量读，毫秒级。
  - **不覆盖历史**：失败的记录比成功的更有价值——成功只说明"可行"，
    失败才告诉你边界在哪。
  - 写入失败绝不抛异常：观测链路不能影响决策。
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "knowledge" / "interactions.jsonl"


def note(action: str, target: str, ok: bool, detail: str = "",
         day: int = 0, phase: str = "", hunger: float = 0.0, hp: float = 1.0) -> None:
    rec = {
        "ts": round(time.time(), 1),
        "action": str(action),
        "target": str(target or ""),
        "ok": bool(ok),
        "detail": str(detail)[:160],
        "day": int(day),
        "phase": str(phase),
        "hunger": round(float(hunger), 3),
        "hp": round(float(hp), 3),
    }
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def load() -> list[dict]:
    if not PATH.exists():
        return []
    out = []
    try:
        for line in PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:  # noqa: BLE001
        return []
    return out


def aggregate() -> dict[tuple[str, str], dict]:
    """按 (动作, 目标) 聚合。返回的可直接拿来做决策。"""
    agg: dict[tuple[str, str], dict] = {}
    for r in load():
        key = (r.get("action", "?"), r.get("target", ""))
        a = agg.setdefault(key, {"tries": 0, "oks": 0, "last": None, "last_ok": None})
        a["tries"] += 1
        if r.get("ok"):
            a["oks"] += 1
        a["last"] = r.get("detail", "")
        a["last_ok"] = bool(r.get("ok"))
    return agg


def tries(action: str, target: str) -> int:
    a = aggregate().get((action, target))
    return int(a["tries"]) if a else 0


def failed_before(action: str, target: str, limit: int = 3) -> str | None:
    """这个组合之前是不是反复失败？返回最近一次的失败原因。"""
    a = aggregate().get((action, target))
    if not a or a["tries"] < limit:
        return None
    if a["last_ok"]:
        return None
    if a["oks"] == 0 or a["tries"] - a["oks"] >= limit:
        return str(a["last"] or "失败")
    return None


def untried(candidates: list[str], action: str = "craft") -> list[str]:
    """在候选集里挑出从没试过的。用来驱动"好奇心"：先试没试过的。"""
    agg = aggregate()
    return [c for c in candidates if (action, c) not in agg]


def summary(top: int = 12) -> str:
    agg = aggregate()
    if not agg:
        return "台账还是空的。"
    rows = sorted(agg.items(), key=lambda kv: -kv[1]["tries"])
    lines = [f"{'动作':<10}{'目标':<18}{'次数':>4}{'成功':>4}  最近一次"]
    for (action, target), a in rows[:top]:
        mark = "✓" if a["last_ok"] else "✗"
        lines.append(f"{action:<10}{target[:18]:<18}{a['tries']:>4}{a['oks']:>4}  {mark} {a['last'][:34]}")
    return "\n".join(lines)
