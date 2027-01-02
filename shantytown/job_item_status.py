"""A task job moves its own work item: claimed when it goes live, settled when it ends.

# arming: library; launch, job ending and the existing tend reap. No new schedule.

A finished job used to write a closed evidence child and a comment, and leave the
item itself `open` before, during and after the work. The board therefore showed
finished work as not started, and people and recruiters picked it up again.

Both transitions are requests in the job's ledger record (`item_status`), written
in the same commit as the state change that causes them. A tracker that is down
costs a delay, never the transition: st tries once inline and the normal tick
retries what is left. `st agent spawn --list` shows every request still open.

The job says how it ended (`item_statement`). st never infers completion: without
a statement the item goes back to what it was and the comment says why.

The item changes only while it carries this job's own claim, read from the item and
not from the ledger. A job once closed an item that a person had taken over during
the run, and a claim that never landed looked like nobody had taken it. Whoever
else has the item, the job writes its result as a comment and changes nothing.

A merge closed items whose own job had said that something was missing: the word was
only in a comment, and what closes an item on a merge reads labels. With `part_label`
set, st reserves that label for explicit reports of unfinished work.
"""
from __future__ import annotations

import contextlib
import json
import re
import subprocess
import time
from types import SimpleNamespace

from . import config, ephemeral as eph, publication_providers as providers, spawn_attempt, unmerged_branches
from .item_status import REVIEW_WAITS

COMPLETES, WAITS, PART = "completes", "waits-for-merge", "part"
OUTCOMES = (COMPLETES, WAITS, PART)
#: Not a word a job can say: its work is on a pushed branch that no pull request holds.
UNMERGED = "unmerged"
MISSING_MAX = 300
#: A claim replaces only these. Blocked and deferred items are held on purpose:
#: `in_progress` would erase the hold, and the ending could not put it back.
CLAIMABLE = ("open", "hooked", "in_progress", *REVIEW_WAITS)
#: What a claim gives back when no person had the item before it.
UNOWNED = {"status": "open", "assignee": ""}
#: Inline attempts run inside the job's report command, which its harness may cut
#: off at 120 s. An expired write is not lost: the tick reads back before it writes.
INLINE_TIMEOUT_S = 15
RETRY_LIMIT = 10
RETRY_BUDGET_S = 60
#: How long the tick leaves a new ending to its own process, which posts the
#: evidence first. Settling sooner would close the item without naming it.
SETTLE_GRACE_S = 300
#: Verdicts that say the work itself succeeded; every other ending is `part`.
SUCCEEDED = ("done", "merged")
_PR_REF = re.compile(r"https?://\S+/pulls?/\d+/?|[\w.-]+/[\w.-]+#\d+")
_HOLD_LABELS = {"hold", "do-not-merge"}
_DECISION = re.compile(r"(^|[^a-z])(decision|signature)([^a-z]|$)")


class Unreadable(RuntimeError):
    """The item could not be read, so nothing about it may change."""


def applies(rec) -> bool:
    """Whether this job owns its item's status.

    Review, triage, merge and apply jobs act on a PR or a deployment. A read-only
    job was launched on the promise that it changes no item. A bound haul has its
    own start and finish verbs, and a dream cycle its lane. An alert's item is the
    standing owner of that alert, and its evidence gate requires it to stay open."""
    if (not isinstance(rec, dict) or rec.get("job") != "task" or not rec.get("item")
            or rec.get("read_only") or rec.get("bound_haul") or not eph.source_job(rec)):
        return False
    from .job_evidence import requires_alert_evidence
    return not requires_alert_evidence(rec)


def statement(outcome, missing=None):
    """The job's own statement, validated; None when it made none."""
    if outcome is None:
        if missing is not None:
            raise eph.Refused("--missing goes with --item-outcome part")
        return None
    if outcome not in OUTCOMES:
        raise eph.Refused(f"--item-outcome is one of {', '.join(OUTCOMES)}")
    text = " ".join((missing or "").split())
    if outcome == PART and not text:
        raise eph.Refused("--item-outcome part needs --missing '<what is not done yet>'")
    if outcome != PART and text:
        raise eph.Refused("--missing goes with --item-outcome part")
    if len(text) > MISSING_MAX:
        raise eph.Refused(f"--missing is one line of at most {MISSING_MAX} characters")
    return dict(outcome=outcome, **({"missing": text} if text else {}))


def instructions(rec) -> str:
    """The prompt text that asks a task job for its statement."""
    if not applies(rec):
        return ""
    return (f"Add ONE of these to that same report command. It decides the status of {rec['item']}:\n"
            "  --item-outcome completes          every done-line is met and no pull request is open, also when you only "
            "pushed a branch; st closes the item, or keeps it open itself until that branch is merged\n"
            "  --item-outcome waits-for-merge    the work is in your pull request (also one that opens when you report done)\n"
            "  --item-outcome part --missing '<what is not done yet>'    anything else; the item goes back to the status it had\n"
            "Without a statement the item goes back as unfinished. Never state completes by guess.\n")


def request_claim(rec) -> None:
    """Called in the ledger commit that makes the job live."""
    if applies(rec):
        rec["item_status"] = {"claim": {"state": "pending"}}


def request_settle(rec) -> None:
    """Called in the ledger commit that records the job's first result.

    A launch that never became live claimed nothing, so it has nothing to settle."""
    if rec.get("board_binding"):
        rec.setdefault("item_status", {})["binding"] = {"state": "pending"}
    if applies(rec) and (rec.get("item_status") or rec["result"]["cause"] == "report"):
        rec.setdefault("item_status", {})["settle"] = {"state": "pending"}


def pending_steps(rec):
    """An ending replaces a late claim. The result notes can land independently."""
    box = rec.get("item_status") or {}
    if (box.get("settle") or {}).get("state") == "pending":
        yield "settle"
    if (box.get("binding") or {}).get("state") == "pending":
        yield "binding"
    if "settle" not in box and (box.get("claim") or {}).get("state") == "pending":
        yield "claim"


def open_step(rec):
    return next(pending_steps(rec), None)


def owns(rec) -> bool:
    """True when settling releases the claim, so no other path may."""
    step = ((rec or {}).get("item_status") or {}).get("settle")
    return bool(step) and step.get("state") != "unsupported"


def settled_status(rec) -> tuple[str, float] | None:
    """(the item's status when this job's ending was settled, when), or None.

    The other half of the reasons _settle() writes. A board that shows another
    status later was changed by someone else: that is how a reopened item is told
    from one whose finished job still speaks for it."""
    step = ((rec or {}).get("item_status") or {}).get("settle") or {}
    found = re.match(r"status (\w+)", str(step.get("reason") or ""))
    at = step.get("attempted_at")
    if step.get("state") not in ("done", "left") or not found or type(at) not in (int, float):
        return None
    return found[1], at


def before(rec) -> dict:
    """The status and owner that this job's claim replaced."""
    return ((rec.get("item_status") or {}).get("claim") or {}).get("before") or UNOWNED


def previous_owner(rec) -> str:
    return before(rec)["assignee"]


def line(rec) -> str:
    """One `--list` line for a status write that has not landed, else ''."""
    return "\n".join(filter(None, (_step_line(rec, name) for name in pending_steps(rec))))


def _step_line(rec, name):
    step = rec["item_status"][name]
    if not step.get("attempts"):
        return ""
    what = {"claim": "claim", "settle": "final status", "binding": "publication binding"}[name]
    return (f"{rec['name']:<20} item status of {rec['item']} NOT written ({what}): "
            f"{step.get('error', 'UNKNOWN')}; {step['attempts']} attempt(s), the next tick retries")


# --- the decision -------------------------------------------------------------

def _one_line(text, limit=MISSING_MAX):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def pull_request(rec) -> str:
    """The job's pull request as an external reference, or ''."""
    repo, pr, _head = eph.reported_pr_head(rec)
    if not repo or not pr:
        return ""
    forge = rec.get("forge")
    provider = providers.lookup(providers.DEFAULT if forge is None else forge)
    if provider and provider.result_urls:
        return f"https://github.com/{repo}/pull/{pr}"
    url = (rec.get("publication") or {}).get("url")
    return url if isinstance(url, str) and _PR_REF.fullmatch(url) else f"{repo}#{pr}"


def stated(rec):
    """(outcome, text) that the job's words AND its ledger support.

    The text says what is missing for `part`, and is the whole comment for `unmerged`."""
    result, said = rec["result"], rec.get("item_statement") or {}
    if result["cause"] != "report":
        return PART, f"the job ended {result['verdict']} ({result['cause']}) before it reported a result"
    if said.get("outcome") == PART:
        return PART, said["missing"]
    if result["verdict"] not in SUCCEEDED:
        return PART, f"the job reported {result['verdict']}: {_one_line(result['summary'], 200)}"
    if not said:
        return PART, "the job did not state whether the item is complete"
    # Two items were closed while their work was only on a branch. Closing stays with
    # the merge of a pull request, found by its number: a squash merge never contains
    # the head, so no test by ancestry could ever see that this branch landed.
    if branch := eph.unmerged_branch(rec):
        return UNMERGED, (f"Not merged: {unmerged_branches.sentence(*branch)}\n"
                          "Whoever opens the pull request puts its address on the item (sd update "
                          f"{rec['item']} --status in_review --external-ref URL). Existing holds still apply.")
    ending, pr = rec.get("end_publication") or {}, pull_request(rec)
    # Commits that no pull request holds are neither complete nor waiting for one.
    if ending.get("state") not in (None, "no-work", "published"):
        why = _one_line(ending.get("reason"), 200)
        return PART, "the job's last commits were not published" + (f": {why}" if why else " to a pull request")
    if rec.get("publication_receipt_error") and not pr:
        return PART, ("what the job published is UNKNOWN, its receipt could not be verified: "
                      + _one_line(rec["publication_receipt_error"], 200))
    if said["outcome"] == WAITS:
        return (WAITS, "") if pr else (PART, "the job waits for a merge, but no pull request is recorded for it")
    # `completes` means no pull request is open. The ledger knows of one, and
    # only a `merged` verdict says that it landed.
    return (WAITS, "") if pr and result["verdict"] != "merged" else (COMPLETES, "")


def never_close(row):
    """(why this item must not close, its exact closed children)."""
    from . import seeds_gates
    from .ask_visibility import is_ask, label_names
    from .crew_velocity import item_from_row
    from .stranded_work import _decision_title
    from .work_item import refuse_open_admission
    kind = str(row.get("issue_type") or "").lower()
    if kind in ("epic", "haul"):
        return f"it is {'an epic' if kind == 'epic' else 'a haul'}", ()
    labels = {label.casefold() for label in label_names(row.get("labels"))}
    if (is_ask(row) or _decision_title(row) or kind in ("decision", "signature")
            or any(_DECISION.search(label) for label in labels)):
        return "it is an open request for a decision or a signature", ()
    gates, active = seeds_gates.classify(row)
    external = row.get("external_blockers") or {}
    if gates == seeds_gates.UNKNOWN or external.get("status", "exact") != "exact":
        raise ValueError("item holds UNKNOWN")
    item = item_from_row(row, row["id"])
    if (labels & _HOLD_LABELS or active or external.get("blockers") or item.blocked or item.deferred
            or row.get("blocker_kind") or row.get("open_blockers") or row.get("lane") == "icebox"):
        return "it is on hold or blocked", ()
    if item.open_children is None:
        return "its child items could not be read completely", ()
    if item.open_children:
        return f"it has {item.open_children} open child item(s)", ()
    try:
        refuse_open_admission(SimpleNamespace(id=row["id"], agent_context=row.get("agent_context")))
    except ValueError:
        return "a deployment admission on it is still open", ()
    return "", item.closed_children


def marker(rec) -> str:
    """Last comment line. It names the job, so a retry can find a write that landed."""
    return f"Written by st when task job {rec['name']} ended ({rec['result']['verdict']})."


def decide(rec, row, *, heir="", busy=False, label="", branch_label=""):
    """The one write that settles this item, or None when there is nothing to write.

    `busy`: another task job works on it. `heir`: the one that takes the claim over.
    `label`: what marks an item whose job said `part`; empty changes no label.
    `branch_label`: the same for a finished job that left a branch without a pull request."""
    from .ask_visibility import label_names
    status, assignee = row["status"], row.get("assignee") or ""
    mine = assignee == rec["name"]
    fields = {"assignee": heir or previous_owner(rec)} if mine else {}
    if status in eph.CLOSED_STATUSES:
        return dict(assignee=previous_owner(rec), comment=None) if mine else None
    outcome, missing = stated(rec)
    children, ref = (), pull_request(rec)
    first = f"Not finished: {missing}"
    if outcome == UNMERGED:
        outcome, first = PART, missing
    present = label_names(row.get("labels"))
    branch, more = unmerged_branches.branch_of(rec) if branch_label else None, []
    if branch:
        # The list and the tick read these lines back, so the item itself says what waits.
        text = unmerged_branches.sentence(*branch)
        more = [line for line in ("" if text in first else f"Not merged: {text}",
                                  unmerged_branches.old_reference(row)) if line]
    marks = [branch_label] if branch and branch_label not in present else []
    if not mine:
        # Before every outcome. No status and no external reference either: those
        # are what a later merge would close the item by.
        if outcome == COMPLETES:
            first = "The job states that every done-line is met."
        elif outcome == WAITS:
            first = f"The work of the job waits in {ref}."
        # The label says something about the branch, whoever has the item now.
        kept = f"Only the label {branch_label} was added" if marks else "Item not changed"
        first += f"\n{kept}: {f'{assignee} has it' if assignee else 'it does not carry the claim of this job'}."
        return dict(comment=_comment(rec, first, ref, more), children=(),
                    **({"add_labels": marks} if marks else {}))
    if outcome != PART:
        why, children = never_close(row)
        if not why and busy:
            why = "another task job is still working on it"
        if why:
            # In review would close it on merge, so a merge cannot be promised either.
            first = f"Not closed: {why}." + (f" The work waits in {ref}." if outcome == WAITS else "")
            outcome = PART
    if outcome == COMPLETES:
        fields["status"], first = "closed", "Completed: the job states that every done-line is met."
    elif outcome == WAITS:
        fields["status"], first = "in_review", f"Waiting for merge: {ref}"
        # Another producer's key (a scheduled item's run) is not ours to replace.
        if not row.get("external_ref") or _PR_REF.fullmatch(str(row["external_ref"])):
            fields["external_ref"] = ref
    elif status == "in_progress" and not heir:
        # Only what the claim itself wrote. A hold or a review set since then stays.
        fields["status"] = before(rec)["status"]
    if fields.get("status") == status:
        fields.pop("status")
    drops = [branch_label] if fields.get("status") == "closed" and branch_label in present else []
    if label:
        # A failed check can also yield PART. Only the job's own statement adds a label.
        if (label not in present and rec["result"]["cause"] == "report"
                and (rec.get("item_statement") or {}).get("outcome") == PART):
            marks.append(label)
        elif label in present and outcome in (COMPLETES, WAITS):
            drops.append(label)
    fields.update({key: names for key, names in (("add_labels", marks), ("remove_labels", drops)) if names})
    return dict(fields, comment=_comment(rec, first, ref, more), children=children)


def _comment(rec, first, ref, more=()):
    body = [first, *more]
    if ref and ref not in first:
        body.append(f"Pull request: {ref}")
    evidence = (rec.get("report_evidence") or {}).get("item")
    if evidence:
        body.append(f"Evidence: {evidence}")
    return "\n".join([*body, marker(rec)])


# --- the writes ---------------------------------------------------------------

def read_row(tracker, item):
    """One exact row with comments, children and revision."""
    spawn_attempt.item_read()
    reader = getattr(tracker, "stranded_read", None)
    if reader is not None:
        return reader(item)
    path = tracker._path(item)
    if not path.is_file():
        raise LookupError("no such item")
    row = json.loads(path.read_text())
    children = []
    for other in sorted(path.parent.glob("*.json")):
        child = json.loads(other.read_text())
        if other != path and isinstance(child, dict) and child.get("parent") == item:
            children.append({"id": other.stem, "status": child.get("status", "open"),
                             "dependency_type": "parent-child"})
    return {"dependencies": [], "status": "open", **row, "id": item, "labels": row.get("labels") or [],
            "revision": row.get("revision", 1), "dependents": children}


def _read(tracker, item):
    try:
        return read_row(tracker, item)
    except Exception as error:
        raise Unreadable(_cause(error)) from error


def _others(root, rec):
    """Records of the live and launching task jobs that also work this item.

    This host's ledger only. A job on a second host is not seen here: there the
    revision guard refuses the later of two writes, and the re-read shows its claim."""
    return [r for r in eph.live(root) if r["name"] != rec["name"] and r.get("item") == rec["item"]
            and applies(r) and not r.get("result") and r["state"] in (eph.LIVE, eph.LAUNCHING)]


def _heir(others) -> str:
    """The live job that found the item claimed, and knows what to give back.

    A job whose own claim is still pending is not one: the tick claims for it."""
    for r in others:
        claim = (r.get("item_status") or {}).get("claim") or {}
        if r["state"] == eph.LIVE and claim.get("state") == "left" and claim.get("before"):
            return r["name"]
    return ""


def _save(root, name, step, values):
    # Merge one step only: a result can be recorded while a claim is in flight.
    with eph.lock(root):
        rec = eph.read(root, name)
        rec["item_status"][step] = values
        eph.write(root, rec)
        return rec


def _write(tracker, item, revision, fields, comment=None, children=()):
    native = getattr(tracker, "job_status", None)
    if native is not None:
        closing = {"closed_children": children} if fields.get("status") == "closed" else {}
        native(item, revision=revision, comment=comment, **closing, **fields)
        return
    if comment:
        fields = dict(fields, transition_comment=comment)
        if fields.get("status") == "closed":
            fields["close_reason"] = comment.splitlines()[0]
    tracker.update(item, **fields, if_revision=revision)


def _not_claimable(root, rec, row, step):
    """Why this job leaves the item to whoever has it, or ''."""
    held = row.get("assignee") or ""
    if held != rec["name"]:
        step.pop("before", None)      # an earlier attempt that never landed
    if row["status"] not in CLAIMABLE:
        return f"status {row['status']} kept"
    holder = next((r for r in _others(root, rec) if r["name"] == held and r["state"] == eph.LIVE), None)
    if holder:
        # That job hands its claim over when it ends, and this one gives it back.
        step["before"] = dict(before(holder))
        return "another live task job holds it"
    if row["status"] == "in_progress" and held and not eph.is_ephemeral_name(held):
        return f"{held} is working on it"
    return ""


def _claim(root, rec, tracker, step, row=None):
    """Claim against `row`, the launch's own read, or a fresh one.

    A launch reads its item once. The revision guard makes that row safe to write
    from, however long provisioning took; a refused guard costs a new read, and so
    does leaving the item, which writes nothing that could be refused."""
    from .br import UpdateConflict
    name = rec["name"]
    while True:
        known, row = row is not None, row or _read(tracker, rec["item"])
        held = row.get("assignee") or ""
        reason = _not_claimable(root, rec, row, step)
        if reason and not known:
            return "left", reason
        if reason:
            row = None
            continue
        # A review keeps its status: `in_progress` would hide it from its merge.
        fields = {"assignee": name, **({} if row["status"] in REVIEW_WAITS else {"status": "in_progress"})}
        if held != name:
            # Written ahead, so a crash after the write still knows what to give back.
            # An ended job is nobody to give back to, but its ledger may know the owner.
            step["before"] = (dict(before(eph.read(root, held) or {})) if eph.is_ephemeral_name(held)
                              else {"status": row["status"], "assignee": held})
            _save(root, name, "claim", step)
        elif all(row.get(key) == value for key, value in fields.items()):
            step.setdefault("before", dict(UNOWNED))
            return "done", "claimed"
        try:
            _write(tracker, rec["item"], row["revision"], fields)
            return "done", "claimed"
        except UpdateConflict:
            if not known:
                raise
            row = None


def _landed(rec, row):
    end = marker(rec)
    return any(isinstance(c, dict) and str(c.get("text") or "").endswith(end)
               for c in row.get("comments") or ())


def _settle(root, rec, tracker):
    row = _read(tracker, rec["item"])
    if _landed(rec, row):
        # The comment commits with the change, so it proves an unanswered write.
        return "done", f"status {row['status']}"
    others = _others(root, rec)
    # Read here and not at the launch: a retry must use the label that is set now.
    # An unreadable optional setting must not strand the claim or change labels.
    settings, error = config.load_or_default(root)
    label = "" if error else settings.ephemeral.part_label
    # A finished branch is the exception: without its label nobody would look for it,
    # so that ending waits for a readable setting and is listed until then.
    branch_label = (unmerged_branches.setting(root) if unmerged_branches.branch_of(rec)
                    else "" if error else settings.ephemeral.pull_request_label)
    change = decide(rec, row, heir=_heir(others), busy=bool(others), label=label, branch_label=branch_label)
    if change is None:
        return "left", f"status {row['status']} kept"
    children, comment = change.pop("children", ()), change.pop("comment")
    _write(tracker, rec["item"], row["revision"], change, comment, children)
    after = read_row(tracker, rec["item"])
    if comment and not _landed(rec, after) or after.get("assignee") == rec["name"]:
        raise RuntimeError("item status readback unproven")
    return "done", f"status {after['status']}"


def _binding(root, rec, tracker):
    from .publication_binding import board_notes

    settings, error = config.load_or_default(root)
    if error:
        raise RuntimeError("binding configuration UNKNOWN")
    if not settings.ephemeral.board_binding:
        return "left", "board binding disabled"
    document = rec["board_binding"]
    if rec.get("bound_haul"):
        item = next((member.get("result_child") for member in rec["bound_haul"]["members"]
                     if member["id"] == document["items"][0]), None)
        if not item:
            # Enabling midway cannot retroactively capture a member's receipt.
            return "left", "no result child recorded for first completed haul member"
    else:
        receipt = rec.get("report_evidence") or {}
        item = receipt.get("item") if receipt.get("kind") == "child" else None
    if not isinstance(item, str) or not item or item == rec["item"] or item in document["items"]:
        raise RuntimeError("result child UNKNOWN")
    notes = board_notes(document)

    def observed():
        row = _read(tracker, item)
        if (row.get("id") != item or row.get("status") != "closed"
                or row.get("created_by") != rec["name"] or document["publisher_job"] != rec["name"]
                or row.get("title") != f"Ephemeral run result: {rec['name']}"):
            raise RuntimeError("closed publisher result unproven")
        return row

    row = observed()
    if row.get("notes") in (None, ""):
        revision = row["revision"]
        if type(revision) is not int or revision < 1:
            raise RuntimeError("result revision unproven")
        tracker.update(item, notes=notes, if_revision=revision)
        row = observed()
    if row.get("notes") != notes:
        raise RuntimeError("publication notes differ")
    return "done", "publication binding verified"


def _cause(error):
    from .br import redact_cause
    from .job_evidence import failure_class
    if isinstance(error, Unreadable):
        return f"item UNKNOWN, nothing changed ({error})"
    if isinstance(error, subprocess.TimeoutExpired):
        return failure_class(error)          # its text embeds the whole command
    return f"{type(error).__name__}: {redact_cause(_one_line(error, 2000))[:160]}"


def attempt(root, name, tracker_of, *, acting=None, timeout=None, now=None, row=None) -> str:
    """One bounded try at the job's open request. Returns a problem line or ''.

    Never raises: a tracker fault must not stop a launch, a report or a teardown."""
    try:
        with eph.run_lock(root, name):
            rec = eph.read(root, name)
            if rec is None or not open_step(rec):
                return ""
            for kind in pending_steps(rec):
                step = dict(rec["item_status"][kind])
                step["attempts"] = step.get("attempts", 0) + 1
                step["attempted_at"] = time.time() if now is None else now
                try:
                    tracker = tracker_of()
                    if kind != "binding" and not getattr(tracker, "_supports_closed_children", False):
                        # No revision guard or no children: st cannot do this safely there.
                        state, reason = "unsupported", "tracker cannot make a guarded status change"
                    else:
                        if timeout and isinstance(getattr(tracker, "timeout", None), (int, float)):
                            tracker.timeout = min(timeout, tracker.timeout)
                        with acting(tracker, name) if acting else contextlib.nullcontext():
                            if kind == "binding":
                                state, reason = _binding(root, rec, tracker)
                            elif kind == "claim":
                                state, reason = _claim(root, rec, tracker, step, row)
                            else:
                                state, reason = _settle(root, rec, tracker)
                    step.update(state=state, reason=reason)
                    step.pop("error", None)
                except Exception as error:  # noqa: BLE001 - kept, shown and retried
                    step["error"] = _cause(error)
                rec = _save(root, name, kind, step)
            if rec["state"] == eph.DONE:
                # Teardown removed this lock file; do not leave a new one behind.
                (eph.ledger_dir(root) / f".run-{name}.lock").unlink(missing_ok=True)
            return line(rec)
    except Exception as error:  # noqa: BLE001 - the request stays open in the ledger
        return f"{name}: item status UNKNOWN ({_cause(error)})"


def _due(rec, now):
    step = open_step(rec)
    return bool(step) and (step == "claim" or bool(rec["item_status"][step].get("attempts"))
                           or now - (rec.get("ended_at") or 0) > SETTLE_GRACE_S)


def retry(root, tracker_of, *, acting=None, clock=time.monotonic, now=None) -> list[str]:
    """The tick: try every open request, the longest waiting first."""
    now = time.time() if now is None else now
    rows = [rec for rec in eph.records(root) if _due(rec, now)]
    rows.sort(key=lambda rec: rec["item_status"][open_step(rec)].get("attempted_at") or 0)
    until, problems = clock() + RETRY_BUDGET_S, []
    for rec in rows[:RETRY_LIMIT]:
        if clock() >= until:
            break
        if problem := attempt(root, rec["name"], tracker_of, acting=acting):
            problems.append(problem)
    return problems
