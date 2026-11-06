"""路上捡拾回归：燧石/金矿（建家命门）不许在路上漏掉。

用户 2026-11-06 23:47：「路上的燧石，金矿，你要捡一下。这些都是建家
必备的好东西」。

核查到的两个真实缺口（不是凭空写的）：
 1. 行军顺手捡写死 limit=1（skills.py explore 内）。一段 8 格路上同时
    躺着燧石+金块+石头时只能捡 1 件，其余走两步就再也够不着（不回头）。
 2. 金矿（rock2）只能靠 mine，而 mine 的金矿选项挂在 `w.is_day` 上——
    夜里举着火把路过金矿一律无视。

本测试钉住：
  - flint / goldnugget 在 ITEM_VALUE 里是高 tier、有目标量；
  - pickup_score 对它们足够高（> 捡拾门槛 8.0）；
  - explore 行军时遇到命门资源会放宽 limit（源码断言）；
  - 金矿选项不再只认 is_day（源码断言）。

用法：python tools/test_vital_pickup.py
"""
from __future__ import annotations

import inspect
import re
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


def main() -> int:
    print("=" * 66)
    print("  路上捡拾回归（燧石 / 金矿）")
    print("=" * 66)

    print("\n[1] 知识层：命门资源有价、有目标量")
    for n, min_tier in (("flint", 4), ("goldnugget", 5)):
        info = S.item_info(n) or {}
        check(f"{n} 在知识库且 tier>={min_tier}",
              int(info.get("tier", 0)) >= min_tier,
              f"tier={info.get('tier')} target={info.get('target')}")
        check(f"{n} 有目标库存", S.stock_target(n) > 0,
              f"target={S.stock_target(n)}")

    print("\n[2] 捡拾评分足够高（门槛 8.0）")
    for n in ("flint", "goldnugget"):
        sc = S.pickup_score(n, {}, 10)
        check(f"{n} 空背包评分 > 8", sc > 8.0, f"score={sc}")
        # 囤够了也仍值得顺路捡（用户：只要包不满就一直带）
        sc_full = S.pickup_score(n, {n: 99}, 10)
        check(f"{n} 囤够后仍可顺路捡", sc_full > 8.0, f"score={sc_full}")

    print("\n[3] 行军时不再写死 limit=1")
    src = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")
    check("explore 里有命门放宽逻辑", "_vital_near" in src)
    check("放宽到 3 件", re.search(r"pickup_limit\s*=\s*3", src) is not None)
    check("不再出现无条件 `limit=1 if marching`",
          "limit=1 if marching" not in src,
          "旧写法会让一段路只捡 1 件")

    print("\n[4] 金矿不再只认白天")
    dsrc = (ROOT / "agent" / "drive.py").read_text(encoding="utf-8")
    check("有 _can_work 白天/有光判断", "_can_work" in dsrc)
    check("金矿条件用 _can_work",
          re.search(r"_can_work and w\.gold_rocks", dsrc) is not None,
          "旧写法 `w.is_day and w.gold_rocks` 夜里全无视")
    check("金矿仍保留高脚鸟回避",
          "tallbird" in dsrc.split("_can_work and w.gold_rocks")[1][:2500])

    print("\n[5] 拾取链路存在（落地物 → pickup）")
    wsrc = (ROOT / "agent" / "world.py").read_text(encoding="utf-8")
    check("World.dropped() 按 pickup cap 过滤", "pickup" in wsrc)
    ssrc = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")
    check("_pickup_nearby 用 strategy.pickup_score 排序",
          "strategy.pickup_score" in inspect.getsource(
              __import__("skills")._pickup_nearby))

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
