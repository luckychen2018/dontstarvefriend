"""生存推进链回归：花不要捡太多 / 打蜘蛛取肉 / 锅做肉丸。

用户 2026-11-06 17:31 三条指令。真值来源：
  - preparedfoods.lua:148 肉丸 test = tags.meat and not tags.inedible
  - prefabs/spider.lua:158-160 蜘蛛掉落 monstermeat/silk/spidergland
  - cookpot.lua:240 锅是 stewer（不是 cooker）
  - base.json recipes

用法：python tools/test_progression.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import strategy as S  # noqa: E402
import world as W  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    print("=" * 66)
    print("  生存推进链回归（花瓣上限 / 蜘蛛肉 / 肉丸）")
    print("=" * 66)

    print("\n[1] 花不要捡太多")
    check("花瓣 target=12（造花环的量）", S.stock_target("petals") == 12)
    check("花瓣 cap=12（硬上限）",
          int((S.item_info("petals") or {}).get("cap", 0)) == 12)
    check("已有 12 片 → 不再捡", S.pickup_score("petals", {"petals": 12}, 5) < 0)
    check("11 片仍可捡（补到 12 就停）",
          S.pickup_score("petals", {"petals": 11}, 5) > 0)
    check("恶之花不捡", S.pickup_score("petals_evil", {"petals_evil": 1}, 5) < 0)
    check("有花环后花瓣算可丢", S.is_junk("petals", {"petals": 3}, True))

    print("\n[2] 打蜘蛛取肉（怪物肉是肉丸原料，不是垃圾）")
    check("monstermeat 在知识库（真名无下划线）",
          S.item_info("monstermeat") is not None)
    check("monstermeat tier>=4（值得捡）",
          int(S.item_info("monstermeat")["tier"]) >= 4)
    check("spidergland 用引擎真名", S.item_info("spidergland") is not None)
    check("错的 monster_meat 已删", S.item_info("monster_meat") is None)
    check("needs_cookpot 认怪物肉", S.needs_cookpot({"monstermeat": 2}))
    check("needs_cookpot 不认普通肉", not S.needs_cookpot({"meat": 2}))

    print("\n[3] 怪物肉绝不能被当饭吃")
    w = W.World({"player": {"inventory": ["monstermeat", "berries", "meat"],
                            "counts": {"monstermeat": 2, "berries": 3, "meat": 1}}})
    check("bag_food 排除 monstermeat", "monstermeat" not in w.bag_food(),
          f"bag_food={w.bag_food()}")
    check("food_total 排除 monstermeat", w.food_total == 4,
          f"food_total={w.food_total}")
    check("is_harmful_food 认怪物肉", S.is_harmful_food("monstermeat"))

    print("\n[4] 肉丸投料（preparedfoods.lua:148）")
    ing = S.meatball_ingredients({"monstermeat": 2, "berries": 3})
    check("怪物肉+浆果能凑出肉丸", ing is not None and len(ing) >= 1,
          f"投料={ing}")
    check("投料里没有 inedible",
          ing is not None and not any(x in S.INEDIBLE for x in ing))
    check("没肉凑不出肉丸", S.meatball_ingredients({"berries": 3}) is None)
    check("优先用怪物肉", ing is not None and "monstermeat" in ing)
    check("最多 4 格", ing is not None and len(ing) <= S.COOKPOT_SLOTS)
    check("肉丸在知识库且是食物", S.item_info("meatballs") is not None)

    print("\n[5] 配方真值（base.json）")
    import json
    r = json.load(open(ROOT / "knowledge" / "game" / "base.json",
                       encoding="utf-8"))["recipes"]
    get = lambda n: next((x for x in r if x.get("name") == n), None)
    check("cookpot 需 SCIENCE_ONE",
          (get("cookpot") or {}).get("tech") == "SCIENCE_ONE")
    check("spear 需 SCIENCE_ONE",
          (get("spear") or {}).get("tech") == "SCIENCE_ONE")
    check("researchlab 是 NONE（一本随时能造）",
          (get("researchlab") or {}).get("tech") == "NONE")
    check("肉丸不是 craft 配方（是锅产物）", get("meatballs") is None)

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
