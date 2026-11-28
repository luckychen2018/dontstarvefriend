"""海岸任务控制器：L0 安全闸 → L1 准备/生产 → L2 沿海巡逻。

它不跟 drive 抢方向盘：启动时先停掉 AI 内核，所有指令从这个进程单线发出。
结构（用户 2026-11-28 定的分层）：
    L0 Safety   血量/威胁/黑暗/饥饿/温度 —— 随时 stop/flee/续光
    L1 Prep     火把、食物、草枝、工具 —— 不满足就只准备，不出发
    L2 Patrol   平滑海岸 + A* + 未探 frontier —— 只在白天、安全包线内走
    Night       dusk/night 停在原地举火把，等天亮；不再摸黑赶路

用法（先让游戏进世界）：
    python tools/coast_mission.py --minutes 10
    python tools/coast_mission.py --minutes 10 --retry   # 死亡屏自动 newgame

注意：跨局教训/记忆仍属于 AI 内核；这里只负责一局的“准备→探索→守夜”。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "agent"))

import coast_patrol as cp  # noqa: E402
from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402
from coverage_map import CoverageMap  # noqa: E402

FOODS = {
    "carrot", "berries", "berry", "corn", "pumpkin", "eggplant", "dragonfruit",
    "red_cap", "green_cap", "blue_cap", "mushroom", "seeds", "meat", "morsel",
    "drumstick", "fish", "eel", "froglegs", "honey", "butter", "butterfly",
    "cactus_meat", "cactus_flower", "cookedmeat", "cookedmorsel",
}
# 状态里的 prefab 是资源实体名，gather 命令要的是产物名。两者不能混。
RES_PRODUCT = {
    "grass": "cutgrass", "sapling": "twigs", "flower": "flower",
    "berrybush": "berries", "berrybush2": "berries",
    "carrot_planted": "carrot",
}
HAZARD_TEMP = 0.15          # 温度安全余量（°C 附近，只做粗闸）


def nearest_res(st: dict | None, products: set[str]):
    """最近的可采集资源实体：(product, x, z, dist) 或 None。"""
    p = (st or {}).get("player") or {}
    px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
    best = None
    for e in (st or {}).get("entities") or []:
        prod = RES_PRODUCT.get(str(e.get("prefab") or ""))
        if prod is None or prod not in products:
            continue
        # 踩在刚采过的秃草旁边时，距离最近但它 caninteractwith=False；
        # mod 会拒绝 gather，这里必须跳过，否则永远对着它重试。
        if e.get("ready") is False:
            continue
        ex, ez = float(e.get("x") or 0), float(e.get("z") or 0)
        d = math.hypot(ex - px, ez - pz)
        if best is None or d < best[3]:
            best = (prod, ex, ez, d)
    return best


def now() -> str:
    return time.strftime("%H:%M:%S")


def counts(st: dict | None) -> dict:
    p = (st or {}).get("player") or {}
    c = p.get("counts")
    return c if isinstance(c, dict) else {}


def inv(st: dict | None) -> list:
    p = (st or {}).get("player") or {}
    v = p.get("inventory")
    return v if isinstance(v, list) else []


def has_food(st: dict | None) -> bool:
    return any(x in FOODS for x in counts(st))


def phase(st: dict | None) -> str:
    return str(((st or {}).get("world") or {}).get("phase") or "?")


def is_day(st: dict | None) -> bool:
    return bool(((st or {}).get("world") or {}).get("is_day"))


def is_dead(st: dict | None) -> bool:
    p = (st or {}).get("player") or {}
    return float(p.get("health") or 0) <= 0


def equipped_torch(st: dict | None) -> bool:
    p = (st or {}).get("player") or {}
    return p.get("equipped") == "torch"


def torch_fuel(st: dict | None) -> float:
    p = (st or {}).get("player") or {}
    v = p.get("hand_fuel")
    return float(v) if isinstance(v, (int, float)) else 0.0


def stop_ai() -> None:
    """停掉旧 AI 内核，避免两个进程同时写 cmd.json。"""
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://127.0.0.1:8765/api/agent/stop",
            headers={"X-DSH": "1"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
        time.sleep(1.5)
        print(f"[{now()}] 已请求停掉旧 AI")
    except Exception as e:  # noqa: BLE001
        print(f"[{now()}] 无操作台/旧 AI 未停（{type(e).__name__}），继续")


class Safety:
    """L0：不可商量的红线。返回 issue 名，由主循环执行动作。"""

    def __init__(self) -> None:
        self.flee_until = 0.0
        self._last_stop = 0.0

    def _stop(self, bridge: FileBridge) -> None:
        now = time.time()
        if now - self._last_stop < 3.0:
            return
        self._last_stop = now
        bridge.send("stop")

    def issue(self, st: dict | None) -> str | None:
        if not st:
            return None
        if is_dead(st):
            return "dead"
        p = st.get("player") or {}
        hp = float(p.get("health") or 0)
        hunger = float(p.get("hunger") or 0)
        if p.get("is_freezing") or p.get("is_overheating"):
            return "temp"
        if hp < 60:
            return "low_hp"
        if hunger < 35:
            return "starving"
        if phase(st) == "night" and not equipped_torch(st):
            return "dark"
        if cp._nearest_threat(st) is not None:
            return "threat"
        return None

    def handle(self, bridge: FileBridge, st: dict, issue: str) -> str:
        p = st.get("player") or {}
        if issue == "threat":
            t = cp._nearest_threat(st)
            if t is not None:
                cp._flee(bridge, st, t)
                self.flee_until = time.time() + 4.0
            return "后撤"
        if issue == "starving":
            if has_food(st):
                bridge.send("eat")
                time.sleep(1.0)
                return "进食"
            self._stop(bridge)
            return "饥饿且没食物，停下"
        if issue == "dark":
            if equipped_torch(st) and torch_fuel(st) > 0.2:
                return "有火"
            if counts(st).get("torch", 0) > 0:
                bridge.send("equip", name="torch")
                time.sleep(0.8)
                return "换火把"
            self._stop(bridge)
            return "天黑没火，停下"
        if issue == "low_hp":
            self._stop(bridge)
            if has_food(st) and float(p.get("hunger") or 0) < 75:
                bridge.send("eat")
                time.sleep(0.8)
                return "低血进食"
            return "低血停下"
        if issue == "temp":
            self._stop(bridge)
            return "温度危险，停下"
        return ""


class Prep:
    """L1：把出门包线补齐——光、食物、草枝、基本工具。"""

    def __init__(self) -> None:
        self._last_stop = 0.0

    def _stop(self, bridge: FileBridge) -> None:
        now = time.time()
        if now - self._last_stop < 3.0:
            return
        self._last_stop = now
        bridge.send("stop")

    def ready(self, st: dict | None) -> bool:
        if not st:
            return False
        p = st.get("player") or {}
        hp = float(p.get("health") or 0)
        hunger = float(p.get("hunger") or 0)
        c = counts(st)
        light = c.get("torch", 0) > 0 or equipped_torch(st) or (
            c.get("cutgrass", 0) >= 2 and c.get("twigs", 0) >= 2)
        food = has_food(st) or hunger >= 80
        # ★ 不含 is_day：dusk 还要继续准备（找草枝/造火把），
        #   只有 night 才停止移动守火；L2 是否开跑由主循环单独判 day。
        return hp >= 75 and hunger >= 60 and light and food

    def step(self, bridge: FileBridge, st: dict) -> str:
        p = st.get("player") or {}
        c = counts(st)
        ph = phase(st)
        hunger = float(p.get("hunger") or 0)
        # 光：夜里先保证手上有火；白天保证包里有火把或材料
        if ph in ("dusk", "night"):
            if not equipped_torch(st) and c.get("torch", 0) > 0:
                bridge.send("equip", name="torch")
                time.sleep(0.8)
                return "装备火把"
            if not equipped_torch(st) and c.get("torch", 0) == 0:
                if c.get("cutgrass", 0) >= 2 and c.get("twigs", 0) >= 2:
                    bridge.send("craft", name="torch", count=1)
                    time.sleep(1.0)
                    return "造火把"
        if c.get("torch", 0) == 0 and not equipped_torch(st):
            if c.get("cutgrass", 0) >= 2 and c.get("twigs", 0) >= 2:
                bridge.send("craft", name="torch", count=2)
                time.sleep(1.0)
                return "备火把"
        # 食物
        if hunger < 75 and has_food(st):
            bridge.send("eat")
            time.sleep(1.0)
            return "进食"
        # 基础材料：先在视野里找最近的草/枝，走过去再采；不能站着空发 gather
        if c.get("cutgrass", 0) < 6:
            res = nearest_res(st, {"cutgrass"})
            if res is not None:
                _, ex, ez, d = res
                if d > 12:
                    bridge.send("goto", x=f"{ex:.1f}", z=f"{ez:.1f}")
                    time.sleep(1.0)
                    return f"走向草（{d:.0f}格）"
                bridge.send("gather", kind="cutgrass")
                time.sleep(1.0)
                return "采草"
            self._stop(bridge)
            return "视野内没有草，等待/换向"
        if c.get("twigs", 0) < 6:
            res = nearest_res(st, {"twigs"})
            if res is not None:
                _, ex, ez, d = res
                if d > 12:
                    bridge.send("goto", x=f"{ex:.1f}", z=f"{ez:.1f}")
                    time.sleep(1.0)
                    return f"走向树枝（{d:.0f}格）"
                bridge.send("gather", kind="twigs")
                time.sleep(1.0)
                return "折枝"
            self._stop(bridge)
            return "视野内没有树枝，等待/换向"
        if not has_food(st) and hunger < 85:
            for product in ("carrot", "berries"):
                res = nearest_res(st, {product})
                if res is None:
                    continue
                _, ex, ez, d = res
                if d > 12:
                    bridge.send("goto", x=f"{ex:.1f}", z=f"{ez:.1f}")
                    time.sleep(1.0)
                    return f"走向食物（{d:.0f}格）"
                bridge.send("gather", kind=product)
                time.sleep(1.0)
                return f"采食物 {product}"
            self._stop(bridge)
            return "视野内没有食物，等待/换向"
        self._stop(bridge)
        time.sleep(0.4)
        return "等待白天/包线"


class Mission:
    def __init__(self, bridge: FileBridge, retry: bool) -> None:
        self.bridge = bridge
        self.retry = retry
        self.safety = Safety()
        self.prep = Prep()
        self.last_note = ""
        self.stopped = False
        self.cov: CoverageMap | None = None
        self.cov_boot: int | None = None
        self.target_world: tuple[float, float] | None = None
        self.gather_cd = 0.0
        self._last_stop = 0.0

    def stop_move(self) -> None:
        """stop 去抖：守火/等待时不要每 0.8s 重发一条，控制台会被回执刷屏。"""
        now = time.time()
        if now - self._last_stop < 3.0:
            return
        self._last_stop = now
        self.bridge.send("stop")

    def read(self) -> dict | None:
        return cp._read(self.bridge)

    def say(self, text: str) -> None:
        if text != self.last_note:
            print(f"[{now()}] {text}")
            self.last_note = text

    def walk_leg(self, coast: cp.Coast, path) -> bool:
        """沿 A* 路径走，每 0.2s 过一遍 L0。False = 被安全闸/天黑打断。"""
        if not path:
            return False
        pts = path[::2]
        if path[-1] not in pts:
            pts.append(path[-1])
        for gx, gz in pts:
            wx, wz = cp._tile_center_world(coast, gx, gz)
            self.bridge.send("goto", x=f"{wx:.1f}", z=f"{wz:.1f}")
            self._last_stop = 0.0       # 刚发移动，下一次 stop 应立即生效
            deadline = time.time() + 4.0
            while time.time() < deadline:
                st = self.read()
                if not st:
                    break
                if is_dead(st):
                    return False
                issue = self.safety.issue(st)
                if issue:
                    self.stop_move()
                    self.say(f"L0 {issue}，中止本段")
                    return False
                if phase(st) == "night":
                    # dusk 允许 L1 觅食/准备；night 才完全停走守火
                    self.stop_move()
                    self.say("天黑了，停止移动")
                    return False
                p = st.get("player") or {}
                px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
                if self.cov is not None:
                    self.cov.mark_visited(px, pz)
                if math.hypot(px - wx, pz - wz) < 4.0:
                    break
                time.sleep(0.2)
        return True

    def try_gather(self, st: dict) -> bool:
        """L3 顺手采集：只捡路径附近的，采集完 target 原样保留。

        这是用户抓到的"采花后走岔"的正解：采集不是新的探索目标，
        只是覆盖路线上的一个短暂动作；CoverageMap.target 不在这里改。
        """
        if time.time() < self.gather_cd:
            return False
        if not is_day(st) or self.safety.issue(st) is not None:
            return False
        if self.target_world is None:
            return False
        p = st.get("player") or {}
        px, pz = float(p.get("x") or 0), float(p.get("z") or 0)
        tx, tz = self.target_world
        if math.hypot(tx - px, tz - pz) < 16:
            return False
        kinds = {"cutgrass", "twigs", "flower", "berries", "carrot"}
        best = None
        for e in st.get("entities") or []:
            prod = RES_PRODUCT.get(str(e.get("prefab") or ""))
            if prod is None or prod not in kinds:
                continue
            if e.get("ready") is False:
                continue
            ex, ez = float(e.get("x") or 0), float(e.get("z") or 0)
            d = math.hypot(ex - px, ez - pz)
            if d <= 8 and (best is None or d < best[0]):
                best = (d, prod)
        if best is None:
            return False
        self.bridge.send("gather", kind=best[1])
        self.gather_cd = time.time() + 7.0
        self.say(f"L3 顺手采 {best[1]}（{best[0]:.0f}格）；覆盖目标保留")
        return True

    def forage_leg(self, st: dict) -> bool:
        """L1 觅食：视野里没有资源时，沿 CoverageMap 的未访问 target 走一段。

        这不是 L2 探索：目标仍然是覆盖图，只是 L1 在出发前必须先找到食物/
        草枝；找到后 gather/吃，准备包线满足再进入 L2。target 不会因为
        这次觅食被清掉，仍然是同一个覆盖目标。
        """
        fog = cp.Fog(GAME_MOD_DIR)
        coast = cp.Coast(GAME_MOD_DIR)
        fog.load()
        coast.load()
        boot = int(st.get("boot") or 0)
        if (not fog.ok or not coast.ok
                or (boot and (float(getattr(fog, "mtime", 0.0) or 0.0) < boot - 2
                              or float(getattr(coast, "mtime", 0.0) or 0.0) < boot - 2))):
            return False
        if self.cov is None or self.cov_boot != boot:
            self.cov = CoverageMap(ROOT / "logs", boot, fog)
            self.cov_boot = boot
            self.target_world = None
        goal = self.cov.next_target(st, fog)
        self.target_world = goal
        if goal is None:
            return False
        if self.try_gather(st):
            return True
        grid, pgx, pgz = cp._local_grid(coast, st)
        local = cp._pick_local_goal(coast, grid, pgx, pgz, goal)
        if local is None:
            return False
        path = cp._astar(grid, (pgx, pgz), local)
        if not path:
            self.cov.fail_target()
            return False
        cov = self.cov.stats()
        self.say(f"L1 觅食：→ 覆盖目标 ({goal[0]:.0f},{goal[1]:.0f})，"
                 f"已走 {cov['pct']:.1f}%")
        return self.walk_leg(coast, path)

    def night_watch(self, st: dict) -> None:
        p = st.get("player") or {}
        c = counts(st)
        self.stop_move()
        if not equipped_torch(st):
            if c.get("torch", 0) > 0:
                self.bridge.send("equip", name="torch")
                time.sleep(0.8)
                return
            if c.get("cutgrass", 0) >= 2 and c.get("twigs", 0) >= 2:
                self.bridge.send("craft", name="torch", count=1)
                time.sleep(1.0)
                self.bridge.send("equip", name="torch")
                time.sleep(0.8)
                return
        elif torch_fuel(st) < 0.2:
            if c.get("torch", 0) > 0:
                self.bridge.send("equip", name="torch")
                time.sleep(0.8)
                return
            if c.get("cutgrass", 0) >= 2 and c.get("twigs", 0) >= 2:
                self.bridge.send("craft", name="torch", count=1)
                time.sleep(1.0)
                self.bridge.send("equip", name="torch")
                time.sleep(0.8)
                return
        if has_food(st) and float(p.get("hunger") or 0) < 45:
            self.bridge.send("eat")
            time.sleep(0.8)
            return
        self.say("夜间守火，等天亮")

    def run(self, minutes: float, max_legs: int) -> int:
        st = cp._ensure_world(self.bridge, self.retry)
        if st is None:
            return 1
        self.bridge.send("sample", v=f"{cp.SAMPLE_SEC:g}")
        time.sleep(1.2)
        deadline = time.monotonic() + minutes * 60
        leg = 0
        try:
            while time.monotonic() < deadline and leg < max_legs:
                st = self.read()
                if not st:
                    time.sleep(0.3)
                    continue
                if is_dead(st):
                    print(f"[{now()}] 死亡，停止")
                    return 2
                issue = self.safety.issue(st)
                if issue:
                    detail = self.safety.handle(self.bridge, st, issue)
                    self.say(f"L0 {issue}：{detail}")
                    continue
                if phase(st) == "night":
                    self.night_watch(st)
                    time.sleep(0.8)
                    continue
                if not self.prep.ready(st):
                    note = self.prep.step(self.bridge, st)
                    self.say(f"L1 准备：{note}")
                    if note.startswith("视野内没有"):
                        # 站着“换向”会饿死；用覆盖 target 主动去找资源。
                        self.forage_leg(st)
                    continue
                if phase(st) != "day":
                    # dusk 已经准备完：守火等天黑/天亮，L2 只在 day 开跑。
                    self.night_watch(st)
                    time.sleep(0.8)
                    continue
                # L2：只走已探/未探海岸 frontier；平滑海岸 + A*
                fog = cp.Fog(GAME_MOD_DIR)
                coast = cp.Coast(GAME_MOD_DIR)
                fog.load()
                coast.load()
                boot = int(st.get("boot") or 0)
                if (not fog.ok or not coast.ok
                        or (boot and (float(getattr(fog, "mtime", 0.0) or 0.0) < boot - 2
                                      or float(getattr(coast, "mtime", 0.0) or 0.0) < boot - 2))):
                    self.say("等待本局雾图/海岸数据")
                    time.sleep(0.6)
                    continue
                if self.cov is None or self.cov_boot != boot:
                    self.cov = CoverageMap(ROOT / "logs", boot, fog)
                    self.cov_boot = boot
                    self.target_world = None
                goal = self.cov.next_target(st, fog)
                self.target_world = goal
                if goal is None:
                    self.say("覆盖任务完成：已知陆地都已走过")
                    return 0
                if self.try_gather(st):
                    continue
                grid, pgx, pgz = cp._local_grid(coast, st)
                local = cp._pick_local_goal(coast, grid, pgx, pgz, goal)
                if local is None:
                    self.say("本地无安全目标，等待")
                    time.sleep(0.5)
                    continue
                path = cp._astar(grid, (pgx, pgz), local)
                leg += 1
                p = st.get("player") or {}
                cov = self.cov.stats()
                self.say(f"L2 leg {leg}: ({float(p.get('x') or 0):.0f},"
                         f"{float(p.get('z') or 0):.0f}) → 覆盖目标 "
                         f"({goal[0]:.0f},{goal[1]:.0f})  已走 {cov['pct']:.1f}%"
                         f"（{cov['visited']}/{cov['land']}），路径 {len(path) if path else 0}")
                if not path:
                    self.cov.fail_target()
                    self.say("目标不可达，换下一个未访问格")
                    time.sleep(0.5)
                    continue
                if not self.walk_leg(coast, path):
                    time.sleep(0.5)
        except KeyboardInterrupt:
            print("手动停止")
        finally:
            self.bridge.send("stop")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--legs", type=int, default=300)
    ap.add_argument("--retry", action="store_true")
    ap.add_argument("--no-stop-ai", action="store_true")
    a = ap.parse_args(argv)
    if not a.no_stop_ai:
        stop_ai()
    bridge = FileBridge(GAME_MOD_DIR)
    # 让操作台/外部脚本能按 pid 找到这个覆盖任务（与 kernel.pid 同一控制面）
    try:
        (ROOT / "logs" / "kernel.pid").write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    print(f"[{now()}] 海岸任务开始：L0 安全 → L1 准备 → L2 巡逻")
    m = Mission(bridge, a.retry)
    return m.run(a.minutes, a.legs)


if __name__ == "__main__":
    raise SystemExit(main())
