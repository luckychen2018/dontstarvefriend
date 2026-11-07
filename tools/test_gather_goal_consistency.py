"""出门门槛与采集目标一致性回归。

真机 2026-11-07 13:55~13:57 日志铁证：决策一直是 gather_pool，
`cutgrass4/40 twigs.../40` 采了 2 分多钟还在出生点。

根因：出门门槛和采集目标是**两套独立数值**：
  - mode.GATHER_GOALS["cutgrass"]=12（12:15 定的出门门槛，草够 12 就能出门）
  - drive._pool_high("cutgrass")=_stock_high=stock_target=40（采集目标还追 40）
于是 mode 判"草够 12 就能出门"，但 gather_pool 的池子还在追 40，
只要草没到 40，gather_pool 选项就一直存在、形态永远出不了门。
出门门槛改了等于白改。

用法：python tools/test_gather_goal_consistency.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import drive as D  # noqa: E402
import mode as M  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    print("=" * 66)
    print("  出门门槛与采集目标一致性")
    print("=" * 66)

    print("\n[1] 草/枝：drive 采集目标 == mode 出门门槛")
    for p in ("cutgrass", "twigs"):
        gate = M.GATHER_GOALS.get(p)
        pool = D._pool_high(p)
        check(f"{p}: 门槛 {gate} == 采集 {pool}", gate == pool,
              f"gate={gate} pool={pool}")

    print("\n[2] 石/燧：drive 采集目标 == home_target（建家档）")
    import strategy as S
    for p in ("rocks", "flint"):
        home = S.home_target(p)
        pool = D._pool_high(p)
        check(f"{p}: home {home} == 采集 {pool}", home == pool,
              f"home={home} pool={pool}")

    print("\n[3] 出门门槛在合理范围（不是 40，也不为 0）")
    for p in ("cutgrass", "twigs"):
        g = M.GATHER_GOALS.get(p, 0)
        check(f"{p} 门槛 {g} 在 (4, 20)", 4 < g < 20, f"gate={g}")

    print("\n[4] GATHER_MAX_TICKS 兜底仍有效")
    check("GATHER_MAX_TICKS=12", M.GATHER_MAX_TICKS == 12,
          str(M.GATHER_MAX_TICKS))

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
