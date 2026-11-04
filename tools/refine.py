"""自强化归纳器（L0，无 AI）：从交互台账归纳经验规则表。

用法：
    python tools/refine.py            # 读台账，写 knowledge/experience.json

它做的是"把反复失败的经验沉淀成约束"这一步——以前这一步是 AI 手动读日志
再改代码，现在做成确定性脚本：可复现、可回滚（删掉 experience.json 即可）、
不依赖任何模型。

归纳规则（全部是确定性的）：
  1. 对每个 (action, target)：取最近 N 条台账
     - 失败率 >= 0.6 且样本 >= 6  → demote（cost = 失败率）
     - 从未成功且失败 >= 8       → skip（当前条件根本不可能成，直接别试）
  2. insights：从 logs/deaths/*.json 统计死因，附一句给 AI(L1) 的提示。

只读台账、只写 experience.json，绝不碰策略代码、绝不作弊。
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import ledger  # noqa: E402


def _impossible(detail: str) -> bool:
    """失败是不是"条件不满足"（而非"目标不在这"）。

    只有前者才值得归纳成约束：反复"材料不足"说明这个动作当前不可能成，
    该跳过；反复"附近没有"只是该换地方，跳过就是饿死。
    """
    return any(k in detail for k in (
        "材料不足", "还缺", "未知配方", "拒绝执行", "不知道怎么弄",
        "没有获取手段", "缺少",
    ))


def _main() -> int:
    rows = ledger.load()
    if not rows:
        print("台账为空，不生成经验表。")
        return 0

    # ---- 1. 按 (action, target) 聚合最近 N 条 ----
    N = 10
    by_key: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        key = f"{r.get('action')}:{r.get('target')}" if r.get("target") else str(r.get("action"))
        by_key[key].append(r)
        # 只留最近 N 条，避免老数据把"已经修好"的动作继续压着
        if len(by_key[key]) > N:
            by_key[key].pop(0)

    demote: dict[str, dict] = {}
    for key, recs in by_key.items():
        tries = len(recs)
        if tries < 4:
            continue  # 样本太少，归纳不可信
        # 失败要分两种，只有"条件不满足"才值得归纳成约束：
        #   impossible   —— 材料不足 / 未知配方 / 不知道怎么弄：当前条件根本
        #                   成不了，反复试是浪费，才该降权/跳过。
        #   unavailable  —— 附近没有 / 超时 / 读不到状态：这是"目标不在这、
        #                   该换地方"，不是"这个动作永远不该做"。把 gather
        #                   归纳成"跳过"等于饿死也不去找浆果，是大错。
        imp = [r for r in recs if not r.get("ok") and _impossible(r.get("detail") or "")]
        imp_rate = len(imp) / tries
        if len(imp) < 4 or imp_rate < 0.6:
            continue
        action, target = key.split(":", 1) if ":" in key else (key, "")
        # 从未成功过（在这 N 条里）、且条件性失败足够多 → 直接跳过；
        # 否则降权，让打分自然倾向别的选项。
        skip = (sum(1 for r in recs if r.get("ok")) == 0) and len(imp) >= 8
        demote[key] = {
            "action": action,
            "target": target,
            "tries": tries,
            "fails": len(imp),
            "rate": round(imp_rate, 2),
            "cost": round(imp_rate, 2),
            "skip": skip,
        }

    # ---- 2. 死因统计 ----
    death_causes: dict[str, int] = defaultdict(int)
    deaths_dir = ROOT / "logs" / "deaths"
    if deaths_dir.exists():
        for p in deaths_dir.glob("*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                c = d.get("cause")
                if c:
                    death_causes[c] += 1
            except Exception:  # noqa: BLE001
                continue
    HINTS = {
        "darkness": "夜里没光。优先把火把/营火在黄昏前备好，别把树枝花在别处。",
        "starvation": "饿死。这地图常规食物稀少，考虑打鸟得肉、采风滚草、挖浆果。",
        "combat": "战斗死。跑不过 hound/rook，低血要提前缩回安全区，别被贴脸。",
    }
    insights = [
        {"cause": c, "count": n, "hint": HINTS.get(c, "")}
        for c, n in sorted(death_causes.items(), key=lambda kv: -kv[1])
    ]

    out = {
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "demote": demote,
        "insights": insights,
    }
    out_path = ROOT / "knowledge" / "experience.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"台账 {len(rows)} 条 → 归纳出 {len(demote)} 条经验约束")
    for key, rec in sorted(demote.items(), key=lambda kv: -kv[1]["rate"]):
        mark = "跳过" if rec["skip"] else f"降权+{rec['cost']}"
        print(f"  {mark:8s} {key:24s} 失败 {rec['fails']}/{rec['tries']}")
    if insights:
        print(f"死因 {len(insights)} 种：", "；".join(f"{i['cause']}×{i['count']}" for i in insights))
    print(f"已写 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
