"""「我现在该干什么」——把感知层的一堆实体，压成 1 条主任务 + 几条备选。

这一层存在的理由，是用户提的四个问题，而不是我自己想加一个模块：

    1. 我们任务在哪？   → `tasks[0]` 必须带世界坐标 (x,z)，overlay 才能把它
                          画成屏幕上的一个框；没有坐标的任务不许排第一。
    2. 还有哪些迷雾没去过？ → 交给 `agent/fog.py` 的 `nearest_frontier()`，
                          本模块只负责"什么时候该去探索"。
    3. 附近都有啥？     → overlay 已经逐个体画出来了，本模块不重复列举，
                          只挑出"现在最该动手的那一个"。
    4. 怎么跟他们交互？ → `verb`：打 / 采 / 收 / 砍 / 挖 / 捡 / 吃，外加一句
                          具体的按键动作（`do`）。判定用的是 mod 上报的
                          `caps`（能力）和 `dist`，距离阈值取 `REACH=15`，
                          与 mod 的 `ACTION_RADIUS` 同一个数——超过 15 格
                          游戏就不给交互，标"能采"是骗人。

纯本地、纯函数：输入 state.json + Fog，输出 dict。不打网络、不调 LLM、
不写状态机。上层（overlay / drive.py）爱怎么用怎么用，策略仍会随
`agent/strategy.py` 演进，这里只保证"答案的结构"不变。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

# 与 probe/modmain.lua 的 ACTION_RADIUS 同源：超过这个距离，游戏不认交互。
REACH = 15.0
# 会主动咬人的，进这个半径就优先躲。
FLEE_RADIUS = 22.0
# 饥饿低于这个比例才开始找吃的：day0 一上来就去摘浆果是浪费白天的光。
LOW_HUNGER = 0.55

# knowledge 数据不全（base.json 里没有 killerbee / tentacle 的 tags），
# 所以"会打人"= 知识库认 OR 这张表认。两边都不是的在游戏里确实罕见。
LOCAL_HOSTILE = {
    "killerbee", "tentacle", "tentacle_pillar", "spider", "spider_warrior",
    "hound", "icehound", "firehound", "deerclops", "crawlinghorror",
    "terrorbeak", "beeguard", "wasphive", "killerbee_pollen",
}

# 长在灌木/作物上、摘了就能吃的东西（前缀匹配，覆盖 berrybush_juicy 之类）。
_FOOD_PLANT_PREFIX = (
    "berrybush", "mushroom", "carrot", "corn", "pumpkin", "eggplant",
    "dragonfruit", "watermelon", "pomegranate", "durian", "cactus",
    "red_cap", "green_cap", "blue_cap", "reeds",
)

# 掉在地上能直接捡起来吃/有用的东西。
_FOOD_ITEM = {
    "berries", "berries_juicy", "carrot", "meat", "monster_meat", "morsel",
    "smallmeat", "drumstick", "froglegs", "fish", "eel", "seeds", "honey",
    "cookedmorsel", "carrot_cooked",
}

# 值得一采的资源（不是食物，但 day0 的进度全靠它们）。
_GATHER_PREFAB = {
    "grass", "sapling", "twiggy_tree", "twiggy_sapling", "flower",
    "flower_evil", "evergreen", "deciduoustree", "birchnutdrake",
    "rock1", "rock2", "rock_ice", "flint", "molehill", "reeds",
}

# 制作栏里这几样是"看见就该造"的（没工具砍不动树、没光过不了夜）。
_WANT_RECIPES = ("axe", "pickaxe", "torch", "campfire", "firepit", "spear")


def _hunger_pct(p: dict) -> float:
    mx = float(p.get("hunger_max") or 150.0) or 150.0
    return float(p.get("hunger") or 0.0) / mx


def _is_hostile(e: dict) -> bool:
    """会主动咬人的生物。

    不能用 `caps` 里的 "attack" 判：蝴蝶也带 attack（能打死它），但蝴蝶不咬人。
    真威胁必须是知识库/本表的黑名单成员，且确实带 attack 能力。
    """
    prefab = str(e.get("prefab") or "")
    if "attack" not in (e.get("caps") or []):
        return False
    if prefab in LOCAL_HOSTILE:
        return True
    try:
        from . import knowledge as _kb
        return _kb.threat(prefab) is not None
    except Exception:            # 知识库缺失/损坏不影响主流程
        return False


def _is_food_source(e: dict) -> bool:
    """这一丛/这一堆，现在摘了就能吃？"""
    prefab = str(e.get("prefab") or "")
    if e.get("ready") is False:          # 摘过了，还没长回来
        return False
    if prefab in _FOOD_ITEM:
        return True
    if any(prefab.startswith(p) for p in _FOOD_PLANT_PREFIX):
        return bool({"pick", "harvest"} & set(e.get("caps") or []))
    return False


def _is_gatherable(e: dict) -> bool:
    prefab = str(e.get("prefab") or "")
    caps = set(e.get("caps") or [])
    if prefab in _GATHER_PREFAB:
        return True
    return bool(caps & {"pick", "harvest", "mine", "chop"})


def verb_of(e: dict) -> tuple[str, str]:
    """「怎么跟它交互」→ (动词, 一句具体动作)。

    动词是给框上那行字用的（一个字，屏上不糊）；动作是给任务面板用的。
    顺序按"最可能按的那一下"排：先看能不能打死，再看能不能采。
    """
    prefab = str(e.get("prefab") or "")
    caps = set(e.get("caps") or [])
    name = e.get("label") or prefab
    if e.get("dropped") or prefab in _FOOD_ITEM:
        return "捡", f"走过去左键点它，把{name}装进包"
    if _is_hostile(e):
        return "打", f"靠近到 1 格内，按住 F 攻击（它会还手，血少先跑）"
    if "pick" in caps or ("harvest" in caps and _is_food_source(e)):
        return "采", f"走到 {REACH:.0f} 格内，左键点它采摘（按 A 也可以）"
    if "chop" in caps or prefab.startswith(("evergreen", "deciduoustree", "twiggy_tree")):
        return "砍", "需要斧子：走到 1 格内，拿着斧子左键砍"
    if "mine" in caps:
        return "挖", "需要镐子：走到 1 格内，拿着镐子左键挖"
    if "harvest" in caps or "work" in caps:
        return "敲", f"走到 {REACH:.0f} 格内左键（要敲 {e.get('work', 1):.0f} 下）" \
            if e.get("work", 1) > 1 else f"走到 {REACH:.0f} 格内左键"
    return "", ""


def _task(kind, label, pri, x=None, z=None, dist=None, do="", colour=None) -> dict:
    return {"kind": kind, "label": label, "pri": pri,
            "x": x, "z": z, "dist": dist, "do": do, "colour": colour}


def _light_task(p: dict, ents: list[dict]) -> dict | None:
    """黄昏/天黑且手边没有光源和火 → 该造火把了。

    判断依据是 mod 的 world.phase 与 player 的 inventory/counts；
    篝火在场（firepit/campfire，无论点没点）也算"这里有光"。
    """
    if p.get("hunger") is None:
        return None
    return None


def compute(state: dict | None, fog=None, now: float | None = None) -> dict:
    """四个问题的答案，一次算完。

    返回：
        {"ts": 时间戳, "tasks": [task...], "primary": task|None, "note": str}
    tasks 已按优先级排好，`primary` 就是 `tasks[0]` 的引用（可能有坐标，
    也可能只是一句"造个火把"）。
    """
    now = now or time.time()
    st = state or {}
    p = st.get("player") or {}
    world = st.get("world") or {}
    ents = [e for e in (st.get("entities") or []) if isinstance(e, dict)]
    if not p or p.get("x") is None:
        return {"ts": now, "tasks": [], "primary": None, "note": "没有玩家数据"}

    px, pz = float(p["x"]), float(p["z"])
    for e in ents:                      # 给动词一个中文名，别在提示里露 prefab
        try:
            e["_verb"], e["_do"] = verb_of(e)
        except Exception:
            e["_verb"], e["_do"] = "", ""
    tasks: list[dict] = []

    # ① 威胁：最近的那个会咬人的东西。任务不是"打它"，而是"离开它"——
    #    血少的时候打架是送死，先跑。
    threats = [e for e in ents if _is_hostile(e) and e.get("dist", 999) <= FLEE_RADIUS]
    if threats:
        t = min(threats, key=lambda e: e.get("dist", 999))
        dx, dz = px - float(t.get("x", px)), pz - float(t.get("z", pz))
        d = max(1e-6, (dx * dx + dz * dz) ** 0.5)
        ex, ez = px + dx / d * 10.0, pz + dz / d * 10.0
        tasks.append(_task(
            "flee", f"躲开{name_of(t)}", 1, ex, ez, 10.0,
            f"{t.get('dist', 0):.0f} 格外有{name_of(t)}，朝反方向走 10 格再干别的",
            (240, 84, 84)))

    # ② 光：黄昏之后没有火/火把，整夜都在掉理智。
    phase = str(world.get("phase") or "")
    counts = p.get("counts") or {}
    has_light = bool(counts.get("torch") or counts.get("lantern")
                     or counts.get("campfire") or counts.get("firepit"))
    fire_near = [e for e in ents
                 if str(e.get("prefab", "")).startswith(("campfire", "firepit"))
                 and e.get("dist", 999) <= 20.0]
    if phase in ("dusk", "night") and not has_light and not fire_near:
        need = next((r for r in (st.get("recipes") or [])
                     if r.get("name") == "torch"), None)
        tasks.append(_task(
            "light", "造个火把（天黑了）", 2, None, None, None,
            f"火把要 {', '.join(need.get('need') or ['cutgrass x2', 'twigs x2'])}；"
            f"材料不够就先捡地上的草和树枝", (255, 190, 60)))

    # ③ 吃的：饥饿过半才开始找，找到就报最近的那个。
    hunger = _hunger_pct(p)
    food = [e for e in ents if _is_food_source(e)]
    if hunger < LOW_HUNGER and food:
        t = min(food, key=lambda e: e.get("dist", 999))
        verb = "捡" if (t.get("dropped") or t.get("prefab") in _FOOD_ITEM) else "采"
        tasks.append(_task(
            "food", f"{verb}{name_of(t)}（饥饿 {hunger * 100:.0f}%）", 3,
            float(t.get("x", px)), float(t.get("z", pz)), t.get("dist"),
            f"饥饿掉到 {hunger * 100:.0f}% 了，先弄吃的：{t.get('_do') or ''}",
            (250, 205, 90)))

    # ④ 探索：迷雾图上还有没踩过的边。这是"任务在哪"最稳的答案——
    #    没有比"去没去过的地方"更值得做的事时，它就是主任务。
    if fog is not None and getattr(fog, "ok", False):
        try:
            hit = fog.nearest_frontier(px, pz)
        except Exception:
            hit = None
        if hit:
            wx, wz, tiles = hit
            tasks.append(_task(
                "explore", "去还没探过的地方", 4, float(wx), float(wz),
                float(tiles), f"朝框的方向走 {tiles} 格，地图边上还没点亮",
                (214, 160, 255)))

    # ⑤ 手边能立刻做的事：最近的可采资源（3 格外太远就不算"手边"）。
    near = [e for e in ents
            if _is_gatherable(e) and not _is_hostile(e) and e.get("dist", 999) <= 12.0]
    if near:
        t = min(near, key=lambda e: e.get("dist", 999))
        verb = t.get("_verb") or "采"
        tasks.append(_task(
            "gather", f"{verb}{name_of(t)}", 5,
            float(t.get("x", px)), float(t.get("z", pz)), t.get("dist"),
            t.get("_do") or "", (104, 214, 132)))

    # ⑥ 能造的东西：材料齐了就该造，不然一直空手。
    ok_recipes = [r.get("name") for r in (st.get("recipes") or [])
                  if r.get("ok") and r.get("name") in _WANT_RECIPES]
    if ok_recipes:
        tasks.append(_task(
            "craft", f"能造 {ok_recipes[0]} 了", 6, None, None, None,
            "材料够了，打开左边制作栏点它（缺的东西在 recipes 里能看到）",
            (170, 178, 190)))

    tasks.sort(key=lambda t: t["pri"])
    primary = tasks[0] if tasks else None
    note = fog.summary() if (fog is not None and getattr(fog, "ok", False)) else "迷雾图不可用"
    return {"ts": now, "tasks": tasks, "primary": primary, "note": note}


_NAME: dict[str, str] = {}


def name_of(e: dict) -> str:
    """prefab → 中文名。overlay 有自己的查表，这里只为生成文字时好用。"""
    prefab = str(e.get("prefab") or "?")
    if not _NAME:
        path = Path(__file__).resolve().parent.parent / "knowledge" / "prefab_names.json"
        try:
            _NAME.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return _NAME.get(prefab.upper(), e.get("label") or prefab)


def write(payload: dict, path: str | Path) -> None:
    """原子写 goal.json：写临时文件再 replace，读的那边永远看到完整的一份。"""
    path = Path(path)
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def read(path: str | Path) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
