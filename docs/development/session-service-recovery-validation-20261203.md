# Session service recovery validation (117)

2026-12-03, branch `feat/session-service-recovery` based on `febc065`.
The experiment used a disposable Kata Guest, Btrfs mounted from a Guest loop
device, real Bubblewrap sandboxes, two isolated network namespaces, and real TCP
listeners. This is a runtime recovery test, not a physical-disk durability test
or an LLM benchmark. The fixtures launch the same managed commands an Agent
would use; no LLM was required.

| Assertion | Verified result |
|---|---|
| Recovery to 8080 | The sandboxed command changed `web.json` from 8080 to 9090; a probe reached the 9090 service. Rollback to `c01` restored the file and a new process served the original response on 8080. |
| Old listener removed | The old listener pidfd reported exit, the 9090 port was absent from the listening table, and a separate sandboxed probe could no longer connect to it. |
| Restart failure blocks execution | A checkpoint-bound restart command exited 1. Workspace checks passed, but the overall recovery failed. A subsequent Agent command did not start or create its marker. Admission was also denied in the window between file verification and service readiness. |
| Other Session unaffected | The control Session also listened on 8080 in its own network namespace. Its response and original process remained intact during both the successful and the failed rollback. |
| Durable failure and retry | Restarting alloxd retained the target Session's failure fence. A verified retry to `c01` lifted it and a new Agent command could reach the service. |

117 also passed 117 focused regression tests covering the service plugin, feature
activation, sandbox arguments, daemon leases, recovery checks and networking.
The successful remote Guest report is at
`/data/hy/Allox/session-services-20261203/guest-y358_2j_/report.json`.
See the [report](session-service-recovery-report-20261203.json) and
[reproduction scripts](../../examples/session_services).
