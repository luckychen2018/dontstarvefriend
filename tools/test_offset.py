"""离线验证等距线追踪（polygon inward offset 版 pursuit）。

场景：圆岛 R(a)=140+25sin(3a)，a∈[100,140] 处叠一个深 35 格的凹湾。
模拟 mod 的 coast_near（24 射线 + 真机离散档位），让 update+_coast_step
走真机同款每步（每段 4 格），统计真实（未量化）带内率 / 平均离岸 /
贴水 / 大转角。

独立 boot + 独立 STATE_PATH：绝不碰真机 logs/mode.json（boot 撞车会让
真机内核恢复路径读到测试终态，这是踩过的坑）。起步 heading 与锁定的
side 自洽（同真机 _enter_coast），否则起步掉头会污染折线。
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent.mode as M

# 关键：写盘重定向到测试文件，别污染真机 mode.json
M.STATE_PATH = Path(__file__).resolve().parent.parent / "logs" / "mode_test_offset.json"

QUANT = [2, 4, 6, 8, 12, 16, 24, 32, 48, 72, 104]


def make_island(r0: float, amp: float, bay: bool, spike: bool = False):
    """参数化岛屿：R(a)=r0+amp*sin(3a)，bay=True 时 100~140° 深 35 凹湾。

    spike=True 叠一个"相对小凸起、凸起完马上收回去"的尖包（用户 12:24
    点破的真机场景：平走着忽然 90° 拐进内陆，走出去好远才发现要折返）。
    """
    def Rdeg(a_deg: float) -> float:
        a = math.radians(a_deg)
        r = r0 + amp * math.sin(3.0 * a)
        if bay and 100 <= a_deg <= 140:
            t = (a_deg - 120.0) / 20.0
            r -= 35.0 * (1.0 - t * t)
        if spike and 60 <= a_deg <= 72:
            t = (a_deg - 66.0) / 6.0
            r += 26.0 * (1.0 - t * t)   # 12° 宽、高 26 的尖包
        return r
    return Rdeg


SCEN = {
    "大岛": (make_island(140.0, 25.0, True), 6.0),
    "小岛": (make_island(24.0, 6.0, False), 5.0),
    "急湾": (make_island(90.0, 15.0, True), 5.0),
    "尖包": (make_island(140.0, 25.0, False, True), 6.0),
}

QUANT = [2, 4, 6, 8, 12, 16, 24, 32, 48, 72, 104]
_R = SCEN["大岛"][0]


def is_sea(x: float, z: float) -> bool:
    r = math.hypot(x, z)
    if r < 1e-6:
        return False
    a = math.degrees(math.atan2(z, x)) % 360.0
    return r > _R(a)


def ray(px: float, pz: float, a_deg: float) -> float | None:
    """沿方向步进 1 格，返回第一格海的量化距离；没扫到返回 None。"""
    ang = math.radians(a_deg)
    for step in range(1, 110):
        if is_sea(px + math.cos(ang) * step, pz + math.sin(ang) * step):
            for q in QUANT:
                if step <= q:
                    return float(q)
            return 104.0
    return None


class MockW:
    boot = 999001
    raw: dict = {}

    def __init__(self, pos):
        self.pos = pos
        self.coast_near = None
        self.sea_dirs = []
        self.sea_rays = {}

    def sense(self):
        best = None
        dirs = []
        rays = {}
        for d in range(0, 360, 15):
            dist = ray(self.pos[0], self.pos[1], d)
            if dist is None:
                continue
            rays[d] = dist          # ★ 与新 mod 同款：每方向第一块海的档位距离
            if dist <= 8:
                dirs.append(d)
            if best is None or dist < best[1]:
                best = (d, int(dist))
        self.coast_near = best
        self.sea_dirs = dirs
        self.sea_rays = rays

    def count(self, _p):
        return 0


def run_case(name: str, a0_deg: float, segments: int = 240):
    global _R
    # ★ 每个场景唯一 boot：恢复逻辑会读 STATE_PATH，boot 撞历史状态
    # 会把上一轮的折线/相位带进来（正是真机踩过的坑）。
    boot = int(time.time() * 1000) % 100000000 + hash(name) % 1000
    _R = SCEN[name.split()[0]][0] if name.split()[0] in SCEN else _R
    start_off = SCEN.get(name.split()[0], (None, 6.0))[1]
    mode = M.Mode()
    mode.reset()
    mode.boot = boot
    # ★ 禁用闭合/穿越判定：本文件的圆岛几何"全图=单岛"，包络跨度
    # (~280) 天然小于 MIN_TOUR_SPAN，escape 会穿岛心打断巡线统计。
    # 这里只验证巡线几何本身，闭合逻辑归真机验证。
    mode._tour_span = lambda: 1e9
    a0 = math.radians(a0_deg)
    r0 = _R(a0_deg) - start_off
    pos = [math.cos(a0) * r0, math.sin(a0) * r0]
    # ★ 与真机 _enter_coast 一致：side 锁定后 heading 取同侧切线
    mode.phase = "coast"
    mode.side = -1
    mode.start = tuple(pos)
    mode.heading = M._coast_tangent(a0, -1)
    mode.last_sea = a0
    mode.last_dist = 6.0
    w = MockW((pos[0], pos[1]))
    w.boot = boot

    dists = []
    turn_max = 0.0
    prev_h = None
    shore_cnt = cape_cnt = 0
    for _ in range(segments):
        w.pos = (pos[0], pos[1])
        w.sense()
        if mode.shore_legs > 0:
            shore_cnt += 1
        if mode.cape_legs > 0:
            cape_cnt += 1
        mode.update(w)                     # 真机同款：fine/写盘/推进
        prev = mode.heading
        nxt = mode._coast_step(w, 4.0)
        if nxt is None:
            break
        pos = [nxt[0], nxt[1]]
        if prev_h is not None and mode.heading is not None:
            d = math.degrees((mode.heading - prev_h + math.pi)
                             % (2 * math.pi) - math.pi)
            turn_max = max(turn_max, abs(d))
        prev_h = mode.heading
        # 真实离岸（不量化）：24 方向最近海
        d_exact = None
        for d in range(0, 360, 15):
            dd = ray(pos[0], pos[1], d)
            if dd is not None and (d_exact is None or dd < d_exact):
                d_exact = dd
        dists.append(d_exact if d_exact is not None else 120.0)

    n = max(1, len(dists))
    # ★ 带跟 mode 的目标距离联动（目标 12 → 带 8~18），别再硬编码 4~14
    tgt = mode.target_dist()
    b_lo = max(M.COAST_BAND_LO + 1.0, tgt - 4.0)
    b_hi = tgt + 6.0
    in_band = sum(1 for d in dists if b_lo <= d <= b_hi)
    near = sum(1 for d in dists if d < M.COAST_BAND_LO)
    far = sum(1 for d in dists if d > b_hi)
    avg = sum(dists) / n
    mx = max(dists) if dists else 0
    print(f"[{name}] 段数 {len(dists)}  带内 {in_band}/{n}"
          f" ({100 * in_band / n:.0f}%)  平均离岸 {avg:.1f}  最大 {mx:.0f}"
          f"  贴水 {near}  超带 {far}"
          f"  最大转角 {turn_max:.0f}°"
          f"  贴水锁定 {shore_cnt}  岬角 {cape_cnt}"
          f"  sweep {math.degrees(mode.sweep):.0f}°")


if __name__ == "__main__":
    run_case("大岛 a=0 起", 0)
    run_case("大岛 凹湾入口 a=95 起", 95)
    run_case("大岛 凹湾底部 a=120 起", 120)
    run_case("小岛 a=0 起", 0)
    run_case("急湾 a=95 起", 95)
    # 用户 12:24 点破的真机场景：小凸起骤收，平走着 90° 拐进内陆。
    # 从凸包正对处起步（a=66 是包顶），看前瞻能不能提前预弯。
    run_case("尖包 正对 a=66 起", 66)
    run_case("尖包 远端 a=30 起", 30)
