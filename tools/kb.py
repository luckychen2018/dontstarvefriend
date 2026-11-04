"""游戏数据查询。命令行入口，人能用，脚本也能用。

为什么要有它：全量数据有 800+ prefab、500+ 配方、2000 个常量，
塞进 prompt 是不可能的，但"火把怎么造""猎犬多强"这种问题每分钟都会遇到。
所以数据躺在 JSON 里，按需查。

用法:
    python tools/kb.py torch                 # 查一个 prefab
    python tools/kb.py --recipe torch        # 查配方
    python tools/kb.py --tune TORCH_FUEL     # 查常量
    python tools/kb.py --grep 火把            # 按中文名/说明搜
    python tools/kb.py --danger              # 列出所有主动攻击的怪
    python tools/kb.py --food                # 列出能吃的
    python tools/kb.py --stat                # 数据规模
    python tools/kb.py --dlc base torch      # 换 DLC 查

DLC 选择很重要：同一个 prefab 在不同 DLC 里属性可能不同。
base=巨人国(RoG) / sw=海难 / hamlet=哈姆雷特。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "knowledge" / "game"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_cache: dict[str, dict] = {}


def load(dlc: str = "sw") -> dict:
    if dlc in _cache:
        return _cache[dlc]
    path = DATA / f"{dlc}.json"
    if not path.exists():
        print(f"没有 {path}，先跑 python tools/extract_full.py")
        raise SystemExit(1)
    data = json.loads(path.read_text(encoding="utf-8"))
    _cache[dlc] = data
    return data


def _fmt_prefab(name: str, info: dict) -> str:
    out = [f"■ {name}"]

    if "max_health" in info:
        out.append(f"  血量      {info['max_health']:g}")
    if "combat" in info:
        c = info["combat"]
        dmg = c.get("damage")
        per = c.get("attack_period")
        line = f"  攻击      {dmg:g} 伤害" if dmg else "  攻击      —"
        if per:
            line += f" / {per:g}s 一次"
        out.append(line)
    if "edible" in info:
        e = info["edible"]
        parts = []
        for k, label in (("hungervalue", "饱食"), ("healthvalue", "血"), ("sanityvalue", "理智")):
            if k in e:
                parts.append(f"{label} {e[k]:g}")
        if e.get("foodtype"):
            parts.append(str(e["foodtype"]))
        out.append(f"  食物      {' / '.join(parts) if parts else '可食用'}")
    if "equipslot" in info:
        out.append(f"  装备位    {info['equipslot']}")
    if "max_fuel" in info:
        out.append(f"  燃料上限  {info['max_fuel']:g} 秒")
    if "picks" in info:
        line = f"  采集产出  {info['picks']}"
        if "regrow_sec" in info:
            line += f"（{info['regrow_sec']:g}s 后再生）"
        out.append(line)
    if "workable" in info:
        w = info["workable"]
        out.append(f"  可作业    {w.get('action', '?')} ×{w.get('workleft', '?')}")
    if info.get("loot"):
        items = ", ".join(f"{l['item']}" + (f"({l['chance']:.0%})" if l["chance"] < 1 else "")
                          for l in info["loot"][:6])
        out.append(f"  掉落      {items}")
    if info.get("tags"):
        out.append(f"  标签      {' '.join(info['tags'][:10])}")
    if info.get("components"):
        out.append(f"  组件      {' '.join(info['components'])}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("prefab", nargs="?", help="要查的 prefab 名")
    ap.add_argument("--dlc", default="sw", choices=["base", "sw", "hamlet"])
    ap.add_argument("--recipe", metavar="NAME", help="查配方")
    ap.add_argument("--tune", metavar="KEY", help="查常量（不区分大小写，模糊匹配）")
    ap.add_argument("--grep", metavar="TEXT", help="在 prefab 名里搜")
    ap.add_argument("--danger", action="store_true", help="列出主动攻击的生物")
    ap.add_argument("--food", action="store_true", help="列出可食用物品")
    ap.add_argument("--stat", action="store_true")
    args = ap.parse_args()

    d = load(args.dlc)
    print(f"[{args.dlc}] layers={'→'.join(d['layers'])}\n")

    if args.stat:
        print(f"prefab  {len(d['prefabs'])}")
        print(f"配方    {len(d['recipes'])}")
        print(f"常量    {len(d['tuning'])}")
        foods = sum(1 for p in d["prefabs"].values() if "edible" in p)
        hostile = sum(1 for p in d["prefabs"].values()
                      if "hostile" in (p.get("tags") or []) and "combat" in p)
        print(f"可食用  {foods}")
        print(f"敌对生物 {hostile}")
        return 0

    if args.recipe:
        r = next((x for x in d["recipes"] if x["name"] == args.recipe), None)
        if not r:
            print(f"没有配方 {args.recipe}")
            return 1
        ings = " + ".join(f"{k}×{v:g}" for k, v in r["ingredients"].items())
        print(f"■ {r['name']}")
        print(f"  材料  {ings}")
        print(f"  分类  {r.get('tab')}   科技  {r.get('tech')}")
        p = d["prefabs"].get(r["name"])
        if p:
            print()
            print(_fmt_prefab(r["name"], p))
        return 0

    if args.tune:
        key = args.tune.upper()
        hits = [(k, v) for k, v in d["tuning"].items() if key in k]
        if not hits:
            print(f"没找到 {args.tune}")
            return 1
        for k, v in sorted(hits)[:30]:
            print(f"  {k:34} = {v:g}")
        return 0

    if args.danger:
        rows = []
        for name, p in d["prefabs"].items():
            if "hostile" not in (p.get("tags") or []):
                continue
            if "combat" not in p:
                continue
            rows.append((p.get("combat", {}).get("damage", 0), name, p))
        for dmg, name, p in sorted(rows, reverse=True)[:20]:
            hp = p.get("max_health")
            print(f"  {name:20} 伤害 {dmg:>5g}   血量 {hp if hp is not None else '?':>6}"
                  f"   间隔 {p.get('combat', {}).get('attack_period', '?')}")
        print(f"\n共 {len(rows)} 个敌对生物")
        return 0

    if args.food:
        rows = [(p.get("edible", {}).get("hungervalue", 0), n, p)
                for n, p in d["prefabs"].items() if "edible" in p]
        for h, name, p in sorted(rows, reverse=True)[:25]:
            e = p["edible"]
            print(f"  {name:22} 饱食 {h:>6.1f}  血 {e.get('healthvalue', 0):>5.1f}"
                  f"  智 {e.get('sanityvalue', 0):>5.1f}  {e.get('foodtype', '')}")
        print(f"\n共 {len(rows)} 种可食用")
        return 0

    if args.grep:
        hits = [n for n in d["prefabs"] if args.grep.lower() in n.lower()]
        for n in hits[:40]:
            print(f"  {n}")
        print(f"\n{len(hits)} 个匹配")
        return 0

    if args.prefab:
        p = d["prefabs"].get(args.prefab)
        if not p:
            print(f"没有 {args.prefab}")
            near = [n for n in d["prefabs"] if args.prefab.lower() in n.lower()][:8]
            if near:
                print("相近的：" + "、".join(near))
            return 1
        print(_fmt_prefab(args.prefab, p))
        r = next((x for x in d["recipes"] if x["name"] == args.prefab), None)
        if r:
            ings = " + ".join(f"{k}×{v:g}" for k, v in r["ingredients"].items())
            print(f"\n  配方      {ings}")
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
