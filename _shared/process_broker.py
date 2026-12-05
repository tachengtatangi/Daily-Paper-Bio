"""Start one command only after the parent has applied OS containment."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    command = json.loads(sys.stdin.readline())
    if not isinstance(command, list) or not command or not all(
        isinstance(item, str) and item for item in command
    ):
        raise ValueError("broker requires a non-empty command array")
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        child_env = os.environ.copy()
        child_env.setdefault("PYTHONIOENCODING", "utf-8")
        child = subprocess.Popen(
            command, stdout=stdout_file, stderr=stderr_file, env=child_env
        )
        returncode = child.wait()
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read().decode("utf-8", errors="replace")
        stderr = stderr_file.read().decode("utf-8", errors="replace")
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)
    return int(returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
