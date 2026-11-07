"""稀有成品装备见就捡（用户 2026-11-07「地上的长矛你不捡？」）。

真机铁证：spear 等所有工具/武器/装备都不在 ITEM_VALUE → pickup_score
落到"未知物品 5.0"，而 _pickup_nearby 的 `score < 8.0` 直接 break →
长矛/护甲/法杖/回血药全被无视。它们不是材料，是有科技门槛/稀有材料
才能造的成品（长矛要 SCIENCE_ONE + 绳 + 燧石），前期地上捡到就是白得。

钉住：评分 > 门槛、已在 PROTECT、够数仍可顺路捡、背包紧仍捡、
普通材料/垃圾不受影响。
用法：python tools/test_rare_equip.py
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
import strategy as S  # noqa: E402

results: list[tuple[str, bool, str]] = []

def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))

THRESHOLD = 8.0   # _pickup_nearby 的硬门槛

# 1) 长矛是用户点名的那个
spear = S.pickup_score("spear", {}, 10, 0.7, 0.0)
check("spear 评分 > 8.0 门槛", spear > THRESHOLD, f"score={spear}")
check("spear 已进 ITEM_VALUE", S.item_info("spear") is not None)
check("spear 进 PROTECT（捡了不会被丢）", not S.is_junk("spear", {"spear": 1}))

# 2) 一整档都被覆盖（武器/护甲/法杖/护符/工具/回血）
EQUIPS = ("spear_wathgrithr", "hambat", "nightsword", "batbat",
          "tentaclespike", "boomerang", "armorgrass", "armorwood",
          "armormarble", "cane", "telestaff", "blueamulet",
          "birdtrap", "bugnet", "fishingrod", "sewing_kit",
          "umbrella", "healingsalve", "bandage")
for n in EQUIPS:
    sc = S.pickup_score(n, {}, 10, 0.7, 0.0)
    check(f"{n} 见就捡", sc > THRESHOLD and not S.is_junk(n, {n: 1}),
          f"score={sc}")

# 3) 边界语义
check("已有 1 把 spear 仍可顺路捡（非硬上限）",
      S.pickup_score("spear", {"spear": 1}, 10, 0.7, 0.0) > THRESHOLD)
check("背包只剩 1 格仍捡（tier5 不受 free<=2 重罚）",
      S.pickup_score("spear", {}, 1, 0.7, 0.0) > THRESHOLD)
check("普通材料 cutgrass 分数未变", S.pickup_score("cutgrass", {}, 10, 0.7, 0.0) > THRESHOLD)
check("垃圾 poop 仍为 -1", S.pickup_score("poop", {}, 10, 0.7, 0.0) < 0)
check("恶之花仍为 -1", S.pickup_score("petals_evil", {}, 10, 0.7, 0.0) < 0)

# 4) mod 侧：spear 有 inventoryitem → 会被上报 pickup cap（链路闭合）
lua = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
check("mod 对 inventoryitem 上报 pickup cap",
      'canbepickedup ~= false' in lua and 'table.insert(caps, "pickup")' in lua)

bad = sum(1 for _, ok, _ in results if not ok)
print(f"\n  {len(results)-bad}/{len(results)} 通过")
sys.exit(1 if bad else 0)

if __name__ == "__main__":
    sys.exit(main())
