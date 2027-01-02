"""Items whose finished work is only on a pushed branch: marked, listed, counted.

# arming: library; the job ending, the tend reap pass, `st agent spawn --list
# --needs-pull-request` and the governor push.

A job that ends without a pull request left its branch name in a comment and nothing
else. Nobody reads comments to find work, and recruitment skips an item whose last job
reported done, so well over a hundred finished branches lay still without an alert.

The ending adds `[ephemeral] pull_request_label` to the item in the write that carries
the comment (job_item_status.decide). Everything after that is read back from the item:
the label says that it waits, the comment names the branch and its head. So the list
outlives the job ledger and is the same on every host that reads the board.

The label comes off when the item is closed or a pull request is recorded for it: as the
item's external reference, or by a later job in this host's ledger. A pull request that
the item already named when the branch was pushed does not count. It never held that
branch, and taking it for the answer would hide the work again.
"""
from __future__ import annotations

import contextlib
import json
import random
import re
import time
from datetime import datetime
from pathlib import Path

from . import config, ephemeral as eph

#: Items read for their comments in one pass. The answer is kept until the item
#: changes; those not reached are UNKNOWN until a later pass reads them.
READS_PER_PASS = 50
#: Seconds one pass may spend on reads, and again on taking labels off.
PASS_BUDGET_S = 60
_NO_COMMENT = "no comment of st names the branch"
_BRANCH = re.compile(r"\bbranch (\S+), head ([0-9a-f]{40}), needs a pull request\.")
_OLD_PR = re.compile(r"^The item already names (\S+), which does not hold this branch\.$", re.M)
_JOB = re.compile(r"^Written by st when task job (\S+) ended \(", re.M)
_PR = re.compile(r"([\w.-]+/[\w.-]+)(?:#|/pulls?/)(\d+)/?")


class Unreadable(RuntimeError):
    """The board or the setting could not be read, so nothing is known."""


# --- what the ending writes ---------------------------------------------------

def setting(root) -> str:
    """The label, '' when the deployment turned it off. Raises when unreadable: a
    default in place of the deployment's own label would mark items wrongly."""
    settings, error = config.load_or_default(Path(root))
    if error:
        raise Unreadable("pull_request_label UNKNOWN, the configuration is unreadable")
    return settings.ephemeral.pull_request_label


def branch_of(rec) -> tuple[str, str] | None:
    """(branch, head) a finished job left without a pull request, or None.

    The rule of eph.unmerged_result, which refuses a second job on such an item. A job
    that did not finish leaves its branch for the next job, not for a pull request."""
    result = rec.get("result") or {}
    if (rec.get("read_only") or result.get("cause") != "report"
            or result.get("verdict") not in ("done", "merged")):
        return None
    return eph.unmerged_branch(rec)


def sentence(branch, head) -> str:
    return f"branch {branch}, head {head}, needs a pull request."


def old_reference(row) -> str:
    """The comment line about a pull request that the item named before, or ''."""
    ref = str(row.get("external_ref") or "")
    return f"The item already names {ref}, which does not hold this branch." if pr_key(ref) else ""


def pr_key(ref) -> tuple[str, int] | None:
    """(repository, number) of a pull request reference in any form st writes."""
    found = _PR.search(str(ref or ""))
    return (found[1].casefold(), int(found[2])) if found and found.end() == len(str(ref)) else None


# --- the judgement ------------------------------------------------------------

def _written(row) -> dict:
    """What the newest st comment about a waiting branch says; {} when there is none."""
    for comment in reversed(row.get("comments") or []):
        text = str(comment.get("text") or "") if isinstance(comment, dict) else ""
        branch, job = _BRANCH.search(text), _JOB.search(text)
        if branch and job:
            old = _OLD_PR.search(text)
            return {"branch": branch[1], "head": branch[2], "job": job[1],
                    "old": old[1] if old else "", "at": _stamp(comment.get("created_at"))}
    return {}


def _stamp(text) -> float | None:
    try:
        at = datetime.fromisoformat(text)
        return at.timestamp() if at.tzinfo else None
    except (TypeError, ValueError):
        return None


def _pull_requests(root, items) -> dict[str, list[tuple]]:
    """item -> [(job, pull request, started, published)] from this host's ledger.

    `published` is when the job ended, or 0 if its ending published to no pull request."""
    from .job_item_status import pull_request
    found = {}
    if not items:
        return found
    for rec in eph.records(root, include_archive=True, where=lambda r: r.get("item") in items,
                           only=lambda r: r.get("item") in items):
        try:
            key = pr_key(pull_request(rec))
        except Exception:  # noqa: BLE001 - one odd record proves no pull request
            continue
        if key:
            ending = rec.get("end_publication") if isinstance(rec.get("end_publication"), dict) else {}
            found.setdefault(rec["item"], []).append(
                (rec.get("name"), key, rec.get("spawned_at") or 0,
                 (rec.get("ended_at") or 0) if ending.get("state") == "published" else 0))
    return found


def _recorded(row, seen) -> str:
    """Why the label may come off, or ''."""
    if row["status"] in eph.CLOSED_STATUSES:
        return "the item is closed"
    old, now = pr_key(row["old"]), pr_key(row["external_ref"])
    if now and now != old:
        return f"pull request {now[0]}#{now[1]} is on the item"
    at = row["at"]
    if at is None:
        return ""
    # A job that was already running can still have opened a new one afterwards.
    known = {old} | {key for name, key, started, published in seen
                     if name != row["job"] and started <= at and published <= at}
    for name, key, started, published in seen:
        # The job itself can get its pull request after its ending was settled.
        if name == row["job"] or key not in known and (started > at or published > at):
            return f"pull request {key[0]}#{key[1]} is recorded for job {name}"
    return ""


def _labelled(tracker, label) -> list[dict]:
    """Every item with this label, closed ones too; raises when the answer is not whole."""
    from .ask_visibility import label_names
    if hasattr(tracker, "label_rows"):
        return tracker.label_rows(label).exact()
    # The files tracker. Its public methods are a contract that this does not widen.
    rows = [dict(json.loads(path.read_text()), id=path.stem) for path in sorted(tracker.root.glob("*.json"))]
    return [dict(row, revision=row.get("revision", 1)) for row in rows
            if label in label_names(row.get("labels"))]


def _kept(root, label) -> dict[str, dict]:
    """item -> row of the last judgement. A damaged file costs new reads, not the pass:
    only a pass that ends writes a good one in its place."""
    keys = {"item", "revision", "error", "branch", "head", "job", "old", "at"}
    try:
        saved = json.loads(_latest(root).read_text())
        rows = saved["branches"] if saved["label"] == label else []
        return {row["item"]: row for row in rows if keys <= row.keys()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _latest(root) -> Path:
    return eph.ledger_dir(root) / "unmerged-branches" / "latest.json"


def evaluate(root, tracker, label, *, now=None, clock=time.monotonic) -> dict:
    """Every item that carries the label. Raises Unreadable when the board cannot say."""
    from .job_item_status import _cause, read_row
    now = time.time() if now is None else now
    try:
        listed = _labelled(tracker, label)
    except Exception as error:  # noqa: BLE001 - whatever failed, no count is known
        raise Unreadable(f"items with label {label} UNKNOWN ({_cause(error)})") from error
    kept, until, reads, rows = _kept(root, label), clock() + PASS_BUDGET_S, 0, []
    # Random order, so that one slow or refused read does not hide the same items each time.
    for raw in random.sample(listed, len(listed)):
        row = {"item": raw["id"], "status": raw.get("status") or "open", "priority": raw.get("priority"),
               "external_ref": raw.get("external_ref") or "", "revision": raw.get("revision"),
               "branch": "", "head": "", "job": "", "old": "", "at": None, "error": ""}
        before = kept.get(row["item"])
        if row["status"] in eph.CLOSED_STATUSES:
            pass                                # nothing about the branch can change the answer
        elif (before and before["error"] in ("", _NO_COMMENT)
              and before["revision"] == row["revision"] is not None):
            row.update({key: before[key] for key in ("branch", "head", "job", "old", "at", "error")})
        elif reads >= READS_PER_PASS or clock() >= until:
            row["error"] = "not read yet, a later pass reads it"
        else:
            reads += 1
            try:
                row.update(_written(read_row(tracker, row["item"])))
                if not row["branch"]:
                    row["error"] = _NO_COMMENT
                elif row["at"] is None:         # a tracker without comment dates
                    row["at"] = (eph.read(root, row["job"]) or {}).get("ended_at")
            except Exception as error:  # noqa: BLE001 - this item is UNKNOWN, the others are not
                row["error"] = f"item UNKNOWN ({_cause(error)})"
        rows.append(row)
    seen = _pull_requests(root, {row["item"] for row in rows if row["branch"]})
    for row in rows:
        # Without the comment an old reference cannot be told from a new one.
        known = row["branch"] or row["status"] in eph.CLOSED_STATUSES
        row["clear"] = _recorded(row, seen.get(row["item"], ())) if known else ""
    rows.sort(key=lambda row: (row["at"] is None, row["at"] or 0, row["item"]))
    return {"at": now, "label": label, "branches": rows}


# --- the tick -----------------------------------------------------------------

def _clear(tracker, row, label) -> None:
    """Take the label off on the revision that was judged, and prove it."""
    from .ask_visibility import label_names
    from .job_item_status import _write, read_row
    current = read_row(tracker, row["item"])
    if label not in label_names(current.get("labels")):
        return                                  # another host was first
    if row["revision"] is not None and current["revision"] != row["revision"]:
        raise RuntimeError("the item changed, it is judged again")
    _write(tracker, row["item"], current["revision"], {"remove_labels": [label]})
    if label in label_names(read_row(tracker, row["item"]).get("labels")):
        raise RuntimeError("label removal unproven")


def sweep(root, tracker_of, *, acting=None, now=None, clock=time.monotonic) -> list[str]:
    """Take the label off where it is answered, and save what still waits.

    Returns problem lines. A label that could not be taken off stays on the board and in
    the count, so the next pass finds it again."""
    from .files import write_json_atomic
    from .job_item_status import _cause
    try:
        label = setting(root)
        tracker = tracker_of() if label else None
        if not getattr(tracker, "_supports_closed_children", False):
            # Off, or a tracker that gets no label either: an old count would be a claim.
            _latest(root).unlink(missing_ok=True)
            return []
        found = evaluate(root, tracker, label, now=now, clock=clock)
    except Exception as error:  # noqa: BLE001 - the last judgement stays, with its time
        return [f"branches without a pull request: {error if isinstance(error, Unreadable) else _cause(error)}"]
    until, problems, waiting = clock() + PASS_BUDGET_S, [], []
    for row in found["branches"]:
        if not row["clear"]:
            waiting.append(row)
            continue
        try:
            if clock() >= until:
                raise TimeoutError("no time left in this pass")
            with acting(tracker, row["job"]) if acting else contextlib.nullcontext():
                _clear(tracker, row, label)
        except Exception as error:  # noqa: BLE001 - reported, and tried again
            waiting.append(row)
            problems.append(f"{row['item']}: label {label} NOT removed although {row['clear']}: "
                            f"{_cause(error)}; the next tick retries")
    problems += [f"{row['item']}: branch without a pull request UNKNOWN: {row['error']}"
                 for row in waiting if row["error"].startswith("item UNKNOWN")]
    _latest(root).parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(_latest(root), dict(found, branches=waiting))
    return problems


# --- the list -----------------------------------------------------------------

def cannot_tell(found) -> bool:
    return any(row["error"] or row["at"] is None for row in found["branches"] if not row["clear"])


def render(found) -> list[str]:
    from .stranded_starts import _age
    lines = []
    for row in found["branches"]:
        level = f"P{row['priority']}" if type(row["priority"]) is int else "P?"
        age = "age UNKNOWN" if row["at"] is None else _age(max(0.0, found["at"] - row["at"]))
        what = (f"{row['branch']}  {row['head']}  {age}" if row["branch"]
                else f"branch UNKNOWN ({row['error']})" if row["error"] else "")
        lines.append("  ".join(filter(None, (
            row["item"], level, row["status"], what, row["clear"] and f"label comes off: {row['clear']}"))))
    return lines or [f"no item carries the label {found['label']}"]


# --- the gauge ----------------------------------------------------------------

def metrics(root, host: str, *, now=None) -> str:
    """Count and oldest age from the last tend judgement; the push reads no board.

    Without a judgement that reads, no count: a zero would claim that nothing waits."""
    from .stranded_starts import metrics_prefix
    now = time.time() if now is None else now
    name = metrics_prefix(root) + "_eph_unmerged_branch"
    host = re.sub(r'[\\"\n]', "_", host or "unknown")
    try:
        saved = json.loads(_latest(root).read_text())
        rows, at = saved["branches"], float(saved["at"])
        ages = [max(0.0, now - float(row["at"])) for row in rows if row["at"] is not None]
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError):
        return f"# {name}_items UNKNOWN (unreadable judgement)\n"
    values = (("items", len(rows)), ("oldest_age_seconds", f"{max(ages, default=0.0):.0f}"),
              ("unknown_items", len(rows) - len(ages)), ("evaluated_timestamp_seconds", f"{at:.0f}"))
    return "".join(f'# TYPE {name}_{key} gauge\n{name}_{key}{{host="{host}"}} {value}\n'
                   for key, value in values)
