"""知识库接线回归：确保"知识写进 md、决策层真的查了"。

用户 2026-11-05 连续抓到两个同类 bug：
  1. 白天去采绿蘑菇（知识库写了"绿=黄昏"，gather 从没查）
  2. 追兔子（知识库写了"绝不追"，world.huntables 硬编码照样列着 rabbit）

根子是同一条：**策略知识层有一堆公开函数，决策层一个都不调**（审计时
`food_effect/is_harmful_food/cook_to/stock_target/craft_from` 全是 0 调用）。
这个测试把每条知识钉在它的调用点上，防止以后再退化成"纸面知识"。

用法：python tools/test_knowledge_wiring.py
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import strategy as S  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def _calls_in(fname: str, fn: str) -> int:
    """统计 agent/<fname> 里 strategy.<fn>() 的调用次数（静态 AST）。"""
    src = (ROOT / "agent" / fname).read_text(encoding="utf-8")
    tree = ast.parse(src)
    n = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr == fn
                and isinstance(f.value, ast.Name) and f.value.id == "strategy"):
            n += 1
    return n


def main() -> int:
    print("=" * 66)
    print("  知识库接线回归（strategic knowledge → decision layer）")
    print("=" * 66)

    print("\n[1] 知识层本身的行为正确")
    check("绿蘑菇只在黄昏可采", S.can_harvest_now("green_cap", "dusk")
          and not S.can_harvest_now("green_cap", "day")
          and not S.can_harvest_now("green_cap", "night"))
    check("蓝蘑菇只在夜晚可采", S.can_harvest_now("blue_cap", "night")
          and not S.can_harvest_now("blue_cap", "day"))
    check("红蘑菇只在白天可采", S.can_harvest_now("red_cap", "day")
          and not S.can_harvest_now("red_cap", "dusk"))
    check("普通资源不受时段限制", S.can_harvest_now("cutgrass", "night")
          and S.harvest_phase("cutgrass") is None)
    check("兔子不在可猎名单", not S.is_huntable("rabbit"))
    check("蝴蝶/鸟在可猎名单", S.is_huntable("butterfly") and S.is_huntable("robin"))
    check("兔子用草陷阱抓", S.trap_for("rabbit") == "trap"
          and S.trap_for("hound") is None)
    check("熟食映射：绿蘑菇→green_cap_cooked",
          S.cook_to("green_cap") == "green_cap_cooked")
    check("非食材没有熟食映射（seeds 不该去烤）", S.cook_to("seeds") is None)
    check("有害食物：怪物肉/红蘑菇",
          S.is_harmful_food("monstermeat") and S.is_harmful_food("red_cap"))
    check("回血食物 blue_cap 不算有害",
          not S.is_harmful_food("blue_cap") and S.is_safe_food("blue_cap"))
    # 需求三档（2026-11-06）：goldnugget 的 target 已按"最好档"改为 20，
    # 建家档 home=2。断言只验证"值来自 ITEM_VALUE 且合理"，不锁死数字。
    _g = S.item_info("goldnugget") or {}
    check("库存目标来自知识库", int(_g.get("target", 0)) > 0
          and int(_g.get("home", 0)) == 2
          and S.stock_target("cutgrass") == 40
          and S.stock_target("not_exist") == 0)
    check("材料用途来自知识库", S.craft_from("petals") == "flowerhat"
          and S.craft_from("twigs") == "trap")
    check("生存时序：火把 75s 撑不过 60s 夜？其实够",
          S.torch_outlasts_night() is True)
    check("生存时序：黄昏该收尾", S.should_head_home("dusk")
          and not S.should_head_home("day"))
    check("生存时序：白天300/黄昏120/夜60",
          S.phase_seconds("day") == 300 and S.phase_seconds("dusk") == 120
          and S.phase_seconds("night") == 60)

    print("\n[2] 决策层真的调用了这些接口（防孤儿函数）")
    # 每条至少在一个决策文件里被静态调用；0 调用 = 知识又是纸面知识
    wiring = [
        ("can_harvest_now", ("world.py", "skills.py", "drive.py")),
        ("is_huntable", ("world.py",)),
        ("trap_for", ("drive.py",)),
        ("cook_to", ("drive.py", "skills.py")),
        ("is_harmful_food", ("world.py",)),
        ("stock_target", ("drive.py", "skills.py")),
        ("craft_from", ("drive.py",)),
        ("should_head_home", ("drive.py",)),
        ("torch_outlasts_night", ("drive.py",)),
        ("phase_seconds", ("drive.py", "skills.py")),
    ]
    for fn, files in wiring:
        total = sum(_calls_in(f, fn) for f in files)
        check(f"strategy.{fn}() 被决策层调用", total >= 1,
              f"{total} 处调用（{', '.join(files)}）")

    print("\n[3] 决策层不再硬编码这些清单")
    drive_src = (ROOT / "agent" / "drive.py").read_text(encoding="utf-8")
    world_src = (ROOT / "agent" / "world.py").read_text(encoding="utf-8")
    skills_src = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")
    check("drive 不再硬编码生食清单",
          '"berries", "carrot", "meat", "morsel", "seeds"' not in drive_src)
    check("world.huntables 不再自带 HARMLESS 白名单",
          "HARMLESS = {" not in world_src)
    check("skills 的 cook/cook_and_eat 不再用 'cooked' not in 猜生食",
          'if "cooked" not in x' not in skills_src)
    check("gather 有蘑菇时段早退闸",
          "还没冒出地面" in skills_src and "can_harvest_now" in skills_src)

    ok = all(r[1] for r in results)
    print("\n" + "=" * 66)
    passed = sum(1 for _, o, _ in results if o)
    for name, o, detail in results:
        if not o:
            print(f"  FAIL {name}  {detail}")
    print(f"  {passed}/{len(results)} 条通过 → {'全部通过' if ok else '有失败'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
