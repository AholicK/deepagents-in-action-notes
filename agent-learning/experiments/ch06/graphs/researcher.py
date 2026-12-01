"""故意很慢的异步子 Agent：固定 sleep 25 秒。

它不调搜索、不调模型，只做一件事：睡够时间后把「自己看到的最后一条人类指令」原样回显。
这样能证明两件事：
1. start_async_task 返回时它还没跑完（异步）；
2. update_async_task 注入的新指令确实进了同一个 thread（续跑）。
"""

import asyncio

from langgraph.graph import END, START, MessagesState, StateGraph

SLEEP_SECONDS = 25


def _last_human_text(messages) -> str:
    for m in reversed(messages):
        role = getattr(m, "type", None)
        if role in ("human", "user"):
            content = getattr(m, "content", "")
            if isinstance(content, list):
                content = "".join(
                    block.get("text", "") for block in content if isinstance(block, dict)
                )
            return str(content)
    return "(none)"


async def slow_research(state: MessagesState):
    await asyncio.sleep(SLEEP_SECONDS)
    return {
        "messages": [
            {
                "role": "ai",
                "content": (
                    f"[researcher finished after {SLEEP_SECONDS}s]\n"
                    f"messages_in_thread: {len(state['messages'])}\n"
                    f"latest_instruction: {_last_human_text(state['messages'])}\n"
                    "summary: async subagent 的三点关键行为——"
                    "(1) start 立刻返回 task_id，不阻塞主线程；"
                    "(2) 子 Agent 有自己的 thread，check / update / cancel 都作用在它上面；"
                    "(3) 任务元数据存在 async_tasks 通道，消息被压缩也不会丢。"
                ),
            }
        ]
    }


builder = StateGraph(MessagesState)
builder.add_node("slow_research", slow_research)
builder.add_edge(START, "slow_research")
builder.add_edge("slow_research", END)
graph = builder.compile()
