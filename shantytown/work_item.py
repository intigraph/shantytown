"""Backend-neutral, exact-ID work item operations; never retry a write."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from .tracker_result import phase


def opaque_id(item_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", item_id):
        raise ValueError("item ID must be an opaque identifier, not a path")
    return item_id


def show_with_comments(tracker, item_id):
    from . import spawn_attempt
    opaque_id(item_id)
    spawn_attempt.item_read()
    return tracker.show_with_comments(item_id)


def exact(tracker, item_id):
    from . import spawn_attempt
    opaque_id(item_id)
    spawn_attempt.item_read()
    item = tracker.get(item_id)
    if item.id != item_id:
        raise ValueError("tracker answered a different work item ID")
    return item


def evidence_parent_verified(tracker, item_id, parent):
    """Check the stored edge after exact child readback. WorkItem omits parent."""
    from .br import BrTracker, show
    from .files import FilesTracker

    if isinstance(tracker, BrTracker):
        row = show(tracker, item_id)
    elif isinstance(tracker, FilesTracker):
        row = json.loads(tracker._path(item_id).read_text())
    else:
        return False
    return row.get("parent") == parent


ADMISSION_TERMINAL = frozenset({"drained", "cancelled"})


def refuse_open_admission(item):
    """Refuse to close an item whose deploy admission is still open (aegis-1z0).

    aegis-pwqj was closed while its admission phase was "planned"; closing
    the item did not release the record, so aegis-cd kept refusing every
    service on a "competing INFLIGHT operation" for over an hour. After the
    close, deploy_admission.py cancel refused too, because it does not cancel
    a closed item. The admission has to reach a terminal phase first. An
    unreadable record could be holding CD just the same, so it is refused too.
    """
    raw = getattr(item, "agent_context", None)
    if raw is None or raw == "":
        return
    try:
        context = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        context = None
    if not isinstance(context, dict):
        raise ValueError(f"{item.id}: agent context is UNKNOWN; cannot prove no deploy "
                         "admission is open, so close is refused")
    if "deploy_admission" not in context:
        return
    admission = context["deploy_admission"]
    current = admission.get("phase") if isinstance(admission, dict) else None
    if current in ADMISSION_TERMINAL:
        return
    hint = ("cancel it first (deploy_admission.py cancel) or resolve it"
            if current == "planned" else "resolve it first (deploy_admission.py resolve)")
    raise ValueError(
        f"{item.id}: deploy admission phase is {current or 'UNKNOWN'!s}, not terminal; "
        f"closing the item does not release it and CD keeps refusing on it; {hint}, "
        "then close")


def _body(path):
    phase("INPUT")
    if path is None:
        raise ValueError("operation requires its body/reason file")
    text = Path(path).read_text()
    if not text.strip():
        raise ValueError("an evidence body must not be empty")
    return text


def _comments(tracker, item_id, body=None):
    phase("SUBMIT" if body is not None else "READBACK")
    from .br import BrTracker, append_comment, comments
    from .files import FilesTracker, write_json_atomic
    if isinstance(tracker, BrTracker):
        if body is not None:
            # Submit only; callers verify with comment_verified. On sd a
            # comment-list read is the item's whole comment family (3-4 s of
            # quipu store time on a long-running item; aegis-n0wc).
            return append_comment(tracker, item_id, body)
        return comments(tracker, item_id)
    if isinstance(tracker, FilesTracker):
        path = tracker._path(item_id)
        value = json.loads(path.read_text())
        rows = value.get("comments", [])
        if body is not None:
            rows.append({"body": body})
            tracker.update(item_id, comments=rows)
        return rows
    raise ValueError("selected tracker does not support comments")


def comment_verified(tracker, item_id, body, receipt=None):
    """Did this comment land? One read, and on sd never the whole family.

    With sd's receipt position (br.comment_receipt), read exactly that comment
    and require this body there (aegis-n0wc, Sattler B2 ruling: the receipt
    names what to read; it is not itself the verification). An unreadable or
    mismatched exact read is unproven, not a cue to list every comment.
    Without a receipt (br, the relay path), read the list once, as before.
    """
    phase("READBACK")
    exact_read = getattr(tracker, "comment_landed", None)
    if type(receipt) is int and callable(exact_read):
        answer = exact_read(item_id, receipt, body)
        if answer is not None:
            if not answer.complete:
                raise RuntimeError(
                    f"comment readback unreadable ({answer.caveat}); write may have landed; "
                    "verify exact readback before retrying")
            return answer.exact()
    return any(_comment_body(row) == body for row in _comments(tracker, item_id))


def _comment_body(row):
    """Read the native tracker body fields without trusting ambiguous envelopes."""
    values = [row[key] for key in ("text", "body", "content") if key in row]
    if (not values or any(not isinstance(value, str) for value in values)
            or any(value != values[0] for value in values[1:])):
        return None
    return values[0]


TIMEOUT_READBACK_SKEW = timedelta(seconds=30)


def _landed_since(rows, body, started, author=None):
    """True when a row with exactly `body` was written at or after `started`.

    Only a timed-out write uses this, so an identical OLDER comment must not
    count: the row needs a parseable created_at no earlier than the attempt
    start, less a small allowance for clock skew between hosts. When the
    writer is known (`author`) and the row carries an `author` field, the two
    must match, so a same-text comment by another writer is not this write.
    A row WITHOUT an `author` field falls back to the body + time rule alone:
    the tracker gave nothing to compare, and refusing it would turn every
    landed write on such a tracker into "may still land".
    """
    floor = started - TIMEOUT_READBACK_SKEW
    for row in rows:
        if _comment_body(row) != body or not isinstance(row.get("created_at"), str):
            continue
        if author and "author" in row and row["author"] != author:
            continue
        try:
            at = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is not None and at >= floor:
            return True
    return False


def _settles_lost_start(args, item_id, body):
    """A crew member's `PARKED: why` or `DONE BY HAND: why` ends a lost job start."""
    root = getattr(args, "root", None)
    if not root:
        return
    try:
        from .lost_starts import note_comment
        note_comment(root, item_id, body, actor=os.environ.get("SHANTY_AGENT"))
    except Exception as error:  # noqa: BLE001 — the comment landed; report only the note
        print(f"lost-start note NOT kept ({type(error).__name__}); the comment is on the item",
              file=sys.stderr)


def _writer(tracker):
    """The actor st wrote the comment as, or None when st does not choose it.

    Mirrors SdTracker._bd_in: the authenticated principal, else SHANTY_AGENT.
    br picks its own author, so a br write has no known writer here.
    """
    from .sd import SdTracker
    if not isinstance(tracker, SdTracker):
        return None
    from .actor_identity import authenticated_actor
    return authenticated_actor() or os.environ.get("SHANTY_AGENT", "").strip() or None


def command(args, tracker):
    result = _command(args, tracker)
    if not getattr(args, 'dry_run', False) and args.item_action == 'close':
        from . import entities_used
        # The exporter reads the stored close reason with the report parser;
        # warn the closer now, never refuse, as the report path does.
        if warned := entities_used.warning(entities_used.parse(result["fields"]["close_reason"]),
                                           "close reason"):
            print(warned, file=sys.stderr, flush=True)
    if (not getattr(args, 'dry_run', False)
            and args.item_action in ('comment', 'close')):
        from .action_handoffs import observe
        root = getattr(args, 'root', None)
        if root:
            try:
                from .files import FilesRegistry
                names = [card.name for card in FilesRegistry(Path(root) / 'crew').all().exact()]
            except (OSError, ValueError):
                names = ()
            observe(root, tracker, os.environ.get('SHANTY_AGENT'),
                    _body(args.file) if args.item_action == 'comment' else '',
                    item=args.item, comment=args.item_action == 'comment',
                    closed=args.item_action == 'close', names=names)
    return result


def _show_gates(result, ledger):
    """Count active Seeds gates as open blockers and show each one.

    A blocked item held only by an active gate read back open_blockers=[],
    so a reader could not tell it from an item nothing holds. An inexact
    ledger leaves the blocker set UNKNOWN rather than claiming none.
    """
    from . import seeds_gates
    status, active = seeds_gates.classify({"gates": ledger})
    result["gates"] = [
        {key: gate.get(key) for key in ("who", "reason", "recheck_at", "state")}
        for gate in (ledger.get("gates") or [] if isinstance(ledger, dict) else [])
        if isinstance(gate, dict)]
    result["open_blockers"] = list(result.get("open_blockers") or ()) + [
        "gate:" + str(gate.get("who") or "?") for gate in active]
    result["blockers_status"] = "UNKNOWN" if status == seeds_gates.UNKNOWN else "exact"


def _command(args, tracker):
    add = getattr(args, "add_label", None) or ()
    remove = getattr(args, "remove_label", None) or ()
    expected_revision = getattr(args, "if_revision", None)
    if add or remove or expected_revision is not None:
        from .files import FilesTracker
        from .sd import SdTracker
        if args.item_action != "update" or not isinstance(tracker, (SdTracker, FilesTracker)):
            raise ValueError("each label edit or --if-revision requires update on the Seeds backend or files; "
                             "no unguarded fallback")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("--if-revision must be a nonnegative integer")
    if args.item_action == "review-reservation":
        from .review_reservation import command as reserve
        return reserve(args, tracker)
    if any(getattr(args, name, None) for name in (
            "reviewer", "inherit_from", "replace_reviewer", "contributor")):
        raise ValueError("reviewer flags require the review-reservation action")
    if args.item_action in ("rescope", "ack"):
        from .sd import SdTracker
        if not isinstance(tracker, SdTracker):
            raise ValueError("governed rescope/ack requires the selected Seeds backend")
        item = exact(tracker, args.item)
        actor = os.environ.get("SHANTY_AGENT", "").strip()
        if not actor:
            raise ValueError("rescope/ack requires a declared acting agent")
        if args.item_action == "ack":
            if item.assignee != actor:
                raise ValueError("only the current assignee can acknowledge the spec")
            state = tracker.spec_state(args.item)
            if getattr(args, "dry_run", False):
                return {"id":args.item, "version":state["version"], "result":"planned"}
            session = getattr(args,"session",None)
            if not session and getattr(args,"root",None):
                from .session_budget import current_session
                session = current_session(Path(args.root),actor)
            phase("SUBMIT")
            tracker.ack_spec(args.item, state["version"],session=session)
            phase("READBACK")
            after = tracker.spec_state(args.item)
            if after["version"] != state["version"] or after["unacked"]:
                raise RuntimeError("spec ACK readback unproven; do not retry")
            return {"id":args.item, "version":after["version"], "result":"verified"}
        if getattr(args, "spec_file", None) is None:
            raise ValueError("rescope requires --spec-file")
        quote = getattr(args, "quote", None)
        if quote is None:
            raise ValueError("rescope requires --quote with the requester's verbatim words")
        session = getattr(args, "session", None)
        if not session:
            from .session_budget import current_session
            session = current_session(Path(args.root), actor)
        if not session:
            raise ValueError("current session UNKNOWN; supply explicit --session provenance")
        summary = getattr(args, "summary", None) or "consolidated specification"
        phase("SUBMIT")
        result = tracker.rescope(args.item, args.spec_file, quote=quote,
            requester=getattr(args, "requester", None) or actor, summary=summary,
            urgent=getattr(args, "urgent", False), session=session,
            dry_run=getattr(args, "dry_run", False))
        if not args.dry_run:
            phase("READBACK")
            state = tracker.spec_state(args.item)
            if state["version"] != result["version"] or not state["unacked"]:
                raise RuntimeError("rescope readback unproven; write may have landed, do not retry")
        return result
    if args.item_action == "show":
        from .sd import SdTracker
        if isinstance(tracker, SdTracker) and getattr(tracker, "quipu", None):
            from .seeds_item import read_item
            item = read_item(tracker, args.item, display=True, root=getattr(args, "root", None))
        else:
            item = exact(tracker, args.item)
        if isinstance(tracker, SdTracker):
            from dataclasses import replace
            item = replace(item, blocker_kind=tracker.external_blocker_kind(item))
        result = asdict(item)
        result.pop("assignee_missing", None)
        if isinstance(tracker, SdTracker) and item.status == "blocked":
            _show_gates(result, tracker.gate_ledger(item.id))
        from . import ask_answer
        from .ask_visibility import is_ask
        answer = ask_answer.for_item(item, getattr(args, "root", None)) if is_ask(result) else None
        if answer is not None:
            # Beside status, never folded into it: neither one implies the other.
            result["signed_answer"] = ask_answer.fields(answer)
        return result
    # Mutation preconditions and read-backs retain the full SDK read.
    item = exact(tracker, args.item)
    if args.item_action == "comment":
        body = _body(args.file)
        if not args.dry_run:
            started = datetime.now(timezone.utc)
            try:
                receipt = _comments(tracker, item.id, body)
            except subprocess.TimeoutExpired as timed_out:
                from .tracker_result import timed_out as record_timeout
                record_timeout()
                # The child was killed, but its write may already have committed
                # (aegis-epi: a contended comment landed after st's 30s limit and
                # st printed "unproven"). Read back once; never re-send.
                try:
                    landed = _landed_since(_comments(tracker, item.id), body,
                                           started, _writer(tracker))
                except Exception as unreadable:
                    # A failed read-back (timeout, tracker error, bad JSON) says
                    # nothing about the write; keep the may-still-land wording
                    # so nobody takes it as license for a blind retry.
                    from .br import redact_cause
                    cause = redact_cause(f"{type(unreadable).__name__}: {unreadable}")[:160]
                    raise RuntimeError(
                        f"comment write timed out after {timed_out.timeout:g}s and readback "
                        f"failed ({cause}); write may still land; verify exact readback "
                        "before retrying") from None
                if landed:
                    _settles_lost_start(args, item.id, body)
                    return {"id": item.id, "comment": "verified"}
                raise RuntimeError(
                    f"comment write timed out after {timed_out.timeout:g}s and readback "
                    "does not show it; write may still land; verify exact readback "
                    "before retrying") from None
            if not comment_verified(tracker, item.id, body, receipt):
                raise RuntimeError("comment readback unproven; write may have landed; verify exact readback before retrying")
            _settles_lost_start(args, item.id, body)
        return {"id": item.id, "comment": "planned" if args.dry_run else "verified"}
    fields = {}
    replace_text = getattr(args, "replace_text", False)
    if replace_text and args.item_action != "update":
        raise ValueError("--replace-text requires update with a notes/description file")
    if args.item_action == "close":
        from .br import BrTracker
        from .files import FilesTracker
        if not isinstance(tracker, (BrTracker, FilesTracker)):
            raise ValueError("selected tracker cannot verify a close reason")
        refuse_open_admission(item)
        fields ={"status": "closed", "close_reason": _body(args.reason_file).strip()}
    elif args.item_action == "update":
        for key in ("status", "assignee", "priority", "lane", "rank", "issue_type", "unblocks", "default", "expires_at"):
            value = getattr(args, key, None)
            if value is not None:
                fields[key] = value
        for key in ("description", "notes"):
            path = getattr(args, key + "_file", None)
            if path:
                fields[key] = _body(path)
        if add or remove:
            from .work_labels import change
            from .br import UpdateConflict
            if type(item.revision) is not int or item.revision < 1:
                raise ValueError("label update revision UNKNOWN")
            if expected_revision is not None and expected_revision != item.revision:
                raise UpdateConflict(dict(code="CONFLICT", message="item revision changed",
                                          details=dict(expected=expected_revision, actual=item.revision)))
            expected_revision = item.revision
            fields["labels"] = change(item.labels, add, remove)
        if not fields:
            raise ValueError("update requires explicit fields")
        if fields.get("status") == "closed":
            raise ValueError("use close with a reason file for terminal work")
        if "unblocks" in fields:
            from .ask_visibility import is_ask
            if not is_ask(asdict(item) | fields):
                raise ValueError(
                    "--unblocks is Ask-only metadata, not a dependency edge; "
                    f"use `sd dep add {fields['unblocks']} {item.id}` "
                    "to make that item depend on this one")
        text_fields = {key: value for key, value in fields.items()
                       if key in ("notes", "description")}
        if replace_text and not text_fields:
            raise ValueError("--replace-text requires a notes/description file")
        from .br import BrTracker
        if isinstance(tracker, BrTracker) and not replace_text:
            for key, value in text_fields.items():
                old = getattr(item, key, None)
                if old and old != value:
                    raise ValueError(f"non-empty {key} replacement requires --replace-text; "
                                     "read back and preserve evidence before replacing")
    from .plate_capacity import active, ensure_room
    owner = fields.get("assignee", item.assignee)
    prospective = asdict(item) | fields
    queue_comment = None
    if 'lane' in fields or 'rank' in fields:
        from .sd import SdTracker
        from .queue_policy import promotion, reorder, require_lane_room, validate, setting
        from .protocols import rank_order
        if not isinstance(tracker, SdTracker):
            raise ValueError('lane/rank transition requires native Seeds CAS; no fallback')
        if type(item.revision) is not int or item.revision < 1:
            raise ValueError('lane/rank transition revision UNKNOWN')
        if 'rank' in fields:
            rank_order(fields['rank'])
        # Only entering Now, or reordering WITHIN Now, needs the capped queue read.
        # Leaving Now only lowers occupancy, so it never reads the queue: an
        # over-cap Now (which refuses that read) must stay recoverable (aegis-4uog).
        if (fields.get('lane') == 'now' and item.lane != 'now'
                or 'rank' in fields and item.lane == 'now' and fields.get('lane', 'now') == 'now'
                and fields['rank'] != item.rank):
            # Both cases need a COMPLETE capped read: an incomplete or over-cap
            # read refuses here, fail-closed, before any write. Entering Now reads
            # both lanes. A reorder within Now reads Now alone: it cannot change
            # either lane's occupancy, so an over-cap Next must not block it.
            if item.lane == 'now' and (getattr(args, 'quote', None) or getattr(args, 'requester', None)
                                       or getattr(args, 'urgent', False)):
                # A reorder needs no operator quote; refuse it rather than ignore it.
                raise ValueError('--quote, --requester and --urgent apply only to entering Now; '
                                 'a reorder within Now takes --rank alone')
            entering = item.lane != 'now'
            rows = validate(tracker.queue_rows() if entering else tracker.queue_rows(lanes=('now',)))
            if item.lane != 'now':
                queue_comment = promotion(getattr(args, 'quote', None),
                    getattr(args, 'requester', None), getattr(args, 'urgent', False),
                    expected_requester=setting(getattr(args, 'root', None), 'SHANTY_QUEUE_REQUESTER'),
                    displaced=[r['id'] for r in rows if r['lane'] == 'now' and r['id'] != item.id])
            else:
                # Changing order leaves Now membership unchanged.
                queue_comment = reorder(item.rank, fields['rank'])
            if prospective.get('rank') is None:
                raise ValueError('Now promotion requires an explicit rank')
            if item.lane != 'now':
                require_lane_room(rows, 'now')
        expected_revision = item.revision if expected_revision is None else expected_revision
    if owner and ("assignee" in fields or "status" in fields):
        current = exact(tracker, item.id)
        if "assignee" not in fields and current.assignee != item.assignee:
            raise ValueError("item owner changed before admission; reread before updating")
        if "assignee" not in fields and active(asdict(current), owner) != active(asdict(item), owner):
            raise ValueError("slot membership changed before admission; reread before updating")
        item = current
        prospective = asdict(item) | fields
    from .ask_visibility import refuse_deferral
    refuse_deferral(item, fields)
    if fields.get("assignee"):
        override_reason = getattr(args, "queue_override", None)
        from .queue_policy import enabled, setting, assignment
        if enabled(setting(getattr(args, "root", None), "SHANTY_QUEUE_POLICY")):
            from .feed_audit import FeedAudit
            root = getattr(args, "root", None)
            # Judge the item as it stands: prospective already names the new owner.
            if type(item.revision) is not int or item.revision < 1:
                raise ValueError("assignment revision UNKNOWN; queue admission refused")
            if expected_revision is None:
                expected_revision = item.revision
            record = assignment(tracker, prospective | {"assignee": item.assignee},
                fields["assignee"], reason=override_reason, actor=os.environ.get("SHANTY_AGENT"),
                audit=FeedAudit(Path(root)) if root else None, dry_run=args.dry_run)
            if record and queue_comment is not None:
                raise ValueError("a queue override and a Now promotion or reorder are separate "
                                 "commands; run them one at a time")
            queue_comment = record or queue_comment
        elif override_reason is not None:
            raise ValueError("--queue-override applies only when the queue policy is enforce")
    promotion_note = None
    if "priority" in fields and getattr(args, "root", None):
        from . import dream_drain
        policy, drains = dream_drain.active(args.root)
        if (drains and fields["priority"] <= policy.priority_max
                and (item.priority is None or item.priority > fields["priority"])):
            from .cli import _actor
            from .files import FilesRegistry, FilesTracker
            from .sd import SdTracker
            actor = _actor()
            try:
                admin = FilesRegistry(Path(args.root) / "crew").get(actor).role == "administrator"
            except LookupError:
                admin = False
            if not admin:
                raise ValueError("dream drain: raising priority requires the administrator")
            if queue_comment or not isinstance(tracker, (SdTracker, FilesTracker)):
                raise ValueError("dream drain: use a separate audited Seeds or files update")
            promotion_note = f"Dream drain: {actor} raised priority from {item.priority} to {fields['priority']}"
            if expected_revision is None:
                expected_revision = item.revision
    labels_only = fields.keys() == {"labels"}
    if labels_only and fields["labels"] == item.labels:
        return {"id": item.id, "fields": fields, "result": "planned" if args.dry_run else "verified"}
    # An ordinary label edit consumes no new slot. Removing a wait can
    # reactivate the item and still needs normal capacity admission.
    if owner and active(prospective, owner) and not (labels_only and active(asdict(item), owner)):
        ensure_room(tracker, owner, item, candidate=prospective)
    if not args.dry_run:
        from .br import BrTracker
        options = {"replace_text": True} if replace_text and isinstance(tracker, BrTracker) else {}
        if expected_revision is not None:
            options["if_revision"] = expected_revision
        if queue_comment or promotion_note:
            options['transition_comment'] = queue_comment or promotion_note
        from .sd import SdTracker
        if isinstance(tracker,SdTracker) and fields.get("status") == "in_progress":
            session = getattr(args,"session",None)
            if not session and getattr(args,"root",None):
                from .session_budget import current_session
                session = current_session(Path(args.root),os.environ.get("SHANTY_AGENT", ""))
            if session:
                options["session"] = session
        phase("SUBMIT")
        updates = fields.copy()
        if "labels" in updates and isinstance(tracker, SdTracker):
            desired = set(updates.pop("labels"))
            updates["add_labels"] = sorted(desired - set(item.labels))
            updates["remove_labels"] = sorted(set(item.labels) - desired)
        tracker.update(item.id, **options, **updates)
        phase("READBACK")
        after = exact(tracker, item.id)
        for key, value in fields.items():
            actual = getattr(after, key, object())
            # Native readers represent an explicitly cleared owner as null.
            # Missing evidence and other falsey values must still fail readback.
            if (key == "assignee" and value == "" and actual is None
                    and not getattr(after, "assignee_missing", False)):
                continue
            if key == "labels" and sorted(actual) == sorted(value):
                continue
            if actual != value:
                raise RuntimeError("update readback unproven; write may have landed; verify exact readback before retrying")
    result = {"id": item.id, "fields": fields,
              "result": "planned" if args.dry_run else "verified"}
    if queue_comment is not None:
        record = json.loads(queue_comment)
        result['queue_reorder' if record.get('schema') == 'queue-reorder/v1'
               else 'queue_promotion'] = record
    return result
