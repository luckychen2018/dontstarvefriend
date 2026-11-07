"""伙伴保护回归：Chester 等 companion 一律不打（用户 2026-11-07）。

真机铁证：hunt() 反复「没猎到（猎物跑了/没打中）」——Python 的
nearest_huntable() 看到了猎物，但 mod 的 hunt=1「非 hostile 就打」
把最近的 Chester（2.13 格、450血、不掉肉）当猎物砍。

本测试钉住三层防护都不可被改回去：
  1. probe/modmain.lua 的 attack 分支含 companion/chester 标签排除；
  2. strategy.is_companion() 覆盖引擎里全部 companion 类实体；
  3. world.huntables() 调用 is_companion() 排除。
用法：python tools/test_companion.py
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

lua = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
# 定位 attack 分支里的过滤体
i = lua.find('elseif cmd == "attack" then')
assert i >= 0, "找不到 attack 分支"
body = lua[i:i + 1400]
check("mod attack 分支排除 companion 标签", 'HasTag("companion")' in body)
check("mod attack 分支排除 chester 标签", 'HasTag("chester")' in body)
# 排除判据必须在 nearest() 之前（也就是在 health/combat 检查之前）
p_comp = body.find('HasTag("companion")')
p_hlth = body.find('e.components.health')
check("伙伴排除在最前（早于血量/战斗判定）", 0 <= p_comp < p_hlth,
      f"companion@{p_comp} health@{p_hlth}")
# mod 上报 tags（唯一真源）
check("mod 随实体上报 companion 标签",
      'table.insert(tags, "companion")' in lua)
check("mod 随实体上报 chester 标签",
      'table.insert(tags, "chester")' in lua)

COMPANIONS = ("chester", "ro_bin", "packim", "glommer",
              "abigail", "beefalo", "smallbird", "doydoy")
for n in COMPANIONS:
    check(f"旧mod降级 is_companion({n})", S.is_companion(n))
for n in ("crow", "robin", "rabbit", "spider", "hound"):
    check(f"非伙伴 {n} 不被误保护", not S.is_companion(n))
# ★ 唯一真源：新 mod 上报 tags 后，标签优先、名单不再覆盖
check("新mod tags=[companion] → 伙伴", S.is_companion("chester", ["companion"]))
check("新mod tags=[chester] → 伙伴", S.is_companion("anything", ["chester"]))
check("新mod 未知名字带标签 → 伙伴（不用维护名单）",
      S.is_companion("brand_new_pet", ["companion"]))
check("新mod tags=[] → 明确非伙伴（名单不覆盖）",
      not S.is_companion("chester", []))
check("新mod tags=[] 普通猎物 → 非伙伴",
      not S.is_companion("crow", []))

world_src = (ROOT / "agent" / "world.py").read_text(encoding="utf-8")
j = world_src.find("def huntables(")
check("world.huntables 调用 is_companion",
      "is_companion" in world_src[j:j + 1400])

bad = sum(1 for _, ok, _ in results if not ok)
print(f"\n  {len(results)-bad}/{len(results)} 通过")
sys.exit(1 if bad else 0)

if __name__ == "__main__":
    sys.exit(main())
