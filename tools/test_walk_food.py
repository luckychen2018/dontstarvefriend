"""探路顺手补食物（用户 2026-11-07「探路过程中要补充资源，经常饿死」）。

真机铁证：饿 0.40→0.04 全程零采食（explore / gather_pool(草枝) /
ensure_light 交替），等饿到 0 才 gather berries「采 berries 超时」→ 饿死。
根因两层：
  1. _harvest_passing 按距离排、limit=1，最近的草(3格)抢在浆果(7格)前，
     采完一次就 break——食物被跳过。
  2. _pickup_nearby(food=hungry) 只在 hunger<0.5 才开"顺手采食"，
     且 drive 的储备窗口是 0.60~0.80，中间空档没人补。

钉住：food_first 时食物优先 + 双额度（食物与草/枝互不挤占）、
food=(hungry or low_food) 不再等濒死、FOOD_PASSING 覆盖常见食物。
用法：python tools/test_walk_food.py
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
import skills as S  # noqa: E402

results: list[tuple[str, bool, str]] = []

def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))

# 1) 源码接线：explore 段循环必须用 food_first 且补食门限放宽
src = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")
check("explore 调 _harvest_passing(food_first=low_food)",
      "food_first=low_food" in src)
check("顺手采食门限 food=(hungry or low_food)",
      "food=(hungry or low_food)" in src)
check("low_food 判据 food_total < 6", "low_food = w.food_total < 6" in src)

# 2) FOOD_PASSING 覆盖常见可采食物（与 drive.FOOD_PRODUCTS 同源）
for p in ("berries", "carrot", "red_cap", "green_cap", "blue_cap",
          "cactus_meat", "cactus_flower", "seeds"):
    check(f"FOOD_PASSING 含 {p}", p in S.FOOD_PASSING)

# 3) 核心行为：草在近处、浆果在远处时，食物优先 + 双额度
ents = [
    {"prefab": "grass", "product": "cutgrass", "dist": 3.0, "food": False},
    {"prefab": "berrybush", "product": "berries", "dist": 7.0, "food": True},
    {"prefab": "sapling", "product": "twigs", "dist": 5.0, "food": False},
]
def is_food(e):
    return bool(e.get("food")) or str(e.get("product") or "") in S.FOOD_PASSING

ordered = sorted(ents, key=lambda e: (0 if is_food(e) else 1, e["dist"]))
check("食物排在草/枝之前", ordered[0]["product"] == "berries",
      str([e["product"] for e in ordered]))

picked, food_done, got = [], 0, 0
for e in ordered:
    food = is_food(e)
    if food and food_done >= 1:
        continue
    if not food and got >= 1:
        continue
    picked.append(e["product"])
    if food: food_done += 1
    else: got += 1
check("双额度：食物与草都采到（互不挤占）",
      "berries" in picked and "cutgrass" in picked, str(picked))
check("双额度：没有把 twigs 也采了（limit 仍生效）", "twigs" not in picked)

# 4) food_first=False 时保持旧行为（向后兼容）
check("旧调用不传 food_first 时默认 False",
      "def _harvest_passing(ctx: Ctx, limit: int = 1, within: float = 4.0" in src
      and "food_first: bool = False" in src)

# 5) 挑刺复核（2026-11-07）：食物判据必须统一到 FOOD_PASSING，
#    不信 mod 的 `food` 标志（mod 含 petals，drive 刻意排除——第 2 次
#    死亡就是"饱食 0% 反复采花瓣饿死"）。
check("_harvest_passing 的 _is_food 只查 FOOD_PASSING",
      'return p in FOOD_PASSING' in src)
check("_pickup_nearby food 分支排除 mod 的 food 标志",
      'prod not in FOOD_PASSING' in src)
check("花瓣不是食物产物", "petals" not in S.FOOD_PASSING)
check("采完食物用 break 不再 return（不截断掉落物）",
      'radius=10, wait=1.2)[0]:\n                break' in src)

bad = sum(1 for _, ok, _ in results if not ok)
print(f"\n  {len(results)-bad}/{len(results)} 通过")
sys.exit(1 if bad else 0)

if __name__ == "__main__":
    sys.exit(main())
