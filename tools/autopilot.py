"""全自动闭环编排器：让"死亡驱动进化"可以无人值守地跑。

职责边界（重要）：
  它**不**自己拉起游戏进程、不自己 spawn 内核、不碰 cmd.json——那些复杂逻辑
  （进程管理、代码热重启、内核看门狗、死亡续命）都归悬浮窗面板 console.py。
  本工具只通过面板的 HTTP 接口（http://127.0.0.1:8765）做三件事：
    1. 冷启动补位：游戏起来停在主菜单时，发 loadgame 让它进指定存档；
    2. 状态编排：确保"游戏在跑 → 世界已加载 → AI 已接管"这条链完整；
    3. 观察记录：轮询状态/死亡，把每一世的起止和死亡原因记进日志。

为什么复用面板而不是自己干：
  面板是唯一知道"内核该用哪个 PID、代码改没改、该不该热重启"的地方。
  另起一套进程管理只会跑出第二个内核，或者和面板的看门狗打架。

用法：
    python tools/autopilot.py watch            # 长驻：盯住全链路，自动补位 + 记录
    python tools/autopilot.py status           # 快照：游戏/世界/AI 三态 + 最近死亡
    python tools/autopilot.py load --slot 1    # 手动触发加载存档
    python tools/autopilot.py autoload --slot 1  # 设置冷启动自动载入（0 关）

前置：面板必须先跑起来（pythonw tools/console.py），否则 HTTP 接口没人在听。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"
DEATHS_DIR = ROOT / "logs" / "deaths"
AUTOPILOT_LOG = ROOT / "logs" / "autopilot.log"

GAME_PROC = "dontstarve_steam.exe"


# --------------------------------------------------------------------------- HTTP
def _post(path: str, timeout: float = 5.0) -> dict:
    try:
        req = urllib.request.Request(BASE + path, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return {"error": f"面板 HTTP 不可达（{e}）。先 pythonw tools/console.py 把面板跑起来"}


def _get(path: str, timeout: float = 5.0) -> dict:
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return {"error": f"面板 HTTP 不可达（{e}）"}


# --------------------------------------------------------------------------- 状态
def _game_running() -> bool:
    import subprocess
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {GAME_PROC}", "/NH"],
            capture_output=True, timeout=6,
            # 硬编码，别用 getattr：退回 0 时在 pythonw 下会弹一个
            # Windows Terminal 空窗口（中间透明、只剩黑框）。
            creationflags=0x08000000,
        ).stdout
        return b"dontstarve" in out.lower()
    except Exception:  # noqa: BLE001
        return False


def _state() -> dict:
    st = _get("/api/state")
    if isinstance(st, dict) and st.get("ok") is not None:
        return st
    return {}


def _agent_status() -> dict:
    return _get("/api/agent/status")


def _world_loaded() -> bool:
    """世界有没有真的加载出来（state 有 hp 且 >0）。"""
    st = _state()
    if not st.get("ok"):
        return False
    return float(st.get("hp") or 0) > 0


def _latest_deaths() -> list[Path]:
    if not DEATHS_DIR.exists():
        return []
    return sorted(DEATHS_DIR.glob("death_*.json"), key=lambda p: p.stat().st_mtime)


def _log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line)
    try:
        AUTOPILOT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUTOPILOT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- 动作
def cmd_load(slot: int) -> dict:
    return _post(f"/api/game/load?slot={slot}")


def cmd_autoload(slot: int) -> dict:
    return _post(f"/api/game/autoload?slot={slot}")


def cmd_launch() -> dict:
    return _post("/api/game/launch")


def cmd_start_agent() -> dict:
    return _post("/api/agent/start")


def cmd_stop_agent() -> dict:
    return _post("/api/agent/stop")


# --------------------------------------------------------------------------- 编排
def _ensure_chain(autoload_slot: int) -> None:
    """把"游戏在跑 → 世界加载 → AI 接管"补完整。每一步都幂等、可安全重入。"""
    if not _game_running():
        _log("游戏没在跑，请求启动……")
        r = cmd_launch()
        _log(f"  启动：{r}")
        # Steam 冷启动要 30~90 秒，等它起来再谈后续
        return

    if not _world_loaded():
        # 游戏在跑但没进世界 = 停在主菜单。有 autoload_slot 就加载，否则只提示。
        if autoload_slot and autoload_slot > 0:
            _log(f"游戏在跑但未进世界，自动加载 slot {autoload_slot}……")
            r = cmd_load(autoload_slot)
            _log(f"  加载：{r}")
        else:
            _log("游戏在跑但未进世界（停在主菜单）。设 autoload 后才会自动加载。")
        return

    st = _agent_status()
    if isinstance(st, dict) and st.get("running"):
        # AI 已接管，一切正常，无需动作
        return
    _log("世界已加载但 AI 未接管，请求启动 AI……")
    r = cmd_start_agent()
    _log(f"  启动 AI：{r}")


def _watch_deaths(seen: set[str]) -> set[str]:
    """发现新死亡就记一条，返回更新后的已见集合。"""
    for p in _latest_deaths():
        key = p.name
        if key in seen:
            continue
        seen.add(key)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            d = {}
        _log(f"☠ 新死亡 {key}：life={d.get('life')} lived={d.get('lived_days')}天 "
             f"cause={d.get('cause')} fault={d.get('fault')} analyzed={d.get('analyzed')}")
    return seen


def run_watch(autoload_slot: int, interval: float) -> int:
    _log(f"autopilot watch 启动（autoload_slot={autoload_slot}，轮询 {interval:.0f}s）")
    seen: set[str] = {p.name for p in _latest_deaths()}
    _log(f"启动时已见 {len(seen)} 个死亡文件（不重复报）")

    while True:
        try:
            _ensure_chain(autoload_slot)
            seen = _watch_deaths(seen)
        except Exception as e:  # noqa: BLE001
            _log(f"本轮巡检异常（忽略，下轮继续）：{e}")
        time.sleep(interval)


def run_status() -> int:
    st = _state()
    ag = _agent_status()
    deaths = _latest_deaths()

    print("=== 全自动闭环状态 ===")
    print(f"游戏进程：{'在跑' if _game_running() else '未运行'}")
    if st.get("ok"):
        print(f"世界：D{st.get('day')} {st.get('phase')} {st.get('season') or ''} · "
              f"hp {st.get('hp')} 饱 {st.get('hunger')} 智 {st.get('sanity')} · "
              f"({st.get('pos')})")
    else:
        print("世界：未加载（可能在主菜单）")
    if isinstance(ag, dict) and ag.get("running") is not None:
        print(f"AI 内核：{'在跑 pid=' + str(ag.get('pid')) if ag.get('running') else '未运行'}")
    else:
        print(f"AI 内核：{ag}")

    unanalyzed = []
    for p in deaths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            d = {}
        if not d.get("analyzed"):
            unanalyzed.append((p.name, d.get("cause"), d.get("lived_days")))
    print(f"\n死亡文件 {len(deaths)} 个，未分析 {len(unanalyzed)} 个：")
    for name, cause, lived in unanalyzed[-10:]:
        print(f"  - {name}  cause={cause} lived={lived}天")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 饥荒全自动闭环编排器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("watch", help="长驻：盯全链路 + 自动补位 + 记录死亡")
    w.add_argument("--autoload", type=int, default=1,
                   help="游戏停在主菜单时自动加载的存档槽（默认 1，0=不自动加载）")
    w.add_argument("--interval", type=float, default=10.0, help="轮询间隔秒")

    sub.add_parser("status", help="快照：游戏/世界/AI 三态 + 未分析死亡")

    l = sub.add_parser("load", help="手动加载存档")
    l.add_argument("--slot", type=int, default=1)

    a = sub.add_parser("autoload", help="设置冷启动自动载入")
    a.add_argument("--slot", type=int, default=1, help="0 = 关")

    args = ap.parse_args()

    if args.cmd == "watch":
        return run_watch(args.autoload, args.interval)
    if args.cmd == "status":
        return run_status()
    if args.cmd == "load":
        print(cmd_load(args.slot))
        return 0
    if args.cmd == "autoload":
        print(cmd_autoload(args.slot))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
