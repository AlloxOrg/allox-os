# Agent 观测与 profiling：首版范围

日期：2026-10-30。基于 `origin/main@be25aa9`，开发目录 `allox-os-monitoring`，
本地分支 `feat/agent-monitoring-profiling`；原 `allox-os` 中的联合回退改动未修改。

## 本轮交付

独立、默认关闭的 `allox-agent-monitor` 插件：

| 需求 | 首版覆盖 |
|---|---|
| 调用轨迹 | SDK span、父子/因果关系、并行组、循环、参数/结果摘要、错误/取消状态 |
| 模型计时 | 实际客户端请求时长；导入 vLLM queue/TTFT/generation，不猜测缺失值 |
| 工具计时 | 调用整体时长、真正执行器内部时长、显式审批/排队/传输/MCP phase |
| 系统效果 | Core process run 关联、Session cgroup CPU/内存峰值/block I/O 采样接口；文件/网络事件待接入 |
| 监控自身开销 | 发送失败、拒绝、采集时长、序列化字节、存储、开关监控配对 benchmark |
| 跨运行 profiling | 单 trace 及同一 Agent 的多 Session 语义路径聚合；不自动推断任务语义 |

Agent 在 Bubblewrap 内使用只追加的 Session socket，不需要管理 token。
身份与 process run 由受信侧校验和绑定；框架上报与 Core 观测标明不同来源。
具体接口和接入示例见 [插件说明](../../plugins/agent-monitor/README.md)。
