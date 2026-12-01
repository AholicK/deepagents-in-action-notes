"""ch05 实验 3：用剧本模型钉死「隔离什么 / 共享什么」的六个硬事实。

零 token、零网络：模型说的话全部写死，只让工具执行、中间件、后端真跑。
案例沿用官方 notebook 的 A/B 缓存方案（同一份固定资料），方便和课程对照。

A 中间记录隔离：子 Agent 内部 4 次工具调用，主上下文只有 1 条 task 结果
B 只回最后一条文本：task 的 ToolMessage = 子 Agent 最后一句，不含中间内容
C 文件共享：子 Agent 写的 /research/report.md 出现在主 state 的 files 里
D 主动读才见正文：第二轮 read_file 后，报告正文才进主上下文
E Todo 不回传：子 Agent 自己的清单不污染主 state 的 todos
F 历史隔离：子 Agent 只收到 system + 一条 HumanMessage(description)
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, content_text, make_capture_model, say, summarize_messages, ToolRecorder

from langchain_core.tools import tool

HERE = os.path.dirname(os.path.abspath(__file__))

CASE_ID = "cache-plan"
REPORT_PATH = "/research/report.md"
CASE_MATERIAL = """[A] 实时汇总：同一组 1000 次请求中，p95 延迟 420 ms，错误率 0.4%。
[B] 每 5 分钟更新一次缓存：同一组请求中，p95 延迟 95 ms，错误率 0.6%。
[约束] p95 必须低于 150 ms；允许结果最多延迟 5 分钟；错误率必须低于 1%。"""

REPORT_TEXT = """[A] p95 420 ms，错误率 0.4%。
[B] p95 95 ms，错误率 0.6%。
[约束] p95 <150 ms；最多延迟5分钟；错误率 <1%。
结论：方案 B 满足约束。"""

lookup_trace: list[dict] = []


@tool
def lookup_case(case_id: str) -> str:
    """读取本地固定的缓存方案研究材料。case_id 应为 cache-plan。"""
    result = CASE_MATERIAL if case_id == CASE_ID else f"未知案例：{case_id}"
    lookup_trace.append({"case_id": case_id, "chars": len(result)})
    return result


def build():
    from deepagents import create_deep_agent
    from langchain.agents.middleware import TodoListMiddleware

    main_model = make_capture_model(
        [
            call("write_todos", "m0", todos=[{"content": "委派 cache-plan 研究", "status": "in_progress"}]),
            call(
                "task",
                "m1",
                subagent_type="researcher",
                description=f"研究 {CASE_ID}，读取固定资料，比较约束并把短报告写入 {REPORT_PATH}。",
            ),
            say("已委派 researcher，报告已写入共享状态。"),
            call("read_file", "m2", file_path=REPORT_PATH),
            say("读完了，方案 B 满足约束。"),
        ]
    )
    sub_model = make_capture_model(
        [
            call("lookup_case", "s1", case_id=CASE_ID),
            call("lookup_case", "s2", case_id=CASE_ID),  # 第二次，故意制造多条中间记录
            call("write_todos", "s3", todos=[{"content": "子任务A：读资料", "status": "completed"}]),
            call("write_file", "s4", file_path=REPORT_PATH, content=REPORT_TEXT),
            say("方案 B 满足约束，报告位于 /research/report.md。"),
        ]
    )

    researcher = {
        "name": "researcher",
        "description": "研究 cache-plan 案例，比较 A/B 两种方案，把证据写入文件并返回简短结论。",
        "system_prompt": (
            "你是研究员（子 Agent 专属指令 RESEARCHER-MARK）。\n"
            f"1. 调用 lookup_case(case_id=\"{CASE_ID}\") 获取资料；\n"
            f"2. 比较 A、B 与约束，用 write_file 把短报告写入 {REPORT_PATH}；\n"
            "3. 最终只返回一两句结论及文件路径，不复制整段原始资料。"
        ),
        "tools": [lookup_case],
        "middleware": [TodoListMiddleware()],  # 子 Agent 自己的清单
        "model": sub_model,
    }

    agent = create_deep_agent(
        model=main_model,
        tools=[],
        system_prompt="你是协调者（主 Agent 专属指令 MAIN-MARK）。把 cache-plan 研究交给 researcher。",
        middleware=[TodoListMiddleware()],
        subagents=[researcher],
    )
    return agent, main_model, sub_model


def main():
    from langchain_core.messages import ToolMessage

    agent, main_model, sub_model = build()

    rec = ToolRecorder()
    first = agent.invoke(
        {"messages": [{"role": "user", "content": "请把 cache-plan 案例交给 researcher，保存有证据的短报告，然后告诉我结论。"}]},
        config={"recursion_limit": 100, "callbacks": [rec.handler]},
    )

    msgs = first["messages"]
    task_msgs = [m for m in msgs if isinstance(m, ToolMessage) and getattr(m, "name", "") == "task"]
    task_text = content_text(task_msgs[-1]) if task_msgs else ""
    ctx_tool_msgs = [getattr(m, "name", None) for m in msgs if getattr(m, "type", "") == "tool"]
    files = first.get("files", {}) or {}
    report = files.get(REPORT_PATH)
    report_text = (report.get("content", "") if isinstance(report, dict) else str(report)) if report else ""

    # D：第二轮主动读文件
    second = agent.invoke(
        {
            "messages": [
                *msgs,
                {"role": "user", "content": f"请用 read_file 读取 {REPORT_PATH}，再简短告诉我报告结论。"},
            ],
            "files": files,
        },
        config={"recursion_limit": 100, "callbacks": [rec.handler]},
    )
    new_msgs = second["messages"][len(msgs):]
    read_msgs = [m for m in new_msgs if isinstance(m, ToolMessage) and getattr(m, "name", "") == "read_file"]
    read_text = content_text(read_msgs[-1]) if read_msgs else ""
    # 0.7.8 的 read_file 返回「行号 + 内容」，不是官方 notebook 里的 "@@ lines 1-4 of 4 @@"
    import re

    clean_read = re.sub(r"^\s*\d+\s+", "", read_text, flags=re.M)
    report_lines = [ln.strip() for ln in report_text.strip().splitlines() if ln.strip()]
    read_has_all_lines = bool(report_lines) and all(ln in clean_read for ln in report_lines)

    sub_input = sub_model.input_log[0] if sub_model.input_log else []
    sub_types = [x["type"] for x in sub_input]

    out = {
        "A_middle_trace_isolated": {
            "tree_tool_sequence": [e["name"] for e in rec.tool_events],
            "context_tool_messages_after_turn1": ctx_tool_msgs,
            "tree_calls": len(rec.tool_events),
            "context_tool_calls": len([n for n in ctx_tool_msgs if n]),
            "lookup_case_calls_in_tree": sum(1 for e in rec.tool_events if e["name"] == "lookup_case"),
            "lookup_case_in_context": "lookup_case" in ctx_tool_msgs,
        },
        "B_only_final_text": {
            "task_tool_message": task_text,
            "chars": len(task_text),
            "contains_case_material": "[A] 实时汇总" in task_text,
            "equals_sub_last_line": task_text.strip() == "方案 B 满足约束，报告位于 /research/report.md。",
        },
        "C_files_shared": {
            "file_keys": list(files.keys()),
            "report_chars": len(report_text),
            "has_all_labels": all(x in report_text for x in ("[A]", "[B]", "[约束]", "420", "95")),
        },
        "D_read_needed": {
            "turn1_context_has_report_body": any("[A] p95 420" in content_text(m) for m in msgs),
            "read_format": "numbered_lines" if re.match(r"^\s*\d+\s", read_text) else "other",
            "turn2_read_file_head": read_text[:160],
            "turn2_contains_all_report_lines": read_has_all_lines,
        },
        "E_todo_not_returned": {
            "main_todos_after_turn1": first.get("todos", "<missing>"),
            "contains_child_todo": "子任务A" in json.dumps(first.get("todos", []), ensure_ascii=False),
        },
        "F_history_isolated": {
            "sub_first_input_types": sub_types,
            "only_system_and_one_human": sub_types == ["system", "human"],
            "sub_sees_main_prompt": "MAIN-MARK" in (sub_model.system_log[0] if sub_model.system_log else ""),
            "sub_sees_own_prompt": "RESEARCHER-MARK" in (sub_model.system_log[0] if sub_model.system_log else ""),
        },
        "main_messages": summarize_messages(msgs),
    }

    print("=" * 72)
    print("A 中间记录隔离")
    print("  整棵树工具调用:", " → ".join(out["A_middle_trace_isolated"]["tree_tool_sequence"]))
    print(f"  其中 lookup_case 调用 {out['A_middle_trace_isolated']['lookup_case_calls_in_tree']} 次")
    print("  主上下文工具结果:", ctx_tool_msgs)
    print(f"  主上下文出现 lookup_case: {out['A_middle_trace_isolated']['lookup_case_in_context']}")
    print("=" * 72)
    print("B 只回最后一条文本")
    print(f"  task 返回: {task_text!r}")
    print(f"  等于子 Agent 最后一句: {out['B_only_final_text']['equals_sub_last_line']}")
    print(f"  含原始资料: {out['B_only_final_text']['contains_case_material']}")
    print("=" * 72)
    print("C 文件共享")
    print(f"  主 state 的文件: {list(files.keys())}")
    print(f"  报告 {len(report_text)} 字符，含全部标签: {out['C_files_shared']['has_all_labels']}")
    print("=" * 72)
    print("D 主动读才见正文")
    print(f"  第一轮主上下文有报告正文: {out['D_read_needed']['turn1_context_has_report_body']}")
    print(f"  第二轮 read_file 返回头: {read_text.splitlines()[0] if read_text else '<空>'}")
    print(f"  格式: {out['D_read_needed']['read_format']} | 读回报告全部行: {out['D_read_needed']['turn2_contains_all_report_lines']}")
    print("=" * 72)
    print("E Todo 不回传")
    print(f"  主 state 的 todos: {json.dumps(first.get('todos', '<missing>'), ensure_ascii=False)}")
    print(f"  含子 Agent 的清单项: {out['E_todo_not_returned']['contains_child_todo']}")
    print("=" * 72)
    print("F 历史隔离")
    print(f"  子 Agent 首次输入: {sub_types}")
    print(f"  看到主 Agent 提示词: {out['F_history_isolated']['sub_sees_main_prompt']}")
    print(f"  看到自己的提示词: {out['F_history_isolated']['sub_sees_own_prompt']}")
    print("=" * 72)

    with open(os.path.join(HERE, "03_verify_result.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("已写入 03_verify_result.json")


if __name__ == "__main__":
    main()
