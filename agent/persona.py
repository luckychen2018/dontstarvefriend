"""人格加载器。

人格不是提示词装饰。这里把 traits 换算成决策偏置，让"胆小"变成
"血量 55% 就开始跑"，让"囤积"变成"草要攒 1.5 倍"。观众能感觉到性格，
是因为行为被性格改变过，而不是因为它自我介绍。

台词库是另一件事：LLM 有 1~3 秒延迟，延迟期间得有人说话。
这些预生成台词就是用来填缝的，不需要每次都调模型。
"""

from __future__ import annotations

import json
import random
from pathlib import Path

DEFAULT_PATH = Path(__file__).parent.parent / "personas" / "wilson.json"


class Persona:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.name: str = data.get("name", "无名")
        self.voice: str = data.get("voice", "")
        self.desc: str = data.get("desc", "")
        self.traits: dict[str, float] = data.get("traits", {})
        self.bias: dict[str, float] = data.get("bias", {})
        self.lines: dict[str, list[str]] = data.get("lines", {})
        self._last: dict[str, str] = {}

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Persona":
        p = Path(path) if path else DEFAULT_PATH
        return cls(json.loads(p.read_text(encoding="utf-8")))

    def get(self, key: str, default: float = 0.0) -> float:
        return float(self.bias.get(key, default))

    def line(self, category: str, fallback: str = "") -> str:
        """取一句该情境下的台词，避免连续重复同一句。"""
        pool = self.lines.get(category) or []
        if not pool:
            return fallback
        if len(pool) > 1 and self._last.get(category) in pool:
            pool = [x for x in pool if x != self._last[category]]
        text = random.choice(pool)
        self._last[category] = text
        return text

    def prompt_block(self) -> str:
        """给 LLM 的人格描述。将来接模型时直接用。"""
        traits = "、".join(f"{k}{v:.0%}" for k, v in self.traits.items())
        return f"{self.name}：{self.desc} 性格倾向：{traits}。语气：{self.voice}"
