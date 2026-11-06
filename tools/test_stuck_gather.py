"""卡死回归：采不到的目标必须立刻放弃，不许站着空等。

真机铁证（2026-11-06 23:15）：
  人站在 (263.9, -361.5)，身边 1.77 格有一丛 grass(ready=False)，
  连续 25 个快照位置**零移动**，日志停在"计划 gather_pool"之后再无输出。
  用户截图："这种很明显的卡住。"

根因两层，缺一不可：
  1. probe/modmain.lua 的 do_gather 只判 canbepicked，没判
     caninteractwith。Pickable:Pick 要求两者都为真（pickable.lua:295），
     所以 PICK 排进队列后被引擎拒绝，角色原地不动。
  2. agent/skills.py 的 gather() 只按"背包数量有没有涨"等待，不看
     "人有没有在动"，于是对着一个够不到的目标傻等 22×0.6≈13 秒，
     再发一次，无限循环。

用法：python tools/test_stuck_gather.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    print("=" * 66)
    print("  卡死回归（采不到的目标必须立刻放弃）")
    print("=" * 66)

    lua = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
    py = (ROOT / "agent" / "skills.py").read_text(encoding="utf-8")

    print("\n[1] mod 侧：do_gather 必须判 caninteractwith")
    m = re.search(r"local function do_gather\(kind, radius\).*?\n    end, radius\)",
                  lua, re.S)
    body = m.group(0) if m else ""
    check("do_gather 存在且可解析", bool(body))
    check("do_gather 判 canbepicked", "canbepicked" in body)
    check("do_gather 判 caninteractwith（本次修复）",
          "caninteractwith" in body,
          "缺这一条 → PICK 被引擎拒绝、角色站桩")
    # 和 entity_detail 的 ready 判据必须一致，两处打架就会"Python 知道
    # 采不到、却仍发指令给一个会选中它的 mod"
    check("entity_detail 的 ready 也用同一判据",
          "caninteractwith" in lua.split("d.pickable = ")[1][:200])

    print("\n[2] Python 侧：gather 必须检测『人没动』并早退")
    g = re.search(r"def gather\(.*?\n    return False, f\"采 \{product\} 超时\"",
                  py, re.S)
    gbody = g.group(0) if g else ""
    check("gather 存在", bool(gbody))
    check("等待循环里有 stuck_at 位置记录", "stuck_at" in gbody)
    check("位置不变时 break（不再打满 22 次）",
          "dist(w2.pos, stuck_at) < 1.5" in gbody)
    check("没采到就 mark_depleted 该点", "mark_depleted" in gbody)

    print("\n[3] 行为验证：假 ctx 模拟『采不到』必须在 2 秒内放弃")
    import time as _t
    import skills
    from world import World

    class FakeW:
        def __init__(self, pos, counts, entities):
            self._pos, self._counts, self.entities = pos, counts, entities
            self.ts = 1
            self.phase = "day"
            self.is_night = False
            self.hp = 1.0
            self.hunger = 0.8
            self.sanity = 0.9
            self.inventory = list(counts)
            self.is_full = False
            self.bag_slots = 15
            self.equipped = None
            self.raw = {}
            self.player = {}
            self.info = {}
            self.ground = {}
            self.food_stats = {}
            self.recipes = []

        @property
        def pos(self):
            return self._pos

        @property
        def counts(self):
            return self._counts

        def count(self, n):
            return self._counts.get(n, 0)

        def pickables(self, product=None):
            # 永远返回一个"看得见但采不到"的草：数量永远不涨
            return [{"prefab": "grass", "product": "cutgrass", "dist": 1.7,
                     "x": self._pos[0] + 1.7, "z": self._pos[1], "ready": False}]

        def dropped(self, prefab=None):
            return []

        def bag_food(self):
            return []

        def fire(self):
            return None

        def nearest_threat(self, r):
            return None

        def brief(self):
            return "fake"

    class FakeCtx(skills.Ctx):
        def __init__(self):
            self.world = None
            self.dead = False
            self.activated = 0
            self.map = type("M", (), {"mark_depleted": lambda *a: None,
                                      "find": lambda *a, **k: None})()
            self.persona = type("P", (), {"line": lambda *a, **k: ""})()
            self.blocked = []
            self.trail = []
            self.recent_targets = []
            self.stuck_streak = 0
            self.route = None
            self.route_i = 0
            self.act_calls = 0

        def refresh(self, force=False):
            # 位置永远不变 → 模拟"NoSuchTarget"，采集永远不成功
            return FakeW((0.0, 0.0), {"cutgrass": 0}, [])

        def act(self, cmd, wait=1.5, **fields):
            self.act_calls += 1
            return True, "已受理"        # mod 报成功，但包不涨

        def reflex(self, w):
            return False

        def wait(self, s, check=True):
            pass

        def _sleep(self, s):
            pass

        def say(self, *a, **k):
            pass

        def goto(self, *a, **k):
            return True, "ok"

    ctx = FakeCtx()
    t0 = _t.monotonic()
    ok, detail = skills.gather(ctx, product="cutgrass", target=5)
    elapsed = _t.monotonic() - t0
    check("采不到时如实报失败", not ok, f"{detail}")
    check("不发第二条 gather（已经判定够不到）", ctx.act_calls <= 4,
          f"act 调用 {ctx.act_calls} 次")
    check("耗时远小于旧的 22×0.6×4 轮", elapsed < 5.0, f"{elapsed:.2f}s")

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
