"""Early publication feedback for source jobs. Publication rechecks the actual commits."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from . import isolated_helper, publication_text

_MARKER = "st-publication-lint"


def _git(workspace, *args):
    return subprocess.run(["git", "-C", str(workspace), *args], check=True, timeout=60,
                          text=True, capture_output=True).stdout


def install(workspace, *, public, repo=None, forge="github"):
    """Git shares hooks, so only the linked job gitdir opts into the check."""
    try:
        paths = _git(workspace, "rev-parse", "--path-format=absolute", "--git-dir",
                     "--git-common-dir", "--git-path", "hooks/commit-msg").splitlines()
        gitdir, common, hook = map(Path, paths)
        if (gitdir.parent != common / "worktrees" or gitdir.is_symlink()
                or hook != common / "hooks/commit-msg" or hook.parent.is_symlink()):
            return "not a linked worktree with standard hooks"
        body = f"""#!/bin/sh
dir=$(git rev-parse --absolute-git-dir) || exit 1
[ -f "$dir/{_MARKER}" ] || exit 0
exec {shlex.join(isolated_helper.command('shantytown.job_commit'))} "$dir/{_MARKER}" "$1"
"""
        hook.parent.mkdir(exist_ok=True)
        # Another job may be installing at the same time. Expose only complete
        # bytes and never replace a foreign hook, even on an installation race.
        if not hook.exists():
            with tempfile.NamedTemporaryFile(dir=hook.parent) as tmp:
                tmp.write(body.encode())
                tmp.flush()
                os.fchmod(tmp.fileno(), 0o755)
                try:
                    os.link(tmp.name, hook)
                except FileExistsError:
                    pass
        if hook.is_symlink() or not hook.is_file() or hook.read_bytes() != body.encode() or not os.access(hook, os.X_OK):
            return "existing commit-msg hook preserved"
        marker = gitdir / _MARKER
        mode = "public" if public else "internal"
        if public and repo:
            mode = json.dumps([forge, repo])
        if marker.is_symlink():
            return "unexpected marker"
        if not marker.exists():
            with marker.open("x") as stream:
                stream.write(mode)
        if not marker.is_file() or marker.read_text() != mode:
            return "existing marker differs"
        return "installed"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return type(exc).__name__


def main(marker, message):
    try:
        mode = Path(marker).read_text()
        forge, repo = (None, None) if mode in {"internal", "public"} else json.loads(mode)
        publication_text.staged(lambda *args: _git(".", *args), Path(message).read_text(),
                                public=mode != "internal", repo=repo, forge=forge)
    except publication_text.Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"publication lint unavailable ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
