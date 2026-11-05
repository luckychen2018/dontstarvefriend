"""技能的工具化描述。

把"AI 能做什么"写成一份显式清单，而不是让它自由发挥。这份清单同时是两样东西：

1. 给模型看的 function schema（DeepSeek / OpenAI 的 tools 参数）
2. 程序层的白名单——清单外的动作一律拒绝

这是 MCP 的思路：模型只能调用注册过的工具，不能输出坐标、不能直接改游戏状态。
好处很实际：模型幻觉时最坏的结果是"选错工具"，而不是"角色走到一个不存在的地方"。

新增能力时只需要在这里加一条，模型和程序层会同时看到。
"""

from __future__ import annotations

from typing import Any, Callable

# 能被采集的东西。只列真机上确认存在的 prefab，
# 免得模型学会一个游戏里根本没有的词。
GATHERABLES = [
    "cutgrass", "twigs", "berries", "log", "flint", "carrot", "seeds", "petals",
]


def _gather_args(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "product": str(a.get("product") or "cutgrass"),
        # 半径给大一点：模型不知道"附近"有多远，让它别在 14 格这种
        # 小圈子里反复撞墙，是我们该做的事，不是它该学的事。
        "radius": 22.0,
        "target": max(1, min(20, int(a.get("target") or 4))),
    }


def _chop_args(a: dict[str, Any]) -> dict[str, Any]:
    return {"target": max(1, min(12, int(a.get("target") or 4))), "radius": 18.0}


def _explore_args(a: dict[str, Any]) -> dict[str, Any]:
    # 上限 4→8：一次调用走 8 段（≈112 格）才回到顶层打分，这是"心无旁骛"
    # 的物理基础——顶层每轮重新竞争就是打断的来源。上限只是安全阀，
    # 实际用几段由 drive 的 explore Option 决定。
    return {"legs": max(1, min(8, int(a.get("legs") or 3)))}


def _rest_args(a: dict[str, Any]) -> dict[str, Any]:
    return {"secs": max(4.0, min(60.0, float(a.get("secs") or 20)))}


def _no_args(_a: dict[str, Any]) -> dict[str, Any]:
    return {}


# ---------------------------------------------------------------------------
# 工具表
# name        模型看到的工具名
# skill       程序层真正执行的技能函数
# description 会原样进 prompt，所以要写成"什么时候该用它"，而不是"它做什么"
# ---------------------------------------------------------------------------
TOOLS: list[dict[str, Any]] = [
    {
        "name": "gather",
        "skill": "gather",
        "description": (
            "采集附近的自然资源，直到背包里有 target 个为止。"
            "草和树枝是生火做火把的原料；浆果能吃。"
            "附近没有会自动扩大搜索范围。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "product": {
                    "type": "string",
                    "enum": GATHERABLES,
                    "description": "要采什么",
                },
                "target": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "背包里希望达到的总数量",
                },
            },
            "required": ["product"],
        },
        "map": _gather_args,
    },
    {
        "name": "chop_trees",
        "skill": "chop",
        "description": "砍树拿木头。需要斧头，没有斧头会先尝试做一把。木头用来生营火、做工具。",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "integer", "minimum": 1, "maximum": 12,
                           "description": "想要多少木头"},
            },
            "required": [],
        },
        "map": _chop_args,
    },
    {
        "name": "explore",
        "skill": "explore",
        "description": (
            "往没去过的地方走，顺便捡路上的东西。"
            "只有在你不知道该干什么、或者周围资源明显不够时才用。"
            "天黑前不要用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "legs": {"type": "integer", "minimum": 1, "maximum": 4,
                         "description": "走几段，一段大约十四格"},
            },
            "required": [],
        },
        "map": _explore_args,
    },
    {
        "name": "make_light",
        "skill": "ensure_light",
        "description": (
            "保证有光。优先做火把（能带着走），其次生营火。"
            "天黑之后没有光会在二十秒内死亡，这是最常见死法。"
            "黄昏时就应该用。"
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
        "map": _no_args,
    },
    {
        "name": "eat",
        "skill": "cook_and_eat",
        "description": "吃点东西。有火会先烤熟再吃。只在饿的时候用，别把存粮吃光。",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "map": _no_args,
    },
    {
        "name": "rest",
        "skill": "rest",
        "description": "待在原地等一会儿。夜里守着火堆等天亮时用；白天没理由用。",
        "parameters": {
            "type": "object",
            "properties": {
                "secs": {"type": "number", "minimum": 4, "maximum": 60,
                         "description": "等多少秒"},
            },
            "required": [],
        },
        "map": _rest_args,
    },
    {
        "name": "flee",
        "skill": "flee",
        "description": "逃跑。附近有攻击性的东西，而且血量不健康时用。",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "map": _no_args,
    },
]

BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}


def schema_for_model() -> list[dict[str, Any]]:
    """转成 OpenAI / DeepSeek 的 tools 参数。"""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in TOOLS
    ]


def build_call(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """把模型的工具调用翻译成 (技能名, 技能参数)。

    模型给的名字或参数不合法时返回 None，由上层决定兜底。
    这里做严格校验，是因为"差一点"的参数在游戏里会变成
    "走到一个不存在的地方"或者"采一个没有的东西"。
    """
    tool = BY_NAME.get(name)
    if tool is None:
        return None
    mapper: Callable[[dict[str, Any]], dict[str, Any]] = tool["map"]
    try:
        return tool["skill"], mapper(args or {})
    except (TypeError, ValueError):
        return None


def catalog() -> str:
    """给 prompt 用的一句话清单，避免模型只看 schema 抓不到重点。"""
    return "\n".join(f"- {t['name']}：{t['description'].split('。')[0]}。" for t in TOOLS)
