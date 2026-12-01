"""Task6 · Skills 渐进式披露演示（description 匹配 → 正文加载 → 按指令执行）。

不依赖 Agent Server，本地进程直接跑：
    python skills_demo/run_skills_demo.py

它做两轮对话，并记录每一次模型调用时「模型到底看到了什么」：
- 第 1 轮问一个与技能无关的问题（列目录）：系统提示词里只有门牌（name + description + path），
  模型不应读取 SKILL.md；
- 第 2 轮提出匹配 description 的请求（统计字数 + 生成简报）：模型应先 read_file 打开 SKILL.md，
  再按正文调用 text_stats、read_file、write_file。

结果写到 results/skills_result.json，终端打印人读版摘要。
"""

import asyncio
import json
import os
import re

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from deepagents import create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from langgraph.checkpoint.memory import MemorySaver

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE  # FilesystemBackend 的根目录 = skills_demo/
OUT_DIR = os.path.join(os.path.dirname(HERE), "results")
os.makedirs(OUT_DIR, exist_ok=True)

SKILL_BODY_MARKER = "执行步骤（严格按顺序）"
SKILL_NAME = "word-count-report"
REPORT_PATH = "/reports/word-count-report.md"


def text_of(message) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text") or "")
            else:
                parts.append(str(block))
        return "".join(parts)
    return "" if content is None else str(content)


class PromptSpy(BaseCallbackHandler):
    """记录每次模型调用收到的系统提示词特征，证明「门牌先到、正文后到」。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.skills_section: str | None = None

    def on_chat_model_start(self, serialized, messages, **kwargs):  # noqa: ANN001
        batch = messages[0]
        system_text = "\n".join(text_of(m) for m in batch if getattr(m, "type", "") == "system")
        all_text = "\n".join(text_of(m) for m in batch)
        if self.skills_section is None and "## Skills System" in system_text:
            start = system_text.index("## Skills System")
            end = system_text.find("**How to Use Skills", start)
            self.skills_section = system_text[start:end if end != -1 else start + 3000]
        self.calls.append(
            {
                "call_index": len(self.calls) + 1,
                "system_chars": len(system_text),
                "system_has_skill_metadata": (
                    "Available Skills" in system_text and SKILL_NAME in system_text
                ),
                "system_has_skill_body": SKILL_BODY_MARKER in system_text,
                "request_has_body_anywhere": SKILL_BODY_MARKER in all_text,
                "message_count": len(batch),
                "tool_call_names": [
                    call.get("name")
                    for m in batch
                    for call in (getattr(m, "tool_calls", None) or [])
                ],
            }
        )


@tool
def text_stats(path: str) -> str:
    """统计一个文本文件的行数、非空行数、词数、字符数。path 是虚拟路径，例如 /docs/sample.md。"""
    real = os.path.join(ROOT, path.lstrip("/"))
    if not os.path.exists(real):
        return f"Error: file not found: {path}"
    with open(real, encoding="utf-8") as fh:
        text = fh.read()
    lines = text.splitlines()
    return json.dumps(
        {
            "path": path,
            "lines": len(lines),
            "non_empty_lines": sum(1 for line in lines if line.strip()),
            "words": len(text.split()),
            "chars": len(text),
        },
        ensure_ascii=False,
    )


def ground_truth(path: str) -> dict:
    """独立复算（不复用 text_stats 的实现），用于核对简报里的数字。"""
    with open(os.path.join(ROOT, path.lstrip("/")), encoding="utf-8") as fh:
        text = fh.read()
    lines = text.split("\n")
    if text.endswith("\n"):
        lines = lines[:-1]
    words = len([w for w in re.split(r"\s+", text) if w])
    return {
        "lines": len(lines),
        "non_empty_lines": len([line for line in lines if line.strip()]),
        "words": words,
        "chars": len(text),
    }


def collect_turn(messages: list, start: int) -> dict:
    tool_calls, tool_results, ai_texts = [], [], []
    for message in messages[start:]:
        role = getattr(message, "type", "")
        if role == "ai":
            for call in getattr(message, "tool_calls", None) or []:
                tool_calls.append({"name": call.get("name"), "args": call.get("args")})
            if text_of(message).strip():
                ai_texts.append(text_of(message))
        elif role == "tool":
            tool_results.append(
                {"name": getattr(message, "name", ""), "content": text_of(message)[:800]}
            )
    return {"tool_calls": tool_calls, "tool_results": tool_results, "ai_texts": ai_texts}


async def main() -> None:
    model = ChatOpenAI(
        model=os.environ.get("MODEL_NAME", "deepseek-v4.1-flash"),
        api_key=os.environ.get("OPENAI_API_KEY", "sk-hub"),
        base_url=os.environ.get("OPENAI_API_BASE", "http://127.0.0.1:18788/v1"),
        temperature=0,
    )
    backend = FilesystemBackend(root_dir=ROOT, virtual_mode=True)
    agent = create_deep_agent(
        model=model,
        backend=backend,
        skills=["/skills/"],
        tools=[text_stats],
        checkpointer=MemorySaver(),
        system_prompt=(
            "你是一个演示 Skills 渐进式披露的助手。"
            "如果系统提示词的 Available Skills 里有与用户请求匹配的技能，"
            "必须先 read_file 读取它的 SKILL.md，再严格按正文步骤执行。"
            "回答用中文。"
        ),
    )

    spy = PromptSpy()
    config = {"configurable": {"thread_id": "skills-demo"}, "callbacks": [spy]}
    log = {
        "model": model.model_name,
        "skill": {"name": SKILL_NAME, "path": f"/skills/{SKILL_NAME}/SKILL.md"},
        "turns": [],
        "prompt_spy": [],
        "report": {},
        "assertions": {},
    }

    # ---------- 第 1 轮：不匹配 ----------
    print("=== 第 1 轮：与技能无关的请求 ===")
    user1 = "先看看 /docs 目录下有哪些文件。"
    print(f"USER: {user1}")
    result1 = await agent.ainvoke({"messages": [{"role": "user", "content": user1}]}, config=config)
    turn1 = collect_turn(result1["messages"], 0)
    turn1["user"] = user1
    log["turns"].append(turn1)
    print(f"  tool calls: {[c['name'] for c in turn1['tool_calls']]}")

    # ---------- 第 2 轮：匹配 ----------
    print("\n=== 第 2 轮：命中 description 的请求 ===")
    user2 = "帮我统计 /docs/sample.md 的字数，并生成一份简报。"
    print(f"USER: {user2}")
    start = len(result1["messages"])
    result2 = await agent.ainvoke({"messages": [{"role": "user", "content": user2}]}, config=config)
    turn2 = collect_turn(result2["messages"], start)
    turn2["user"] = user2
    log["turns"].append(turn2)
    print(f"  tool calls: {[c['name'] for c in turn2['tool_calls']]}")
    for call in turn2["tool_calls"]:
        print(f"    -> {call['name']}({json.dumps(call['args'], ensure_ascii=False)[:200]})")

    # ---------- 证据整理 ----------
    log["prompt_spy"] = spy.calls
    log["system_prompt_skills_section"] = spy.skills_section

    report_real = os.path.join(ROOT, REPORT_PATH.lstrip("/"))
    report_text = ""
    if os.path.exists(report_real):
        with open(report_real, encoding="utf-8") as fh:
            report_text = fh.read()
    truth = ground_truth("/docs/sample.md")
    log["report"] = {
        "path": REPORT_PATH,
        "exists": os.path.exists(report_real),
        "content": report_text,
        "ground_truth": truth,
        "numbers_in_report": {
            key: (str(value) in report_text) for key, value in truth.items()
        },
    }

    first_turn_has_read_skill = any(
        call["name"] == "read_file" and SKILL_NAME in json.dumps(call["args"], ensure_ascii=False)
        for call in log["turns"][0]["tool_calls"]
    )
    second_turn_has_read_skill = any(
        call["name"] == "read_file" and SKILL_NAME in json.dumps(call["args"], ensure_ascii=False)
        for call in log["turns"][1]["tool_calls"]
    )
    log["assertions"] = {
        "turn1_skill_metadata_in_system_prompt": any(
            c["system_has_skill_metadata"] for c in spy.calls
        ),
        "turn1_did_not_read_skill_body": not first_turn_has_read_skill,
        "turn1_body_never_in_context": all(
            not c["request_has_body_anywhere"] for c in spy.calls[:1]
        ),
        "turn2_read_skill_body": second_turn_has_read_skill,
        "turn2_used_text_stats": any(
            call["name"] == "text_stats" for call in log["turns"][1]["tool_calls"]
        ),
        "turn2_wrote_report": os.path.exists(report_real),
        "report_numbers_match_independent_count": all(log["report"]["numbers_in_report"].values()),
    }

    out_path = os.path.join(OUT_DIR, "skills_result.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(log, fh, ensure_ascii=False, indent=2)
    print(f"\nwritten: {out_path}")

    print("\n=== 断言 ===")
    for key, value in log["assertions"].items():
        print(f"  {'PASS' if value else 'FAIL'}  {key}")
    print("\n=== 简报 ===")
    print(report_text[:800])


if __name__ == "__main__":
    asyncio.run(main())
