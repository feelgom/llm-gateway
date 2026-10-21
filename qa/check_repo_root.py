# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = []
# ///
# Run: uv run --no-project --python 3.12 qa/check_repo_root.py
"""Reject inherited enclosing repositories and cwd outside this checkout."""

from pathlib import Path
import subprocess
import sys


def main() -> int:
    """Check this checkout's real Git boundary, including linked worktrees."""
    expected = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write("Current directory is not a Git repository.\n")
        return 1
    actual = Path(result.stdout.strip()).resolve()
    if actual != expected or Path.cwd().resolve() != expected:
        sys.stderr.write(f"Expected project checkout {expected}; Git root is {actual}.\n")
        return 1
    sys.stdout.write(f"Verified project checkout: {actual}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
