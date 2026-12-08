"""ch08 主实验：跨两轮对话验证长期记忆。

验证四件事，全部看「Store 原文」和「发给模型的消息」，不看模型自我陈述：
  A. 写入：第 1 轮说「记住偏好」后，Store 里 /preferences.md 真有偏好原文
  B. 加载：第 2 轮换全新 thread_id，系统提示词里出现偏好原文
  C. 隔离：另一个 user_id 的系统提示词里没有 user-123 的偏好
  D. 对照：StateBackend 的 /notes.txt 在新 thread 里读不到（短期记忆的边界）

跑法：cd ~/projects/task7-memory-hitl && set -a && . ./.env && set +a && .venv/bin/python 01_memory_two_threads.py
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from uuid import uuid4

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from deepagents.backends.utils import create_file_data
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Checks, RequestRecorder, dump, make_model, now  # noqa: E402

MEM_PATH = "/memories/preferences.md"
NS_A = ("user-123", "memories")
NS_B = ("user-456", "memories")

PREF_TEXT = "记住我的偏好：代码注释用中文，变量名用英文；测试框架用 pytest，不用 unittest。"
PREF_KEYS = ["代码注释用中文", "变量名用英文", "pytest"]

SYSTEM = (
    "你是一个会长期记忆用户偏好的编码助手。\n"
    f"用户的偏好保存在 {MEM_PATH}（这是一个持久化文件，跨对话可见）。\n"
    "硬性规则：\n"
    "1) 当用户明确要求「记住」某条偏好时，必须先 read_file 读取该文件，"
    "再用 edit_file 把新偏好写进去，保留已有内容，禁止新建其他偏好文件。\n"
    "2) 只有工具调用返回成功之后，才能告诉用户「已记住」。\n"
    "3) 回答任何编码问题前，先遵守文件里记录的偏好。\n"
)


@dataclass
class UserContext:
    user_id: str = "local-user"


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


def main() -> int:
    checks = Checks()
    store = InMemoryStore()
    store.put(NS_A, "/preferences.md", create_file_data("# 用户偏好\n暂无记录。\n"))
    store.put(NS_B, "/preferences.md", create_file_data("# 用户偏好\n暂无记录。\n"))

    recorder = RequestRecorder()
    agent = create_deep_agent(
        model=make_model(callbacks=[recorder]),
        context_schema=UserContext,
        store=store,
        checkpointer=InMemorySaver(),
        backend=CompositeBackend(
            default=StateBackend(),
            routes={"/memories/": StoreBackend(namespace=lambda rt: (rt.context.user_id, "memories"))},
        ),
        memory=[MEM_PATH],
        system_prompt=SYSTEM,
    )

    rounds: list[dict] = []

    def run(label: str, thread_id: str, user_id: str, text: str) -> dict:
        recorder.calls.clear()
        config = {"configurable": {"thread_id": thread_id}}
        result = agent.invoke(
            {"messages": [{"role": "user", "content": text}]},
            context=UserContext(user_id=user_id),
            config=config,
        )
        messages = result["messages"]
        record = {
            "label": label,
            "thread_id": thread_id,
            "user_id": user_id,
            "user_input": text,
            "at": now(),
            "model_calls": len(recorder.calls),
            "system_has_pref": recorder.contains_in_system("代码注释") and recorder.contains_in_system("pytest"),
            "system_lengths": [len(s) for s in recorder.systems()],
            "system_preview": clip(recorder.systems()[-1], 600) if recorder.systems() else "",
            "system_full": recorder.systems()[-1] if recorder.systems() else "",
            "final_reply": clip(last_text(messages), 800),
            "transcript": transcript(messages),
            "files": sorted(result.get("files", {}).keys()),
        }
        rounds.append(record)
        print(f"\n[{label}] thread={thread_id[:8]} user={user_id} model_calls={record['model_calls']}")
        print(f"  system_has_pref={record['system_has_pref']} system_len={record['system_lengths'][-1:] or 0}")
        print(f"  reply: {record['final_reply'][:300]}")
        return record

    # ---------- 第 1 轮：写记忆（thread A） ----------
    thread_a = str(uuid4())
    r1 = run("round1-write", thread_a, "user-123", PREF_TEXT + " 另外把「Task7 临时笔记」写到 /notes.txt。")

    saved = store.get(NS_A, "/preferences.md")
    content_a = (saved.value or {}).get("content", "") if saved else ""
    print("\n--- Store 核对（user-123/memories, /preferences.md）---")
    print(clip(content_a, 600))
    checks.check("A1 Store 里有 preferences.md 且非空", bool(content_a.strip()), f"{len(content_a)} chars")
    for key in ["代码注释", "中文", "变量名", "英文", "pytest"]:
        checks.check(f"A2 Store 内容含「{key}」", key in content_a, "")
    checks.check("A2b 原文被模型改写过（不是逐字复制）", "代码注释用中文" not in content_a and "代码注释使用中文" in content_a, "用户原话「代码注释用中文」→ 落盘「代码注释使用中文」")
    checks.check("A3 偏好文件没有写到别的 key", all(k == "/preferences.md" for k in [i.key for i in store.search(NS_A)]))

    # ---------- 第 2 轮：新 thread 读记忆（thread B，同一个 user） ----------
    thread_b = str(uuid4())
    r2 = run("round2-recall", thread_b, "user-123", "我的代码偏好是什么？只列偏好，不要写代码。")
    checks.check("B1 第 2 轮是全新 thread_id", thread_a != thread_b, "")
    checks.check("B2 新 thread 的系统提示词含偏好原文", r2["system_has_pref"], f"system_len={r2['system_lengths']}")
    checks.check("B3 新 thread 的回复提到中文注释或英文变量", any(k in r2["final_reply"] for k in ["中文", "注释", "英文", "变量", "pytest"]), clip(r2["final_reply"], 120))

    # ---------- 第 3 轮：另一个用户（隔离验证） ----------
    thread_c = str(uuid4())
    r3 = run("round3-other-user", thread_c, "user-456", "我的代码偏好是什么？只列偏好，不要写代码。")
    checks.check("C1 user-456 的系统提示词不含 user-123 的偏好", not r3["system_has_pref"], f"system_len={r3['system_lengths']}")
    checks.check("C2 user-456 回复里没有泄露 user-123 的偏好", not any(k in r3["final_reply"] for k in ["注释用中文", "变量名用英文"]), clip(r3["final_reply"], 120))

    # ---------- 第 4 轮：短期记忆对照（新 thread 读 /notes.txt） ----------
    thread_d = str(uuid4())
    r4 = run("round4-state-file", thread_d, "user-123", "读一下 /notes.txt，有内容就原样贴出来，没有就说没有。")
    note_missing = "not found" in r4["final_reply"].lower() or "没有" in r4["final_reply"] or "不存在" in r4["final_reply"]
    checks.check("D1 新 thread 读不到上一 thread 的 /notes.txt（短期记忆不跨线程）", note_missing, clip(r4["final_reply"], 160))

    # ---------- Store 全量导出 ----------
    store_dump = {}
    for ns, name in [(NS_A, "user-123"), (NS_B, "user-456")]:
        items = store.search(ns)
        store_dump[name] = {
            "namespace": list(ns),
            "keys": [i.key for i in items],
            "values": {i.key: {"chars": len((i.value or {}).get("content", "")), "content": clip((i.value or {}).get("content", ""), 800)} for i in items},
        }

    report = checks.report()
    payload = {
        "script": "01_memory_two_threads.py",
        "generated_at": now(),
        "model": os.environ.get("MODEL_NAME"),
        "versions": {},
        "checks": report,
        "rounds": rounds,
        "store": store_dump,
        "store_keys": {"user-123": [i.key for i in store.search(NS_A)], "user-456": [i.key for i in store.search(NS_B)]},
    }
    import importlib.metadata as md

    for p in ["deepagents", "langchain", "langgraph", "langchain-core", "langchain-openai"]:
        try:
            payload["versions"][p] = md.version(p)
        except Exception:
            payload["versions"][p] = "missing"

    dump("results/01_memory_two_threads.json", payload)
    print(f"\n=== {report['passed']}/{report['total']} checks passed ===")
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
