# -*- coding: utf-8 -*-
"""用 mod 通道（state.json）给视觉通道（截图字形）打标签，自动扩充模板库。

思路就是这项目的「二元结构」：两条独立通道。视觉通道负责切字形，
但字形库不全（缺 6，2/3/5/7/9 各只有 1 份样本）时会错认。
state.json 里有精确数值，同一时刻截一帧，就能反推这一帧应该是哪个数字。

约束（宁可少收，不可错收）：
  1. 必须 in_game（金色环带在）；
  2. 隔 2.3s 抓两帧，三行数字的**位图必须逐像素完全相同** —— 说明这 2.3s 里屏幕
     上的数值没变过；mod 每 2.0s 采一次样（SAMPLE_INTERVAL），所以这窗口里必然
     落进过一次采样，state.json 的 ts 落在窗口内时，它的值 == 屏幕的值；
  3. 字形盒数量必须正好等于期望数字的位数 —— 少一个盒说明切漏了，整条丢弃；
  4. 期望值 = ceil(state 值)（widgets/badge.lua: num:SetString(math.ceil(val*max))）。

这条链是「二元结构」的直接用法：视觉通道切字形，mod 通道给真值。

用法：
    python tools/calibrate_digits.py --rounds 40 --interval 1.0
    python tools/calibrate_digits.py --dry          # 只看会收什么，不写文件
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "agent"))

import vision  # noqa: E402
from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402

FIELDS = ("hunger", "sanity", "health")
BANK_PATH = vision.TEMPLATE_PATH


def load_bank() -> dict[str, list[np.ndarray]]:
    return vision.load_templates(BANK_PATH)


def save_bank(bank: dict[str, list[np.ndarray]]) -> None:
    out = {}
    for ch in sorted(bank):
        seen, arrs = set(), []
        for t in bank[ch]:
            key = t.tobytes()
            if key in seen:
                continue
            seen.add(key)
            arrs.append([[int(v) for v in row] for row in t])
        if arrs:
            out[ch] = arrs
    BANK_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=0), encoding="utf-8")


def expected_int(v):
    if v is None:
        return None
    try:
        return int(math.ceil(float(v) - 1e-9))
    except (TypeError, ValueError):
        return None


def frame_boxes(gray):
    """三行数字的 {field: [(box, obs), ...]}，只保留位数对齐的行。"""
    out = {}
    for f in FIELDS:
        xs = vision.HUD_X[f]
        boxes = [b for b in vision._segment_row(gray, vision.BAND_Y, xs) if xs - 5 <= b[0] < xs + 55][:3]
        out[f] = [(b, vision._normalize(gray, *b)) for b in boxes]
    return out


def same_frame(a, b) -> bool:
    if set(a) != set(b):
        return False
    for f in a:
        if len(a[f]) != len(b[f]):
            return False
        for (_, oa), (_, ob) in zip(a[f], b[f]):
            if oa.shape != ob.shape or int(np.count_nonzero(oa != ob)):
                return False
    return True


def wait_fresh(bridge, t0, timeout=4.0):
    """等 mod 在 t0 之后写一次 state.json（SAMPLE_INTERVAL=2.0s），返回 (state, ts)。"""
    deadline = time.time() + timeout
    state, ts = {}, None
    while True:
        state = bridge.read_state(force=True) or {}
        ts = state.get("ts")
        try:
            if ts is not None and float(ts) >= t0:
                return state, float(ts)
        except (TypeError, ValueError):
            pass
        if time.time() > deadline:
            return state, None
        time.sleep(0.2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args(argv)

    import cv2

    bank = load_bank()
    bridge = FileBridge(GAME_MOD_DIR)
    added = {str(d): 0 for d in range(10)}
    rejected = {"not_in_game": 0, "unstable": 0, "stale": 0, "misaligned": 0, "faint": 0}
    kept = 0

    for i in range(args.rounds):
        try:
            hud, img = vision.snapshot()
        except Exception as exc:  # noqa: BLE001
            print("  [%02d] snapshot failed: %s: %s" % (i, type(exc).__name__, exc))
            time.sleep(args.interval)
            continue
        if not hud.get("in_game"):
            rejected["not_in_game"] += 1
            print("  [%02d] 不在游戏内，跳过" % i)
            time.sleep(args.interval)
            continue
        t0 = time.time()
        f1 = frame_boxes(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
        time.sleep(2.3)
        # 先等 mod 在窗口内落一次样，再抓第二帧 —— 这样 ts ∈ [t0, t1] 时，
        # 采样时刻的那一帧数字与 t0/t1 两帧完全相同，值必然一致。
        state, ts = wait_fresh(bridge, t0)
        try:
            hud2, img2 = vision.snapshot()
        except Exception as exc:  # noqa: BLE001
            print("  [%02d] 第二帧失败: %s" % (i, type(exc).__name__))
            continue
        if not hud2.get("in_game"):
            rejected["not_in_game"] += 1
            continue
        t1 = time.time()
        f2 = frame_boxes(cv2.cvtColor(img2, cv2.COLOR_BGR2GRAY))

        if not same_frame(f1, f2):
            rejected["unstable"] += 1
            print("  [%02d] 窗口内数字变了，丢弃" % i)
            time.sleep(args.interval)
            continue
        player = (state or {}).get("player") or {}
        if ts is None or not (t0 <= float(ts) <= t1 + 0.5):
            rejected["stale"] += 1
            print("  [%02d] state.ts=%s 不在窗口 [%.0f,%.0f]，丢弃" % (i, ts, t0, t1))
            time.sleep(args.interval)
            continue

        line = []
        pending = []
        for f in FIELDS:
            want = expected_int(player.get(f))
            boxes = f2.get(f) or []
            if want is None:
                continue
            digits = str(want)
            if len(digits) != len(boxes):
                rejected["misaligned"] += 1
                line.append("%s=?(%d盒/%s)" % (f, len(boxes), digits))
                continue
            if any(int(o.sum()) < 8 for _, o in boxes):
                rejected["faint"] += 1
                line.append("%s=?(字形太淡)" % f)
                continue
            for ch, (_, obs) in zip(digits, boxes):
                pending.append((ch, obs))
            line.append("%s=%s" % (f, want))
        if not pending:
            print("  [%02d] %s" % (i, " ".join(line) or "无有效数字"))
            time.sleep(args.interval)
            continue

        new = 0
        for ch, obs in pending:
            if any(int(np.count_nonzero(obs != t)) == 0 for t in bank.get(ch, [])):
                continue
            bank.setdefault(ch, []).append(obs)
            added[ch] += 1
            new += 1
        kept += 1
        print("  [%02d] %s  收了 %d 个字形" % (i, " ".join(line), new))
        time.sleep(args.interval)

    total = sum(len(v) for v in bank.values())
    print("\n有效帧 %d，本次新增 %d 个字形" % (kept, sum(added.values())))
    print("丢弃统计: %s" % {k: v for k, v in rejected.items() if v})
    print("新增分布: %s" % {k: v for k, v in added.items() if v})
    print("现有模板: %s（共 %d）" % ({k: len(v) for k, v in sorted(bank.items())}, total))
    missing = [str(d) for d in range(10) if not bank.get(str(d))]
    if missing:
        print("仍然缺: %s" % ",".join(missing))
    if args.dry:
        print("--dry：不写文件")
        return 0
    save_bank(bank)
    print("已写入 %s" % BANK_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
