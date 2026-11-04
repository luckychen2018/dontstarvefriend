"""全量抽取游戏数据，按 DLC 分层存成可查的资源表。

和 `extract_knowledge.py` 的区别：那个只抽了配方/食物/生物三类，够用但不全。
这个把**所有 prefab 的组件、标签、掉落、采集产物**都扫下来，按 DLC 分开存。

为什么要分 DLC：
    游戏按 base → DLC0001 → DLC0002 → DLC0003 的顺序覆盖同名文件，
    实际加载哪一套取决于存档类型（RoG / 海难 / 哈姆雷特）。
    同一个 prefab 在不同 DLC 里属性可能不同（比如火把的燃料时长），
    混在一起会把数字搞错。所以每个 DLC 单独一份，查询时按当前模式选。

产出：
    knowledge/game/base.json     RoG（DLC0001）
    knowledge/game/sw.json       海难（DLC0002）
    knowledge/game/hamlet.json   哈姆雷特（DLC0003）

用法:
    python tools/extract_full.py            # 抽全部
    python tools/extract_full.py --dlc sw   # 只抽海难
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GAME = Path(r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\data")
OUT_DIR = ROOT / "knowledge" / "game"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 加载顺序：后面的覆盖前面的，模拟引擎行为
LAYERS = ["scripts", "DLC0001", "DLC0002", "DLC0003"]
DLC_ALIAS = {"base": "DLC0001", "sw": "DLC0002", "hamlet": "DLC0003"}
DLC_DIR = {"base": "DLC0001", "sw": "DLC0002", "hamlet": "DLC0003"}

# ---------------------------------------------------------------- 抽取用正则
COMP = re.compile(r'AddComponent\(\s*"(\w+)"\s*\)')
TAG = re.compile(r'AddTag\(\s*"([\w_]+)"\s*\)')
PICK_PRODUCT = re.compile(r'pickable\.product\s*=\s*"([\w_]+)"')
PICK_DAYS = re.compile(r'pickable\.regentime\s*=\s*([\d.]+)')
EDIBLE = re.compile(r'edible\.(\w+)\s*=\s*(.+)$', re.M)
EQUIP_SLOT = re.compile(r'equippable\.equipslot\s*=\s*([\w.]+)')
MAXHEALTH = re.compile(r"health:SetMaxHealth\(\s*([^)\s]+)\s*\)")
DAMAGE = re.compile(r"combat:SetDefaultDamage\(\s*([^)\s]+)\s*\)")
PERIOD = re.compile(r"combat:SetAttackPeriod\(\s*([^)\s]+)\s*\)")
LOOT_CHANCE = re.compile(r'AddChanceLoot\(\s*"([\w_]+)"\s*,\s*([\d.]+)')
LOOT_ONE = re.compile(r'AddLoot\(\s*"([\w_]+)"')
FUEL = re.compile(r"fueled:SetMaxFuel\(\s*([^)\s]+)\s*\)")
WORK_ACTION = re.compile(r"workable\.action\s*=\s*([\w.]+)")
WORK_LEFT = re.compile(r"workable\.workleft\s*=\s*([\d.]+)")


def _num(expr: str | None, env: dict[str, float]) -> float | None:
    """把 TUNING.X / 简单四则运算求值。算不出来就返回 None，绝不猜。"""
    if not expr:
        return None
    e = re.sub(r"\bTUNING\.([A-Z0-9_]+)\b", lambda m: str(env.get(m.group(1), "None")), expr.strip())
    e = re.sub(r"\b([a-z_][\w]*)\b", lambda m: str(env.get(m.group(1), "None")), e)
    if not re.fullmatch(r"[\d\s+\-*/().]+", e):
        return None
    try:
        return round(float(eval(e)), 3)  # noqa: S307 - 只允许数字与四则运算
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- tuning
def parse_tuning(path: Path) -> dict[str, float]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    env: dict[str, float] = {}

    for _ in range(3):
        for name, expr in re.findall(r"^\s*local\s+([a-z_][\w]*)\s*=\s*([^\n]+)$", text, re.M):
            if name not in env:
                v = _num(expr, env)
                if v is not None:
                    env[name] = v

    body = ""
    for m in re.finditer(r"TUNING\s*=\s*\{", text):
        start = text.index("{", m.start())
        depth, end = 0, len(text)
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end - start > len(body):
            body = text[start + 1 : end]

    for _ in range(4):
        for line in body.splitlines():
            if line.strip().startswith("-"):
                continue
            em = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*([^,\n]+?)\s*,?\s*$", line)
            if em and em.group(1) not in env:
                v = _num(em.group(2), env)
                if v is not None:
                    env[em.group(1)] = v

    seg = env.get("seg_time")
    if seg:
        env.setdefault("DAY_TIME", round(seg * env.get("day_segs", 10), 2))
        env.setdefault("DUSK_TIME", round(seg * env.get("dusk_segs", 4), 2))
        env.setdefault("NIGHT_TIME", round(seg * env.get("night_segs", 2), 2))
    return env


# ---------------------------------------------------------------- prefabs
def parse_prefab(path: Path, tuning: dict[str, float]) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    info: dict = {}
    comps = sorted(set(COMP.findall(text)))
    if comps:
        info["components"] = comps
    tags = sorted(set(TAG.findall(text)))
    if tags:
        info["tags"] = tags

    if "pickable" in comps:
        prod = PICK_PRODUCT.search(text)
        if prod:
            info["picks"] = prod.group(1)
        days = PICK_DAYS.search(text)
        if days:
            d = _num(days.group(1), tuning)
            if d:
                info["regrow_sec"] = d

    if "edible" in comps:
        food: dict = {}
        for key, expr in EDIBLE.findall(text):
            v = _num(expr, tuning)
            if v is not None:
                food[key] = v
            elif re.fullmatch(r'"[A-Z_]+"', expr.strip()):
                food[key] = expr.strip().strip('"')
        if food:
            info["edible"] = food

    if "equippable" in comps:
        slot = EQUIP_SLOT.search(text)
        if slot:
            info["equipslot"] = slot.group(1).split(".")[-1].lower()

    if "health" in comps:
        hp = MAXHEALTH.search(text)
        if hp:
            h = _num(hp.group(1), tuning)
            if h:
                info["max_health"] = h

    if "combat" in comps:
        dmg = DAMAGE.search(text)
        per = PERIOD.search(text)
        combat: dict = {}
        d = _num(dmg.group(1), tuning) if dmg else None
        p = _num(per.group(1), tuning) if per else None
        if d:
            combat["damage"] = d
        if p:
            combat["attack_period"] = p
        if combat:
            info["combat"] = combat

    if "lootdropper" in comps:
        loot = [{"item": i, "chance": float(c)} for i, c in LOOT_CHANCE.findall(text)]
        loot += [{"item": i, "chance": 1.0} for i in LOOT_ONE.findall(text)]
        if loot:
            info["loot"] = loot

    if "fueled" in comps:
        f = FUEL.search(text)
        if f:
            v = _num(f.group(1), tuning)
            if v:
                info["max_fuel"] = v

    if "workable" in comps:
        act = WORK_ACTION.search(text)
        left = WORK_LEFT.search(text)
        work: dict = {}
        if act:
            work["action"] = act.group(1).split(".")[-1]
        if left:
            v = _num(left.group(1), tuning)
            if v:
                work["workleft"] = v
        if work:
            info["workable"] = work

    return info


# ---------------------------------------------------------------- recipes
def parse_recipes(path: Path) -> list[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    text = "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("--"))

    out = []
    for chunk in re.split(r"Recipe\(", text)[1:]:
        m = re.match(r'\s*"([\w_]+)"', chunk)
        if not m:
            continue
        head = chunk[:800]
        ings = {k: (int(float(v)) if float(v) == int(float(v)) else float(v))
                for k, v in re.findall(r'Ingredient\(\s*"([\w_]+)"\s*,\s*([\d.]+)', head)}
        if not ings:
            continue
        tab = re.search(r"RECIPETABS\.([A-Z_]+)", head)
        tech = re.search(r"TECH\.([A-Z_]+)", head)
        num = re.search(r",\s*(\d+)\s*\)\s*$", head.strip())
        out.append({
            "name": m.group(1),
            "ingredients": ings,
            "tab": tab.group(1) if tab else None,
            "tech": tech.group(1) if tech else None,
            "numtogive": int(num.group(1)) if num else 1,
        })
    return out


def build(dlc: str) -> dict:
    """按加载顺序叠加，后面覆盖前面。"""
    stop = LAYERS.index(DLC_DIR[dlc]) + 1
    layers = LAYERS[:stop]

    tuning: dict[str, float] = {}
    prefabs: dict[str, dict] = {}
    recipes: dict[str, dict] = {}

    for layer in layers:
        base = GAME / layer / "scripts"
        if not base.exists():
            continue
        tuning.update(parse_tuning(base / "tuning.lua"))
        for r in parse_recipes(base / "recipes.lua"):
            recipes[r["name"]] = r  # 同名覆盖
        pdir = base / "prefabs"
        if pdir.is_dir():
            for f in pdir.glob("*.lua"):
                info = parse_prefab(f, tuning)
                if info:
                    prefabs[f.stem] = info

    return {
        "dlc": dlc,
        "layers": layers,
        "tuning": dict(sorted(tuning.items())),
        "prefabs": dict(sorted(prefabs.items())),
        "recipes": list(recipes.values()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dlc", choices=["base", "sw", "hamlet", "all"], default="all")
    args = ap.parse_args()

    targets = ["base", "sw", "hamlet"] if args.dlc == "all" else [args.dlc]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for dlc in targets:
        print(f"抽取 {dlc} ...", end=" ", flush=True)
        data = build(dlc)
        out = OUT_DIR / f"{dlc}.json"
        out.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
        size = out.stat().st_size // 1024
        print(f"{len(data['prefabs'])} prefab / {len(data['recipes'])} 配方 / "
              f"{len(data['tuning'])} 常量 → {out.name}（{size} KB）")

    # 抽查几个关键项，确认不是空壳
    sw = json.loads((OUT_DIR / "sw.json").read_text(encoding="utf-8"))
    print("\n抽查（sw）：")
    for name in ("torch", "campfire", "hound", "berrybush", "grass"):
        p = sw["prefabs"].get(name)
        if p:
            print(f"  {name:12} {json.dumps(p, ensure_ascii=False)[:110]}")
        else:
            print(f"  {name:12} <缺失>")
    if "TORCH_FUEL" in sw["tuning"]:
        print(f"  TORCH_FUEL = {sw['tuning']['TORCH_FUEL']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
