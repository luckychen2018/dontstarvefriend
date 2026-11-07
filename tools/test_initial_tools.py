"""初始工具集回归（用户 2026-11-07 13:58 定调）。

「发现你不捡浆果？不捡萝卜。前期捡花做花环，有了花环了就不捡花了。
  然后先做 1 个砍石头的镐子，1 个砍木头的斧子。-- 初始工具集」

钉三条：
  1. 浆果/萝卜是食物，pickup_score 高（不该被当垃圾筛掉）；
  2. 花瓣有花环后评分 < 0（不捡）；
  3. 初始工具集：pickaxe/axe 各有一个"开局就造"的 craft Option。

用法：python tools/test_initial_tools.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import strategy as S  # noqa: E402
import drive as D  # noqa: E402
import inspect

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    print("=" * 66)
    print("  初始工具集回归")
    print("=" * 66)

    print("\n[1] 浆果 / 萝卜是食物，评分高")
    for n in ("berries", "carrot"):
        sc = S.pickup_score(n, {}, 10)
        check(f"{n} 空背包评分 > 30", sc > 30, f"score={sc:.0f}")
        info = S.item_info(n) or {}
        check(f"{n} 标记 food", bool(info.get("food")), f"food={info.get('food')}")

    print("\n[2] 花瓣：有花环就不捡")
    sc_nohat = S.pickup_score("petals", {}, 10)
    check("没花环时花瓣要捡", sc_nohat > 0, f"score={sc_nohat:.0f}")
    sc_hat = S.pickup_score("petals", {"flowerhat": 1}, 10)
    check("有花环(背包)后花瓣不捡", sc_hat < 0, f"score={sc_hat:.0f}")
    sc_eq = S.pickup_score("petals", {"_equipped_flowerhat": 1}, 10)
    check("戴着花环后花瓣不捡", sc_eq < 0, f"score={sc_eq:.0f}")

    print("\n[3] 初始工具集：pickaxe / axe 各一条 craft Option")
    src = inspect.getsource(D.Drive)
    check("有 pickaxe 初始 craft", '"pickaxe"' in src and "初始工具" in src)
    check("有 axe 初始 craft", '"axe"' in src and "初始工具" in src)
    check("pickaxe 配方条件 twigs>=2 flint>=2",
          "twigs\") >= 2" in src and "flint\") >= 2" in src)
    check("axe 配方条件 twigs>=1 flint>=1",
          "twigs\") >= 1" in src and "flint\") >= 1" in src)

    print("\n[4] 配方核对（引擎 base.json）")
    import json
    d = json.load(open(ROOT / "knowledge" / "game" / "base.json",
                       encoding="utf-8"))
    recipes = {r["name"]: r for r in d["recipes"]}
    check("axe = 枝1+燧1", recipes["axe"]["ingredients"] == {"twigs": 1, "flint": 1},
          str(recipes["axe"]["ingredients"]))
    check("pickaxe = 枝2+燧2",
          recipes["pickaxe"]["ingredients"] == {"twigs": 2, "flint": 2},
          str(recipes["pickaxe"]["ingredients"]))
    check("flowerhat = 花瓣12",
          recipes["flowerhat"]["ingredients"] == {"petals": 12},
          str(recipes["flowerhat"]["ingredients"]))
    check("三个都是 NONE 科技（开局就能造）",
          all(recipes[n].get("tech") == "NONE"
              for n in ("axe", "pickaxe", "flowerhat")))

    passed = sum(1 for _, o, _ in results if o)
    ok_all = passed == len(results)
    print("\n" + "=" * 66)
    for name, o, detail in results:
        if not o:
            print(f"  FAIL {name}  {detail}")
    print(f"  {passed}/{len(results)} 条通过 → {'全部通过' if ok_all else '有失败'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
