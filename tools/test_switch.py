"""面板「停止 → 开始」切换的回归测试（不需要 Tk，也不碰真内核）。

用法：python tools/test_switch.py    （用装了 tkinter 的 Python 3.11）

覆盖两件事：
1. 点停止之后立刻点开始——后台 taskkill 还没返回时再点，早版会看到
   self.proc 还活着、直接提示「AI 已经在跑了」然后返回，紧接着后台把进程
   杀掉，于是想启动却没启动。现在应该排队，停稳后自动启动。
2. PID 复用——内核被强杀后 logs/kernel.pid 留着旧号码，系统把该 PID 发给
   别的进程，面板误判「内核还在跑」，点开始被拦住。用进程创建时间识别。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import console  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="switchtest_"))
(TMP / "logs" / "kernels").mkdir(parents=True, exist_ok=True)
(TMP / "logs" / "kernel.pid").write_text("0", encoding="utf-8")
console.ROOT = TMP
console.AGENT_LOG = TMP / "logs" / "agent.log"
console.log_pos = 0


class Label:
    def config(self, **_kw):
        pass


class Bridge:
    def read_state(self):
        return {"ok": True}

    def read_ack(self):
        return (0, "ok", "停")


class Fake:
    """最小 Console 替身：只保留切换内核用到的那几样东西。"""

    def __init__(self) -> None:
        self.ai_stopped = False
        self._was_alive = False
        self._stopping = False
        self._pending_start = False
        self._restarting = False
        self._auto_restart_at = 0.0
        self._auto_restart_count = 0
        self.proc = None
        self.logs: list[str] = []
        self.spawns: list[str] = []
        self.agent_mode = "drive"
        self.bridge = Bridge()
        self.root = self
        self.lbl_plan = Label()
        self.lbl_why = Label()
        self.lbl_say = Label()
        self.log_pos = 0

    # --- Tk / 日志 stub ---
    def after(self, ms, fn=None):
        if ms == 0 and fn:
            fn()
        return "id"

    def log(self, msg, tag=""):
        self.logs.append(msg)

    def send(self, _cmd, **_kw):
        pass

    def _spawn_kernel(self):
        # 真的起一个睡眠进程当内核，好让 poll() 有真实语义
        self.proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
        self.spawns.append(str(self.proc.pid))

    start_agent = console.Console.start_agent
    stop_agent = console.Console.stop_agent
    _kill_kernels_bg = console.Console._kill_kernels_bg
    _kill_kernels = console.Console._kill_kernels
    _external_kernel = console.Console._external_kernel
    _confirm_stop = console.Console._confirm_stop
    _pid_alive = console.Console._pid_alive


def wait(cond, timeout=8.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def main() -> int:
    c = Fake()
    c._spawn_kernel()
    old = c.proc.pid
    print(f"假内核起来了 pid={old}")
    c.stop_agent()
    print("点了停止，_stopping =", c._stopping)
    # 用户手快：同一瞬间（甚至几毫秒后）又点开始
    c.start_agent()
    print("点了开始，_pending_start =", c._pending_start)

    ok = wait(lambda: len(c.spawns) >= 2)
    print(f"等自动重启: {ok}, spawns={c.spawns}")
    print(f"_stopping={c._stopping} _pending_start={c._pending_start} "
          f"ai_stopped={c.ai_stopped}")

    kp = (TMP / "logs" / "kernel.pid").read_text(encoding="utf-8").strip()
    print(f"kernel.pid 退役检查 = [{kp}]（旧 pid {old}，应不再是它）")

    alive_old = c._pid_alive(old)
    print(f"旧内核还活着？ {alive_old}")

    fail = 0
    if len(c.spawns) < 2:
        print("✗ 停止期间的「开始」没有触发新内核")
        fail = 1
    if c.ai_stopped:
        print("✗ ai_stopped 没复位")
        fail = 1
    if alive_old:
        print("✗ 旧内核没被杀")
        fail = 1
    if kp == str(old):
        print("✗ kernel.pid 仍指向已死的旧 pid（会被 PID 复用误判）")
        fail = 1
    # --- PID 复用：登记文件陈旧、同一个号已被别的进程占用 ---
    print("\n--- PID 复用校验 ---")
    victim = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    kp_path = TMP / "logs" / "kernel.pid"
    kp_path.write_text(str(victim.pid), encoding="utf-8")
    got = c._external_kernel()
    print(f"正例（新鲜登记）: {got} vs {victim.pid} -> {got == victim.pid}")
    if got != victim.pid:
        print("✗ 新鲜登记被误判成非内核")
        fail = 1
    stale = time.time() - 3600
    import os as _os

    _os.utime(kp_path, (stale, stale))
    got = c._external_kernel()
    print(f"反例（登记做旧一小时）: {got} -> {got is None}")
    if got is not None:
        print("✗ 陈旧的 pid 登记仍被当成内核，点开始会被它拦住")
        fail = 1
    victim.kill()

    print("\n--- 日志 ---")
    for line in c.logs:
        print(" ", line)
    if c.proc is not None:
        c.proc.kill()
    print("PASS" if not fail else "FAIL")
    return fail


if __name__ == "__main__":
    raise SystemExit(main())
