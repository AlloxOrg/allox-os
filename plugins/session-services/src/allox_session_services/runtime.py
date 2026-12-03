"""Start and verify one read-only, loopback-only service per Session."""

import os
import re
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from allox.runtime.process_tracking.cgroup import SessionCgroup
from allox.runtime.sandboxing import build_bwrap_argv
from allox.workspace.store import WorkspaceError

PROBE = """\
import http.client, sys
c = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=0.4)
try:
    c.request("GET", sys.argv[2])
    r = c.getresponse()
    sys.exit(0 if r.status == 200 and r.read(1025) == sys.argv[3].encode() else 1)
finally:
    c.close()
"""


def validate_spec(value):
    if not isinstance(value, dict) or set(value) - {"argv", "port", "path", "body", "timeout"}:
        raise WorkspaceError("invalid Session service definition")
    argv, port = value.get("argv"), value.get("port")
    path, body, timeout = value.get("path", "/health"), value.get("body"), value.get("timeout", 5)
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 32
            or any(not isinstance(x, str) or not x or len(x) > 1024 or "\0" in x for x in argv)
            or not argv[0].startswith("/") or "=" in argv[0]):
        raise WorkspaceError("service argv requires an absolute executable inside the sandbox")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise WorkspaceError("service port must be in 1024..65535")
    if not isinstance(path, str) or not re.fullmatch(r"/[A-Za-z0-9/._~-]{0,127}", path):
        raise WorkspaceError("invalid service probe path")
    if not isinstance(body, str) or not body or len(body.encode()) > 1024 or "\0" in body:
        raise WorkspaceError("service probe requires an expected response body (1..1024 bytes)")
    if type(timeout) is not int or not 1 <= timeout <= 30:
        raise WorkspaceError("service readiness timeout must be 1..30 seconds")
    return {"argv": list(argv), "port": port, "path": path, "body": body, "timeout": timeout}


class ServiceRuntime:
    def __init__(self, context):
        self.context = context
        # Ordinary runs must be independently leasable, observable and drainable.
        self.groups = SessionCgroup(context.cgroups.root / "session-services")
        self.processes = {}

    def stop(self, key):
        self.groups.kill(*key)
        if not self.groups.wait_empty(*key, 5) or not self.groups.remove(*key):
            raise WorkspaceError("Session service cgroup did not drain")
        proc = self.processes.pop(key, None)
        if proc is not None:
            proc.wait(timeout=2)

    def status(self, key):
        proc = self.processes.get(key)
        return proc.pid if proc is not None and proc.poll() is None else None

    @staticmethod
    def _launch_stopped(argv):
        proc = subprocess.Popen(
            ["/bin/sh", "-c", 'kill -STOP "$$"; exec "$@"', "allox-service", *argv],
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
                if pid and os.WIFSTOPPED(status):
                    return proc
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    raise WorkspaceError("trusted service launch gate exited unexpectedly")
                time.sleep(0.01)
            raise WorkspaceError("trusted service launch gate timed out")
        except BaseException:
            proc.kill()
            proc.wait(timeout=2)
            raise

    @staticmethod
    def _listeners(holder):
        for name in ("tcp", "tcp6"):
            try:
                rows = Path(f"/proc/{holder}/net/{name}").read_text().splitlines()[1:]
            except FileNotFoundError:
                if name == "tcp6":
                    continue
                raise
            for row in rows:
                cols = row.split()
                if cols[3] == "0A":  # Linux TCP_LISTEN, not lingering TIME_WAIT
                    yield int(cols[1].rsplit(":", 1)[1], 16), cols[9]

    def _owned_listeners(self, key, holder, port):
        wanted = {inode for listen_port, inode in self._listeners(holder) if listen_port == port}
        if not wanted:
            return set()
        owners = set()
        for pid in self.groups.pids(*key):
            try:
                for fd in Path(f"/proc/{pid}/fd").iterdir():
                    with suppress(FileNotFoundError, ProcessLookupError):
                        target = os.readlink(fd)
                        if target.startswith("socket:[") and target[8:-1] in wanted:
                            if self.groups.owns(*key, pid):
                                owners.add(pid)
            except (FileNotFoundError, ProcessLookupError):
                continue
        return owners

    def start(self, key, spec, forbidden):
        contrib = self.context.prepare_execution(*key)
        holder = contrib.metadata.get("network_namespace_pid")
        if contrib.metadata.get("network_mode") != "isolated" or type(holder) is not int or holder < 1:
            raise WorkspaceError("Session service requires its isolated network namespace")
        prefix = ["/usr/bin/nsenter", "--net=/proc/{}/ns/net".format(holder), "--"]
        store = self.context.store
        argv = build_bwrap_argv(
            str(store.current(*key)), str(store.agent_shared(key[0])), *key,
            tuple(spec["argv"]), read_only_service=True,
        )
        proc = self._launch_stopped([*prefix, *argv])
        self.processes[key] = proc
        try:
            self.groups.attach(*key, proc.pid)
            proc.send_signal(signal.SIGCONT)
            deadline = time.monotonic() + spec["timeout"]
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise WorkspaceError(f"service exited before readiness (exit {proc.returncode})")
                owners = self._owned_listeners(key, holder, spec["port"])
                if owners:
                    try:
                        check = subprocess.run(
                            [*prefix, sys.executable, "-I", "-c", PROBE,
                             str(spec["port"]), spec["path"], spec["body"]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=min(1, max(0.01, deadline - time.monotonic())),
                        )
                    except subprocess.TimeoutExpired:
                        check = None
                    if check is not None and check.returncode == 0:
                        owners &= self._owned_listeners(key, holder, spec["port"])
                        if owners and not any(port in forbidden for port, _ in self._listeners(holder)):
                            return {"port": spec["port"], "listener_pids": sorted(owners),
                                    "old_ports_absent": sorted(forbidden)}
                time.sleep(0.04)
            raise WorkspaceError("service readiness timed out or an old port is still listening")
        except BaseException:
            # Covers a failure before cgroup attachment as well as an actual daemon.
            with suppress(ProcessLookupError):
                proc.kill()
            self.stop(key)
            raise
