# Session service recovery v1

Optional, restart-only recovery of one declared foreground HTTP service per Session.
No change to ordinary Session rollback when the plugin is disabled. Install
`allox-session-services` and its declared dependencies, then enable together with
`--session-network isolated --session-memory --recovery-checks-root PATH`,
`--process-audit-root PATH` and `--session-service-root PATH`. Use a dedicated
private services state directory outside the workspace and an authenticated management API.
No service control RPC or management socket is mounted in the Agent sandbox.

## Management RPCs

All calls are per `agent_id` and `session_id`, over the authenticated `/v1/rpc`:

- `service.configure` saves the desired definition. It does not start the service.
  Example `definition`:
  `{"argv":["/usr/bin/python3","-B","/workspace/web.py"],"port":8080,"path":"/health","body":"ready","timeout":5}`.
  Command paths refer to the sandbox, not the Guest. Do not put credentials in definitions.
- `service.start` stops the previous instance and starts the configured definition.
  `service.stop` stops the instance and removes the current definition. Past checkpoints
  retain their recorded definition. `service.status` returns the plan, most recent
  recovery report and admission fence. These operations never do hot reload.
- `checkpoint.create` binds the desired service definition (or explicit absence) to
  the same checkpoint index record as the Btrfs snapshot. A checkpoint expresses a restart
  target; capturing a definition does not attest that it is already healthy.
- `session.rollback` takes the exact checkpoint ID and `kill_processes: true`. The usual
  recovery-checks baseline and trusted `recovery.coverage` contract still apply.
  Pass `restore_memory: false` to restore files and the service while keeping current
  managed Session memory; the default remains a joint restore. When retrying a failed
  preserve recovery, specify the same checkpoint and scope and `restore_memory: false`,
  or explicitly choose `restore_memory: true` to replace memory from a valid checkpoint.

The service plugin fences the Session before stopping the old service cgroup.
Core drains ordinary execution processes and restores the workspace. Recovery-checks
verifies the workspace and the selected memory policy while the ordinary execution
cgroup is empty. Ordinary workspace files, including app-owned memory files, are
not excluded from the workspace snapshot.
The service plugin keeps its independent durable fence through the subsequent sandbox
launch and readiness check. It requires a listener belonging to the new service cgroup,
HTTP 200 with the configured body in the Session network namespace, and absence of
listeners on the replaced port (if different). Only then can a new Agent execution start.
If the service exits or readiness times out, any partial service is stopped and the
failure remains fenced, including after an alloxd restart.

The child reads the new Session workspace through a read-only Bubblewrap bind and
has private temporary files and isolated loopback. The service cgroup is keyed by the same
Agent/Session but separate from the ordinary command lease and audit cgroup; Agent
commands can use the service while it is running. Service traffic is not attributed
to ordinary tool runs by this plugin. Keep service configuration and data inputs in the
Session snapshot or fixed Guest image. This version is limited to read-only services
on local TCP, not arbitrary process memory, inherited sockets, external state, or
selective preservation of other processes within the target Session.

See [the Kata/Btrfs fixture](../../examples/session_services/guest.py). The fixture checks
configuration and listener recovery, old PID/port cleanup, restart failure and
admission blocking, durable retry, and a separate Session using the same port.
