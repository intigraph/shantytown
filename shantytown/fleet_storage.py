"""st owns the lifecycle of everything on the fleet storage mount (aegis-wye3).

2026-12-12 /srv/fleet2 sat at 96% used. The eph worktree reaper already
worked (847 -> 69 trees); the space was elsewhere: rehearsals 216G, crew
scratch 132G, cold 71G, restore 67G, all created by hand and deleted by a
lead's hands or not at all.

The model:

- RECORD AT CREATION. Every path st creates on the mount gets a record:
  owner, kind, scope, created, TTL. Existing crew directories are adopted
  with `st storage register`. The record lives under the st root, never inside
  the path, so deleting the path cannot delete the evidence of who owned it.
- UNKNOWN OWNER IS KEPT. A path with no record and no eph-ledger job is
  reported (bytes, inferred owner from its name) and never deleted.
- BUILD OUTPUT FIRST. A cargo target (CACHEDIR.TAG), node_modules, .venv or
  __pycache__ is rebuildable: it goes before anything else and needs no sync
  check, only a known owner and no open file.
- WHOLE PATHS NEED SYNC. A path is deleted only when every git checkout in it
  is clean, stash-free and pushed (the n27d.11 observation), nothing has a file
  open in it, and the reaper holds its lock.
- REHEARSALS keep the newest N per scope; restore and cold get TTL plus
  pressure.
- NEVER /home, never a non-local filesystem (NTFS, fuse), never a games
  library, never outside the mount, never across a nested mount.

Triggers are events, not a timer: job end and disk pressure (free below
floor + headroom). This module decides; callers prove the event.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .disk import GB, PRESSURE_HEADROOM_GB
from .job_names import looks_like_job

SCHEMA = 1
HOUR = 3600
DAY = 24 * HOUR

KINDS = ("eph-worktree", "crew-worktree", "crew-scratch", "rehearsal", "restore",
         "cold", "cargo-target", "bundle")
# Default TTLs by kind; None = never by age (pressure or keep-N only).
TTL_S = {
    "eph-worktree": None,       # the eph job ledger owns this lifecycle
    "crew-worktree": 7 * DAY,
    "crew-scratch": 3 * DAY,
    "rehearsal": None,          # keep the newest N per scope instead
    # D2 (aegis-wye3): restore and cold belong to the root lane (harding);
    # crew st records and reports them, never deletes them.
    "restore": None,
    "cold": None,
    "cargo-target": 2 * DAY,    # idle time (newest mtime at the top), rebuildable
    "bundle": None,             # preservation archives: an owner releases them
}
REHEARSALS_KEEP = 2
# Kinds deleted whole under pressure before their TTL (after the same sync checks).
PRESSURE_WHOLE = ("cargo-target",)
ROOT_LANE = ("restore", "cold")
# Rebuildable output, removed without a sync check.
BUILD_NAMES = ("target", "node_modules", ".venv", "__pycache__")
LOCAL_FS = {"ext4", "ext3", "xfs", "btrfs", "f2fs"}
FORBIDDEN_ROOTS = (Path("/home"),)
GAMES = re.compile(r"(steam\w*|games?|proton\w*|lutris|heroic\w*|gog\w*)", re.I)


# --- records ---------------------------------------------------------------

def registry_dir(root) -> Path:
    return Path(root) / "storage" / "paths"


def _key(path: Path) -> str:
    return hashlib.sha256(os.fsencode(str(path))).hexdigest()[:24]


def read_record(root, path) -> dict | None:
    p = registry_dir(root) / f"{_key(Path(path))}.json"
    try:
        rec = json.loads(p.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"invalid": True}
    if rec.get("schema") != SCHEMA or rec.get("path") != str(path):
        return {"invalid": True}
    return rec


def records(root) -> dict[str, dict]:
    out = {}
    d = registry_dir(root)
    if not d.is_dir():
        return out
    for p in d.glob("*.json"):
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if rec.get("schema") == SCHEMA and isinstance(rec.get("path"), str):
            out[rec["path"]] = rec
    return out


def register(root, path, *, owner: str, kind: str, scope: str = "", ttl_s=..., now=None,
             source: str = "registered", mount=None, hold: str = "") -> dict:
    """Record an owner and TTL for a path on the mount. Refuses what st must never own."""
    path = Path(path).absolute()
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}; one of {', '.join(KINDS)}")
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", owner or ""):
        raise ValueError("owner must be a crew or job name")
    refusal = forbidden(path, mount)
    if refusal:
        raise ValueError(refusal)
    if not path.is_dir() or path.is_symlink():
        raise ValueError("path is not a real directory")
    rec = dict(schema=SCHEMA, path=str(path), owner=owner, kind=kind,
               scope=scope or default_scope(path, kind),
               created=float(now if now is not None else time.time()),
               ttl_s=TTL_S[kind] if ttl_s is ... else ttl_s, source=source)
    if hold:
        # An explicit hold: never reaped, not even its build output, until the
        # owner registers the path again without one (aegis-wye3 D2).
        rec["hold"] = hold
    d = registry_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"{_key(path)}.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True))
    os.replace(tmp, target)
    return rec


def create(root, mount, kind: str, owner: str, name: str, *, ttl_s=..., scope: str = "") -> Path:
    """The one way st makes a directory on the mount: path and record together."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError("name must be one path segment")
    parent = Path(mount) / {"rehearsal": "rehearsals", "restore": "restore",
                            "cold": "cold", "cargo-target": "cargo-targets"}.get(kind, "")
    path = parent / name
    path.mkdir(parents=True, exist_ok=False)
    register(root, path, owner=owner, kind=kind, scope=scope, ttl_s=ttl_s,
             source="created", mount=mount)
    return path


def default_scope(path: Path, kind: str) -> str:
    """Rehearsal scope = the name without its trailing version or date."""
    name = path.name
    if kind == "rehearsal":
        # Only a real version (x.y[.z], vN) or a date is a generation suffix:
        # `aegis-4f4` is a scope, not `aegis-4f` at version 4.
        return re.sub(r"[-_.](v?\d+(\.\d+)+|v\d+|\d{8}(t\d+z)?)$", "", name, flags=re.I) or name
    return name


# --- safety ----------------------------------------------------------------

def _mounts():
    rows = []
    try:
        for line in Path("/proc/self/mounts").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 3:
                rows.append((Path(parts[1].replace("\\040", " ")), parts[2]))
    except OSError:
        pass
    return rows


def fstype(path: Path) -> str | None:
    best, kind = None, None
    for target, fs in _mounts():
        if path == target or target in path.parents:
            if best is None or len(str(target)) > len(str(best)):
                best, kind = target, fs
    return kind


def forbidden(path: Path, mount=None) -> str:
    path = Path(path).absolute()
    for root in FORBIDDEN_ROOTS:
        if path == root or root in path.parents:
            return f"{root} is never managed"
    if any(GAMES.fullmatch(part) for part in path.parts):
        return "games libraries are never managed"
    fs = fstype(path)
    if fs not in LOCAL_FS:
        return f"filesystem {fs or 'unknown'} is never managed"
    if mount is not None:
        mount = Path(mount)
        if not (mount in path.parents):
            return f"outside the managed mount {mount}"
    return ""


# --- observation -------------------------------------------------------------

def du(path: Path, timeout=900) -> int | None:
    """Allocated bytes on one filesystem, like du; None when unreadable or slow."""
    try:
        r = subprocess.run(["ionice", "-c3", "nice", "-n19", "du", "-sxB1", str(path)],
                           capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    try:
        return int(r.stdout.split()[0])
    except (IndexError, ValueError):
        return None


def newest_mtime(path: Path, depth=2) -> float:
    best = 0.0
    stack = [(path, 0)]
    while stack:
        p, d = stack.pop()
        try:
            st = p.lstat()
        except OSError:
            continue
        best = max(best, st.st_mtime)
        if d < depth and p.is_dir() and not p.is_symlink():
            try:
                # .git moves on our own reads (index refresh); it is not activity.
                stack.extend((c, d + 1) for c in p.iterdir() if c.name != ".git")
            except OSError:
                pass
    return best


def build_dirs(path: Path, depth=3) -> list[Path]:
    """Rebuildable output inside a path: cargo targets carry CACHEDIR.TAG (or sit
    beside a Cargo.toml); the other names are caches by name."""
    found = []
    stack = [(path, 0)]
    while stack:
        p, d = stack.pop()
        try:
            children = [c for c in p.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            continue
        for c in children:
            if c.name == "target":
                tag = c / "CACHEDIR.TAG"
                if (tag.is_file() and not tag.is_symlink()) or (p / "Cargo.toml").is_file():
                    found.append(c)
                    continue
            elif c.name in BUILD_NAMES:
                found.append(c)
                continue
            if d + 1 < depth and c.name != ".git":
                stack.append((c, d + 1))
    return found


def git_checkouts(path: Path, depth=2) -> list[Path]:
    out = []
    stack = [(path, 0)]
    while stack:
        p, d = stack.pop()
        if (p / ".git").exists():
            out.append(p)
            continue
        if d < depth:
            try:
                stack.extend((c, d + 1) for c in p.iterdir()
                             if c.is_dir() and not c.is_symlink() and c.name not in BUILD_NAMES)
            except OSError:
                pass
    return out


def git(*args):
    return subprocess.run(["git", "--no-optional-locks", *map(str, args)], capture_output=True,
                          text=True, timeout=60)


def stash_is_own(subject: str, branch: str, head: str):
    """True when a stash subject (`git stash list --format=%gs`) is this tree's
    work, False when it names another branch or commit, None when it cannot
    tell. On a branch, the subject must name that branch. Detached, git writes
    "(no branch)" and, for an unnamed stash, the abbreviated HEAD it was taken
    on: that must be this tree's HEAD; a named detached stash carries no commit,
    so whose it is stays unknown."""
    if branch:
        return bool(re.match(rf"(WIP on|On) {re.escape(branch)}:", subject))
    wip = re.match(r"WIP on \(no branch\): ([0-9a-f]{4,40}) ", subject + " ")
    if wip:
        return bool(head) and head.startswith(wip.group(1))
    if subject.startswith("On (no branch):"):
        return None
    return False


def own_stashes(checkout: Path, run=git) -> list[str]:
    """The stash OIDs that are this checkout's own work; ValueError when unknown.
    Stashes live in the repository, not the worktree: `git stash list` in a
    linked worktree lists every stash of the shared repo (2026-12-12: 24 quipu
    stashes held 758 unrelated eph trees, 270G; one dearing stash in the aegis
    source repo held every orphan tree of that repo). In a linked worktree only
    a stash stash_is_own accepts is its work, and deleting the tree leaves even
    that stash in the common repository. A primary checkout (.git is a
    directory) owns the whole stash list."""
    listing = run("-C", checkout, "stash", "list", "--format=%H%x00%gs")
    if listing.returncode:
        raise ValueError("stash list unreadable")
    rows = [line.split("\0", 1) for line in listing.stdout.splitlines() if line]
    if any(len(row) != 2 for row in rows):
        raise ValueError("stash list unparseable")
    if (checkout / ".git").is_dir():
        return [oid for oid, _ in rows]
    if not rows:
        return []
    branch = run("-C", checkout, "branch", "--show-current")
    head = run("-C", checkout, "rev-parse", "HEAD")
    if branch.returncode or head.returncode:
        raise ValueError("branch or HEAD unreadable")
    own = []
    for oid, subject in rows:
        verdict = stash_is_own(subject, branch.stdout.strip(), head.stdout.strip())
        if verdict is None:
            raise ValueError("detached stash owner unknown")
        if verdict:
            own.append(oid)
    return own


def own_stash(checkout: Path, run=git) -> str:
    """'' when the checkout has no stash of its own (own_stashes), else why it holds."""
    try:
        return "stash" if own_stashes(checkout, run) else ""
    except ValueError:
        return "stash unknown"


def sync_state(checkout: Path, run=git) -> str:
    """'' when clean and pushed with no stash of its own; otherwise why it holds work.
    The n27d.11 observations, with stashes scoped to the worktree (own_stash)."""
    for key, args in (("dirty", ("status", "--porcelain", "--untracked-files=normal")),
                      ("unpushed", ("rev-list", "-n1", "HEAD", "--not", "--remotes"))):
        try:
            r = run("-C", checkout, *args)
        except (subprocess.TimeoutExpired, OSError):
            return f"{key} unknown"
        if r.returncode:
            return f"{key} unknown"
        if r.stdout.strip():
            return key
    try:
        return own_stash(checkout, run)
    except (subprocess.TimeoutExpired, OSError):
        return "stash unknown"


def open_paths(proc=Path("/proc")) -> tuple[set[str], bool]:
    """One pass over our own processes: every cwd and open file. The bool is
    True when a crew tool could not be read (then nothing is provably idle).
    The exemptions and the unreadable rule are event_cleanup.in_use's."""
    from . import event_cleanup as ec
    seen, unknown = set(), False
    uid = os.getuid()
    manager = ec.user_manager_pid()
    for p in proc.iterdir():
        if not p.name.isdecimal():
            continue
        try:
            if p.stat().st_uid != uid:
                continue
            if ec.is_user_manager(p, manager) or ec.quiescent_process(p, manager):
                continue
            if ec.noncrew_identity(ec.process_exe(p)):
                continue
            unreadable = False
            for link in ec.process_links(p):
                try:
                    t = os.readlink(link).removesuffix(" (deleted)")
                except FileNotFoundError:
                    continue
                except OSError:
                    unreadable = True
                    continue
                if t.startswith("/"):
                    seen.add(t)
            if unreadable and ec.unreadable_blocks(p):
                unknown = True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            if ec.unreadable_blocks(p):
                unknown = True
    return seen, unknown


def in_use(path: Path, opened: set[str]) -> bool:
    prefix = str(path).rstrip("/") + "/"
    return any(o == str(path) or o.startswith(prefix) for o in opened)


# --- inventory ----------------------------------------------------------------

def eph_index(st_root) -> dict[str, dict]:
    """Eph job trees by path, from the job ledger."""
    out = {}
    try:
        from . import ephemeral
        for rec in ephemeral.records(st_root):
            trees = [rec.get("workspace")] + [e.get("workspace") for e in rec.get("worktrees", [])]
            for t in trees:
                if t:
                    out[str(Path(t))] = rec
    except Exception:  # noqa: BLE001 - an unreadable ledger leaves owners unknown
        pass
    return out


def inventory(mount: Path) -> list[tuple[Path, str]]:
    """(path, kind guess) for every unit the lifecycle manages."""
    from . import discard
    units = []
    for top in sorted(mount.iterdir()):
        if top.is_symlink() or not top.is_dir() or top.name in ("lost+found",):
            continue
        name = top.name
        if name == "worktrees":
            for repo in sorted(top.iterdir()):
                if repo.is_dir() and not repo.is_symlink():
                    if repo.name == ".rescue-archives":
                        units.extend((a, "crew-scratch") for a in sorted(repo.iterdir())
                                     if a.is_dir() and not a.is_symlink())
                    elif repo.name.endswith("-wt"):
                        for t in sorted(repo.iterdir()):
                            if t.is_dir() and not t.is_symlink():
                                units.append((t, "eph-worktree" if looks_like_job(t.name)
                                              else "crew-worktree"))
                    else:
                        units.append((repo, "crew-worktree"))
        elif name in ("rehearsals", "restore", "cold", "cargo-targets", "crew-retire-bundles"):
            kind = {"rehearsals": "rehearsal", "restore": "restore", "cold": "cold",
                    "cargo-targets": "cargo-target", "crew-retire-bundles": "bundle"}[name]
            for c in sorted(top.iterdir()):
                if c.is_dir() and not c.is_symlink():
                    units.append((c, kind))
        else:
            units.append((top, "crew-scratch"))
    # An ended job's discarded folder has its own receipt and its own deletion.
    return [unit for unit in units if not unit[0].name.startswith(discard.PREFIX)]


def inferred_owner(path: Path, crew: set[str]) -> str:
    head = path.name.split("-", 1)[0].lower()
    return head if head in crew else ""


def assess(path: Path, kind: str, *, rec, job, crew, opened, open_unknown, now,
           pressure: bool, keep_newest: bool, run=git) -> dict:
    row = dict(path=str(path), kind=kind, bytes=du(path), build_bytes=0,
               mtime=newest_mtime(path))
    refusal = forbidden(path)
    if refusal:
        row.update(owner="", decision="keep", reason=refusal)
        return row
    if rec and not rec.get("invalid"):
        row["owner"], row["owner_source"] = rec["owner"], "record"
        kind = row["kind"] = rec["kind"]
        if rec.get("hold"):
            row.update(decision="keep", reason=f"held: {rec['hold']}")
            return row
    elif job is not None:
        row["owner"], row["owner_source"] = job.get("name", ""), "eph-ledger"
    else:
        row["owner"], row["owner_source"] = "", "none"
        row["inferred_owner"] = inferred_owner(path, crew)
    builds = build_dirs(path) if kind != "bundle" else []
    row["build_bytes"] = sum((du(b) or 0) for b in builds)
    if not os.access(path, os.W_OK) or not os.access(path.parent, os.W_OK):
        row.update(decision="keep", reason="not writable by st (root-owned)")
        return row
    if open_unknown:
        busy = None
    else:
        busy = in_use(path, opened)
    if busy:
        row.update(decision="keep", reason="open file or cwd inside (live)")
        return row
    if busy is None:
        row.update(decision="keep", reason="process table unreadable: liveness UNKNOWN")
        return row
    if row["owner_source"] == "none":
        row.update(decision="keep", reason="unknown owner: register to manage")
        return row
    if kind == "eph-worktree":
        state = job.get("state") if job else "registered"
        if job is not None and state != "done":
            row.update(decision="keep", reason="eph job live")
            return row
    if kind == "bundle":
        row.update(decision="keep", reason="preservation archive: owner releases it")
        return row
    if kind in ROOT_LANE:
        row.update(decision="keep", reason="root lane owns deletion")
        return row
    ttl = (rec or {}).get("ttl_s", TTL_S.get(kind)) if rec else TTL_S.get(kind)
    created = (rec or {}).get("created") or row["mtime"]
    expired = ttl is not None and now - max(created, row["mtime"]) > ttl
    if kind == "rehearsal":
        expired = not keep_newest
    if kind == "eph-worktree" and job is not None:
        try:
            from .ephemeral import retain_until
            until = retain_until(job)
        except Exception:  # noqa: BLE001
            until = None
        expired = until is None or now >= until
    reclaim_build = row["build_bytes"] if (builds and (expired or pressure or kind == "eph-worktree")) else 0
    # Under pressure only regenerable or recoverable storage goes before its TTL:
    # a crew's live scratch loses its build output, never its evidence.
    if not (expired or (pressure and kind in PRESSURE_WHOLE)):
        row.update(decision="build-only" if reclaim_build else "keep",
                   reason="within TTL" if ttl is not None else "no age TTL for this kind",
                   reclaim=reclaim_build)
        return row
    held = [f"{c.relative_to(path) if c != path else '.'}: {s}"
            for c in git_checkouts(path) for s in [sync_state(c, run)] if s]
    if held:
        row.update(decision="build-only" if reclaim_build else "keep",
                   reason="holds unsynced work: " + "; ".join(held[:3]), reclaim=reclaim_build)
        return row
    row.update(decision="delete", reason="expired" if expired else "pressure",
               reclaim=row["bytes"] or 0)
    return row


def scan(mount, st_root, *, crew, now=None, pressure=False, workers=6, units=None,
         reap_only=False) -> list[dict]:
    mount = Path(mount)
    now = time.time() if now is None else now
    recs = records(st_root)
    jobs = eph_index(st_root)
    opened, open_unknown = open_paths()
    units = inventory(mount) if units is None else units
    # Rehearsals: the newest N per scope are kept.
    newest = {}
    for path, kind in units:
        if kind == "rehearsal":
            scope = (recs.get(str(path)) or {}).get("scope") or default_scope(path, kind)
            newest.setdefault(scope, []).append((newest_mtime(path), path))
    keep = {p for rows in newest.values()
            for _m, p in sorted(rows, reverse=True)[:REHEARSALS_KEEP]}

    if reap_only:
        # Rank rehearsals against the complete inventory first. The report
        # measures unknown owners too, but cleanup can never reclaim them.
        # Job trees have their own reaper with separate retention proofs.
        units = [(path, kind) for path, kind in units
                 if (rec := recs.get(str(path))) and not rec.get("hold")
                 and rec["kind"] not in (*ROOT_LANE, "bundle", "eph-worktree")
                 and str(path) not in jobs]

    def one(unit):
        path, kind = unit
        return assess(path, kind, rec=recs.get(str(path)), job=jobs.get(str(path)), crew=crew,
                      opened=opened, open_unknown=open_unknown, now=now, pressure=pressure,
                      keep_newest=path in keep)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, units))


# --- reap -------------------------------------------------------------------------

def lock_path(st_root) -> Path:
    # The same lock the event cleanup holds, so the two never race on one tree.
    return Path(st_root) / "cleanup" / "lock"


def _rm(path: Path, state=None) -> bool:
    """Remove a path; linked worktrees inside it are pruned from their repository.

    The cleanup lock (bounded, pid-stamped) covers only the local removal: git
    runs before and after it, never under it (#1211)."""
    import shutil
    from . import event_cleanup as ec
    commons = set()
    for c in git_checkouts(path):
        if (c / ".git").is_file():
            r = git("-C", c, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if r.returncode == 0 and r.stdout.strip():
                commons.add(r.stdout.strip())
    if state is None:
        shutil.rmtree(path, ignore_errors=True)
    else:
        with ec.held(state):
            shutil.rmtree(path, ignore_errors=True)
    for common in commons:
        git("--git-dir", common, "worktree", "prune")
    return not path.exists()


def reap(mount, st_root, *, crew, trigger: str, floor_gb: int, now=None, dry_run=True,
         usage=None, workers=6, units=None, log=print) -> dict:
    """One reaper pass. `trigger` is the proved event: 'job-end' or 'pressure'.

    Build output first (oldest first), then whole paths (oldest first). Under
    pressure it stops once free space is back above floor + headroom. Every
    deletion re-observes liveness and sync immediately before it acts."""
    import shutil
    if not dry_run:
        from . import job_caller
        job_caller.require(st_root, "reclaim fleet storage")
    mount = Path(mount)
    usage = usage or shutil.disk_usage
    target = (floor_gb + PRESSURE_HEADROOM_GB) * GB
    pressure = trigger == "pressure"
    lp = lock_path(st_root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    freed = dict(build=0, whole=0)
    actions = []
    from . import event_cleanup as ec
    # Scans, git and du run outside the cleanup lock; it is held only around
    # each local removal, bounded, so a spawn never waits behind a pass (#1211).
    try:
        rows = scan(mount, st_root, crew=crew, now=now, pressure=pressure, workers=workers,
                    units=units, reap_only=True)
        order = sorted(rows, key=lambda r: r.get("mtime") or 0)

        def enough():
            return pressure and usage(mount).free >= target

        # Eph job trees are the eph reaper's (rescue push, retention, receipts).
        order = [r for r in order if r["kind"] != "eph-worktree"]
        for r in order:
            if enough():
                break
            if r.get("decision") not in ("build-only", "delete") or not r.get("build_bytes"):
                continue
            for b in build_dirs(Path(r["path"])):
                if enough():
                    break
                opened, unknown = open_paths()
                if unknown or in_use(b, opened):
                    actions.append(dict(path=str(b), action="kept", reason="live or UNKNOWN"))
                    continue
                n = du(b) or 0
                if dry_run or _rm(b, lp.parent):
                    freed["build"] += n
                    actions.append(dict(path=str(b), owner=r.get("owner"), action="build",
                                        bytes=n, dry_run=dry_run))
        for r in order:
            if enough():
                break
            if r.get("decision") != "delete":
                continue
            path = Path(r["path"])
            opened, unknown = open_paths()
            held = [c for c in git_checkouts(path) if sync_state(c)]
            if unknown or in_use(path, opened) or held or forbidden(path, mount):
                actions.append(dict(path=str(path), action="kept", reason="re-check refused"))
                continue
            n = du(path) or 0
            if dry_run or _rm(path, lp.parent):
                freed["whole"] += n
                actions.append(dict(path=str(path), owner=r.get("owner"), action="delete",
                                    bytes=n, dry_run=dry_run))
                if not dry_run:
                    rec = registry_dir(st_root) / f"{_key(path)}.json"
                    rec.unlink(missing_ok=True)
    except ec.LockBusy as error:
        actions.append(dict(action="stopped", reason=f"cleanup refused: {error}"))
    if not dry_run:
        _count(st_root, trigger, freed["build"] + freed["whole"])
    for a in actions:
        log(json.dumps(a, sort_keys=True))
    result = dict(trigger=trigger, freed=freed, actions=actions, dry_run=dry_run)
    if pressure and not dry_run:
        free = usage(mount).free
        if free < target:
            result["shortfall_bytes"] = target - free
            log(json.dumps(dict(trigger=trigger, free_bytes=free, target_bytes=target,
                                shortfall_bytes=target - free)))
    return result


def _count(st_root, trigger, n):
    p = Path(st_root) / "storage" / "reaped.json"
    try:
        totals = json.loads(p.read_text())
    except (OSError, ValueError):
        totals = {}
    totals[trigger] = int(totals.get(trigger, 0)) + int(n)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(totals, sort_keys=True))
    os.replace(tmp, p)


def metrics(st_root, rows=None) -> str:
    """<prefix>_eph_reaped_bytes_total{trigger} and, given a scan, bytes by kind and decision."""
    from .deployment_values import metrics_prefix
    p = metrics_prefix(st_root)
    out = [f"# TYPE {p}_eph_reaped_bytes_total counter"]
    try:
        totals = json.loads((Path(st_root) / "storage" / "reaped.json").read_text())
    except FileNotFoundError:
        totals = {}
    except (OSError, ValueError):
        return f"# {p}_eph_reaped_bytes_total UNKNOWN\n"
    for t in ("job-end", "pressure"):
        out.append(f'{p}_eph_reaped_bytes_total{{trigger="{t}"}} {int(totals.get(t, 0))}')
    if rows is not None:
        out.append(f"# TYPE {p}_eph_storage_bytes gauge")
        agg = {}
        for r in rows:
            k = (r["kind"], r.get("decision", "keep"))
            agg[k] = agg.get(k, 0) + (r.get("bytes") or 0)
        for (kind, decision), n in sorted(agg.items()):
            out.append(f'{p}_eph_storage_bytes{{kind="{kind}",decision="{decision}"}} {n}')
    return "\n".join(out) + "\n"


# --- events -------------------------------------------------------------------

PRESSURE_INTERVAL_S = 600


def registered_units(st_root) -> list[tuple[Path, str]]:
    return [(Path(p), r["kind"]) for p, r in sorted(records(st_root).items())
            if Path(p).is_dir()]


def on_event(st_root, *, mount, floor_gb: int, crew=frozenset(), job_end: bool, usage=None,
             now=None, log=print) -> dict | None:
    """The only callers: a job's end and a spawn or drain seeing disk pressure.

    Job end reaps registered paths whose TTL has passed (cheap: records only).
    Pressure (free below floor + headroom) ranks the full inventory, at most once
    per PRESSURE_INTERVAL_S. Only eligible registered paths need sizing."""
    import shutil
    if not mount or not Path(mount).is_dir():
        return None
    usage = usage or shutil.disk_usage
    now = time.time() if now is None else now
    free = usage(mount).free
    if floor_gb > 0 and free < (floor_gb + PRESSURE_HEADROOM_GB) * GB:
        stamp = Path(st_root) / "storage" / "pressure-at"
        try:
            last = float(stamp.read_text())
        except (OSError, ValueError):
            last = 0.0
        if now - last >= PRESSURE_INTERVAL_S:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(str(now))
            return reap(mount, st_root, crew=crew, trigger="pressure", floor_gb=floor_gb,
                        now=now, dry_run=False, usage=usage, log=log)
    if job_end:
        return reap(mount, st_root, crew=crew, trigger="job-end", floor_gb=floor_gb, now=now,
                    dry_run=False, usage=usage, units=registered_units(st_root), log=log)
    return None


def managed_mount(policy, st_root) -> Path | None:
    """The mount the disk floor watches (the worktree storage), walked up to its mountpoint."""
    from . import disk
    path, blind = disk.watched_path(policy, st_root)
    if blind:
        return None
    path = Path(path)
    while not os.path.ismount(path) and path != path.parent:
        path = path.parent
    return None if path == Path("/") else path


def event(st_root, policy, *, job_end: bool, log=None) -> dict | None:
    """Best-effort hook for st's own events; a failure never blocks a spawn or a teardown."""
    from . import job_caller
    if why := job_caller.refusal(st_root, "reclaim fleet storage"):
        print(f"  storage: refused: {why}", file=sys.stderr)
        return None
    try:
        floor = int(getattr(policy, "disk_floor_gb", 0) or 0)
        mount = managed_mount(policy, st_root)
        if mount is None or forbidden(mount / "x"):
            return None
        return on_event(st_root, mount=mount, floor_gb=floor, job_end=job_end,
                        log=log or (lambda line: print(f"  storage: {line}", file=sys.stderr)))
    except Exception as error:  # noqa: BLE001
        print(f"  storage: lifecycle pass UNKNOWN ({type(error).__name__})", file=sys.stderr)
        return None


# --- report -------------------------------------------------------------------

def _g(n) -> str:
    return "?" if n is None else f"{n / GB:.1f}G"


def report(rows: list[dict], *, mount, free_bytes=None) -> str:
    lines = []
    by_owner, by_kind = {}, {}
    for r in rows:
        who = r.get("owner") or (f"unknown ({r['inferred_owner']}?)" if r.get("inferred_owner")
                                 else "unknown")
        o = by_owner.setdefault(who, dict(n=0, bytes=0, build=0, reclaim=0, delete=0))
        o["n"] += 1
        o["bytes"] += r.get("bytes") or 0
        o["build"] += r.get("build_bytes") or 0
        o["reclaim"] += r.get("reclaim") or 0
        o["delete"] += 1 if r.get("decision") == "delete" else 0
        k = by_kind.setdefault(r["kind"], dict(n=0, bytes=0, build=0, reclaim=0))
        k["n"] += 1
        k["bytes"] += r.get("bytes") or 0
        k["build"] += r.get("build_bytes") or 0
        k["reclaim"] += r.get("reclaim") or 0
    total = sum(r.get("reclaim") or 0 for r in rows)
    lines.append(f"st storage dry-run on {mount}: {len(rows)} paths, would reclaim {_g(total)}"
                 + (f" (free now {_g(free_bytes)})" if free_bytes is not None else ""))
    lines.append("by kind: kind paths bytes build-output would-reclaim")
    for k, v in sorted(by_kind.items(), key=lambda kv: -kv[1]["bytes"]):
        lines.append(f"  {k} {v['n']} {_g(v['bytes'])} {_g(v['build'])} {_g(v['reclaim'])}")
    lines.append("by owner: owner paths bytes build-output would-reclaim deletes")
    for k, v in sorted(by_owner.items(), key=lambda kv: -kv[1]["bytes"]):
        lines.append(f"  {k} {v['n']} {_g(v['bytes'])} {_g(v['build'])} {_g(v['reclaim'])} {v['delete']}")
    return "\n".join(lines)


def main(argv=None, *, root=None, policy=None) -> int:
    """`st ops hygiene --storage scan|register ...` (aegis-wye3 D1), or `python3 -m`."""
    mount = None
    if root is not None and policy is not None:
        mount = managed_mount(policy, root)
    ap = argparse.ArgumentParser(prog="st ops hygiene --storage")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="dry-run: what the lifecycle would reclaim, by owner")
    s.add_argument("--mount", default=str(mount) if mount else None, required=mount is None)
    s.add_argument("--root", default=root, required=root is None,
                   help="the st root (ledger and records)")
    s.add_argument("--crew", default="", help="comma-separated crew names for owner inference")
    s.add_argument("--pressure", action="store_true", help="assess as if below floor+headroom")
    s.add_argument("--json", dest="json_out", help="write per-path rows here")
    s.add_argument("--workers", type=int, default=6)
    r = sub.add_parser("register", help="adopt an existing directory: owner, kind, TTL")
    r.add_argument("path")
    r.add_argument("--root", default=root, required=root is None)
    r.add_argument("--owner", required=True)
    r.add_argument("--kind", required=True, choices=KINDS)
    r.add_argument("--ttl-hours", type=float)
    r.add_argument("--mount", default=str(mount) if mount else None, required=mount is None)
    r.add_argument("--hold", default="",
                   help="never reap until registered again without a hold, e.g. 'until the rehearsal completes'")
    a = ap.parse_args(argv)
    if a.cmd == "register":
        ttl = ... if a.ttl_hours is None else int(a.ttl_hours * HOUR)
        rec = register(a.root, a.path, owner=a.owner, kind=a.kind, ttl_s=ttl, mount=a.mount,
                       hold=a.hold)
        print(json.dumps(rec, sort_keys=True))
        return 0
    crew = {c.strip() for c in a.crew.split(",") if c.strip()}
    rows = scan(a.mount, a.root, crew=crew, pressure=a.pressure, workers=a.workers)
    import shutil
    free = shutil.disk_usage(a.mount).free
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(rows, indent=1, sort_keys=True))
    print(report(rows, mount=a.mount, free_bytes=free))
    return 0


if __name__ == "__main__":
    sys.exit(main())
