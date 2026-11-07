"""回测入口：一条命令跑完所有回归，输出可直接判断的结论。

两条腿各自防不同的退化：
  1. mock —— mod 的 Lua 逻辑（动作链、指令协议）在真机前就能验
  2. llm  —— 模型调用链（请求格式、工具映射、异常兜底）

任何一条失败都会以非零退出码结束，方便外部脚本判断。

注意：这里**没有**离线模拟。以前有第三条腿 simulate（离线存活天数），
后来发现它是手写的假引擎，跟真机偏差大到自欺欺人（石头堆叠、原木进包、
地图密度全是拍脑袋的）。结论一律看真机日志，不看过场动画。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def pick_python() -> str:
    """挑一个能跑 mock 的解释器。

    mock 用 lupa 跑真 Lua，而系统默认的 Python 3.13 没装它；
    GUI/内核用的是 3.11，那边有。这里按"能 import lupa"来判断，
    不硬编码版本号——换机器也不会悄悄降级成"跳过测试"。
    """
    candidates = [
        sys.executable,
        r"C:\Users\ch\AppData\Local\Programs\Python\Python311\python.exe",
        "python",
    ]
    for exe in candidates:
        if not exe:
            continue
        try:
            p = subprocess.run([exe, "-c", "import lupa"], capture_output=True, timeout=20)
            if p.returncode == 0:
                return exe
        except Exception:  # noqa: BLE001
            continue
    return sys.executable


PY = pick_python()


def run(cmd: list[str], timeout: int) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"超时（{timeout}s）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip", default="", help="跳过项，逗号分隔：mock,llm")
    args = ap.parse_args()
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}

    results: list[tuple[str, bool, str]] = []

    if "mock" not in skip:
        rc, out = run([PY, "-u", "tools/mock_test.py"], 180)
        ok = rc == 0 and "全部通过" in out
        fails = [ln.strip() for ln in out.splitlines() if "FAIL" in ln]
        results.append(("mock 动作链", ok, fails[0] if fails else ("通过" if ok else out[-200:])))

    if "llm" not in skip:
        rc, out = run([PY, "-u", "tools/test_llm.py"], 120)
        ok = rc == 0 and "全部通过" in out
        results.append(("模型调用链", ok, "通过" if ok else out[-200:]))

    if "thorny" not in skip:
        rc, out = run([PY, "-u", "tools/test_thorny_and_fish.py"], 120)
        ok = rc == 0 and "通过" in out and "失败 0" in out
        fails = [ln.strip() for ln in out.splitlines() if "FAIL" in ln]
        results.append(("带刺/鱼/怪物肉", ok, fails[0] if fails else ("通过" if ok else out[-200:])))

    if "companion" not in skip:
        rc, out = run([PY, "-u", "tools/test_companion.py"], 120)
        ok = rc == 0 and "通过" in out
        fails = [ln.strip() for ln in out.splitlines() if "FAIL" in ln]
        results.append(("伙伴保护", ok, fails[0] if fails else ("通过" if ok else out[-200:])))

    if "equip" not in skip:
        rc, out = run([PY, "-u", "tools/test_rare_equip.py"], 120)
        ok = rc == 0 and "通过" in out
        fails = [ln.strip() for ln in out.splitlines() if "FAIL" in ln]
        results.append(("稀有装备捡拾", ok, fails[0] if fails else ("通过" if ok else out[-200:])))

    if "walkfood" not in skip:
        rc, out = run([PY, "-u", "tools/test_walk_food.py"], 120)
        ok = rc == 0 and "通过" in out
        fails = [ln.strip() for ln in out.splitlines() if "FAIL" in ln]
        results.append(("探路补食物", ok, fails[0] if fails else ("通过" if ok else out[-200:])))

    print("=" * 62)
    print("  回测结果")
    print("=" * 62)
    bad = 0
    for name, ok, info in results:
        mark = "PASS" if ok else "FAIL"
        if not ok:
            bad += 1
        print(f"  [{mark}] {name:10} {info}")
    print("=" * 62)
    print("  全部通过" if bad == 0 else f"  {bad} 项未通过")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
