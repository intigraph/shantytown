"""Remove the scratch folder Claude Code made for a job once that job has ended.

Claude Code gives each session `/tmp/claude-<uid>/s/<12 digits>/`. st's job TMPDIR is a
different folder, so nothing removed these: one host kept 50 GiB of them per 12 hours.

A finished job's folder goes on the next tend pass; that of a blocked, failed or stopped job is
evidence and stays KEEP_S. Always kept: a live session, a folder in use, one that the job result
names, a mount inside, and git work that exists nowhere else (`scratch_git_work`). A question
without an answer keeps the folder and is asked again after RETRY_S.

A job placed on another disk (`job_tmp.reserve`) has one folder there, named in its record, for
TMPDIR and for Claude Code's files. That whole folder is st's own, so it goes at the job's
teardown, or on a later pass if a guard kept it, whatever `scratch_reap` says about /tmp.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time

from . import event_cleanup, job_tmp, scratch_git_work

MODES = ("off", "list", "remove")
FINISHED = ("done", "approve", "request-changes")
KEEP_S = 2 * 24 * 3600
RETRY_S = 3600
#: One pass: this many folders and seconds. It runs on the tend path.
BATCH = 8
BUDGET_S = 60
GIT_S = 60
USAGE_TIMEOUT_S = 2
#: At a teardown, with a slot and maybe a fleet pass waiting. What needs longer is kept and
#: looked at again by the sweep.
END_USAGE_S = 5
END_GIT_S = 10
_SESSION = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Kept(Exception):
    """Why a folder stays."""


def folder_name(session: str) -> str:
    """Claude Code's folder for a session: sha256, first 16 hex digits, modulo 10^12."""
    return f"{int(hashlib.sha256(session.encode()).hexdigest()[:16], 16) % 10**12:012d}"


def base() -> Path:
    # macOS: /tmp is a link to /private/tmp. Resolve once, so no folder is seen twice.
    return Path("/tmp").resolve() / f"claude-{os.getuid()}" / "s"


def _session_names(rec: dict, home: Path) -> list[str]:
    """Folder names of the sessions that ran in this job's own workspace."""
    from .stats import _claude_project_dir
    workspace = rec.get("workspace")
    if not workspace or Path(workspace).name != rec["name"]:
        return []
    return [folder_name(path.stem)
            for path in (home / "projects" / _claude_project_dir(workspace)).glob("*.jsonl")
            if _SESSION.fullmatch(path.stem)]


def _real_dir(folder: Path) -> bool:
    return folder.is_dir() and not folder.is_symlink()


def folders(rec: dict, home: Path, root: Path) -> list[Path]:
    """The scratch folders in /tmp of the sessions that ran in this job's own workspace."""
    # Only a job's own tree. A shared checkout has other people's sessions.
    if not rec.get("worktree_of"):
        return []
    return [folder for name in _session_names(rec, home) if _real_dir(folder := root / name)]


def places(rec: dict, home: Path, root: Path) -> list[Path]:
    """What the clean-up looks at: the reserved folder of a placed job, else those in /tmp."""
    placed = job_tmp.claude_folder(rec)
    if placed is None:
        return folders(rec, home, root)
    return [placed] if _real_dir(placed) else []


def _usage(folder: Path, timeout: float) -> dict:
    row = dict(path=str(folder), bytes="unknown")
    try:
        # A partial total from an unreadable subtree can hide a large leftover.
        result = subprocess.run(["du", "-skx", str(folder)], check=True,
                                capture_output=True, timeout=timeout)
        size = int(result.stdout.split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return row
    return dict(path=str(folder), bytes=size, over_500_mib=size > 500 * 1024**2)


def measure_end(root, rec: dict, *, home=None, scratch=None) -> None:
    """Record once what a Claude job occupies as it ends, before anything is removed.

    `scratch_bytes` is the sum over its temporary folders, "unknown" when one cannot be read
    in END_USAGE_S. Only where placement is on: the limits need it, and other records stay as
    they were. Saved before the removal, because a teardown that is run again finds nothing.
    """
    from . import ephemeral as eph
    if (rec.get("harness") != "claude" or "scratch_bytes" in rec or rec.get("requeue_ticket")
            or rec.get("uid_binding")   # another user's files: not ours to read
            or not (rec.get("scratch_identity") or rec.get("scratch_fallback"))):
        return
    home = Path.home() / ".claude" if home is None else Path(home)
    scratch = base() if scratch is None else Path(scratch)
    short = eph.job_tmpdir(rec)
    size, deadline = 0, time.monotonic() + END_USAGE_S
    for folder in {*places(rec, home, scratch), *([short] if short and _real_dir(short) else [])}:
        used = _usage(folder, max(0.01, deadline - time.monotonic()))["bytes"]
        size = "unknown" if "unknown" in (size, used) else size + used
    with eph.lock(root):
        current = eph.read(root, rec["name"])
        if current and "scratch_bytes" not in current:
            eph.write(root, dict(current, scratch_bytes=size))


def observe(root, *, home=None, scratch=None) -> None:
    """Snapshot leftovers once after delivery, independently of cleanup policy."""
    from . import ephemeral as eph, ephemeral_archive

    home = Path.home() / ".claude" if home is None else Path(home)
    scratch = base() if scratch is None else Path(scratch)
    deadline = time.monotonic() + 5
    for rec in eph.records(root, ended=True):
        if time.monotonic() >= deadline:
            break
        if (rec.get("state") != eph.DONE or not rec.get("result") or "scratch_usage" in rec
                or not ephemeral_archive.result_event_delivered(root, rec["name"])):
            continue
        paths = folders(rec, home, scratch)
        if job_tmp.claude_folder(rec):
            paths += places(rec, home, scratch)
        # The launcher's separate TMPDIR can also survive a refused teardown.
        tmp = eph.job_tmpdir(rec)
        if tmp and not tmp.is_symlink() and tmp.is_dir():
            paths.append(tmp)
        previous = rec.get("scratch_usage_progress", [])
        rows = previous.copy()
        measured = {row["path"] for row in rows}
        complete = True
        for path in paths:
            if str(path) in measured:
                continue
            # A short pass budget says nothing about the folder's readability.
            if deadline - time.monotonic() < USAGE_TIMEOUT_S:
                complete = False
                break
            rows.append(_usage(path, USAGE_TIMEOUT_S))
        if not complete and rows == previous:
            break
        with eph.lock(root):
            current = eph.read(root, rec["name"])
            if (not current or current.get("state") != eph.DONE or "scratch_usage" in current
                    or current.get("scratch_usage_progress", []) != previous):
                continue
            if complete:
                current.pop("scratch_usage_progress", None)
                current["scratch_usage"] = dict(at=time.time(), folders=rows)
            else:
                current["scratch_usage_progress"] = rows
            eph.write(root, current)
        if not complete:
            break


def live_folders(home: Path) -> set[str]:
    """Folder names of sessions whose process may still run; raises if a record is unreadable."""
    live = set()
    for path in (home / "sessions").glob("*.json"):
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        pid = int(record["pid"])
        try:
            os.kill(pid, 0)
            started = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except ProcessLookupError:
            continue
        except (OSError, IndexError):
            started = None  # no procfs, or not ours to read: a running number counts as live
        if started is None or started == str(record.get("procStart")):
            live.add(folder_name(record["sessionId"]))
    return live


def due_at(rec: dict) -> float:
    ended = float(rec.get("torn_down_at") or (rec.get("result") or {}).get("at") or time.time())
    return ended if (rec.get("result") or {}).get("verdict") in FINISHED else ended + KEEP_S


def check_quiet(folder: Path, home: Path, busy, sessions=()) -> None:
    if {folder.name, *sessions} & live_folders(home):
        raise Kept("its session is live")
    used = busy(folder)
    if used is not False:
        raise Kept("in use" if used else "process state unknown")


def remove(folder: Path, rec: dict, *, home: Path, dry_run: bool, busy=None) -> int:
    """Free one folder and return its bytes, or raise Kept."""
    busy = busy or event_cleanup.in_use
    if folder.stat().st_uid != os.getuid():
        raise Kept("another owner")
    if folder.name in json.dumps(rec.get("result") or {}):
        raise Kept("the job result names it")
    check_quiet(folder, home, busy)
    if work := scratch_git_work.open_work(folder, GIT_S):
        raise Kept("git work: " + work)
    device, size, seen = folder.stat().st_dev, 0, set()
    closed = []

    def unreadable(error):
        raise error

    # A mount shows as another device, or (a bind of the same one) only as a mount point.
    for path, dirs, files in os.walk(folder, onerror=unreadable):
        if os.path.ismount(path):
            raise Kept("a mount inside")
        for name in [".", *files, *(d for d in dirs if os.path.islink(os.path.join(path, d)))]:
            info = os.lstat(os.path.join(path, name))
            if info.st_dev != device:
                raise Kept("a mount inside")
            if (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                size += info.st_blocks * 512
        if stat.S_IMODE(os.lstat(path).st_mode) & 0o700 != 0o700:
            closed.append(path)
    if dry_run:
        return size
    # The looks above can take a minute: ask again right before the removal.
    check_quiet(folder, home, busy)
    for path in closed:
        os.chmod(path, 0o700)  # a Go module cache is written read-only
    shutil.rmtree(folder)
    return size


def remove_placed(root, folder: Path, rec: dict, *, home: Path, busy=None, git_s=GIT_S) -> None:
    """Free a placed job's folder behind the guards of remove(), through its reservation.

    job_tmp.remove checks device, inode, owner, mode and mounts, and moves the folder aside in
    one step; its files go later. So nothing here walks the tree."""
    busy = busy or event_cleanup.in_use
    if str(folder) in json.dumps(rec.get("result") or {}):
        raise Kept("the job result names it")
    sessions = _session_names(rec, home)
    check_quiet(folder, home, busy, sessions)
    if work := scratch_git_work.open_work(folder, git_s):
        raise Kept("git work: " + work)
    # Git can take a while: ask again right before the removal.
    check_quiet(folder, home, busy, sessions)
    if (said := job_tmp.remove(rec, root)) not in ("removed", "none"):
        raise Kept(said.removeprefix("kept (").removesuffix(")"))


def end(root, rec: dict, *, home=None, busy=None) -> str:
    """A placed job's folder at its teardown: removed, or "kept (why)" for the sweep."""
    from . import ephemeral as eph
    if rec.get("requeue_ticket"):
        # It never ran, and its record is about to go: nothing would name the folder again.
        return job_tmp.remove(rec, root)
    home = Path.home() / ".claude" if home is None else Path(home)
    try:
        folder = job_tmp.claude_folder(rec)
        if not _real_dir(folder):
            return job_tmp.remove(rec, root)
        ran = rec.get("turns") or (rec.get("delivery") or {}).get("state") == "verified"
        if ran and (rec.get("result") or {}).get("verdict") not in FINISHED:
            raise Kept("evidence of an unfinished job")
        if event_cleanup.out_of_time():
            raise Kept("no time left in this pass")
        remove_placed(root, folder, rec, home=home, busy=busy, git_s=END_GIT_S)
        return "removed"
    except Kept as why:
        return f"kept ({why})"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        return f"kept (unknown: {type(error).__name__})"


def sweep(root, policy, *, now=None, home=None, scratch=None, busy=None) -> list[dict]:
    """One bounded pass over ended jobs. Returns a receipt per folder looked at."""
    from . import discard, ephemeral as eph, job_caller
    mode = getattr(policy, "scratch_reap", "off")
    if mode != "off":
        job_caller.require(root, "remove ended jobs' scratch folders")
    now = time.time() if now is None else now
    home = Path.home() / ".claude" if home is None else Path(home)
    scratch = base() if scratch is None else Path(scratch)
    deadline = time.monotonic() + BUDGET_S

    def key(rec):
        return "scratch_reap" if mode == "remove" or job_tmp.claude_folder(rec) else "scratch_list"

    def due(rec):
        last = rec.get(key(rec)) or {}
        return (rec.get("state") == eph.DONE and not last.get("settled")
                and now >= due_at(rec) and now - (last.get("at") or 0) >= RETRY_S)
    # Off, only placed jobs matter, and a damaged record is not news: the pass that reads
    # ended jobs reports it. Each record is read again, and checked, before its folder goes.
    found = (eph.records(root, only=job_tmp.claude_folder) if mode == "off"
             else eph.records(root, ended=True))
    ready = [r for r in found if due(r)]
    ready.sort(key=lambda r: ((r.get(key(r)) or {}).get("at") or 0, r.get("torn_down_at") or 0))
    out = []
    for rec in ready:
        if len(out) >= BATCH or time.monotonic() >= deadline:
            break
        if not places(rec, home, scratch):
            continue  # nothing on this host, or already gone: no ledger write
        job_caller.require(root, "remove ended jobs' scratch folders")
        # The receipt below was the first step that checked the record's file, and
        # by then the folder was gone. Check first, and act on that reading.
        path = eph._path(root, rec["name"])
        try:
            with eph.lock(root):
                rec = eph._read_ended(root, path, repair=True)
        except eph._RECORD_ERRORS as error:
            eph._skip_record(path, error)
            continue
        if not due(rec):
            continue
        rows = []
        placed = job_tmp.claude_folder(rec)
        for folder in places(rec, home, scratch):
            row = dict(path=str(folder), bytes=0)
            try:
                if placed:
                    size = _usage(folder, USAGE_TIMEOUT_S)["bytes"]
                    remove_placed(root, folder, rec, home=home, busy=busy)
                    row["bytes"] = 0 if size == "unknown" else size
                else:
                    row["bytes"] = remove(folder, rec, home=home, dry_run=mode == "list", busy=busy)
                row["result"] = "removed" if placed or mode == "remove" else "would remove"
            except Kept as why:
                row["result"] = f"kept: {why}"
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                row["result"] = f"kept: unknown ({type(error).__name__})"
            rows.append(row)
            out.append(dict(row, name=rec["name"],
                            line=f"{rec['name']}: scratch {folder.name} {row['result']} "
                                 f"({row['bytes'] / 2**20:.0f} MiB)"))
        if not rows:
            continue
        settled = not any(row["result"].startswith("kept") for row in rows)
        with eph.lock(root):
            current = eph.read(root, rec["name"])
            if current and current.get("state") == eph.DONE:
                current[key(rec)] = dict(at=now, settled=settled, folders=rows)
                eph.write(root, current)
        if placed and settled:
            with discard.until(deadline):
                discard.finish(root, rec["name"])
    return out
