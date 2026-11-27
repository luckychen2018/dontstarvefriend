"""游戏数据查询层。

数据来源是 `tools/extract_full.py` 从游戏源码里抽出来的完整资源表，
按 DLC 分开存（base / sw / hamlet）。同一个 prefab 在不同 DLC 里属性可能不同，
所以查询必须带 DLC。

只做查询，不做推断：查不到就返回 None，绝不猜。
决策层拿它来回答三个问题：
    这东西会打我多少血？   threat()
    这东西能不能吃、顶多少饿？ food()
    现在背包里的材料能造什么？ craftable()
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "knowledge" / "game"

# 当前玩的是哪个 DLC。base=巨人国 / sw=海难 / hamlet=哈姆雷特。
# 之所以是模块变量而不是全局写死：换存档要能跟着换。
# 存档类型 mod 侧才知道，Python 侧猜不了——所以允许用环境变量覆盖，
# 否则这里写错一个字母，整张知识库的数值（威胁、食物、速度）全是错的，
# 而且错得悄无声息：查得到数，只是数是另一个 DLC 的。
import os  # noqa: E402
_current = os.environ.get("DST_DLC", "").strip() or "sw"
_cache: dict[str, dict] = {}


def set_dlc(dlc: str) -> None:
    global _current
    if (DATA_DIR / f"{dlc}.json").exists():
        _current = dlc


def dlc() -> str:
    return _current


def load(dlc_name: str | None = None) -> dict[str, Any]:
    name = dlc_name or _current
    if name in _cache:
        return _cache[name]
    path = DATA_DIR / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {"prefabs": {}, "recipes": [], "tuning": {}, "dlc": name, "layers": []}
    _cache[name] = data
    return data


# ------------------------------------------------------------------ prefab
def prefab(name: str, dlc_name: str | None = None) -> dict[str, Any] | None:
    return load(dlc_name)["prefabs"].get(name)


def threat(name: str, dlc_name: str | None = None) -> dict[str, Any] | None:
    """会主动打人的东西，返回它的攻击参数。

    只认 combat + hostile 标签：兔子也有 combat 组件但不会主动咬人，
    按组件判断会把整片草原都标成危险。
    """
    p = prefab(name, dlc_name)
    if not p:
        return None
    if "hostile" not in (p.get("tags") or []):
        return None
    return p.get("combat")


def food(name: str, dlc_name: str | None = None) -> dict[str, Any] | None:
    p = prefab(name, dlc_name)
    return (p or {}).get("edible")


def drops(name: str, dlc_name: str | None = None) -> list[dict]:
    p = prefab(name, dlc_name)
    return (p or {}).get("loot") or []


# ------------------------------------------------------------------ 配方
def recipe(name: str, dlc_name: str | None = None) -> dict[str, Any] | None:
    return next((r for r in load(dlc_name)["recipes"] if r["name"] == name), None)


def craftable(counts: dict[str, int], limit: int | None = None,
              dlc_name: str | None = None) -> list[str]:
    """背包里材料够、且没有科技门槛的配方。

    只算 TECH.NONE：把"火坑"列出来会误导模型以为现在就能造，
    实际还要科学机器。宁可少列，不要列假的。

    limit 默认 None = 返回全部。之前默认按 JSON 原始顺序取前 N 个就 break，
    而 base.json 里配方顺序是源码加载顺序、没有意义——草帽（flowerhat）
    排在第几百名，永远轮不到，于是"捡了一堆花瓣却不知道能造草帽"。
    现在按名字排序、默认全量返回，由调用方自己决定取几个、造哪个。
    """
    out: list[str] = []
    for r in load(dlc_name)["recipes"]:
        ing = r.get("ingredients") or {}
        if not ing or r.get("tech") not in (None, "NONE"):
            continue
        if all(counts.get(k, 0) >= v for k, v in ing.items()):
            out.append(r["name"])
    out.sort()
    if limit is not None:
        out = out[:limit]
    return out


# ------------------------------------------------------------------ 常量
def tune(key: str, default: float = 0.0, dlc_name: str | None = None) -> float:
    return load(dlc_name)["tuning"].get(key.upper(), default)


def speed_of(name: str, dlc_name: str | None = None) -> float | None:
    """一个生物的追击速度。

    保命逻辑的核心不是"它打多少血"，是"它比我快多少"：
    逃速 WILSON_RUN_SPEED=6，hound 10、rook 冲锋 16——对这些东西，
    "挨打了才跑"在数学上等于死。速度常量的键名有三种写法
    （{NAME}_RUN_SPEED、{NAME}_SPEED、{NAME}_WALK_SPEED），依次兜底；
    rook/knight/bishop 这类还有冲阵状态用的是 _RUN_SPEED。
    查不到返回 None：未知生物必须按"可能是快的"处理，不能当成 0。

    ★★ 定点怪 = 速度 0（用户 2026-11-07 15:00 真机铁证 + 定调）：
    tentacle（触手）钻出地面后**固定位置**、攻击距离只有 4 格
    （TENTACLE_ATTACK_DIST=4）、停手线 6 格（TENTACLE_STOPATTACK_DIST）、
    2 秒才攻击一次，钻出来还要时间。快速跑过（保持 >6 格）完全安全。但引擎 tuning 里没有它的速度键，
    旧版 speed_of 返回 None → flee 按 hound 量级（10 格/秒）处理 →
    gap=4 → 退 7 段 ×19 格 ≈ 130 格，严重过度反应，把人困在触手沼泽
    里来回横跳。定点怪速度就是 0，让 flee 走"比人慢/定点"分支：退 1 段
    10 格即可（收工圈由 attack_range 给出，触手 = 6 + 滞后余量 1.5 = 7.5）。
    """
    # 定点、不会移动的怪：速度 0。它们钻出来有延迟、攻击距离短，
    # 正确应对是"保持距离快速通过"，不是当追猎者逃命。
    STATIONARY = {"tentacle", "tentacle_pillar", "tentacle_pillar_arm"}
    if name.lower() in STATIONARY:
        return 0.0
    d = load(dlc_name)["tuning"]
    n = name.upper()
    for suffix in ("_RUN_SPEED", "_SPEED", "_WALK_SPEED"):
        v = d.get(n + suffix)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def attack_range(name: str, dlc_name: str | None = None) -> float | None:
    """一个生物的攻击距离（格）。查不到返回 None。

    撤离判据必须用**引擎自己的数**，不能拍脑袋写 14：触手的真实安全线是
    TENTACLE_STOPATTACK_DIST=6，而 flee 里写死的 14 格让"退 1 段 10 格"永远
    判不了安全（用户 2026-11-26 05:23 死因 tentacle 的直接成因之一）。

    tuning 里的键名有七种写法，按"最贴近引擎停手线"的顺序兜底：
      _STOPATTACK_DIST  引擎自己用来判"追到哪停手"的键，最准
      _ATTACK_DIST      远程/定点怪的攻击距离（bishop 6、walrus 15）
      _ATTACK_RANGE     多数近战怪的起手距离（bearger 6、catcoon 4）
      _JUMPATTACK_RANGE 跳撲（flup 4）
      _MELEEATTACK_RANGE 近战分支（flup 2）
      _ATTACKRANGE / _ATTACKRADIUS / _ATTACK_RADIUS  没有中间下划线的历史写法
                        （spiderqueen 5、warg 5、decid_monster_root 3.7）
    全都没有返回 None —— knight/rook/hound/spider/tentacle_pillar 这类
    本来就没有 prefab 级范围键，调用方必须自己给兜底，不能当成 0。
    """
    n = name.upper()
    d = load(dlc_name)["tuning"]
    for suffix in ("_STOPATTACK_DIST", "_ATTACK_DIST", "_ATTACK_RANGE",
                   "_JUMPATTACK_RANGE", "_MELEEATTACK_RANGE",
                   "_ATTACKRANGE", "_ATTACKRADIUS", "_ATTACK_RADIUS"):
        v = d.get(n + suffix)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def player_speed(dlc_name: str | None = None) -> float:
    return tune("WILSON_RUN_SPEED", 6.0, dlc_name)


def timing(dlc_name: str | None = None) -> dict[str, float]:
    return {
        "day": tune("DAY_TIME", 300, dlc_name),
        "dusk": tune("DUSK_TIME", 120, dlc_name),
        "night": tune("NIGHT_TIME", 60, dlc_name),
        "torch_fuel": tune("TORCH_FUEL", 75, dlc_name),
        "calories_per_day": tune("CALORIES_PER_DAY", 75, dlc_name),
    }


def summary(dlc_name: str | None = None) -> str:
    d = load(dlc_name)
    hostile = sum(1 for p in d["prefabs"].values()
                  if "hostile" in (p.get("tags") or []) and "combat" in p)
    foods = sum(1 for p in d["prefabs"].values() if "edible" in p)
    return (f"[{d.get('dlc', '?')}] {len(d['prefabs'])} prefab / "
            f"{len(d['recipes'])} 配方 / {len(d['tuning'])} 常量 / "
            f"{foods} 可食 / {hostile} 敌对")


def ingredients(name: str, dlc_name: str | None = None) -> dict[str, int]:
    """某条配方的原料表。好奇心要用它判断"够不够富余去试"。"""
    for r in load(dlc_name).get("recipes", []):
        if r.get("name") == name:
            return dict(r.get("ingredients") or {})
    return {}
