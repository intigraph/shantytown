"""Move finished ephemeral job records out of the ledger's hot directory.

MEASURED (2026-12-13): records() parsed every ledger file under the ledger
lock that spawns wait on. 4,146 records, 4,143 of them finished, made one scan
about 0.3 s, and several scans per locked section queued spawns behind each
other for up to 3.9 s. A finished record is moved to
``ephemeral/archive/YYYY-MM/<name>.json`` only once nothing on the hot path can
still need it. It must be DONE with a recorded result, and that result's keyed
event must be marked delivered. Its last tree must be gone, it must have no
settings left to retire and no mini left to settle, and it must have ended more
than ARCHIVE_AFTER_S ago. Tonight's results, which leads and the stop-hook
relay read, stay where they are.

Each move is one rename within the ledger's filesystem, done under the ledger
lock after re-reading the record, so it is atomic per file. Its index row is
appended BEFORE the rename. A crash between the two therefore leaves the record
hot with a row that points nowhere; readers skip that row, and the next pass
moves the record and appends the row again (readers keep the last row per
name). Re-running a pass is idempotent.

History readers ask for the archive explicitly: ``records(root,
include_archive=True, where=...)``. ``where`` filters on the index row (the
keys in INDEX_KEYS plus month, has_outbox, needs_recovery and result_prs), so a lookup by PR, item, ticket or workflow step opens
only the archived files that can match.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import stat
import time
from pathlib import Path
from typing import Callable

ARCHIVE_AFTER_S = 24 * 3600
# One pass moves at most this many records, each under its own short lock hold,
# and stops at the time budget: the first pass over an old ledger drains it in
# a few hourly passes without holding the reaper for long.
ARCHIVE_BATCH = 2000
ARCHIVE_BUDGET_S = 30.0
# After this, a pass starts no further read about an unposted rejection.
REJECTION_READ_BUDGET_S = 10.0
INDEX_KEYS = ("name", "job", "repo", "pr", "head", "forge", "item", "ticket",
              "workflow_run", "step", "requester", "by", "state", "spawned_at",
              "ended_at")
_MONTH = re.compile(r"\d{4}-\d{2}")
ARCHIVE_DIR = "archive"


def archive_dir(root) -> Path:
    from .ephemeral import ledger_dir
    return ledger_dir(root) / ARCHIVE_DIR


def index_path(root) -> Path:
    """Append-only, one row per move (about 200 B). Unbounded by design: about
    4k rows today, growing with the job count. Rotate it per month if it ever
    becomes a cost; a reader keeps the last row per name."""
    return archive_dir(root) / "index.jsonl"


def _months(root) -> list[Path]:
    base = archive_dir(root)
    if base.parent.is_symlink() or base.is_symlink():
        raise OSError("unsafe ledger archive")
    if not base.is_dir():
        return []
    months = []
    for path in base.iterdir():
        if _MONTH.fullmatch(path.name):
            if path.is_symlink():
                raise OSError("unsafe ledger month")
            if path.is_dir():
                months.append(path)
    return sorted(months)


def archived_path(root, name: str) -> Path | None:
    """The archived file of `name`, or None. A stat per month directory."""
    for month in _months(root):
        p = month / f"{name}.json"
        if p.is_symlink() or p.is_file():
            return p
    return None


def archived_names(root) -> set[str]:
    """Every archived job name: directory listings only, nothing is parsed."""
    from .ephemeral import record_files
    return {p.stem for month in _months(root) for p in record_files(month)}


def index_rows(root) -> dict[str, dict]:
    """Index rows by name, the last row winning. A torn last line is skipped.

    Even filtered lookups under the ledger lock scan the entire append-only
    index. ARCHIVE_BATCH bounds new rows per pass, not total scan time.
    """
    rows: dict[str, dict] = {}
    try:
        lines = index_path(root).read_text().splitlines()
    except FileNotFoundError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("name"), str):
            rows[row["name"]] = row
    return rows


def archived_records(root, where: Callable[[dict], bool] | None = None, *,
                     unreadable: list | None = None) -> list[dict]:
    """Archived records. Without `where`, every archived file. With it, only the
    files whose index row matches: a row whose file is missing is a move that
    has not happened yet, and that record is still read from the hot directory.
    `unreadable`, when given, receives each name whose record this could not
    return, including an archived file that the index does not name."""
    from .ephemeral import BINDING_SUFFIX, _read_record, record_files
    out = []
    if where is None:
        paths = [p for month in _months(root) for p in record_files(month)]
    else:
        base = archive_dir(root)
        # Listed before the index is read: a move appends its row first, so a
        # file seen here without a row is a lost row and not a move in progress.
        names = archived_names(root) if unreadable is not None else set()
        rows = index_rows(root)
        if unreadable is not None:
            unreadable.extend(sorted(names - rows.keys()))
        paths = [base / str(row.get("month")) / f"{name}.json"
                 for name, row in sorted(rows.items())
                 if _MONTH.fullmatch(str(row.get("month"))) and Path(name).name == name and where(row)]
    for p in paths:
        if p.name.endswith(BINDING_SUFFIX):
            continue
        try:
            out.append(_read_record(root, p))
        except (OSError, ValueError):
            if unreadable is not None:
                unreadable.append(p.stem)
            continue
    return out


def result_event_delivered(root, name: str) -> bool:
    """The job's keyed result event exists and its recipient marked it delivered."""
    key = hashlib.sha256(f"ephemeral:{name}:result".encode()).hexdigest()
    try:
        event = json.loads((Path(root) / "events" / f"ev-key-{key}.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(event, dict) and event.get("delivered") is True


def _ended(rec: dict) -> float | None:
    result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    ended = rec.get("torn_down_at") or result.get("at") or rec.get("ended_at")
    return float(ended) if isinstance(ended, (int, float)) else None


#: The keep reason of a record whose verdict comment the controller has not posted.
VERDICT_COMMENT_PENDING = "verdict comment not yet posted"


#: The keep reason of a rejection that only this ledger records. It ends when the
#: rejection can hold no landing any more; without that end, every such record
#: stayed hot, and in every census, for ever.
REJECTION_UNPOSTED = "rejection not on the tracker"


def keep_reason(root, rec: dict, now: float, *, over=frozenset()) -> str | None:
    """Why `rec` stays hot, or None when it may be archived. `over` has the
    _rejection_key of each unposted rejection proved to hold nothing."""
    from . import ephemeral as eph
    if rec.get("state") != eph.DONE:
        return "not done"
    if not isinstance(rec.get("result"), dict):
        return "no result"
    if rec.get("startup_retry"):
        return "startup incident pending"
    ended = _ended(rec)
    if ended is None or now - ended <= ARCHIVE_AFTER_S:
        return "ended within the archive window"
    if eph._ended_trees(rec):
        return "tree still on disk"
    mini = rec.get("mini_outcome") if isinstance(rec.get("mini_outcome"), dict) else {}
    if rec.get("mini") and mini.get("phase") != "retired":
        return "mini not retired"
    from .terminal_verification import finalized
    if not finalized(rec):
        # Reap retries the final check from the hot directory only.
        return "final terminal verification pending"
    from .terminal_reconciliation import enabled
    outbox = rec.get("terminal_reconciliation")
    if isinstance(outbox, dict) and outbox.get("state") in ("pending", "unknown") and enabled(root):
        return "terminal reconciliation pending"
    held = (rec.get("end_publication") or {}).get("hold") or {}
    if held.get("pending"):
        return "hold comment pending"
    if held.get("controller") in ("queued", "posting") or held.get("notice_pending"):
        return "controller hold pending"
    from .job_item_status import open_step
    if open_step(rec):
        # The tick retries item status writes from the hot directory only.
        return "item status write pending"
    from . import review_handoff
    if review_handoff.open_(rec) and review_handoff.enabled(root):
        # The drain decides it from the hot directory only.
        return "review handoff pending"
    from .job_evidence import delivery_pending
    if delivery_pending(rec):
        return "result evidence not delivered"
    comment = rec.get("review_comment") if isinstance(rec.get("review_comment"), dict) else {}
    if comment.get("state") in ("queued", "posting"):
        # The controller posts queued verdict comments from hot records only.
        return VERDICT_COMMENT_PENDING
    if rec.get("held_changes") == eph.HELD_QUEUED:
        # The controller reads the draft, and tells its owner, from hot records only.
        return "held draft notice pending"
    from .review_followups import awaits_filing
    if awaits_filing(rec):
        # The reap pass files from hot records only. A board that was down for
        # longer than the archive window lost every filing that waited for it.
        return "review follow-up filing pending"
    # The replacement ticket owns delivery. No result event is emitted
    # for the abandoned launch whose record proved worktree ownership.
    handoff = rec.get("requeued_as") and eph.launch_requeued(rec["result"])
    if not handoff and not result_event_delivered(root, rec["name"]):
        return "result not delivered"
    # Last, so that archive_pass reads the forge only for a record that nothing
    # else keeps.
    if (eph.unposted_rejection(rec) and _landing_gated(rec)
            and _rejection_key(eph, rec) not in over):
        # The ledger holds the only record of this rejection. The landing here
        # and the census for other hosts read it from the hot directory only.
        return REJECTION_UNPOSTED
    return None


def _landing_gated(rec: dict) -> bool:
    """Whether review_gate can ever read this rejection: only the native landing
    asks it. An unknown forge name proves nothing, so that record stays."""
    from . import publication_providers as providers
    provider = providers.lookup(rec.get("forge") or providers.DEFAULT)
    return provider is None or provider.native_landing


def _rejection_key(eph, rec: dict) -> tuple:
    """What an answer about a rejection was read for. The answer is used under a
    later lock, and must not release a record that changed in between."""
    return (rec["name"], rec.get("forge"), rec.get("repo"), str(rec.get("pr")),
            eph.reported_review_head(rec), rec["result"].get("verdict"), rec["result"].get("at"))


def _rejections_over(eph, recs: list[dict], rejection_over) -> tuple[set, list[str]]:
    """(keys of the rejections that can hold no landing any more, names unread).

    Called without the ledger lock: every answer is a forge or tracker read.
    Random order, so that one slow read does not keep the same records unread
    on every pass."""
    over, unread = set(), []
    deadline = time.monotonic() + REJECTION_READ_BUDGET_S
    for rec in random.sample(recs, len(recs)):
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError("read budget spent")
            if rejection_over(rec):
                over.add(_rejection_key(eph, rec))
        except Exception:  # noqa: BLE001 - an unread fact is UNKNOWN, and the record stays
            unread.append(rec["name"])
    return over, unread


def append_index(root, rec: dict, month: str, *, previous=None) -> None:
    row = {k: rec.get(k) for k in INDEX_KEYS}
    row["month"] = month
    row["has_outbox"] = bool(rec.get("terminal_reconciliation"))
    # The row precedes replacement, so a crash must leave either version
    # discoverable by recovery.
    previous = previous or {}
    row["needs_recovery"] = any(
        isinstance(box, dict) and box.get("state") in ("pending", "unknown")
        for box in (previous.get("terminal_reconciliation"), rec.get("terminal_reconciliation")))
    # A publication URL may be the only link to a PR. Store just the
    # references so unrelated results need not be opened during a drain.
    # Until the atomic replacement succeeds, the old URL must still match.
    row["result_prs"] = re.findall(
        r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)",
        json.dumps([previous.get("result"), rec.get("result")]))
    from .ephemeral import _ledger_directory
    with _ledger_directory(root, archive_dir(root), create=True) as directory:
        fd = os.open(index_path(root).name, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
    with os.fdopen(fd, "a+b") as stream:
        # The index is only a lookup hint. Keep appending to older indexes
        # without promoting their contents into publication evidence.
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_nlink != 1:
            raise OSError("unsafe archive index")
        # A torn append must not swallow the next complete lookup row.
        prefix = b""
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                prefix = b"\n"
        stream.write(prefix + json.dumps(row, sort_keys=True).encode() + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def move(root, rec: dict) -> Path:
    """Index, then rename. Caller holds the ledger lock and re-read `rec`."""
    from .ephemeral import _ledger_directory, _path, review_target_path
    ended = _ended(rec) or time.time()
    month = time.strftime("%Y-%m", time.gmtime(ended))
    dest_dir = archive_dir(root) / month
    hot = _path(root, rec["name"])
    dest = dest_dir / hot.name
    with (_ledger_directory(root, hot.parent, create=True) as source,
          _ledger_directory(root, dest_dir, create=True) as target):
        append_index(root, rec, month)
        os.rename(hot.name, dest.name, src_dir_fd=source, dst_dir_fd=target)
    # keep_reason held the record until its verdict comment was settled.
    review_target_path(root, rec["name"]).unlink(missing_ok=True)
    return dest


def restore(root, name: str) -> bool:
    """Move an archived record back to the hot directory. Caller holds the
    ledger lock. Used when a late event makes it pending again (a merge observed
    after archiving), so the hot-only readers that settle it see it. Its stale
    index row then points at a missing file, which readers skip.

    Refused without the lock: write() picks the archived path for an archived
    record, so an unlocked restore between that choice and its os.replace
    would hide the late write behind the older hot copy."""
    from .ephemeral import _ledger_directory, _path, lock_held
    if not lock_held(root):
        raise RuntimeError(f"restore({name}) needs the ledger lock")
    archived = archived_path(root, name)
    hot = _path(root, name)
    if archived is None or hot.exists():
        return False
    with (_ledger_directory(root, archived.parent) as source,
          _ledger_directory(root, hot.parent) as target):
        os.rename(archived.name, hot.name, src_dir_fd=source, dst_dir_fd=target)
    return True


def archive_pass(root, now: float, *, skip=frozenset(), dry_run: bool = False,
                 batch: int = ARCHIVE_BATCH, budget_s: float = ARCHIVE_BUDGET_S,
                 rejection_over=None) -> list[str]:
    """Archive eligible hot records. Selection reads outside the lock; each move
    re-reads its record under the lock and re-judges it there. `skip` names
    records with settings still to retire this pass. `rejection_over(rec)` is
    review_gate.over with its readers bound; without it, or when it raises, an
    unposted rejection stays."""
    from . import ephemeral as eph
    chosen, waiting, rejections = [], [], []
    for r in eph.records(root, ended=True):
        if r.get("name") in skip:
            continue
        reason = keep_reason(root, r, now)
        if reason is None:
            chosen.append(r["name"])
        elif reason == VERDICT_COMMENT_PENDING:
            waiting.append(r["name"])
        elif reason == REJECTION_UNPOSTED:
            rejections.append(r)
    # Otherwise archivable: say so, rather than leave it hot without a word.
    held = ([f"ledger archive: kept {len(waiting)} records hot, verdict comment not yet posted: "
             + ", ".join(sorted(waiting)[:5])] if waiting else [])
    over, unread = _rejections_over(eph, rejections, rejection_over) if rejection_over else (set(), [])
    chosen += [r["name"] for r in rejections if _rejection_key(eph, r) in over]
    if unread:
        held.append(f"ledger archive: kept {len(unread)} records hot, rejection not on the tracker and "
                    "its pull request or reviews UNKNOWN: " + ", ".join(sorted(unread)[:5]))
    # From here, so that a slow read above cannot stop every move.
    deadline = time.monotonic() + budget_s
    if not chosen:
        return held
    if dry_run:
        return held + [f"ledger archive: would move {len(chosen)} finished records"]
    moved = 0
    for name in chosen:
        if moved >= batch or time.monotonic() >= deadline:
            break
        try:
            with eph.lock(root):
                try:
                    path = eph._path(root, name)
                    rec = eph._read_ended(root, path, repair=True)
                except eph._RECORD_ERRORS as error:
                    eph._skip_record(path, error)
                    continue
                if keep_reason(root, rec, now, over=over) is not None:
                    continue
                move(root, rec)
                moved += 1
        except (OSError, ValueError, eph.Refused) as error:
            return held + [f"ledger archive: moved {moved}, stopped at {name} "
                           f"({type(error).__name__}); the rest stay hot"]
    left = len(chosen) - moved
    return held + [f"ledger archive: moved {moved} finished records"
            + (f", {left} left for the next pass" if left else "")]
