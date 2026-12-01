# 异步任务的生命周期管理

异步子 Agent 把「派活」和「等结果」拆成了两件事。

主 Agent 拿到 task_id 就可以继续和用户对话，不必站在旁边等。

一个任务从 start 开始，经历 running、可能被 update 打断并续跑，最后落到 success、cancelled 或 error。

check 只回答「现在什么状态」，它不提供步骤级进度，也不预测剩余时间。

update 不新建任务：它在同一个 thread 上发起新 run，子 Agent 带着完整历史继续跑。

cancel 请求服务端终止 run；已经发生的外部副作用不会被撤销。

任务元数据放在独立的 async_tasks 通道里，消息历史被压缩也不会丢。

The lesson is simple: a supervisor should dispatch, not babysit.
