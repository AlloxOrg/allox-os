# 多 action / 时间窗口落盘

## 结论

已增加可选的普通监控持久化策略：累计多个 action 或达到时间窗口，由后台提交。
**这是放宽普通监控的逐 action 持久化要求，不是相同崩溃保证下的透明加速。**
默认关闭；checkpoint、恢复安全日志、显式持久化屏障不改变。未确认落盘尾部可能在崩溃时丢失。

## 使用

daemon 继续使用 `--monitor-root <path> --monitor-async-write`。SDK 显式启用：

```python
from allox_agent_monitor import Tracer
from allox_agent_monitor.transport import SessionQueueTransport

with Tracer(SessionQueueTransport(), delivery="queued", batch_size=32,
            action_batch_size=8, action_flush_interval=0.05,
            strict=True) as tracer:
    for item in work_items:
        with tracer.span("action", "turn"):
            tracer.call_tool("work", process, item)
```

- turn 结束计作一个完成 action；子 tool/phase 不重复计数。其他框架可改用一次 `action_finished()`。
- 8 个尚未确认的完成 action，或最早未确认事件等待到 50ms，先到即请求后台提交。
- 不需要下一次 action 才检查定时器；持续新事件不重置最早事件的计时；长 action 的中间事件也可提交。
- worker 不在等待磁盘期间占用生产者/health 的锁。容量包含本地排队和在途数据，满时背压并提前请求提交。
- wire 批次上限、collector 的 20ms 计时器和显式边界也可能提前提交；不是每批严格等于 8 个 action。
- 显式 flush/barrier、`tracer.checkpoint(...)`、parent context 导出、run span 结束和正常 close
  仍等待匹配的 FULL durable ACK。collector 的 mutation/export/execution-end 屏障仍排空已收到的记录。
- 外部管理操作不能排空另一个进程尚在 SDK 本地的缓冲。若每个 action 内都调用 checkpoint/context/barrier，仍会频繁落盘。
- 50ms 是尝试开始提交的等待窗口，不是磁盘完成时限，也不是最大丢失窗口。
- Core process 事件、system-effects 和恢复安全日志没有改成这种延迟策略。

实现位于 [ActionBatchExporter](../../plugins/agent-monitor/src/allox_agent_monitor/action_batch.py)；
完整配置边界见 [插件说明](../../plugins/agent-monitor/README.md)。
