"""情节记忆：把"今天发生了什么"落盘。

不做向量库。一天的直播也就几百条事件，全塞进上下文几千 token 就打住了。
真正需要的是「按情境检索」——入冬时翻出上一次冬天的死法，遇狗时翻出谁骗过它。
现在先只做写入和最近 N 条，检索等接上 LLM 再补。

一生一个文件：memories/life_01.jsonl。死了开新的一世，旧文件归档不删。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent / "memories"


class Memory:
    def __init__(self, life: int = 1, root: Path | str = ROOT) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.life = life
        self.path = self.root / f"life_{life:02d}.jsonl"
        self.world_notes = self.root / "world.md"
        self._buffer: list[dict] = []

    def event(self, kind: str, text: str, day: int = 0, **extra) -> None:
        rec = {"t": round(time.time(), 1), "day": day, "kind": kind, "text": text}
        rec.update(extra)
        self._buffer.append(rec)
        if len(self._buffer) >= 8:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        with self.path.open("a", encoding="utf-8") as f:
            for rec in self._buffer:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._buffer.clear()

    def recent(self, n: int = 20) -> list[dict]:
        """倒着读最后 n 条。文件可能很长，只读尾部。"""
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out = []
        for line in lines[-n:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def day_digest(self, day: int) -> str:
        """给 LLM 看的当日摘要。"""
        items = [r for r in self.recent(120) if r.get("day") == day]
        if not items:
            return f"第 {day} 天还没有记录。"
        counts: dict[str, int] = {}
        for r in items:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        stats = "，".join(f"{k}{v}次" for k, v in counts.items())
        last = items[-3:]
        tail = "；".join(r["text"] for r in last)
        return f"第 {day} 天：{stats}。最近：{tail}"

    def remember_world(self, note: str) -> None:
        """跨世保留的世界知识。"""
        with self.world_notes.open("a", encoding="utf-8") as f:
            f.write(f"- {note}\n")
