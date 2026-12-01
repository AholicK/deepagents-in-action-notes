"""ch05 实验 1：子 Agent 的继承规则（零 token 静态探针）。

不花 token、不联网：用 CaptureModel 按剧本返回，捕获每次 bind_tools 的
工具清单与每次 _generate 收到的 system prompt。

验证课程表格里最容易记混的 6 条规则：
A 默认 general-purpose：不传 subagents 时也有 task 工具
B 显式 subagents：task 描述里逐个列出 name + description（主 Agent 的路由依据）
C system_prompt 不继承：子 Agent 收到的是自己的提示词
D tools 显式指定后完全替换（不是合并）；不指定则继承
E Todo 不继承：主 Agent 有 write_todos，子 Agent 没有
F 子 Agent 看不到主对话历史：只收到一条 HumanMessage(description)
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, make_capture_model, say

from langchain_core.tools import tool


@tool
def send_email(to: str, body: str) -> str:
    """发送邮件给指定收件人（本实验只返回假结果，不会真发）。"""
    return f"[模拟] 已发送给 {to}，正文 {len(body)} 字"


def find_task_tool(model):
    for t in model.bound_tools:
        if getattr(t, "name", "") == "task":
            return t
    return None


def available_agents_block(desc: str) -> str:
    """从 task 工具描述里截出「Available agent types」那一段。"""
    marker = "Available agent types and the tools they have access to:"
    if marker not in desc:
        return ""
    tail = desc.split(marker, 1)[1]
    return tail.split("Specify subagent_type", 1)[0].strip()


def part_a_default_general_purpose():
    """不传 subagents，默认 general-purpose 是否存在。"""
    from deepagents import create_deep_agent

    m = make_capture_model([say("ok")])
    agent = create_deep_agent(model=m, tools=[], system_prompt="测试用主 Agent")
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]})

    tool_obj = find_task_tool(m)
    desc = (tool_obj.description or "") if tool_obj else ""
    block = available_agents_block(desc)
    return {
        "task_tool_exists": tool_obj is not None,
        "available_agents_block": block,
        "has_general_purpose": "general-purpose" in block,
        "task_description_chars": len(desc),
    }


def build_pipeline_agents():
    """主 Agent + 三个子 Agent，用剧本模型跑一次真实委派。"""
    from deepagents import create_deep_agent
    from langchain.agents.middleware import TodoListMiddleware

    main_m = make_capture_model(
        [
            call(
                "task",
                "t1",
                subagent_type="collector",
                description="收集 Deep Agents / LangGraph / CrewAI 三家的多 Agent 设计资料，写入 /research/raw.md，返回 5 条以内要点。",
            ),
            call(
                "task",
                "t2",
                subagent_type="analyst",
                description="读取 /research/raw.md，对比三家的上下文隔离做法，写入 /research/analysis.md。",
            ),
            call(
                "task",
                "t3",
                subagent_type="writer",
                description="读取 /research/analysis.md，写成 600 字简报，写入 /research/report.md。",
            ),
            say("收到三个子 Agent 的汇报。"),
        ]
    )
    collector_m = make_capture_model(
        [
            call("write_file", "c1", file_path="/research/raw.md", content="[raw] 三框架资料"),
            say("收集完成：三框架资料已写入 /research/raw.md。"),
        ]
    )
    analyst_m = make_capture_model([say("分析完成。")])
    writer_m = make_capture_model([say("写作完成。")])

    collector = {
        "name": "collector",
        "description": "从多个来源收集原始资料并写入 /research/raw.md，适合需要多次搜索的资料收集任务。",
        "system_prompt": "你是资料收集员（子 Agent 专属指令 COLLECTOR-MARK）。只负责搜索和落盘，不写结论。",
        "tools": [SEARCH_PLACEHOLDER],  # 显式指定 → 完全替换
        "model": collector_m,
    }
    analyst = {
        "name": "analyst",
        "description": "读取 raw.md 做对比分析，提炼关键差异，写入 /research/analysis.md。",
        "system_prompt": "你是分析师（子 Agent 专属指令 ANALYST-MARK）。只做分析，不重新搜索。",
        # 不指定 tools → 继承主 Agent 的 [search, send_email]
        "model": analyst_m,
    }
    writer = {
        "name": "writer",
        "description": "读取 analysis.md 撰写最终报告，写入 /research/report.md。",
        "system_prompt": "你是写手（子 Agent 专属指令 WRITER-MARK）。只负责成文。",
        "tools": [],  # 显式清空 → 只剩默认文件工具
        "model": writer_m,
    }

    agent = create_deep_agent(
        model=main_m,
        tools=[SEARCH_PLACEHOLDER, send_email],
        system_prompt="你是项目协调者（主 Agent 专属指令 MAIN-MARK）。把任务拆给子 Agent，自己只汇总结果。",
        middleware=[TodoListMiddleware()],
        subagents=[collector, analyst, writer],
    )
    return agent, {
        "main": main_m,
        "collector": collector_m,
        "analyst": analyst_m,
        "writer": writer_m,
    }


def main():
    from langchain_core.tools import tool as _tool

    global SEARCH_PLACEHOLDER

    @_tool
    def internet_search(query: str, max_results_n: int = 3) -> dict:
        """搜索互联网获取最新信息（本探针不真搜）。"""
        return {"query": query, "results": []}

    SEARCH_PLACEHOLDER = internet_search

    a = part_a_default_general_purpose()

    agent, models = build_pipeline_agents()
    result = agent.invoke({"messages": [{"role": "user", "content": "请委派 collector 收集资料。"}]})

    main_m = models["main"]
    task_obj = find_task_tool(main_m)
    block = available_agents_block((task_obj.description or "") if task_obj else "")

    b = {
        "available_agents_block": block,
        "has_collector": "collector" in block,
        "has_analyst": "analyst" in block,
        "has_writer": "writer" in block,
        "has_general_purpose": "general-purpose" in block,
        "contains_descriptions": "从多个来源收集原始资料" in block,
    }

    main_sys = main_m.system_log[0] if main_m.system_log else ""
    col_sys = models["collector"].system_log[0] if models["collector"].system_log else ""
    c = {
        "main_system_chars": len(main_sys),
        "main_system_head": main_sys[:160],
        "collector_system_chars": len(col_sys),
        "collector_system_head": col_sys[:160],
        "main_marker_in_main": "MAIN-MARK" in main_sys,
        "main_marker_in_collector": "MAIN-MARK" in col_sys,
        "collector_marker_in_collector": "COLLECTOR-MARK" in col_sys,
    }

    def bound(key):
        log = models[key].bind_log
        return log[-1] if log else []

    d = {
        "main_bound": bound("main"),
        "collector_bound": bound("collector"),
        "analyst_bound": bound("analyst"),
        "writer_bound": bound("writer"),
        "collector_has_send_email": "send_email" in bound("collector"),
        "analyst_has_send_email": "send_email" in bound("analyst"),
        "writer_has_internet_search": "internet_search" in bound("writer"),
    }

    e = {
        "main_has_write_todos": "write_todos" in bound("main"),
        "collector_has_write_todos": "write_todos" in bound("collector"),
        "analyst_has_write_todos": "write_todos" in bound("analyst"),
        "writer_has_write_todos": "write_todos" in bound("writer"),
    }

    col_input = models["collector"].input_log[0] if models["collector"].input_log else []
    col_types = [x["type"] for x in col_input]
    f = {
        "collector_first_input": col_input,
        "message_count": len(col_input),
        "types": col_types,
        "only_system_and_one_human": col_types == ["system", "human"],
        "human_count": sum(1 for x in col_input if x["type"] == "human"),
        "human_head": next((x["head"] for x in col_input if x["type"] == "human"), ""),
    }

    out = {
        "A_default_general_purpose": a,
        "B_custom_subagents_in_description": b,
        "C_system_prompt_not_inherited": c,
        "D_tools_replacement": d,
        "E_todo_not_inherited": e,
        "F_child_sees_only_description": f,
        "main_result_message_count": len(result["messages"]),
    }

    print("=" * 66)
    print("A 默认 general-purpose")
    print(f"  task 工具存在: {a['task_tool_exists']} | 含 general-purpose: {a['has_general_purpose']}")
    print(f"  可用类型块: {a['available_agents_block'][:120]}")
    print("=" * 66)
    print("B 显式子 Agent 进入 task 描述（主 Agent 的路由依据）")
    for k in ("has_collector", "has_analyst", "has_writer", "has_general_purpose", "contains_descriptions"):
        print(f"  {k}: {b[k]}")
    print(f"  描述块:\n{b['available_agents_block'][:400]}")
    print("=" * 66)
    print("C system_prompt 不继承")
    print(f"  主 Agent system {c['main_system_chars']} 字符，含 MAIN-MARK: {c['main_marker_in_main']}")
    print(f"  collector system {c['collector_system_chars']} 字符，含 MAIN-MARK: {c['main_marker_in_collector']}，含 COLLECTOR-MARK: {c['collector_marker_in_collector']}")
    print("=" * 66)
    print("D tools 替换 vs 继承")
    print(f"  主 Agent: {d['main_bound']}")
    print(f"  collector(显式): {d['collector_bound']}")
    print(f"  analyst(不指定): {d['analyst_bound']}")
    print(f"  writer(显式空): {d['writer_bound']}")
    print(f"  collector 拿到主 Agent 的 send_email: {d['collector_has_send_email']}")
    print(f"  analyst 拿到主 Agent 的 send_email: {d['analyst_has_send_email']}")
    print("=" * 66)
    print("E Todo 不继承")
    print(f"  主 Agent 有 write_todos: {e['main_has_write_todos']}")
    print(f"  collector 有 write_todos: {e['collector_has_write_todos']}")
    print(f"  analyst 有 write_todos: {e['analyst_has_write_todos']}")
    print("=" * 66)
    print("F 子 Agent 只看到 description")
    print(f"  collector 首次输入 {f['message_count']} 条: {f['types']}")
    print(f"  只有 system + 一条 human: {f['only_system_and_one_human']} | human 条数: {f['human_count']}")
    print(f"  收到的任务描述: {f['human_head'][:100]}")
    print("=" * 66)

    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "01_probe_result.json"), "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, indent=2)
    print("已写入 01_probe_result.json")


SEARCH_PLACEHOLDER = None

if __name__ == "__main__":
    main()
