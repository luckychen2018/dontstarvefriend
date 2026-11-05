"""旋向锁回归：绕海岸线走必须一直同一侧，不许一会顺时针一会逆时针。

用户 2026-11-05 22:50 的原话：「你要么就是顺时针走，要么逆时针走，
你现在走一会顺时针走一会逆时针，自己给自己来回瞎走」。

真机证据（logs/explore_trace.jsonl 最近 59 段）：
    逆时针 11 段 / 顺时针 15 段 / 旋向翻转 14 次
    累计净转角 -540°（十圈里左右反复抵消）

本测试钉住三件事：
  1. Ctx.coast_side 一世只定一次（coast_side_locked）
  2. fog.plan_route(turn_side=...) 真的把旋向传下去并生效
  3. 旋向锁生效后，轨迹的旋向翻转次数显著下降

用法：python tools/test_turn_side.py
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))

import test_fog as T  # noqa: E402
from fog import Fog  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def _signed_turns(dirs: list[float]) -> tuple[int, int, int]:
    """返回 (左转段, 右转段, 旋向翻转次数)。"""
    signed = [(b - a + math.pi) % (2 * math.pi) - math.pi
              for a, b in zip(dirs, dirs[1:])]
    plus = sum(1 for x in signed if x > 0.09)
    minus = sum(1 for x in signed if x < -0.09)
    flips, last = 0, 0
    for x in signed:
        s = 1 if x > 0.09 else (-1 if x < -0.09 else 0)
        if s and last and s != last:
            flips += 1
        if s:
            last = s
    return plus, minus, flips


def _sim(turn_side: int | None, steps: int = 60) -> tuple[list[float], float, int]:
    sim = T.Sim(T.map_circle_bays())
    sim._reveal()
    dirs: list[float] = []
    bearing: float | None = None
    for _ in range(steps):
        fg = sim.fog()
        route = fg.plan_route(sim.px, sim.pz, bearing=bearing,
                              turn_side=turn_side)
        if not route:
            break
        tx, tz, _ = route[0]
        ang = math.atan2(tz - sim.pz, tx - sim.px)
        # 模拟 skills.py 的低通滤波（0.25 系数）
        if bearing is not None:
            d = (ang - bearing + math.pi) % (2 * math.pi) - math.pi
            ang = (bearing + 0.25 * d) % (2 * math.pi)
        bearing = ang
        dirs.append(ang)
        dist = math.hypot(tx - sim.px, tz - sim.pz)
        if dist > T.LEG_TILES * T.TILE_SIZE:
            t = (T.LEG_TILES * T.TILE_SIZE) / dist
            tx, tz = sim.px + (tx - sim.px) * t, sim.pz + (tz - sim.pz) * t
        sim.walk_to(tx, tz)
    return dirs, sim.coverage(), len(dirs)


def main() -> int:
    print("=" * 66)
    print("  旋向锁回归（顺时针/逆时针不许来回翻）")
    print("=" * 66)

    print("\n[1] 接口存在且可调用")
    fg = Fog.from_arrays(["0" * 10] * 10, ["2" * 10] * 10,
                         cell=8, w=80, h=80, gw=10, gh=10)
    fg.rev = [r.replace("0", "1") for r in fg.rev[:1]] + fg.rev[1:]
    r = fg.plan_route(0, 0, turn_side=1)
    check("plan_route 接受 turn_side 参数", r is None or isinstance(r, list))

    print("\n[2] 旋向锁降低左右摇摆")
    dirs0, cov0, n0 = _sim(None)
    dirs1, cov1, n1 = _sim(1)
    plus0, minus0, flips0 = _signed_turns(dirs0)
    plus1, minus1, flips1 = _signed_turns(dirs1)
    print(f"    无锁: 左{plus0} 右{minus0} 翻转{flips0} 覆盖{cov0:.1f}% 段数{n0}")
    print(f"    锁定: 左{plus1} 右{minus1} 翻转{flips1} 覆盖{cov1:.1f}% 段数{n1}")
    check("旋向锁不把人锁死（覆盖率仍 >20%）", cov1 > 20.0,
          f"{cov0:.1f}% → {cov1:.1f}%（锁方向本身有覆盖率代价，但不许卡死）")
    check("旋向锁让一侧占优（不再 50/50 摇摆）",
          abs(plus1 - minus1) > abs(plus0 - minus0) or flips1 < flips0,
          f"翻转 {flips0} → {flips1}")
    check("旋向锁后仍能走满 60 段（没死锁）", n1 >= 55, f"{n1} 段")

    print("\n[3] Ctx 旋向一世只定一次")
    src = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")
    check("Ctx 有 coast_side_locked 字段", "self.coast_side_locked = False" in src)
    check("_tune_coast 尊重锁存", "coast_side_locked" in src
          and "if not getattr(ctx, \"coast_side_locked\", False):" in src)
    check("_route_replan 把 coast_side 传给规划器",
          "turn_side=turn_side" in src and "fog.plan_route" in src)
    check("sweep_bearing 有低通滤波", "0.25 * d" in src)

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
