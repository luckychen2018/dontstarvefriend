"""用 mock 环境跑通 modmain.lua，在启动游戏前验证逻辑。

验证四件事:
1. modmain 能加载，注入钩子能注册
2. 环境探测不抛异常
3. 采样产出的 state.json 是合法 JSON 且字段正确
4. 下行指令能被解析并触发正确的游戏调用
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

    L = LuaRuntime(unpack_returned_tuples=True)
    g = L.globals()

    # 指令序号要清零再跑。mod 会把已执行的 seq 落到 .seqseen，
    # 上一轮跑到 seq=11，下一轮从 4 开始发的指令就会被当成旧的全部丢弃——
    # 表现是"每条指令都返回空动作"，而且看不出原因。
    for name in (".seqseen", ".seq", "cmd.json", "ack.json"):
        p = EXPERIMENTS / name
        if p.exists():
            p.unlink()
    # 上一轮残留的 ack 会让"ack.json 是否生成"的判断失真
    EXPERIMENTS.mkdir(parents=True, exist_ok=True)

    section("1. 加载 mock 环境与 modmain")
    try:
        # Mod 用 MODROOT 定位交换目录，这里让它指向 experiments/，
        # 与真实环境里 "../mods/aiprobe/" 的行为一致
        g.__modroot = str(EXPERIMENTS).replace("\\", "/") + "/"
        L.execute((ROOT / "tools" / "mock_env.lua").read_text(encoding="utf-8"))
        print("mock 环境加载成功")
    except Exception as e:
        print(f"mock 环境失败: {e}")
        return 1

    try:
        src = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
        g.__run_modmain(src)
        print("modmain.lua 加载成功（白名单沙盒）")
        # 引擎 bug 补丁必须注册成功：inventorybar 的 OnItemEquip 不判空，
        # 漏了它，每次"造完工具自动装备"都会打断 HUD 刷新 → 物品栏消失。
        # 注意 __postconstructs 是 Lua 表，没有 .get 方法，要用下标取。
        patch = g.__postconstructs["widgets/inventorybar"]
        if patch is None:
            failures.append("inventorybar 补丁没有注册")
        else:
            print("inventorybar 补丁已注册")
    except Exception as e:
        print(f"modmain 加载失败: {e}")
        failures.append("modmain 加载异常")
        return 1

    section("2. 触发环境探测")
    try:
        g.__run_game_post_init()
        printed = [str(x) for x in (g.__printed.values() or [])]
        for line in printed[-20:]:
            print(f"  {line}")
        if not any("环境探测" in p for p in printed):
            failures.append("环境探测没有输出")
    except Exception as e:
        print(f"环境探测抛异常: {e}")
        failures.append(f"环境探测异常: {e}")

    section("3. 触发玩家注入与采样")
    # 先清空历史指令，否则这一轮任务循环会提前消费掉旧 cmd.json，
    # 导致后面按 seq 递增写入的指令被判为重复。
    (EXPERIMENTS / "cmd.json").write_text("", encoding="utf-8")
    if (EXPERIMENTS / "ack.json").exists():
        (EXPERIMENTS / "ack.json").unlink()
    try:
        g.__run_player_post_init()
        g.__run_tasks()
    except Exception as e:
        print(f"采样抛异常: {e}")
        failures.append(f"采样异常: {e}")

    state_file = EXPERIMENTS / "state.json"
    if not state_file.exists():
        failures.append("state.json 没有生成")
        print("state.json 未生成")
    else:
        raw = state_file.read_text(encoding="utf-8", errors="replace")
        print(f"state.json 大小 {len(raw)} 字节")
        try:
            data = json.loads(raw)
            print("JSON 解析成功")
            p = data.get("player", {})
            w = data.get("world", {})
            print(f"  角色 {p.get('prefab')} 坐标 ({p.get('x')}, {p.get('z')})")
            print(f"  血量 {p.get('health')}/{p.get('health_max')} 饥饿 {p.get('hunger')} 精神 {p.get('sanity')}")
            print(f"  手持 {p.get('equipped')} 背包 {p.get('inventory')}")
            print(f"  第 {w.get('day')} 天 {w.get('phase')} {w.get('season')} 倍率 {w.get('time_scale')}")
            print(f"  实体 {len(data.get('entities', []))} 个:")
            for e in data.get("entities", []):
                print(f"     {e.get('prefab'):<12} d={e.get('dist')} caps={e.get('caps')}")

            if p.get("health") != 150:
                failures.append(f"血量字段异常: {p.get('health')}")
            if p.get("equipped") != "axe":
                failures.append(f"手持字段异常: {p.get('equipped')}")
            if len(data.get("entities", [])) == 0:
                failures.append("实体列表为空")
        except json.JSONDecodeError as e:
            failures.append(f"state.json 不是合法 JSON: {e}")
            print(f"JSON 解析失败: {e}\n原文前 300 字:\n{raw[:300]}")

    section("4. 测试下行指令通道")
    cmd_file = EXPERIMENTS / "cmd.json"
    ack_file = EXPERIMENTS / "ack.json"
    L.execute("__pushed_actions = {}")
    if ack_file.exists():
        ack_file.unlink()

    # 4a 走路指令
    cmd_file.write_text("seq=1\ncmd=goto\nx=8.5\nz=-3.25\n", encoding="utf-8")
    try:
        g.__run_tasks()
        pushed = g.__pushed_actions
        items = [dict(v) for v in (pushed.values() or [])] if pushed else []
        print(f"  执行后记录的动作: {items}")
        if not any(i.get("kind") == "goto" for i in items):
            failures.append("goto 指令没有触发 WALKTO/GoToPoint")
        if ack_file.exists():
            print(f"  ack: {ack_file.read_text(encoding='utf-8').strip()!r}")
        else:
            failures.append("ack.json 没有生成")
    except Exception as e:
        print(f"goto 测试异常: {e}")
        failures.append(f"goto 测试异常: {e}")

    # 4b 砍树指令
    cmd_file.write_text("seq=2\ncmd=chop\nradius=12\n", encoding="utf-8")
    try:
        g.__run_tasks()
        pushed = g.__pushed_actions
        items = [dict(v) for v in (pushed.values() or [])] if pushed else []
        print(f"  执行后记录的动作: {items}")
        if not any(i.get("kind") == "push_action" and i.get("action") == "CHOP" for i in items):
            failures.append("chop 指令没有触发带寻路的 CHOP 动作")
    except Exception as e:
        print(f"chop 测试异常: {e}")
        failures.append(f"chop 测试异常: {e}")

    # 4c 重复 seq 应被忽略
    # 砍树是异步连挥：先把排队的挥斧任务跑完（workleft 到 0 自然收尾），
    # 否则挥斧的后续动作会被误判成"重复 seq 被执行"。
    for _ in range(12):
        g.__run_tasks()
    before = len([v for v in (g.__pushed_actions.values() or [])]) if g.__pushed_actions else 0
    cmd_file.write_text("seq=2\ncmd=chop\nradius=12\n", encoding="utf-8")
    g.__run_tasks()
    after = len([v for v in (g.__pushed_actions.values() or [])]) if g.__pushed_actions else 0
    print(f"  重复 seq 前后动作数: {before} -> {after}")
    if after != before:
        failures.append("重复 seq 被执行了两次")

    # 4d 时钟指令必须**被拒绝**：改游戏速度是玩家做不到的事，属于作弊。
    # 这条断言守着规则边界——谁要是哪天又把 timescale 加回来，测试立刻红。
    cmd_file.write_text("seq=3\ncmd=timescale\nv=0.5\n", encoding="utf-8")
    g.__run_tasks()
    ts = g.__time_scale
    print(f"  timescale 之后 __time_scale = {ts}（应保持 1.0）")
    if abs(float(ts) - 1.0) > 0.01:
        failures.append(f"timescale 指令仍然生效（{ts}）——这是作弊能力，应已移除")

    def run_cmd(seq: int, body: str) -> list[dict]:
        L.execute("__pushed_actions = {}")
        cmd_file.write_text(f"seq={seq}\n{body}\n", encoding="utf-8")
        g.__run_tasks()
        pushed = g.__pushed_actions
        out = [dict(v) for v in (pushed.values() or [])] if pushed else []
        ack = ack_file.read_text(encoding="utf-8").strip() if ack_file.exists() else ""
        print(f"  [{body.splitlines()[0]}] -> {out}")
        if ack:
            detail = [ln for ln in ack.splitlines() if ln.startswith(("result=", "detail="))]
            print(f"    ack: {' | '.join(detail)}")
        return out

    section("5. 语义动作：捡草 / 捡树枝 / 生火 / 做饭")
    # 5a 采草：应识别为"草丛→cutgrass"，并跳过已经采空的那丛
    acts = run_cmd(4, "cmd=gather\nkind=grass")
    if not any(a.get("action") == "PICK" and a.get("target") == "grass" for a in acts):
        failures.append("gather grass 没有对草丛下发 PICK")

    # 5b 采树枝
    acts = run_cmd(5, "cmd=gather\nkind=twigs")
    if not any(a.get("action") == "PICK" and a.get("target") == "sapling" for a in acts):
        failures.append("gather twigs 没有对树苗下发 PICK")

    # 5c 捡地上的树枝：应走 PICKUP，而不是 PICK
    acts = run_cmd(6, "cmd=pickup\nkind=twigs")
    if not any(a.get("action") == "PICKUP" for a in acts):
        failures.append("pickup 没有触发 PICKUP")

    # 5d 生火：材料够（cutgrass x3 + log x2）时应进入建造流程
    acts = run_cmd(7, "cmd=craft\nname=campfire")
    if not any(a.get("kind") == "craft" and a.get("name") == "campfire" for a in acts):
        failures.append("craft campfire 没有触发建造")

    # 5e 缺料时应明确报错，而不是静默失败
    acts = run_cmd(8, "cmd=craft\nname=axe")
    if acts:
        failures.append("craft 未知配方时不该产生动作")

    # 5f 做饭：应把背包里的浆果作为 invobject 传给 COOK，目标是火堆
    acts = run_cmd(9, "cmd=cook\nkind=berries")
    if not any(a.get("action") == "COOK" and a.get("target") == "campfire"
               and a.get("invobject") == "berries" for a in acts):
        failures.append("cook 没有把浆果放到火堆上")

    # 5g 吃东西
    acts = run_cmd(10, "cmd=eat\nkind=berries")
    if not any(a.get("action") == "EAT" for a in acts):
        failures.append("eat 没有触发 EAT")

    # 5h 装备
    acts = run_cmd(11, "cmd=equip\nname=axe")
    if not any(a.get("kind") == "equip" and a.get("item") == "axe" for a in acts):
        failures.append("equip 没有装备斧头")

    # 5i 回归：草有 edible 组件但属于 ROUGHAGE，绝不能当饭吃。
    # 真机上它连吃二十多次草，把做火把的材料全吃了。
    # 序号必须排在后面：mod 只执行比 last_seq 大的指令，序号乱序会被静默丢弃。
    acts = run_cmd(13, "cmd=eat\nkind=cutgrass")
    if any(a.get("action") == "EAT" for a in acts):
        failures.append("吃草没有被拦住（ROUGHAGE 过滤失效）")

    # 5j 「停止」必须真的取消动作。
    # 这条守着用户报过的现象：按了停止，人物还在砍树/走路。
    # 只杀进程是不够的——连挥是 mod 侧自己排的，走位是引擎已经接下的动作。
    before = int(g.__cleared or 0)
    acts = run_cmd(14, "cmd=stop")
    after = int(g.__cleared or 0)
    print(f"  stop 前后 ClearBufferedAction 次数: {before} -> {after}")
    if after <= before:
        failures.append("stop 没有取消当前动作（ClearBufferedAction 未被调用）")

    section("6. HUD 自愈：物品栏被隐藏 + 槽位为空")
    # "背包栏不见了"有三个成因，混在一起很难猜：Lua 层被 Hide / 引擎实体被 Hide /
    # 槽位压根没建。这里把后两种做成初始状态，验证两条修复路径：
    #   6a 进世界时自动体检（attach_player 排的 2 秒任务）
    #   6b 已经坏了之后的 rehud 手动修复
    def hud_state() -> tuple:
        return (
            L.execute("return __hud_inv.shown"),
            L.execute("local n = 0 for _ in pairs(__hud_inv.inv) do n = n + 1 end return n"),
            int(L.execute("return __hud_rebuilds") or 0),
        )

    # --- 6a 自动体检已经跑过（前面的 __run_tasks 会触发它） ---
    shown0, slots0, reb0 = hud_state()
    print(f"  进世界自检后：shown={shown0} slots={slots0} rebuilds={reb0}")
    if not shown0:
        failures.append("进世界自检没把物品栏 Show 回来")
    if slots0 == 0:
        failures.append("进世界自检没重建槽位")
    if reb0 < 1:
        failures.append("进世界自检没调用 Rebuild")

    # --- 6b 把 HUD 重新弄坏，验证 rehud 能修 ---
    L.execute("""
        __hud_inv.shown = false
        __hud_inv.inv = {}
        __hud_inv.equip = {}
        __hud_inv.toprow = nil
        __hud_inv.inst.entity.IsVisible = function() return false end
    """)
    shown_b, slots_b, reb_b = hud_state()
    print(f"  人为弄坏后：shown={shown_b} slots={slots_b}")

    run_cmd(15, "cmd=rehud")
    ack_txt = ack_file.read_text(encoding="utf-8") if ack_file.exists() else ""
    detail = next((ln for ln in ack_txt.splitlines() if ln.startswith("detail=")), "")
    shown1, slots1, reb1 = hud_state()
    print(f"  rehud 后：shown={shown1} slots={slots1} rebuilds={reb1}")
    print(f"    {detail}")
    if not shown1:
        failures.append("rehud 没把物品栏 Show 回来")
    if slots1 == 0:
        failures.append("rehud 没重建槽位（Rebuild 未生效）")
    if reb1 <= reb_b:
        failures.append("rehud 没调用 Rebuild")
    if "rebuild" not in detail:
        failures.append(f"rehud 回执里没报告 rebuild，实际：{detail}")

    # --- 6c hud 只体检，不许动手 ---
    run_cmd(16, "cmd=hud")
    _, _, reb2 = hud_state()
    if reb2 != reb1:
        failures.append(f"hud（只体检）改动了 HUD：Rebuild 从 {reb1} 涨到 {reb2}")

    section("7. 死亡后开下一局：走重试流程，不手写 worldgen")
    # 之前 newgame 用 StartSurvivalMode({}) 传空表，把世界生成参数弄坏、worldgen 崩。
    # 现在必须走游戏死亡屏「重试」按钮那条路：DeleteSlot(save_options=true) 保留
    # 角色/DLC/世界设置，再 StartNextInstance(LOAD_SLOT) 重新生成。
    run_cmd(17, "cmd=newgame")
    ng = g.__newgame
    if ng.deleteslot_calls != 1:
        failures.append(f"newgame 没调用 DeleteSlot（调了 {ng.deleteslot_calls} 次）")
    if ng.deleteslot_save_options is not True:
        failures.append(f"DeleteSlot 的 save_options 应为 true（保留世界设置），实际 {ng.deleteslot_save_options}")
    sp = ng.startnext_params
    if not sp or sp.reset_action != 1:
        failures.append(f"StartNextInstance 应传 reset_action=LOAD_SLOT(1)，实际 {sp}")
    if not sp or sp.save_slot != 1:
        failures.append(f"StartNextInstance 应传 save_slot=1，实际 {sp}")
    print(f"    newgame -> DeleteSlot x{ng.deleteslot_calls} save_options={ng.deleteslot_save_options} "
          f"StartNextInstance({sp.reset_action if sp else '?'},{sp.save_slot if sp else '?'})")

    section("8. 迷雾位图 v2（fog.json）")
    # 这一段守着上一轮最严重的失败：fog_api 依赖单机版不存在的 map:IsExplored，
    # 于是 fog.json 从未生成过，整条迷雾导航是死代码、没人发现。
    # 现在必须真的落盘，且硬保证 rev=='1' ⟹ ter!='2' 不能被破坏。
    fog_file = EXPERIMENTS / "fog.json"
    mapapi_file = EXPERIMENTS / "mapapi.json"
    if not fog_file.exists():
        failures.append("fog.json 没有生成（迷雾位图又变成死代码了）")
    else:
        try:
            fd = json.loads(fog_file.read_text(encoding="utf-8"))
            rev, ter = fd.get("rev") or "", fd.get("ter") or ""
            gw, gh = int(fd.get("gw") or 0), int(fd.get("gh") or 0)
            print(f"  fog.json {len(rev)}B rev / {len(ter)}B ter  gw={gw} gh={gh} "
                  f"cell={fd.get('cell')} w={fd.get('w')} h={fd.get('h')} src={fd.get('src')}")
            print(f"  rev[:100] = {rev[:100]}")
            print(f"  ter[:100] = {ter[:100]}")

            if fd.get("ver") != 2:
                failures.append(f"fog.json ver 应为 2，实际 {fd.get('ver')}")
            if fd.get("ok") is not True:
                failures.append("fog.json ok 应为 true")
            if fd.get("cell") != 8:
                failures.append(f"cell 应为 8，实际 {fd.get('cell')}")
            # w/h 必须写出来：Python 侧靠它做"地图以中心为原点"的换算，
            # 不给就等于把居中 bug 又还给上层。
            if not fd.get("w") or not fd.get("h"):
                failures.append(f"fog.json 缺 w/h（坐标居中换算的必要输入）：{fd.get('w')},{fd.get('h')}")
            if gw <= 0 or gh <= 0:
                failures.append(f"gw/gh 非法：{gw}×{gh}")
            if len(rev) != gw * gh:
                failures.append(f"rev 长度 {len(rev)} != gw*gh {gw * gh}")
            if len(ter) != gw * gh:
                failures.append(f"ter 长度 {len(ter)} != gw*gh {gw * gh}")
            if set(rev) - {"0", "1"}:
                failures.append(f"rev 含非法字符：{sorted(set(rev) - {'0', '1'})}")
            if set(ter) - {"0", "1", "2"}:
                failures.append(f"ter 含非法字符：{sorted(set(ter) - {'0', '1', '2'})}")

            # ★ 硬保证：已探 ⟹ 有地形
            bad = [i for i in range(min(len(rev), len(ter))) if rev[i] == "1" and ter[i] == "2"]
            print(f"  已探 {rev.count('1')} 格，地形已知 {len(ter) - ter.count('2')} 格，"
                  f"违反硬保证 {len(bad)} 格")
            if bad:
                failures.append(f"违反硬保证 rev=='1' ⟹ ter!='2'：{len(bad)} 格，"
                                f"首个 idx={bad[0]}")

            # 位图不能是空的：一格格都没标等于没工作
            if rev.count("1") == 0:
                failures.append("rev 里一个 '1' 都没有（位图没被维护）")

            # 玩家脚下必然已探明
            if gw > 0 and gh > 0:
                ci = (gh // 2) * gw + gw // 2
                if ci < len(rev) and rev[ci] != "1":
                    failures.append(f"玩家所在 cell（中心 {ci}）没有被标为已探明")
                if ci < len(ter) and ter[ci] == "2":
                    failures.append(f"玩家所在 cell（中心 {ci}）地形未知")
        except json.JSONDecodeError as e:
            failures.append(f"fog.json 不是合法 JSON: {e}")

    # mapapi.json：探测结论必须留档，用来解释 src 到底是"引擎给的"还是"自建"
    if not mapapi_file.exists():
        failures.append("mapapi.json 没有生成（探测结论没有留档）")
    else:
        try:
            md = json.loads(mapapi_file.read_text(encoding="utf-8"))
            print(f"  探测：TileVisited={md.get('tv_sig')} 签名，"
                  f"GetNumVisitedTiles={md.get('num_visited')}，src={md.get('src')}")
            print(f"    tv_here={md.get('tv_here')} tv_far={md.get('tv_far')}")
            if md.get("map_ok") is not True:
                failures.append("mapapi.json 报告 map 不可用")
            # 这个 mock 里 TileVisited(x,z) 是可用的，探测应当认出来；
            # 若探测逻辑坏了（比如判准写错），这里会红。
            if md.get("tv_sig") != "xy":
                failures.append(f"TileVisited 签名探测错了：{md.get('tv_sig')}（应为 xy）")
            if "IsExplored" not in (md.get("absent") or []):
                failures.append("mapapi.json 应记录 IsExplored 不存在（这是旧实现的死因）")
        except json.JSONDecodeError as e:
            failures.append(f"mapapi.json 不是合法 JSON: {e}")

    # 合规：绝不能调 VisitTile / ResetVisited（写操作，违反 docs/rules.md）
    src_txt = (ROOT / "probe" / "modmain.lua").read_text(encoding="utf-8")
    for banned in ("ResetVisited(", "VisitTile("):
        if banned in src_txt:
            failures.append(f"modmain.lua 出现写操作 {banned}——违反规则边界（只读）")

    section("结果")
    if failures:
        for f in failures:
            print(f"  [FAIL] {f}")
        return 1
    print("  全部通过：感知、动作、时钟三条链路在 mock 环境下均可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
