"""多边形内缩（等距线）回归：算法必须真的被调用，且方向朝内陆。

用户 2026-11-06 23:20：「之前说的多边形算法。你好像完全没实现的样子。」

查证结果（真实存在，非臆测）：
  `_pursuit_target` / `_offset_polyline` 是 polygon inward offset 的实现
  （逐段偏移 + miter 求交 + bevel 限幅 + 自交剪断，260+ 行），但它挂在
  `if goal is None and self.target_dist() <= 8:` 这个门后面。
  COAST_DIST_FINE 被提到 12 之后，`12 <= 8` 恒假 → 真机上一次没跑过，
  全靠 `_ahead_goal` 的单点射线前瞻。这就是"完全没实现"的真相。

本测试钉三件事：
  1. 门控里不再出现 `target_dist() <= 8` 这种会把算法锁死的条件；
  2. `_offset_polyline` 真的能把折线整体内缩 d 格（几何验证）；
  3. side 与折线绕向配套时，偏移结果朝内陆（不是朝海）。

用法：python tools/test_polygon_offset.py
"""
from __future__ import annotations

import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import mode as M  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def ring(r: float, cw: bool, n: int = 60) -> list[tuple[float, float]]:
    pts = []
    for i in range(n):
        a = (-1 if cw else 1) * i * 0.10
        pts.append((math.cos(a) * r, math.sin(a) * r))
    return pts


def _has_live_gate(src: str) -> bool:
    """源码（**去掉注释**）里是否还有 `target_dist() <= 8` 这种活门。

    只查真代码：注释里提到旧写法是允许的（本次修复就写了一段说明）。
    """
    code = []
    for line in src.splitlines():
        s = line.split("#", 1)[0]
        code.append(s)
    joined = "\n".join(code)
    return bool(re.search(r"target_dist\(\)\s*<=\s*8", joined))


def main() -> int:
    print("=" * 66)
    print("  多边形内缩（等距线）回归")
    print("=" * 66)

    print("\n[1] 门控：内缩算法不许被 target 距离锁死")
    src = (ROOT / "agent" / "mode.py").read_text(encoding="utf-8")
    check("mode.py 里有 _pursuit_target", "_pursuit_target" in src)
    check("mode.py 里有 _offset_polyline", "_offset_polyline" in src)
    check("不再有 `target_dist() <= 8` 这类死门",
          not _has_live_gate(src),
          "旧写法会让 target=12 时算法永不执行")
    # 必须真的在 _coast_step 里被调用
    m = re.search(r"goal = self\._ahead_goal\(.*?\n(.*?)\n", src, re.S)
    tail = src.split("goal = self._ahead_goal")[1][:300] if "goal = self._ahead_goal" in src else ""
    check("_ahead_goal 之后确实调用 _pursuit_target",
          "_pursuit_target" in tail)

    print("\n[2] 几何：偏移量 = d，方向朝内陆")
    for side, cw, label in ((-1, True, "side=-1 顺时针"),
                            (1, False, "side=+1 逆时针")):
        mode = M.Mode()
        mode.side = side
        mode.fine = True
        R = 100.0
        d = 12.0
        pts = ring(R, cw)
        mode.coast_pts = pts
        res = mode._pursuit_target((math.cos(0.6) * (R - d),
                                    math.sin(0.6) * (R - d)), int(d))
        ok = res is not None
        if ok:
            r = math.hypot(*res)
            # 岸 R=100，向内 d=12 → 期望 ~88
            ok = abs(r - (R - d)) < 6.0
            check(f"{label}：目标落在内缩线上", ok,
                  f"离岸半径 {r:.1f}（期望 {R-d:.0f}）")
        else:
            check(f"{label}：目标落在内缩线上", False, "返回 None")

    print("\n[3] 反例：side 与绕向不配套时偏向另一侧（说明法向由 side 决定）")
    mode = M.Mode()
    mode.side = -1
    mode.fine = True
    mode.coast_pts = ring(100.0, cw=False)      # 逆时针折线 + side=-1
    res = mode._pursuit_target((math.cos(0.6) * 88.0,
                                math.sin(0.6) * 88.0), 12)
    if res:
        r = math.hypot(*res)
        check("不配套时偏向另一侧（法向跟随 side，不是自动判内外）",
              r > 100.0, f"离岸半径 {r:.1f}")
    else:
        check("不配套时返回 None（也可接受）", True)

    print("\n[4] 退化输入不崩")
    mode = M.Mode()
    check("点到数 <3 返回 None", mode._pursuit_target((0, 0), 12) is None)
    mode.coast_pts = [(0.0, 0.0)]
    check("单点返回 None", mode._pursuit_target((0, 0), 12) is None)
    mode.coast_pts = [(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]
    try:
        mode._pursuit_target((0, 0), 12)
        check("零长折线不抛异常", True)
    except Exception as e:  # noqa: BLE001
        check("零长折线不抛异常", False, repr(e))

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
