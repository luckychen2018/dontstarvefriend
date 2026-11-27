"""观察接口：一次调用就能回答"现在什么情况"。

为什么需要它：AI 跑起来以后，日志是持续增长的，而我（以及任何外部程序）
只能"读文件"，没法真的订阅。每次从头 tail 既慢又会重复消费同一条记录，
判断"有没有卡住/在打转/崩了"还得自己数。这个工具把这些做成一次调用：

  python tools/observe.py            # 快照：状态 + 最近若干条决策 + 统计 + 异常
  python tools/observe.py --since    # 只给上次之后的新内容（增量，自动记游标）
  python tools/observe.py --json     # 机器可读，便于脚本/agent 直接消费
  python tools/observe.py --reset    # 游标归零

它是只读的：不改游戏、不改配置、不动日志，只额外写一个游标文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT_LOG = ROOT / "logs" / "agent.log"
ERR_LOG = ROOT / "logs" / "console_error.log"
CURSOR = ROOT / "logs" / ".observe_cursor"
MOD_DIR = Path(r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe")
STATE = MOD_DIR / "state.json"
ACK = MOD_DIR / "ack.json"
DEATH = MOD_DIR / "death.json"
HITLOG = MOD_DIR / "hitlog.jsonl"

# 一条决策记录以 [HH:MM:SS] 时间戳开头，下面挂着 计划/台词/结果
RE_HEAD = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+(.*)$")
RE_PLAN = re.compile(r"^\s+计划\s+(\w+)\((.*?)\)\s*——\s*(.*)$")
RE_RESULT = re.compile(r"^\s+->\s*(完成|未完成|反射层接管)[：:]?\s*(.*)$")
RE_SAY = re.compile(r"^\s+「(.*)」\s*$")
RE_ACT = re.compile(r"^\s*([✓✗])\s+(.*)$")
RE_ROUND = re.compile(r"^---\s*已运行\s*(\d+)\s*轮\s*\|\s*指令\s*(\d+)\s*条\s*成功\s*(\d+)\s*失败\s*(\d+)")
RE_ERROR = re.compile(r"attempt to (?:index|call|compare)|stack traceback|LUA ERROR")


def _read_text(path: Path, limit: int | None = None) -> str:
    if not path.exists():
        return ""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    if limit is not None:
        text = text[-limit:]
    return text


def parse_records(text: str) -> list[dict]:
    """把日志切成决策记录。解析失败的行直接跳过——日志是给人看的，不该因为
    多了一行格式变化就整个失效。"""
    records: list[dict] = []
    cur: dict | None = None
    for line in text.splitlines():
        m = RE_HEAD.match(line)
        if m:
            if cur:
                records.append(cur)
            cur = {"time": m.group(1), "brief": m.group(2).strip(),
                   "plan": None, "args": "", "why": "", "result": "", "detail": "",
                   "says": [], "acts": []}
            continue
        if cur is None:
            continue
        m = RE_PLAN.match(line)
        if m:
            cur["plan"], cur["args"], cur["why"] = m.group(1), m.group(2), m.group(3)
            continue
        m = RE_RESULT.match(line)
        if m:
            cur["result"], cur["detail"] = m.group(1), m.group(2)
            continue
        m = RE_SAY.match(line)
        if m:
            cur["says"].append(m.group(1))
            continue
        m = RE_ACT.match(line)
        if m:
            cur["acts"].append(f"{m.group(1)} {m.group(2)}")
    if cur:
        records.append(cur)
    return records


def read_state() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    # 用文件 mtime 判新鲜度：state.ts 是 os.time() 的整秒值，15Hz 写盘也会
    # 显示成 0~1s，像"数据很旧"；mtime 才有毫秒级真值。
    try:
        age = time.time() - STATE.stat().st_mtime
    except OSError:
        age = 9e9
    w = data.get("world") or {}
    p = data.get("player") or {}
    return {
        "ok": True,
        "age_sec": round(age, 1),
        "fresh": age < 8,
        "day": w.get("day"),
        "phase": w.get("phase"),
        "season": w.get("season"),
        "hp": p.get("health"),
        "hunger": p.get("hunger"),
        "sanity": p.get("sanity"),
        "pos": [round(float(p.get("x") or 0)), round(float(p.get("z") or 0))],
        "equipped": p.get("equipped"),
        "bag_slots": len(p.get("inventory") or []),
        "counts": p.get("counts") or {},
        "entities": len(data.get("entities") or []),
    }


def _pid_alive(pid: int) -> bool:
    """只看这个 PID 还活着没有。纯 Win32 调用，不起子进程。"""
    if pid <= 0:
        return False
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def kernel_alive() -> bool | None:
    """真正的"AI 内核在跑吗"。

    不能用"有没有 python 进程"判断——观察工具自己就是 python，
    那样永远返回"在跑"，把最关键的"它其实已经停了"的结论吃掉。
    所以读内核自己落的 PID 登记文件，再逐个判活。拿不到就返回 None（未知）。

    **这里以前是起 powershell 查命令行。** 后果很严重：网页看板每 2 秒轮询
    /api/state，于是屏幕上每 2 秒弹一个控制台窗口，用户连字都打不了。
    判活是高频操作，绝不能起进程。
    """
    pids: list[int] = []
    reg = ROOT / "logs" / "kernels"
    for f in reg.glob("*.pid"):
        try:
            pids.append(int(f.read_text(encoding="utf-8").strip()))
        except Exception:  # noqa: BLE001
            continue
    try:
        pids.append(int((ROOT / "logs" / "kernel.pid").read_text(encoding="utf-8").strip()))
    except Exception:  # noqa: BLE001
        pass
    if not pids:
        return False
    return any(_pid_alive(p) for p in pids)


def read_ack() -> dict:
    try:
        txt = ACK.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for line in txt.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def summarize(records: list[dict]) -> dict:
    skills: dict[str, int] = {}
    ok = fail = preempt = 0
    for r in records:
        if r["plan"]:
            skills[r["plan"]] = skills.get(r["plan"], 0) + 1
        if r["result"] == "完成":
            ok += 1
        elif r["result"] == "未完成":
            fail += 1
        elif r["result"] == "反射层接管":
            preempt += 1
    return {
        "records": len(records),
        "ok": ok,
        "fail": fail,
        "preempt": preempt,
        "skills": dict(sorted(skills.items(), key=lambda kv: -kv[1])),
    }


def anomalies(records: list[dict], state: dict, kernel_alive: bool | None) -> list[str]:
    """把"需要人管"的情况挑出来。这些判断都是踩过的坑，不是通用规则。"""
    out: list[str] = []

    if records:
        # 同一套计划连续重复。args 里有半径，半径一直在涨也算同一件事——
        # 那正是"采集失败后反复扩大搜索"的典型形态。
        sigs = [f'{r["plan"]}({re.sub(r"radius=[0-9.]+", "radius=*", r["args"])})'
                for r in records if r["plan"]]
        run, best, best_sig = 1, 1, ""
        for i in range(1, len(sigs)):
            if sigs[i] == sigs[i - 1]:
                run += 1
                if run > best:
                    best, best_sig = run, sigs[i]
            else:
                run = 1
        if best >= 5:
            out.append(f"可能存在打转：{best_sig} 连续出现 {best} 次")

        # 同类失败连成串，通常是缺少前置条件（没工具/没材料）而目标不放弃
        streak, last = 0, ""
        for r in records:
            if r["result"] == "未完成":
                key = r["plan"] or ""
                streak = streak + 1 if key == last else 1
                last = key
                if streak >= 4:
                    out.append(f"连续失败：{last} 已失败 {streak} 次")
                    break

    # 状态不新鲜 = 游戏在菜单/暂停，任何"AI 不动作"的结论都不成立
    if state.get("ok") and state.get("age_sec", 0) > 30:
        out.append(f"状态已 {state['age_sec']:.0f}s 未更新（游戏多半在菜单或已暂停）")

    # 内核活着但日志不动 = 卡住；内核死了 = 没在跑
    if kernel_alive is True and records:
        try:
            last_ts = time.strptime(records[-1]["time"], "%H:%M:%S")
            now = time.localtime()
            delta = (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
                     - (last_ts.tm_hour * 3600 + last_ts.tm_min * 60 + last_ts.tm_sec)) % 86400
            if delta > 120:
                out.append(f"内核在跑但日志已 {delta}s 没更新（可能卡在某个技能里）")
        except Exception:  # noqa: BLE001
            pass

    err = _read_text(ERR_LOG, limit=4000)
    hits = [ln for ln in err.splitlines() if RE_ERROR.search(ln)]
    if hits:
        out.append(f"错误日志有 {len(hits)} 条报错，最新：{hits[-1][:90]}")
    return out


def fmt_state(s: dict) -> str:
    if not s.get("ok"):
        return f"状态：读不到（{s.get('error', '?')}）"
    flag = "新鲜" if s.get("fresh") else f"滞后 {s['age_sec']:.0f}s"
    bag = " ".join(f"{k}×{v}" for k, v in list((s.get("counts") or {}).items())[:8]) or "空"
    return (f"状态[{flag}] D{s.get('day')} {s.get('phase')} · "
            f"hp {s.get('hp')} 饱 {s.get('hunger')} 智 {s.get('sanity')} · "
            f"手 {s.get('equipped') or '空'} · 包 {s.get('bag_slots')}格 {bag} · "
            f"({s['pos'][0]},{s['pos'][1]})")


def fmt_record(r: dict) -> str:
    line = f"{r['time']} "
    if r["plan"]:
        line += f"{r['plan']}({r['args']})"
        if r["why"]:
            line += f" —— {r['why']}"
    else:
        line += r["brief"][:60]
    if r["result"]:
        line += f"  [{r['result']}]"
        if r["detail"]:
            line += f" {r['detail'][:50]}"
    return line


def main() -> int:
    ap = argparse.ArgumentParser(description="观察接口：状态 + 增量日志 + 异常")
    ap.add_argument("--since", action="store_true", help="只输出上次之后的新内容")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--reset", action="store_true", help="游标归零")
    ap.add_argument("--lines", type=int, default=12, help="快照模式显示最近几条决策")
    args = ap.parse_args()

    if args.reset and CURSOR.exists():
        CURSOR.unlink()

    text = _read_text(AGENT_LOG)
    offset = 0
    if args.since and CURSOR.exists():
        try:
            offset = int(CURSOR.read_text(encoding="utf-8").strip() or 0)
        except Exception:  # noqa: BLE001
            offset = 0
    if offset > len(text.encode("utf-8")):
        offset = 0  # 日志被清空/轮转过，从头来
    chunk = text.encode("utf-8")[offset:].decode("utf-8", errors="replace")

    new_records = parse_records(chunk)
    all_records = parse_records(text)
    state = read_state()
    alive = kernel_alive()
    warns = anomalies(all_records[-40:], state, alive)
    stats = summarize(all_records)

    if args.since:
        CURSOR.write_text(str(len(text.encode("utf-8"))), encoding="utf-8")

    picked = new_records if args.since else all_records[-max(1, args.lines):]

    if args.json:
        print(json.dumps({
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kernel_alive": alive,
            "state": state,
            "ack": read_ack(),
            "stats": stats,
            "anomalies": warns,
            "records": picked,
            "new_bytes": len(chunk.encode("utf-8")) if args.since else None,
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"=== 观察快照 {time.strftime('%H:%M:%S')} ===")
    state_txt = ("未知" if alive is None else ("在跑" if alive else "未运行"))
    print(f"内核：{state_txt} · 状态文件：{STATE}")
    print(fmt_state(state))
    print(f"累计：{stats['records']} 条决策 · 完成 {stats['ok']} / 未完成 {stats['fail']}"
          f" / 反射 {stats['preempt']}")
    if stats["skills"]:
        print("技能分布：" + " ".join(f"{k}×{v}" for k, v in list(stats["skills"].items())[:8]))
    if warns:
        print("\n⚠ 异常")
        for w in warns:
            print(f"  - {w}")
    if picked:
        print(f"\n--- {'新增' if args.since else '最近'} {len(picked)} 条 ---")
        for r in picked:
            print("  " + fmt_record(r))
    elif args.since:
        print("\n（没有新记录）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
