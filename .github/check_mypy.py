"""Reject new mypy errors against the base revision in the same Python environment."""

import argparse
import subprocess
import sys
from collections import Counter
from pathlib import Path


def diagnostics(root):
    result = subprocess.run(
        ["mypy", "--python-executable", sys.executable, "--no-incremental", "--hide-error-context", "citeindex"],
        cwd=root, capture_output=True, text=True, check=False,
    )
    errors = Counter()
    for line in result.stdout.splitlines():
        if ": error: " in line:
            location, message = line.split(": error: ", 1)
            path, _, _ = location.rpartition(":")
            errors[path, message] += 1
    if result.returncode not in (0, 1) or result.stderr or (result.returncode == 1 and not errors):
        raise SystemExit(result.stdout + result.stderr)
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    args = parser.parse_args()
    baseline = diagnostics(args.base)
    current = diagnostics(Path.cwd())
    introduced = current - baseline
    print(f"mypy found {current.total()} errors, with {introduced.total()} new relative to the base.")
    for (path, message), count in sorted(introduced.items()):
        print(f"{path}: {message} ({count})")
    return int(bool(introduced))


if __name__ == "__main__":
    sys.exit(main())
