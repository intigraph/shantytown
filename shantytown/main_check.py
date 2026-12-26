"""Decide "has main moved past this branch?" against main as the remote has it NOW.

Repair jobs told to "merge the newest main first" reported "main had not moved"
while the PR read CONFLICTING: main had landed two PRs since the job's worktree
was cut. The job compared against whatever its checkout already held: a local
`main` branch, or an `origin/main` fetched when the worktree was provisioned.
Both are snapshots of the past, and a check against a snapshot cannot see the
move it exists to see.

So this command reads no ref it did not just write: it fetches the branch from
the remote into `refs/remotes/<remote>/<branch>` at the moment of the decision,
reads that sha back, and answers from it. The line it prints names the exact
sha, so a job's result says what it compared against instead of asserting a
conclusion nobody can check.

Exit 0 with `verdict=contained` (main is already in HEAD: no merge needed),
exit 1 with `verdict=moved` (merge that sha), exit 2 with `verdict=UNKNOWN` when
the fetch or a read fails. UNKNOWN is never reported as "not moved".
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{40}")


class Unknown(Exception):
    pass


def _git(cwd, *args, timeout=120):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, timeout=timeout)


def check(worktree, *, branch="main", remote="origin", head="HEAD", git=_git, now=None):
    """Fetch <remote>/<branch> now and say whether HEAD already contains it."""
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or branch.startswith("-") or ".." in branch:
        raise Unknown(f"refusing branch name {branch!r}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", remote) or remote.startswith("-"):
        raise Unknown(f"refusing remote name {remote!r}")
    tracking = f"refs/remotes/{remote}/{branch}"
    try:
        # A forced refspec: the tracking ref takes the remote's value even when
        # main was rewritten, rather than keeping the stale one.
        fetched = git(worktree, "fetch", "--no-tags", "--quiet", remote,
                      f"+refs/heads/{branch}:{tracking}")
        if fetched.returncode:
            raise Unknown(f"fetch {remote} {branch} failed: {fetched.stderr.strip()[:300]}")
        at = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        main_sha = git(worktree, "rev-parse", "--verify", f"{tracking}^{{commit}}").stdout.strip()
        head_sha = git(worktree, "rev-parse", "--verify", f"{head}^{{commit}}").stdout.strip()
        if not _SHA.fullmatch(main_sha) or not _SHA.fullmatch(head_sha):
            raise Unknown("could not read the fetched main or HEAD sha")
        contained = git(worktree, "merge-base", "--is-ancestor", main_sha, head_sha)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown(f"git failed: {exc}") from None
    if contained.returncode not in (0, 1):
        raise Unknown(f"ancestry check failed: {contained.stderr.strip()[:300]}")
    return {"remote": remote, "branch": branch, "main": main_sha, "head": head_sha,
            "fetched_at": at, "moved": contained.returncode == 1}


def render(result):
    verdict = "moved" if result["moved"] else "contained"
    line = (f"MAIN CHECK {result['remote']}/{result['branch']}={result['main']} "
            f"fetched={result['fetched_at']} head={result['head']} verdict={verdict}")
    advice = (f"main moved past this branch: merge {result['main']} "
              f"(`git merge {result['main']}`) before publishing."
              if result["moved"] else
              f"HEAD already contains {result['main']}: no merge of main is needed.")
    return line + "\n" + advice + "\nQuote the MAIN CHECK line in your result."


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m shantytown.main_check",
        description="Fetch main now and say whether HEAD already contains it.")
    parser.add_argument("--branch", default="main", help="base branch on the remote (default main)")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)
    try:
        result = check(Path.cwd(), branch=args.branch, remote=args.remote, head=args.head)
    except Unknown as exc:
        print(f"MAIN CHECK {args.remote}/{args.branch}=UNKNOWN verdict=UNKNOWN: {exc}\n"
              "Do not report that main has not moved.")
        return 2
    print(render(result))
    return 1 if result["moved"] else 0


if __name__ == "__main__":
    sys.exit(main())
