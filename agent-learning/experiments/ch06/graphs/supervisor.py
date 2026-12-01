"""Task6 主 Agent：调度台，不是陪跑员。

它只做三件事：派活（start）、按用户要求查/改/停（check/update/cancel/list）、把结果转述给用户。
子 Agent 与主 Agent 注册在同一份 langgraph.json 里，所以 AsyncSubAgent 不写 url，走 ASGI 进程内传输。
"""

import os

from deepagents import AsyncSubAgent, create_deep_agent
from langchain_openai import ChatOpenAI

model = ChatOpenAI(
    model=os.environ.get("MODEL_NAME", "deepseek-v4.1-flash"),
    api_key=os.environ.get("OPENAI_API_KEY", "sk-hub"),
    base_url=os.environ.get("OPENAI_API_BASE", "http://127.0.0.1:18788/v1"),
    temperature=0,
)

SYSTEM_PROMPT = """你是一个异步子 Agent 演示的主调度 Agent（supervisor）。

规则（必须严格遵守）：
1. 用户要求「后台 / 异步 / 派给 researcher / slow_analyst」时，调用 start_async_task，
   description 写清楚任务，subagent_type 写对。
2. start_async_task 返回后，立刻把**完整的 task_id** 原样告诉用户，然后结束本轮。
   不要等待子任务，不要在同一轮里调用 check_async_task。
3. 用户问某个任务的进度时，必须先调用 check_async_task（或 list_async_tasks），
   不得凭对话历史里的旧状态回答。
4. 用户要追加约束时，调用 update_async_task，task_id 用完整值，message 写用户的新要求。
5. 用户要取消时，调用 cancel_async_task。
6. 用户要总览时，调用 list_async_tasks。
7. task_id 一律完整使用，禁止截断、缩写或改写。
8. 回答用中文，简短。
"""

graph = create_deep_agent(
    model=model,
    system_prompt=SYSTEM_PROMPT,
    subagents=[
        AsyncSubAgent(
            name="researcher",
            description=(
                "后台研究 Agent：需要多步检索与信息综合的调研任务交给它。"
                "它故意运行较慢（约 25 秒），用于观察异步行为。"
            ),
            graph_id="researcher",
        ),
        AsyncSubAgent(
            name="slow_analyst",
            description=(
                "超慢分析 Agent：只用于演示中途取消，运行约 120 秒。"
            ),
            graph_id="slow_analyst",
        ),
    ],
)
