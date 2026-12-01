# DeepAgents in Action · ch05 子 Agent 与上下文隔离（单篇笔记）

> 环境：WSL2 Ubuntu 26.04.1 ｜ deepagents **0.7.8** / langchain **1.4.3** / Python 3.13.18
> 模型：`deepseek-v4.1-flash`（经本地 hub 端点，OpenAI 兼容）
> 搜索：Tavily（正文截断 600 字符，20s 超时 × 3 次重试）
> 数据：本仓库 `agent-learning/experiments/ch05/*.json`，全部为本地真实运行，无手写数字
> 打卡对应：Task5 ① 两个职责不同的子 Agent ② `task()` 委派 + 亲眼看到隔离 ③ 用一段话说明隔离方式

---

## 0. 一句话结论

**子 Agent 不是「更聪明的 Agent」，是一道上下文防火墙**：输入侧只递给它一条任务说明（`HumanMessage(description)`），输出侧只取它最后一句文本（`ToolMessage(content)`）；文件不经过这两扇门，走 state 合并——所以「消息隔离」和「文件共享」能同时成立。

---

## 1. 为什么需要子 Agent：先用一次真实运行算账

### 1.1 两组账

Task5 的流水线跑完（231.8 秒），同一个进程里有两套完全不同的记录：

| 口径 | 数量 |
|---|---|
| 整棵调用树里真实发生的工具调用 | **23 次** |
| 主 Agent 的 `messages` 里出现的工具结果 | **7 条**（4 次 `write_todos` + 3 次 `task`） |
| 子 Agent 内部做过、主上下文看不到的调用 | **16 次**（9 次搜索 + 1 次 `ls` + 3 次 `read_file` + 3 次 `write_file`） |
| 主 Agent 上下文总字符 | **3,267** |
| 三个中间文件总字符 | **23,360**（raw 15,776 / analysis 5,557 / report 2,027） |

主 Agent 全程只看到 16 条消息，三条产物文件的正文一次都没进过它的上下文——它只知道路径和摘要。

### 1.2 课程里那句话的实证

课程说「子 Agent 的中间过程默认不进主 Agent 上下文」。这不是"默认行为"这么轻描淡写，而是**框架硬编码的剪切**：子 Agent 返回时，只有最后一条有文本的 AI 消息被包装成 `ToolMessage`，其余消息全部丢掉。下一节直接看源码。

---

## 2. 机制：源码里的两扇门

以下都来自本机 `deepagents==0.7.8` 的 `deepagents/middleware/subagents.py`。

### 2.1 输入侧：子 Agent 看到什么

```python
def _validate_and_prepare_state(subagent_type, description, runtime):
    subagent_state = {k: v for k, v in runtime.state.items() if k not in _EXCLUDED_STATE_KEYS}
    subagent_state = {k: v for k, v in subagent_state.items() if k not in private_state_keys}
    subagent_state["messages"] = [HumanMessage(content=description)]
    return subagent, subagent_state
```

两件事同时发生：

1. 主 state 里除了 `messages`/`todos`/`structured_response` 之外的键（**包括 `files`**）原样带进子 Agent；
2. `messages` 被**整条替换**成一条 `HumanMessage(description)`——主对话历史、主 Agent 的 system prompt、之前的工具结果，子 Agent 一概看不到。

### 2.2 输出侧：主 Agent 收到什么

```python
_EXCLUDED_STATE_KEYS = {"messages", "todos", "structured_response"}

state_update = {k: v for k, v in result.items() if k not in _EXCLUDED_STATE_KEYS and k not in private_state_keys}

content = ""
for msg in reversed(result["messages"]):
    if isinstance(msg, AIMessage):
        text = msg.text.rstrip() if msg.text else ""
        if text:
            content = text
            break

return Command(update={**state_update, "messages": [ToolMessage(content, tool_call_id=...)]})
```

- **文件**（`files`）在 `state_update` 里 → 合并回主 state → **共享**；
- **消息**只取最后一条非空 AI 文本 → 中间记录 → **丢弃**；
- **`todos` 被显式排除** → 子 Agent 的清单**不回传**。

### 2.3 官方默认提示词的原话

`DEFAULT_SUBAGENT_PROMPT` 写得很直白：

> The calling agent only sees your final assistant message, not your intermediate work, tool results, or status tracking. Ensure your final response contains the complete answer.

这句话解释了为什么「子 Agent 的 system_prompt 要写清输出格式和字数」——**它最后那句话就是它交的全部作业**。

### 2.4 一张图

```
主 Agent state: { messages: [...], files: {...}, todos: [...] }
        │
        │  task(description="...", subagent_type="collector")
        ▼
   ┌─ 输入侧剪切 ─────────────────────────────┐
   │ messages := [HumanMessage(description)]   │   ← 主历史全丢
   │ files    := 原样带入                       │   ← 文件共享
   │ todos    := 剥掉                           │   ← 清单隔离
   └───────────────────────────────────────────┘
        │
        ▼  子 Agent 在独立上下文里跑 N 轮工具
        │
   ┌─ 输出侧剪切 ─────────────────────────────┐
   │ messages := [ToolMessage(最后一条AI文本)]  │   ← 中间记录全丢
   │ files    := 合并回主 state                 │   ← 文件共享
   │ todos    := 丢弃                           │   ← 清单隔离
   └───────────────────────────────────────────┘
        │
        ▼
主 Agent state: { messages: [..., ToolMessage], files: {...更新}, todos: [...] }
```

---

## 3. 实验 1：六条继承规则（零 token 探针）

### 3.1 探针怎么做的

`01_probe_subagent.py` 用一个 `CaptureModel`（继承 `BaseChatModel`，按剧本返回消息）冒充模型，捕获两样东西：

- 每次 `bind_tools` 收到的**工具名清单** → 回答「给了模型哪些工具」；
- 每次 `_generate` 收到的 **system 文本**和**输入消息类型** → 回答「它看到了什么提示词、什么历史」。

零 token、零网络，结果完全可复现。

### 3.2 六条结论

| # | 规则 | 实测结果 |
|---|---|---|
| A | 不传 `subagents` 也有 `task` 工具 | ✅ `task` 存在，描述里只有 `general-purpose` |
| B | 显式 `subagents` 会逐个进 `task` 描述 | ✅ 4 个（general-purpose + collector + analyst + writer），描述文本也在 |
| C | `system_prompt` **不继承** | ✅ 主 1,425 字符含 `MAIN-MARK`；collector 只有 51 字符，含 `COLLECTOR-MARK`，不含 `MAIN-MARK` |
| D | `tools` 显式指定**完全替换**，不指定则继承 | ✅ 见下表 |
| E | `TodoListMiddleware` **不继承** | ✅ 主有 `write_todos`，三个子 Agent 全都没有 |
| F | 子 Agent 看不到主对话历史 | ✅ 首次输入只有 `['system', 'human']`，human 就是 description 原文 |

### 3.3 D 的细节（这张表最容易记错）

主 Agent 传了 `tools=[internet_search, send_email]`，三个子 Agent 各用不同写法：

| 子 Agent | 写法 | 实际绑定的工具 | 结论 |
|---|---|---|---|
| collector | `tools=[internet_search]` | 7 个默认文件工具 + `internet_search` | 显式指定 = 替换，**没有** `send_email` |
| analyst | 不写 `tools` | 7 个默认文件工具 + `internet_search` + `send_email` | 不指定 = 继承主 Agent 全部工具 |
| writer | `tools=[]` | 7 个默认文件工具 | 显式空 = 只剩默认文件工具 |

**注意 D 里 analyst 那行**：不写 `tools` 不是「没有工具」，是「继承主 Agent 的全部自定义工具」。真实项目里这意味着一个只该读文件的「分析师」会拿到搜索和发邮件的权限——最小权限原则必须靠**显式写 `tools=[]`** 来保证。

### 3.4 C 里那个 1,425 是怎么来的

主 Agent 的 system = 我写的 53 字符 + `TodoListMiddleware` 注入的 **1,372 字符**（和 ch04 实测一致）。子 Agent 的 51 字符 = 纯我写的，没有 Todo 那段——顺带证明了 Todo 的**提示词片段**也不继承。

---

## 4. 实验 2：收集 → 分析 → 写作 流水线

### 4.1 角色设计（三个子 Agent）

| 字段 | collector | analyst | writer |
|---|---|---|---|
| `name` | `collector` | `analyst` | `writer` |
| `description` | 从多个来源收集原始资料并写入 `/research/raw.md`。适合需要多次网络搜索、信息量大的资料收集任务。 | 读取 `/research/raw.md` 做结构化对比分析，提炼 3-5 个关键差异并写入 `/research/analysis.md`。适合资料已就位、需要提炼洞察的任务。 | 读取 `/research/analysis.md` 撰写 600-800 字结构化简报并写入 `/research/report.md`。适合分析已完成、需要成文的收尾任务。 |
| `system_prompt` | 资料收集员：最多 3 次搜索、只记事实、返回 ≤300 字 | 对比分析师：不重新搜索、只基于 raw.md、返回 ≤300 字 | 技术写手：不新增事实、600-800 字、返回 ≤80 字 |
| `tools` | `[internet_search]` | `[]` | `[]` |

`description` 的写法遵循课程建议：**写清「什么时候该用我」+「产物在哪」**，而不是「做研究」。

### 4.2 时间线（231.8 秒，23 次工具调用）

| 时刻 | 谁 | 动作 |
|---|---|---|
| 6.0s | 主 | `write_todos`：4 项清单，第 1 项 `in_progress` |
| 17.8s | 主 | `task(subagent_type="collector")` |
| 20.6s | collector | **并行**发 3 个 `internet_search`（四框架各一） |
| 30.1s | collector | `ls /research` 确认目录 |
| 32.0s | collector | 并行 3 个搜索（`max_results_n=6`，自己改的参数） |
| 38.5s | collector | 并行 3 个搜索 |
| 72.2s | collector | `write_file /research/raw.md`（15,776 字符） |
| 78.4s | 主 | `write_todos`：第 1 项 `completed`，第 2 项 `in_progress` |
| 86.5s | 主 | `task(subagent_type="analyst")` |
| 90.4s | analyst | `read_file raw.md`（全文） |
| 92.9s | analyst | `read_file raw.md offset=100 limit=80`（分页补读） |
| 155.0s | analyst | `write_file /research/analysis.md`（5,557 字符） |
| 166.7s | 主 | `write_todos`：前 2 项 `completed` |
| 184.6s | 主 | `task(subagent_type="writer")` |
| 185.3s | writer | `read_file analysis.md` |
| 215.6s | writer | `write_file /research/report.md`（2,027 字符） |
| 226.8s | 主 | `write_todos`：全部 `completed` |
| 231.8s | 主 | 输出最终回复（445 字符） |

### 4.3 主 Agent 的上下文长什么样

16 条消息，工具结果只有 7 条：

```
human → ai(write_todos) → tool(write_todos) → ai(task) → tool(task)
      → ai(write_todos) → tool(write_todos) → ai(task) → tool(task)
      → ai(write_todos) → tool(write_todos) → ai(task) → tool(task)
      → ai(write_todos) → tool(write_todos) → ai(最终回复)
```

**没有一次 `internet_search`、`read_file`、`write_file`**。三个子 Agent 交回的三条 `task` 结果分别只有 628 / 472 / 194 字符。

### 4.4 三个值得记的观察

**观察 1：子 Agent 会在自己的上下文里并行。**
collector 在 20.6s 一次发出 3 个搜索、32.0s 又发 3 个——这是它自己的 `tool_calls` 并行，主 Agent 完全不知道，也不需要知道。

**观察 2：提示词约束不是硬保证。**
我给 collector 写的是「最多搜索 3 次」，它实际搜了 **9 次**，还自己把 `max_results_n` 从 4 改成 6、调了一次 `ls`。和 ch04 的结论一样：**提示词是建议，schema 才是硬约束**。要真正限流得上 `ToolCallLimitMiddleware`。

**观察 3：子 Agent 会自己分页读。**
analyst 先读全文，再用 `offset=100 limit=80` 补读——说明 `read_file` 对大文件有截断，子 Agent 会自己处理。这也是「中间过程不该进主上下文」的理由：这种翻页细节对主 Agent 毫无价值。

### 4.5 最终产物（report.md 摘要）

报告给出了四框架对比表 + 5 条关键差异 + 选型建议，还主动标注了资料缺口：

> 需要提醒的资料缺口：CrewAI 官方文档原文基本未取得，其 `DelegateWorkTool`、`AskQuestionTool`、manager 自动创建等结论主要来自二手来源与竞品文案，引用前建议再到官方文档核对一遍。

这个「诚实标注」是 writer 的 system_prompt 里没写的——它来自 analyst 在 `analysis.md` 里保留的 `[二手]` 标记，被 writer 继承了下来。**文件共享的意外好处：上游的谨慎能传给下游。**

---

## 5. 实验 3：隔离 / 共享的六个硬事实

`03_verify_isolation.py` 用剧本模型把行为写死，只让工具、中间件、后端真跑。案例用官方 notebook 的 A/B 缓存方案。

| # | 事实 | 证据 |
|---|---|---|
| A | 中间记录隔离 | 整棵树 7 次调用：`write_todos → task → lookup_case → lookup_case → write_todos → write_file → read_file`；主上下文工具结果只有 `['write_todos', 'task']`，**没有 `lookup_case`** |
| B | 只回最后一条文本 | `task` 的 ToolMessage = `"方案 B 满足约束，报告位于 /research/report.md。"`，不含 `[A] 实时汇总` 原始资料 |
| C | 文件共享 | 主 state 的 `files` 有 `/research/report.md`，96 字符，含 `[A]`/`[B]`/`[约束]`/`420`/`95` 全部标签 |
| D | 主动读才见正文 | 第一轮主上下文**没有**报告正文；第二轮 `read_file` 后才有，且报告每一行都能对上 |
| E | Todo 不回传 | 主 state 的 `todos` 只有主 Agent 自己写的 `"委派 cache-plan 研究"`，**没有**子 Agent 的 `"子任务A"` |
| F | 历史隔离 | 子 Agent 首次输入 `['system', 'human']`；system 含 `RESEARCHER-MARK`、不含 `MAIN-MARK` |

### 5.1 D 里发现的一个版本差异

官方 notebook 说 `read_file` 返回头是 `@@ lines 1-4 of 4 @@`；我们 0.7.8 实际返回的是**带行号的纯文本**：

```
1  [A] p95 420 ms，错误率 0.4%。
2  [B] p95 95 ms，错误率 0.6%。
3  [约束] p95 <150 ms；最多延迟5分钟；错误率 <1%。
4  结论：方案 B 满足约束。
```

所以第一版断言 `report_text in read_text` 直接失败——不是隔离没生效，是**格式变了**。改成「去掉行号后逐行匹配」才通过。

> 教训：跨版本复现官方断言时，先打印实际返回值再写断言，别照抄字符串。

### 5.2 E 的一个补充

子 Agent 自己**可以**有清单（我在它的 `middleware` 里显式加了 `TodoListMiddleware()`），它也确实调了 `write_todos`。但 `todos` 在 `_EXCLUDED_STATE_KEYS` 里，**回传时被丢掉**，所以主 state 的清单没被污染。

这就是「隔离模式下双方各自维护任务清单」的代码级解释。

---

## 6. 任务③：用一段话说明隔离方式

> 可以直接贴进打卡。

子 Agent 的隔离发生在**两扇门**上：**进门**时，框架把主 Agent 的 `messages` 整个替换成一条 `HumanMessage(description)`——所以主对话历史、主 Agent 的 system prompt、之前的工具结果，子 Agent 一概看不到；同时 `todos` 被剥掉，子 Agent 也不会继承主 Agent 的 `TodoListMiddleware`（要规划得在它自己的 `middleware` 里加）。**出门**时，框架只从子 Agent 的 `messages` 里倒着找最后一条有文本的 AI 消息，包装成一条 `ToolMessage` 交回主 Agent——中间那十几次搜索、读文件、写文件、翻页，全部留在子 Agent 自己的上下文里，随它一起销毁；`todos` 同样不回传。**唯一穿过这两扇门的是 `files`**：因为 `files` 不在排除名单里，子 Agent 写的文件会随 `state_update` 合并回主 state，主 Agent 能看到文件已存在、路径是什么，但**正文不会自动进上下文**，要它自己调 `read_file` 才会看到。所以准确的说法是：**消息上下文隔离，文件状态共享**——隔离不等于沙箱，子 Agent 照样能读写文件、调工具，只是它的工作过程不进主 Agent 的窗口。

---

## 7. 踩坑记录

### 7.1 502 不是模型挂了，是隧道断了

第一次跑流水线连报 `OpenAIAPIError: Error code: 502`，连「最小 deep agent + 一句 hi」都 502。排查顺序：

1. 纯 chat 请求（无工具、无 system）→ 200，说明 key 和模型名没问题；
2. 加长 prompt（6000 字符）→ 200，说明不是长度；
3. 加 tools（含复杂 `task` schema）→ 200，说明不是工具 schema；
4. 并发 1/2/3/4 → 全 200，说明不是限流；
5. `ss -ltn | grep 18788` → **端口根本没监听**。

根因：本地 hub 端点 `http://127.0.0.1:18788/v1` 靠 SSH 隧道转发到服务器 8788，隧道进程没了。WSL 的 `http_proxy` 指向 Clash，Clash 连不上后端就回 **502**——所以看起来像模型错误，实际是网络层。

修法：`ssh -N -L 18788:127.0.0.1:8788 aliyun-ecs`，再测 `curl /v1/models` 应返回 401（需要鉴权，说明链路通）。

> 教训：**502 先查链路，别急着换模型**。判断方法：同一时刻 `curl` 一个最小请求，如果也 502 且 `ss` 看不到端口，就是隧道/代理问题。

### 7.2 Tavily 会 60 秒超时

第一次跑到 `step 3` 后挂掉，异常是 `tavily.errors.TimeoutError: Request timed out after 60 seconds`。Tavily 默认超时 60s，WSL 到境外服务偶发 SSL 抖动。

修法：`client.search(..., timeout=20)` + 3 次重试（间隔 1.5/3/4.5s），最终失败返回 `{"error": ...}` 而不是抛异常——让子 Agent 少一条资料继续跑，而不是整条流水线崩掉。

### 7.3 `read_file` 的返回格式和官方 notebook 不一致

见 §5.1。断言要按实际格式写。

### 7.4 analyst 不写 `tools` 会继承主 Agent 的全部工具

见 §3.3。真实项目里这是权限泄漏，必须显式 `tools=[]`。

---

## 8. 最佳实践对照（课程 5 条 + 我的实测补充）

| 课程建议 | 我的实测 |
|---|---|
| 1. `description` 要具体 | ✅ 主 Agent 确实按描述路由：三次 `task` 的 `subagent_type` 全对，没有一次调错 |
| 2. `system_prompt` 要详细（含输出格式、字数） | ✅ 三条 `task` 返回分别是 628/472/194 字符，都是摘要，没有把原始资料倒回来 |
| 3. 工具集要精简 | ⚠️ 必须**显式**写 `tools=[]`；不写就是继承，不是「没有」 |
| 4. 不同子 Agent 用不同模型 | 未测（本次三个子 Agent 共用主模型）；字段本身可用，`model` 接受 `ChatOpenAI` 实例 |
| 5. 返回结果要精简 | ✅ 但也证明「提示词约束不是硬保证」：collector 被要求最多搜 3 次，实际搜了 9 次 |

### 8.1 我加的两条

- **子 Agent 也要显式 `tools=[]` 或最小集**：默认继承是隐式的，容易漏。
- **大产物走文件、不走返回**：raw.md 15,776 字符如果塞进 `task` 返回值，主上下文立刻膨胀 5 倍。让子 Agent 写文件、只回路径和摘要，才是隔离的正确用法。

---

## 9. 自测题（答不出来就回去重读）

1. 子 Agent 收到的 `messages` 里有几条消息？分别是什么？
2. `_EXCLUDED_STATE_KEYS` 是哪三个键？为什么 `files` 不在里面？
3. 子 Agent 写了文件，主 Agent 怎么知道？正文会自动进主上下文吗？
4. 不写 `tools` 字段，子 Agent 拿到的是「没有工具」还是「主 Agent 的全部工具」？
5. `system_prompt` 会继承吗？`skills` 呢？`middleware` 呢？
6. 主 Agent 有 `TodoListMiddleware`，子 Agent 会自动有 `write_todos` 吗？子 Agent 的 `todos` 会回传吗？
7. 子 Agent 内部调了 9 次搜索，主 Agent 的 `messages` 里能看到几次？为什么？
8. 官方 `DEFAULT_SUBAGENT_PROMPT` 里哪句话解释了「子 Agent 的 system_prompt 必须写清输出格式」？
9. 如果子 Agent 把 15,000 字符的原始资料直接返回，会发生什么？正确做法是什么？
10. 502 报错时，先查什么？（提示：不是模型）

---

## 附：复现方式

```bash
# 环境：WSL2，复用 research_deepagent 的 venv（deepagents 0.7.8）
cd "/mnt/d/AholicK study/项目/deepagents-notes/agent-learning/experiments/ch05"
PY=/home/aholick/projects/research_deepagent/.venv/bin/python

# ① 六条继承规则（零 token，不发网络请求）
$PY 01_probe_subagent.py

# ② 真实模型流水线（收集 → 分析 → 写作，约 4 分钟）
$PY 02_run_pipeline.py

# ③ 隔离/共享的六个硬事实（零 token，剧本模型）
$PY 03_verify_isolation.py
```

密钥从 `research_deepagent/.env` 读取（`OPENAI_API_KEY` / `OPENAI_API_BASE` / `TAVILY_API_KEY`），脚本里不落任何 key。

前置条件：本地 hub 端点 `127.0.0.1:18788` 必须在监听（SSH 隧道到服务器 8788），否则所有模型请求会得到 502。
