"""定点范围怪（触手）逃命回归：必须退到停手线之外，且不许假失败。

真机铁证（2026-11-26 05:23，L001 第 1 世）：
  站在 (238.7,-381.96)，沼泽里一步一步靠近触手；hp 0.827 → 0.373 → 0.0
  只用了约 7 秒——两次 TENTACLE_DAMAGE(34) 就没了。日志两行
  `-> 反射层接管：被 tentacle 威胁`，中间隔 5.234 秒。

触手的参数（modmain.lua / tuning.lua 实测）：speed 0、停手线 6 格、
每 2 秒抽一次 34 血。它不会追，所以「退够了没有」是唯一的问题。

四条必须成立的结论：
  1. flee() 走完最后一段要复核距离。定点怪 legs_cap=1，第 0 段的开头
     判定必然在"还没走"时失败，走完就出循环了——旧代码因此把「已经退到
     14 格」记成"拉不开距离（段数用尽）"，reflex 看到 ok=False 判失败。
  2. 定点怪冷却按 2.5 秒，不是 7 秒。它不会追，退开就该允许重新评估；
     7 秒墙钟正是第二次接管挨打的原因（5.234 秒那次）。
  3. flee 真拉不开时交还控制权：reflex 返回 True 但**不抛** Interrupted。
     旧版无条件夺权，等于把"没动"当成"已脱身"。
  4. 一段路两个方向都走不动时要换角度。撞树、被围、卡角时重复同一个
     目标点等于站着被咬。

用法：python tools/test_flee_stationary.py
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import knowledge  # noqa: E402
import skills  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


class PersonaStub:
    name = "test"
    desc = "test"

    def get(self, k, default=None):
        return {"flee_hp": 0.55, "panic_hunger": 0.28}.get(k, default)

    def line(self, k):
        return ""


class MemStub:
    def __init__(self):
        self.events = []

    def event(self, kind, text, day=0, **kw):
        self.events.append((kind, text, day))


class FakeW:
    """duck-typing 的 World：只实现 flee/reflex 真正读的那几项。

    dist 不写死——按当前 pos 现算，和 World.threats 一样。否则 goto 把人
    挪开了，威胁距离还停在旧值，测的就不是真逻辑。
    """

    def __init__(self, pos=(0.0, 0.0), hp=0.4, hunger=0.8, day=1, threats=()):
        self.pos = (float(pos[0]), float(pos[1]))
        self.hp = float(hp)
        self.hunger = float(hunger)
        self.day = int(day)
        self.ts = 1
        self.phase = "day"
        self.is_night = False
        self.threats = [dict(t) for t in threats]
        self.food = []

    def nearest_threat(self, radius=10.0):
        best = None
        bd = 1e9
        for t in self.threats:
            d = dist(self.pos, (float(t.get("x") or 0), float(t.get("z") or 0)))
            if d <= radius and d < bd:
                best, bd = t, d
        if best is None:
            return None
        out = dict(best)
        out["dist"] = bd
        return out

    def hostile_speed(self, e):
        return knowledge.speed_of(str(e.get("prefab")))

    def bag_food(self):
        return bool(self.food)


class FakeCtx(skills.Ctx):
    """只换 IO（refresh/goto/act/say），其余全走真实现。

    这样 flee_plan / safe_leg_index / flee / _flee_body / reflex 的逻辑
    都在链路里，测试不会和实现各自漂移。
    """

    def __init__(self, w, memory=None):
        self.world = w
        self.persona = PersonaStub()
        self.memory = memory or MemStub()
        self.dead = False
        self.trail = []
        self.danger = None
        self.danger_legs = 0
        self._last_flee = 0.0
        self._last_eat = 0.0
        self._last_say = -1e9
        self.utterances = []
        self.stats = {"acts": 0, "ok": 0, "fail": 0}
        self._sleep = time.sleep
        self.goto_targets: list[tuple[float, float]] = []
        self.goto_fail = 0          # 前 N 次 goto 返回失败（模拟撞树/卡角）
        self.acts: list[tuple[str, dict]] = []

    def refresh(self, force: bool = False):
        return self.world

    def goto(self, x, z, timeout=10.0, arrive=2.0, steer=None, steer_every=1.2):
        self.goto_targets.append((float(x), float(z)))
        if len(self.goto_targets) <= self.goto_fail:
            return False, "卡住"
        self.world.pos = (float(x), float(z))
        return True, "抵达"

    def act(self, cmd, wait=1.5, **fields):
        self.acts.append((cmd, dict(fields)))
        return True, "ok"

    def say(self, text, force=False):
        if text:
            self.utterances.append(text)


def reflex_once(ctx, w) -> tuple[bool, bool]:
    """跑一帧 reflex，返回 (是否接管, 是否夺权)。"""
    try:
        return bool(ctx.reflex(w)), False
    except skills.Interrupted:
        return True, True


def tentacle(d=4.0) -> dict:
    return {"prefab": "tentacle", "x": d, "z": 0.0, "caps": ["attack"]}


def spider(d=4.0) -> dict:
    return {"prefab": "spider", "x": d, "z": 0.0, "caps": ["attack"]}


def main() -> int:
    print("=" * 66)
    print("  定点范围怪逃命（tentacle / speed 0 / 停手线 6 格）")
    print("=" * 66)

    # ---- 0. 数值底：就是真机那次的参数 ----
    legs_cap, seg, safe = skills.flee_plan(0.0, "tentacle")
    check("tentacle 定点怪：1 段 10 格、收工圈 7.5",
          (legs_cap, seg, safe) == (1, 10.0, 7.5), f"{legs_cap}/{seg}/{safe}")
    check("收工圈必须越过停手线 6 格，否则退完还在攻击距离内",
          safe > 6.0 and safe <= 8.0, f"safe={safe}")
    check("safe_leg_index(1) = 0：定点怪第 0 段就能判安全",
          skills.safe_leg_index(1) == 0, f"{skills.safe_leg_index(1)}")

    # ---- 1. 走完最后一段必须复核距离 ----
    w = FakeW(pos=(0.0, 0.0), hp=0.4, threats=[tentacle(4.0)])
    ctx = FakeCtx(w)
    ok, why = skills.flee(ctx)
    d0 = dist(w.pos, (4.0, 0.0))
    check("flee(tentacle dist=4) 必须报成功", ok, why)
    check("退开后离触手 > 6 格停手线", d0 > 6.0, f"{d0:.1f} 格")
    check("退开后达到收工圈 7.5", d0 >= safe - 1e-6, f"{d0:.1f} 格")
    check("不允许用『段数用尽』掩盖已经退开的事实", "段数用尽" not in why, why)
    check("ctx.danger 记下威胁方位、danger_legs=8",
          ctx.danger == (4.0, 0.0) and ctx.danger_legs == 8,
          f"{ctx.danger}/{ctx.danger_legs}")
    check("只走一段（legs_cap=1）", len(ctx.goto_targets) == 1,
          f"{len(ctx.goto_targets)} 段")

    # ---- 2. 已经够远就别再走 ----
    w2 = FakeW(pos=(0.0, 0.0), hp=0.4, threats=[tentacle(9.0)])
    ctx2 = FakeCtx(w2)
    ok2, why2 = skills.flee(ctx2)
    check("9 格已 > 7.5：直接收工，一步都不走",
          ok2 and not ctx2.goto_targets, f"{ok2} {why2} {ctx2.goto_targets}")

    # ---- 3. reflex：定点怪冷却 2.5 秒，不是 7 秒 ----
    w3 = FakeW(hp=0.4, threats=[tentacle(4.0)])
    ctx3 = FakeCtx(w3)
    ctx3._last_flee = time.monotonic() - 3.0
    took3, raised3 = reflex_once(ctx3, w3)
    check("触手 3 秒后再评估必须接管（cd=2.5，不是 7 秒墙钟）", took3,
          f"took={took3}")
    check("接管成功才夺权（抛 Interrupted）", raised3, f"raised={raised3}")
    check("接管这一帧真的退开 > 6 格", dist(w3.pos, (4.0, 0.0)) > 6.0,
          f"{dist(w3.pos, (4.0, 0.0)):.1f} 格")

    w4 = FakeW(hp=0.4, threats=[tentacle(4.0)])
    ctx4 = FakeCtx(w4)
    ctx4._last_flee = time.monotonic()   # 刚刚逃过
    took4, raised4 = reflex_once(ctx4, w4)
    check("冷却内（0 秒前刚逃）不再接管", not took4 and not raised4,
          f"took={took4} raised={raised4}")

    # 同 3 秒：会追但比人慢的蜘蛛仍按 7 秒冷却——这就是两条分支的区别
    w5 = FakeW(hp=0.4, threats=[spider(4.0)])
    ctx5 = FakeCtx(w5)
    ctx5._last_flee = time.monotonic() - 3.0
    took5, _ = reflex_once(ctx5, w5)
    check("蜘蛛（speed 5 < 人 6）同一时刻不接管：cd=7 支生效", not took5,
          f"took={took5}")

    # ---- 4. flee 真失败时交还控制权 ----
    w6 = FakeW(hp=0.4, threats=[tentacle(4.0)])
    ctx6 = FakeCtx(w6)
    ctx6.goto_fail = 10 ** 6
    took6, raised6 = reflex_once(ctx6, w6)
    check("flee 走不动时 reflex 不抛 Interrupted（交还控制权）",
          took6 and not raised6, f"took={took6} raised={raised6}")
    check("没动过位置就不算脱身", dist(w6.pos, (0.0, 0.0)) < 1e-9,
          f"{w6.pos}")
    check("两个方向都走不动要记 memory",
          any("走不动" in e[1] for e in ctx6.memory.events),
          f"{[e[1] for e in ctx6.memory.events]}")

    # ---- 5. 一个方向走不动要换向 ----
    w7 = FakeW(hp=0.4, threats=[tentacle(4.0)])
    ctx7 = FakeCtx(w7)
    ctx7.goto_fail = 1
    ok7, why7 = skills.flee(ctx7)
    check("第一个方向失败后立刻换角度再试",
          len(ctx7.goto_targets) == 2, f"{len(ctx7.goto_targets)} 次")
    if len(ctx7.goto_targets) == 2:
        a1 = math.atan2(ctx7.goto_targets[0][1], ctx7.goto_targets[0][0])
        a2 = math.atan2(ctx7.goto_targets[1][1], ctx7.goto_targets[1][0])
        delta = abs((a2 - a1 + math.pi) % (2 * math.pi) - math.pi)
        check("换向角度 ≈ 60°", abs(delta - math.pi / 3) < 0.05,
              f"{math.degrees(delta):.0f}°")
    check("换向后走通了，flee 报成功", ok7, why7)

    print()
    failed = [r for r in results if not r[1]]
    print(f"{'全部通过' if not failed else f'失败 {len(failed)} 条'}："
          f"{len(results) - len(failed)}/{len(results)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
