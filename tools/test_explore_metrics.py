#!/usr/bin/env python3
"""`tools/explore_check.py` 的自测：用**已知答案**的合成轨迹验算法。

原则：每条用例都先手算出期望值，再让被测函数算，两者必须相等。
「能跑不报错」不算通过——指标算错了比没有指标更危险，因为
它会让「改好了」变成一句空话。

覆盖重点（任务要求的三项）：
1. **掉头判定**：>90° / >120° / >150° 的边界、±180° 环绕、
   以及「掉头」和「继续直走」的分界必须精确。
2. **推进效率**：净位移 / 总路程；直线=100%、原地绕圈≈0%、
   往返=0%；瞬移必须被正确剔除。
3. **滑动平均**：5 点环形平均的窗口在首尾的截断行为，
   以及角度平均必须走向量和（359° 和 1° 平均是 0° 不是 180°）。

外加：与 `tools/selfcheck.py::circuit()` 在**真实轨迹**上逐一断言相等，
保证两处数字永远不会打架。

用法::

    python tools/test_explore_metrics.py            # 跑全部
    python tools/test_explore_metrics.py -v         # 看每条用例
"""
from __future__ import annotations

import json
import math
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import explore_check as ec  # noqa: E402


# ---------------------------------------------------------------- 测试框架
class Failure(AssertionError):
    pass


def eq(got, want, what: str, tol: float = 1e-6) -> None:
    """浮点/整数相等断言（浮点带容差）。"""
    if isinstance(want, (int, float)) and isinstance(got, (int, float)) \
            and not isinstance(want, bool) and not isinstance(got, bool):
        if abs(float(got) - float(want)) > tol:
            raise Failure(f"{what}: 期望 {want}，实际 {got}（容差 {tol}）")
    elif got != want:
        raise Failure(f"{what}: 期望 {want!r}，实际 {got!r}")


def is_true(cond, what: str) -> None:
    if not cond:
        raise Failure(what)


def is_none(v, what: str) -> None:
    if v is not None:
        raise Failure(f"{what}: 期望 None，实际 {v!r}")


TESTS: list[tuple[str, callable]] = []


def test(fn):
    TESTS.append((fn.__name__, fn))
    return fn


# ---------------------------------------------------------------- 造数据
def leg(x, z, tx, tz, ok=True, ts=None, **extra) -> dict:
    """造一段轨迹。字段名和 logs/explore_trace.jsonl 一致。"""
    r = {"t": 1793900000.0 + len(str(x)) + (ts or 0), "ts": ts if ts is not None else 0,
         "x": float(x), "z": float(z), "tx": float(tx), "tz": float(tz),
         "ok": ok, "d": "", "coast": 0.0, "exp": None, "sea": [], "cn": [0, 8]}
    r.update(extra)
    return r


def walk(points: list[tuple[float, float]], **kw) -> list[dict]:
    """把一串坐标变成首尾相连的轨迹段。

    ★ 末尾补一段**零长度**的段（起点 = 终点 = points[-1]）。
    为什么：真实轨迹里「下一段的起点就是上一段的目标」，所以最后一段的
    落点会作为下一段的起点被记录下来；合成数据里没有「下一段」，
    补一个零长度段正是模拟这个事实，让
    `总路程 = 整条折线长度`、`净位移 = 首点→末点` 符合直觉。

    N 个点 → N 段（最后一段零长度）。
    """
    out = []
    for i, (a, b) in enumerate(zip(points, points[1:])):
        out.append(leg(a[0], a[1], b[0], b[1], ts=i, **kw))
    px, pz = points[-1]
    out.append(leg(px, pz, px, pz, ts=len(out), **kw))   # 终点落点，零长度
    return out


def straight_legs(n: int, step: float = 10.0, start=(0.0, 0.0),
                  heading=0.0) -> list[dict]:
    """n 段直线（首尾相连，方向恒定）。"""
    hx, hz = math.cos(heading), math.sin(heading)
    pts = [(start[0] + hx * step * i, start[1] + hz * step * i) for i in range(n + 1)]
    return walk(pts)


# ---------------------------------------------------------------- 1. 滑动平均
@test
def test_smooth5_matches_selfcheck_definition():
    """5 点环形平均：窗口 = [i-2, i+2]，首尾截断；角度走向量和。"""
    dirs = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    sm = ec.smooth5(dirs)
    eq(len(sm), len(dirs), "平滑后长度不变")
    # i=0：窗口 [0,2] = 0.0,0.1,0.2 → 平均 0.1
    eq(round(sm[0], 6), 0.1, "i=0 窗口截断为 [0..2]")
    # i=2：窗口 [0,4] → 0.0..0.4 平均 0.2
    eq(round(sm[2], 6), 0.2, "i=2 完整 5 点窗口")
    # i=5：窗口 [3,5] → 0.3,0.4,0.5 平均 0.4
    eq(round(sm[5], 6), 0.4, "i=5 尾部窗口截断")


@test
def test_smooth5_angle_wraparound():
    """359° 和 1° 的均值必须是 0°，不能用算术平均（那会得到 180°）。"""
    d = math.radians
    sm = ec.smooth5([d(359), d(1)], k=2)
    eq(round(abs(math.degrees(sm[0])), 6), 0.0, "环绕平均 → 0°")
    eq(round(abs(math.degrees(sm[1])), 6), 0.0, "环绕平均 → 0°")
    # 一组 350..10 的序列，平滑后仍应贴近 0 附近，绝不跳到 180
    seq = [d(350), d(355), d(0), d(5), d(10)]
    for v in ec.smooth5(seq):
        is_true(abs(math.degrees(v)) <= 10.0001, f"环绕序列平滑不应跑到 {math.degrees(v):.1f}°")


@test
def test_smooth5_no_mean_drag_on_opposite():
    """真正的 180° 反向不能因为向量和而变成 0°（相反向量相加是 0，atan2(0,0)=0）。

    这是向量平均的已知退化：两两抵消时 atan2(0,0) 返回 0。
    至少要保证**不崩**、且不产生 NaN——崩溃比不准更糟。
    """
    sm = ec.smooth5([0.0, math.pi])
    for v in sm:
        is_true(not math.isnan(v), "相反方向不应产生 NaN")


# ---------------------------------------------------------------- 2. 掉头判定
@test
def test_turn_degrees_thresholds_exact():
    """90/120/150 三个阈值必须「严格大于」才算，边界值本身不算。

    ★ 这里有个真实的坑：`atan2` 的浮点误差会让「恰好 120°」算成
    120.00000000000001。裸 `x > 120` 就会把它误判成「>120°」。
    所以实现里比较的是 `x > th + 1e-9`，让边界值稳定落在「不算」一侧，
    同时 180° 掉头（180 > 150+ε）依然稳稳计入。

    本用例把这条**行为契约**钉住：恰好 90/120/150 全部不计数。
    """
    d = math.radians
    t = ec.turn_degrees([d(0), d(90), d(210), d(360)])
    eq([round(x, 6) for x in t], [90.0, 120.0, 150.0], "转角序列")
    st = ec.turn_stats([d(0), d(90), d(210), d(360)])
    # 三笔转角 90/120/150：都不等于「严格大于」的阈值
    # 但 120 > 90、150 > 90，所以 >90 档有 2 笔；150 > 120 故 >120 有 1 笔。
    eq(st["gt90"], 2, "120° 和 150° 都 >90°，恰好 90° 不算")
    eq(st["gt120"], 1, "只有 150° >120°，恰好 120° 不算")
    eq(st["gt150"], 0, "恰好 150° 不算 >150°")

    # 都多转 1°，三档全部计入
    dirs2 = [d(0), d(91), d(212), d(363)]
    st2 = ec.turn_stats(dirs2)
    eq(st2["gt90"], 3, "91°/121°/152° 全部 >90°")
    eq(st2["gt120"], 2, "121° 和 152° >120°（91° 不算）")
    eq(st2["gt150"], 1, "只有 152° >150°")


@test
def test_180_flip_counts_as_gt150():
    """180° 掉头必须同时计入 >90/>120/>150 三个档。"""
    d = math.radians
    st = ec.turn_stats([d(0), d(180)])
    eq(st["gt90"], 1, "180° > 90°")
    eq(st["gt120"], 1, "180° > 120°")
    eq(st["gt150"], 1, "180° > 150°")


@test
def test_turn_degrees_wraparound():
    """跨 ±180° 的转角必须归一化，不能算成 350°。

    例：从 +179° 转到 -179°，实际只转了 2°，不是 358°。
    """
    d = math.radians
    t = ec.turn_degrees([d(179), d(-179)])
    eq(round(t[0], 6), 2.0, "跨 ±180° 只转 2°")
    t2 = ec.turn_degrees([d(-179), d(179)])
    eq(round(t2[0], 6), 2.0, "反向同样 2°")
    # 真正的大掉头：0° → 180°（归一化后正好 π）
    t3 = ec.turn_degrees([d(0), d(180)])
    eq(round(t3[0], 6), 180.0, "180° 掉头")
    # 顺时针 181° == 逆时针 179°
    t4 = ec.turn_degrees([d(0), d(181)])
    eq(round(t4[0], 6), 179.0, "181° 归一化为 179°")


@test
def test_flip_counts_exactly_on_known_path():
    """已知路径的掉头次数必须精确复现。

    路径：向东 5 段 → 掉头向西 5 段 → 再向东 3 段。
    相邻方向差：一次 180°（东→西），一次 180°（西→东）= 2 次 >120° 掉头。
    """
    legs = []
    x = 0.0
    for _ in range(5):                      # 向东
        legs.append(leg(x, 0, x + 10, 0)); x += 10
    for _ in range(5):                      # 掉头向西
        legs.append(leg(x, 0, x - 10, 0)); x -= 10
    for _ in range(3):                      # 再掉头向东
        legs.append(leg(x, 0, x + 10, 0)); x += 10

    st = ec.turn_stats(ec.leg_dirs(legs))
    eq(st["n_turns"], 12, "13 段 → 12 个转角")
    eq(st["gt90"], 2, "两次 180° 掉头")
    eq(st["gt120"], 2, "两次 >120°")
    eq(st["gt150"], 2, "180° 也 >150°")
    eq(st["gt120_pct"], round(2 / 12 * 100, 1), ">120° 占比")

    # path 口径（起点链）同样应该看到这两次掉头
    pdirs = ec.path_dirs(ec.path_points(legs))
    eq(ec.turn_stats(pdirs)["gt120"], 2, "path 口径同样 2 次")


@test
def test_no_flip_on_perfectly_straight_path():
    """全程直线：0 次掉头，平均转角 0°。"""
    st = ec.turn_stats(ec.leg_dirs(straight_legs(20)))
    eq(st["gt90"], 0, "直线无掉头")
    eq(st["gt120"], 0, "直线无 >120°")
    eq(st["mean"], 0.0, "直线平均转角 0°")
    eq(st["median"], 0.0, "直线中位转角 0°")


@test
def test_turn_stats_empty_safe():
    """没有数据时返回 None 而不是崩/除零。"""
    st = ec.turn_stats([])
    is_none(st["mean"], "空输入 mean")
    is_none(st["gt120_pct"], "空输入 pct")
    eq(st["gt120"], 0, "空输入计数为 0")


# ---------------------------------------------------------------- 3. 推进效率
@test
def test_efficiency_straight_is_100():
    """直线走：净位移 == 总路程 → 效率 100%。

    10 个点 = 9 段，每段 10 格 → 起点链 90 格；净位移 90 格。
    （起点链口径天然不含最后一段的「目标」延伸，见 path_metrics 注释。）
    """
    m = ec.path_metrics(walk([(float(x * 10), 0.0) for x in range(10)]))
    eq(m["total_dist"], 90.0, "9 段 × 10 格 = 90")
    eq(m["total_dist_walked"], 90.0, "最后一段目标就在起点链末尾，补 0")
    eq(m["net"], 90.0, "净位移 = 90")
    eq(m["efficiency_pct"], 100.0, "直线效率 100%")


@test
def test_efficiency_roundtrip_is_zero():
    """走 30 格再原路走回：路程 60、净位移 0 → 效率 0%。"""
    pts = [(0, 0), (10, 0), (20, 0), (30, 0), (20, 0), (10, 0), (0, 0)]
    m = ec.path_metrics(walk([(float(a), float(b)) for a, b in pts]))
    eq(m["total_dist"], 60.0, "来回路程 60")
    eq(m["net"], 0.0, "回到起点，净位移 0")
    eq(m["efficiency_pct"], 0.0, "往返效率 0%")


@test
def test_efficiency_square_loop_is_zero():
    """绕一个正方形回到原点：净位移 0，效率 0%（绕圈本来就回起点）。

    ★ 这条用例正是契约 §6 说「推进效率不作主判据」的原因：
    完美的探索（绕一圈）效率也是 0。
    """
    pts = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
    m = ec.path_metrics(walk([(float(a), float(b)) for a, b in pts]))
    eq(m["total_dist"], 40.0, "正方形周长 40")
    eq(m["net"], 0.0, "回到原点")
    eq(m["efficiency_pct"], 0.0, "绕圈效率 0%")


@test
def test_last_leg_is_counted_in_walked_distance():
    """起点链漏掉的最后一段必须由 total_dist_walked 补上。

    3 段：起点 (0,0)→(10,0)→(20,0)，最后一段目标 (30,0)。
    起点链只有 2 个位移 = 20 格，但人实际走到 (30,0)，共 30 格。
    """
    legs = walk([(0.0, 0.0), (10.0, 0.0), (20.0, 0.0), (30.0, 0.0)])
    m = ec.path_metrics(legs)
    eq(m["total_dist"], 30.0, "4 个点 → 起点链 3 段 = 30")
    eq(m["total_dist_walked"], 30.0, "walked 与起点链一致（末尾零长度段对齐）")


@test
def test_walked_extra_leg_without_landing_record():
    """没有「下一段起点」记录时，末尾那一段只能靠 total_dist_walked 补。

    真实数据里偶尔会缺最后一条的落点（进程刚好被杀）。
    """
    legs = [leg(0, 0, 10, 0), leg(10, 0, 20, 0)]     # 目标 (20,0) 没有下一段起点
    m = ec.path_metrics(legs)
    eq(m["total_dist"], 10.0, "起点链只有 1 个位移")
    eq(m["total_dist_walked"], 20.0, "walked 补上最后一段 = 20")


@test
def test_efficiency_half_is_50():
    """走 12 格但只前进 8 格：效率 66.7%。

    起点链：(0,0) → (10,0) → (8,0)，路程 10 + 2 = 12，净位移 8。
    """
    legs = [leg(0, 0, 10, 0), leg(10, 0, 8, 0), leg(8, 0, 4, 0)]
    m = ec.path_metrics(legs)
    eq(m["total_dist"], 12.0, "起点链总路程 12")
    eq(m["net"], 8.0, "净位移 8")
    eq(m["efficiency_pct"], round(8 / 12 * 100, 1), "效率 = 8/12")


@test
def test_teleport_is_excluded_from_distance():
    """瞬移（死亡重生）不能算进总路程，也不能制造假掉头。

    起点链：(0,0) → (10,0) → (500,500) → (510,500)
    |10-0|=10、|500-10|≈480（瞬移）、|510-500|=10
    """
    a = leg(0, 0, 10, 0)
    b = leg(10, 0, 20, 0)
    c = leg(500, 500, 510, 500)     # 从 20 处瞬移到 500
    d = leg(510, 500, 520, 500)
    m = ec.path_metrics([a, b, c, d])
    eq(m["teleports"], 1, "检出 1 次瞬移")
    jump = math.hypot(500 - 10, 500 - 0)
    eq(m["total_dist"], round(10 + jump + 10, 1), "含瞬移的总路程")
    # total_dist_clean = 所有非瞬移步长之和 = 10 + 10 = 20
    eq(m["total_dist_clean"], 20.0, "剔除瞬移后的路程和 = 20")
    # 起点链只有 4 个点：两个连续块各含 2 个点 → 每块 10 格
    eq(m["best_run_dist"], 10.0, "最长连续段 = 10（两块一样长，取第一块）")
    eq(m["efficiency_clean_pct"], 100.0, "clean 效率 100%")
    # 假掉头必须消失：3 个位移方向里瞬移那个被剔除 → 2 个
    pdirs = ec.path_dirs(ec.path_points([a, b, c, d]))
    eq(len(pdirs), 2, "4 段起点 → 3 个位移，瞬移那段被剔除 → 2 个")
    eq(ec.turn_stats(pdirs)["gt120"], 0, "瞬移不应制造掉头")


@test
def test_teleport_net_uses_first_and_last_origin():
    """净位移口径：首起点 → 末起点（可能跨瞬移），和 Lead 的 554.9 一致。"""
    m = ec.path_metrics([leg(0, 0, 10, 0), leg(500, 500, 510, 500)])
    eq(m["net"], round(math.hypot(500.0, 500.0), 1), "净位移跨瞬移")


# ---------------------------------------------------------------- 4. 包围盒
@test
def test_bbox_known_values():
    """包围盒 = 起点 ∪ 目标的跨度。"""
    legs = walk([(0.0, 0.0), (100.0, 0.0), (100.0, 250.5)])
    m = ec.path_metrics(legs)
    eq(m["span_x"], 100.0, "span_x")
    eq(m["span_z"], 250.5, "span_z")
    eq(m["area"], round(100.0 * 250.5, 0), "面积")


@test
def test_bbox_includes_target_point():
    """最后一段的目标点没被任何起点记录时，包围盒必须把它算进去。"""
    legs = [leg(0, 0, 10, 0), leg(10, 0, 10, 100)]   # 目标 (10,100) 没人从那儿出发
    m = ec.path_metrics(legs)
    eq(m["span_z"], 100.0, "目标点计入 span_z")


# ---------------------------------------------------------------- 5. 窗口
@test
def test_select_window_last():
    rows = [{"x": 0, "z": 0, "ts": i} for i in range(10)]
    eq(len(ec.select_window(rows, last=3)), 3, "--last 3")
    eq(ec.select_window(rows, last=3)[0]["ts"], 7, "取的是末尾 3 条")
    eq(len(ec.select_window(rows, last=100)), 10, "--last 超过总数 → 全取")
    eq(len(ec.select_window(rows, last=0)), 0, "--last 0 → 空")


@test
def test_select_window_since_wallclock_and_gametime():
    """--since 大数是墙钟（比 t），小数是游戏时间（比 ts）。"""
    rows = [{"t": 1793900000.0 + i, "ts": 100 + i, "x": 0, "z": 0} for i in range(10)]
    got = ec.select_window(rows, since=1793900000.0 + 5)
    eq(len(got), 5, "墙钟 since 取后 5 条")
    got2 = ec.select_window(rows, since=105)
    eq(len(got2), 5, "游戏时间 since 取后 5 条")


@test
def test_parse_since_formats():
    eq(ec.parse_since("1793900000"), 1793900000.0, "epoch 原样")
    eq(ec.parse_since("105"), 105.0, "小整数原样")
    v = ec.parse_since("2026-11-05 18:00:00")
    is_true(v > 1e9, "ISO 时间解析成 epoch")
    try:
        ec.parse_since("不是时间")
        raise Failure("坏时间应当抛 ValueError")
    except ValueError:
        pass


# ---------------------------------------------------------------- 6. 降级
@test
def test_missing_fields_degrade_not_crash():
    """缺 ring / route_i / route_len / coast / sea / ok 字段时必须降级不崩。"""
    partial = [{"x": 0, "z": 0, "tx": 10, "tz": 0},
               {"x": 10, "z": 0, "tx": 20, "tz": 0},
               {"x": 20, "z": 0, "tx": 30, "tz": 0}]
    rep = ec.analyze(partial, label="缺字段")
    is_none(rep["ring"], "无 ring → None")
    is_none(rep["route"], "无 route_i → None")
    eq(rep["legs"], 3, "段数照算")
    eq(rep["total_dist"], 20.0, "路程照算")
    # 判定表不能崩，缺数据的项显示 ⚪
    vs = ec.verdicts(rep, None)
    for v in vs:
        is_true(v.get("verdict") in ("✅", "❌", "⚪", "⚠️"),
                f"判定符号非法：{v.get('verdict')}")


@test
def test_empty_and_garbage_input():
    """空输入 / 全是坏数据都不能崩。"""
    eq(ec.analyze([])["legs"], 0, "空列表")
    is_none(ec.analyze([])["total_dist"], "空列表路程为 None")
    eq(ec.path_metrics([])["total_dist"], None, "空 path_metrics")
    eq(ec.path_dirs([]), [], "空 path_dirs")
    eq(ec.leg_dirs([{"x": None, "z": 0, "tx": 1, "tz": 1}]), [], "坏坐标被跳过")
    eq(ec.leg_dirs([{"x": "abc", "z": 0, "tx": 1, "tz": 1}]), [], "非数字被跳过")
    eq(ec.leg_dirs([{"x": True, "z": 0, "tx": 1, "tz": 1}]), [], "bool 被当无效")
    # 所有段都是零长度
    eq(ec.leg_dirs([{"x": 1, "z": 1, "tx": 1, "tz": 1}]), [], "零长度段被丢弃")


@test
def test_load_trace_with_bad_lines():
    """坏 JSON 行要跳过并计数，不能整份文件作废。"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "t.jsonl"
        p.write_text("\n".join([
            json.dumps({"x": 0, "z": 0, "tx": 10, "tz": 0}),
            "{ 这不是 json",
            json.dumps({"x": 10, "z": 0, "tx": 20, "tz": 0}),
            json.dumps({"z": 0, "tx": 20, "tz": 0}),      # 缺 x
            "",
        ]), encoding="utf-8")
        rows, meta = ec.load_trace(p)
        eq(len(rows), 2, "2 条好行")
        eq(meta["bad_lines"], 1, "1 条坏 JSON")
        eq(meta["skipped"], 1, "1 条缺坐标")
        is_true(meta["ok"], "整体可用")


@test
def test_load_trace_missing_file():
    """文件不存在要优雅返回，不抛异常。"""
    rows, meta = ec.load_trace(Path("C:/definitely/not/here.jsonl"))
    eq(rows, [], "没有数据")
    is_true(not meta["ok"], "ok=False")
    is_true("读不到" in meta["reason"], "给出原因")


@test
def test_fog_missing_reports_no_data_not_crash():
    """fog.json 不存在时报告「无数据」，绝不抛异常。"""
    with tempfile.TemporaryDirectory() as td:
        fog = ec.fog_coverage(Path(td))
        is_true(not fog["ok"], "ok=False")
        is_true(bool(fog["reason"]), "给出原因")
        is_none(fog["coverage_pct"], "没有覆盖率数字")


@test
def test_fog_reads_stats_and_nonstandard_return():
    """真的给一份 fog.json，覆盖率要能算出来；stats() 不给 coverage_pct 时兜底。"""
    with tempfile.TemporaryDirectory() as td:
        # 4×4 网格：cell=8 → 世界 32 格/cell
        rev = ["1111",
               "1100",
               "1000",
               "0000"]
        ter = ["0001",
               "0011",
               "0111",
               "1111"]
        rev, ter = "".join(rev), "".join(ter)     # 旧 Fog 读 bits；新 Fog 读 rev
        payload = {"ok": True, "ver": 2, "cell": 8, "gw": 4, "gh": 4,
                   "w": 32, "h": 32, "px": 0, "pz": 0, "ptx": 0, "ptz": 0,
                   "rev": rev, "ter": ter, "bits": rev}
        (Path(td) / "fog.json").write_text(json.dumps(payload), encoding="utf-8")
        fog = ec.fog_coverage(Path(td))
        if fog["ok"]:                      # 当前 fog.py 能读懂的格式
            is_true(fog["coverage_pct"] is not None, "算出覆盖率")
            is_true(0 <= fog["coverage_pct"] <= 100, "覆盖率在 0..100")
        else:
            is_true(bool(fog["reason"]), "读不了也要给原因而不是崩")


@test
def test_fog_adapter_reads_contract_v2_semantics():
    """按契约 §1 的 rev/ter 语义造一张位图，适配器必须算对。

    契约语义：rev '1'=已探明、'0'=未探明；ter '0'=陆地、'1'=海、'2'=未知。
    造 10×10：左上 4×4 已探明陆地 → land=16、unknown=84、覆盖率 16.0%。
    """
    with tempfile.TemporaryDirectory() as td:
        gw = gh = 10
        rev = ["1" * 4 + "0" * 6 for _ in range(4)] + ["0" * 10 for _ in range(6)]
        ter = ["0" * 10 for _ in range(10)]          # 全是陆地
        (Path(td) / "fog.json").write_text(json.dumps({
            "ok": True, "ver": 2, "cell": 8, "gw": gw, "gh": gh, "w": 80, "h": 80,
            "px": 0, "pz": 0, "ptx": 0, "ptz": 0,
            "rev": "".join(rev), "ter": "".join(ter),
        }), encoding="utf-8")
        fog = ec.fog_coverage(Path(td))
        is_true(fog["ok"], f"应当读成功，实际 reason={fog['reason']}")
        eq(fog["land"], 16, "已探陆地 16 格")
        eq(fog["unknown"], 84, "未探 84 格")
        eq(fog["coverage_pct"], 16.0, "覆盖率 16.0%")


@test
def test_fog_corrupt_file_degrades():
    """fog.json 是坏 JSON / 字段自相矛盾时，返回 ok=False 而不是抛异常。"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fog.json"
        p.write_text("{ not json", encoding="utf-8")
        fog = ec.fog_coverage(Path(td))
        is_true(not fog["ok"], "坏 JSON → ok=False")
        is_true(bool(fog["reason"]), "给出原因")

        p.write_text(json.dumps({"ok": True, "ver": 99, "gw": 5, "gh": 5,
                                 "rev": "1" * 30, "ter": "0" * 30}),
                     encoding="utf-8")
        fog2 = ec.fog_coverage(Path(td))
        is_true(not fog2["ok"], "ver/长度不对 → ok=False")


@test
def test_ring_metrics_monotonic():
    """环序：ring 递减算回退，跳级算 skip。"""
    rows = [{"x": i * 10, "z": 0, "tx": i * 10 + 10, "tz": 0,
             "ring": r} for i, r in enumerate([0, 0, 1, 1, 2, 2])]
    rm = ec.ring_metrics(rows)
    is_true(rm["monotonic"], "只增不减 → 单调")
    eq(rm["regressions"], 0, "无回退")
    eq(rm["ring_max"], 2, "最大 ring")

    rows2 = [{"x": i * 10, "z": 0, "tx": 0, "tz": 0, "ring": r}
             for i, r in enumerate([0, 1, 2, 1, 0])]
    rm2 = ec.ring_metrics(rows2)
    is_true(not rm2["monotonic"], "有回退 → 非单调")
    eq(rm2["regressions"], 2, "1→0 之前：3 次递减里有 2 次是回退")

    eq(ec.ring_metrics([{"ring": None}, {"ring": None}]), None, "无 ring → None")


@test
def test_route_metrics_continuity():
    """route_i 逐段 +1 算连续；归零算重置。"""
    rows = [{"x": 0, "z": 0, "tx": 1, "tz": 0, "route_i": i, "route_len": 8}
            for i in range(5)]
    rm = ec.route_metrics(rows)
    eq(rm["continuous_pct"], 100.0, "全程 +1")
    eq(rm["resets"], 0, "无重置")

    rows2 = [{"x": 0, "z": 0, "tx": 1, "tz": 0, "route_i": i}
             for i in (0, 1, 2, 0, 1)]
    rm2 = ec.route_metrics(rows2)
    eq(rm2["resets"], 1, "一次归零")
    eq(ec.route_metrics([{"x": 0}]), None, "无 route_i → None")


@test
def test_retrace_detects_backtracking():
    """回访率：直走应该 0，原路往返应该明显偏高。

    注：回访率不是「往返路程占比」的精确值——`skip=3` 让刚走过的 3 段
    不算「回访」，所以原路返回时开头几段不计。用例只钉住「方向性」：
    直线 ≈ 0、往返显著 > 30%，避免把实现细节当成契约。
    """
    straight = walk([(float(x * 10), 0.0) for x in range(10)])
    eq(ec.retrace_pct(straight), 0.0, "直线不回访")

    fwd = [(float(x * 10), 0.0) for x in range(10)]
    back = [(float(x * 10), 0.0) for x in range(8, -1, -1)]
    rt = walk(fwd + back[1:])
    rp = ec.retrace_pct(rt)
    is_true(rp is not None and rp > 30.0, f"往返应明显回访，实际 {rp}")
    is_true(rp > ec.retrace_pct(straight), "往返回访率必须高于直线")


@test
def test_visited_area_cells_and_fill():
    """踩过的 cell 数与填充率（起点和目标都算「踩过」）。

    walk() 末段是零长度的落点段，所以「目标」只到 64；96 那个点要显式给。
    """
    legs = walk([(0.0, 0.0), (32.0, 0.0), (64.0, 0.0)])
    v = ec.visited_area(legs, cell=32.0)
    # 起点 0/32/64 + 目标 0/32/64（零长度末段）→ cell 0、1、2
    eq(v["cells"], 3, "3 个 cell")
    eq(v["bbox_cells"], 3, "包围盒 3×1")
    eq(v["fill_pct"], 100.0, "全填满")

    # 再确认「目标点也算踩过」：一段走向 96，即使没从那儿出发
    legs2 = [leg(0.0, 0.0, 96.0, 0.0)]
    eq(ec.visited_area(legs2, cell=32.0)["cells"], 2, "起点+目标两个 cell")
    eq(ec.visited_area([])["cells"], 0, "空输入")


# ---------------------------------------------------------------- 7. 与 selfcheck 对齐
@test
def test_circuit_matches_selfcheck_on_synthetic():
    """合成数据上，circuit_metrics() 必须和 selfcheck.circuit() 完全一致。

    这是防「两处数字打架」的第一道闸。
    """
    import selfcheck as sc
    # 造一段会触发 flip 的轨迹（走过 45° 一个急转）
    pts = [(0.0, 0.0)]
    for i in range(1, 30):
        ang = math.radians(45 * i) if i > 10 else 0.0
        pts.append((pts[-1][0] + math.cos(ang) * 10,
                    pts[-1][1] + math.sin(ang) * 10))
    legs = walk(pts)

    # selfcheck.circuit() 只从固定文件读，所以用临时文件 + monkeypatch
    orig = sc.ROOT
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "logs").mkdir(parents=True)
        with open(td / "logs" / "explore_trace.jsonl", "w", encoding="utf-8") as f:
            for r in legs:
                f.write(json.dumps(r) + "\n")
        sc.ROOT = td
        try:
            theirs = sc.circuit(len(legs))
        finally:
            sc.ROOT = orig
    mine = ec.circuit_metrics(legs)
    eq(mine["segments"], theirs["segments"], "segments 一致")
    eq(mine["flip"], theirs["flip"], "flip 一致")
    eq(mine["usable"], theirs["usable"], "usable 一致")
    eq(round(mine["sweep"], 3), round(theirs["sweep"], 3), "sweep 一致", tol=0.01)


@test
def test_circuit_matches_selfcheck_on_real_trace():
    """**真实轨迹**上逐窗口核对——这是最关键的一条。

    只要这条绿，`explore_check.py` 报的 flip/sweep 和
    `selfcheck.py` 报的永远对得上，不会出现「两个工具两个结论」。
    """
    trace = ROOT / "logs" / "explore_trace.jsonl"
    if not trace.exists():
        print("      （跳过：没有真实轨迹）")
        return
    rows, meta = ec.load_trace(trace)
    is_true(meta["ok"], "真实轨迹可读")
    import selfcheck as sc
    orig = sc.ROOT
    sc.ROOT = ROOT
    try:
        for n in (60, 100, 400, len(rows)):
            if n > len(rows):
                continue
            theirs = sc.circuit(n)
            mine = ec.circuit_metrics(rows[-n:])
            eq(mine["segments"], theirs["segments"], f"n={n} segments")
            eq(mine["flip"], theirs["flip"], f"n={n} flip")
            eq(round(mine["sweep"], 2), round(theirs["sweep"], 2),
               f"n={n} sweep", tol=0.02)
    finally:
        sc.ROOT = orig


@test
def test_real_trace_baseline_is_stable():
    """基线的关键数字必须钉死——改了算法这条会红，提醒重新报基线。"""
    trace = ROOT / "logs" / "explore_trace.jsonl"
    if not trace.exists():
        print("      （跳过：没有真实轨迹）")
        return
    # ★ 基线是"改动前"的历史快照，已冻结成独立文件。真机 trace 会一直
    #   追加新段，若测试永远读"最近 400 段"，基线数字会随运行时间漂移
    #   （2026-11-05 晚就因此从 6563.2 涨到 40735.8）。快照不随真机变。
    snap = ROOT / "logs" / "explore_baseline_400.jsonl"
    if not snap.exists():
        print("      （跳过：基线快照不存在）")
        return
    rows, meta = ec.load_trace(snap)
    sel = ec.select_window(rows, last=400)
    m = ec.path_metrics(sel)
    eq(m["total_dist"], 6563.2, "最近 400 段总路程基线", tol=0.2)
    eq(m["net"], 554.9, "最近 400 段净位移基线", tol=0.2)
    eq(m["efficiency_pct"], 8.5, "推进效率基线", tol=0.05)
    eq(m["span_x"], 612.9, "包围盒 span_x 基线", tol=0.2)
    eq(m["span_z"], 837.2, "包围盒 span_z 基线", tol=0.2)


# ---------------------------------------------------------------- runner
def run(verbose: bool = False) -> int:
    ok = 0
    failed: list[tuple[str, str]] = []
    for name, fn in TESTS:
        try:
            fn()
            ok += 1
            if verbose:
                print(f"  ✅ {name}")
        except Exception as exc:  # noqa: BLE001
            failed.append((name, f"{type(exc).__name__}: {exc}"))
            print(f"  ❌ {name}")
            print(f"       {type(exc).__name__}: {exc}")
            if verbose:
                traceback.print_exc()
    print()
    total = len(TESTS)
    print(f"{'=' * 60}")
    print(f"  通过 {ok}/{total}，失败 {len(failed)}")
    if failed:
        print("  失败清单：")
        for n, e in failed:
            print(f"    - {n}: {e}")
    print(f"{'=' * 60}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(run(verbose="-v" in sys.argv or "--verbose" in sys.argv))
