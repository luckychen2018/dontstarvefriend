"""验收：人物在走的时候，覆盖层是否跟着刷新（逐帧跟手）。

做法：让 mod 发 WALKTO 让人物自己走一段，然后开覆盖层连续画 5 秒，
在 t≈1.5s 和 t≈4.5s 各抓一张整屏（含覆盖层），同时记下那一刻
state.json 里的人位置和若干个框的屏幕坐标。

判据（脚本自己检查，不靠眼看）：
  1. 两张图不同（覆盖层确实在重画，不是卡住的静态图）
  2. 人位置变了（确实在走）
  3. 同一棵树/花的框，屏幕坐标跟着人位移平移（框跟实体走，不是乱跳）

用法: python -m tools.verify_move
"""
from __future__ import annotations

import ctypes
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import overlay as ov_mod  # noqa: E402
from agent.bridge import FileBridge  # noqa: E402

ROOT = Path(r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe")
OUT = Path(__file__).resolve().parents[1] / "shots"
u32 = ov_mod.u32


def snapshot(st: dict) -> dict:
    ents = st.get("entities") or []
    return {
        "t": time.time(),
        "player": [st["player"]["x"], st["player"]["z"]],
        "boxes": {
            f'{e["prefab"]}@{e["x"]:.1f},{e["z"]:.1f}': e.get("box")
            for e in ents if e.get("box")
        },
    }


def main() -> int:
    OUT.mkdir(exist_ok=True)
    b = FileBridge(ROOT)
    st = b.read_state(force=True)
    if not st or st["player"]["health"] <= 0:
        print("人物不在活着的状态，先玩游戏再验", file=sys.stderr)
        return 2

    px, pz = st["player"]["x"], st["player"]["z"]
    # 往 +x 走 25 格：一条足够长、不会立刻到头的路
    b.send("goto", x=round(px + 25, 1), z=round(pz, 1))
    time.sleep(0.8)
    print(f"发自 goto ({px + 25:.0f}, {pz:.0f})，人物开始走")

    ov = ov_mod.Overlay(fps=20.0, panel=True)
    ov.create()
    if not ov.find_game():
        print("没找到游戏窗口", file=sys.stderr)
        return 3

    marks = []          # [(png_path, snapshot_dict)]
    due = [1.5, 4.5]    # 抓图时刻（秒，相对开跑）
    t_start = time.time()
    frames = 0

    while time.time() - t_start < 5.0:
        t0 = time.time()
        x, y = ov.attach_game()
        if x is None:
            print("游戏窗口不见了", file=sys.stderr)
            return 4
        r = ov_mod.wt.RECT()
        u32.GetClientRect(ov.hwnd_game, ctypes.byref(r))
        cw, ch = r.right, r.bottom
        if cw <= 0 or ch <= 0:
            time.sleep(0.1)
            continue
        ov._ensure_surface(cw, ch)
        st = ov.read_state()
        age = time.time() - float(st.get("ts") or 0) if st else 9e9
        ov.render(st, age)
        ov._commit(x, y)
        ov._pump()
        frames += 1

        el = time.time() - t_start
        if due and el >= due[0]:
            due.pop(0)
            p = OUT / f"move_{len(marks) + 1}.png"
            ov._save_shot(x, y, cw, ch, str(p))
            marks.append((p, snapshot(st) if st else None))

        sleep = 0.05 - (time.time() - t0)
        if sleep > 0:
            time.sleep(sleep)

    try:
        u32.DestroyWindow(ov.hwnd)
    except Exception:
        pass

    print(f"画了 {frames} 帧，抓到 {len(marks)} 张")
    if len(marks) < 2:
        return 5

    (p1, s1), (p2, s2) = marks[0], marks[1]
    rep = {"frames": frames, "shots": [str(p1), str(p2)], "a": s1, "b": s2}

    # 1. 两张图是否不同
    from PIL import Image
    import numpy as np
    a = np.asarray(Image.open(p1).convert("RGB"), dtype=np.int16)
    c = np.asarray(Image.open(p2).convert("RGB"), dtype=np.int16)
    diff = (np.abs(a - c).sum(axis=2) > 24).mean()
    rep["pixel_diff_ratio"] = round(float(diff), 4)

    # 2. 人有没有动
    dx = s2["player"][0] - s1["player"][0]
    dz = s2["player"][1] - s1["player"][1]
    rep["player_delta"] = [round(dx, 2), round(dz, 2)]

    # 3. 框有没有跟着平移：找两张都有的、且没走出屏幕的实体
    common = [k for k in s1["boxes"] if k in s2["boxes"]]
    shifts, moved = [], 0
    for k in common:
        b1, b2 = s1["boxes"][k], s2["boxes"][k]
        cx1, cy1 = (b1[0] + b1[2]) / 2, (b1[1] + b1[3]) / 2
        cx2, cy2 = (b2[0] + b2[2]) / 2, (b2[1] + b2[3]) / 2
        if abs(cx1 - cx2) > 1.5 or abs(cy1 - cy2) > 1.5:
            moved += 1
            shifts.append([round(cx2 - cx1, 1), round(cy2 - cy1, 1)])
    rep["common_entities"] = len(common)
    rep["boxes_moved"] = moved
    rep["shift_samples"] = shifts[:6]

    ok = (diff > 0.002 and abs(dx) + abs(dz) > 0.5 and moved >= max(1, len(common) // 2))
    rep["verdict"] = "PASS" if ok else "FAIL"
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    (OUT / "move_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
