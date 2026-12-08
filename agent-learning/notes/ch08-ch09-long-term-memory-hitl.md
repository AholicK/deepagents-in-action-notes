# DeepAgents in Action · ch08–ch09 长期记忆与 Human-in-the-Loop（单篇笔记）

> 环境：WSL2 Ubuntu 26.04.1 ｜ Python 3.13.18 ｜ deepagents **0.7.15** / langchain **1.5.2** / langgraph **1.2.25** / langchain-core **1.9.2** / langchain-openai **1.8.8**
> 模型：`deepseek-v4.1-flash`（OpenAI 兼容端点，本机号池 `127.0.0.1:18788/v1`）
> 数据：本仓库 `agent-learning/experiments/ch08/results/`，全部为本地真实运行，无手写数字
> 打卡对应：Task7 ① 跨两轮对话验证记忆（第一轮写入 + Store 核对，第二轮全新 thread_id 复述）② `interrupt_on` 的 approve / edit / reject 三种决策 ③ 两轮对话记录、记忆说明、审批流程演示

---

## 0. 一句话结论

**记忆不是「模型记住了」，是「文件在 Store 里，下一次请求的 system prompt 里有」**。第一轮 3 次模型调用把偏好写进 Store（57 字符）；第二轮换一个全新 `thread_id`，系统提示词从 **5521 涨到 5566 字符**，多出来的 45 字符就是 `<agent_memory>` 段里的偏好原文。模型复述偏好时还先 `read_file` 读了一遍文件——它认的是文件，不是「记忆」。

**审批不是「弹个确认框」，是「图在 `after_model` 节点暂停、checkpoint 落盘、同一个 `thread_id` 恢复时重放」**。三种决策 15 条断言全绿：approve 删掉了真实文件（40 字节）、edit 把收件人从 `boss@example.com` 换成 `team@example.com` 并真的写进 outbox、reject 让文件原样保留且模型不重试。最反直觉的一条：**用错 `thread_id` 恢复不会报错，只会静默什么都不做**。

---

## 1. 实验环境与最小结构

| 项 | 版本 / 值 |
|---|---|
| deepagents | 0.7.15（教程 ch09 的核对版本） |
| langchain / langgraph | 1.5.2 / 1.2.25（教程写 1.4.3 / 1.2.13，API 向后兼容） |
| langchain-core / langchain-openai | 1.9.2 / 1.8.8 |
| 模型 | `deepseek-v4.1-flash`，OpenAI 兼容端点 |
| 存储 | `InMemoryStore`（跨 thread 有效，进程退出即丢）+ `InMemorySaver` |

```text
task7-memory-hitl/
├── .env                          # OPENAI_API_BASE / OPENAI_API_KEY / MODEL_NAME
├── common.py                     # 模型工厂 + 模型请求记录器 + 软断言 + 结果落盘
├── 01_memory_two_threads.py      # ch08 主实验：写入 → 核对 → 新线程加载 → 隔离
├── 03_hitl_three_decisions.py    # ch09 主实验：approve / edit / reject / 批量 / 错误 thread
├── 04_hitl_advanced.py           # ch09 进阶：when / respond / FilesystemPermission
├── sandbox/                      # 真删真写的目标目录（outbox.jsonl 是「发邮件」的落地证据）
└── results/                      # 三份原始 JSON + 终端日志
```

跑法（三个脚本都一样）：

```bash
cd ~/projects/task7-memory-hitl
set -a && . ./.env && set +a
.venv/bin/python 01_memory_two_threads.py
```

**为什么要写 `common.py` 里的 `RequestRecorder`**：课程反复强调「不要只看模型回复」。记忆有没有进系统提示词、工具到底执行没执行，唯一可信的证据是「发给模型的消息」和「工具返回原文」。这个记录器挂在 callback 上，每次模型调用都把 messages 存下来。

---

## 2. ch08：短期记忆与长期记忆的分界线

### 2.1 两种记忆，两套存储

| | 短期记忆 | 长期记忆 |
|---|---|---|
| 载体 | `Checkpointer`（`InMemorySaver`） | `Store`（`InMemoryStore`） |
| 作用域 | 单个 `thread_id` | 跨 thread，按 `namespace` 隔离 |
| 存什么 | 消息历史、State、StateBackend 里的文件 | 显式写入 `/memories/` 的文件 |
| 生命周期 | 进程退出即丢（生产用 PostgresSaver） | 进程退出即丢（生产用 PostgresStore） |
| 新对话能看到吗 | 不能 | 能，只要 namespace 相同 |

### 2.2 CompositeBackend 干的事：按路径前缀路由

```python
backend=CompositeBackend(
    default=StateBackend(),                      # 其他路径 → 跟着 thread 走
    routes={
        "/memories/": StoreBackend(              # /memories/ 开头 → 落 Store
            namespace=lambda rt: (rt.context.user_id, "memories"),
        ),
    },
)
```

对 Agent 来说操作完全一样，都是 `write_file` / `read_file` / `edit_file`，区别只在路径前缀。

**Store key 会去掉路由前缀**：Agent 可见路径是 `/memories/preferences.md`，Store 里的 key 是 `/preferences.md`，namespace 是 `("user-123", "memories")`。外部预填时写错成 `/memories/preferences.md`，`CompositeBackend` 返回时会再补一次前缀，变成 `/memories/memories/preferences.md`——这是课程特意警告的坑，我按「key 去掉前缀」写，一次就对。

### 2.3 四步验证（验收第①项）

同一个 `store`、同一个 agent，四个 thread：

| 轮次 | 用户 | thread | 模型调用 | system 里有偏好？ | StateBackend 文件 | 结果 |
|---|---|---|---|---|---|---|
| round1 写入 | user-123 | A（新） | 3 | 否（还没写） | `/notes.txt` | 偏好落 Store |
| round2 复述 | user-123 | B（全新） | 2 | **是**（5566 字符） | 无 | 准确复述 3 条偏好 |
| round3 隔离 | user-456 | C（全新） | 2 | 否（5521 字符） | 无 | 说「暂无记录」 |
| round4 短期对照 | user-123 | D（全新） | 3 | 是 | 无 | `/notes.txt` 读不到 |

**第 1 轮实际发生了什么**（transcript 原文）：

```text
ai    tool_calls=['read_file']            # 先读 /memories/preferences.md
tool  @@ lines 1-2 of 2 @@ # 用户偏好 暂无记录。
ai    tool_calls=['edit_file', 'write_file']   # 并行：改偏好 + 写 /notes.txt
tool  Successfully replaced 1 instance(s) of the string in '/memories/preferences.md'
tool  Updated file /notes.txt
ai    两件事都已完成：1. 偏好已记住……
```

**Store 核对**（不看模型回复，直接读 Store）：

```python
saved = store.get(("user-123", "memories"), "/preferences.md")
assert saved is not None
content = saved.value["content"]     # 57 字符
```

落盘原文：

```markdown
# 用户偏好
- 代码注释使用中文，变量名使用英文。
- 测试框架使用 pytest，不使用 unittest。
```

**第 2 轮**换全新 `thread_id`，问「我的代码偏好是什么？只列偏好」。模型先 `read_file` 读了一遍文件（虽然 system prompt 里已经有），然后逐条复述。两次模型调用：一次决定读文件，一次总结。

**第 3 轮**换 `user_id="user-456"`，同样的问题。模型读到的文件是 `# 用户偏好\n暂无记录。`，回复「目前没有记录任何代码偏好」。**同一个 agent 实例、同一个 Store，只因为 namespace 不同，看到的世界就不同**。

**第 4 轮**验证短期记忆的边界：第 1 轮写进 StateBackend 的 `/notes.txt`，在新 thread 里 `read_file` 返回 `Error: File '/notes.txt' not found`，`ls` 只看到 `['/memories/']`——新 thread 的虚拟文件系统里，只有 StoreBackend 路由出来的那个目录。

### 2.4 记忆注入的真实格式：`<agent_memory>`

这是课程没给、但最该看的东西。`memory=["/memories/preferences.md"]` 加载后，系统提示词末尾多了一段：

```text
<agent_memory>
/memories/preferences.md

# 用户偏好
- 代码注释使用中文，变量名使用英文。
- 测试框架使用 pytest，不使用 unittest。

</agent_memory>

<memory_guidelines>
    The above <agent_memory> was loaded in from files in your filesystem. As you learn from
    your interactions with the user, you can update these files...
</memory_guidelines>
```

两个要点：

1. **不是塞进你写的 `system_prompt` 参数**，是框架追加的独立段。你写的 system prompt 是第一个 text block，`<agent_memory>` 是第二个。
2. **`<memory_guidelines>` 是框架自带的写入建议**，但它只是「建议」，不会替你写。真正决定写不写、写哪里的是你自己的 `system_prompt` 约定。

### 2.5 模型会改写你的原文（「逐字保存」是幻觉）

用户原话：

> 记住我的偏好：代码注释用中文，变量名用英文；测试框架用 pytest，不用 unittest。

Store 里落盘：

> \- 代码注释**使用**中文，变量名**使用**英文。
> \- 测试框架**使用** pytest，**不**使用 unittest。

「用」变成了「使用」，条目被重排成列表，还多了一行空行。**提示词里写「逐字保存」并不能保证逐字**——模型是在「理解」之后重写。要真的逐字，得在工具参数层面约束（比如专用 `append_preference(raw_text)` 工具，不经过模型的措辞）。

这也解释了为什么验证必须看 Store：如果只看模型回复「已记住」，你会以为它原样保存了。

### 2.6 namespace 隔离的量化证据

同一份代码、同一个 Store，两个用户的系统提示词长度：

- `user-123`：**5566 字符**（含 45 字符的偏好段）
- `user-456`：**5521 字符**（只有「暂无记录」）

差值 45 字符 = `- 代码注释使用中文，变量名用英文。\n- 测试框架使用 pytest，不使用 unittest。` 这一段的净增量。**隔离不是靠提示词说「不要泄露」，是靠 namespace 让文件根本不在那里**。

### 2.7 一个容易忽略的边界

`memory=` 只负责「启动时加载」，**不负责创建文件**。如果 Store 里没有 `/preferences.md`，0.7.15 会跳过它，不报错、也不注入空段——模型会以为「没有记忆这回事」。所以初始化必须由应用代码做：

```python
store.put(namespace, "/preferences.md", create_file_data("# 用户偏好\n暂无记录。\n"))
```

`create_file_data` 会补上 `content / encoding / created_at / modified_at` 四个字段，别手写底层 JSON。

---

## 3. ch09：HITL 的四个部件

### 3.1 一条敏感请求的完整生命周期

以 approve 场景为例（`state.next=['HumanInTheLoopMiddleware.after_model']`，`n_messages=14`）：

1. 模型产出 `AIMessage(tool_calls=[delete_file(path="/sandbox/approve_me.txt")])`
2. `HumanInTheLoopMiddleware.after_model` 发现这个工具在 `interrupt_on` 里 → 调 `interrupt(value)`
3. `interrupt()` 抛特殊异常 → 图暂停 → Checkpointer 把「当前状态 + 下一步节点 + 待恢复中断」写盘
4. `invoke()` 返回 `result.interrupts`（v2 格式）或 `result["__interrupt__"]`（默认格式）
5. 人类看 `interrupt.value`，给 `Command(resume={"decisions": [...]})`
6. 同一个 `thread_id` 恢复 → 节点**从头重放** → `interrupt()` 直接返回恢复值 → 工具执行
7. 工具返回 `ToolMessage` → 模型继续

第 6 步的「从头重放」是理解一切坑的钥匙：`interrupt()` 之前的代码会再跑一次。

### 3.2 `interrupt.value` 的真实结构（0.7.15 实测）

```json
{
  "action_requests": [
    {
      "name": "delete_file",
      "args": {"path": "/sandbox/approve_me.txt"},
      "description": "Tool execution requires approval\n\nTool: delete_file\nArgs: {'path': '/sandbox/approve_me.txt'}"
    }
  ],
  "review_configs": [
    {"action_name": "delete_file", "allowed_decisions": ["approve", "edit", "reject"]}
  ]
}
```

三个实测细节：

1. **字段名是 `args`，不是 `arguments`**。教程说两个都可能（文档示例用 `arguments`，LangChain 标准中间件用 `args`），我这一版实测是 `args`。兼容写法：`action.get("arguments", action.get("args", {}))`。
2. `description` 不是给人看的说明，是框架拼的固定文本，里面重复了一遍 args。
3. `review_configs` 是**列表**，按 action 顺序一一对应；`allowed_decisions` 就是你配的那个列表。

### 3.3 三种决策的实测（验收第②项）

| 决策 | 中断动作 | 人类给的决策 | 真实副作用（可验证） | 模型恢复后说了什么 |
|---|---|---|---|---|
| **approve** | `delete_file(/sandbox/approve_me.txt)` | `{"type":"approve"}` | 文件真的被删（40 字节，`exists=False`） | 「已删除」（并吐槽 ls/glob 列不出文件） |
| **edit** | `send_email(to="boss@example.com", subject="Task7 周报")` | `{"type":"edit","edited_action":{"name":"send_email","args":{"to":"team@example.com",...}}}` | outbox.jsonl 里 to 是 `team@example.com`，subject 原样 | 主动指出「我提交的是 boss@，实际发给了 team@」 |
| **reject** | `delete_file(/sandbox/important.txt)` | `{"type":"reject","message":"这是重要文件……请建议改为归档"}` | 文件仍在（`exists=True`），工具日志为空 | 「已按你的反馈停止删除，没有重试」+ 给出归档三步方案 |

**edit 之后模型收到的 ToolMessage 是框架自动改写的**，原文：

```text
Note: a human reviewer replaced this tool call before it ran. The call recorded in your message
is the one you produced, not the one that executed. This was intentional and authorized.
Do not re-issue ...
```

这句话很关键：模型知道「我原本要发给 boss@，被人类改了」。所以它恢复后会主动向你确认，而不是假装自己本来就要发给 team@。

**reject 的 message 决定模型下一步**。我写的是「不要重试，请建议改为归档」，模型就真的没重试，还给了三步归档方案。如果 message 留空，默认反馈只会说「工具没执行，不要重复调用」，模型就只会停在那里。

### 3.4 批量：两个 action 打包进一次中断

用户说「同一条回复里同时做两件事」，模型真的并行发出了 `delete_file` + `send_email`，`action_requests` 长度 = 2，一次中断。

决策必须**按顺序**给：

```python
decisions = [
    {"type": "approve"},                                          # 对应 delete_file
    {"type": "reject", "message": "用户拒绝发送这封邮件，不要重试。"},  # 对应 send_email
]
```

结果：`batch_me.txt` 被删（37 字节），outbox 里没有「通知」这封邮件，模型准确说明「1 成功 2 被拒」。

**踩坑**：第一次跑时模型只发起了 1 个工具调用，我按 2 个给了决策，中间件直接抛 `ValueError: Number of human decisions (2) does not match number of hanging tool calls (1)`。所以决策数量必须**按实际 `action_requests` 长度生成**，不能写死。

### 3.5 错误 `thread_id`：静默失败，不报错

这是本次最值得写的一条。我故意用另一个 thread 发 `Command(resume=...)`：

```python
result = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}),
                      {"configurable": {"thread_id": other_thread_id}})
```

实测结果：**没有异常，返回空回复，文件还在**。

```json
{"resume_on_other_thread": "no exception", "other_thread_reply": "", "file_still_exists": true}
```

课程说「必须使用相同的 thread_id」，但没说用错会怎样。实测是**静默无效**——这比报错更危险，因为你在生产里会以为「恢复成功了」，实际上什么都没发生，审批还挂在原来的 thread 上。

**防御写法**：恢复前先 `agent.get_state(config)` 看 `snapshot.interrupts` 是否非空；恢复后再查一次，确认 `interrupts` 清空、`next` 变了。

### 3.6 `when` 条件中断：只拦真正该拦的

```python
def outside_workspace(request: ToolCallRequest) -> bool:
    path = request.tool_call["args"].get("path", "")
    if not isinstance(path, str) or not path.startswith("/"):
        return True
    return not os.path.normpath(path).startswith("/workspace/")

interrupt_on={"save_note": {"allowed_decisions": ["approve","edit","reject"], "when": outside_workspace}}
```

三个实测：

| 场景 | 路径 | 结果 |
|---|---|---|
| A0 模型自己拒绝 | `/etc/passwd` | **没调工具、没中断**，模型直接说「这个操作我不能执行」 |
| A1 工作区内 | `/workspace/ok.txt` | 不中断，直接写入（`paused=False`） |
| A2 工作区外 | `/archive/secret.txt` | 中断，`action_names=['save_note']`，approve 后执行 |

A0 是个重要认知：**`interrupt_on` 不是唯一防线**。模型自身的安全对齐会先挡掉一部分明显危险的操作（写系统文件、删根目录）。两层防线是叠加的，不是替代的——不能因为配了 HITL 就以为模型什么都会去调。

### 3.7 `respond`：人类当工具结果

`ask_user` 是「本来就该问人」的工具，配置 `allowed_decisions: ["respond"]`。实测模型连续问了 3 轮：

| 轮 | 模型的问题 | 人类 respond |
|---|---|---|
| 0 | 「这次旅行的大致预算是多少？」 | 预算 5000 元。 |
| 1 | 「还需要确认：几天？几个人？」 | 两个人。 |
| 2 | 「最后还差：计划玩几天？」 | 三天。 |

最终回复：「信息齐了：2 人 · 3 天 · 总预算 5000 元」。**三次 respond 的 message 都作为成功的工具结果进入了上下文**。

注意区别：`respond` 是「人类亲自给工具结果」，不是「软拒绝」。如果意图是「不要执行删除/发送」，必须用 `reject`；用 `respond` 会让模型以为工具成功了。

### 3.8 `FilesystemPermission(mode="interrupt")`

内置 `write_file` 也能触发同款中断：

```python
permissions=[FilesystemPermission(operations=["write"], paths=["/secrets/**"], mode="interrupt")]
```

实测：写 `/secrets/token.txt` → 中断（`action_names=['write_file']`）→ approve → `state.files` 里出现 `/secrets/token.txt`。

和 `interrupt_on` 的关系：文件权限中断会**合并**进同一次人工审查。`interrupt_on` 管自定义工具，`permissions` 管内置文件工具和真实路径边界，两者互补。

---

## 4. 硬结论表（实测，非转述）

| # | 结论 | 证据 |
|---|---|---|
| 1 | 长期记忆的判据是「新 `thread_id` 的 system prompt 里有偏好原文」，不是模型说「我记得」 | round2 `system_has_pref=True`，5566 字符 |
| 2 | `memory=` 只加载、不创建；文件不存在会被静默跳过 | 0.7.15 行为 + 预置 `create_file_data` 才生效 |
| 3 | 注入格式是独立的 `<agent_memory>` 段 + `<memory_guidelines>`，追加在你写的 system prompt 之后 | round2 `system_full` 原文 |
| 4 | 模型会改写偏好措辞（「用」→「使用」），逐字保存需要工具层约束 | Store 57 字符 vs 用户原话 |
| 5 | namespace 隔离是「文件不在那里」，不是「提示词要求别说」 | 两用户 system 差 45 字符，user-456 读到「暂无记录」 |
| 6 | StateBackend 文件不跨 thread：新 thread `read_file` 报 `File not found`，`ls` 只剩 `/memories/` | round4 transcript |
| 7 | `interrupt.value` 字段是 `action_requests[].args` + `review_configs[]`（0.7.15） | 03 JSON 原文 |
| 8 | `edit` 后框架会给模型注入「human reviewer replaced this tool call」的 ToolMessage | 03 edit transcript |
| 9 | 决策数量必须等于 `action_requests` 长度，否则 `ValueError` | 03 首次运行报错原文 |
| 10 | 用错 `thread_id` 恢复：不报错、不执行、静默无操作 | `resume_on_other_thread="no exception"`，文件仍在 |
| 11 | 模型自身的安全对齐会先拦掉一部分危险操作，`interrupt_on` 是第二道防线 | A0：`/etc/passwd` 没调工具、没中断 |
| 12 | 内置 `ls/glob` 看的是虚拟文件系统，自定义工具读的是真实磁盘 | approve case：模型 5 轮 `ls/glob` 全空，`read_demo_file` 才读到 |

---

## 5. 踩坑记录

1. **路径归一化**：模型会把 `approve_me.txt` 写成 `/sandbox/approve_me.txt`。`Path(SANDBOX) / "/sandbox/x"` 在 Python 里会**丢掉前缀变成绝对路径** `/sandbox/x`，直接逃出沙箱。必须先 strip 掉 `/sandbox/`、`sandbox/`、`/` 再拼接，最后 `resolve()` 校验父目录。
2. **决策数量写死**：批量场景模型可能只发 1 个工具调用，按 2 个给决策直接 `ValueError`。要按 `len(action_requests)` 动态生成。
3. **记录器截断导致误判**：第一次跑 01 时我把 messages 截断到 4000 字符，系统提示词 5566 字符被切掉尾部，`system_has_pref=False` 误报「记忆没加载」。**证据链工具的容量必须大于被测对象**。
4. **模型改写偏好**：见 2.5。断言要按关键词拆（「代码注释」「中文」「pytest」），不能按整句子串。
5. **`/etc/passwd` 被模型拒绝**：想演示 `when` 拦截，结果模型自己拒绝了，压根没进中断。换成 `/archive/secret.txt` 才测到谓词。
6. **`version="v2"`**：0.7.15 + langgraph 1.2.25 支持 `invoke(..., version="v2")`，返回 `result.interrupts` / `result.value`；不支持时退回默认字典格式的 `result["__interrupt__"]`。代码里做了 try/except 兼容。

---

## 6. 验收材料对照

| 验收项 | 证据文件 | 关键数字 |
|---|---|---|
| ① 第一轮「记住偏好」+ Store 核对 | `results/01_memory_two_threads.json` → `store.user-123.values` | 57 字符，含 3 条偏好 |
| ① 第二轮全新 thread_id 复述 | 同上 → `rounds[label=round2-recall]` | 2 次模型调用，system 5566 字符，回复 3 条偏好 |
| ① 记忆说明（谁能看到） | 同上 → `rounds[label=round3-other-user]` | user-456 system 5521 字符，回复「暂无记录」 |
| ② approve | `results/03_hitl_three_decisions.json` → `cases[case=approve]` | 文件删除 40B，`exists=False` |
| ② edit | 同上 → `cases[case=edit]` + `outbox[0]` | 收件人 boss@ → team@ |
| ② reject | 同上 → `cases[case=reject]` | 文件保留，工具日志为空 |
| ② 批量审批 | 同上 → `cases[case=batch]` | `n_actions=2`，一批准一拒绝 |
| ② 错误 thread 恢复 | 同上 → `wrong_thread_resume` | `no exception` + 文件仍在 |
| ② 进阶（when / respond / 权限） | `results/04_hitl_advanced.json` | 11/11 断言，respond 3 轮 |
| 全部断言汇总 | 三份 JSON 的 `checks` | 14/14 + 15/15 + 11/11 = **40/40** |

---

## 7. 小结

这一章（两章）真正的分界线是「**状态存在哪里**」：

- 短期记忆存在 Checkpointer 的 thread 里，换个 `thread_id` 就是另一个世界；
- 长期记忆存在 Store 的 namespace 里，换个 `user_id` 才是另一个世界；
- 人工审批的暂停点也存在 Checkpointer 里，所以恢复必须回到同一个 `thread_id`——**审批和短期记忆共用一套持久化机制**，这是 ch08 和 ch09 之间最容易被忽略的联系。

如果只记一句话：**别问模型「你记得吗」，去问 Store「文件在不在」；别信「已批准」，去看工具「到底执行没执行」。**
