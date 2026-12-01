"""Task6 · 异步子 Agent 生命周期演示（启动 → 查询 → 追加指令 → 并行 → 取消 → 收结果）。

用法（先起 server）：
    langgraph dev --n-jobs-per-worker 6 --no-browser
    python run_lifecycle_demo.py

它做两件事：
1. 通过 LangGraph SDK 和 supervisor 对话 7 轮，把每一轮的「用户话 / 模型工具调用 / 工具返回 / 耗时」
   原样记下来；
2. 直接查子线程的 run 状态与消息，证明 update 是「打断当前 run + 同 thread 续跑」，
   cancel 后 run 变 cancelled。

结果写到 results/lifecycle_result.json，终端同时打印人读版摘要。
"""

import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone

from langgraph_sdk import get_client

URL = os.environ.get("LANGGRAPH_URL", "http://127.0.0.1:2024")
ASSISTANT = "supervisor"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "results")
os.makedirs(OUT_DIR, exist_ok=True)

TASK_ID_RE = re.compile(r"task_id:\s*([0-9a-fA-F-]{36})")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text") or block.get("content") or "")
            else:
                parts.append(str(block))
        return "".join(parts)
    return "" if content is None else str(content)


def brief(message: dict) -> dict:
    """把一条 LangGraph 消息压成可读、可复盘的记录。"""
    role = message.get("type")
    if role == "ai":
        return {
            "type": "ai",
            "content": text_of(message)[:1500],
            "tool_calls": [
                {"name": call.get("name"), "args": call.get("args")}
                for call in (message.get("tool_calls") or [])
            ],
        }
    if role == "tool":
        return {
            "type": "tool",
            "name": message.get("name"),
            "content": text_of(message)[:1500],
        }
    return {"type": role, "content": text_of(message)[:500]}


def snapshot_tasks(state: dict) -> dict:
    tasks = state.get("async_tasks") or {}
    return {
        task_id: {
            "agent_name": task.get("agent_name"),
            "status": task.get("status"),
            "run_id": task.get("run_id"),
            "created_at": task.get("created_at"),
            "last_updated_at": task.get("last_updated_at"),
        }
        for task_id, task in tasks.items()
    }


async def main() -> None:
    client = get_client(url=URL)

    log = {
        "started_at": utc_now(),
        "server": URL,
        "assistant": ASSISTANT,
        "turns": [],
        "child_threads": {},
        "polls": [],
        "summary": {},
    }

    thread = await client.threads.create()
    thread_id = thread["thread_id"]
    log["parent_thread_id"] = thread_id
    print(f"parent thread_id = {thread_id}")

    cursor = 0

    async def turn(label: str, user_text: str) -> dict:
        nonlocal cursor
        print(f"\n=== {label} ===")
        print(f"USER: {user_text}")
        t0 = time.time()
        state = await client.runs.wait(
            thread_id,
            ASSISTANT,
            input={"messages": [{"role": "user", "content": user_text}]},
        )
        elapsed = time.time() - t0
        messages = state["messages"]
        new_messages = [brief(m) for m in messages[cursor:]]
        cursor = len(messages)
        entry = {
            "label": label,
            "user": user_text,
            "elapsed_s": round(elapsed, 2),
            "returned_at": utc_now(),
            "new_messages": new_messages,
            "async_tasks": snapshot_tasks(state),
        }
        log["turns"].append(entry)

        for item in new_messages:
            if item["type"] == "ai" and item["tool_calls"]:
                for call in item["tool_calls"]:
                    print(f"  -> tool {call['name']}({json.dumps(call['args'], ensure_ascii=False)[:220]})")
            elif item["type"] == "tool":
                print(f"  <- {item['name']}: {item['content'][:220]}")
            elif item["type"] == "ai" and item["content"]:
                print(f"  AI: {item['content'][:220]}")
        print(f"  elapsed: {elapsed:.2f}s")
        return entry

    # ---------- 1. 启动 ----------
    t1 = await turn(
        "1. 启动后台任务",
        "把「总结 async subagent 的 3 个关键行为」交给 researcher 后台处理。"
        "拿到任务 ID 就立刻告诉我，别等它跑完。",
    )
    researcher_id = None
    for item in t1["new_messages"]:
        if item["type"] == "tool":
            match = TASK_ID_RE.search(item["content"])
            if match:
                researcher_id = match.group(1)
    if not researcher_id:
        raise SystemExit("没拿到 researcher 的 task_id，看上面的工具返回")
    print(f"\nresearcher task_id = {researcher_id}")

    # ---------- 2. 查询 ----------
    await turn(
        "2. 立刻查进度",
        f"刚才那个后台任务（task_id: {researcher_id}）现在什么状态？",
    )

    # ---------- 3. 追加指令（update = 打断 + 同 thread 续跑） ----------
    t_update = time.time()
    await turn(
        "3. 追加约束",
        f"给这个任务（task_id: {researcher_id}）追加约束：完成时把答案写成 3 条 bullet。",
    )

    # ---------- 4. 并行：再开一个慢任务 ----------
    t4 = await turn(
        "4. 并行再开一个后台任务",
        "再并行开一个后台任务：让 slow_analyst 做一次很慢的长分析，"
        "主题是「异步任务的生命周期管理」。同样，拿到任务 ID 就告诉我。",
    )
    slow_id = None
    for item in t4["new_messages"]:
        if item["type"] == "tool":
            match = TASK_ID_RE.search(item["content"])
            if match:
                slow_id = match.group(1)
    print(f"\nslow_analyst task_id = {slow_id}")

    # ---------- 5. 列表总览 ----------
    await turn("5. 列出所有任务", "列出当前所有后台任务和它们的状态。")

    # ---------- 6. 取消慢任务 ----------
    if slow_id:
        await turn(
            "6. 取消慢任务",
            f"把 slow_analyst 那个任务（task_id: {slow_id}）取消掉。",
        )
        await turn(
            "6b. 取消后看列表",
            "再列一次所有任务，看看 slow_analyst 现在是什么状态。",
        )
        await turn(
            "6c. 取消后查服务端",
            f"单独查一下 slow_analyst（task_id: {slow_id}）的服务端状态。",
        )

    # ---------- 7. 等 researcher 跑完再查（直接轮询子线程 run 状态） ----------
    print("\n--- 直接轮询 researcher 子线程的 run 状态 ---")
    deadline = t_update + 45
    final_status = None
    while time.time() < deadline:
        state_now = await client.threads.get_state(thread_id)
        task = (state_now.get("values", {}).get("async_tasks") or {}).get(researcher_id)
        if task:
            run = await client.runs.get(thread_id=researcher_id, run_id=task["run_id"])
            final_status = run["status"]
            log["polls"].append(
                {"at": utc_now(), "run_id": task["run_id"], "status": final_status,
                 "since_update_s": round(time.time() - t_update, 1)}
            )
            print(f"  t+{time.time() - t_update:5.1f}s  status={final_status}")
            if final_status in ("success", "error", "interrupted", "cancelled"):
                break
        await asyncio.sleep(5)

    await turn(
        "7. 收结果",
        f"researcher 的任务（task_id: {researcher_id}）完成了吗？把它的结果原文给我。",
    )

    # ---------- 子线程证据：消息历史 + run 列表 ----------
    for name, task_id in (("researcher", researcher_id), ("slow_analyst", slow_id)):
        if not task_id:
            continue
        child_state = await client.threads.get_state(task_id)
        values = child_state.get("values", {})
        messages = [
            {"type": m.get("type"), "content": text_of(m)[:800]}
            for m in (values.get("messages") or [])
        ]
        try:
            runs = await client.runs.list(task_id, limit=20)
            run_list = [
                {"run_id": r.get("run_id"), "status": r.get("status"),
                 "created_at": r.get("created_at"), "updated_at": r.get("updated_at")}
                for r in runs
            ]
        except Exception as exc:  # noqa: BLE001 - SDK 版本差异，拿不到就记错误
            run_list = [{"error": str(exc)}]
        log["child_threads"][name] = {
            "task_id": task_id,
            "messages": messages,
            "runs": run_list,
        }
        print(f"\n--- child thread [{name}] {task_id} ---")
        for m in messages:
            print(f"  [{m['type']}] {m['content'][:160]}")
        print(f"  runs: {json.dumps(run_list, ensure_ascii=False)[:600]}")

    # ---------- 汇总 ----------
    parent_state = await client.threads.get_state(thread_id)
    tasks_final = snapshot_tasks(parent_state.get("values", {}))
    log["summary"] = {
        "parent_thread_id": thread_id,
        "researcher_task_id": researcher_id,
        "slow_analyst_task_id": slow_id,
        "tasks_final": tasks_final,
        "first_turn_elapsed_s": log["turns"][0]["elapsed_s"],
        "researcher_sleep_s": 25,
        "update_restart_evidence": {
            "researcher_runs": log["child_threads"].get("researcher", {}).get("runs", []),
            "researcher_messages_count": len(
                log["child_threads"].get("researcher", {}).get("messages", [])
            ),
        },
    }

    out_path = os.path.join(OUT_DIR, "lifecycle_result.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(log, fh, ensure_ascii=False, indent=2)
    print(f"\nwritten: {out_path}")

    print("\n=== 汇总 ===")
    print(json.dumps(log["summary"], ensure_ascii=False, indent=2)[:2500])


if __name__ == "__main__":
    asyncio.run(main())
