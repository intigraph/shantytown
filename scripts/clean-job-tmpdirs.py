#!/usr/bin/env python3
"""Remove leftover job temp directories (/tmp/stj-<16 hex>) that hold no data.

Prints a count and removes nothing unless --apply is given. A directory goes only if

  * it is a real directory, ours, mode 0700, and untouched for --min-age-hours;
  * it is empty, or holds only the `run` directory st makes, with nothing in it
    but the `bus` and `systemd` links. Any other entry keeps it;
  * no unfinished job in any --root ledger owns it, and no process we can see
    names it or has it open.

An unreadable ledger or /proc stops the run. Removal uses unlink on those two
links and rmdir, never a recursive delete, so anything written meanwhile
survives. Name every st root on the host: a job in an unnamed root is protected
only by the age, content and process checks.
"""
import argparse
import collections
import os
import re
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shantytown import ephemeral as eph  # noqa: E402

NAME = re.compile(r"stj-[0-9a-f]{16}")
FIND = re.compile(rb"stj-[0-9a-f]{16}")
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def job_owned(roots):
    """Names owned by jobs that have not finished. Raises if a ledger is unreadable."""
    names = set()
    for root in roots:
        if not eph.ledger_dir(root).is_dir():
            raise OSError(f"no job ledger under {root}")
        for rec in eph.records(root, strict=True):
            if rec.get("state") != eph.DONE and (path := eph.job_tmpdir(rec)):
                names.add(path.name)
    return names


def process_held(proc=Path("/proc")):
    """Names in our processes' arguments, environment, cwd or open files."""
    names = set()
    pids = [p for p in proc.iterdir() if p.name.isdecimal()]
    if not pids:
        raise OSError(f"no processes under {proc}")
    for pid in pids:
        try:
            if pid.stat().st_uid != os.getuid():
                continue
            seen = []
            for name in ("cmdline", "environ"):
                try:
                    seen.append((pid / name).read_bytes())
                except PermissionError:
                    pass
            links = [pid / "cwd", pid / "root"]
            try:
                links += list((pid / "fd").iterdir())
            except PermissionError:
                pass
            for link in links:
                try:
                    seen.append(os.fsencode(os.readlink(link)))
                except (FileNotFoundError, PermissionError):
                    pass
        except (FileNotFoundError, ProcessLookupError):
            continue  # it exited
        for text in seen:
            names.update(n.decode() for n in FIND.findall(text))
    # A bound socket's path is not a readlink target.
    names.update(n.decode() for n in FIND.findall((proc / "net" / "unix").read_bytes()))
    return names


def _private(fd):
    info = os.fstat(fd)
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700


def _still(fd, name, parent):
    """name must still be the directory we checked, not a replacement."""
    if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
        raise OSError(0, "replaced")


def clean(parent, name, before, apply):
    """Remove one directory, or say why it stays."""
    try:
        top = os.open(name, FLAGS, dir_fd=parent)
    except OSError:
        return "kept: not a plain directory"
    run = None
    try:
        if not _private(top):
            return "kept: unexpected owner or mode"
        entries = os.listdir(top)
        if entries not in ([], ["run"]):
            return "kept: holds files"
        newest = os.fstat(top).st_mtime
        links = []
        if entries:
            try:
                run = os.open("run", FLAGS, dir_fd=top)
            except OSError:
                return "kept: holds files"
            links = os.listdir(run)
            newest = max(newest, os.fstat(run).st_mtime)
            if not _private(run) or any(
                    link not in eph.JOB_RUNTIME_LINKS
                    or not stat.S_ISLNK(os.stat(link, dir_fd=run, follow_symlinks=False).st_mode)
                    for link in links):
                return "kept: holds files"
        if newest > before:
            return "kept: recent"
        if not apply:
            return "would remove"
        _still(top, name, parent)
        for link in links:
            os.unlink(link, dir_fd=run)
        if run is not None:
            _still(run, "run", top)
            os.rmdir("run", dir_fd=top)
        _still(top, name, parent)
        os.rmdir(name, dir_fd=parent)
        return "removed"
    except OSError as error:
        return f"kept: changed during the check ({error.strerror})"
    finally:
        os.close(top)
        if run is not None:
            os.close(run)


def sweep(directory, roots, *, min_age, apply=False, proc=Path("/proc")):
    counts = collections.Counter()
    before = time.time() - min_age
    # List first: a job that starts later is not in the list.
    names = sorted(n for n in os.listdir(directory) if NAME.fullmatch(n))
    held = process_held(proc) | job_owned(roots)
    parent = os.open(directory, FLAGS)
    try:
        for name in names:
            counts["kept: in use" if name in held else clean(parent, name, before, apply)] += 1
    finally:
        os.close(parent)
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", action="append", required=True, help="an st root; repeat for each one on the host")
    ap.add_argument("--min-age-hours", type=float, default=24)
    ap.add_argument("--apply", action="store_true", help="remove; the default only counts")
    args = ap.parse_args(argv)
    if args.min_age_hours < 1:
        ap.error("--min-age-hours must be at least 1")
    try:
        counts = sweep("/tmp", args.root, min_age=args.min_age_hours * 3600, apply=args.apply)
    except (OSError, ValueError, eph.Refused) as error:
        print(f"refused, nothing removed: {error}", file=sys.stderr)
        return 2
    for reason, count in sorted(counts.items()):
        print(f"{count:7} {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
