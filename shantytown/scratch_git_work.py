"""Does a scratch folder hold git work that exists nowhere else?

`open_work(root, seconds)` returns None for no, else a reason. A question that cannot be
answered (time over, unreadable, unsafe config) is also a reason: the caller keeps the folder.

Looks at every depth and at bare repositories. Never writes: no index refresh, no hooks, no
fsmonitor. A repository whose own config defines a filter is not inspected, because git status
would run that command.

Not seen, by design: commits that only the reflog still names; files that git ignores; a branch
that was pushed and later deleted on the server (the last fetch still names it).
"""
from __future__ import annotations

import os
import subprocess
import time

# Git's own data in a gitdir. Anything else there can be a worktree or a submodule store.
GIT_DATA = {"objects", "refs", "logs", "info", "hooks", "worktrees", "lfs", "rr-cache"}


class Undecided(Exception):
    """The question has no safe answer, so the folder stays."""


def git(where, deadline, *args, stdin=None):
    left = deadline - time.monotonic()
    if left <= 0:
        raise Undecided("time over")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    try:
        done = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", where, *args],
            input=stdin or "", capture_output=True, text=True, errors="replace",
            timeout=left, env=env)
    except subprocess.TimeoutExpired:
        raise Undecided("time over") from None
    return done.returncode, done.stdout


def must(where, deadline, *args, stdin=None):
    code, out = git(where, deadline, *args, stdin=stdin)
    if code:
        raise Undecided(f"git {args[0]} failed in {where}")
    return out.strip()


def repositories(root, deadline):
    """Yield (path, kind): a work tree, or a gitdir (bare, submodule store, or renamed)."""
    def fail(error):
        raise Undecided(f"unreadable: {error.filename}")
    for path, dirs, files in os.walk(root, onerror=fail):
        if time.monotonic() > deadline:
            raise Undecided("time over")
        if ".git" in dirs or ".git" in files:
            yield path, "tree"
        if "HEAD" in files and "objects" in dirs and "refs" in dirs:
            if os.path.basename(path) != ".git":
                yield path, "store" if "/.git/modules/" in path else "gitdir"
            dirs[:] = [name for name in dirs if name not in GIT_DATA]


def reason(root, path, kind, deadline):
    code, _ = git(path, deadline, "config", "--local", "--includes", "--get-regexp", r"^filter\.")
    if code not in (0, 1):
        raise Undecided(f"git config failed in {path}")
    if code == 0:
        raise Undecided(f"own filter config in {path}")
    if kind == "gitdir" and must(path, deadline, "rev-parse", "--is-bare-repository") != "true":
        raise Undecided(f"gitdir without its work tree: {path}")
    if kind == "tree":
        if must(path, deadline, "rev-parse", "--is-inside-work-tree") != "true":
            raise Undecided(f"not a work tree: {path}")
        if must(path, deadline, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=all"):
            return f"uncommitted changes in {path}"
        # Lower case: assume-unchanged. S: skip-worktree. Git status is blind to edits there.
        for line in must(path, deadline, "ls-files", "-v").splitlines():
            if line[0].islower() or line[0] == "S":
                raise Undecided(f"files hidden from git status in {path}")
    common = os.path.realpath(os.path.join(path, must(path, deadline, "rev-parse", "--git-common-dir")))
    code, urls = git(path, deadline, "config", "--get-regexp", r"^remote\..*\.url$")
    if code not in (0, 1):
        raise Undecided(f"git config failed in {path}")
    proof = []
    for line in urls.splitlines():
        key, _, url = line.partition(" ")
        url = url.removeprefix("file://")
        # A remote inside this folder goes away with it. A relative one may be inside.
        local = "://" not in url and ":" not in url.split("/")[0]
        if local and (not url.startswith("/") or within(os.path.realpath(url), root)):
            continue
        proof.append("refs/remotes/" + key[len("remote."):-len(".url")] + "/")
    tips, pushed = [], []
    for line in must(path, deadline, "for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, _, ref = line.partition(" ")
        if ref.startswith(tuple(proof)):
            pushed.append("^" + sha)
        elif within(common, root):
            tips.append(sha)
    # Another repository (a linked worktree's parent) keeps its own refs; only HEAD is at stake.
    code, head = git(path, deadline, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    if code == 0:
        tips.append(head.strip())
    if within(common, root):
        for field in must(path, deadline, "worktree", "list", "--porcelain", "-z").split("\0"):
            name, _, value = field.partition(" ")
            if name == "worktree" and os.path.exists(value) and not within(os.path.realpath(value), root):
                return f"worktree outside the folder ({value}) of {path}"
            if name == "HEAD" and value.strip("0"):
                tips.append(value)
    if tips and must(path, deadline, "rev-list", "--max-count=1", "--stdin",
                     stdin="\n".join([*dict.fromkeys(tips), *dict.fromkeys(pushed)]) + "\n"):
        return f"commit on no remote branch in {path}"
    return None


def within(path, root):
    return path == root or path.startswith(root + "/")


def open_work(root, seconds: float) -> str | None:
    root = os.path.realpath(root)
    deadline = time.monotonic() + seconds
    try:
        for path, kind in repositories(root, deadline):
            why = reason(root, path, kind, deadline)
            if why:
                return why
    except (Undecided, OSError) as error:
        return f"undecided: {error}"
    return None
