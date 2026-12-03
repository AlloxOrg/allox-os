"""Reuse the disposable Kata/Btrfs runner; pass the test staging root explicitly."""

import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / "source/examples/recovery_checks"))
import run_guest_117 as fixture

fixture.ROOT = root
fixture.EXTRA_CAPABILITIES = ("NET_ADMIN",)
fixture.main()
