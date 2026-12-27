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

from dataclasses import dataclass
import fcntl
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
        return int(done.stdout.split()[0]) * 1024 if done.returncode == 0 else None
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


@dataclass
class Cache:
    step: str
    path: Path
    pattern: str
    command: list[str]
    owner: str = ""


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
        cache = self.locate(step, binary, where, action, pattern, what)
        if cache:
            self.clean(cache)

    def locate(self, step, binary, where, action, pattern, what, *, admission=False):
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
        if found.returncode != 0 or not path or "\n" in path or not Path(path).is_absolute():
            self.log(f"{step}: skipped, no cache directory")
            return
        path = Path(path)
        command = [exe, *action]
        if admission and binary == "brew":
            # Unrestricted brew cleanup can also uninstall old versions.
            sandbox = shutil.which("sandbox-exec")
            if not sandbox:
                self.log("brew: skipped, sandbox-exec not installed")
                return
            path /= "downloads"
            profile = ('(version 1)(allow default)(deny file-write*)'
                       '(allow file-write* (subpath (param "DOWNLOADS")))')
            command = [sandbox, "-D", f"DOWNLOADS={path}", "-p", profile, *command]
        if admission and not self.safe(path):
            self.log(f"{step}: skipped, unsafe or absent cache {path}")
            return
        if not path.is_dir() or not self.allowed(step, path):
            return
        return Cache(step, path, pattern, command)

    def clean(self, cache, root=None):
        step, path, command = cache.step, cache.path, cache.command
        admission = root is not None
        limit = self.timeout(step, 30 if admission else TOOL_TIMEOUT_S)
        if limit is None or (admission and not self.safe(path)):
            return
        before = size(path, run=self.run, timeout=limit)
        action = "cleanup" if admission else " ".join(command[1:])
        self.log(f"{step}: {path} {_gib(before)} before {action}")
        if admission:
            if before is None:
                self.log(f"{step}: skipped, size UNKNOWN")
                return
            if self.held(step, cache.pattern, step) or not self.safe(path):
                return
            if cache.owner:
                from . import ephemeral as eph
                removed = disk.purge_build_caches(path.parent, root=root,
                                                  owner=cache.owner, git=eph._git)
                self.report(step, path, before, "done" if removed else "retained")
                return
        limit = self.timeout(step, 60 if admission else TOOL_TIMEOUT_S)
        if limit is None:
            return
        try:
            done = self.run(command, capture_output=True, text=True, timeout=limit)
            outcome = "done" if done.returncode == 0 else f"exit {done.returncode}"
        except subprocess.TimeoutExpired:
            outcome = f"timed out after {limit:.0f} s"
        except (OSError, subprocess.SubprocessError) as error:
            outcome = f"failed ({type(error).__name__})"
        if admission:
            self.report(step, path, before, outcome)
        else:
            self.log(f"{step}: {outcome}; {self.free()}")

    def safe(self, path):
        try:
            if (not path.is_absolute() or ".." in path.parts or path == Path("/")
                    or path == Path.home() or ".colima" in path.parts or ".ssh" in path.parts):
                return False
            if any(parent.is_symlink() for parent in reversed(path.parents)):
                return False
            return (mine(path, uid=self.uid) and path.is_dir()
                    and path.stat().st_dev == self.watched.stat().st_dev)
        except OSError:
            return False

    def report(self, step, path, before, outcome):
        limit = self.timeout(step, 30)
        after = None
        if limit and self.safe(path):
            after = size(path, run=self.run, timeout=limit)
        elif not os.path.lexists(path):
            after = 0
        freed = before - after if after is not None else "UNKNOWN"
        self.log(f"{step}: {outcome}, before={before} after={after} freed={freed} bytes, {self.free()}")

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
    if getattr(policy, "cache_before_spawn", False):
        return False  # The admission pass owns these caches and its six-hour interval.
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


# Match interpreter-launched tools as well as native binaries. An unreadable
# process table holds the step just like a match.
_PROGRAMS = (
    ("uv", ["cache", "dir"], ["cache", "prune"], "uv|uvx"),
    ("npm", ["config", "get", "cache"], ["cache", "clean", "--force"], r"npm|npx|npm-cli\.js"),
    ("go", ["env", "GOCACHE"], ["clean", "-cache"], "go|gopls"),
    ("brew", ["--cache"], ["cleanup", "--prune=all"], r"brew|brew\.rb"),
    ("pip", ["cache", "dir"], ["cache", "purge"], r"pip[0-9.]*"),
)


def _candidates(p, root):
    from . import ephemeral as eph
    for binary, where, action, names in _PROGRAMS:
        pattern = rf"(^|/|[[:space:]])({names})([[:space:]]|$)"
        cache = p.locate(binary, binary, where, action, pattern, binary, admission=True)
        if cache:
            yield cache
    pattern = r"(^|/|[[:space:]])(cargo|rustc|rustup)([[:space:]]|$)"
    if p.left("cargo") is None or p.held("cargo", pattern, "cargo"):
        return
    seen = set()
    for rec in eph.records(root, ended=True):
        if rec.get("state") != eph.DONE or not rec.get("worktree_of"):
            continue
        for entry in [rec, *rec.get("worktrees", [])]:
            if entry.get("workspace"):
                path = Path(entry["workspace"]) / "target"
                if path in seen or path.parent.name != rec["name"]:
                    continue
                seen.add(path)
                if p.safe(path) and p.allowed("cargo", path):
                    yield Cache("cargo", path, pattern, [], rec["name"])


def _claim(root, name, now, interval):
    """Claim before starting. Concurrent launches and crashes share the cooldown."""
    from . import ephemeral as eph
    with eph._lock_file(root, name) as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        meta = os.fstat(stream.fileno())
        if meta.st_size and now - meta.st_mtime < interval:
            return False
        os.write(stream.fileno(), b"1")
        os.utime(stream.fileno(), (now, now))
        return True


def _run(command, **kwargs):
    # Never let a requesting checkout's local package configuration select a cache.
    return subprocess.run(command, cwd=Path.home(), **kwargs)


def before_spawn(root, policy, reading, *, run=None, now=None):
    from . import job_caller
    target = max(policy.cache_target_gb, reading.floor_gb) * disk.GB
    if (not policy.cache_before_spawn or reading.state not in (disk.OK, disk.LOW)
            or reading.free_gb * disk.GB >= target):
        return []
    job_caller.require(root, "clean shared tool caches")
    now = time.time() if now is None else now
    if not _claim(root, ".cache-admission", now, 6 * 3600):
        return []
    p = Pass(Path(reading.path), run=run or _run, usage=shutil.disk_usage, now=now,
             log=lambda line: print(f"  tool caches: {line}", file=sys.stderr),
             roots=policy.tool_cache_allowed_roots)
    p.log(f"before cleanup on {p.watched}: {p.free()}")
    candidates = []
    for cache in _candidates(p, root):
        try:
            candidates.append((cache.path.lstat().st_mtime_ns, cache))
        except OSError:
            continue
    for _, cache in sorted(candidates, key=lambda pair: pair[0]):
        if p.left(cache.step) is None or p.usage(p.watched).free >= target:
            break
        try:
            p.clean(cache, root)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            p.log(f"{cache.step}: failed ({type(error).__name__})")
    p.log(f"after cleanup on {p.watched}: {p.free()}")
    return p.lines


def largest(home, run):
    """One bounded, physical, single-filesystem scan. Keep partial results on EACCES."""
    try:
        result = run(["du", "-kx", "-d", "1", str(home)], timeout=60,
                     capture_output=True, text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    folders = []
    for line in result.stdout.splitlines():
        count, _, path = line.partition("\t")
        if count.isdecimal() and Path(path).parent == home:
            folders.append((int(count) * 1024, path))
    return ", ".join(f"{path!r} ({n} bytes)" for n, path in sorted(folders, reverse=True)[:5]) or "UNKNOWN"


def low_notice(root, policy, reading, deliver, *, run=None, now=None):
    from . import job_caller
    if not policy.cache_before_spawn or reading.state != disk.LOW:
        return
    job_caller.require(root, "report disk pressure")
    if _claim(root, ".cache-low-notice", time.time() if now is None else now, 86400):
        deliver(f"{reading.line()}. Largest home folders: {largest(Path.home(), run or _run)}")
