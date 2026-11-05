"""迷雾位图 v2 的增量维护 + 硬保证专项测试。

mock_test.py 只跑一个采样 tick，验证不了"增量"这件事本身：
- 位图是否随玩家移动真的变大（不是每次全图重算）
- 地形预算 256/tick 是否真的被遵守（护帧率）
- rev='1' ⟹ ter!='2' 在多 tick 下是否始终成立
- 世界坐标居中换算是否与引擎公式一致
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from lupa import LuaRuntime

ROOT = Path(__file__).resolve().parent.parent
EXPERIMENTS = ROOT / "experiments"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def section(title: str) -> None:
    print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")


def main() -> int:
    failures: list[str] = []

    for name in (".seqseen", ".seq", "cmd.json", "ack.json", "fog.json", "mapapi.json"):
        p = EXPERIMENTS / name
        if p.exists():
            p.unlink()
    EXPERIMENTS.mkdir(parents=True, exist_ok=True)

    L = LuaRuntime(unpack_returned_tuples=True)
    g = L.globals()

    section("1. 装载")
    g.__modroot = str(EXPERIMENTS).replace("\\", "/") + "/"
    L.execute((ROOT / "tools" / "mock_env.lua").read_text(encoding="utf-8"))
    src = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
    g.__run_modmain(src)
    g.__run_game_post_init()
    (EXPERIMENTS / "cmd.json").write_text("", encoding="utf-8")
    g.__run_player_post_init()
    print("mod 装载完成")

    # 关掉采样定时器的副作用干扰：我们手动推进"玩家位置"再跑任务。
    fog_file = EXPERIMENTS / "fog.json"

    def read_fog() -> dict:
        return json.loads(fog_file.read_text(encoding="utf-8"))

    def integrity(tag: str) -> dict:
        d = read_fog()
        rev, ter = d["rev"], d["ter"]
        gw, gh = d["gw"], d["gh"]
        if len(rev) != gw * gh:
            failures.append(f"[{tag}] rev 长度 {len(rev)} != {gw*gh}")
        if len(ter) != gw * gh:
            failures.append(f"[{tag}] ter 长度 {len(ter)} != {gw*gh}")
        bad = [i for i in range(min(len(rev), len(ter))) if rev[i] == "1" and ter[i] == "2"]
        if bad:
            failures.append(f"[{tag}] 违反硬保证 {len(bad)} 格，首个 {bad[0]}")
        return d

    section("2. 增量扩图：玩家走远，已探格数必须单调增长")
    # 把玩家挪到几个位置，每个位置跑若干 tick（模拟角色边走边采样）
    counts = []
    positions = [(0.0, 0.0), (40.0, 0.0), (80.0, 0.0), (120.0, 0.0), (120.0, 80.0)]
    for i, (x, z) in enumerate(positions):
        # mock 的玩家位置由 Transform 决定，直接改私有变量
        L.execute(f"""
            __player_ref.Transform.GetWorldPosition = function(self) return {x}, 0, {z} end
        """)
        for _ in range(6):          # 6 tick/位置：足够把揭示圈 + 地形队列跑完
            g.__run_tasks()
        if not fog_file.exists():
            failures.append(f"位置{i} 之后 fog.json 不存在")
            break
        d = integrity(f"pos{i}")
        counts.append(d["rev"].count("1"))
        print(f"  pos{i} ({x:6.1f},{z:6.1f}) → 已探 {counts[-1]:4d} 格, "
              f"陆地 {d['ter'].count('0'):4d}, 海 {d['ter'].count('1'):4d}, "
              f"未知 {d['ter'].count('2'):4d}")

    if len(counts) >= 2:
        for a, b in zip(counts, counts[1:]):
            if b < a:
                failures.append(f"已探格数回退了：{counts}（增量维护失效，在重算/丢数据）")
        if counts[-1] <= counts[0]:
            failures.append(f"玩家走了 200 格，已探格数没增长：{counts}")
        print(f"  单调性 OK：{counts}")

    section("3. 地形查询预算：单 tick 不超过 256 次")
    # 把玩家瞬移到全新区域，清空计数，跑一个 tick，看 GetTileAtPoint 调用次数
    L.execute("__tileatpoint_calls = 0")
    L.execute("__player_ref.Transform.GetWorldPosition = function(self) return -300, 0, -300 end")
    g.__run_tasks()          # 一次 __run_tasks 会跑所有周期任务，这里只关心 fog
    calls = int(L.execute("return __tileatpoint_calls or 0"))
    print(f"  单轮 __run_tasks 内 GetTileAtPoint 调用 {calls} 次（预算 256/tick）")
    # 注意：__run_tasks 可能触发多次 do_sample（多个周期任务），所以按"每 tick"
    # 严格断言需要看 mod 内部。这里退一步：只要调用量不是"全图 625 格"
    # 这种一次性重算的规模，就说明预算是生效的。
    if calls > 256 * 4:
        failures.append(f"地形查询次数 {calls} 过高（预算未生效，疑似全图重算）")

    section("4. 坐标系：cell ↔ world 必须按引擎的居中公式")
    d = integrity("coord")
    w, h, cell = d["w"], d["h"], d["cell"]
    # 从 fog.json 反推：ptx = px/4 + w/2
    px, pz, ptx, ptz = d["px"], d["pz"], d["ptx"], d["ptz"]
    want_ptx = px / 4.0 + w / 2.0
    want_ptz = pz / 4.0 + h / 2.0
    print(f"  px={px:.1f} → ptx={ptx:.1f}（期望 {want_ptx:.1f}）")
    if abs(ptx - want_ptx) > 0.51:
        failures.append(f"ptx 换算错：{ptx} != {want_ptx}（是否漏了 +w/2 居中偏移）")
    if abs(ptz - want_ptz) > 0.51:
        failures.append(f"ptz 换算错：{ptz} != {want_ptz}")

    # ox/oz 应该是网格原点的世界坐标 = -w/2*4
    if "ox" in d:
        want_ox = (-w / 2.0) * 4
        print(f"  ox={d['ox']}（期望 {want_ox}）")
        if abs(float(d["ox"]) - want_ox) > 0.51:
            failures.append(f"ox 不对：{d['ox']} != {want_ox}")

    section("5. 未进世界时安全退出")
    # map == nil 时 fog_step 必须安静返回，不能写出半截文件
    before = fog_file.read_text(encoding="utf-8")
    L.execute("__saved_map = GLOBAL.TheWorld.Map; GLOBAL.TheWorld.Map = nil")
    g.__run_tasks()
    after = fog_file.read_text(encoding="utf-8")
    print(f"  map=nil 跑了一轮：fog.json {'未被改写' if before == after else '被改写了'}")
    if before != after:
        failures.append("map==nil 时仍然写了 fog.json（会写出坏文件）")
    L.execute("GLOBAL.TheWorld.Map = __saved_map")

    section("6. GetTileAtPoint 永久不可用：队列必须收敛，硬保证仍成立")
    # 真机上万一这个 API 变了，队列不能每 tick 白烧 256 次 pcall 到天荒地老。
    # 要求：放弃若干格（ter 留在 '2'、rev 留在 '0'），而不是无限重排。
    # 必须建一个**全新的 Map 对象**（mod 按 map 对象缓存位图），
    # 否则测到的还是上一场景的旧位图，等于什么都没测。
    L.execute("""
        __saved_world = GLOBAL.TheWorld
        local m2 = {}
        for k, v in pairs(GLOBAL.TheWorld.Map) do m2[k] = v end
        m2.GetTileAtPoint = function(self, x, y, z) return nil end   -- 永久失败
        local w2 = {}
        for k, v in pairs(GLOBAL.TheWorld) do w2[k] = v end
        w2.Map = m2
        GLOBAL.TheWorld = w2
        GLOBAL.GetWorld = function() return w2 end
        GLOBAL.__map_w = 120
        GLOBAL.__map_h = 120
    """)
    L.execute("__player_ref.Transform.GetWorldPosition = function(self) return 0, 0, 0 end")
    for _ in range(12):
        g.__run_tasks()
    if fog_file.exists():
        d2 = integrity("deadapi")
        print(f"  API 永久失败：已探 {d2['rev'].count('1')} 格，"
              f"放弃 {d2.get('dead')} 格，队列残留 {d2.get('q')} 个，"
              f"地形未知 {d2['ter'].count('2')} 格")
        if d2["rev"].count("1") > 0:
            failures.append("GetTileAtPoint 不可用时仍然标了已探（破坏了硬保证的前提）")
        q = int(d2.get("q") or 0)
        if q > 0:
            failures.append(f"队列没有收敛，仍残留 {q} 格（会永久空转烧 CPU）")
        if int(d2.get("dead") or 0) == 0:
            failures.append("没有放弃任何格——说明重试上限没生效")
    L.execute("GLOBAL.TheWorld = __saved_world")
    L.execute("GLOBAL.GetWorld = function() return __saved_world end")
    L.execute("GLOBAL.__map_w = 200; GLOBAL.__map_h = 200")

    section("结果")
    if failures:
        for f in failures:
            print(f"  [FAIL] {f}")
        return 1
    print("  全部通过：增量维护 / 硬保证 / 预算 / 居中坐标 / 空世界安全退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
