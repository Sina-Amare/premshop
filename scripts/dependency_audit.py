"""Run the dependency audit with the temporary Pillow exception."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import version


def main() -> int:
    command = [sys.executable, "-m", "pip_audit", "--skip-editable"]
    # CVE-2026-137940 requires ImageMath division or modulo on a mode-I image.
    # The shop uses neither operation. Pillow 13.1.0 is the upstream fix.
    # Remove this exception when that release is available.
    if version("pillow") == "13.0.0":
        command.extend(["--ignore-vuln", "CVE-2026-137940"])
    return subprocess.run(command, check=False).returncode  # noqa: S603


if __name__ == "__main__":
    raise SystemExit(main())
