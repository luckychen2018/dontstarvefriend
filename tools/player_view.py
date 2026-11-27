"""玩家视角：把「玩家在屏幕上能看到的基本信息」集中摊开。

为什么单独一页
    观察台 `/` 只渲染了 observe.read_state() 收窄后的几个标量，而
    state.json 里真正采到的 40+ 字段（护甲、体温、手持耐久、食物属性、
    27 条食谱、44 个实体明细、地形采样）从来没有上过屏。
    用户的原话是「我们现在的信息到底能获取到多少信息，我们其实是看不到的」，
    所以这一页的职责不是再做一块仪表盘，而是把「屏幕信息面」整块摊开，
    并在底部用三列对照回答那个问题：

        玩家屏幕上看得见吗  /  state.json 采到了吗  /  旧观察台 `/` 上屏了吗

    三列一摆，缺口就不需要争论了：采集层其实不弱，弱的是最后一步渲染。

三种用法
    python tools/player_view.py                 # 终端打印采集覆盖统计
    python tools/player_view.py --html out.html # 导出单文件快照（数据内嵌，可离线打开）
    作为模块：serve.py 挂 /player 与 /api/player

只用标准库，不引依赖。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

# vision 与本文件同目录（tools/），直接 import 就够；fog 在 agent/ 下，
# 必须先补 sys.path，否则这一页会启动即崩（ModuleNotFoundError: fog）。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "agent") not in sys.path:
    sys.path.insert(0, str(ROOT / "agent"))

MOD_DIR = Path(r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe")
STATE = MOD_DIR / "state.json"
# death.json 与 state.json 是两回事：死后 state.json 还在每 2 秒刷新，
# age 一直新鲜，所以**不能用 fresh 判断角色是否活着**。死因只能从
# death.json 拿，而它只在 Player:ListenForEvent("death") 时写一次。
DEATH = MOD_DIR / "death.json"

# 引擎在"没有攻击者"时会把 cause 填成字符串 "NIL"（combat.lua:330 的默认值）。
# 那是中性标记，不是某个实体，必须翻译成人类可读的"机制性伤害"。
CAUSE_CN = {
    "NIL": "无攻击者（黑影 / 机制性伤害）",
    "nil": "无攻击者（黑影 / 机制性伤害）",
    "unknown": "未知（旧 mod 没记到）",
    "charlie": "黑影（Charlie）",
}

# 玩家看到的是一张图，我们拿到的是一个 prefab 字符串。加一层中文名只是为了
# 让这一页能读，不改变「我们其实拿到了语义真值、不是像素」这个事实。
NAMES = {
    "wilson": "威尔逊", "willow": "薇洛", "wolfgang": "沃尔夫冈", "wendy": "温蒂",
    "wx78": "WX-78", "wickerbottom": "薇克巴顿", "woodie": "伍迪", "wes": "韦斯",
    "waxwell": "麦斯威尔", "wathgrithr": "薇格弗德", "webber": "韦伯",
    "twigs": "树枝", "cutgrass": "草", "log": "木头", "flint": "燧石", "rocks": "石头",
    "goldnugget": "金块", "nitre": "硝石", "charcoal": "木炭", "silk": "蛛丝",
    "berries": "浆果", "carrot": "胡萝卜", "corn": "玉米", "pumpkin": "南瓜",
    "eggplant": "茄子", "durian": "榴莲", "pomegranate": "石榴", "dragonfruit": "火龙果",
    "seeds": "种子", "meat": "肉", "cookedmeat": "熟肉", "monstermeat": "怪物肉",
    "cookedmonstermeat": "熟怪物肉", "smallmeat": "小块肉", "cookedsmallmeat": "熟小块肉",
    "fish": "鱼", "cookedfish": "熟鱼", "frogleg": "青蛙腿", "cookedfrogleg": "熟青蛙腿",
    "honey": "蜂蜜", "butter": "黄油", "tallowe": "脂肪",
    "torch": "火把", "campfire": "营火", "firepit": "石头火坑", "axe": "斧头",
    "pickaxe": "镐", "hammer": "锤子", "spear": "长矛", "trap": "陷阱",
    "strawhat": "草帽", "flowerhat": "花环", "backpack": "背包", "armor_grass": "草甲",
    "armor_wood": "木甲", "armor_marble": "大理石甲", "footballhat": "橄榄球头盔",
    "heatrock": "暖石", "razor": "剃刀", "fishingrod": "钓竿",
    "grass": "草", "sapling": "树苗", "berrybush": "浆果丛", "berrybush2": "浆果丛",
    "evergreen": "常青树", "evergreen_sparse": "稀疏常青树", "deciduoustree": "桦树",
    "boulder": "石头堆", "rock1": "岩石", "rock2": "岩石", "flint": "燧石",
    "robin": "红雀", "crow": "乌鸦", "butterfly": "蝴蝶", "bee": "蜜蜂",
    "rabbit": "兔子", "mole": "鼹鼠", "frog": "青蛙", "tallbird": "高鸟",
    "spider": "蜘蛛", "pigman": "猪人", "hounds": "猎犬", "hound": "猎犬",
    "killerbee": "杀人蜂", "beefalo": "牛", "chester": "切斯特",
    "cookpot": "烹饪锅", "icebox": "冰箱", "treasurechest": "箱子",
    "researchlab": "科学机器", "researchlab2": "炼金引擎", "tent": "帐篷",
    "flower": "花", "molehill": "鼹鼠洞", "tallbirdnest": "高鸟巢",
    "tallbirdegg": "高鸟蛋", "stump": "树桩", "houndmound": "猎犬洞",
}

PHASE_CN = {"day": "白天", "dusk": "黄昏", "night": "黑夜"}
SEASON_CN = {"autumn": "秋", "winter": "冬", "spring": "春", "summer": "夏"}


def cn(prefab) -> str:
    if not prefab:
        return "空"
    return NAMES.get(prefab, prefab)


def _f(v, nd=1):
    if v is None:
        return None
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


def _pct(cur, mx):
    c, m = _f(cur), _f(mx)
    if c is None or not m:
        return None
    return round(max(0.0, min(1.0, c / m)), 4)


def build_payload() -> dict:
    """把 state.json 摊成「屏幕分块」的结构，同时算出三列覆盖表。"""
    try:
        raw = json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": False, "path": str(STATE),
                "error": "找不到 state.json", "hint": "游戏没启动，或 Mod 没装进 mods/aiprobe"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "path": str(STATE), "error": str(exc),
                "hint": "文件可能正被 Mod 覆盖写，等两秒刷新"}

    ts = _f(raw.get("ts"), 0) or 0
    # state.ts 是整秒，不能拿来算实时延迟；用文件 mtime 才是毫秒级真值。
    try:
        age = time.time() - STATE.stat().st_mtime
    except OSError:
        age = time.time() - ts
    p = raw.get("player") or {}
    w = raw.get("world") or {}
    g = raw.get("ground") or {}
    ents = raw.get("entities") or []
    recipes = raw.get("recipes") or []
    counts = p.get("counts") or {}

    # ---- ① 状态条：三根条，玩家只看得到长度 ----
    vitals = []
    for key, mx, label, cls in (
        ("health", "health_max", "血量", "hp"),
        ("hunger", "hunger_max", "饥饿", "hg"),
        ("sanity", "sanity_max", "理智", "sn"),
    ):
        vitals.append({
            "label": label, "cls": cls,
            "cur": _f(p.get(key)), "max": _f(p.get(mx)),
            "pct": _pct(p.get(key), p.get(mx)),
        })

    # ---- ② 时钟 ----
    clock = {
        "day": w.get("day"), "phase": w.get("phase"),
        "phase_cn": PHASE_CN.get(w.get("phase"), w.get("phase")),
        "season": w.get("season"),
        "season_cn": SEASON_CN.get(w.get("season"), w.get("season")),
        "is_day": w.get("is_day"),
        # 玩家看表盘分段，看不到这个数字；AI 侧能直接读倍率（0 = 暂停）
        "time_scale": _f(w.get("time_scale"), 2),
    }

    # ---- ③ 体温 ----
    thermo = {
        "ambient": _f(w.get("temperature")),
        "body": _f(p.get("body_temp")),
        "freezing": p.get("is_freezing"),
        "overheating": p.get("is_overheating"),
        # 组件里的标称区间，用来画刻度
        "min": -20.0, "max": 40.0,
    }

    # ---- ④ 物品栏 ----
    inv = p.get("inventory") or []
    bag = {
        "slots": p.get("inv_slots"),      # 引擎真值；旧 mod 没有这个键
        "used": p.get("inv_used", len(inv)),
        "items": [{"prefab": x, "name": cn(x), "count": counts.get(x, 1)} for x in inv],
        "counts": counts,
    }

    # ---- ⑤ 手持 + 护甲 ----
    armor = p.get("armor") or {}
    equip = {
        "hand": {"prefab": p.get("equipped"), "name": cn(p.get("equipped")),
                 "fuel": _f(p.get("hand_fuel"), 3), "uses": _f(p.get("hand_uses"), 3)},
        "head": armor.get("head"),
        "body": armor.get("body"),
    }

    # ---- ⑥ 视野里能看见的东西 ----
    # view 是 mod 侧新增的截断口径（旧快照没有）：必须带出来，
    # 否则"我们只报了最近 40 个资源点"会被看成"视野里就 40 个"。
    view = raw.get("view")
    if not isinstance(view, dict):
        view = None
    groups = {"creatures": [], "resources": [], "drops": [], "other": []}
    for e in ents:
        caps = e.get("caps") or []
        item = {
            "prefab": e.get("prefab"), "name": cn(e.get("prefab")),
            "dist": _f(e.get("dist"), 1), "caps": caps,
            "work": e.get("work"), "ready": e.get("ready"),
            "product": e.get("product"), "food": e.get("food"),
            "fresh": e.get("fresh"), "tags": e.get("tags"),
        }
        # 顺序必须与 Lua 侧 entity_detail 的分桶口径一致：先看攻击能力，
        # 再看 dropped。否则「会动又能被捡」的生物（蝴蝶/蜜蜂，原版
        # butterfly.lua:107、bee.lua:133 都挂了 inventoryitem）会被当成
        # 地上的掉落物，玩家按空格去捡却捡不到。
        if "attack" in caps:
            groups["creatures"].append(item)
        elif e.get("dropped"):
            groups["drops"].append(item)
        elif any(c in caps for c in ("work", "pick", "harvest", "chop", "mine", "hammer")):
            groups["resources"].append(item)
        else:
            groups["other"].append(item)

    # ---- ⑦ 可制作 ----
    craft = {
        "ok": [r for r in recipes if r.get("ok")],
        "locked": [r for r in recipes if not r.get("ok")],
        "total": len(recipes),
    }

    # ---- ⑧ 死亡结算屏（玩家死了才会看到的那一整屏）----
    # 这一屏是**唯一一块死后才出现、且挡住整个 HUD** 的信息面。
    # death.json 不会因为重开新局而消失，所以「文件在」≠「本局死了」；
    # 判据是 boot 相同（同一个世界实例）。boot 在 mod 里是 os.time()，
    # 每次重开世界都会重新加载 mod → 必然变号。
    boot = raw.get("boot")
    death = {"ok": False}
    try:
        dj = json.loads(DEATH.read_text(encoding="utf-8"))
        dage = time.time() - (_f(dj.get("ts"), 0) or 0)
        cause = dj.get("cause")
        dboot = dj.get("boot")
        this_life = (dboot is not None and boot is not None and dboot == boot)
        death = {
            "ok": True,
            "age_sec": round(dage, 1),
            "boot": dboot,
            "boot_match": this_life,
            "day": dj.get("day"),
            "numcycles": dj.get("numcycles"),
            "phase": dj.get("phase"),
            "phase_cn": PHASE_CN.get(dj.get("phase"), dj.get("phase")),
            "hp": _f(dj.get("hp")),
            "cause_raw": cause,
            "cause_cn": CAUSE_CN.get(str(cause) if cause is not None else "unknown",
                                     None) or f"被 {cn(cause)} 打死",
            # "NIL" 单独不能证明是黑影；配合 phase=night 才成立。
            # 白天站在全黑处同样会被 Charlie 打（grue 判定的是 LightWatcher 不在光里，
            # 不是时段），所以这里只给"可能"，不给断言。
            "charlie_likely": (str(cause) == "NIL" and dj.get("phase") == "night"),
            # xp 是**读的那一刻**存档里的值；结算可能已经写盘、也可能还没写入，
            # 取决于 CalculatePlayerRewards 与本监听谁先跑，所以字段名如实写 xp。
            "xp": dj.get("xp"),
            "xp_for_days": dj.get("xp_for_days"),
            "xp_cap": dj.get("xp_cap"),
            "level": dj.get("level"),
            "level_shown": dj.get("level_shown"),
        }
    except FileNotFoundError:
        death = {"ok": False, "why": "还没有死亡记录（本局还没死过，或旧 mod 没写）"}
    except Exception as exc:  # noqa: BLE001
        death = {"ok": False, "why": f"death.json 读不了：{exc}"}

    # ---- ⑨ 地形 / 地图 ----
    terrain = {
        "map_ok": g.get("map_ok"), "ground_ok": g.get("ground_ok"),
        "tiles": g.get("tiles") or [],
        "coast_near": g.get("coast_near"),
        "sea": len(g.get("sea") or []),
        "sea_far": len(g.get("sea_far") or []),
    }

    # ---- ⑩ 迷雾 / 地图 ----
    # fog.json 是 mod 侧按 tilevisited 重拼的粗格图，回答「哪些迷雾还没去过」。
    # 网格尺寸随世界变（实测见过 44/48/54），一律读 gw/gh，不能写死。
    # 失败不能抛：旧局残留、mod 没开、文件正在写，都只降级成 why。
    try:
        import fog as _fog
        _fogobj = _fog.Fog(MOD_DIR)
        _fogok = _fogobj.load()
        if _fogok:
            _st = _fogobj.stats()
            fog = {
                "ok": True,
                "usable": _fogobj.usable(time.time()),
                "stats": _st,
                "summary": _fogobj.summary(),
                "ptx": getattr(_fogobj, "ptx", None),
                "ptz": getattr(_fogobj, "ptz", None),
                "cell": getattr(_fogobj, "cell", None),
            }
            try:
                _step = _fogobj.route_step(_fogobj.ptx or 0.0, _fogobj.ptz or 0.0)
            except Exception:  # noqa: BLE001
                _step = None
            fog["next_step"] = list(_step) if _step else None
        else:
            fog = {"ok": False, "why": getattr(_fogobj, "reason", "fog.json 读不了")}
    except Exception as exc:  # noqa: BLE001
        fog = {"ok": False, "why": f"{type(exc).__name__}: {exc}"}

    # ---- ⑪ 视觉通道（截图读数）----
    # 这是和 state.json 平行的第二条感知通道。两条同刻采样就能互相标定：
    # mod 给真值、视觉给字形，任何一边错都会在 cross_check 里露出来。
    try:
        import vision as _vision
        _hudshot, _img = _vision.snapshot()
        _hudshot.pop("png", None)
        _rows = _vision.cross_check(_hudshot, raw) if _hudshot.get("in_game") else []
        vision = {
            "ok": True,
            "in_game": bool(_hudshot.get("in_game")),
            "why": _hudshot.get("why"),
            "read": {k: v.get("value") for k, v in (_hudshot.get("hud") or {}).items()},
            "digits": {k: v.get("digits", "") for k, v in (_hudshot.get("hud") or {}).items()},
            "conf": {k: round(float(v.get("conf") or 0.0), 2)
                     for k, v in (_hudshot.get("hud") or {}).items()},
            "sentinel": _hudshot.get("sentinel"),
            "size": _hudshot.get("size"),
            "rows": _rows,
            "agree": sum(1 for r in _rows if r["agree"]),
            "total": len(_rows),
            "ts": _hudshot.get("ts"),
        }
    except Exception as exc:  # noqa: BLE001
        vision = {"ok": False, "why": f"{type(exc).__name__}: {exc}"}

    # ---- 三列覆盖表 ----
    # 新 mod 已补采、但手上这份快照还没有的字段：单独标"待新快照"，
    # 不能算成"我们采不到"，否则会把改造进度看反。
    pending_keys = [k for k in ("armor", "inv_slots", "hand_uses", "body_temp",
                                "is_freezing", "is_overheating") if k not in p]
    cov = []

    def add(area, item, how, seen, present, value, old, pending=False):
        # present=True 但 value 是 None 表示"采到了，就是空的"（空手、没穿甲），
        # 这跟"压根没这个字段"是两回事，不能算成盲区。
        have = bool(present)
        if not have:
            shown = "—"
        elif value is None or value == "":
            shown = "（空）"
        else:
            shown = str(value)
        cov.append({
            "area": area, "item": item, "how": how,
            "seen": bool(seen),
            "have": have,
            "present": bool(present),
            "value": shown,
            "old": bool(old),
            "pending": bool(pending),
        })

    add("状态条", "血量", "心形条长度，没有数字", True,
        "health" in p, _f(p.get("health")), True)
    add("状态条", "血量上限", "看不到，条只会满格", False,
        "health_max" in p, _f(p.get("health_max")), False)
    add("状态条", "饥饿", "胃形条长度，没有数字", True,
        "hunger" in p, _f(p.get("hunger")), True)
    add("状态条", "饥饿上限", "看不到", False,
        "hunger_max" in p, _f(p.get("hunger_max")), False)
    add("状态条", "理智", "脑形条长度，没有数字", True,
        "sanity" in p, _f(p.get("sanity")), True)
    add("状态条", "理智上限", "看不到", False,
        "sanity_max" in p, _f(p.get("sanity_max")), False)

    add("时钟", "第几天", "表盘指针位置", True, "day" in w, w.get("day"), True)
    add("时钟", "时段", "表盘分白天/黄昏/黑夜三段", True, "phase" in w, w.get("phase"), True)
    add("时钟", "季节", "表盘外圈颜色", True, "season" in w, w.get("season"), False)
    add("时钟", "时间倍率", "看不到（调试信息）", False,
        "time_scale" in w, _f(w.get("time_scale"), 2), False)

    add("体温", "精确体温", "看不到数字；发抖=冷，擦汗=热", False,
        "body_temp" in p, _f(p.get("body_temp")), False,
        pending="body_temp" in pending_keys)
    # 单机版 DS 没有过热机制（那是 SW/Hamlet 的），mod 那边用存在性判断，
    # 探不到就发 null。null 在这里必须读成"本作没有这个机制"，不能读成
    # "确认没在过热"——后者是假的确定性。
    if "is_freezing" not in p:
        _fz_txt, _fz_pend = None, True
    else:
        _fz = "冻僵" if p.get("is_freezing") else "不冷"
        if p.get("is_overheating") is None:
            _fz = f"{_fz} · 过热：本作无此机制"
        else:
            _fz = f"{_fz} · " + ("过热" if p.get("is_overheating") else "不过热")
        _fz_txt, _fz_pend = _fz, False
    add("体温", "冻僵/过热", "角色发抖、屏幕边缘结霜/泛红", True,
        "is_freezing" in p, _fz_txt, False, pending=_fz_pend)
    add("体温", "环境气温", "看不到（除非做了温度计道具）", False,
        "temperature" in w, _f(w.get("temperature")), False)

    add("物品栏", "格子总数", "一排格子，数得出来", True,
        "inv_slots" in p, p.get("inv_slots"), False,
        pending="inv_slots" in pending_keys)
    add("物品栏", "已用格数", "一眼能看出哪几格有东西", True,
        "inv_used" in p or bool(inv), p.get("inv_used", len(inv) if inv else None), True)
    # 空背包时 inventory=[] / counts={}：那是"采到了，就是空的"，
    # 判据必须是"键在不在"，不能用 bool(列表) —— 否则空背包会被报成盲区。
    add("物品栏", "每格是什么", "图标", True,
        "inventory" in p, len(inv) if inv else None, False)
    add("物品栏", "堆叠数量", "右下角小数字", True,
        "counts" in p, len(counts) if counts else None, False)
    add("手持", "手里拿什么", "手持槽图标", True,
        "equipped" in p, p.get("equipped"), True)
    add("手持", "耐久/燃料", "图标下方细横条", True,
        "hand_fuel" in p or "hand_uses" in p,
        _f(p.get("hand_fuel"), 3) if p.get("hand_fuel") is not None else _f(p.get("hand_uses"), 3),
        False, pending="hand_uses" in pending_keys)
    add("护甲", "头部装备", "护甲槽图标 + 耐久横条", True,
        "armor" in p, (equip["head"] or {}).get("name"), False,
        pending="armor" in pending_keys)
    add("护甲", "身体装备", "护甲槽图标 + 耐久横条", True,
        "armor" in p, (equip["body"] or {}).get("name"), False,
        pending="armor" in pending_keys)

    has_ent = bool(ents)
    # 这几个字段是"有才报"（ready 只对可采摘的报，tags 只对伙伴/切斯特报），
    # 所以判"采得到"要看全表有没有出现过，不能只看前几条。
    n_ready = sum(1 for e in ents if "ready" in e)
    # 判"采得到"看的是键在不在，不是这次有没有伙伴——
    # 没伙伴时每条都带空 tags 列表，那是"采到了，就是空的"。
    n_tags = sum(1 for e in ents if "tags" in e)
    n_comp = sum(1 for e in ents if e.get("tags"))
    n_caps = sum(1 for e in ents if e.get("caps"))
    add("视野", "附近有什么", "肉眼可见，屏幕上的实体", True, has_ent, len(ents), False)
    # 这一行是**我们比玩家少**的地方：引擎一圈能捞出几百个资源点，
    # 但 mod 只写最近 40 个（RESOURCE_MAX）。不标出来，上层会以为
    # "视野里就 40 个"，而玩家屏幕上明明还能看见更远的。
    if view:
        r_seen = view.get("resources_seen") or 0
        r_shown = view.get("resources_shown") or 0
        cut_txt = (f"资源点报了 {r_shown}/{r_seen} 个（上限 {view.get('resource_cap')}）"
                   if view.get("cut") else f"资源点 {r_shown} 个，没截断")
        add("视野", "资源点数量是否完整", "视野内全部看得见", True,
            True, cut_txt, False)
    else:
        add("视野", "资源点数量是否完整", "视野内全部看得见", True,
            False, None, False, pending=has_ent)
    add("视野", "距离", "目测，没有数值", False,
        any("dist" in e for e in ents), None if not has_ent else "逐条有", False)
    add("视野", "世界坐标", "看不到（没有坐标显示）", False,
        "x" in p, f"({_f(p.get('x'), 0)}, {_f(p.get('z'), 0)})", True)
    add("视野", "能对它做什么", "鼠标悬停才出提示", True,
        n_caps > 0, f"{n_caps}/{len(ents)} 条带 caps" if has_ent else None, False)
    add("视野", "资源熟没熟", "看外观（浆果红/树苗有芽）", True,
        n_ready > 0, f"{n_ready}/{len(ents)} 条带 ready" if has_ent else None, False)
    add("视野", "食物属性", "看不到，靠背知识/试吃", False,
        "food_stats" in p, f"{len(p.get('food_stats') or {})} 种" if p.get("food_stats") else "本次为空", False)
    # tags 是逐实体的字段：旧快照里实体压根没有这个键，属"待新快照"。
    tags_in_mod = has_ent and n_tags > 0
    add("视野", "伙伴/切斯特身份", "认得出来", True,
        n_tags > 0,
        (f"带 tags 的 {n_tags}/{len(ents)} 条，本次同伴 {n_comp}" if has_ent else None),
        False, pending=has_ent and not tags_in_mod)

    add("制作", "能做什么", "左侧制作栏，亮的能点", True,
        bool(recipes), craft["total"], False)
    add("制作", "缺什么料", "悬停/灰图标上有缺料", True,
        bool(recipes), None if not recipes else "有", False)

    add("地形", "地图探索度", "按 Tab 看地图", True, "map_ok" in g, g.get("map_ok"), False)
    add("地形", "海岸方向", "看画面里的水", True, "coast_near" in g,
        (g.get("coast_near") or {}).get("dist"), False)

    # 死亡结算屏：死后才出现，且**整屏盖住 HUD**。这四行是玩家死时唯一
    # 能看到的信息面，必须单独清点——否则"我们抓到了什么"在这块是空白。
    # death.json 会一直留在盘上，重开新局也不删；boot 对不上就是上一局
    # 的残留，不能当成本局的死亡证据（否则新局第一帧就误判已死）。
    _d_valid = bool(death.get("ok") and death.get("boot_match"))
    add("死亡结算", "存活天数", "「你存活了 N 天」（大字）", True,
        _d_valid and death.get("day") is not None,
        (death.get("numcycles") if death.get("numcycles") is not None
         else death.get("day")) if _d_valid else None, False)
    add("死亡结算", "死因", "屏幕中央一行提示文字", True,
        _d_valid and death.get("cause_raw") is not None,
        death.get("cause_cn") if _d_valid else None, False)
    add("死亡结算", "死亡时的时段", "看不到（结算屏不显示）", False,
        _d_valid and death.get("phase") is not None,
        death.get("phase_cn") if _d_valid else None, False)
    # 等级/XP 缺数据源的两种情况要分开：death.json 根本没有 key，
    # 跟"这个 mod 写了 key 但取不到"是两回事。
    _xp_have = _d_valid and death.get("xp") is not None
    add("死亡结算", "等级 / XP", "结算屏中段两行数字", True, _xp_have,
        (f"等级 {death.get('level_shown')}（下标 {death.get('level')}）· XP {death.get('xp')}"
         if _xp_have else None),
        False, pending=_d_valid and not _xp_have)
    _cap_have = _d_valid and death.get("xp_cap") is not None
    add("死亡结算", "XP 上限 / 本局应得", "看不到（只进存档）", False, _cap_have,
        (f"应得 {death.get('xp_for_days')} / 上限 {death.get('xp_cap')}"
         if _cap_have else None),
        False, pending=_d_valid and not _cap_have)

    return {
        "ok": True,
        "path": str(STATE),
        "ts": ts,
        "age_sec": round(age, 1),
        "fresh": age < 8,
        "player": {"prefab": p.get("prefab"), "name": cn(p.get("prefab")),
                   "x": _f(p.get("x"), 1), "z": _f(p.get("z"), 1), "y": _f(p.get("y"), 1)},
        "vitals": vitals, "clock": clock, "thermo": thermo,
        "bag": bag, "equip": equip,
        "entities": {"groups": groups, "total": len(ents), "view": view},
        "craft": craft, "terrain": terrain,
        "death": death,
        "fog": fog,
        "vision": vision,
        "coverage": cov,
        "coverage_stat": {
            "rows": len(cov),
            "player_sees": sum(1 for r in cov if r["seen"]),
            "we_have": sum(1 for r in cov if r["have"]),
            "old_shows": sum(1 for r in cov if r["old"]),
            "we_have_but_old_hides": sum(1 for r in cov if r["have"] and not r["old"]),
            # 「真盲区」必须排掉 pending：新 mod 已经补采、只是手上这份快照还没
            # 写进来，那是时间差，不是采不到。混在一起会把改造进度看反。
            "player_sees_but_we_miss": sum(
                1 for r in cov if r["seen"] and not r["have"] and not r["pending"]),
            "we_more_than_player": sum(
                1 for r in cov if r["have"] and not r["seen"] and not r["pending"]),
            "pending_new_snapshot": sum(1 for r in cov if r["pending"]),
        },
        # 这些是"新 mod 已补采、但手上这份快照还没有"的字段。
        # 必须在页面上单独标出来，否则会被误读成"我们采不到"——
        # 二者是两件事：一个是采集缺口，一个是快照太旧。
        "pending": pending_keys,
    }


_TEMPLATE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>玩家视角 · 屏幕上能看到什么</title>
<style>
 body{background:#14161a;color:#d8dee9;font:13px/1.55 Consolas,"Microsoft YaHei",monospace;margin:0;padding:16px;max-width:1500px}
 h1{font-size:14px;color:#8fbcbb;margin:0 0 4px;font-weight:600}
 h2{font-size:12px;color:#5c6370;margin:0 0 8px;font-weight:400}
 .k{color:#5c6370}.ok{color:#98c379}.warn{color:#e5c07b}.bad{color:#e06c75}.ac{color:#8fbcbb}
 .card{background:#1b1e24;border:1px solid #2b303b;border-radius:8px;padding:12px;margin-bottom:12px}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;margin-bottom:12px}
 .grid .card{margin:0}
 .wide{grid-column:1/-1}
 .lbl{color:#5c6370;margin-bottom:8px}
 .note{color:#5c6370;font-size:11px;margin-top:6px}
 /* 状态条 */
 .bar{display:flex;align-items:center;gap:8px;margin:7px 0}
 .blab{width:34px;color:#8b93a1}
 .btrack{flex:1;height:12px;background:#101216;border:1px solid #2b303b;border-radius:6px;overflow:hidden}
 .bfill{display:block;height:100%;border-radius:5px}
 .bfill.hp{background:linear-gradient(90deg,#8f3a45,#e06c75)}
 .bfill.hg{background:linear-gradient(90deg,#7a5228,#d19a66)}
 .bfill.sn{background:linear-gradient(90deg,#5b3a6b,#c678dd)}
 .bnum{width:104px;text-align:right;color:#8b93a1}
 /* 时钟 */
 .clock{display:flex;align-items:center;gap:14px}
 .dial{width:76px;height:76px;border-radius:50%;border:2px solid #2b303b;position:relative;background:#101216}
 .dial .seg{position:absolute;inset:6px;border-radius:50%;}
 .pday{background:conic-gradient(#e5c07b 0 50%,#6b5a3a 50% 75%,#1b1e24 75% 100%)}
 .pdusk{background:conic-gradient(#3a3320 0 50%,#e5c07b 50% 75%,#1b1e24 75% 100%)}
 .pnight{background:conic-gradient(#2a2a33 0 50%,#3a3320 50% 75%,#6c7bd4 75% 100%)}
 .dial b{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:17px;color:#d8dee9}
 .ckey{color:#5c6370}.cval{color:#d8dee9}
 /* 温度 */
 .therm{position:relative;height:38px;margin-top:4px}
 .tz{position:absolute;top:12px;height:10px;border-radius:5px}
 .tmark{position:absolute;top:2px;width:2px;height:30px;background:#d8dee9}
 .tmark i{position:absolute;top:-14px;left:-14px;width:30px;text-align:center;font-style:normal;font-size:10px;color:#8b93a1}
 /* 格子 */
 .slots{display:flex;flex-wrap:wrap;gap:6px}
 .slot{width:68px;height:52px;background:#101216;border:1px solid #2b303b;border-radius:6px;
       padding:4px 5px;position:relative;overflow:hidden}
 .slot .nm{font-size:11px;color:#d8dee9;line-height:1.25;word-break:break-all}
 .slot .id{font-size:9px;color:#4b5263;position:absolute;bottom:3px;left:5px}
 .slot .ct{position:absolute;bottom:2px;right:4px;font-size:11px;color:#e5c07b}
 /* 空格子要看得见：玩家确实能数出"我有 15 格，现在全空"。
   透明度压太低会变成一片黑，等于把"采到了"画成"没采到"。 */
 .slot.empty{background:#0b0d10;border-style:dashed;border-color:#232833}
 .slot.empty::after{content:'';position:absolute;inset:0;margin:auto;width:10px;height:1px;background:#232833}
 .slot.unknown{border-style:dashed;border-color:#4b5263;width:auto;padding:4px 10px}
 /* 装备 */
 .eqrow{display:flex;align-items:center;gap:8px;margin:6px 0}
 .eqtag{width:38px;color:#5c6370}
 .eqname{width:110px}
 .eqbar{flex:1;height:8px;background:#101216;border:1px solid #2b303b;border-radius:4px;overflow:hidden}
 .eqfill{display:block;height:100%;background:#98c379}
 .eqfill.low{background:#e5c07b}.eqfill.crit{background:#e06c75}
 /* 清单 */
 .chip{display:inline-block;padding:1px 7px;border-radius:9px;background:#101216;border:1px solid #2b303b;
       margin:2px 3px 2px 0;font-size:11px}
 .chip.on{border-color:#2e5d3f;color:#98c379}
 table{border-collapse:collapse;width:100%;font-size:12px}
 th{text-align:left;color:#5c6370;font-weight:400;border-bottom:1px solid #2b303b;padding:5px 6px}
 td{padding:4px 6px;border-bottom:1px solid #1f2229;vertical-align:top}
 tr:hover td{background:#1f2229}
 .y{color:#98c379}.n{color:#e06c75}.q{color:#e5c07b}
 .tag{font-size:10px;padding:0 5px;border-radius:3px;border:1px solid #2b303b;color:#8b93a1;margin-left:4px;white-space:nowrap}
 .tag.gap{border-color:#5d2e2e;color:#e06c75}
 .tag.more{border-color:#3a5d2e;color:#98c379}
 .tag.wait{border-color:#4a4a2e;color:#e5c07b}
 tr.wait td{opacity:.62}
 /* 信息名 + tag 不许折行，否则「资源点数量是否完整 等新快照」会把 tag 挤到下一行。 */
 #cov td:nth-child(2){white-space:nowrap}
 /* 覆盖表本身就是结论，不许折叠：33 行全露，页面上直接数得清。 */
 .covwrap{overflow-x:auto}
 /* 实体清单不折叠：这一页的用处就是"全摊开"，藏进滚动条等于白写。 */
 .entwrap{margin-bottom:14px}
 td.wrap{white-space:normal}
 td.name{white-space:nowrap}
 /* 40 个资源点排一列要 1700px，拆两列并排，一屏看得完。 */
 .entcols{display:grid;grid-template-columns:1fr 1fr;gap:0 18px}
 .entcols .colhead{font-size:11px;color:#5c6370;padding:2px 0 4px}
</style></head><body>
<h1>玩家视角 · 屏幕上能看到什么 <span id="beat" class="k">载入中…</span></h1>
<h2>把「玩家坐在屏幕前能看到的基本信息」逐块摊开，底下三列对照我们在每一块上缺了什么。</h2>
<div class="card" id="meta">—</div>
<div class="grid">
  <div class="card"><div class="lbl">① 状态条（屏幕左下三根）</div><div id="vitals"></div>
    <div class="note">玩家只看得到条的长度，条上不写数字。</div></div>
  <div class="card"><div class="lbl">② 时钟（屏幕右上表盘）</div><div id="clock"></div>
    <div class="note">表盘分三段 = 白天/黄昏/黑夜；外圈颜色 = 季节。</div></div>
  <div class="card"><div class="lbl">③ 体温（屏幕边缘 + 角色动作）</div><div id="thermo"></div>
    <div class="note">玩家没有数字，只有结霜/泛红和发抖/擦汗。</div></div>
  <div class="card wide"><div class="lbl">④ 物品栏（屏幕底部一排格子）</div><div id="bag"></div></div>
  <div class="card"><div class="lbl">⑤ 手持槽 + 两个护甲槽</div><div id="equip"></div></div>
  <div class="card"><div class="lbl">⑥ 制作栏（屏幕左侧）</div><div id="craft"></div></div>
  <div class="card"><div class="lbl">⑦ 地形 / 地图</div><div id="terrain"></div></div>
  <div class="card wide"><div class="lbl">⑧ 视野内能看见的实体（屏幕中央那块世界）</div><div id="ents"></div></div>
  <div class="card wide"><div class="lbl">⑧b 死亡结算屏（死后整屏覆盖 HUD）</div><div id="death"></div>
    <div class="note">死后 state.json 仍在每 2 秒刷新、age 一直新鲜 —— 不能用「数据新鲜」判断角色还活着。</div></div>
  <div class="card"><div class="lbl">⑨ 任务：这一局在干什么</div><div id="goal"></div>
    <div class="note">单机版没有任务栏。玩家视角里的「任务」只有两种：沙盒局的隐式目标「活下去」，和冒险模式/传送台的主动通关。</div></div>
  <div class="card"><div class="lbl">⑩ 迷雾：哪些地方还没去过</div><div id="fog"></div></div>
  <div class="card wide"><div class="lbl">⑪ 附近能交互什么 + 按哪个键</div><div id="acts"></div>
    <div class="note">这一列是「附近有啥 → 怎么跟他们交互」的落地形态：每个实体给出可动作 + 对应按键。</div></div>
  <div class="card wide"><div class="lbl">⑫ 视觉通道 × mod 通道 交叉校验（同一刻两条独立读数）</div><div id="vis"></div>
    <div class="note">截图读数是独立于 state.json 的第二条感知通道。两边同刻采样，任何一边错都会在这里露出来。</div></div>
</div>
<div class="card">
  <div class="lbl">⑨ 三列对照：玩家看得见 / state.json 采得到 / 旧观察台有没有上屏</div>
  <div id="covstat" class="note" style="margin-bottom:8px"></div>
  <div class="covwrap"><table id="cov"></table></div>
</div>
<script>
const BOOT = /*__BOOT__*/;
function pct(x){ return x==null ? 0 : Math.max(0, Math.min(100, x*100)); }
function esc(s){ return String(s==null?'':s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
function bar(label, cur, max, cls){
  const w = (cur!=null && max) ? Math.max(0, Math.min(100, cur/max*100)) : 0;
  return `<div class="bar"><span class="blab">${label}</span>`
    + `<span class="btrack"><span class="bfill ${cls}" style="width:${w}%"></span></span>`
    + `<span class="bnum">${cur==null?'—':cur}${max?' / '+max:''}</span></div>`;
}
// 14x14 小图标占位：玩家看到的是精灵图，我们手上只有 prefab 字符串
function icon(p){ return ''; }
function render(j){
  const m = document.getElementById('meta');
  const age = j.age_sec;
  const fresh = j.fresh;
  let agetxt;
  if (age < 60) agetxt = Math.round(age) + ' 秒前';
  else if (age < 3600) agetxt = Math.round(age/60) + ' 分钟前';
  else if (age < 86400) agetxt = (age/3600).toFixed(1) + ' 小时前';
  else agetxt = (age/86400).toFixed(1) + ' 天前';
  m.innerHTML = `<b class="${fresh?'ok':'bad'}">${fresh?'数据新鲜':'数据已过期'}</b>`
    + ` · 快照 ${esc(agetxt)} · ${esc(j.player.name)} <span class="k">(${j.player.x}, ${j.player.z})</span>`
    + `<br><span class="k">来源 ${esc(j.path)}</span>`
    + (fresh ? '' : `<br><span class="bad">游戏当前没在跑，这一页显示的是最后一份快照——布局是真的，数值是旧的。</span>`);

  document.getElementById('vitals').innerHTML = j.vitals.map(v => bar(v.label, v.cur, v.max, v.cls)).join('');

  const c = j.clock;
  const pcls = c.phase === 'day' ? 'pday' : (c.phase === 'dusk' ? 'pdusk' : 'pnight');
  document.getElementById('clock').innerHTML = `<div class="clock">`
    + `<div class="dial"><div class="seg ${pcls}"></div><b>${c.day==null?'?':'D'+c.day}</b></div>`
    + `<div><div><span class="ckey">时段 </span><span class="cval">${esc(c.phase_cn||'?')}</span></div>`
    + `<div><span class="ckey">季节 </span><span class="cval">${esc(c.season_cn||'?')}</span></div>`
    + `<div><span class="ckey">时间倍率 </span><span class="cval">${c.time_scale==null?'采不到':c.time_scale}</span></div></div></div>`;

  const t = j.thermo;
  function xpos(v){ return ((v - t.min) / (t.max - t.min)) * 100; }
  let h = '<div class="therm">';
  h += `<div class="tz" style="left:0%;width:${(0-t.min)/(t.max-t.min)*100}%;background:#3a4a63"></div>`;
  h += `<div class="tz" style="left:${(0-t.min)/(t.max-t.min)*100}%;width:${(30-0)/(t.max-t.min)*100}%;background:#2e4d33"></div>`;
  h += `<div class="tz" style="left:${(30-t.min)/(t.max-t.min)*100}%;width:${(t.max-30)/(t.max-t.min)*100}%;background:#5d2e2e"></div>`;
  if (t.ambient != null) h += `<div class="tmark" style="left:${xpos(t.ambient)}%;opacity:.45"><i>环${t.ambient}</i></div>`;
  if (t.body != null) h += `<div class="tmark" style="left:${xpos(t.body)}%"><i>体${t.body}</i></div>`;
  h += '</div>';
  h += `<div style="margin-top:10px">体温 <span class="ac">${t.body==null?'采不到（旧 mod 没这个字段）':t.body+' ℃'}</span>`;
  h += ` · 环境 <span class="ac">${t.ambient==null?'—':t.ambient+' ℃'}</span></div>`;
  h += `<div>${t.freezing===true?'<span class="bad">正在冻僵</span>':(t.freezing===false?'<span class="ok">不冷</span>':'<span class="q">冻结状态未上报</span>')}`;
  if (t.overheating === true) h += ' <span class="bad">过热</span>';
  h += `</div>`;
  document.getElementById('thermo').innerHTML = h;

  const b = j.bag;
  const slots = b.slots || 0;
  let bh = '<div class="slots">';
  const items = b.items || [];
  for (let i = 0; i < Math.max(slots, items.length); i++) {
    const it = items[i];
    if (it) {
      bh += `<div class="slot"><div class="nm">${esc(it.name)}</div><div class="id">${esc(it.prefab)}</div>`
        + (it.count > 1 ? `<div class="ct">×${it.count}</div>` : '') + '</div>';
    } else if (i < slots) {
      bh += '<div class="slot empty"></div>';
    }
  }
  if (!slots) bh += '<div class="slot unknown"><div class="nm">容量<br>未上报</div></div>';
  bh += '</div>';
  bh += `<div class="note">已用 <span class="ac">${b.used}</span> 格 / 容量 <span class="ac">${slots||'?'}</span> 格`;
  if (!slots) bh += '（旧 mod 没有 inv_slots，玩家数一下就知道，我们不知道）';
  bh += '</div>';
  document.getElementById('bag').innerHTML = bh;

  const e = j.equip;
  function eqrow(tag, obj){
    if (!obj || !obj.prefab) return `<div class="eqrow"><span class="eqtag">${tag}</span><span class="k">空</span></div>`;
    const p = obj.percent != null ? Math.round(obj.percent*100) : (obj.fuel != null ? Math.round(obj.fuel*100) : (obj.uses != null ? Math.round(obj.uses*100) : null));
    const cls = p==null ? '' : (p < 25 ? 'crit' : (p < 55 ? 'low' : ''));
    return `<div class="eqrow"><span class="eqtag">${tag}</span><span class="eqname">${esc(obj.name)}</span>`
      + `<span class="eqbar"><span class="eqfill ${cls}" style="width:${p==null?0:p}%"></span></span>`
      + `<span class="bnum">${p==null?'?':p+'%'}</span></div>`;
  }
  let eh = eqrow('手持', e.hand.prefab ? {prefab:e.hand.prefab, name:e.hand.name, fuel:e.hand.fuel, uses:e.hand.uses} : null);
  eh += eqrow('头部', e.head);
  eh += eqrow('身体', e.body);
  eh += `<div class="note">玩家看得见图标下的耐久横条；我们读的是 armor.condition / finiteuses.current。</div>`;
  document.getElementById('equip').innerHTML = eh;

  const cr = j.craft;
  let ch = `<div class="note" style="margin-bottom:6px">共 ${cr.total} 条，现在能做 <span class="ok">${cr.ok.length}</span> 条</div>`;
  ch += cr.ok.map(r => `<span class="chip on">${esc(r.name||r.prefab||r.recipe||'?')}</span>`).join('');
  ch += '<div style="margin-top:8px" class="k">缺料 / 没解锁</div>';
  // mod 侧的 need 是 ["twigs x4", "cutgrass x4"] 这种字符串数组（recipe_status 里
  // 用 string.format("%s x%d", ...) 拼的），不是对象；别再去取 n.prefab/n.count。
  const needText = n => (n && typeof n === 'object') ? `${n.prefab||n.item||n}×${n.count||n.n||'?'}` : String(n);
  ch += cr.locked.slice(0, 12).map(r => {
    const need = (r.need||[]).map(needText).join('+');
    const locked = r.locked ? ' <span class="k">未解锁</span>' : '';
    return `<span class="chip">${esc(r.name||r.prefab||r.recipe||'?')}${locked}${need?' <span class="k">'+esc(need)+'</span>':''}</span>`;
  }).join('');
  if (cr.locked.length > 12) ch += `<div class="note">只列了前 12 条，还有 ${cr.locked.length-12} 条没显示。</div>`;
  document.getElementById('craft').innerHTML = ch;

  const tr = j.terrain;
  document.getElementById('terrain').innerHTML =
    `<div><span class="ckey">地图已探索 </span><span class="${tr.map_ok?'ok':'q'}">${tr.map_ok===true?'是':(tr.map_ok===false?'否':'未上报')}</span></div>`
    + `<div><span class="ckey">地面采样 </span><span class="${tr.ground_ok?'ok':'q'}">${tr.ground_ok===true?'有':(tr.ground_ok===false?'无':'未上报')}</span></div>`
    + `<div><span class="ckey">海岸最近 </span><span class="cval">${tr.coast_near?('距 '+tr.coast_near.dist+' 格'):'—'}</span></div>`
    + `<div><span class="ckey">海面探针 </span><span class="cval">近 ${tr.sea} / 远 ${tr.sea_far}</span></div>`
    + `<div class="note">玩家能看见水和岸边，但看不出"距海岸 2 格"这种数字。</div>`;

  const g = j.entities.groups;
  // 这张卡是「mod 原样上报了什么」，所以保留字段名（work / fresh），不做 ④ 卡那种通俗化改写。
  // 但生物身上的 work/fresh 是死后形态留下的（birds.lua 给活鸟挂 cookable/perishable），
  // 直接当当前状态读会误判，所以在表头统一点明，不逐行重复。
  function entrows(arr){
    return arr.map(x => {
      let st = [];
      if (x.ready === true) st.push('熟了');
      if (x.ready === false) st.push('没熟');
      if (x.work != null) st.push('work '+x.work);
      if (x.product) st.push('产 '+x.product);
      if (x.fresh != null) st.push('fresh '+x.fresh);
      if (x.tags && x.tags.length) st.push('tag:'+x.tags.join(','));
      if (x.food) st.push('食物');
      return `<tr><td class="name">${esc(x.name)} <span class="k">${esc(x.prefab)}</span></td>`
        + `<td>${x.dist==null?'—':x.dist}</td><td class="wrap">${esc((x.caps||[]).join(' '))}</td>`
        + `<td class="k wrap">${esc(st.join(' · ')||'—')}</td></tr>`;
    }).join('');
  }
  const ENT_HEAD = '<tr><th style="width:150px">是什么</th><th style="width:52px">距离</th><th style="width:118px">能做什么</th><th>状态</th></tr>';
  function enttable(title, arr, note){
    if (!arr.length) return `<div class="entwrap"><span class="k">${title}（0）</span></div>`;
    // 条目多就拆两列并排：一列排 40 行，页面会长到没法对比。
    const half = arr.length > 12 ? Math.ceil(arr.length / 2) : arr.length;
    let h = `<div class="entwrap"><span class="k">${title}（${arr.length}）</span>`;
    if (note) h += `<div class="note" style="margin:4px 0 4px">${note}</div>`;
    if (half === arr.length){
      h += `<table>${ENT_HEAD}${entrows(arr)}</table>`;
    } else {
      h += `<div class="entcols"><div><table>${ENT_HEAD}${entrows(arr.slice(0, half))}</table></div>`
        + `<div><table>${ENT_HEAD}${entrows(arr.slice(half))}</table></div></div>`;
    }
    return h + '</div>';
  }
  const vw = j.entities.view;
  let eh2 = `<div class="note" style="margin-bottom:8px">半径 60 格内一共 ${j.entities.total} 个实体，按距离排序。玩家看到的是画面里的一小块；我们拿到的是这整张清单 + 精确距离。`;
  if (vw && vw.cut) {
    eh2 += `<br><span class="warn">注意：资源点只报了最近的 ${vw.resources_shown} 个（视野内实际 ${vw.resources_seen} 个，上限 ${vw.resource_cap}）`
      + (vw.trimmed ? `，总数也压到了 ${vw.total_cap} 条` : '')
      + `。这是**我们比玩家少**的地方——玩家眼睛能看到视野里全部资源点。</span>`;
  }
  eh2 += `</div>`;
  eh2 += enttable('生物', g.creatures,
    '生物身上的 <b>work</b> 是「网/陷阱要几下」，不是血量；<b>fresh</b> 是原版给活物挂的 killed-prey 尸体腐败计时（<span class="k">prefabs/birds.lua</span>），活着时不走，别当剩余新鲜度读。');
  eh2 += enttable('资源点', g.resources,
    '资源点上的 <b>work</b> 是采集/砍伐/挖掘还要几下：树 15、石头 6、草 1。');
  eh2 += enttable('地上掉落物', g.drops, null);
  eh2 += enttable('其他', g.other, null);
  document.getElementById('ents').innerHTML = '<div class="entwrap">' + eh2 + '</div>';

  const d = j.death;
  const dEl = document.getElementById('death');
  if (!d || !d.ok) {
    dEl.innerHTML = `<span class="q">${esc((d && d.why) || '无死亡记录')}</span>`;
  } else if (!d.boot_match) {
    // death.json 不随重开新局删除：boot 对不上就是上一局的残留。
    // 这时 state.json 是活的，硬把旧死因贴上去会误导成「现在已经死了」。
    dEl.innerHTML = `<span class="q">上一局的死亡记录</span>`
      + ` <span class="k">· ${d.day==null?'?':d.day} 天 · ${esc(d.cause_cn||'')}`
      + ` · 记录于 ${Math.round(d.age_sec)} 秒前</span>`
      + `<div class="note">death.json 里的 boot（${d.boot}）和 state.json 的 boot 不一致，`
      + `说明这是重开世界之前那一局的记录，本局还活着。</div>`;
  } else {
    // cause" NIL" 是引擎的中性标记，不是实体名；页面上必须翻译成人话，
    // 否则会以为有个叫 NIL 的怪打死了角色。
    const cl = d.charlie_likely
      ? ` <span class="warn">· 夜间无攻击者，最可能是黑影（Charlie）</span>`
      : (String(d.cause_raw) === 'NIL'
         ? ` <span class="warn">· 无攻击者，不一定是黑影（站在全黑处白天也会被打）</span>`
         : '');
    // level_shown 才是结算屏上印的等级（deathscreen.lua:269 显示 level+1），
    // level 是 GetLevelForXP 的 0-based 返回值，两者不能混着报。
    const xpTxt = (d.xp != null)
      ? `结算屏等级 ${d.level_shown != null ? d.level_shown : '—'}`
        + ` <span class="k">（接口值 ${d.level != null ? d.level : '—'}）</span>`
        + ` · 存档 XP ${d.xp}`
      : `<span class="wait">结算屏显示等级/XP，但 death.json 里还没有这两个字段（待补采）</span>`;
    const xpMore = (d.xp_for_days != null || d.xp_cap != null)
      ? `<div><span class="ckey">结算 </span>本局应得 ${d.xp_for_days==null?'—':d.xp_for_days}`
        + ` · 上限 ${d.xp_cap==null?'—':d.xp_cap}`
        + ` <span class="k">（这两个数只写进存档，结算屏不显示）</span></div>`
      : '';
    dEl.innerHTML = `<div><span class="ckey">存活 </span><span class="cval">${d.numcycles==null?(d.day==null?'—':d.day):d.numcycles} 天</span>`
      + ` <span class="k">· 死于 ${esc(d.phase_cn||d.phase||'?')} · 血量 ${d.hp==null?'—':d.hp}</span></div>`
      + `<div><span class="ckey">死因 </span><span class="bad">${esc(d.cause_cn)}</span>${cl}</div>`
      + `<div><span class="ckey">等级 </span>${xpTxt}</div>`
      + xpMore
      + `<div class="note">death.json 记录于 ${Math.round(d.age_sec)} 秒前，和 state.json 是两个独立文件；`
      + `boot 一致（${d.boot}）说明这就是本局。</div>`;
  }

  // ---- ⑨ 任务：DS 单机版没有任务栏 ------------------------------------
  // 全 data/scripts 里没有任何玩家任务系统（grep 只在台词里出现 quest）。
  // 玩家能感知的「任务」只有两条线：沙盒局活下去、冒险模式推关卡。
  // 这里不给玩家编任务，只报「这一局现在踩在哪条线上」。
  const gl = j.entities.groups || {};
  const goalEnts = [].concat(gl.creatures || [], gl.resources || [], gl.drops || [], gl.other || []);
  const GOAL_PREFABS = [
    ['teleportato', '木制传送台（Wooden Thing）'],
    ['teleportato_parts', '传送台零件'],
    ['teleportato_checkmate', '传送台棋子'],
    ['diviningrod', '探矿杖'],
    ['diviningrodbase', '探矿杖基座'],
    ['diviningrodstart', '探矿杖起点'],
    ['adventure_portal', '麦斯威尔之门'],
    ['sunkboat', '沉船'],
  ];
  const goalHits = GOAL_PREFABS.filter(gp => goalEnts.some(x => x && x.prefab === gp[0]));
  let gEl = document.getElementById('goal');
  if (!gl || !goalEnts.length) {
    gEl.innerHTML = `<span class="q">这一帧没有实体清单，判不出在哪条线上</span>`;
  } else {
    let gh = `<div><span class="ckey">沙盒局隐式目标 </span><span class="cval">活下去</span>`
      + ` <span class="k">· 现在是第 ${j.clock && j.clock.day != null ? j.clock.day : '—'} 天</span>`
      + ` <span class="tag wait">被动目标</span></div>`;
    gh += `<div><span class="ckey">主动通关线 A </span><span class="cval">木制传送台 + 4 个零件</span>`
      + ` <span class="k">（零件要用探矿杖找，集齐后跳下一世界）</span></div>`;
    gh += `<div><span class="ckey">主动通关线 B </span><span class="cval">麦斯威尔之门</span>`
      + ` <span class="k">（冒险模式五关，进度存在存档索引里）</span></div>`;
    if (goalHits.length) {
      gh += `<div><span class="ckey">60 格内已看到 </span>`
        + goalHits.map(gp => `<span class="tag more">${esc(gp[1])}</span>`).join('') + `</div>`;
    } else {
      gh += `<div><span class="ckey">60 格内已看到 </span>`
        + `<span class="tag gap">没有</span>`
        + ` <span class="k">附近没看到传送台 / 麦斯威尔之门 / 探矿杖，这一局还没进入通关线。</span></div>`;
    }
    gh += `<div class="note">单机版没有任务栏。上面两条是游戏里真实存在的「能通关」路径，`
      + `平时玩的就是沙盒局——没有任务提示，只有活下去。</div>`;
    gEl.innerHTML = gh;
  }

  // ---- ⑩ 迷雾：哪些地方还没去过 ----------------------------------------
  const fr = j.fog;
  let fEl = document.getElementById('fog');
  if (!fr || !fr.ok) {
    fEl.innerHTML = `<span class="q">${esc((fr && fr.why) || 'fog.json 读不了')}</span>`;
  } else {
    const st = fr.stats || {};
    const known = (st.land || 0) + (st.sea || 0) + (st.unknown || 0);
    const covPct = (st.coverage_pct == null) ? null : Number(st.coverage_pct);
    const covTxt = covPct == null ? '—' : (covPct < 1 ? covPct.toFixed(1) : covPct.toFixed(0)) + '%';
    let fh = `<div><span class="ckey">网格 </span><span class="cval">${st.gw}×${st.gh}</span>`
      + ` <span class="k">· 每格 ${fr.cell} 格宽 · </span>`
      + (fr.usable ? '<span class="ok">数据新鲜</span>' : '<span class="warn">数据过期</span>') + `</div>`;
    fh += `<div><span class="ckey">陆地已探 </span><span class="cval">${st.land || 0}</span>`
      + `<span class="k"> / ${known} 格已知地形</span>`
      + ` <span class="tag ${covPct != null && covPct >= 100 ? 'more' : 'gap'}">${covTxt}</span></div>`;
    fh += `<div><span class="ckey">还没去的边界 </span><span class="cval">${st.frontier == null ? '—' : st.frontier}</span>`
      + ` <span class="k">处（已探格旁边紧挨着未探格）</span></div>`;
    fh += `<div><span class="ckey">玩家位置 </span><span class="cval">`
      + `${fr.ptx == null ? '—' : fr.ptx.toFixed(1)}, ${fr.ptz == null ? '—' : fr.ptz.toFixed(1)}</span>`
      + ` <span class="k">格（世界坐标）</span></div>`;
    if (fr.next_step) {
      const nx = fr.next_step[0], nz = fr.next_step[1], nd = fr.next_step[2];
      const distTxt = (nd == null) ? '距离未知' : (nd === 0 ? '距离 0 格（已经在边界上）' : `${nd} 格`);
      fh += `<div><span class="ckey">下一步去哪 </span><span class="ac">${nx.toFixed(1)}, ${nz.toFixed(1)}</span>`
        + ` <span class="k">· ${distTxt} · 朝这个方向走能揭开新地图</span></div>`;
    } else {
      fh += `<div><span class="ckey">下一步去哪 </span><span class="q">算不出路线（周围可能已探完，或被水挡住）</span></div>`;
    }
    fh += `<div class="note">${esc(fr.summary || '')}<br>`
      + `这张图是 mod 按 tilevisited 重拼的粗格图，格宽 ${fr.cell} 格；玩家在小地图上看到的是同一批数据，`
      + `但看不到「还剩多少格没探」这种数字。</div>`;
    fEl.innerHTML = fh;
  }

  // ---- ⑪ 附近能交互什么 + 按哪个键 --------------------------------------
  // caps 词表严格照 probe/modmain.lua 的 entity_capabilities，不自造动作名。
  const ACT_MAP = {
    pick: ['空格', '采集'],
    harvest: ['空格', '收获'],
    chop: ['空格', '砍树'],
    mine: ['空格', '挖矿'],
    hammer: ['空格', '锤掉'],
    work: ['空格', '作业'],
    activate: ['空格', '激活/使用'],
    pickup: ['空格', '捡起'],
    attack: ['F', '攻击'],
    cookstation: ['空格', '开锅做饭'],
  };
  // 这几项不是「按哪个键」，是「这个实体能拿来干嘛」，单独放状态列。
  const ACT_INFO = { eat: '能吃', cookable: '可下锅', resource: '可燃/有耐久' };
  // 生物身上的 edible/perishable/cookable 是「它死后变成的东西」的属性，不是活体现在能干嘛：
  // 乌鸦自己有 eater（吃东西的），cookable 只是挂在活体上的形态（birds.lua:144）；
  // fresh=960 是所有生物尸体共用的默认腐败计时。对生物改写成「击杀后」口径。
  const ACT_INFO_CREATURE = { eat: '击杀后可食用', cookable: '击杀后可下锅', resource: '击杀后有掉落' };
  // work 是兜底能力（「能对它做点什么」但没细分），和具体动作同时存在时只显示具体的，
  // 否则蝴蝶会被写成「空格 作业 F 攻击」、石头写成「空格 作业 空格 挖矿」。
  const ACT_SPECIFIC = ['attack', 'mine', 'hammer', 'chop', 'pick', 'harvest',
    'pickup', 'cookstation', 'activate'];
  const actLists = [
    ['生物', gl.creatures || []],
    ['资源点', gl.resources || []],
    ['地上掉落物', gl.drops || []],
    ['其他', gl.other || []],
  ];
  let aEl = document.getElementById('acts');
  let actRows = '';
  let actCount = 0;
  const actItems = [];
  actLists.forEach(kv => {
    (kv[1] || []).forEach(x => {
      if (!x || !x.caps || !x.caps.length) return;
      const keys = [];
      const infos = [];
      const isCreature = (kv[0] === '生物');
      const INFO = isCreature ? ACT_INFO_CREATURE : ACT_INFO;
      const hasSpecific = x.caps.some(cp => ACT_SPECIFIC.indexOf(cp) >= 0);
      x.caps.forEach(cp => {
        if (ACT_MAP[cp]) {
          if (cp === 'work' && hasSpecific) return;  // 有具体动作就不显示兜底的 work
          keys.push(ACT_MAP[cp]);
        } else if (INFO[cp]) infos.push(INFO[cp]);
      });
      if (!keys.length && !infos.length) return;
      // 同一实体可能有多个动作（比如树上还挂着东西），按键去重保序，中间用分隔符断开。
      const seen = {};
      const uniq = keys.filter(k => (seen[k[0] + k[1]] ? false : (seen[k[0] + k[1]] = true)));
      const actTxt = uniq.map(k => `<span class="tag ${k[0] === 'F' ? 'gap' : 'more'}">${esc(k[0])} ${esc(k[1])}</span>`).join('<span class="q"> / </span>');
      const stat = [];
      if (x.ready === true) stat.push('熟了');
      if (x.ready === false) stat.push('没熟');
      // work 是 workable:GetWorkLeft()，同一个数字在不同实体上是不同含义：
      //   树 work=15 是树干耐久、石头 work=6 是矿脉耐久（要砍/挖这么多下）——值得显示；
      //   草/树苗/浆果丛 work=1 就是「一次采集」，写出来和「产 cutgrass」重复，是噪音；
      //   生物 work=1 是「网或陷阱要几下」，不是血量。
      // 直接统一写「耐久」会让人以为草和蝴蝶有耐久，所以只在该显示的地方显示。
      if (x.work != null) {
        if (isCreature) stat.push('捕获需 ' + x.work);
        else if (x.caps.indexOf('chop') >= 0) stat.push('砍 ' + x.work + ' 下');
        else if (x.caps.indexOf('mine') >= 0) stat.push('挖 ' + x.work + ' 下');
        else if (x.caps.indexOf('hammer') >= 0) stat.push('锤 ' + x.work + ' 下');
      }
      if (x.product) stat.push('产 ' + x.product);
      // fresh 是所有生物尸体共用的默认腐败计时（实测恒 960），对活物没有意义，只在非生物上显示。
      if (x.fresh != null && !isCreature) stat.push('腐败 ' + x.fresh);
      if (infos.length) stat.push(infos.join('/'));
      actItems.push({
        dist: (x.dist == null ? 1e9 : x.dist),
        html: `<tr><td class="name">${esc(x.name)} <span class="k">${esc(x.prefab)}</span></td>`
          + `<td>${esc(kv[0])}</td>`
          + `<td>${x.dist == null ? '—' : x.dist} 格</td>`
          + `<td class="wrap">${actTxt || '<span class="q">无可执行动作</span>'}</td>`
          + `<td class="k wrap">${esc(stat.join(' · ') || '—')}</td></tr>`,
      });
    });
  });
  // 玩家问的是「我附近都有啥」，所以跨类别按距离统一排序；类别仍由「类别」列标注。
  actItems.sort((a, b) => a.dist - b.dist);
  actRows = actItems.map(it => it.html).join('');
  actCount = actItems.length;
  if (!actRows) {
    aEl.innerHTML = `<span class="q">60 格内没有可交互的东西</span>`;
  } else {
    aEl.innerHTML = `<div class="note" style="margin-bottom:8px">`
      + `一共 ${actCount} 个能动手的实体，<b>从近到远</b>排列（跨类别，类别见第二列）。<b>按键是引擎内置默认值</b>`
      + `——<code>CONTROL_ACTION</code>/<code>CONTROL_ATTACK</code> 在 <code>data/scripts/constants.lua</code> 里，`
      + `但键码→动作的默认绑定写死在引擎 C++（<code>DontStarveInputHandler.h</code>），`
      + `<code>data/scripts</code> 和 <code>settings.ini</code> 里都查不到，改过键位的请以自己游戏里为准。`
      + `「能做什么」那一列全部来自 mod 的能力识别，不是猜的。</div>`
      + `<div class="entwrap"><table>`
      + `<tr><th style="width:150px">是什么</th><th style="width:80px">类别</th>`
      + `<th style="width:64px">距离</th><th style="width:230px">按哪个键 / 怎么交互</th><th>状态</th></tr>`
      + actRows + `</table></div>`;
  }

  // ---- ⑫ 视觉通道 × mod 通道 交叉校验 ------------------------------------
  const v = j.vision;
  let vEl = document.getElementById('vis');
  if (!v || !v.ok) {
    vEl.innerHTML = `<span class="q">${esc((v && v.why) || '视觉通道没跑')}</span>`;
  } else if (!v.in_game) {
    vEl.innerHTML = `<div><span class="ckey">视觉通道 </span><span class="bad">没读到 HUD</span></div>`
      + `<div class="note">why：${esc(v.why || '')}<br>`
      + `这不是抓帧失败——抓帧本身成功，只是画面上没有 HUD 环带（死亡结算屏 / 主菜单 / 加载中都会这样）。</div>`;
  } else {
    const FN = { hunger: '饥饿', sanity: '理智', health: '血量' };
    let vh = `<div><span class="ckey">读到的数字 </span>`
      + ['hunger', 'sanity', 'health'].map(f => {
          const val = (v.read || {})[f];
          const dg = (v.digits || {})[f];
          const cf = (v.conf || {})[f];
          return `<span class="tag ${val == null ? 'gap' : 'more'}">${esc(FN[f])} ${val == null ? '—' : val}`
            + (dg ? ` <span class="k">「${esc(dg)}」</span>` : '')
            + (cf != null ? ` <span class="k">${cf}</span>` : '') + `</span>`;
        }).join(' ') + `</div>`;
    vh += `<div><span class="ckey">两通道一致 </span>`
      + `<span class="${v.agree === v.total && v.total > 0 ? 'ok' : 'warn'}">${v.agree} / ${v.total}</span>`
      + ` <span class="k">项（容差内算一致）</span></div>`;
    if (v.rows && v.rows.length) {
      vh += `<div class="entwrap" style="margin-top:8px"><table>`
        + `<tr><th style="width:60px">字段</th><th style="width:60px">视觉</th><th style="width:66px">mod</th>`
        + `<th style="width:58px">差</th><th style="width:190px">切出的字形</th>`
        + `<th style="width:56px">置信</th><th style="width:60px">时差</th><th>一致</th></tr>`
        + v.rows.map(r => `<tr class="${r.agree ? '' : 'wait'}">`
            + `<td>${esc(FN[r.field] || r.field)}</td>`
            + `<td>${r.hud == null ? '—' : r.hud}</td>`
            + `<td>${r.state == null ? '—' : r.state}</td>`
            + `<td>${r.delta == null ? '—' : (r.delta > 0 ? '+' : '') + r.delta}</td>`
            + `<td class="k">${esc(r.digits || '—')}</td>`
            + `<td>${r.conf == null ? '—' : r.conf}</td>`
            + `<td class="k">${r.ts_gap == null ? '—' : r.ts_gap + 's'}</td>`
            + `<td>${r.agree ? '<span class="ok">是</span>' : '<span class="warn">否（容差 ' + r.tol + '）</span>'}</td>`
            + `</tr>`).join('')
        + `</table></div>`;
    }
    vh += `<div class="note">视觉通道是<b>截图</b>：把画面里的数字切成字形再和模板比对（<code>tools/vision.py</code>）。`
      + `mod 通道是 <code>state.json</code> 的浮点值。两条通道独立，所以能互相验。`
      + `HUD 显示的是 <code>math.ceil(值)</code>，这里按 ceil 比。`
      + `时差不是零——两条通道不是同一刻采样的，饥饿一直在掉，所以差 1~2 点属正常，`
      + `容差里已经把时差折进去了。${v.sentinel ? `哨兵像素 ${v.sentinel.gold_px} 个，` : ''}`
      + `帧尺寸 ${v.size ? v.size[0] + '×' + v.size[1] : '—'}。</div>`;
    vEl.innerHTML = vh;
  }

  const cs = j.coverage_stat;
  document.getElementById('covstat').innerHTML =
    `共 ${cs.rows} 项 · 玩家看得见 <span class="ac">${cs.player_sees}</span> 项 · `
    + `state.json 采得到 <span class="ac">${cs.we_have}</span> 项 · `
    + `旧观察台上屏 <span class="ac">${cs.old_shows}</span> 项 · `
    + `<span class="bad">采到了却没上屏 ${cs.we_have_but_old_hides} 项</span> · `
    + `<span class="warn">玩家看得见而我们没采 ${cs.player_sees_but_we_miss} 项</span>`
    + (cs.pending_new_snapshot
      ? ` · <span class="ac">新 mod 已补采、等新快照 ${cs.pending_new_snapshot} 项</span>` : '');

  let th = '<tr><th style="width:60px">区域</th><th style="width:186px">信息</th><th style="width:206px">玩家怎么看到的</th>'
    + '<th style="width:92px">玩家看得见</th><th style="width:92px">state.json</th><th style="width:88px">旧观察台</th><th>我们这边的值</th></tr>';
  let tb = j.coverage.map(r => {
    // pending 单独一档：这是「新 mod 已经补采了，手上这份快照还是旧的」，
    // 打成「盲区」会把改造进度看反——盲区必须是"现在也拿不到"。
    const cls = r.pending ? 'wait' : (!r.seen && r.have ? 'more' : (r.seen && !r.have ? 'gap' : ''));
    const tag = r.pending ? '<span class="tag wait">等新快照</span>'
      : (!r.seen && r.have ? '<span class="tag more">超人</span>'
      : (r.seen && !r.have ? '<span class="tag gap">盲区</span>' : ''));
    return `<tr class="${cls}"><td class="k">${esc(r.area)}</td><td>${esc(r.item)}${tag}</td><td class="k">${esc(r.how)}</td>`
      + `<td class="${r.seen?'y':'n'}">${r.seen?'✓ 看得见':'✗ 看不见'}</td>`
      + `<td class="${r.have?'y':(r.present?'q':'n')}">${r.have?'✓ 采到':(r.present?'△ 空值':'✗ 没采')}</td>`
      + `<td class="${r.old?'y':'n'}">${r.old?'✓ 有':'✗ 没有'}</td>`
      + `<td class="ac">${esc(r.value)}</td></tr>`;
  }).join('');
  document.getElementById('cov').innerHTML = th + tb;
  document.getElementById('beat').textContent = '已载入';
}
async function load(){
  try{
    const j = BOOT || await (await fetch('/api/player')).json();
    if (!j.ok){
      document.getElementById('meta').innerHTML =
        `<b class="bad">读不到 state.json</b> ${esc(j.error)}<br><span class="k">${esc(j.path||'')} ${esc(j.hint||'')}</span>`;
      return;
    }
    render(j);
  }catch(e){ document.getElementById('beat').textContent = '断开 (' + e + ')'; }
}
load();
setInterval(() => { if (!BOOT) load(); }, 2000);
</script></body></html>"""

PLAYER_PAGE = _TEMPLATE.replace("/*__BOOT__*/", "null")


def render_standalone() -> str:
    """单文件快照：把当前 state.json 内嵌进去，双击就能看，不需要服务。"""
    blob = json.dumps(build_payload(), ensure_ascii=False).replace("</", "<\\/")
    return _TEMPLATE.replace("/*__BOOT__*/", blob)


def _main(argv: list[str]) -> int:
    if "--html" in argv:
        i = argv.index("--html")
        out = Path(argv[i + 1] if i + 1 < len(argv) else "player_view.html")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_standalone(), encoding="utf-8")
        print(f"已导出 {out}  ({out.stat().st_size} 字节)")
        return 0
    p = build_payload()
    if not p.get("ok"):
        print("读不到状态：", p.get("error"), p.get("hint", ""))
        return 1
    cs = p["coverage_stat"]
    print(f"快照 {p['age_sec']} 秒前 · {p['player']['name']} ({p['player']['x']}, {p['player']['z']})")
    print(f"三列对照：共 {cs['rows']} 项 · 玩家看得见 {cs['player_sees']} · "
          f"state.json 采得到 {cs['we_have']} · 旧观察台上屏 {cs['old_shows']}")
    real = [r for r in p["coverage"] if r["seen"] and not r["have"] and not r["pending"]]
    todo = [r for r in p["coverage"] if r["pending"]]
    print(f"  采到没上屏 {cs['we_have_but_old_hides']} 项（浪费）")
    print(f"  玩家看得见但我们没采 {len(real)} 项（真盲区）")
    for r in real:
        print(f"    [盲区] {r['area']}/{r['item']} —— 玩家{r['how']}，我们没有")
    if todo:
        print(f"  新 mod 已补采、这份快照还没有 {len(todo)} 项（不是盲区，等新快照）：")
        for r in todo:
            print(f"    [待采] {r['area']}/{r['item']}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
