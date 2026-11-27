"""威胁链回归：不启动游戏，用合成快照把「看见 → 决策 → 逃命」整条链过一遍。

起因是真机日志里那次 D0 死亡：rook 45 伤/2 秒、冲锋 16 格/秒，而旧逻辑
「血 <70% 才逃 + 直线逃 20 格 + 12 格威胁圈」，等触发时数学上已经死了。
这一页把当时的失败模式逐条固化成断言——它们就是不能被改回去的理由。

用法：
    python tools/test_threat.py            # 全部断言
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import knowledge  # noqa: E402
from arbiter import Arbiter  # noqa: E402
from persona import Persona  # noqa: E402
from world import World  # noqa: E402


def snap(hp=1.0, hunger=0.8, phase="day", ents=(), hand=None, fuel=None, day=1) -> dict:
    """构造一帧 state.json 快照。"""
    return {
        "ts": day * 100,
        "player": {"prefab": "wilson", "x": 0.0, "y": 0.0, "z": 0.0,
                   "health": hp * 150.0, "health_max": 150.0,
                   "hunger": hunger * 150.0, "hunger_max": 150.0,
                   "sanity": 180.0, "sanity_max": 200.0,
                   "equipped": hand, "hand_fuel": fuel,
                   "inventory": [], "counts": {}},
        "world": {"day": day, "phase": phase, "season": "autumn",
                  "is_day": phase == "day", "temperature": 22.0,
                  "time_scale": 1.0},
        "entities": list(ents),
    }


def hound(d=6.0) -> dict:
    return {"prefab": "hound", "dist": d, "x": d, "z": 0.0, "caps": ["attack"]}


def rook(d=6.0) -> dict:
    return {"prefab": "rook", "dist": d, "x": d, "z": 0.0, "caps": ["attack"]}


def spider(d=4.0) -> dict:
    return {"prefab": "spider", "dist": d, "x": d, "z": 0.0, "caps": ["attack"]}


def rabbit(d=4.0) -> dict:
    return {"prefab": "rabbit", "dist": d, "x": d, "z": 0.0, "caps": ["attack"]}


class PersonaStub:
    name = "test"
    desc = "test"

    def get(self, k, default=None):
        return {"flee_hp": 0.55, "panic_hunger": 0.28, "eat_hunger": 0.78,
                "stockpile_mult": 1.0, "explore_legs": 3}.get(k, default)

    def line(self, k):
        return ""


class MemStub:
    def event(self, *a, **k):
        pass


def arbiter() -> Arbiter:
    return Arbiter(PersonaStub(), MemStub())


results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, note: str = "") -> None:
    results.append((name, bool(cond), note))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  ({note})" if note else ""))


print("== 速度查询（知识库真数）==")
check("hound 速 10", knowledge.speed_of("hound") == 10.0)
check("rook 冲锋 16", knowledge.speed_of("rook") == 16.0)
check("rabbit 速 5", knowledge.speed_of("rabbit") == 5.0)
check("knight 速 5（比人慢会追）", knowledge.speed_of("knight") == 5.0)
check("tentacle 定点速 0", knowledge.speed_of("tentacle") == 0.0)
check("玩家速 6", knowledge.player_speed() == 6.0)
check("未知生物返回 None（按快的处理）", knowledge.speed_of("not_a_prefab") is None)


def _flee_legs(spd: float) -> tuple[int, float]:
    """直接调 skills.flee_plan 的真实现，不再手抄镜像。

    旧版这里抄了一份段数/段长公式，两边各改各的，于是"1 段 10 格 vs
    要求收工 14 格"这个数学上必然失败的组合，在测试里一直是绿的
    （11-26 触手那局就是这么死的）。镜像测试只能证明"镜像和镜像一致"。
    """
    import skills as _sk
    legs_cap, seg, _safe = _sk.flee_plan(spd, "")
    return legs_cap, seg


def _flee_safe(spd: float, prefab: str = "") -> float:
    """收工圈也走真实现。"""
    import skills as _sk
    return _sk.flee_plan(spd, prefab)[2]


def _safe_after(spd: float) -> int:
    """镜像 skills.safe_leg_index（安全判定门槛与段数挂钩）。"""
    import skills as _sk
    lc, _ = _flee_legs(spd)
    return _sk.safe_leg_index(lc)


print("== flee 段数：比人慢但会追的威胁要退够段数 ==")
check("knight(bishop/spider) 退 3 段×10 = 30 格",
      _flee_legs(5.0) == (3, 10.0))
check("tentacle 定点只退 1 段×10",
      _flee_legs(0.0) == (1, 10.0))
check("hound(快) 退 7 段×19",
      _flee_legs(10.0) == (7, 19.0))

print("== safe_leg_index：安全门槛与段数挂钩（漏掉这档就会误报失败）==")
check("tentacle(legs_cap=1) 第 0 段即可判安全（不再永远失败）",
      _safe_after(0.0) == 0)
check("knight(legs_cap=3) 第 2 段起判安全（保留防滞后语义）",
      _safe_after(5.0) == 2)
check("hound(legs_cap=7) 第 2 段起判安全",
      _safe_after(10.0) == 2)

print("== 收工圈：必须退得出攻击范围，也必须退得动 ==")
# 11-26 20:23 那次死亡的根因：tentacle speed=0 → 1 段×10 格，
# 但旧版收工圈写死 14，第 0 段就要验 dist>=14，单段只走 10 格，
# 判定必然失败 → flee 反复报"拉不开" → 站在原地被触手两口咬死。
_t = _flee_safe(0.0, "tentacle")
check("tentacle 收工圈 = 6(停手线)+1.5(滞后) = 7.5，且 > 引擎停手线 6",
      abs(_t - 7.5) < 1e-6, f"实算 {_t}")
check("tentacle 收工圈够得着（<= 1 段×10 - 2 容差 = 8）",
      _t <= 8.0, f"实算 {_t}")
check("eyeplant 收工圈 = 4+1.5 = 5.5（定点怪不再一律 14）",
      abs(_flee_safe(0.0, "eyeplant") - 5.5) < 1e-6,
      f"实算 {_flee_safe(0.0, 'eyeplant')}")
check("knight 无范围键 → 退回速度差公式 14",
      abs(_flee_safe(5.0, "knight") - 14.0) < 1e-6,
      f"实算 {_flee_safe(5.0, 'knight')}")
check("hound 无范围键 → 14+gap4×1.2 = 18.8（在 19 封顶内）",
      abs(_flee_safe(10.0, "hound") - 18.8) < 1e-6,
      f"实算 {_flee_safe(10.0, 'hound')}")
check("rook 收工圈不超过 19（超出 24 格感知圈就永远等不到判定）",
      _flee_safe(16.0, "rook") <= 19.0, f"实算 {_flee_safe(16.0, 'rook')}")
check("收工圈永远小于等于可退距离（否则必然判失败）",
      all(_flee_safe(s, p) <= _flee_legs(s)[0] * _flee_legs(s)[1] - 2.0 + 1e-6
          for s, p in [(0.0, "tentacle"), (5.0, "knight"),
                       (10.0, "hound"), (16.0, "rook"), (8.0, "")]))

print("== attack_range：引擎真值，不是写死的 14 ==")
check("tentacle 停手线 6", knowledge.attack_range("tentacle") == 6.0)
check("bishop 6", knowledge.attack_range("bishop") == 6.0)
check("eyeplant 停手线 4", knowledge.attack_range("eyeplant") == 4.0)
check("walrus 15", knowledge.attack_range("walrus") == 15.0)
check("spiderqueen 5（无下划线变体 ATTACKRANGE）",
      knowledge.attack_range("spiderqueen") == 5.0)
check("warg 5（无下划线变体 ATTACKRANGE）",
      knowledge.attack_range("warg") == 5.0)
check("hound 无范围键 → None（由调用方兜底）",
      knowledge.attack_range("hound") is None)
check("tentacle_pillar 无范围键 → None",
      knowledge.attack_range("tentacle_pillar") is None)



print("== _urgent：速度感知的触发门 ==")
w = World(snap(hp=0.95, ents=[rook(6)]))
plan = arbiter()._urgent(w)
check("满血 0.95 在 rook 6 格内 → 逃", plan is not None and plan.skill == "flee",
      "旧逻辑此场景返回 None（等挨第一口，45 伤）")

w = World(snap(hp=0.95, ents=[hound(16)]))
plan = arbiter()._urgent(w)
check("满血 hound 16 格（18 格圈内）→ 逃", plan is not None and plan.skill == "flee",
      "采样滞后 0.4s 它能闭 4 格，9 格圈看见时已到脸上")

w = World(snap(hp=0.95, ents=[hound(22)]))
check("满血 hound 22 格（圈外）→ 不逃", arbiter()._urgent(w) is None)

w = World(snap(hp=0.95, ents=[rabbit(4)]))
check("满血兔 4 格 → 不逃（追不上我）", arbiter()._urgent(w) is None)

w = World(snap(hp=0.4, ents=[spider(4)]))
plan = arbiter()._urgent(w)
check("血 0.4 被蜘蛛贴脸 → 逃（跑得过的，咬出血才走）",
      plan is not None and plan.skill == "flee")

w = World(snap(hp=0.6, ents=[hound(8), spider(2)]))
plan = arbiter()._urgent(w)
check("混居时逃快的那个（hound 10格/秒，而非贴脸蜘蛛）",
      plan is not None and plan.skill == "flee" and "hound" in plan.why)

w = World(snap(hp=0.9, ents=[rook(30)]))
check("rook 30 格 → 不逃", arbiter()._urgent(w) is None)

print("== _critical：外部建议禁入 ==")
w = World(snap(hp=1.0, ents=[rook(12)]))
check("rook 12 格满血 → critical（拒绝外部建议）", arbiter()._critical(w) is True)
w = World(snap(hp=1.0, ents=[rabbit(5)]))
check("兔 5 格满血 → 不 critical", arbiter()._critical(w) is False)

print("== lessons：真实死亡快照归因 ==")
from lessons import Lessons  # noqa: E402

lessons = Lessons(ROOT / "experiments" / "lessons.json")
# 日志里那一世的真实死亡现场：饱食 71%，吃了 cutgrass，被 rook 打死
lesson = lessons.autopsy({
    "day": 0, "phase": "dusk", "hunger": 0.71 * 150, "hp": 0,
    "counts": {"cutgrass": 3, "berries": 1, "log": 2, "axe": 1, "twigs": 1},
    "fire": False, "equipped": "axe", "pos": (-61, -92),
    "threat": True,
}, goal="flee()")
check("combat 死亡 → 反射层责任", lesson["cause"] == "combat" and lesson["fault"] == "reflex",
      f"cause={lesson['cause']}")
# 回查用临时账本，不污染真实 lessons.json（autopsy 只算不记）
tmp = Lessons(ROOT / "experiments" / "lessons_test_tmp.json")
tmp.record(lesson)
got = tmp.advice(World(snap(hp=0.6, ents=[rook(10)])))
check("combat 归因会被 advice 输出",
      any("上次死于战斗" in x for x in got),
      "下次同一情境决策层应提前警惕")
tmp.path.unlink(missing_ok=True)

print()
failed = [r for r in results if not r[1]]
print(f"{'全部通过' if not failed else f'失败 {len(failed)} 条'}：{len(results) - len(failed)}/{len(results)}")
sys.exit(1 if failed else 0)
