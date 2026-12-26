"""Shared tool caches go when free disk nears the job floor.

2026-12-25 a Mac stood at 27 GiB free against a 25 GiB floor while its worktrees held
only 12 GiB: the space sat in the Go build cache (3.5 GiB), uv's cache (10.4 GiB) and
the temp folders that test runs leave behind (2.1 GiB). No job owns those, so neither
the job-end cleanup nor the reap sweep removed them, and at the floor the whole pool
queues.

`[ephemeral] tool_cache_margin_gb` (0 = off) runs, below disk_floor_gb + margin, only
steps whose output each tool rebuilds or downloads again:

- `go clean -cache`, skipped while anything that shares GOCACHE is live: `go build`,
  `go test`, `go run`, `go install`, `go vet`, `go generate` or gopls;
- `uv cache prune` (never `uv cache clean`), skipped while `uv run` or `uv sync` is live;
- folders under `pytest-of-<user>` in the user's temp root, skipped while pytest is live;
- folders matching `tool_cache_temp_globs` there (default none, no `/` in a glob),
  skipped while a test run is live.

st names no other tool's temp folders itself: 2026-12-25 review found a hard-coded
glob for one stack tool's test temp here, a data path shantytown has no business
knowing. A deployment that wants such folders gone lists them.

A temp folder goes only when nothing in it changed in the last hour, it is not a link
and the current user owns it. With `tool_cache_allowed_roots` set, a path that resolves
outside every root is refused and logged instead. A live-process check without an
answer counts as live, so the step is skipped. Every step logs its path and size first,
and the free space after it. One pass spends at most PASS_BUDGET_S in all; a step
past it is skipped and the cut is logged. Nothing else is touched.
"""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

from . import disk

#: A temp folder changed within this long may belong to a run that is still going.
MIN_AGE_S = 3600
#: Job ends come in bursts; one pass in this window is enough.
INTERVAL_S = 30 * 60
TOOL_TIMEOUT_S = 600
#: One pass, every step together. 2026-12-25 review: with a limit per call only, a job
#: end could wait on du, go clean, du and uv prune at 600 s each, 40 minutes in all.
PASS_BUDGET_S = 600
LIVE, NONE, UNKNOWN = "live", "none", "unknown"

# Every go subcommand that reads or writes GOCACHE, and gopls, which builds through it.
GO_BUILD = r"(^|/)go (build|test|run|install|vet|generate)( |$)|(^|/)gopls( |$)"
UV_RUN = r"(^|/)uv (run|sync)( |$)"
PYTEST = r"pytest"
# A configured temp glob names no tool, so any test run holds it: pytest, `go test`
# or a compiled Go test binary.
TEST_RUN = r"pytest|(^|/)go (test|run)( |$)|\.test( |$)"


def live(pattern: str, *, run=subprocess.run) -> str:
    """Whether a process whose command line matches the pattern runs now."""
    try:
        done = run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    # pgrep: 0 = a match, 1 = no match, anything else = it could not tell.
    return {0: LIVE, 1: NONE}.get(done.returncode, UNKNOWN)


def size(path: Path, *, run=subprocess.run, timeout=TOOL_TIMEOUT_S) -> int | None:
    """Allocated bytes under path, like du; None when unreadable."""
    try:
        done = run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=timeout)
        return int(done.stdout.split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def newest_mtime(path: Path) -> float:
    """The latest change anywhere in the tree; a symlink counts as itself."""
    best = path.lstat().st_mtime
    for top, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            try:
                best = max(best, os.lstat(os.path.join(top, name)).st_mtime)
            except OSError:
                pass
    return best


def temp_root(*, run=subprocess.run, platform=sys.platform) -> Path | None:
    """The user's temp root that tests write to. Not $TMPDIR: st's own may be a job's."""
    if platform == "darwin":
        try:
            done = run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True,
                       timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        value = done.stdout.strip()
        return Path(value) if done.returncode == 0 and value else None
    return Path("/tmp")


def _gib(n) -> str:
    return "?" if n is None else f"{n / disk.GB:.2f} GiB"


def inside(path: Path, roots) -> bool:
    """Whether path, links resolved, lies under one of the roots (also resolved)."""
    try:
        real = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    for root in roots:
        try:
            base = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if real == base or base in real.parents:
            return True
    return False


def mine(path: Path, *, uid=None) -> bool:
    """Not a link, and owned by this user: on a shared /tmp anyone can plant a name."""
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        return False
    return st.st_uid == (os.getuid() if uid is None else uid)


class Pass:
    """One pass over the steps; each line it logs is also kept in `lines`."""

    def __init__(self, watched: Path, *, run, usage, log, now, roots=(), uid=None,
                 clock=time.monotonic, budget=PASS_BUDGET_S):
        self.watched, self.run, self.usage, self.now = watched, run, usage, now
        self.roots, self.uid = tuple(roots), uid
        self.clock, self.deadline = clock, clock() + budget
        self.cut = False
        self.lines: list[str] = []
        self._log = log

    def left(self, step: str) -> float | None:
        """Seconds this pass may still spend; None, logged once, when the budget is gone."""
        remaining = self.deadline - self.clock()
        if remaining > 0:
            return remaining
        if not self.cut:
            self.cut = True
            self.log(f"{step}: pass cut short, {PASS_BUDGET_S} s budget spent; "
                     "the rest waits for the next pass")
        return None

    def timeout(self, step: str, limit: float) -> float | None:
        remaining = self.left(step)
        return None if remaining is None else min(limit, remaining)

    def allowed(self, step: str, path: Path) -> bool:
        """Unset roots allow everything; set ones refuse, and log, a path outside them."""
        if not self.roots or inside(path, self.roots):
            return True
        self.log(f"{step}: refused {path}, outside tool_cache_allowed_roots")
        return False

    def log(self, line: str) -> None:
        self.lines.append(line)
        self._log(line)

    def free(self) -> str:
        try:
            return f"{self.usage(self.watched).free / disk.GB:.1f} GiB free"
        except OSError as error:
            return f"free UNKNOWN ({type(error).__name__})"

    def held(self, step: str, pattern: str, what: str) -> bool:
        state = live(pattern, run=self.run)
        if state == NONE:
            return False
        reason = f"{what} is live" if state == LIVE else f"cannot tell whether {what} is live"
        self.log(f"{step}: skipped, {reason}")
        return True

    def tool(self, step: str, binary: str, where: list[str], action: list[str],
             pattern: str, what: str) -> None:
        if self.left(step) is None:
            return
        exe = shutil.which(binary)
        if not exe:
            self.log(f"{step}: skipped, {binary} not installed")
            return
        if self.held(step, pattern, what):
            return
        limit = self.timeout(step, 60)
        if limit is None:
            return
        try:
            found = self.run([exe, *where], capture_output=True, text=True, timeout=limit)
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"{step}: skipped, cache path UNKNOWN ({type(error).__name__})")
            return
        path = found.stdout.strip()
        if found.returncode != 0 or not path or not Path(path).is_dir():
            self.log(f"{step}: skipped, no cache directory")
            return
        if not self.allowed(step, Path(path)):
            return
        limit = self.timeout(step, TOOL_TIMEOUT_S)
        if limit is None:
            return
        self.log(f"{step}: {path} {_gib(size(Path(path), run=self.run, timeout=limit))} "
                 f"before {' '.join(action)}")
        limit = self.timeout(step, TOOL_TIMEOUT_S)
        if limit is None:
            return
        try:
            done = self.run([exe, *action], capture_output=True, text=True, timeout=limit)
            outcome = "done" if done.returncode == 0 else f"exit {done.returncode}"
        except subprocess.TimeoutExpired:
            outcome = f"timed out after {limit:.0f} s"
        except (OSError, subprocess.SubprocessError) as error:
            outcome = f"failed ({type(error).__name__})"
        self.log(f"{step}: {outcome}; {self.free()}")

    def temp(self, step: str, folders: list[Path], pattern: str, what: str) -> None:
        if not folders:
            return
        if self.held(step, pattern, what):
            return
        removed = 0
        for folder in folders:
            limit = self.timeout(step, TOOL_TIMEOUT_S)
            if limit is None:
                break
            try:
                if not mine(folder, uid=self.uid) or not folder.is_dir():
                    continue
                if self.now - newest_mtime(folder) < MIN_AGE_S:
                    continue
            except OSError:
                continue
            if not self.allowed(step, folder):
                continue
            self.log(f"{step}: {folder} {_gib(size(folder, run=self.run, timeout=limit))} "
                     "before removal")
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
        if removed:
            self.log(f"{step}: removed {removed} folder(s); {self.free()}")


def due(policy, watched: Path, *, usage=shutil.disk_usage) -> bool:
    margin = int(getattr(policy, "tool_cache_margin_gb", 0) or 0)
    if margin <= 0:
        return False
    floor = int(getattr(policy, "disk_floor_gb", 0) or 0)
    return usage(watched).free < (floor + margin) * disk.GB


def matches(root: Path, globs) -> list[Path]:
    """Direct children of root that a glob names, and nothing below them.

    2026-12-25 review: a glob with a slash (`sub/*`) walks through `sub`, and a link
    planted there in Linux's shared /tmp led the removal out of /tmp; mine() judged
    only the match, not the folders on its way. Config refuses such globs; this
    refuses them again for a policy built some other way."""
    try:
        base = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return []
    found = set()
    for g in globs:
        if "/" in g or os.sep in g:
            continue
        for f in root.glob(g):
            try:
                if f.parent.resolve(strict=True) == base:
                    found.add(f)
            except (OSError, RuntimeError):
                continue
    return sorted(found)


def sweep(st_root, policy, *, run=subprocess.run, usage=None, log=None,
          now=None, user=None, tmp=None, platform=sys.platform, uid=None,
          clock=time.monotonic) -> list[str]:
    """One pass when free space is under floor + margin; the lines it logged.

    Callers are the job end and the reap sweep. Neither may fail on it."""
    from . import job_caller
    if why := job_caller.refusal(st_root, "clean shared tool caches"):
        print(f"  tool caches: refused: {why}", file=sys.stderr)
        return []
    usage = usage or shutil.disk_usage
    log = log or (lambda line: print(f"  tool caches: {line}", file=sys.stderr))
    now = time.time() if now is None else now
    watched, blind = disk.watched_path(policy, st_root)
    if blind:
        return []
    try:
        if not due(policy, watched, usage=usage):
            return []
    except OSError:
        return []
    stamp = Path(st_root) / "storage" / "tool-caches-at"
    try:
        if now - float(stamp.read_text()) < INTERVAL_S:
            return []
    except (OSError, ValueError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(str(now))
    p = Pass(Path(watched), run=run, usage=usage, log=log, now=now, uid=uid, clock=clock,
             roots=getattr(policy, "tool_cache_allowed_roots", ()) or ())
    p.log(f"below floor + margin on {watched}: {p.free()}")
    p.tool("go", "go", ["env", "GOCACHE"], ["clean", "-cache"], GO_BUILD,
           "go build, go test or go run")
    p.tool("uv", "uv", ["cache", "dir"], ["cache", "prune"], UV_RUN, "uv run or uv sync")
    root = Path(tmp) if tmp is not None else temp_root(run=run, platform=platform)
    if root is None:
        p.log("temp: skipped, temp root UNKNOWN")
        return p.lines
    user = user or getpass.getuser()
    pytest_dir = root / f"pytest-of-{user}"
    runs = []
    try:
        # On Linux this sits in the shared /tmp: a link or another user's folder
        # planted under our name must not steer the removal.
        if mine(pytest_dir, uid=uid):
            runs = sorted(c for c in pytest_dir.iterdir() if c.name.startswith("pytest-"))
        else:
            p.log(f"pytest temp: skipped, {pytest_dir} is a link or not owned by {user}")
    except OSError:
        runs = []
    p.temp("pytest temp", runs, PYTEST, "pytest")
    globs = getattr(policy, "tool_cache_temp_globs", ()) or ()
    for g in globs:
        if "/" in g or os.sep in g:
            p.log(f"configured temp: refused glob {g!r}, it reaches below the temp root")
    found = matches(root, globs)
    p.temp("configured temp", found, TEST_RUN, "a test run")
    return p.lines
