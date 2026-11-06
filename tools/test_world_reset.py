"""换世界清理上下文回归（用户 2026-11-06 23:40：「换世界就得清理上下文了」）。

为什么必须有这一条：WorldMap 里存的全是**世界坐标**——已探格子、资源点。
这些坐标只在生成它的那个世界里成立。新世界地图种子不同，上个世界的
"岸"在这个世界可能是内陆湖，照着走就是把角色往错的地方拽。

真机现状（修复前实测）：logs/worldmap_state.json 累积了 19178 个已探
格子、39459 个资源点，跨 40+ 世不清空。

本测试钉三件事：
  1. WorldMap.save 写 boot、load 校验 boot；
  2. boot 不一致时 load 一行都不恢复；
  3. Ctx._reset_world_state 把探索类状态全部清干净。

用法：python tools/test_world_reset.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import worldmap as WM  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    print("=" * 66)
    print("  换世界清理上下文回归")
    print("=" * 66)
    tmp = Path(tempfile.mkdtemp(prefix="wm_"))
    path = tmp / "wm.json"

    print("\n[1] WorldMap 存盘带 boot")
    m = WM.WorldMap()
    m.boot = 111
    m.explored.add((10, 20))
    m.resources.setdefault("grass", set()).add((30, 40))
    m.save(path)
    d = json.loads(path.read_text(encoding="utf-8"))
    check("存档里有 boot", d.get("boot") == 111, f"boot={d.get('boot')}")
    check("存档里有坐标", bool(d.get("explored")) and bool(d.get("resources")))

    print("\n[2] 同一个世界：正常恢复")
    same = WM.WorldMap()
    same.load(path, boot=111)
    check("boot 相同 → 恢复已探格", (10, 20) in same.explored)
    check("boot 相同 → 恢复资源点",
          (30, 40) in same.resources.get("grass", set()))

    print("\n[3] 换世界：一行都不恢复（核心）")
    other = WM.WorldMap()
    other.load(path, boot=222)
    check("boot 不同 → 已探格为空", not other.explored,
          f"explored={len(other.explored)}")
    check("boot 不同 → 资源为空", not other.resources,
          f"kinds={list(other.resources)}")

    print("\n[4] 兼容：boot 缺失的老存档按不可信处理")
    oldp = tmp / "old.json"
    oldp.write_text(json.dumps({"explored": [[1, 2]],
                                "resources": {"grass": [[3, 4]]}}),
                    encoding="utf-8")
    old = WM.WorldMap()
    old.load(oldp, boot=333)
    check("老存档（无 boot）不恢复", not old.explored and not old.resources,
          f"explored={len(old.explored)}")

    print("\n[5] Ctx._reset_world_state 清干净探索状态")
    import skills
    import inspect
    src = inspect.getsource(skills.Ctx._reset_world_state)
    must_clear = ["map", "trail", "blocked", "recent_targets", "home",
                  "stuck_streak", "coast_walk", "coast_start", "coast_dist",
                  "expedition", "scan_dir", "scan_shift", "scan_legs",
                  "sea_seen", "danger", "last_heading", "fog_target",
                  "fog_done", "route", "route_i", "sweep_bearing"]
    missing = [n for n in must_clear if f"self.{n} " not in src
               and f"self.{n}=" not in src and f"self.{n}." not in src]
    check("所有世界坐标类状态都被清", not missing, f"漏了 {missing}")
    check("重置后 map 换了新实例", "self.map = WorldMap()" in src)
    check("重置后 map.boot 跟着新世界", "self.map.boot = boot" in src)

    print("\n[6] refresh 里真的会检测换世界")
    rsrc = inspect.getsource(skills.Ctx.refresh)
    check("refresh 比对 boot", "_world_boot" in rsrc and "boot" in rsrc)
    check("boot 变化时调用 _reset_world_state",
          "_reset_world_state" in rsrc)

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
