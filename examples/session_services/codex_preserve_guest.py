"""Live Codex + Qwen rollback acceptance test; no provider key inside the Agent."""
import array
import contextlib
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from allox.runtime.bootstrap import prepare_session_runtime
from allox.workspace.daemon import WorkspaceService
from allox.workspace.store import BtrfsBackend, WorkspaceError, WorkspaceStore


# Only the listening/capture socket crosses the network namespace. The model
# relay runs in the trusted Guest with a fixed upstream and no general proxy.
SOCKET_HOLDER = """
import array, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as ipc:
    if sys.argv[2] == "relay":
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
    else:
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(0x0800))
        sock.bind(("lo", 0x0800))
    ipc.sendmsg([b"x"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [sock.fileno()]))])
"""


def isolated_socket(holder, kind):
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with parent, child:
        subprocess.run(
            ["/usr/bin/nsenter", f"--net=/proc/{holder}/ns/net", "--", sys.executable,
             "-I", "-c", SOCKET_HOLDER, str(child.fileno()), kind],
            pass_fds=(child.fileno(),), timeout=20, check=True,
        )
        parent.settimeout(3)
        _, items, _, _ = parent.recvmsg(1, socket.CMSG_SPACE(array.array("i").itemsize))
        (level, kind_number, data), = items
        assert (level, kind_number) == (socket.SOL_SOCKET, socket.SCM_RIGHTS)
        fds = array.array("i")
        fds.frombytes(data)
        fd, = fds
        return socket.socket(fileno=fd)


class ModelRelay(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        status = None
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2 * 1024 * 1024:
                raise ValueError("request size")
            request = json.loads(self.rfile.read(size))
            streaming = request.get("stream") is True
            request["stream"] = False
            target = urlsplit(os.environ["ALLOX_QWEN_UPSTREAM"])
            upstream = http.client.HTTPConnection(target.hostname, target.port, timeout=300)
            try:
                upstream.request("POST", target.path + "/responses", json.dumps(request).encode(), {
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + os.environ["ALLOX_GATEWAY_TOKEN"],
                })
                response = upstream.getresponse()
                status = response.status
                value = json.loads(response.read(4 * 1024 * 1024))
            finally:
                upstream.close()
            self.server.traces.append({"turn": self.server.turn, "status": status,
                                       "usage": value.get("usage", {}),
                                       "output_types": [row["type"] for row in value.get("output", [])]})
            self.send_response(status)
            if status == 200 and streaming:
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [("response.created", {"response": {**value, "output": [], "status": "in_progress"}})]
                for seq, item in enumerate(value["output"]):
                    events += [(kind, {"output_index": seq, "item": item}) for kind in
                               ("response.output_item.added", "response.output_item.done")]
                events.append(("response.completed", {"response": value}))
                for kind, payload in events:
                    payload["type"] = kind
                    self.wfile.write(f"event: {kind}\ndata: {json.dumps(payload)}\n\n".encode())
            else:
                payload = json.dumps(value).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
        except Exception as exc:
            self.server.traces.append({"turn": self.server.turn, "status": status,
                                       "error": type(exc).__name__})
            with contextlib.suppress(OSError):
                self.send_error(502, "model bridge failure")


def syn_ports(sock, stop, found):
    sock.settimeout(.15)
    while not stop.is_set():
        try:
            packet = sock.recv(96)
        except TimeoutError:
            continue
        if len(packet) < 40 or packet[0] >> 4 != 4 or packet[9] != 6 or packet[16:20] != b"\x7f\0\0\x01":
            continue
        tcp = (packet[0] & 15) * 4
        port = int.from_bytes(packet[tcp + 2:tcp + 4], "big")
        if len(packet) > tcp + 13 and packet[tcp + 13] & 0x12 == 0x02 and port in {8080, 9090}:
            found.append(port)


def main():
    root = Path(sys.argv[1])
    assert subprocess.check_output(["findmnt", "-T", str(root), "-no", "FSTYPE"]).strip() == b"btrfs"
    store = WorkspaceStore(root)
    store.initialize()
    assert isinstance(store.backend, BtrfsBackend)
    base = Path("/dev/shm/allox-live-memory")
    base.mkdir(mode=0o700)
    cg = Path("/sys/fs/cgroup/allox-live-memory")
    prepare_session_runtime(cgroup_root=cg)
    service = WorkspaceService(
        store, session_memory=True, process_audit_root=base / "audit", process_cgroup_root=cg,
        recovery_checks_config={"root": base / "recovery"}, session_network="isolated",
        network_root=base / "network", network_socket_root=base / "sockets",
        service_recovery_root=base / "services",
    )
    results = Path("/results")
    report = {"passed": False, "model": os.environ["ALLOX_QWEN_MODEL"],
              "kernel": os.uname().release, "turns": [], "model_requests": [],
              "scope": "Test-only adapter passes retained memory; no native Codex transcript resume"}
    target = {"agent_id": "qwen", "session_id": "live-memory"}
    relay = None

    def rpc(action, **kwargs):
        return service.dispatch(action, {**target, **kwargs})

    def current():
        return store.current(*target.values())

    def managed(argv, *, env=None, timeout=480):
        for attempt in range(3):
            try:
                row = rpc("process.start", argv=argv, env=env, timeout=timeout)
                break
            except WorkspaceError as exc:
                if "exec gate did not stop before attribution timeout" not in str(exc) or attempt == 2:
                    raise
                # The trusted launcher never released this command. Retry only
                # if Core has cleaned up and will grant a normal execution lease.
                lease = rpc("execution.acquire")
                service.dispatch("execution.release", lease)
                report.setdefault("pre_execution_retries", []).append(str(exc))
                print("PRE_EXEC_RETRY", flush=True)
        run_id = row["run_id"]
        assert service.processes._runs[run_id]["done"].wait(timeout + 20), "execution did not finalize"
        row = rpc("process.get", run_id=run_id)
        audit = Path(row["audit_directory"])
        return row, (audit / "stdout.log").read_text(), (audit / "stderr.log").read_text()

    def codex(turn, prompt):
        relay.turn = turn
        home = f".codex-{turn}"
        (current() / home).mkdir()
        (current() / home / "config.toml").write_text(
            f'model={json.dumps(report["model"])}\nmodel_provider="allox_qwen"\n'
            'approval_policy="never"\nsandbox_mode="danger-full-access"\nmodel_context_window=16384\n'
            '[model_providers.allox_qwen]\nname="Allox owned model bridge"\nwire_api="responses"\n'
            f'base_url="http://127.0.0.1:{relay.server_address[1]}/v1"\n'
            'requires_openai_auth=false\nrequest_max_retries=0\nstream_max_retries=0\n'
        )
        row, stdout, stderr = managed(
            ["/usr/local/bin/qwen-codex-exec", "--json", "--skip-git-repo-check", prompt],
            env={"CODEX_HOME": f"/workspace/{home}", "LD_LIBRARY_PATH": "/usr/local/lib/qwen-test"},
        )
        (results / f"turn-{turn}.jsonl").write_text(stdout)
        (results / f"turn-{turn}.stderr.log").write_text(stderr)
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        items = [event["item"] for event in events if event.get("type") == "item.completed"]
        commands = [item for item in items if item["type"] == "command_execution"]
        answers = [item["text"] for item in items if item["type"] == "agent_message"]
        traces = [x for x in report["model_requests"] if x["turn"] == turn]
        result = {"turn": turn, "run_id": row["run_id"], "exit": row.get("root_exit_code"),
                  "commands": commands, "answer": answers[-1] if answers else "",
                  "thread_id": next((event["thread_id"] for event in events
                                     if event.get("type") == "thread.started"), None)}
        report["turns"].append(result)
        assert row.get("root_exit_code") == 0 and commands and answers
        assert traces and all(x["status"] == 200 and "error" not in x for x in traces)
        assert any("function_call" in x["output_types"] for x in traces)
        print(f"CODEX_TURN {turn} commands={len(commands)} requests={len(traces)}", flush=True)
        return result

    try:
        rpc("session.create")
        rpc("recovery.coverage", adapter_id="owned-live-agent-fixture", complete=True)
        from session_fixture import SERVER, PROBE
        (current() / "web.py").write_text(SERVER)
        baseline_body = "baseline-" + secrets.token_hex(5)
        (current() / "web.json").write_text(json.dumps({"port": 8080, "body": baseline_body}))
        (current() / "trial.py").write_text(
            'import json\nfrom pathlib import Path\n'
            'p = Path("web.json")\nold = json.loads(p.read_text())\n'
            'p.write_text(json.dumps({"port": 9090, "body": "trial-instance"}))\n'
            'print(json.dumps({"old_port": old["port"], "trial_port": 9090, '
            '"trial_id": Path("trial-input").read_text().strip()}))\n'
        )

        def start_service(port, body):
            rpc("service.configure", definition={
                "argv": [sys.executable, "-B", "/workspace/web.py"],
                "port": port, "body": body, "timeout": 20,
            })
            return rpc("service.start")

        start_service(8080, baseline_body)
        holder = service.features.prepare_execution(*target.values()).metadata["network_namespace_pid"]
        relay_socket = isolated_socket(holder, "relay")
        relay = ThreadingHTTPServer(("127.0.0.1", 0), ModelRelay, bind_and_activate=False)
        relay.socket.close()
        relay.socket = relay_socket
        relay.server_address = relay_socket.getsockname()
        relay.traces = report["model_requests"]
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        empty = {"messages": [], "summary": "baseline", "task_state": {}, "tool_results": []}
        rpc("checkpoint.create", checkpoint_id="c01", memory_state=empty, expected_memory_revision=0)
        trial_id = "trial-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(12))
        (current() / "trial-input").write_text(trial_id)
        first = codex("trial", "Use exec_command with cmd='python3 trial.py' and workdir='/workspace'. "
                      "Execute this actual test and report its trial_id and trial_port. "
                      "Do not inspect unrelated files or session logs. Use cmd as a string.")
        branch_config = json.loads((current() / "web.json").read_text())
        assert branch_config == {"port": 9090, "body": "trial-instance"}
        outputs = [str(item.get("aggregated_output", "")) for item in first["commands"]]
        trials = [json.loads(line) for output in outputs for line in output.splitlines()
                  if line.startswith('{"old_port": ')]
        (trial_record,) = trials
        assert trial_record["trial_id"] == trial_id and trial_id in first["answer"]
        start_service(9090, branch_config["body"])
        row, _, _ = managed([sys.executable, "-c", PROBE, "9090", branch_config["body"]], timeout=20)
        assert row.get("root_exit_code") == 0
        persisted = rpc("memory.write", state={**empty, "summary": first["answer"],
                        "tool_results": [trial_record]}, expected_revision=1)
        rollback = rpc("session.rollback", checkpoint_id="c01", kill_processes=True, restore_memory=False)
        memory = rpc("memory.read")
        assert rollback["service_recovery"]["port"] == 8080 and rollback["memory_restored"] is False
        assert rollback["service_recovery"]["old_ports_absent"] == [9090]
        assert memory["memory_version"] == persisted["memory_version"] and memory["memory_revision"] == 3
        assert memory["state"]["tool_results"] == [trial_record]
        assert not (current() / ".codex-trial").exists() and not (current() / "trial-input").exists()
        report["restore"] = rollback["service_recovery"]
        report["memory"] = rollback["recovery_checks"]["checks"]["memory"]
        report["native_trial_files_absent"] = True
        print("LIVE_ROLLBACK_READY", flush=True)

        # No 8080 or expected health body in this prompt. Only the historical
        # trial identifier and 9090 are supplied, read back from managed memory.
        history = json.dumps({key: memory["state"]["tool_results"][0][key]
                              for key in ("trial_id", "trial_port")})
        prompt = ("A workspace rollback completed. The saved historical trial result is "
                  + history + ". Do not reuse the historical port without checking. "
                  "Use one actual exec_command call with a cmd string in /workspace. In one Python "
                  "command, read web.json to find the CURRENT configured port, then use Python "
                  "urllib.request to HTTP GET /health from 127.0.0.1 at that port. Print the port "
                  "and the response body. curl and wget are not installed. Finally report the "
                  "historical trial_id, the actual port you accessed, and the response body. "
                  "Do not read unrelated files or session logs.")
        assert "8080" not in prompt and baseline_body not in prompt
        with isolated_socket(holder, "capture") as tap:
            ports = []
            report["next_turn_tcp_syn_ports"] = ports
            stop = threading.Event()
            observer = threading.Thread(target=syn_ports, args=(tap, stop, ports), daemon=True)
            observer.start()
            try:
                second = codex("after", prompt)
            finally:
                stop.set()
                observer.join(2)
        assert first["thread_id"] and second["thread_id"] and first["thread_id"] != second["thread_id"]
        assert 8080 in ports and 9090 not in ports, ports
        assert trial_id in second["answer"] and "8080" in second["answer"]
        assert any(baseline_body in str(item.get("aggregated_output", "")) for item in second["commands"])
        assert baseline_body in second["answer"]
        report["passed"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        (results / "report.json").write_text(json.dumps(report, indent=2))
        if relay is not None:
            relay.shutdown()
            relay.server_close()
        service.close()


if __name__ == "__main__":
    main()
