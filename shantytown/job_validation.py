"""Run repository checks against committed source, without the projected job kit."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile

from .pr_preflight import Refused, require_clean_source


def validate(workspace, command):
    """Validate the exact candidate in a disposable local clone, preserving failures.

    Provisioned hooks may be read-only and instruction blocks need not satisfy
    a repository's prose lint. Neither belongs to the candidate being checked.
    A clone retains tracked harness files from the candidate itself, so those
    files still receive the repository's ordinary checks.
    """
    workspace = Path(workspace).resolve()
    if not command:
        raise Refused("validation needs a command after --")
    require_clean_source(workspace)

    def git(*args):
        result = subprocess.run(["git", "-C", str(workspace), *args],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    head = git("rev-parse", "HEAD")
    scratch = workspace / ".work"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="validation-", dir=scratch) as directory:
        checkout = Path(directory) / "source"
        subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout",
                        str(workspace), str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", head],
                       check=True)
        print(f"Validating committed source {head} (projected kit excluded)", flush=True)
        result = subprocess.run(command, cwd=checkout)
        if result.returncode:
            return result.returncode
        dirty = subprocess.run(["git", "-C", str(checkout), "status", "--porcelain",
                                "--untracked-files=no"], capture_output=True, text=True,
                               check=True)
        if dirty.stdout:
            raise Refused("validation changed tracked source; apply the fix in your worktree and re-test")
    require_clean_source(workspace)
    if git("rev-parse", "HEAD") != head:
        raise Refused("candidate HEAD moved during validation; re-test")
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--"]:
        args.pop(0)
    try:
        return validate(Path.cwd(), args)
    except (Refused, OSError, subprocess.SubprocessError) as error:
        print(f"validation unproved: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
