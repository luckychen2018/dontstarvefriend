"""重启游戏，让新 mod（带 sx/sy/box）生效。

MSYS bash 里 taskkill /F 和 cmd //c 都会被路径转换吃掉，所以统一走 python：
subprocess 调 taskkill（列表参数，不经过 shell），os.startfile 拉 Steam 协议。

    python tools/restart_game.py           # 只在没就绪时重启
    python tools/restart_game.py --force   # 改过 mod 源后强制重载
    python tools/restart_game.py --no-wait # 发完启动就返回
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime

STATE = r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe\state.json"
EXE = "dontstarve_steam.exe"
URL = "steam://rungameid/219740"


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def probe():
    """返回 (state_age_seconds, has_screen_key, view)。"""
    try:
        with open(STATE, encoding="utf-8") as fp:
            d = json.load(fp)
    except Exception:
        return 9e9, False, {}
    v = d.get("view") or {}
    return time.time() - d.get("ts", 0), "screen" in v, v


def main(wait_ready=True, force=False):
    age, has, _ = probe()
    alive = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"],
        capture_output=True, text=True, errors="replace",
    ).stdout.lower().count(EXE) > 0
    # force：改过 mod 源就必须重载。光看"世界就绪"会误判成"不用重启"，
    # 于是新 mod 一直没加载，表现出来就像新逻辑本身有 bug。
    if has and age < 3 and not force:
        log(f"游戏已在跑，且 state.json 已带 view.screen（age={age:.1f}s）——无需重启")
        return 0
    if alive:
        log("杀游戏进程")
        print(subprocess.run(["taskkill", "/F", "/IM", EXE],
                             capture_output=True, text=True, errors="replace").stdout.strip())
        for _ in range(40):
            time.sleep(0.5)
            still = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"],
                capture_output=True, text=True, errors="replace",
            ).stdout.lower().count(EXE) > 0
            if not still:
                break
        log("进程已退出")
    else:
        log("游戏没在跑")
    time.sleep(2)
    log(f"拉起 Steam 协议 {URL}")
    os.startfile(URL)
    if not wait_ready:
        return 0
    for i in range(150):
        time.sleep(4)
        age, has, view = probe()
        if has and age < 3:
            log(f"世界就绪（t+{4*(i+1)}s）screen={view.get('screen')}")
            return 0
        if i % 5 == 0:
            log(f"  等世界 t+{4*(i+1)}s age={age:.1f} has_screen={has}")
    log("超时：没有等到带 view.screen 的 state.json")
    return 1


if __name__ == "__main__":
    sys.exit(main("--no-wait" not in sys.argv, "--force" in sys.argv))
