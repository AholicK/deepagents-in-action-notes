"""Task7 公共件：模型工厂、模型请求记录器、结果落盘。

为什么要有记录器：课程反复强调「不要只看模型回复」。
记忆有没有进系统提示词、工具到底执行没执行，
唯一可信的证据是「发给模型的消息」和「工具返回原文」。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI

MODEL_NAME = os.environ.get("MODEL_NAME", "deepseek-v4.1-flash")
BASE_URL = os.environ["OPENAI_API_BASE"]
API_KEY = os.environ["OPENAI_API_KEY"]


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def make_model(**kwargs: Any) -> ChatOpenAI:
    return ChatOpenAI(model=MODEL_NAME, api_key=API_KEY, base_url=BASE_URL, **kwargs)


def _text_of(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


class RequestRecorder(BaseCallbackHandler):
    """把每次模型调用收到的 messages 存下来（截断到 4000 字符防爆）。"""

    def __init__(self, limit: int = 1200, system_limit: int = 20000) -> None:
        self.calls: list[dict[str, Any]] = []
        self.limit = limit
        self.system_limit = system_limit

    def on_chat_model_start(self, serialized, messages, **kwargs):  # type: ignore[override]
        for conversation in messages:
            items = []
            for m in conversation:
                text = _text_of(m)
                mtype = getattr(m, "type", type(m).__name__)
                cap = self.system_limit if mtype in ("system", "SystemMessage") else self.limit
                items.append(
                    {
                        "type": mtype,
                        "chars": len(text),
                        "content": text[:cap],
                        "truncated": len(text) > cap,
                    }
                )
            self.calls.append({"at": now(), "messages": items})

    def on_llm_start(self, serialized, prompts, **kwargs):  # type: ignore[override]
        for prompt in prompts:
            self.calls.append(
                {"at": now(), "messages": [{"type": "prompt", "chars": len(prompt), "content": prompt[: self.limit]}]}
            )

    # --- 便捷查询 ---
    def systems(self) -> list[str]:
        out = []
        for call in self.calls:
            for m in call["messages"]:
                if m["type"] in ("system", "SystemMessage"):
                    out.append(m["content"])
        return out

    def contains_in_system(self, needle: str) -> bool:
        return any(needle in s for s in self.systems())

    def summary(self) -> list[dict[str, Any]]:
        return [
            {
                "at": c["at"],
                "roles": [m["type"] for m in c["messages"]],
                "chars": [m["chars"] for m in c["messages"]],
            }
            for c in self.calls
        ]


class ToolLog:
    """记录自定义工具的真实执行（不是模型转述）。"""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def add(self, tool: str, args: dict[str, Any], result: str) -> None:
        self.entries.append({"at": now(), "tool": tool, "args": args, "result": result})


def dump(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, default=str)
    print(f"[saved] {path}")


class Checks:
    """软断言：失败不抛异常，最后统一汇总，保证一次运行拿到全部证据。"""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.items.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    def report(self) -> dict[str, Any]:
        passed = sum(1 for i in self.items if i["ok"])
        return {"passed": passed, "total": len(self.items), "all_ok": passed == len(self.items), "items": self.items}
