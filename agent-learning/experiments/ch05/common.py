"""ch05 实验公共件：模型、搜索、工具调用记录器、剧本模型。

环境沿用 Task1-4 的 research_deepagent 项目（WSL2，deepagents 0.7.8）。
密钥从该项目 .env 读取，不落仓库。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Sequence

from dotenv import load_dotenv

ENV_PATH = os.environ.get("COURSE_ENV", "/home/aholick/projects/research_deepagent/.env")
load_dotenv(ENV_PATH, override=True)


# ---------- 真实模型 / 搜索 ----------

def build_model(model: str | None = None, temperature: float = 0, timeout: int = 240):
    """构造 OpenAI 兼容聊天模型（DeepSeek 官方端点）。"""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=model or os.environ.get("AGENTSEEK_MODEL", "deepseek-v4.1-flash"),
        api_key=os.environ["OPENAI_API_KEY"],
        base_url=os.environ["OPENAI_API_BASE"],
        temperature=temperature,
        timeout=timeout,
        max_retries=2,
    )


def build_search(max_results: int = 3, retries: int = 3, timeout: int = 20):
    """Tavily 搜索工具：带重试与短超时，最终失败时返回错误对象而不是抛异常。

    子 Agent 拿到错误对象仍能继续干活（少一条资料），不会让整条流水线挂掉。
    """
    import time as _time

    from tavily import TavilyClient

    client = TavilyClient(api_key=os.environ["TAVILY_API_KEY"])

    def internet_search(query: str, max_results_n: int = max_results) -> dict:
        """搜索互联网获取最新信息。

        Args:
            query: 搜索关键词，用自然语言描述要查的内容。
            max_results_n: 返回结果条数，默认 3。
        """
        last = None
        for attempt in range(retries):
            try:
                res = client.search(query, max_results=max_results_n, timeout=timeout)
                items = [
                    {
                        "title": r.get("title", ""),
                        "url": r.get("url", ""),
                        "content": (r.get("content") or "")[:600],
                    }
                    for r in res.get("results", [])
                ]
                return {"query": query, "results": items, "attempt": attempt + 1}
            except Exception as e:  # noqa: BLE001
                last = e
                _time.sleep(1.5 * (attempt + 1))
        return {
            "query": query,
            "results": [],
            "error": f"搜索失败（已重试 {retries} 次）：{type(last).__name__}: {last}",
        }

    return internet_search


# ---------- 消息工具 ----------

def content_text(msg) -> str:
    """把消息内容归一化成纯文本（字符串 / content-block 列表两种形态）。"""
    c = getattr(msg, "content", "")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for b in c:
            if isinstance(b, dict):
                parts.append(b.get("text", "") or "")
            else:
                parts.append(str(b))
        return "".join(parts)
    return str(c)


def system_text(messages) -> str:
    """取消息列表里第一条 system 的纯文本。"""
    for m in messages:
        if getattr(m, "type", "") == "system":
            return content_text(m)
    return ""


def summarize_messages(messages):
    """主 Agent 消息序列的紧凑摘要（类型 / 字符数 / 工具名 / 开头）。"""
    out = []
    for m in messages:
        typ = getattr(m, "type", type(m).__name__)
        calls = [c.get("name") for c in (getattr(m, "tool_calls", None) or [])]
        item = {"type": typ, "chars": len(content_text(m)), "tool_calls": calls}
        if typ == "tool":
            item["name"] = getattr(m, "name", None)
            item["head"] = content_text(m)[:200]
        elif typ == "ai" and content_text(m):
            item["head"] = content_text(m)[:200]
        out.append(item)
    return out


def _file_text(v) -> str:
    if isinstance(v, dict):
        return v.get("content", "") or ""
    return getattr(v, "content", "") or str(v)


# ---------- 剧本模型 ----------

def call(name: str, call_id: str, **args):
    """构造一条「要求调用某工具」的 AIMessage。"""
    from langchain_core.messages import AIMessage

    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def say(text: str):
    """构造一条普通回复（不带工具调用）。"""
    from langchain_core.messages import AIMessage

    return AIMessage(content=text)


def make_capture_model(script: list | None = None):
    """返回一个按剧本逐条吐消息、并记录 bind_tools / system / 输入的假模型。

    它同时记录：
    - bind_log：每次 bind_tools 收到的工具名列表（判断「给了模型哪些工具」）
    - bound_tools：最后一次绑定的工具对象（读 description）
    - system_log：每次 _generate 收到的 system 文本（判断提示词继承）
    - input_log：每次 _generate 收到的消息类型序列（判断子 Agent 看到什么）
    """
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import BaseTool
    from pydantic import Field

    class CaptureModel(BaseChatModel):
        script: list = Field(default_factory=list)
        idx: int = 0
        bind_log: list = Field(default_factory=list)
        bound_tools: list = Field(default_factory=list)
        system_log: list = Field(default_factory=list)
        input_log: list = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "capture"

        def bind_tools(self, tools: Sequence[Any], **kwargs: Any):
            self.bind_log.append(
                [t.name if isinstance(t, BaseTool) else getattr(t, "name", str(t)) for t in tools]
            )
            self.bound_tools = list(tools)
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.system_log.append(system_text(messages))
            self.input_log.append(
                [
                    {
                        "type": getattr(m, "type", type(m).__name__),
                        "chars": len(content_text(m)),
                        "head": content_text(m)[:100],
                    }
                    for m in messages
                ]
            )
            msg = (
                self.script[self.idx]
                if self.idx < len(self.script)
                else AIMessage(content="[script exhausted]")
            )
            self.idx += 1
            return ChatResult(generations=[ChatGeneration(message=msg)])

    return CaptureModel(script=list(script or []))


# ---------- 调用记录 ----------

class ToolRecorder:
    """记录整棵调用树里的每次工具调用与每次模型调用。

    callback 挂在 invoke 的 config 上；LangGraph 会把父 config 传播给子
    Agent，所以子 Agent 内部的工具调用也会进同一个 recorder —— 这正是
    「子 Agent 干了活，但主上下文看不到」的对照组。
    """

    def __init__(self):
        from langchain_core.callbacks import BaseCallbackHandler

        outer = self
        self.t0 = time.time()
        self.tool_events: list[dict] = []
        self.llm_events: list[dict] = []

        class _Handler(BaseCallbackHandler):
            def on_tool_start(self, serialized, input_str, **kwargs):
                name = (serialized or {}).get("name") or kwargs.get("name") or "?"
                outer.tool_events.append(
                    {
                        "t": round(time.time() - outer.t0, 1),
                        "name": name,
                        "input": str(input_str)[:200],
                    }
                )

            def on_chat_model_start(self, serialized, messages, **kwargs):
                outer.llm_events.append({"t": round(time.time() - outer.t0, 1)})

        self.handler = _Handler()


def run_agent(agent, task: str, out_path: str, recursion_limit: int = 200, extra: dict | None = None):
    """跑一次任务，记录「整棵树的工具调用」与「主上下文里的消息」两组账。"""
    from langchain_core.messages import HumanMessage

    rec = ToolRecorder()
    t0 = time.time()
    result = agent.invoke(
        {"messages": [HumanMessage(content=task)]},
        config={"recursion_limit": recursion_limit, "callbacks": [rec.handler]},
    )
    elapsed = round(time.time() - t0, 1)

    msgs = result["messages"]
    files = result.get("files", {}) or {}
    tree_tools = [e["name"] for e in rec.tool_events]
    ctx_tool_msgs = [getattr(m, "name", None) for m in msgs if getattr(m, "type", "") == "tool"]
    ctx_tool_calls = [
        c.get("name") for m in msgs for c in (getattr(m, "tool_calls", None) or [])
    ]

    record = {
        "task": task,
        "elapsed_s": elapsed,
        "llm_calls_total": len(rec.llm_events),
        "tree_tool_calls": len(tree_tools),
        "tree_tool_sequence": tree_tools,
        "tree_tool_events": rec.tool_events,
        "context_tool_messages": ctx_tool_msgs,
        "context_tool_calls": ctx_tool_calls,
        "context_message_count": len(msgs),
        "messages": summarize_messages(msgs),
        "files": {k: len(_file_text(v)) for k, v in files.items()},
        "file_contents": {k: _file_text(v) for k, v in files.items()},
        "final_reply": content_text(msgs[-1]) if msgs else "",
    }
    if extra:
        record.update(extra)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    return record
