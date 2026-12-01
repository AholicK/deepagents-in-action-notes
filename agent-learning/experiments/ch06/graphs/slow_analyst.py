"""超慢子 Agent：sleep 120 秒，专门用来演示 cancel_async_task。

取消后 run 状态应为 cancelled；这个节点不会再写回任何 AI 消息。
"""

import asyncio

from langgraph.graph import END, START, MessagesState, StateGraph

SLEEP_SECONDS = 120


async def very_slow_analysis(state: MessagesState):
    await asyncio.sleep(SLEEP_SECONDS)
    return {
        "messages": [
            {
                "role": "ai",
                "content": (
                    f"[slow_analyst finished after {SLEEP_SECONDS}s] "
                    "如果你看到这条消息，说明任务没有被成功取消。"
                ),
            }
        ]
    }


builder = StateGraph(MessagesState)
builder.add_node("very_slow_analysis", very_slow_analysis)
builder.add_edge(START, "very_slow_analysis")
builder.add_edge("very_slow_analysis", END)
graph = builder.compile()
