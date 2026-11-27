"""从游戏自带的 .po 语言文件里抽出 prefab 的中文名。

为什么要这么干：覆盖层要在框上写字，而"grass"这种内部 id 玩家看不懂。
自己手抄一张表必然漏（世界里有 100+ 种 prefab），而游戏自己就有全量表——
`data/scripts/languages/chinese_s.po` 里每一条都带完整 Lua 路径：

    #. STRINGS.NAMES.GRASS
    msgctxt "STRINGS.NAMES.GRASS"
    msgid "Grass"
    msgstr "草"

所以直接抄游戏，别抄我。产出 knowledge/prefab_names.json：

    {"GRASS": "草", ...}

键保持游戏原样大写（游戏内部就是 `STRINGS.NAMES[string.upper(prefab)]`），
查表时由 overlay 负责转大小写。

用法：
    python tools/extract_names.py            # 写 knowledge/prefab_names.json
    python tools/extract_names.py --check    # 只打印统计，不落盘
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GAME = r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve"
OUT = os.path.join(ROOT, "knowledge", "prefab_names.json")

# 单语言装不进 zh：这里按优先级排，靠前的先把位置占了
PO_ORDER = ("chinese_s.po", "chinese_t.po")

_UNESC = {
    "\\n": "\n", "\\t": "\t", "\\r": "\r", '\\"': '"', "\\\\": "\\",
}


def unescape(s: str) -> str:
    def sub(m: re.Match) -> str:
        return _UNESC.get(m.group(0), m.group(0))

    return re.sub(r'\\[ntr"\\]', sub, s)


def parse_po(path: str) -> list[tuple[str, str]]:
    """返回 [(msgctxt, msgstr), ...]。

    .po 允许 "字段续行"——msgstr 后面跟若干纯字符串行都算同一条。
    这里不用第三方库，手写一个够用的状态机，出错就走异常不要静默跳过。
    """
    out: list[tuple[str, str]] = []
    ctx: str | None = None
    key: str | None = None

    def flush() -> None:
        nonlocal ctx, key
        if ctx and key is not None:
            out.append((ctx, key))
        ctx, key = None, None

    with open(path, encoding="utf-8-sig") as fp:
        for raw in fp:
            line = raw.rstrip("\n")
            if not line.strip():
                flush()
                continue
            if line.startswith("#"):
                flush()
                continue
            m = re.match(r'^(msgctxt|msgid|msgstr)\s+"(.*)"$', line)
            if m:
                kind, body = m.group(1), unescape(m.group(2))
                if kind == "msgctxt":
                    flush()
                    ctx = body
                elif kind == "msgstr":
                    if ctx:
                        key = body
                # msgid 只是源串，msgstr 才是译文，不需要单独存
                continue
            m = re.match(r'^"(.*)"$', line)
            if m and ctx is not None and key is not None:
                key += unescape(m.group(1))
                continue
            # 续行出现在 msgstr 之前（msgid 多行）时直接丢弃
    flush()
    return out


def pick_po() -> str | None:
    base = os.path.join(GAME, "data", "scripts", "languages")
    for name in PO_ORDER:
        p = os.path.join(base, name)
        if os.path.isfile(p):
            return p
    return None


def build() -> dict[str, str]:
    po = pick_po()
    if not po:
        raise SystemExit(f"找不到语言文件：{base} 下没有 {PO_ORDER}")
    names: dict[str, str] = {}
    for ctx, text in parse_po(po):
        prefix = "STRINGS.NAMES."
        if not ctx.startswith(prefix):
            continue
        ident = ctx[len(prefix):]
        if not ident or text.strip() == "":
            continue
        # 只收单层的（NAMES.FOO），NAMES.FOO.BAR 之类没见过但顺手挡掉
        if "." in ident:
            continue
        names.setdefault(ident, text.strip())
    return names


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只统计不落盘")
    args = ap.parse_args()

    names = build()
    if not names:
        print("一条都没抽到，先看 msgctxt 前缀是不是 STRINGS.NAMES.", file=sys.stderr)
        return 1

    print(f"抽出 {len(names)} 个 prefab 名（源：{os.path.basename(pick_po() or '?')}）")
    for probe in ("GRASS", "SAPLING", "FLOWER", "BEEHIVE", "TREE", "ROCK1",
                  "BERRIES", "CARROT", "SPIDER", "PIGMAN"):
        hit = names.get(probe)
        print(f"  {probe:<12} -> {hit if hit is not None else '(无)'}")

    if args.check:
        return 0

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fp:
        json.dump(names, fp, ensure_ascii=False, indent=0, sort_keys=True)
        fp.write("\n")
    print(f"已写入 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
