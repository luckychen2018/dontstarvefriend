"""统一事件流：一行一个 JSON，只追加，不改写。

为什么要它：现在是三份数据各说各话——state.json 每 0.4 秒整体覆盖、
agent.log 是给人看的文本、ack.json 只有最后一条。想复盘"那一刻到底发生了什么"
得把三份按时间戳对起来，而且覆盖掉的历史永远找不回来。

事件流把"发生过的每件事"按顺序写成一行一条：
  {"ts": 1699..., "kind": "decision", "plan": "gather", "args": {...}, "why": "..."}
  {"ts": 1699..., "kind": "result", "skill": "gather", "ok": true, "detail": "..."}
  {"ts": 1699..., "kind": "state", "day": 3, "phase": "dusk", "hp": 0.92, ...}

谁要看就订阅（HTTP 增量或 SSE），不看也不影响写入。写失败绝不抛出——
观测链路坏掉不能把决策一起带走。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "logs" / "events.jsonl"


def emit(kind: str, **fields) -> None:
    rec = {"ts": round(time.time(), 3), "kind": kind}
    rec.update(fields)
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def tail(since: int = 0) -> tuple[list[dict], int]:
    """读 since 字节之后的全部事件，返回 (事件列表, 新偏移)。

    按字节增量而不是按行号：日志被清理、进程重启都不会错位。
    半行（正在写）会被丢掉——下次再来时它已经完整了。
    """
    try:
        raw = PATH.read_bytes()
    except FileNotFoundError:
        return [], 0
    if since < 0 or since > len(raw):
        since = 0
    chunk = raw[since:]
    # 只消费到最后一个换行，避免把正在写入的半行当成完整事件
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return [], since
    body, next_off = chunk[: cut + 1], since + cut + 1

    out: list[dict] = []
    for line in body.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out, next_off
