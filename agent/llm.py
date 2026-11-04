"""可切换的大模型客户端。

为什么自己写而不装 SDK：这里只用到 /chat/completions 一个接口，
而且必须能在没有任何第三方包的环境里跑起来（面板用的是独立 Python）。
用 urllib 发一个 POST 就够了，省掉一份依赖，也省掉"换 provider 就得换 SDK"的麻烦。

切换方式统一走 OpenAI 兼容协议：
    deepseek   https://api.deepseek.com            模型 deepseek-chat
    openai     https://api.openai.com/v1           模型 gpt-4o-mini
    local      http://127.0.0.1:11434/v1           ollama 等本地推理
配置在 config/llm.json，密钥只从环境变量读，不落盘。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "llm.json"

DEFAULTS: dict[str, Any] = {
    "provider": "deepseek",
    "model": "deepseek-chat",
    "base_url": "https://api.deepseek.com",
    "api_key_env": "DEEPSEEK_API_KEY",
    "timeout": 45,
    "temperature": 0.7,
    "max_tokens": 400,
}

# 常见 provider 的默认值，配置里只写 provider 就能用
PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
    },
    "local": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:14b",
        "api_key_env": "",
    },
}


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.provider = str(cfg.get("provider") or "deepseek")
        self.model = str(cfg.get("model") or DEFAULTS["model"])
        self.base_url = str(cfg.get("base_url") or "").rstrip("/")
        self.timeout = float(cfg.get("timeout") or 45)
        self.temperature = float(cfg.get("temperature") or 0.7)
        self.max_tokens = int(cfg.get("max_tokens") or 400)

        env_name = str(cfg.get("api_key_env") or "")
        self.api_key = os.environ.get(env_name, "") if env_name else ""
        self.key_source = "环境变量" if self.api_key else ""
        if not self.api_key:
            # 面板的设置对话框会把密钥写进配置文件，这里也认。
            # 优先级低于环境变量：临时覆盖用环境变量，长期配置用文件。
            self.api_key = str(cfg.get("api_key") or "")
            self.key_source = "配置文件" if self.api_key else "无"

        # 本地推理不需要密钥，所以"没有 key"只在远程 provider 时才算不可用
        self.available = bool(self.base_url) and (bool(self.api_key) or self.provider == "local")

        self.calls = 0
        self.failures = 0
        self.total_latency = 0.0
        self.last_error = ""

    # ------------------------------------------------------------------ 加载
    @classmethod
    def load(cls, path: Path | None = None) -> "LLMClient":
        cfg = dict(DEFAULTS)
        p = path or CONFIG_PATH
        try:
            if p.exists():
                cfg.update(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass

        provider = str(cfg.get("provider") or "deepseek")
        for k, v in PRESETS.get(provider, {}).items():
            # 配置里显式写了就以配置为准
            if not cfg.get(k):
                cfg[k] = v

        # 环境变量可以整体覆盖，方便临时切模型不用改文件
        cfg["provider"] = os.environ.get("LLM_PROVIDER", cfg["provider"])
        cfg["model"] = os.environ.get("LLM_MODEL", cfg["model"])
        cfg["base_url"] = os.environ.get("LLM_BASE_URL", cfg["base_url"])
        return cls(cfg)

    # ------------------------------------------------------------------ 调用
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
    ) -> dict[str, Any]:
        if not self.available:
            raise LLMError(
                f"没有可用的密钥：请设置环境变量 {self.cfg.get('api_key_env') or 'API key'}"
            )

        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}" if self.api_key else "",
            },
            method="POST",
        )

        t0 = time.monotonic()
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            self.failures += 1
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            self.last_error = f"HTTP {e.code}: {detail}"
            raise LLMError(self.last_error) from e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            self.failures += 1
            self.last_error = f"{type(e).__name__}: {e}"
            raise LLMError(self.last_error) from e

        self.total_latency += time.monotonic() - t0
        return payload

    def extract_call(self, payload: dict[str, Any]) -> tuple[str | None, dict[str, Any], str]:
        """从返回里取出 (工具名, 参数, 台词)。

        有的模型会把工具名塞在正文里而不是走 tool_calls，
        这种情况不猜——直接当作没选，交给上层兜底。
        """
        try:
            msg = payload["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            return None, {}, ""

        say = str(msg.get("content") or "").strip()
        calls = msg.get("tool_calls") or []
        if not calls:
            return None, {}, say

        fn = calls[0].get("function") or {}
        name = fn.get("name")
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except json.JSONDecodeError:
            args = {}
        return name, args, say

    @property
    def stats(self) -> dict[str, Any]:
        avg = self.total_latency / self.calls if self.calls else 0.0
        return {
            "calls": self.calls,
            "failures": self.failures,
            "avg_latency": round(avg, 2),
            "provider": self.provider,
            "model": self.model,
        }
