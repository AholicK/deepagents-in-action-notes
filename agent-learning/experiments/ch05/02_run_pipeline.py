"""ch05 实验 2：真实模型跑「收集 → 分析 → 写作」三子 Agent 流水线。

这是 Task5 的主体产出：主 Agent 只做协调，三个子 Agent 各管一段，
每段在独立上下文里干活，只把最终摘要交回主 Agent。

两组账对照：
- tree_tool_sequence：整棵调用树里真实发生过的工具调用（含子 Agent 内部）
- context_tool_messages：主 Agent 的 messages 里实际出现的工具结果

两者的差集 = 子 Agent 干了、但主上下文看不到的活。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import build_model, build_search, run_agent

from deepagents import create_deep_agent
from langchain.agents.middleware import TodoListMiddleware

HERE = os.path.dirname(os.path.abspath(__file__))

TASK = (
    "调研 2026 年 Agent 框架在多 Agent 协作上的设计差异：对比 Deep Agents、LangGraph、"
    "CrewAI、OpenAI Agents SDK 四者在「子 Agent / 任务委派 / 上下文隔离」上的做法，"
    "产出一份 600-800 字对比简报。"
)

MAIN_PROMPT = """你是研究项目的协调者。你只负责拆解、委派和汇总，不自己做检索、分析或写作。

必须按顺序执行：
1. 先调用 write_todos 列出三个委派步骤（收集 / 分析 / 写作），把第一项标为 in_progress
2. 用 task(subagent_type="collector") 委派资料收集
3. 用 task(subagent_type="analyst") 委派对比分析，description 里写明去读 /research/raw.md
4. 用 task(subagent_type="writer") 委派报告撰写，description 里写明去读 /research/analysis.md
5. 最后把 writer 交回的报告路径和一句话结论汇总给用户

硬规则：
- 每一步都必须用 task 工具委派，你不许自己调用 internet_search / read_file / write_file
- 每次委派都要在 description 里写清目标产物路径
- 子 Agent 只交回摘要，你不要复述它们的中间过程
"""

COLLECTOR_PROMPT = """你是资料收集员。目标：为给定主题收集资料并落盘。

步骤：
1. 用 internet_search 搜索，最多 3 次，每次换不同关键词（中英文都可以）
2. 把每条资料的标题、URL、关键事实整理成 Markdown 列表，用 write_file 写入 /research/raw.md
3. 最后只返回 5 条以内的要点摘要 + 文件路径

硬规则：
- 最多搜索 3 次
- 只记录事实，不写分析结论
- 返回内容不超过 300 字
"""

ANALYST_PROMPT = """你是对比分析师。目标：基于已有资料做结构化对比。

步骤：
1. 用 read_file 读 /research/raw.md
2. 按「子 Agent 机制 / 任务委派 / 上下文隔离」三个维度提炼差异
3. 用 write_file 把对比表 + 3-5 条关键发现写入 /research/analysis.md
4. 最后只返回 3-5 条关键发现（每条一行）+ 文件路径

硬规则：
- 不要重新搜索，只用 raw.md 里的资料
- 返回内容不超过 300 字
"""

WRITER_PROMPT = """你是技术写手。目标：把分析结果写成可读简报。

步骤：
1. 用 read_file 读 /research/analysis.md
2. 写成结构化简报：标题、一句话结论、对比表、选型建议、小结
3. 用 write_file 写入 /research/report.md
4. 最后只返回报告路径 + 一句话结论（不超过 80 字）

硬规则：
- 不要搜索、不要新增事实，只基于 analysis.md
- 报告正文 600-800 字
"""


def build_agent():
    model = build_model()
    search = build_search(max_results=4)

    collector = {
        "name": "collector",
        "description": "从多个来源收集原始资料并写入 /research/raw.md。适合需要多次网络搜索、信息量大的资料收集任务。",
        "system_prompt": COLLECTOR_PROMPT,
        "tools": [search],
    }
    analyst = {
        "name": "analyst",
        "description": "读取 /research/raw.md 做结构化对比分析，提炼 3-5 个关键差异并写入 /research/analysis.md。适合资料已就位、需要提炼洞察的任务。",
        "system_prompt": ANALYST_PROMPT,
        "tools": [],
    }
    writer = {
        "name": "writer",
        "description": "读取 /research/analysis.md 撰写 600-800 字结构化简报并写入 /research/report.md。适合分析已完成、需要成文的收尾任务。",
        "system_prompt": WRITER_PROMPT,
        "tools": [],
    }

    return create_deep_agent(
        model=model,
        tools=[],
        system_prompt=MAIN_PROMPT,
        middleware=[TodoListMiddleware()],
        subagents=[collector, analyst, writer],
    )


def main():
    agent = build_agent()
    rec = run_agent(agent, TASK, os.path.join(HERE, "02_pipeline_result.json"), recursion_limit=200)

    print("=" * 70)
    print(f"任务耗时 {rec['elapsed_s']}s | LLM 调用 {rec['llm_calls_total']} 次")
    print(f"整棵树工具调用 {rec['tree_tool_calls']} 次：")
    print("  " + " → ".join(rec["tree_tool_sequence"]))
    print()
    print(f"主上下文里 {rec['context_message_count']} 条消息，其中工具结果：{rec['context_tool_messages']}")
    print(f"主上下文里的工具请求：{rec['context_tool_calls']}")
    print()
    print("主 Agent 消息序列：")
    for i, m in enumerate(rec["messages"]):
        print(f"  [{i:02d}] {m['type']:6s} {m['chars']:6d}字 tools={m['tool_calls']} {m.get('name') or ''}")
    print()
    print("共享文件：")
    for k, n in rec["files"].items():
        print(f"  {k}  {n} 字符")
    print()
    print("最终回复：")
    print(rec["final_reply"][:600])
    print("=" * 70)

    # 差集：子 Agent 内部做过、主上下文没有的工具
    inner = [t for t in rec["tree_tool_sequence"] if t not in rec["context_tool_messages"]]
    summary = {
        "elapsed_s": rec["elapsed_s"],
        "tree_tool_calls": rec["tree_tool_calls"],
        "context_tool_messages": rec["context_tool_messages"],
        "inner_tool_calls_not_in_context": inner,
        "inner_tool_call_count": len(inner),
        "files": rec["files"],
    }
    print("差集（子 Agent 内部、主上下文看不到）：", json.dumps(summary, ensure_ascii=False)[:400])


if __name__ == "__main__":
    main()
