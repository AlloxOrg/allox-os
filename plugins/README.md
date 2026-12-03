# Optional Allox OS plugins

Each child directory is an independently buildable Python distribution. Installing the
core `allox-os` wheel does not install or contain these implementations. Installation and
activation are separate: entry points are discovered only when the corresponding daemon
option is enabled.

| Distribution | Entry point | Activation |
|---|---|---|
| `allox-process-tree` | `allox.process_trackers:ebpf` | `--process-tracking ebpf` |
| `allox-session-share` | `allox.workspace_features:session-share` | `--share-tools` |
| `allox-session-network` | `allox.workspace_features:session-network` | `--session-network isolated/proxy` |
| `allox-session-services` | `allox.workspace_features:session-services` | `--session-service-root PATH` with isolated networking and recovery checks |
| `allox-agent-monitor` | `allox.workspace_features:agent-monitor` | `--monitor-root PATH` |
| `allox-trace-correlation` | `allox.workspace_features:trace-correlation` | `--correlation-trace-root PATH` or offline CLI |
| `allox-system-effects` | `allox.workspace_features:system-effects` | `--system-effects-observer PATH` plus pinned BPF objects |

Agent call tracing, timing, cgroup resource correlation and semantic profiling are described in
[`agent-monitor/README.md`](agent-monitor/README.md). Monitoring remains optional and independently
packaged; neither framework event ingestion nor remote model timing is inferred from syscall traces.

See [Session service recovery](session-services/README.md) for restart and readiness semantics.

The directories share a repository during development, but produce separate wheels. They can
be split into separate repositories without changing the Core plugin ABI.

`allox-system-effects` defaults to compatible protocol-v2 A-to-B observation. Its wheel also
installs `allox-system-effects-recover`; configuring that pinned helper together with
`deployment-observe-recovery-verify` enables opt-in protocol-v3 A/B/rollback/C requests. The
current deployment adapter is `DIRECT` only—Docker and Kata are not implied by installing the
plugin. See [the system-effects guide](system-effects/README.md) and its
[Chinese version](system-effects/README.zh-CN.md).
