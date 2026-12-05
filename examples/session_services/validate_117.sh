#!/bin/bash
# Run from a private staging directory on 117 containing a source/ checkout.
set -euo pipefail
ROOT="$(pwd -P)"
PYTHON=/usr/local/bin/python3.10
cpus="$("$PYTHON" - <<'PY'
from pathlib import Path
online = set()
for part in Path("/sys/devices/system/cpu/online").read_text().strip().split(","):
    first, _, last = part.partition("-")
    online.update(range(int(first), int(last or first) + 1))
assert len(online) >= 24
print(",".join(map(str, sorted(online)[-24:])))
PY
)"
taskset -c "$cpus" "$PYTHON" -m venv "$ROOT/build-env"
py="$ROOT/build-env/bin/python"
taskset -c "$cpus" "$py" -m pip install --disable-pip-version-check \
  --timeout 10 --retries 1 'hatchling>=1.27,<2'
taskset -c "$cpus" "$py" -m pip install --disable-pip-version-check \
  --timeout 10 --retries 1 --find-links /data/hy/Allox/test-wheels 'pytest>=8,<10'
mkdir -p "$ROOT/wheels"
taskset -c "$cpus" "$py" -m pip wheel --disable-pip-version-check \
  --no-build-isolation --no-deps --wheel-dir "$ROOT/wheels" \
  "$ROOT/source" "$ROOT/source/plugins/session-network" \
  "$ROOT/source/plugins/recovery-checks" "$ROOT/source/plugins/session-services"
(
  cd "$ROOT/source"
  taskset -c "$cpus" "$py" -m pytest -q tests/test_session_services.py tests/test_feature_plugins.py \
    tests/test_recovery_checks.py tests/test_session_memory.py tests/test_workspace_daemon.py \
    tests/test_networking.py tests/test_sandboxing.py
)
cp -- source/examples/recovery_checks/guest-mount.sh guest-mount.sh
cp -- source/examples/session_services/guest.py guest.py
# The runner derives fresh online affinity again, including the QEMU and Kata host threads.
"$PYTHON" -u source/examples/session_services/run_guest_117.py "$ROOT"
