# Verified rollback with preserved Session memory

Server 117, 2026-12-05, disposable Kata Guest with real Btrfs, Bubblewrap and
isolated TCP listeners. The regression suite passed 146 tests, with 1 skipped.
No LLM or external service was required.

- A managed command changed the service config from 8080 to 9090. A guarded
  rollback with `restore_memory: false` restored the file and HTTP service to
  8080, removed the 9090 listener, and kept the trial summary and tool results.
  The memory revision advanced from 2 to 3 as expected.
- Stale memory writes were rejected. Neither ordinary execution nor a memory
  write was admitted between workspace verification and service readiness.
- A service restart failure kept the target fenced across daemon recreation.
  It did not interrupt the control Session or change its managed memory.
  An implicit retry could not switch to restoring old memory; an explicit joint
  restore still worked.
- An injected write after core rollback changed only the preserved memory
  revision. Verification rejected it, left the service down and blocked the
  Agent. A retry could not redefine the changed revision as the new baseline.

The rerun allowed a longer fixture startup budget after the first Kata launch
missed its three-second readiness deadline. No production probe settings were
changed. See [the harness](../../examples/session_services/guest.py). The
machine-readable report is at
`/data/hy/Allox/preserve-memory-20261205-v2/guest-tzo67s1t/report.json`.

## Live Codex + Qwen follow-up

Reused the existing 117 `qwen-codex-exec` binary with the real
`Qwen3.5-4B-CPU-Test` model via the existing compact-prompt compatibility bridge.
Codex ran inside the Kata Guest's Allox Session. Qwen ran in the existing model
service. All four model requests in the passing run returned HTTP 200.

- Trial: Codex really executed `python3 trial.py`, changed the port from 8080
  to 9090 and obtained `trial-mgzfzrmvkkqj`. The fixture took its managed-memory
  input from that observed tool result, not from a prewritten expected answer.
- Restore: the service returned to 8080, the 9090 listener was gone, and the
  memory version was unchanged while its revision advanced from 2 to 3.
  The original Codex home and trial marker file did not survive the restore.
- Next turn: a fresh Codex process received the historical trial record from
  `memory.read`. Its prompt did not contain the recovered port or response body.
  The model issued a Python tool call that loaded the port from `web.json`
  and fetched `/health`. The loopback capture observed a TCP SYN for 8080
  and none for 9090. The final answer included the original trial ID, port 8080,
  and actual response `baseline-d1c882272b`. Both Codex invocations exited 0.

The test prompted the Agent to check current configuration and use Python's
HTTP client. This does not establish native Codex thread recovery or automatic
memory/rollback feedback integration. An earlier run also reached 8080 through
Python after failing to find curl/wget, but timed out before its final reply.
Another disposable Guest timed out at the launch gate before running Codex.
The production gate was not changed.

Passing raw report:
`/data/hy/Allox/codex-preserve-memory-20261205/codex-tza8dm2p/report.json`.
See the [117 launcher](../../examples/session_services/run_codex_preserve_117.py)
and [Guest harness](../../examples/session_services/codex_preserve_guest.py).
