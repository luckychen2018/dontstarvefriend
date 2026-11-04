"""把探针部署到游戏目录。

为什么需要这一步：项目里的 probe/ 是**源**，游戏加载的是
<game>/mods/aiprobe/ 下的**副本**。改完源不部署，等于没改——
而且这种"改了没生效"会伪装成逻辑 bug，最费时间。

只拷 mod 文件，不碰状态交换区（state.json / cmd.json / ack.json /
autoload.txt 都在同一个目录里，拷过去会把正在跑的会话冲掉）。

用法:
    python tools/deploy_mod.py            # 部署
    python tools/deploy_mod.py --check    # 只看差异，不拷
"""

from __future__ import annotations

import argparse
import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "probe"

# 游戏目录。改成自己的路径也行：
#   python tools/deploy_mod.py --game "D:/SteamLibrary/steamapps/common/dont_starve"
DEFAULT_GAME = Path(
    r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve"
)

# 只部署这些文件。状态交换区的文件永远不碰。
FILES = ("modmain.lua", "modinfo.lua")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", default=str(DEFAULT_GAME))
    ap.add_argument("--check", action="store_true", help="只比较，不复制")
    args = ap.parse_args()

    dest = Path(args.game) / "mods" / "aiprobe"
    if not dest.exists():
        print(f"目标目录不存在：{dest}")
        print("用 --game 指定游戏目录")
        return 1

    changed = []
    for name in FILES:
        s = SRC / name
        d = dest / name
        if not s.exists():
            print(f"源文件缺失：{s}")
            return 1
        same = d.exists() and filecmp.cmp(s, d, shallow=False)
        if same:
            print(f"  相同  {name}")
        else:
            changed.append(name)
            print(f"  不同  {name}"
                  + (f"（目标 {d.stat().st_size}B → 源 {s.stat().st_size}B）"
                     if d.exists() else "（目标缺失）"))

    if not changed:
        print("已是最新。")
        return 0
    if args.check:
        print(f"\n有 {len(changed)} 个文件需要部署（--check 模式不复制）")
        return 0

    for name in changed:
        shutil.copy2(SRC / name, dest / name)
        print(f"  已部署 {name}")
    print(f"\n部署完成：{dest}")
    print("提示：mod 改动需要重启游戏（或重开世界）才生效。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
