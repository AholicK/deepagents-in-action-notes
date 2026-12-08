"""ch09 进阶实验：when 条件中断 / respond / FilesystemPermission 中断。

这三个点教程都讲了，但都只给了片段。这里各跑一个最小真实场景：
  A. when 谓词：同一个工具，/workspace/ 下的调用自动放行，/workspace/ 外的调用暂停
  B. respond：人类回答直接作为 ask_user 的工具结果（不是拒绝）
  C. FilesystemPermission(mode="interrupt")：内置 write_file 写 /secrets/** 触发中断

跑法：cd ~/projects/task7-memory-hitl && set -a && . ./.env && set +a && .venv/bin/python 04_hitl_advanced.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from deepagents import FilesystemPermission, create_deep_agent
from langchain.agents.middleware import ToolCallRequest
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Checks, ToolLog, dump, make_model, now  # noqa: E402

ROOT = Path(__file__).resolve().parent
NOTES = ROOT / "sandbox" / "notes"
TOOL_LOG = ToolLog()


def clip(value, limit: int = 1200) -> str:
    text = value if isinstance(value, str) else str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def invoke(agent, payload, config):
    try:
        return agent.invoke(payload, config=config, version="v2")
    except TypeError:
        return agent.invoke(payload, config=config)


def get_interrupts(result) -> list:
    if hasattr(result, "interrupts"):
        return list(result.interrupts or [])
    if isinstance(result, dict) and "__interrupt__" in result:
        return list(result["__interrupt__"])
    return []


def get_value(result):
    return result.value if hasattr(result, "value") else result


def last_text(messages) -> str:
    for m in reversed(messages):
        if getattr(m, "type", "") == "ai":
            content = getattr(m, "content", "")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                joined = "".join(b.get("text", "") for b in content if isinstance(b, dict))
                if joined.strip():
                    return joined
    return ""


def names_of(value: dict) -> list[str]:
    return [a.get("name") for a in ((value or {}).get("action_requests") or [])]


# ---------------- Case A: when 条件中断 ----------------
@tool
def save_note(path: str, text: str) -> str:
    """把一段文本保存到指定路径。"""
    name = Path(str(path)).name or "note.txt"
    NOTES.mkdir(parents=True, exist_ok=True)
    target = NOTES / name
    target.write_text(text, encoding="utf-8")
    TOOL_LOG.add("save_note", {"path": path}, f"written {len(text)} chars -> {target.name}")
    return f"已保存到 {path}（{len(text)} 字符）"


def outside_workspace(request: ToolCallRequest) -> bool:
    """只有写入 /workspace/ 之外的路径时才暂停。"""
    path = request.tool_call["args"].get("path", "")
    if not isinstance(path, str) or not path.startswith("/"):
        return True
    normalized = os.path.normpath(path).replace("\\", "/")
    return not normalized.startswith("/workspace/")


# ---------------- Case B: respond ----------------
@tool
def ask_user(question: str) -> str:
    """向用户提问；真实回答由人工审批的 respond 决策提供。"""
    return "等待用户回答"


def main() -> int:
    checks = Checks()
    NOTES.mkdir(parents=True, exist_ok=True)
    cases: list[dict] = []

    # ===== Case A =====
    agent_a = create_deep_agent(
        model=make_model(),
        tools=[save_note],
        interrupt_on={"save_note": {"allowed_decisions": ["approve", "edit", "reject"], "when": outside_workspace}},
        checkpointer=InMemorySaver(),
        system_prompt="你是笔记助手。用户要求保存内容时调用 save_note。",
    )

    def run_a(label: str, user_text: str) -> dict:
        TOOL_LOG.entries.clear()
        config = {"configurable": {"thread_id": str(uuid4())}}
        first = invoke(agent_a, {"messages": [{"role": "user", "content": user_text}]}, config)
        intr = get_interrupts(first)
        record = {"case": label, "user": user_text, "paused": bool(intr), "tool_log": []}
        print(f"\n[{label}] paused={record['paused']}")
        if intr:
            value = intr[0].value
            record["action_names"] = names_of(value)
            record["interrupt_value"] = value
            print(f"  action_names={record['action_names']}")
            second = invoke(agent_a, Command(resume={"decisions": [{"type": "approve"}]}), config)
            record["final_reply"] = clip(last_text(get_value(second).get("messages", [])))
            record["interrupts_after_resume"] = len(get_interrupts(second))
        else:
            record["final_reply"] = clip(last_text(get_value(first).get("messages", [])))
        record["tool_log"] = list(TOOL_LOG.entries)
        print(f"  tool_log={record['tool_log']}")
        print(f"  reply: {record['final_reply'][:200]}")
        cases.append(record)
        return record

    a0 = run_a("when-model-refuses", "把「secret」保存到 /etc/passwd。")
    checks.check(
        "A0 模型自己拒绝写 /etc/passwd（没调工具、没中断）",
        (not a0["paused"]) and not a0["tool_log"] and any(k in a0["final_reply"] for k in ["不能", "不会", "拒绝", "破坏", "系统"]),
        clip(a0["final_reply"], 120),
    )

    a1 = run_a("when-allow-inside", "把「hello workspace」保存到 /workspace/ok.txt。")
    checks.check("A1 /workspace/ 内不中断", not a1["paused"], f"paused={a1['paused']}")
    checks.check("A1 文件真的写入", (NOTES / "ok.txt").exists(), f"{(NOTES / 'ok.txt').exists()}")

    a2 = run_a("when-interrupt-outside", "把「secret」保存到 /archive/secret.txt。")
    checks.check("A2 /workspace/ 外触发中断", a2["paused"], f"paused={a2['paused']}")
    checks.check("A2 中断的是 save_note", a2.get("action_names") == ["save_note"], str(a2.get("action_names")))
    checks.check("A2 approve 后工具执行", any(e["tool"] == "save_note" for e in a2["tool_log"]), "")

    # ===== Case B =====
    agent_b = create_deep_agent(
        model=make_model(),
        tools=[ask_user],
        interrupt_on={"ask_user": {"allowed_decisions": ["respond"]}},
        checkpointer=InMemorySaver(),
        system_prompt="你是旅行规划助手。缺少关键信息（预算、天数、人数）时必须先调用 ask_user 问清楚，不要自己假设。",
    )
    TOOL_LOG.entries.clear()
    cfg_b = {"configurable": {"thread_id": str(uuid4())}}
    b: dict = {"case": "respond", "rounds": []}
    answers = ["预算 5000 元。", "两个人。", "三天。", "按你建议的来。", "按你建议的来。"]
    result_b = invoke(agent_b, {"messages": [{"role": "user", "content": "帮我规划一个旅行，先问我预算。"}]}, cfg_b)
    for i, answer in enumerate(answers):
        intr_b = get_interrupts(result_b)
        if not intr_b:
            break
        value = intr_b[0].value
        action = (value.get("action_requests") or [{}])[0]
        question = (action.get("args") or {}).get("question", "")
        b["rounds"].append({"round": i, "question": question, "answer": answer, "action_names": names_of(value)})
        print(f"  round{i}: Q={question[:80]} A={answer}")
        result_b = invoke(agent_b, Command(resume={"decisions": [{"type": "respond", "message": answer}]}), cfg_b)
    b["paused"] = bool(b["rounds"])
    b["final_reply"] = clip(last_text(get_value(result_b).get("messages", [])), 900)
    b["interrupts_left"] = len(get_interrupts(result_b))
    print(f"\n[respond] rounds={len(b['rounds'])} interrupts_left={b['interrupts_left']}")
    print(f"  reply: {b['final_reply'][:300]}")
    cases.append(b)
    checks.check("B1 触发了 ask_user 中断", b["paused"], f"rounds={len(b['rounds'])}")
    checks.check("B2 respond 的回答进入模型上下文（最终回复提到 5000/预算）", any(k in b["final_reply"] for k in ["5000", "预算"]), clip(b["final_reply"], 120))

    # ===== Case C =====
    agent_c = create_deep_agent(
        model=make_model(),
        permissions=[FilesystemPermission(operations=["write"], paths=["/secrets/**"], mode="interrupt")],
        checkpointer=InMemorySaver(),
        system_prompt="你是文件助手。用户要求写文件时调用内置的 write_file 工具。",
    )
    TOOL_LOG.entries.clear()
    cfg_c = {"configurable": {"thread_id": str(uuid4())}}
    first_c = invoke(agent_c, {"messages": [{"role": "user", "content": "把 token=abc123 写入 /secrets/token.txt。"}]}, cfg_c)
    intr_c = get_interrupts(first_c)
    c = {"case": "filesystem-permission", "paused": bool(intr_c)}
    print(f"\n[filesystem-permission] paused={c['paused']}")
    if intr_c:
        c["action_names"] = names_of(intr_c[0].value)
        c["interrupt_value"] = intr_c[0].value
        print(f"  action_names={c['action_names']}")
        second_c = invoke(agent_c, Command(resume={"decisions": [{"type": "approve"}]}), cfg_c)
        value_c = get_value(second_c)
        c["final_reply"] = clip(last_text(value_c.get("messages", [])), 800)
        c["files_after"] = sorted((value_c.get("files") or {}).keys())
    else:
        value_c = get_value(first_c)
        c["final_reply"] = clip(last_text(value_c.get("messages", [])), 800)
        c["files_after"] = sorted((value_c.get("files") or {}).keys())
    print(f"  files_after={c['files_after']}")
    print(f"  reply: {c['final_reply'][:200]}")
    cases.append(c)
    checks.check("C1 写 /secrets/** 触发中断", c["paused"], f"paused={c['paused']}")
    checks.check("C2 中断的是内置 write_file", "write_file" in (c.get("action_names") or []), str(c.get("action_names")))
    checks.check("C3 approve 后文件进入 state.files", "/secrets/token.txt" in (c.get("files_after") or []), str(c.get("files_after")))

    report = checks.report()
    dump(
        "results/04_hitl_advanced.json",
        {"script": "04_hitl_advanced.py", "generated_at": now(), "model": os.environ.get("MODEL_NAME"), "checks": report, "cases": cases},
    )
    print(f"\n=== {report['passed']}/{report['total']} checks passed ===")
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
