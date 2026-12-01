# DeepAgents in Action · ch06–ch07 异步子 Agent 与 Skills（单篇笔记）

> 环境：WSL2 Ubuntu 26.04.1 ｜ Python 3.13.18 ｜ deepagents **0.7.10** / langgraph **1.2.24** / langchain-core **1.8.5** / langgraph-api **0.19.2** / langgraph-cli **0.4.44**
> 模型：`deepseek-v4.1-flash`（OpenAI 兼容端点，本机号池 `127.0.0.1:18788/v1`）
> 数据：本仓库 `agent-learning/experiments/ch06/results/`，全部为本地真实运行，无手写数字
> 打卡对应：Task6 ① 异步生命周期演示（启动 → 追加指令 → 并行/查询 → 取消）② SKILL.md + 一次「description 匹配 → 正文加载 → 按指令执行」的完整日志

---

## 0. 一句话结论

**异步子 Agent 的价值不是「更快」，是「主线程不被占住」**：`start_async_task` 2.31 秒就返回 task_id，而子任务实际跑了 30.5 秒——这 28 秒里主 Agent 可以继续对话、可以再开一个任务、可以取消。
**Skills 的价值不是「多知道点」，是「启动时只挂门牌」**：系统提示词里只有 490 字符的门牌（name + description + path），正文在 `read_file` 那一刻才进上下文——我抓了 6 次模型调用，前 3 次正文一次都没出现。

---

## 1. 同步子 Agent 的瓶颈：不是慢，是「陪跑」

ch05 的同步 `task()` 有两个硬伤，我在这一章的最小示例里都复现了：

| 场景 | 同步子 Agent | 异步子 Agent |
|---|---|---|
| 执行模型 | 阻塞，主 Agent 等到子任务完成 | `start` 成功即返回 task_id，不等待 |
| 中途追加指令 | 没有专用工具 | `update_async_task` 注入新指令 |
| 取消 | 没有专用取消工具 | `cancel_async_task` |
| 状态性 | 无状态，每次调用相互独立 | 有状态，子 Agent 有自己的 thread |
| 典型场景 | 毫秒级到秒级的快速委派 | 分钟级以上的研究 / 编码 / 迁移 |

**判定法则**：子任务能在 5 秒内完成，用同步；可能跑数分钟以上、且过程需要可交互，上异步。

> 注意「不阻塞」的边界：主 Agent 仍然要等 **start 这个工具调用本身** 完成（我们实测 2.31 秒，含一次模型调用 + 创建 thread/run）。异步省掉的是「等子任务跑完」，不是「等工具返回」。

---

## 2. 先把三个层次分清：协议 / 服务 / 追踪

课程这张表是我这章最先记住的，因为后面所有报错都能归到其中一层：

| 名称 | 职责 | 本章用法 |
|---|---|---|
| Agent Protocol | 一套调用 Agent 的 API 规范：建会话、起运行、查状态、取消 | SDK 调的就是它 |
| Agent Server | 实现这些接口的运行服务，加载 Agent 代码、调度执行、管理会话 | `langgraph dev` 起的本地服务 |
| LangSmith Deployment | 部署和运行 Agent Server 的平台能力 | 本章不需要 |
| LangSmith Observability | 采集 trace，分析模型调用 / 工具执行 / 耗时 | 可选，本章没开 |

关键一句：**thread 是「保存消息和状态的会话」，不是操作系统线程；run 是这个会话上的一次执行。** 后面 `update` 之所以能做到「同一个任务续跑」，就是因为 thread 不变、只换了 run。

---

## 3. 最小可跑结构

```text
task6-async/
├── .env                      # OPENAI_API_BASE / OPENAI_API_KEY / MODEL_NAME
├── langgraph.json            # 注册 3 个 graph + 指定 .env
├── graphs/
│   ├── supervisor.py         # 主 Agent：create_deep_agent + 2 个 AsyncSubAgent
│   ├── researcher.py         # 故意慢：sleep 25s，回显最后一条人类指令
│   └── slow_analyst.py       # 超慢：sleep 120s，专门用来演示 cancel
├── run_lifecycle_demo.py     # 9 轮对话 + 子线程取证
└── skills_demo/              # Skills 演示（不依赖 server）
    ├── skills/word-count-report/SKILL.md
    ├── docs/sample.md
    └── run_skills_demo.py
```

`langgraph.json`：

```json
{
  "dependencies": ["./"],
  "graphs": {
    "supervisor": "./graphs/supervisor.py:graph",
    "researcher": "./graphs/researcher.py:graph",
    "slow_analyst": "./graphs/slow_analyst.py:graph"
  },
  "env": "./.env"
}
```

**实测补充（课程没写清）**：`langgraph dev`（inmem 模式）**不会**替你安装 `dependencies`，它直接在当前 Python 环境里 import 三个 graph。启动日志只有 `Importing graph profiling ... graph_id=supervisor`，没有任何 pip 步骤。所以依赖要自己先装好：

```bash
uv venv --python 3.13 .venv
uv pip install "deepagents==0.7.10" langgraph langgraph-sdk langchain-openai "langgraph-cli[inmem]"
```

主 Agent 的关键三行：

```python
AsyncSubAgent(name="researcher", description="...", graph_id="researcher")  # 不写 url → ASGI
```

- `graph_id` 必须和 `langgraph.json` 里的键名完全一致；
- 不写 `url` → 走进程内 ASGI；写了 → 走远程 HTTP；
- **ASGI 传输要求主 Agent 通过 `ainvoke()` 等异步入口执行**，同步 `invoke()` 不行。

**ASGI 到底走没走？** 服务端日志里子任务创建那一行是：

```text
HTTP Request: POST http://api/threads "HTTP/1.1 200 OK"
```

注意 host 是 `api`，不是 `127.0.0.1:2024`——这就是进程内 ASGI 适配器的痕迹：请求还有方法、路径、正文，但没有经过网络。

---

## 4. 五把遥控器：返回什么、底层做什么

| 工具 | 入参 | 实测返回（原文） | 底层动作 |
|---|---|---|---|
| `start_async_task` | `description`, `subagent_type` | `Launched async subagent. task_id: 01a231c0-8d49-...` | 新建 thread + run，`task_id` 就是子线程 thread_id |
| `check_async_task` | `task_id` | 运行中：`{"status": "running", "thread_id": "..."}`；成功：多一个 `result` | 读 run 状态；只有 success 才去读 thread state 拿结果 |
| `update_async_task` | `task_id`, `message` | `Updated async subagent. task_id: ...` | **同一 thread** 新建 run，`multitask_strategy="interrupt"` |
| `cancel_async_task` | `task_id` | `Cancelled async subagent task: ...` | `runs.cancel()`，本地任务标记 `cancelled` |
| `list_async_tasks` | `status_filter`（可选） | `2 tracked task(s):` + 每行 `task_id / agent / status` | 终态读缓存，非终态查服务端（异步实现并发查） |

源码位置：`deepagents/middleware/async_subagents.py` 的 `_build_start_tool` / `_build_check_tool` / `_build_update_tool` / `_build_cancel_tool` / `_build_list_tasks_tool`。

两个容易误解的点，源码写得很清楚：

1. `check` 在运行中**只回状态和 thread_id**，不提供步骤级进展，也不给 ETA。要进度就得自己做状态接口。
2. `update` 不是「往队列里塞一句话」，而是 `multitask_strategy="interrupt"`：**打断当前 run，再在同一个 thread 上起一个新 run**。子 Agent 带着完整历史继续跑，`task_id` 不变、`run_id` 变。

---

## 5. 一次完整生命周期：9 轮对话的真实数据

`run_lifecycle_demo.py` 在同一个 parent thread 上和 supervisor 对话 9 轮（模型：`deepseek-v4.1-flash`）：

| # | 我发的指令 | 模型调的工具 | 耗时 | 该轮结束时任务状态 |
|---|---|---|---|---|
| 1 | 交给 researcher 后台处理，拿到 ID 就告诉我 | `start_async_task` | **2.31 s** | researcher: running |
| 2 | 这个任务现在什么状态？ | `check_async_task` | 2.55 s | running |
| 3 | 追加约束：写成 3 条 bullet | `update_async_task` | 2.66 s | running（新 run） |
| 4 | 再并行开一个 slow_analyst 任务 | `start_async_task` | 3.47 s | researcher + slow 均 running |
| 5 | 列出所有任务 | `list_async_tasks` | 2.62 s | 2 个 running |
| 6 | 取消 slow_analyst | `cancel_async_task` | 2.70 s | slow: **cancelled**（本地） |
| 6b | 再列一次看看状态 | `list_async_tasks` | 1.86 s | slow: **cancelled**（缓存） |
| 6c | 单独查服务端状态 | `check_async_task` | 2.58 s | slow: **interrupted**（服务端） |
| 7 | researcher 完成了吗？给结果 | `check_async_task` | 3.59 s | researcher: **success** |

子线程的真实时间线（UTC，取自 `runs.list`）：

```text
researcher thread 01a231c0-8d49-71cd-9aff-cef56071e372
  run#1  created 13:17:12.443  → interrupted 13:17:17.837   ← 被 update 打断（只跑了 5.4 s）
  run#2  created 13:17:17.766  → success     13:17:42.963   ← 同 thread 续跑，25.2 s
  消息： [human] 总结 async subagent 的 3 个关键行为
         [human] 追加约束：完成时把答案写成 3 条 bullet（每条一行，简洁明了）
         [ai]    [researcher finished after 25s] latest_instruction: 追加约束：...

slow_analyst thread 01a231c0-adaf-758d-8429-deb8dcdbce7a
  run#1  created 13:17:20.732  → interrupted 13:17:26.519   ← 被 cancel 终止（5.8 s）
  消息： [human] 做一次很慢的长分析 ...
```

**这就是「续跑」的硬证据**：不是新任务，是同一个 thread 上的第二个 run；新指令和原指令都在消息历史里，最终输出回显的是**新指令**。

---

## 6. 两个反直觉发现

### 6.1 update 是「打断 + 重跑」，不是「发消息」

我原来的想象：追加指令 = 往子 Agent 的收件箱塞一张纸条，它跑完当前步骤再看。
实际：`update_async_task` 直接 `runs.create(..., multitask_strategy="interrupt")`——旧 run 立刻变成 `interrupted`，新 run 从同一个 thread 的完整历史重新开始。

实测数字：旧 run 只活了 **5.4 秒**（25 秒 sleep 都没睡完），新 run 从头跑了 **25.2 秒**。
所以「追加约束」的代价是**重跑**，不是「增量」。如果子任务很贵（比如已经搜了 20 次），update 会让这些工作白费——这一点课程没明说，但源码和 run 列表都摆在那。

### 6.2 list 的 `cancelled` 是本地缓存，check 才是服务端

第 6b 轮 `list_async_tasks` 返回：

```text
- task_id: 01a231c0-adaf-...  agent: slow_analyst  status: cancelled
```

第 6c 轮 `check_async_task` 返回：

```json
{"status": "interrupted", "thread_id": "01a231c0-adaf-..."}
```

为什么不一样？源码里 `_fetch_live_status` 对**终态**（`cancelled/success/error/timeout/interrupted`）直接返回缓存，不再查服务端；而 `cancel_async_task` 只把本地任务写成 `cancelled`，服务端 `runs.cancel()` 的结果是 run status = `interrupted`。

更有意思的是模型的表现：它在 6c 的回答里写「本地列表里显示为 cancelled，两者一致」——**工具返回的两个词明明不一样，它自己圆过去了**。这条我记进验收规矩：**看工具返回原文，不看模型转述**。

---

## 7. 任务元数据为什么单独一个 channel

主 Agent 的 state 里有一个 `async_tasks` 通道，独立于 `messages`：

```text
async_tasks[task_id] = {agent_name, thread_id, run_id, status,
                        created_at, last_checked_at, last_updated_at}
```

课程的解释是：Deep Agents 上下文逼近上限会**自动压缩消息历史**，如果 task_id 只活在某条 ToolMessage 里，压缩后就丢了——主 Agent 会瞬间「忘了」自己派出去的所有任务，再也无法 check / cancel。

这和我 ch03 学的虚拟文件系统、ch04 的 TodoList 是同一套设计哲学：**会被截断的放消息历史，必须长存的进 state channel**。

我的实测里，9 轮对话后 parent state 的 `async_tasks` 仍然完整（两个任务、最终状态 success / interrupted），而消息已经很长了——这就是独立通道的价值。

---

## 8. ASGI vs HTTP，以及三种拓扑

| 传输 | 路径 | 何时用 |
|---|---|---|
| ASGI | SDK → 进程内 ASGI 适配器 → Agent Server 应用 | 同部署，推荐起手式 |
| HTTP | SDK → 网络 → Uvicorn → Agent Server | 子 Agent 独立扩缩容 / 不同资源画像 / 另一个团队维护 |

| 拓扑 | 形态 | 推荐场景 |
|---|---|---|
| 单部署 | 所有 Agent 同部署，全 ASGI | 绝大多数项目的起点 |
| 拆分部署 | 主 Agent 一台、子 Agent 一台，全 HTTP | 资源画像或扩缩容策略差异大 |
| 混合 | 一部分 ASGI，一部分 HTTP | 少数特殊子 Agent 单独扩 |

起手式建议：**先单部署 + ASGI，等遇到具体的扩缩容/团队边界问题再拆。**

---

## 9. 踩坑与排查（实测 + 预防清单）

标「实测」的是这次真撞到的；标「预防」的是读源码/文档后确认需要提前防的，本次没翻车。

| 现象 | 原因 | 处理 | 类型 |
|---|---|---|---|
| `langgraph dev` 不装 `dependencies` | dev（inmem）用当前 Python 环境 import graph | 启动日志只有 `Importing graph ...`，没有 pip；先自己 `uv pip install` | 实测 |
| `cancel` 后状态不立刻变 | 服务端取消异步生效；本地先写 `cancelled` | 用 `check_async_task` 查服务端；`list` 对终态走缓存，**不能拿它证明服务端已停** | 实测 |
| 首轮就立刻 `check`，异步退化成伪同步 | 模型不听话 | 在 supervisor 的 system_prompt 里写死「start 后立刻交还控制权，不要主动 check」；本次 9 轮 0 违规 | 预防 |
| 任务 ID 被截断 | 模型缩写 UUID | 提示词要求完整 ID；后续用户消息也带上完整 ID，双保险 | 预防 |
| 子任务一直 running | worker 槽位被打满 | `--n-jobs-per-worker` 调大；本次设 6，日志 `available=6 max=6` | 预防 |
| ASGI 下 `invoke()` 报错 | ASGI 需要异步入口 | 用 `ainvoke()` / SDK 的 async 客户端 | 预防 |

---

## 10. Skills 是什么：一个目录 + 一份 SKILL.md

```text
skills/
└── word-count-report/
    ├── SKILL.md              # 必需：YAML frontmatter + Markdown 正文
    ├── scripts/              # 可选：可执行脚本
    ├── references/           # 可选：详细参考文档
    └── assets/               # 可选：模板、数据、schema
```

`SKILL.md` 两段式：

| 部分 | 内容 | 何时进上下文 |
|---|---|---|
| YAML frontmatter | `name`（必须与目录名一致）、`description`（≤1024 字符）、可选 license / compatibility / metadata / allowed-tools | **启动时**，作为「门牌」 |
| Markdown body | 步骤化指令、模板、边界处理 | Agent 判断相关后 `read_file` 才进 |

`description` 是最重要的字段——它是 Agent 选择技能的主要依据。好 vs 差：

```yaml
# ✅ 具体、带触发条件
description: 当用户要求统计某个文本文件的字数、行数或词数，并生成一份结构化简报时使用此技能。触发场景：字数统计、文本统计、生成字数简报、文本概览。

# ❌ 模糊、没有触发信号
description: 处理各种文本相关任务。
```

差的 description 会造成两种问题：该用时匹配不到（漏召回）、不该用时被错误触发（误召回）。

---

## 11. Progressive Disclosure：我抓了 6 次模型调用

### 11.1 三级加载

| 层级 | 加载内容 | 加载时机 | 处理者 |
|---|---|---|---|
| L1 Metadata | name + description + 文件路径 | Agent 启动时 | `SkillsMiddleware` 扫描 |
| L2 Instructions | `SKILL.md` 正文 | Agent 判断相关后调 `read_file` | LLM 决策 |
| L3 Resources | `scripts/`、`references/`、`assets/` | 指令引用到某个文件时 | LLM 决策 |

### 11.2 实测：门牌先到，正文后到

我用一个 callback（`on_chat_model_start`）记录**每次模型调用实际收到的消息**，两轮对话共 6 次调用：

| 调用 | 系统提示词有门牌？ | 系统提示词有正文？ | 整个请求里有正文？ | 已发生的工具调用 |
|---|---|---|---|---|
| 1 | ✅ | ❌ | ❌ | — |
| 2 | ✅ | ❌ | ❌ | `ls` |
| 3 | ✅ | ❌ | ❌ | `ls` |
| 4 | ✅ | ❌ | **✅** | `ls`, `read_file` |
| 5 | ✅ | ❌ | ✅ | `ls`, `read_file`, `text_stats`, `read_file` |
| 6 | ✅ | ❌ | ✅ | `..., write_file` |

- 系统提示词总长 **2,121 字符**，其中技能区 **490 字符**——只有 name、description 和一句 `Read /skills/word-count-report/SKILL.md for full instructions`；
- 前 3 次调用（第 1 轮全部 + 第 2 轮第一次决策）里，**正文一个字都没出现**；
- 第 4 次调用是 `read_file` 返回**之后**的那一次，正文以 ToolMessage 的形式进入上下文；
- 正文**始终没有进系统提示词**——它是工具结果，不是提示词的一部分。

技能区原文（`system_prompt_skills_section`，490 字符）：

```text
## Skills System

You have access to a skills library that provides specialized capabilities and domain knowledge.

**Skills Skills**: `/skills/` (higher priority)

**Available Skills:**

- **word-count-report**: 当用户要求统计某个文本文件的字数、行数或词数，并生成一份结构化简报时使用此技能。触发场景：字数统计、文本统计、生成字数简报、文本概览。
  -> Read `/skills/word-count-report/SKILL.md` for full instructions
```

### 11.3 缓存边界（课程提醒，我确认了源码）

deepagents 0.7.10 里，如果 state 已经有 `skills_metadata`（包括空列表），`before_agent` 会跳过再次扫描。所以**同一 checkpoint 线程的下一轮不一定发现新增 Skill**；验证新发现要用新线程。

---

## 12. 技能执行：正文怎么变成 4 个工具调用

第 2 轮用户说「帮我统计 `/docs/sample.md` 的字数，并生成一份简报」。模型的完整动作序列：

```text
1. read_file("/skills/word-count-report/SKILL.md", limit=1000)   ← 推门
2. text_stats("/docs/sample.md")                                  ← 按步骤 1：不许自己数
3. read_file("/docs/sample.md", limit=5)                          ← 按步骤 2：取前 5 行摘录
4. write_file("/reports/word-count-report.md", content=...)       ← 按步骤 3：套模板
```

产物（`results/skills_report.md`）：

```markdown
# 字数简报：sample.md

- 行数：17
- 非空行：9
- 词数：44
- 字符数：398

## 开头摘录
# 异步任务的生命周期管理
...

## 结论
这份文本约 400 字符、44 词、17 行的短篇说明，适合作为概念速览或内部备忘使用。
```

我用**另一套独立实现**重新数了一遍（不复用 `text_stats` 的代码），17 / 9 / 44 / 398 四个数字全部一致。

**为什么这算「按指令执行」而不是「碰巧做对」**：`text_stats` 是我自定义的工具，模型不可能预先知道；SKILL.md 里写了「不要自己数、数字必须来自工具返回」，它就先调工具再写文件；模板里的四个字段顺序也和 SKILL.md 完全一致。

---

## 13. 三种后端、多源优先级、权限

| 后端 | 文件存哪 | 换 thread | 换实例/重启 |
|---|---|---|---|
| `StateBackend`（默认） | LangGraph state 的 `files` | ❌ | 看 checkpointer |
| `FilesystemBackend` | 真磁盘 `<root_dir>/<path>` | ✅ | ✅ |
| `StoreBackend` + Store | LangGraph BaseStore | ✅ | 看 Store 实现 |

- `skills=["/skills/"]` 是**路径列表**，每个路径指向「包含 Skill 子目录的父目录」；`/skills/myskill.md` 不符合目录扫描约定。
- `FilesystemBackend(root_dir=..., virtual_mode=True)`：虚拟路径 `/skills/...` 映射到 `<root_dir>/skills/...`；建议显式 `virtual_mode=True`，它会拦 `../` 越界。
- 多源同名 **last wins**：`skills=["/skills/shared/", "/skills/personal/"]` → 个人版覆盖共享版。
- 权限：`FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny"|"interrupt")`；`interrupt` 需要 checkpointer，写入前暂停等人审批。
- 子 Agent 继承：**通用子 Agent 自动继承**主 Agent 的 Skills；**自定义子 Agent 不继承**，要在定义时用 `skills=` 显式指定。但这不是文件访问隔离——共用 Backend 时它仍能读到别的目录。

---

## 14. Skills vs Memory vs Tools

|  | Skills | Memory（AGENTS.md） | Tools |
|---|---|---|---|
| 用途 | 按需加载的领域能力 | 启动时加载的持久上下文 | Agent 可调用的原子操作 |
| 加载时机 | Agent 判断相关才读 | 启动时 | 每轮都可用 |
| 格式 | 目录中的 `SKILL.md` | `AGENTS.md` | 绑定到 Agent 的函数 |
| 适用 | 任务专属、可能很大的指令集 | 始终相关的全局规范 | 需要执行操作 |

决策规则：

- **所有对话都需要的** → Memory（编码规范、语言偏好、项目架构）
- **特定任务才需要的专业指令** → Skills（文档查询流程、代码审查清单）
- **需要执行的原子操作** → Tools（搜索、读写文件、HTTP 请求）

Skills 和 Memory 其实是一个连续光谱：Agent 可以在工作过程中更新自己的 Skills，所以 Skills 也可以是「渐进式披露的记忆」。

---

## 15. 我这轮定的验收规矩

1. **异步演示不能只看「它说已派活」**：要拿三个时间点对齐——`start` 返回时刻、子线程 run 的 `created_at`、run 的 `updated_at`。本次 2.31 s vs 30.5 s，差 13 倍。
2. **update 要数 run 的个数**：同一 thread 出现 `interrupted` + `success` 两条 run，才证明是「打断 + 续跑」；只有一条 run 说明模型可能重开了一个新任务。
3. **cancel 要看服务端**：`list` 的 `cancelled` 是本地缓存，`check` 的 `interrupted` 才是服务端；两者不一致时以 `check` 为准。
4. **Skills 要抓「模型看到了什么」**：不能只看它最后做对了没有；用 callback 记录每次模型调用的 system prompt 和全部消息，才能证明正文是「按需」进来的。
5. **产物要独立复算**：简报里的数字用另一套代码重数一遍，对上了才算数。

---

## 16. 与课程原文的差异（可复现说明）

| 项 | 课程 | 本次 | 原因 |
|---|---|---|---|
| deepagents | 0.5.0 预览 / 示例按 0.7.10 核对 | **0.7.10** | 跟课程示例版本一致 |
| researcher sleep | 8 s | **25 s** | 8 s 可能被模型首轮延迟吃掉，25 s 才能稳定证明「首轮没等」 |
| 取消演示 | 无 | 新增 `slow_analyst`（120 s） | 需要一个足够长的任务才能在中途取消 |
| 取消后取证 | 排查表提了一句 | 新增 6b / 6c 两轮 | 把「本地缓存 vs 服务端」的差异变成可引用的日志 |
| 模型 | OpenAI / 硅基流动 | `deepseek-v4.1-flash`（本地号池） | 本机可用通道 |

---

## 17. 复现命令

```bash
# 1. 环境
cd ~/projects/task6-async
uv venv --python 3.13 .venv
uv pip install "deepagents==0.7.10" langgraph langgraph-sdk langchain-openai "langgraph-cli[inmem]"

# 2. 配置
cp .env.example .env      # 填 OPENAI_API_BASE / OPENAI_API_KEY / MODEL_NAME

# 3. 起服务（6 个 worker 槽位）
.venv/bin/langgraph dev --n-jobs-per-worker 6 --no-browser

# 4. 另一个终端：异步生命周期
.venv/bin/python run_lifecycle_demo.py

# 5. Skills 演示（不需要 server）
.venv/bin/python skills_demo/run_skills_demo.py
```

结果文件：

- `results/lifecycle_result.json`：9 轮对话全文、每轮 `async_tasks` 快照、子线程消息与 run 列表
- `results/lifecycle_run.txt`：终端原始输出
- `results/skills_result.json`：6 次模型调用的 spy 记录、系统提示词技能区、7 条断言
- `results/skills_report.md`：技能执行产出的简报

---

## 18. 小结

1. **异步子 Agent 解决的是「主线程被占住」**：start 返回 task_id 就走，check / update / cancel / list 是遥控器。
2. **五把遥控器各有语义**：check 运行中只给状态；update 是「打断 + 同 thread 重跑」，task_id 不变、run_id 变；cancel 本地写 cancelled、服务端是 interrupted；list 对终态走缓存。
3. **任务元数据必须独立 channel**：消息会被压缩，任务不能丢。
4. **单部署 + ASGI 是起手式**：不写 `url` 就是进程内调用，日志里 host 是 `api` 不是 `127.0.0.1`。
5. **Skills 是「门牌 + 房间」**：启动只挂 490 字符的门牌，正文按需 `read_file`；我抓的 6 次调用里，前 3 次正文一个字都没出现。
6. **description 决定命中率**：写具体触发条件，不写「处理各种任务」。
7. **给 Agent 写 SKILL.md 要步骤化**：编号步骤 + 固定模板 + 边界处理，它才能一步不差地执行；散文式描述会自由发挥。
