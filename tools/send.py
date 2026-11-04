"""手动下发一条指令，用来在真机上点测动作接口。

用法:
    python tools/send.py gather kind=grass
    python tools/send.py gather kind=twigs
    python tools/send.py pickup kind=twigs
    python tools/send.py craft name=campfire
    python tools/send.py cook kind=berries
    python tools/send.py chop radius=15
    python tools/send.py --wait 3 goto x=10 z=-5

加了 --wait 就会等回执并打印结果，否则只写文件、由 Mod 在 0.5 秒内取走。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str]) -> int:
    wait = 0.0
    args = list(argv)
    if "--wait" in args:
        i = args.index("--wait")
        wait = float(args[i + 1])
        del args[i : i + 2]

    if not args:
        print(__doc__)
        return 2

    cmd = args[0]
    fields: dict[str, str] = {}
    for item in args[1:]:
        if "=" not in item:
            print(f"参数格式应为 key=value，收到: {item}")
            return 2
        k, v = item.split("=", 1)
        fields[k.strip()] = v.strip()

    b = FileBridge(GAME_MOD_DIR)
    c = b.send(cmd, **fields)
    print(f"已下发 seq={c.seq} cmd={cmd} {fields}")

    if wait <= 0:
        return 0

    deadline = time.monotonic() + wait
    seen = 0
    while time.monotonic() < deadline:
        ack = b.read_ack()
        if ack is not None:
            seq, result, detail = ack
            if seq >= c.seq and seq != seen:
                seen = seq
                print(f"回执 seq={seq} result={result} detail={detail}")
                lat = b.resolve_latency(seq)
                if lat is not None:
                    print(f"往返延迟 {lat * 1000:.0f} ms")
                if seq == c.seq:
                    return 0
        time.sleep(0.1)

    print("等待回执超时：确认游戏已进入世界，且 experiments/state.json 在刷新")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
