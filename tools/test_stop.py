"""验证「停止」链路：先杀内核，再让游戏取消动作。

面板上那个按钮调的就是这两步。单独跑它，可以在不开界面的时候
确认"按了停止，人物还在动"有没有被真正修掉：

    python tools/test_stop.py

为什么需要这个脚本：停止这件事**看起来**只是杀个进程，
但人物会不会继续动取决于游戏侧（连挥是 mod 自己排的，走位是引擎
已经接下的 WALKTO）。只验证进程没了，等于什么都没验证。
"""
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "agent"))

import console  # noqa: E402
from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402


def main() -> int:
    # 不建 Tk 窗口：只借用它的进程管理函数。
    c = console.Console.__new__(console.Console)
    c.proc = None

    killed = console.Console._kill_kernels(c)
    print(f"1) 杀掉内核：{killed or '（没有在跑的）'}")

    bridge = FileBridge(GAME_MOD_DIR)
    before = bridge.read_ack()
    bridge.send("stop")
    print(f"2) 已发送 stop（seq 会大于上一条 {before[0] if before else '无'}）")

    deadline = time.time() + 8.0
    while time.time() < deadline:
        time.sleep(0.4)
        ack = bridge.read_ack()
        if ack is None:
            continue
        seq, result, detail = ack
        if before is not None and seq <= before[0]:
            continue
        print(f"3) 游戏回执 seq={seq} {result}：{detail}")
        return 0 if result == "ok" else 1

    print("3) 没等到回执：游戏可能没进世界，或者 mod 没加载")
    return 1


if __name__ == "__main__":
    sys.exit(main())
