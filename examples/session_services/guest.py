"""Real Btrfs, cgroups, Bubblewrap, and TCP listeners inside a disposable Kata Guest."""

import json
import os
import select
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from allox.runtime.bootstrap import prepare_session_runtime
from allox.workspace.daemon import WorkspaceService
from allox.workspace.store import BtrfsBackend, WorkspaceError, WorkspaceStore

SERVER = """\
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import json
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(config['body'].encode())
config = json.loads(Path('/workspace/web.json').read_text())
HTTPServer(('127.0.0.1', config['port']), Handler).serve_forever()
"""
PROBE = """\
import http.client, socket, sys
c = http.client.HTTPConnection('127.0.0.1', int(sys.argv[1]), timeout=0.5)
c.request('GET', '/health')
r = c.getresponse()
assert r.status == 200 and r.read() == sys.argv[2].encode()
if len(sys.argv) > 3:
    with socket.socket() as old:
        old.settimeout(0.5)
        assert old.connect_ex(('127.0.0.1', int(sys.argv[3]))) != 0
"""


def main():
    root = Path(sys.argv[1])
    assert subprocess.check_output(["findmnt", "-T", str(root), "-no", "FSTYPE"]).strip() == b"btrfs"
    base = Path("/dev/shm/allox-session-service-validation")
    base.mkdir(mode=0o700)
    cgroups = Path("/sys/fs/cgroup/allox-service-validation")
    prepare_session_runtime(cgroup_root=cgroups)
    store = WorkspaceStore(root)
    store.initialize()
    assert isinstance(store.backend, BtrfsBackend)
    print("GUEST_TOOLS", sys.executable, shutil.which("bwrap"), shutil.which("nsenter"), flush=True)
    target, control = "target", "control"

    def daemon():
        return WorkspaceService(
            store, process_cgroup_root=cgroups, process_audit_root=base / "audit",
            session_memory=True, recovery_checks_config={"root": base / "recovery"},
            session_network="isolated", network_root=base / "net",
            network_socket_root=base / "net-sock", service_recovery_root=base / "services",
        )

    service = daemon()
    fds = []

    def rpc(action, session=target, **params):
        return service.dispatch(action, {"agent_id": "agent", "session_id": session, **params})

    def work(session=target):
        return store.current("agent", session)

    def define(port, body, session=target, *, argv=None):
        return rpc("service.configure", session, definition={
            "argv": argv or [sys.executable, "-B", "/workspace/web.py"],
            "port": port, "body": body, "timeout": 15,
        })

    def config(port, body, session=target):
        (work(session) / "web.json").write_text(json.dumps({"port": port, "body": body}))

    def poll_process(run_id, session):
        for _ in range(750):
            state = rpc("process.get", session, run_id=run_id)
            if state.get("root_exit_code") is not None and not service.processes.cgroups.populated("agent", session):
                return state
            time.sleep(0.02)
        raise AssertionError(f"run did not finish: {state}")

    def await_release(session):
        # Check actual lease release rather than race the cgroup finalizer.
        for _ in range(100):
            try:
                lease = rpc("execution.acquire", session)
                service.dispatch("execution.release", lease)
                return
            except WorkspaceError as exc:
                if "active execution" not in str(exc):
                    raise
                time.sleep(0.02)
        raise AssertionError("execution lease did not release")

    def healthy(port, body, session=target, *, absent=None):
        argv = [sys.executable, "-c", PROBE, str(port), body]
        if absent is not None:
            argv.append(str(absent))
        run = rpc("process.start", session, argv=argv, timeout=15)
        assert poll_process(run["run_id"], session)["root_exit_code"] == 0
        await_release(session)

    def denied():
        try:
            rpc("process.start", argv=["/usr/bin/touch", "/workspace/must-not-exist"], timeout=5)
        except WorkspaceError as exc:
            assert "service recovery" in str(exc) and "fenced" in str(exc), str(exc)
        else:
            raise AssertionError("Agent command started during failed service recovery")
        assert not (work() / "must-not-exist").exists()

    def pidfd(pid):
        fd = os.pidfd_open(pid)
        fds.append(fd)
        return fd

    def exited(fd):
        return bool(select.select([fd], [], [], 0)[0])

    try:
        for session, body in [(target, "target-v1"), (control, "unrelated")]:
            rpc("session.create", session)
            rpc("recovery.coverage", session, adapter_id="local-fixture", complete=True)
            (work(session) / "web.py").write_text(SERVER)
            config(8080, body, session)
            define(8080, body, session)
        before_memory = {"messages": [], "summary": "baseline",
                         "task_state": {}, "tool_results": []}
        trial_memory = {**before_memory, "summary": "kept trial experience",
                        "tool_results": [{"observed_port": 9090, "historical": True}]}
        control_memory = {**before_memory, "summary": "control memory"}
        rpc("memory.write", control, state=control_memory, expected_revision=0)
        original = rpc("service.start")
        control_start = rpc("service.start", control)
        control_fd = pidfd(control_start["listener_pids"][0])
        healthy(8080, "target-v1")
        healthy(8080, "unrelated", control)
        rpc("checkpoint.create", checkpoint_id="c01", memory_state=before_memory,
            expected_memory_revision=0)

        # A real broken service definition makes a genuine launch fail (exit 1).
        define(8080, "target-v1", argv=[sys.executable, "-c", "raise SystemExit(1)"])
        rpc("checkpoint.create", checkpoint_id="cannot-start")
        edit = rpc("process.start", argv=[
            sys.executable, "-c",
            "from pathlib import Path; Path('/workspace/web.json').write_text("
            "'{\"port\": 9090, \"body\": \"discarded\"}')",
        ], timeout=15)
        assert poll_process(edit["run_id"], target)["root_exit_code"] == 0
        # Wait for the command finalizer to release its lease before restarting.
        await_release(target)
        define(9090, "discarded")
        bad = rpc("service.start")
        bad_fd = pidfd(bad["listener_pids"][0])
        healthy(9090, "discarded")
        print("SERVICE_FIXTURE 8080 and 9090 validated before rollback", flush=True)
        preserved = rpc("memory.write", state=trial_memory, expected_revision=1)

        # Try an Agent process from another thread just after file verification,
        # while the separate service readiness fence must still be in force.
        plugin = service.features._routes["service."]
        start = plugin.runtime.start
        checked_gap = []

        def memory_write_denied():
            try:
                rpc("memory.write", state=before_memory, expected_revision=3)
            except WorkspaceError as exc:
                assert "service recovery" in str(exc) and "fenced" in str(exc), str(exc)
            else:
                raise AssertionError("Memory write admitted before service readiness")

        def guarded_start(*args):
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(denied).result(10)
                executor.submit(memory_write_denied).result(10)
            checked_gap.append(True)
            return start(*args)

        plugin.runtime.start = guarded_start
        result = rpc("session.rollback", checkpoint_id="c01", kill_processes=True, restore_memory=False)
        recovered = result["service_recovery"]
        plugin.runtime.start = start
        assert checked_gap and recovered["port"] == 8080 and recovered["old_ports_absent"] == [9090]
        assert exited(bad_fd)
        assert json.loads((work() / "web.json").read_text())["port"] == 8080
        assert result["memory_restored"] is False
        memory_check = result["recovery_checks"]["checks"]["memory"]
        assert memory_check["policy"] == "preserve"
        assert rpc("memory.read") == {**preserved, "state": trial_memory, "memory_revision": 3}
        assert rpc("memory.read", control)["state"] == control_memory
        try:
            rpc("memory.write", state=before_memory, expected_revision=2)
        except WorkspaceError as exc:
            assert "revision conflict" in str(exc), str(exc)
        else:
            raise AssertionError("Pre-rollback memory writer was not rejected")
        healthy(8080, "target-v1", absent=9090)
        healthy(8080, "unrelated", control)
        assert not exited(control_fd)
        assert rpc("service.status", control)["report"] == control_start
        print("SERVICE_FIXTURE 8080 restored while preserving managed memory", flush=True)

        recovered_fd = pidfd(recovered["listener_pids"][0])
        try:
            rpc("session.rollback", checkpoint_id="cannot-start", kill_processes=True, restore_memory=False)
        except WorkspaceError as exc:
            assert "service exited before readiness (exit 1)" in str(exc), str(exc)
        else:
            raise AssertionError("failure was accepted")
        assert exited(recovered_fd)
        failed = rpc("service.status")
        assert failed["fenced"] and failed["report"]["workspace_verified"]
        assert failed["report"]["status"] == "failed"
        assert failed["report"]["restore_memory"] is False
        assert store.memory_read("agent", target) == {
            **preserved, "state": trial_memory, "memory_revision": 4,
        }
        denied()
        healthy(8080, "unrelated", control)
        assert not exited(control_fd)
        print("SERVICE_FIXTURE restart failure left target fenced and control healthy", flush=True)

        # Fail closed on daemon restart; a verified retry can un-fence just target.
        service.close()
        service = daemon()
        denied()
        try:
            rpc("session.rollback", checkpoint_id="c01", kill_processes=True)
        except WorkspaceError as exc:
            assert "explicit restore_memory" in str(exc), str(exc)
        else:
            raise AssertionError("Implicit retry silently replaced retained memory")
        retry = rpc("session.rollback", checkpoint_id="c01", kill_processes=True, restore_memory=True)
        assert retry["service_recovery"]["status"] == "ready"
        assert rpc("memory.read")["state"] == before_memory
        healthy(8080, "target-v1")

        # A genuine filesystem rollback followed by an injected memory write
        # must fail before the service is restarted, even if the bytes did not change.
        current = rpc("memory.read")
        rpc("memory.write", state=trial_memory, expected_revision=current["memory_revision"])
        rollback = store.rollback

        def inject_stale_generation(*args, **kwargs):
            outcome = rollback(*args, **kwargs)
            version = store.memory_read("agent", target)
            store.memory_write("agent", target, version["state"], expected_revision=version["memory_revision"])
            return outcome

        store.rollback = inject_stale_generation
        try:
            rpc("session.rollback", checkpoint_id="c01", kill_processes=True, restore_memory=False)
        except WorkspaceError as exc:
            assert "verification failed" in str(exc), str(exc)
        else:
            raise AssertionError("Unexpected memory revision was treated as preserved")
        finally:
            store.rollback = rollback
        assert rpc("recovery.status")["report"]["checks"]["memory"]["status"] == "INCONSISTENT_WITHIN_SCOPE"
        assert rpc("service.status")["launcher_pid"] is None
        denied()
        try:
            rpc("session.rollback", checkpoint_id="c01", kill_processes=True, restore_memory=False)
        except WorkspaceError as exc:
            assert "pending rollback baseline" in str(exc), str(exc)
        else:
            raise AssertionError("Preserve retry rebound an unexpected memory revision")
        print("ALLOX_RECOVERY_REPORT " + json.dumps({
            "passed": True, "kernel": os.uname().release, "initial": original, "changed": bad,
            "restore": recovered, "old_9090_pid_exited": True, "blocked_before_readiness": True,
            "failed_restart": failed["report"], "agent_start_blocked": True,
            "fence_survived_daemon_restart": True, "verified_retry_unfenced": True,
            "other_session_unchanged": control_start,
            "memory_preservation_check": memory_check, "stale_memory_write_blocked": True,
            "memory_write_blocked_before_readiness": True, "control_memory_unchanged": True,
            "implicit_retry_cannot_change_policy": True, "explicit_joint_restore_still_works": True,
            "injected_memory_change_fenced": True, "retry_did_not_rebaseline": True,
        }), flush=True)
    finally:
        service.close()
        for fd in fds:
            os.close(fd)


if __name__ == "__main__":
    main()
