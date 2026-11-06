"""用本地假服务验证 LLM 链路，不需要真密钥。

要验的是四件事，全部都是"等拿到密钥才发现就太晚"的部分：
1. 请求体符合 OpenAI / DeepSeek 的格式（tools 字段、messages 结构）
2. 返回里的 tool_calls 能被正确解析
3. 工具名和参数能映射到真实技能
4. 模型返回垃圾时不崩、能退回规则

假服务只监听 127.0.0.1 的一个随机端口，不连外网。
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))

from llm import LLMClient  # noqa: E402
from llm_brain import LLMBrain  # noqa: E402
from memory import Memory  # noqa: E402
from persona import Persona  # noqa: E402
from world import World  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CAPTURED: dict = {}


class Handler(BaseHTTPRequestHandler):
    reply: dict = {}

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        CAPTURED["body"] = json.loads(body.decode("utf-8"))
        CAPTURED["auth"] = self.headers.get("Authorization", "")

        data = json.dumps(self.reply).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_a) -> None:
        pass  # 静音，别把测试输出刷满


def tool_reply(name: str, args: dict, say: str) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": say,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }],
            }
        }]
    }


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"假模型服务已启动 127.0.0.1:{port}")

    failures: list[str] = []
    persona = Persona.load()
    memory = Memory(life=1, root=ROOT / "experiments" / "sim_memory")
    # 一帧最小可用的世界快照。之前用 simulate.FakeWorld 生成，但那是手写
    # 假引擎，已移除——llm_brain 只需要一个结构完整的快照，不挑来源。
    world = World({
        "ts": 100,
        "player": {"prefab": "wilson", "x": 0.0, "z": 0.0,
                   "health": 150.0, "health_max": 150.0,
                   "hunger": 150.0, "hunger_max": 150.0,
                   "sanity": 200.0, "sanity_max": 200.0,
                   "equipped": None, "inventory": [],
                   "counts": {"cutgrass": 2, "twigs": 2}},
        "world": {"day": 1, "phase": "day", "season": "autumn",
                  "is_day": True, "temperature": 22.0, "time_scale": 1.0},
        "entities": [
            {"prefab": "grass", "dist": 3.0, "x": 3.0, "z": 0.0, "caps": ["pick"]},
            {"prefab": "sapling", "dist": 4.0, "x": 4.0, "z": 0.0, "caps": ["pick"]},
        ],
    })

    def brain_with(reply: dict) -> LLMBrain:
        Handler.reply = reply
        b = LLMBrain(persona, memory)
        b.client = LLMClient({
            "provider": "local",
            "model": "fake",
            "base_url": f"http://127.0.0.1:{port}/v1",
            "timeout": 5,
        })
        return b

    # ---- 1. 正常调用 ----
    b = brain_with(tool_reply("gather", {"product": "cutgrass", "target": 5}, "先弄点草。"))
    plan = b.think(world)
    print(f"\n[1] 模型选 gather -> {plan}")
    if plan.skill != "gather" or plan.args.get("product") != "cutgrass":
        failures.append("工具调用没有映射到正确技能")
    if not plan.say:
        failures.append("台词丢失")
    if plan.args.get("radius") != 22.0:
        failures.append("参数映射没生效（radius 应由程序层决定）")

    # ---- 2. 请求体格式 ----
    body = CAPTURED.get("body") or {}
    print(f"[2] 请求字段: {sorted(body.keys())}")
    if "tools" not in body or not body["tools"]:
        failures.append("请求里没有 tools 字段")
    else:
        names = [t["function"]["name"] for t in body["tools"]]
        print(f"    工具清单: {names}")
        if "gather" not in names:
            failures.append("工具清单里缺 gather")
    if not body.get("messages") or body["messages"][0]["role"] != "system":
        failures.append("messages 结构不对")
    print(f"    system 长度 {len(body['messages'][0]['content'])} 字符")

    # ---- 3. 越界参数被纠正 ----
    b2 = brain_with(tool_reply("gather", {"product": "berries", "target": 999}, "多摘点。"))
    p2 = b2.think(world)
    print(f"[3] 越界 target=999 -> {p2}")
    if p2.args.get("target", 0) > 20:
        failures.append("target 没有被夹到上限")

    # ---- 4. 模型给不存在的工具 ----
    b3 = brain_with(tool_reply("teleport", {"x": 10}, "瞬移过去。"))
    p3 = b3.think(world)
    print(f"[4] 非法工具 teleport -> {p3.skill}（应退回规则）")
    if p3.skill == "teleport":
        failures.append("非法工具没有被拦截")
    if b3.warnings == 0:
        failures.append("没有记录兜底次数")

    # ---- 5. 模型只说话不调工具 ----
    b4 = brain_with({"choices": [{"message": {"role": "assistant", "content": "我想想。"}}]})
    p4 = b4.think(world)
    print(f"[5] 只说话 -> {p4.skill}（应退回规则）")
    if b4.warnings == 0:
        failures.append("只说话的情况没有兜底")

    # ---- 6. 服务端报错 ----
    Handler.reply = {"choices": []}
    b5 = LLMBrain(persona, memory)
    b5.client = LLMClient({
        "provider": "local", "model": "fake",
        "base_url": f"http://127.0.0.1:{port}/v1", "timeout": 5,
    })
    p5 = b5.think(world)
    print(f"[6] 返回体缺 choices -> {p5.skill}（应退回规则）")
    if p5.skill not in ("gather", "gather_pool", "explore", "ensure_light",
                        "rest", "eat", "cook_and_eat"):
        failures.append("异常返回没有兜底到合法技能")

    server.shutdown()

    print("\n" + "=" * 58)
    if failures:
        print("失败：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("全部通过：请求格式、工具解析、参数校验、异常兜底")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
