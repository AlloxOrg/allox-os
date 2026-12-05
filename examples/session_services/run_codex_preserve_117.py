"""117-only launcher for the existing Codex/Qwen CPU model and disposable Kata Guest."""
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

LAB = Path("/data/hy/Allox")
TESTED = LAB / "preserve-memory-20261205-v2"
FIXTURES = LAB / "joint-rollback-kata-btrfs-20261110"
BRIDGE = (LAB / "monitor-e2e-20261114/source/examples/qwen_codex_117/run_lab_on_117.py")


def run(*argv, **kwargs):
    return subprocess.check_output(argv, text=True, **kwargs).strip()


def cpus():
    online = set()
    for part in Path("/sys/devices/system/cpu/online").read_text().strip().split(","):
        first, _, last = part.partition("-")
        online.update(range(int(first), int(last or first) + 1))
    selected = sorted(online)[-24:]
    assert len(selected) == 24
    os.sched_setaffinity(0, selected)
    return ",".join(map(str, selected))


def main():
    stage = Path(sys.argv[1]).resolve()
    assert LAB in stage.parents
    cpu_list = cpus()
    result = Path(tempfile.mkdtemp(prefix="codex-", dir=stage))
    print("RESULT_DIR", result, "HOST_CPUS", cpu_list, flush=True)
    spec = importlib.util.spec_from_file_location("existing_qwen_bridge", BRIDGE)
    compat = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compat)
    model_ip = run("docker", "inspect", "--format",
                   "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                   "myhc-ai-test-local-llm-1").split()[0]
    bridge_ip = json.loads(run("docker", "network", "inspect", "bridge"))[0]["IPAM"]["Config"][0]["Gateway"]
    gateway = ThreadingHTTPServer((bridge_ip, 0), compat.Gateway)
    gateway.config = {
        "base_url": "http://" + model_ip + ":8083/v1", "model": "Qwen3.5-4B-CPU-Test",
        "auth_header": "Authorization", "key": "local-fixture-no-auth", "timeout": 300,
        "compact_system_prompt": (
            "You are a coding agent in /workspace. Execute real shell tool calls to satisfy the user. "
            "Use exec_command with cmd as a string. Do not inspect credentials, environment, session "
            "logs, model config, unrelated files or hosts. Historical trial facts are not current state. "
            "Report only what the tool output verified."
        ),
        "max_output_tokens": 384,
    }
    gateway.gateway_token, gateway.requests = secrets.token_urlsafe(32), []
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    config = (LAB / "kata-ebpf-runtime/configuration.toml").read_text()
    for key, value in {
        "kernel": '"' + str(FIXTURES / "linux-6.1.62/arch/x86/boot/bzImage") + '"',
        "block_device_aio": '"threads"',
    }.items():
        config, count = re.subn(r"^" + key + r"\s*=.*$", key + " = " + value, config, flags=re.M)
        assert count == 1, key
    (result / "kata.toml").write_text(config)
    container = None
    status = 1
    pids = []
    try:
        args = [
            "docker", "create", "--pull", "never", "--name", "allox-" + result.name,
            "--runtime", "kata-allox-ebpf", "--annotation",
            "io.katacontainers.config_path=" + str(result / "kata.toml"),
            "--cpuset-cpus", cpu_list, "--cgroupns", "host", "--shm-size", "1g",
            "--cap-add", "SYS_ADMIN", "--cap-add", "SYS_PTRACE", "--cap-add", "MKNOD",
            "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
            "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined",
            "--device-cgroup-rule", "b 7:* rwm", "--device-cgroup-rule", "c 10:237 rwm",
            "-e", "ALLOX_QWEN_MODEL=" + gateway.config["model"],
            "-e", f"ALLOX_QWEN_UPSTREAM=http://{bridge_ip}:{gateway.server_port}/v1",
            "-e", "ALLOX_GATEWAY_TOKEN=" + gateway.gateway_token,
        ]
        for source, dest, mode in (
            (stage, "/experiment", ":ro"), (TESTED / "source", "/allox", ":ro"),
            (FIXTURES, "/fixtures", ":ro"), (result, "/gate", ":ro"), (result, "/results", ""),
            (Path("/data/act/bin/qwen-codex-exec"), "/usr/local/bin/qwen-codex-exec", ":ro"),
            (Path("/opt/openssl-1.1.1q/libssl.so.1.1"), "/usr/local/lib/qwen-test/libssl.so.1.1", ":ro"),
            (Path("/opt/openssl-1.1.1q/libcrypto.so.1.1"), "/usr/local/lib/qwen-test/libcrypto.so.1.1", ":ro"),
        ):
            assert source.exists(), str(source)
            args += ["-v", str(source) + ":" + dest + mode]
        container = run(*args, "--entrypoint", "/bin/sh", "allox-ebpf-test:20260907",
                        "/experiment/guest-mount.sh", timeout=60)
        run("docker", "start", container, timeout=120)
        cpu_list = cpus()
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                argv = (proc / "cmdline").read_bytes()
            except OSError:
                continue
            if container.encode() in argv and any(x in argv.split(b"\0", 1)[0]
                                                for x in (b"qemu-system", b"containerd-shim-kata", b"virtiofsd")):
                run("taskset", "-apc", cpu_list, proc.name)
                pids.append(int(proc.name))
        assert pids
        (result / "start").touch()
        with (result / "console.log").open("w") as log:
            follower = subprocess.Popen(["docker", "logs", "-f", container], stdout=log,
                                        stderr=subprocess.STDOUT)
            try:
                status = int(run("docker", "wait", container, timeout=1100))
            finally:
                follower.wait(timeout=20)
    except Exception as exc:
        print("HOST_ERROR", type(exc).__name__, flush=True)
    finally:
        if container:
            subprocess.run(["docker", "rm", "-f", container], timeout=45, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
        gateway.shutdown()
        gateway.server_close()
        host = {"guest_exit": status, "host_affinity": cpu_list, "pinned_pids": pids,
                "gateway_requests": gateway.requests, "model": gateway.config["model"]}
        (result / "host.json").write_text(json.dumps(host, indent=2))
    if (result / "report.json").is_file():
        report = json.loads((result / "report.json").read_text())
        print("LIVE_REPORT", json.dumps(report), flush=True)
        return 0 if status == 0 and report["passed"] else 1
    if (result / "console.log").is_file():
        print((result / "console.log").read_text()[-4000:], flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
