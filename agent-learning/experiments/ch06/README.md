# ch06 实验：异步子 Agent 生命周期 + Skills 渐进式披露

对应课程：ch06（异步子 Agent）+ ch07（Skills）。打卡 Task6。

## 目录

```text
ch06/
├── langgraph.json                  # 注册 supervisor / researcher / slow_analyst
├── .env.example                    # 模型通道（本机号池）
├── graphs/
│   ├── supervisor.py               # 主 Agent：create_deep_agent + 2 个 AsyncSubAgent
│   ├── researcher.py               # 故意慢：sleep 25s，回显最后一条人类指令
│   └── slow_analyst.py             # 超慢：sleep 120s，演示 cancel
├── run_lifecycle_demo.py           # 9 轮对话 + 子线程取证
├── skills_demo/
│   ├── skills/word-count-report/SKILL.md
│   ├── docs/sample.md
│   └── run_skills_demo.py          # 两轮对话 + 6 次模型调用 spy
└── results/
    ├── lifecycle_result.json       # 9 轮全文 + async_tasks 快照 + 子线程 run 列表
    ├── lifecycle_run.txt           # 终端原始输出
    ├── skills_result.json          # spy 记录 + 7 条断言
    └── skills_report.md            # 技能产出的简报
```

## 跑法

```bash
# 依赖（langgraph dev 不会替你装 dependencies，先装好）
uv venv --python 3.13 .venv
uv pip install "deepagents==0.7.10" langgraph langgraph-sdk langchain-openai "langgraph-cli[inmem]"

cp .env.example .env   # 填 OPENAI_API_BASE / OPENAI_API_KEY / MODEL_NAME

# 终端 A：Agent Server
.venv/bin/langgraph dev --n-jobs-per-worker 6 --no-browser

# 终端 B：异步生命周期（约 60 s，含 25 s 子任务 + 取消）
.venv/bin/python run_lifecycle_demo.py

# Skills 演示（不需要 server，约 20 s）
.venv/bin/python skills_demo/run_skills_demo.py
```

## 实测结果（2026-12-01）

- `start_async_task` **2.31 s** 返回 task_id；researcher 子任务实际跑了 **30.5 s**（25 s sleep + 开销）。
- `update_async_task` 后子线程有 **两条 run**：旧 run `interrupted`（5.4 s）、新 run `success`（25.2 s）；`task_id` 不变。
- `cancel_async_task` 后：`list` 显示 `cancelled`（本地缓存），`check` 显示 `interrupted`（服务端）。
- Skills：系统提示词技能区 **490 字符**（只有门牌）；6 次模型调用里前 3 次正文未出现，第 4 次 `read_file` 后才进入上下文；7 条断言全 PASS。

详细解读见 [`../../notes/ch06-ch07-async-subagents-skills.md`](../../notes/ch06-ch07-async-subagents-skills.md)。
