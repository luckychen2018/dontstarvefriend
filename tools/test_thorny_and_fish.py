"""带刺灌木不采 + 鱼/怪物肉能捡能吃的回归。

用户 2026-11-07 15:05~15:06 真机：沼泽里饿肚子反复采 marsh_bush（带刺，
MARSHBUSH_DAMAGE=3.0）一路掉血，twigs 早够了还在采；地上鱼、怪物肉没人
捡，cook_and_eat 一直「背包里没有不掉血的吃的」饿死循环。

三条策略（来自用户的现场指令）：
 1. 尖刺灌木采了扣血，一般都不采（marsh_bush tags=thorny）。
 2. 地上有怪物肉、鱼可以冲过去捡（之前 fish 不在知识库，评分只有 5.0）。
 3. 落单 merm 可以靠着他走位打一下（fight 分支已支持一对一+血够+有武器）。

本测试钉住前两条的代码事实（第 3 条 fight 分支在 test_combat_explore_gate
已覆盖）。

用法：python tools/test_thorny_and_fish.py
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


def _world(entities, hp=1.0):
    return W.World({
        "player": {"x": 0, "z": 0, "health": hp, "hunger": 0.3,
                   "sanity": 0.5, "counts": {}, "equipped": "none"},
        "entities": entities,
        "ground": {},
    })


# ---- 1. 带刺灌木血低时不采、血够时允许 ----
def test_thorny_default_off():
    w_low = _world([
        {"prefab": "marsh_bush", "x": 5, "z": 0, "dist": 5.0, "caps": ["pick"], "ready": True, "product": "twigs"},
        {"prefab": "sapling", "x": -5, "z": 0, "dist": 5.0, "caps": ["pick"], "ready": True, "product": "twigs"},
    ], hp=0.40)  # 饿肚子/血低场景（用户真机就是这种）
    ps = w_low.pickables("twigs")
    prefabs = {e.get("prefab") for e in ps}
    check("血低时带刺灌木不在 pickables", "marsh_bush" not in prefabs, f"prefabs={prefabs}")
    check("普通树苗仍在 pickables", "sapling" in prefabs, f"prefabs={prefabs}")
    # 血满时允许（hp>=0.60 才敢冒 3 点风险）
    w_full = _world([
        {"prefab": "marsh_bush", "x": 5, "z": 0, "dist": 5.0, "caps": ["pick"], "ready": True, "product": "twigs"},
    ], hp=1.0)
    ps_full = w_full.pickables("twigs")
    check("血满时允许采带刺", any(e.get("prefab") == "marsh_bush" for e in ps_full))
    # 放行开关：allow_thorns=True 强制含
    ps2 = w_low.pickables("twigs", allow_thorns=True)
    check("allow_thorns=True 强制含 marsh_bush", any(e.get("prefab") == "marsh_bush" for e in ps2))


# ---- 2. 带刺扣血事实 + 血量门槛 ----
def test_thorny_damage_and_hp_gate():
    check("marsh_bush 扣 3 血", S.pick_damage("marsh_bush") == 3.0)
    check("普通植物不扣血", S.pick_damage("sapling") == 0.0)
    check("血 90% 可采带刺", S.can_pick_safely("marsh_bush", 0.90))
    check("血 50% 不可采带刺", not S.can_pick_safely("marsh_bush", 0.50))
    check("血 59% 不可采带刺(门槛0.60)", not S.can_pick_safely("marsh_bush", 0.59))


# ---- 3. 鱼是安全食物、会被主动捡 ----
def test_fish_is_food():
    e = S.food_effect("fish")
    check("fish 在 FOODS 表", e is not None, str(e))
    check("fish 回血(health>=1)", e is not None and e.get("health", 0) >= 1)
    check("fish 是安全食物", S.is_safe_food("fish"))
    info = S.item_info("fish")
    check("fish 在 ITEM_VALUE 且是食物", info is not None and info.get("food") is True, str(info))
    score = S.pickup_score("fish", {}, 10, 0.7, 0.0)
    check("fish 饿时评分够高(>8)", score > 8.0, f"score={score}")
    # 鱼是掉落物（caps=pickup，非植物采集），走 _pickup_nearby/collect 链路；
    # 知识层认识它（FOODS + ITEM_VALUE）即会主动捡——验证 item_info 命中。
    info = S.item_info("fish")
    check("鱼能被知识层识别(主动捡的前提)",
          info is not None and info.get("food") is True and score > 8.0)


# ---- 4. 怪物肉仍被识别为可捡（之前就对了，这里锁住）----
def test_monstermeat_pickable():
    score = S.pickup_score("monstermeat", {}, 10, 0.7, 0.0)
    check("怪物肉饿时评分高(>8)", score > 8.0, f"score={score}")
    info = S.item_info("monstermeat")
    check("怪物肉是食物", info is not None and info.get("food") is True)


def main() -> int:
    print("=== 带刺灌木/鱼/怪物肉 行为回归 ===")
    test_thorny_default_off()
    test_thorny_damage_and_hp_gate()
    test_fish_is_food()
    test_monstermeat_pickable()
    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    failed = total - passed
    print(f"\n  通过 {passed}/{total}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
