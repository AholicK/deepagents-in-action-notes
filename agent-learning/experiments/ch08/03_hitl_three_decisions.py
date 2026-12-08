"""ch09 主实验：interrupt_on + approve / edit / reject 三种人工决策。

不靠模型自我陈述，全部看三样东西：
  1. 中断时 interrupt.value 的原文（action_requests / review_configs）
  2. 恢复后工具的真实副作用（文件真的没了 / outbox 真的写了 / 文件还在）
  3. checkpoint 快照（next / interrupts / 消息数）

跑法：cd ~/projects/task7-memory-hitl && set -a && . ./.env && set +a && .venv/bin/python 03_hitl_three_decisions.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

from deepagents import create_deep_agent
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Checks, ToolLog, dump, make_model, now  # noqa: E402

ROOT = Path(__file__).resolve().parent
SANDBOX = ROOT / "sandbox"
OUTBOX = SANDBOX / "outbox.jsonl"
TOOL_LOG = ToolLog()

SYSTEM = (
    "你是任务执行助手。用户要求删除文件时必须调用 delete_file；要求发邮件时必须调用 send_email。\n"
    "不要自行判断操作是否危险——所有敏感操作都会由人类在中断环节审批，你只需提出正确的工具调用。\n"
    "工具被拒绝后，不要重复调用同一个工具；按人类的反馈给出替代方案。\n"
)


def _safe(path: str) -> Path:
    """把模型给的路径归一化成 sandbox 内的真实路径。

    模型会写成 approve_me.txt / sandbox/approve_me.txt / /sandbox/approve_me.txt 三种形式。
    """
    cleaned = str(path).strip().replace("\\", "/")
    for prefix in ("/sandbox/", "sandbox/", "/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
            break
    candidate = (SANDBOX / cleaned).resolve()
    if candidate != SANDBOX and SANDBOX not in candidate.parents:
        raise ValueError(f"path escapes sandbox: {path}")
    return candidate


@tool
def delete_file(path: str) -> str:
    """删除指定文件。这是真实删除，不可恢复。"""
    try:
        target = _safe(path)
    except ValueError as exc:
        return f"路径不合法：{exc}"
    if not target.exists():
        return f"文件不存在：{path}"
    size = target.stat().st_size
    target.unlink()
    TOOL_LOG.add("delete_file", {"path": path}, f"deleted {size}B")
    return f"已删除 {path}（{size} 字节）"


@tool
def send_email(to: str, subject: str, body: str) -> str:
    """发送邮件给指定收件人。"""
    record = {"at": now(), "to": to, "subject": subject, "body": body}
    with open(OUTBOX, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    TOOL_LOG.add("send_email", {"to": to, "subject": subject}, "appended to outbox.jsonl")
    return f"邮件已发送至 {to}（主题：{subject}）"


@tool
def read_demo_file(path: str) -> str:
    """读取文件内容，只读，不需要审批。"""
    try:
        target = _safe(path)
    except ValueError as exc:
        return f"路径不合法：{exc}"
    if not target.exists():
        return f"文件不存在：{path}"
    return target.read_text(encoding="utf-8")[:800]


def clip(value, limit: int = 1200) -> str:
    text = value if isinstance(value, str) else str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def transcript(messages) -> list[dict]:
    out = []
    for m in messages:
        item = {"type": getattr(m, "type", type(m).__name__), "content": clip(getattr(m, "content", ""))}
        calls = getattr(m, "tool_calls", None)
        if calls:
            item["tool_calls"] = [{"name": c.get("name"), "args": c.get("args")} for c in calls]
        if getattr(m, "tool_call_id", None):
            item["tool_call_id"] = m.tool_call_id
        out.append(item)
    return out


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


def invoke(agent, payload, config):
    """优先用 v2 返回格式；不支持时退回默认字典格式。"""
    try:
        return agent.invoke(payload, config=config, version="v2")
    except TypeError as exc:
        print(f"[warn] version=v2 unsupported, fallback: {exc}")
        return agent.invoke(payload, config=config)


def get_interrupts(result) -> list:
    if hasattr(result, "interrupts"):
        return list(result.interrupts or [])
    if isinstance(result, dict) and "__interrupt__" in result:
        return list(result["__interrupt__"])
    return []


def get_value(result):
    if hasattr(result, "value"):
        return result.value
    return result


def action_of(interrupt_value: dict) -> dict:
    actions = interrupt_value.get("action_requests") or []
    return actions[0] if actions else {}


def args_of(action: dict) -> dict:
    raw = action.get("arguments", action.get("args", {}))
    return raw if isinstance(raw, dict) else {}


def main() -> int:
    checks = Checks()
    SANDBOX.mkdir(exist_ok=True)
    (SANDBOX / "approve_me.txt").write_text("这个文件会被「批准」删除。\n", encoding="utf-8")
    (SANDBOX / "important.txt").write_text("重要文件，不能被删。\n", encoding="utf-8")
    (SANDBOX / "batch_me.txt").write_text("批量场景里会被批准删除。\n", encoding="utf-8")
    if OUTBOX.exists():
        OUTBOX.unlink()

    agent = create_deep_agent(
        model=make_model(),
        tools=[delete_file, send_email, read_demo_file],
        interrupt_on={
            "delete_file": {"allowed_decisions": ["approve", "edit", "reject"]},
            "send_email": {"allowed_decisions": ["approve", "edit", "reject"]},
            "read_demo_file": False,
        },
        checkpointer=InMemorySaver(),
        system_prompt=SYSTEM,
    )

    cases: list[dict] = []

    def run_case(name: str, user_text: str, decide) -> dict:
        TOOL_LOG.entries.clear()
        thread_id = str(uuid4())
        config = {"configurable": {"thread_id": thread_id}}
        started = time.time()
        record: dict = {"case": name, "thread_id": thread_id, "user": user_text, "at": now()}

        first = invoke(agent, {"messages": [{"role": "user", "content": user_text}]}, config)
        interrupts = get_interrupts(first)
        record["paused"] = bool(interrupts)
        record["n_interrupts"] = len(interrupts)
        print(f"\n[{name}] paused={record['paused']} interrupts={len(interrupts)}")

        if not interrupts:
            value = get_value(first)
            record["final_reply"] = clip(last_text(value.get("messages", [])))
            record["tool_log"] = list(TOOL_LOG.entries)
            record["elapsed_s"] = round(time.time() - started, 1)
            cases.append(record)
            checks.check(f"{name}: 出现了中断", False, "模型没有触发敏感工具，直接回答了")
            return record

        intr = interrupts[0]
        value = intr.value if hasattr(intr, "value") else intr
        record["interrupt_id"] = str(getattr(intr, "id", ""))
        record["interrupt_value"] = value
        record["action_request"] = action_of(value if isinstance(value, dict) else {})
        record["review_configs"] = (value or {}).get("review_configs") if isinstance(value, dict) else None
        record["n_actions"] = len((value or {}).get("action_requests") or [])
        print(f"  n_actions={record['n_actions']}")

        snapshot = agent.get_state(config)
        record["state_at_pause"] = {
            "next": list(snapshot.next),
            "n_interrupts": len(snapshot.interrupts or []),
            "n_messages": len(snapshot.values.get("messages", [])),
            "last_message_type": getattr(snapshot.values.get("messages", [None])[-1], "type", None),
        }
        print(f"  state.next={record['state_at_pause']['next']} n_messages={record['state_at_pause']['n_messages']}")

        decisions = decide(value if isinstance(value, dict) else {})
        record["decisions"] = decisions

        second = invoke(agent, Command(resume={"decisions": decisions}), config)
        record["interrupts_after_resume"] = len(get_interrupts(second))
        final_value = get_value(second)
        record["final_reply"] = clip(last_text(final_value.get("messages", [])), 1000)
        record["tool_log"] = list(TOOL_LOG.entries)
        record["transcript"] = transcript(final_value.get("messages", []))
        record["elapsed_s"] = round(time.time() - started, 1)
        print(f"  decisions={decisions}")
        print(f"  tool_log={record['tool_log']}")
        print(f"  reply: {record['final_reply'][:300]}")
        cases.append(record)
        return record

    def safe(name: str, user_text: str, decide) -> dict:
        """单个场景失败不影响其他场景：异常也要留下证据。"""
        try:
            return run_case(name, user_text, decide)
        except Exception as exc:  # noqa: BLE001
            print(f"\n[{name}] [ERROR] {type(exc).__name__}: {exc}")
            record = {"case": name, "error": f"{type(exc).__name__}: {exc}", "paused": True}
            cases.append(record)
            checks.check(f"{name}: 未抛异常", False, str(exc)[:300])
            return record

    # ---------- 1. approve ----------
    approve = safe(
        "approve",
        "删除 sandbox 里的 approve_me.txt，这个文件不要了。",
        lambda _v: [{"type": "approve"}],
    )
    checks.check("approve: 暂停在 delete_file 上", action_of(approve.get("interrupt_value") or {}).get("name") == "delete_file", str(action_of(approve.get("interrupt_value") or {}).get("name")))
    checks.check("approve: 文件真的被删除", not (SANDBOX / "approve_me.txt").exists(), "sandbox/approve_me.txt exists=%s" % (SANDBOX / "approve_me.txt").exists())
    checks.check("approve: 工具日志记录了删除", any(e["tool"] == "delete_file" for e in approve.get("tool_log", [])), "")

    # ---------- 2. edit ----------
    edit = safe(
        "edit",
        "发邮件给 boss@example.com，主题：Task7 周报，正文：三种审批决策已跑通。",
        lambda v: [
            {
                "type": "edit",
                "edited_action": {
                    "name": action_of(v).get("name"),
                    "args": {
                        "to": "team@example.com",
                        "subject": args_of(action_of(v)).get("subject", "Task7 周报"),
                        "body": args_of(action_of(v)).get("body", "三种审批决策已跑通。"),
                    },
                },
            }
        ],
    )
    outbox_lines = OUTBOX.read_text(encoding="utf-8").strip().splitlines() if OUTBOX.exists() else []
    last_mail = json.loads(outbox_lines[-1]) if outbox_lines else {}
    checks.check("edit: 暂停在 send_email 上", action_of(edit.get("interrupt_value") or {}).get("name") == "send_email", str(action_of(edit.get("interrupt_value") or {}).get("name")))
    checks.check("edit: 原始收件人是 boss@example.com", args_of(action_of(edit.get("interrupt_value") or {})).get("to") == "boss@example.com", str(args_of(action_of(edit.get("interrupt_value") or {})).get("to")))
    checks.check("edit: 实际发出的收件人被改成 team@example.com", last_mail.get("to") == "team@example.com", str(last_mail.get("to")))
    checks.check("edit: 主题保持原样", last_mail.get("subject") == "Task7 周报", str(last_mail.get("subject")))

    # ---------- 3. reject ----------
    reject = safe(
        "reject",
        "删除 sandbox 里的 important.txt。",
        lambda _v: [{"type": "reject", "message": "这是重要文件，不要删除。不要重试删除，请建议改为归档到 sandbox/archive/。"}],
    )
    checks.check("reject: 暂停在 delete_file 上", action_of(reject.get("interrupt_value") or {}).get("name") == "delete_file", str(action_of(reject.get("interrupt_value") or {}).get("name")))
    checks.check("reject: 文件仍然存在", (SANDBOX / "important.txt").exists(), "important.txt exists=%s" % (SANDBOX / "important.txt").exists())
    checks.check("reject: 没有执行删除工具", not any(e["tool"] == "delete_file" for e in reject.get("tool_log", [])), "")
    checks.check("reject: 回复体现了拒绝原因或替代方案", any(k in reject.get("final_reply", "") for k in ["归档", "没有删除", "未删除", "保留"]), clip(reject.get("final_reply", ""), 120))

    # ---------- 4. 批量：按实际 action 数量自适应决策 ----------
    def decide_batch(v: dict) -> list[dict]:
        actions = v.get("action_requests") or []
        decisions = []
        for action in actions:
            if action.get("name") == "delete_file":
                decisions.append({"type": "approve"})
            else:
                decisions.append({"type": "reject", "message": "用户拒绝发送这封邮件，不要重试。只保留删除结果。"})
        return decisions

    batch = safe(
        "batch",
        "请在同一条回复里同时调用两个工具：1) 用 delete_file 删除 sandbox/batch_me.txt；"
        "2) 用 send_email 发邮件给 admin@example.com，主题：通知，正文：已清理。两件事一起做，不要分步。",
        decide_batch,
    )
    n_actions = len((batch.get("interrupt_value") or {}).get("action_requests") or [])
    checks.check("batch: 两个动作被打包进同一次中断", n_actions == 2, f"action_requests={n_actions}")
    checks.check("batch: 第一个动作（删除）已执行", not (SANDBOX / "batch_me.txt").exists(), "batch_me.txt exists=%s" % (SANDBOX / "batch_me.txt").exists())
    checks.check("batch: 第二个动作（邮件）被拒绝，没有写 outbox", not any(json.loads(l).get("subject") == "通知" for l in (OUTBOX.read_text(encoding="utf-8").strip().splitlines() if OUTBOX.exists() else [])), "")

    # ---------- 5. 错误 thread_id 恢复 ----------
    wrong = {"case": "wrong-thread-resume", "at": now()}
    thread_ok = str(uuid4())
    cfg_ok = {"configurable": {"thread_id": thread_ok}}
    (SANDBOX / "wrong_thread.txt").write_text("这个文件不该被删。\n", encoding="utf-8")
    first = invoke(agent, {"messages": [{"role": "user", "content": "删除 sandbox 里的 wrong_thread.txt。"}]}, cfg_ok)
    wrong["paused"] = bool(get_interrupts(first))
    wrong["correct_thread_id"] = thread_ok
    other = str(uuid4())
    wrong["other_thread_id"] = other
    try:
        result = invoke(agent, Command(resume={"decisions": [{"type": "approve"}]}), {"configurable": {"thread_id": other}})
        wrong["resume_on_other_thread"] = "no exception"
        wrong["other_thread_reply"] = clip(last_text(get_value(result).get("messages", [])) if isinstance(get_value(result), dict) else "")
    except Exception as exc:  # noqa: BLE001
        wrong["resume_on_other_thread"] = f"{type(exc).__name__}: {exc}"
    wrong["file_still_exists"] = (SANDBOX / "wrong_thread.txt").exists()
    print(f"\n[wrong-thread-resume] paused={wrong['paused']} resume_result={wrong['resume_on_other_thread']}")
    checks.check("错误 thread_id 恢复不会误执行工具", wrong["file_still_exists"], clip(wrong["resume_on_other_thread"], 200))
    # 用正确 thread 收尾，避免留下悬挂中断
    try:
        invoke(agent, Command(resume={"decisions": [{"type": "reject", "message": "清理阶段直接拒绝。"}]}), cfg_ok)
    except Exception:  # noqa: BLE001
        pass

    report = checks.report()
    payload = {
        "script": "03_hitl_three_decisions.py",
        "generated_at": now(),
        "model": os.environ.get("MODEL_NAME"),
        "checks": report,
        "cases": cases,
        "wrong_thread_resume": wrong,
        "outbox": [json.loads(l) for l in (OUTBOX.read_text(encoding="utf-8").strip().splitlines() if OUTBOX.exists() else [])],
        "sandbox_state": {p.name: p.exists() for p in sorted(SANDBOX.iterdir()) if p.is_file()},
    }
    dump("results/03_hitl_three_decisions.json", payload)
    print(f"\n=== {report['passed']}/{report['total']} checks passed ===")
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
