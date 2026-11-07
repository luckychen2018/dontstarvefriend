"""空手不打猎 + 探完一圈后去未探区（两条用户指令回归）。

用户 2026-11-07 00:04：
  1. 「如果这片地区已经探明了，可以去未探明的地方去」
  2. 「你连武器都没有，就想去打怪」

真机日志实锤（第 2 条）：饱食 7% 反复 hunt()，
  `攻击 crow（距离 11.5，血 25）` → `半径内没有可猎的动物`
  → 又走向 (229,-21) → 循环十几轮耗光 dusk，最后饿死。
根因：hunt 技能和 drive 的 4 处 hunt 选项**都没有武器检查**。
空手伤害 10、crow 血 25 —— 要 3 下才死，鸟受击就飞，纯浪费时间。

第 1 条根因：skills.explore 里 coast 形态（_mode.MODE.step）一旦返回目标
就 `ctx.route = None` 短路，fog 的"去未探边界"永远轮不到——巡线会一直
沿当前海岸绕，哪怕这一带早探明、旁边还有大片黑区。

用法：python tools/test_combat_explore_gate.py
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import drive  # noqa: E402
import skills  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


class FakeW:
    def __init__(self, equipped=None, counts=None, huntables=0):
        self.equipped = equipped
        self._counts = counts or {}
        self._huntables = huntables
        self.hunger = 0.07
        self.hp = 1.0
        self.entities = [{"prefab": "crow", "caps": ["attack"], "dist": 5.0}
                         ] * huntables

    def count(self, n):
        return self._counts.get(n, 0)

    def huntables(self, r=14.0):
        return self.entities


def main() -> int:
    print("=" * 66)
    print("  空手不打猎 + 探完去未探区")
    print("=" * 66)

    print("\n[1] hunt 技能：没武器直接拒绝")
    src = inspect.getsource(skills.hunt)
    check("hunt 有武器白名单", "_WEAPONS" in src)
    check("hunt 检查 equipped/counts",
          "w0.equipped not in _WEAPONS" in src)
    check("hunt 说明空手打不死",
          "空手" in src and "打不死" in src)

    print("\n[2] drive：4 处 hunt 选项都过 _armed 闸")
    dsrc = inspect.getsource(drive.Drive)
    check("drive 有 _armed() 判据", "def _armed" in dsrc)
    check("_armed 用 WEAPONS",
          "w.equipped in self.WEAPONS" in inspect.getsource(drive.Drive._armed))
    n_opts = dsrc.count('Option("hunt"')
    n_armed = dsrc.count("self._armed(w)")
    check("hunt 选项数 == _armed 使用处数", n_armed >= n_opts,
          f"hunt 选项 {n_opts} 处，_armed 用在 {n_armed} 处")

    # 行为验证：空手时 _armed 为 False
    d = drive.Drive.__new__(drive.Drive)
    d.WEAPONS = ("axe", "spear", "pickaxe")
    check("空手 -> _armed False",
          drive.Drive._armed(d, FakeW(equipped=None, counts={})) is False)
    check("装备斧头 -> _armed True",
          drive.Drive._armed(d, FakeW(equipped="axe")) is True)
    check("背包有长矛 -> _armed True",
          drive.Drive._armed(d, FakeW(counts={"spear": 1})) is True)

    print("\n[3] 探完一圈 -> 让 fog 去未探区")
    esrc = inspect.getsource(skills.explore)
    check("explore 有 _fog_seek", "_fog_seek" in esrc)
    check("判据用 laps（真的绕完一圈）",
          'getattr(_mode.MODE, "laps", 0) > 0' in esrc,
          "用距离猜会打断航点路线（实测 20/22→15/22）")
    check("有路线时不抢方向", "not ctx.route" in esrc)
    check("FOG_SEEK_DIST 常量存在", hasattr(skills, "FOG_SEEK_DIST"))

    print("\n[4] 不回归：航点路线仍由 _route_step 管")
    check("_fog_seek 在 _route_step 之前只做标记",
          esrc.index("_fog_seek = _h") < esrc.index("_route_tick(ctx)"))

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
