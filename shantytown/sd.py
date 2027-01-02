"""sd — the seeds tracker backend (aegis-w3k75d.15).

seeds speaks br's verbs and JSON closely enough that BrTracker's methods work
unchanged once the transport is `sd`, with two exceptions this module owns:

1. WHICH STORE. sd ignores `.beads`: run from a br repo it falls back to a
   DEFAULT local store (`.seeds/seeds.db`, prefix `sd`) and answers every read
   with an EMPTY board at exit 0. That is the silent blank plate this repo
   exists to refuse. So SdTracker names its store explicitly on every call
   (`--store <path>` or `--quipu <url>`) and, before its first command, proves
   with `sd where --json` that sd resolved exactly that store. Unproven means
   REFUSE, naming the store, never "an empty board".
2. `comments <id>`: br lists comments with the bare form; sd needs
   `comments list <id>`.

Exact ids: an unknown id exits nonzero in sd (`no seed with id ...`, rc 3), and
SdTracker passes ids through untouched, so nothing fuzzy-resolves.

Selected by SHANTY_BACKEND=seeds (opt-in). Configuration, from the deployment
env like the other SHANTY_* keys:
  SHANTY_SD_STORE  path to a local seeds store, or
  SHANTY_SD_QUIPU  base URL of the quipu server holding the board
  SHANTY_SD_PREFIX the board's id prefix (e.g. proj). REQUIRED: a fresh or
                   wrong store reports sd's default prefix, so this is what
                   catches a mistyped store in quipu mode
  SHANTY_SD_BIN    the sd binary (default: sd)
"""
from __future__ import annotations

import json
import re
import os
import subprocess
from dataclasses import dataclass

from .item_status import PLATE_STATUSES
from .br import BrTracker, _failure_reason, _unknown_msg_ack
from . import operator_policy
from . import spawn_attempt
from .query_identity import sdk_subprocess_options, declared_read_operation
from .answer import Answer
from .job_names import looks_like_job
from .protocols import ExternalGateConflict, WorkItem
from .inbox import MESSAGE_PREFIXES, NATIVE_INBOX_LIMIT, is_message, is_board_message, is_unworkable

#: Backends served by a br-compatible CLI. A site that asks "is this a tracker
#: with plates, comments and hauls" asks THIS, so a new name cannot be missed in
#: one place and silently fall through to files in another.
BR_LIKE = ("beads", "br", "seeds")


_READ_VERBS = frozenset({"show", "list", "ready", "where", "search", "count", "info", "stats",
                         "spec-state", "spec-events", "spec-receipt", "spec-changes",
                         "identity", "doctor"})


class HaulRefused(RuntimeError):
    """The haul command returned an explicit failure."""


class CreateRefused(RuntimeError):
    """Seeds refused create with exit 5; no new item was written."""


class BlockerCommandError(RuntimeError):
    def __init__(self, returncode):
        self.returncode = returncode
        super().__init__(f"selected Seeds blocker operation UNKNOWN (exit {returncode})")


class StoreUnproven(RuntimeError):
    """sd could not be shown to read the configured store."""


@dataclass(frozen=True)
class StoreProof:
    """What `sd where --json` showed for the configured store. Only ever built
    from a check that PASSED; a failed check raises StoreUnproven instead."""

    location_source: str
    database_path: "str | None"
    quipu_url: "str | None"
    prefix: "str | None"
    graph: "str | None" = None


GOVERNED_RELEASE_FIELDS = ('status', 'priority', 'labels', 'defer_until', 'title',
                           'notes', 'description', 'design', 'acceptance_criteria',
                           'issue_type', 'unblocks', 'default', 'expires_at', 'due_at', 'parent', 'rank', 'external_ref',
                           'blocker_kind', 'closed_at', 'close_reason')


# Work-item fields whose `sd create` flag is not the field name: sd spells the
# close reason `--reason` and the due time `--due`. An unknown flag is a clap
# parse error (exit 2), so every create carrying it fails before any write.
SD_CREATE_FLAGS = {"due_at": "due", "close_reason": "reason"}

# sd's exit code for a read that could not start (ErrorKind::Busy).
SD_EXIT_BUSY = 9
# TRANSITIONAL: sd before the BUSY kind (seeds-ai 0.39 .. 0.42.0) exits 1
# for a shed read, recognisable only by this busy wording. It matches ONLY that
# wording, never a plain timeout ("answered HTTP 408"), which keeps the
# compatibility fallback.
# REMOVE WHEN: seeds-ai 0.42.1 or later (shed read = exit 9 / BUSY) is
# installed on every host that runs st. Then delete this pattern and its
# clause in _sd_busy, and the legacy-wording cases in the tests.
_LEGACY_BUSY = re.compile(r'\bis busy \(HTTP (?:408|429|503)\)')


def _sd_busy(result) -> bool:
    """Did sd fail because quipu shed the read before starting it?"""
    if result.returncode == SD_EXIT_BUSY:
        return True
    try:
        error = json.loads(result.stdout or '{}').get('error') or {}
    except (ValueError, AttributeError):
        error = {}
    if isinstance(error, dict) and error.get('code') == 'BUSY':
        return True
    return bool(_LEGACY_BUSY.search(_failure_reason(result)))


class SdTracker(BrTracker):
    """BrTracker over `sd`, pinned to one proven store."""
    _supports_closed_children = True

    def terminal_read(self, item_id):
        return self.stranded_read(item_id)

    def terminal_unleased(self, item_id):
        # Local job records cannot prove absence of a lease on another host.
        # Keep repair fenced until the native backend exposes that predicate.
        return False

    def terminal_restore(self, prepared):
        row = prepared['before']
        if (not isinstance(row.get('assignee'), str)
                or not looks_like_job(row['assignee'])
                or type(row.get('revision')) is not int):
            raise ValueError('terminal ownership CAS precondition unknown')
        self.update(row['id'], assignee=prepared['owner'],
                    if_revision=row['revision'], transition_comment=prepared['comment'])

    def terminal_landed(self, prepared, current):
        row = prepared['before']
        preserved = (set(GOVERNED_RELEASE_FIELDS) | {'agent_context'}) & set(row)
        return (current.get('id') == row['id']
                and current.get('assignee') == prepared['owner']
                and type(current.get('revision')) is int
                and current['revision'] == row['revision'] + 1
                and all(current.get(key) == row[key] for key in preserved)
                and any(isinstance(c, dict) and c.get('text') == prepared['comment']
                        for c in current.get('comments', [])))

    def _read_tx(self, result) -> int | None:
        """Best-effort source cut from THIS SDK reply, not a separate watermark.

        Native push reads emit this bounded diagnostic beside their row. Other
        transports, cached stdout, changed formats and ambiguous replies remain
        UNKNOWN. It annotates observation only; admission never consults it.
        """
        text = getattr(result, "stderr", None)
        if not isinstance(text, str) or len(text) > 8192:
            return None
        values = []
        for line in text.splitlines():
            match = re.fullmatch(
                r'sd: push read source tx ([0-9]{1,20}), local tx [0-9]{1,20}, '
                r'freshness bound <= [0-9]{1,20} ms', line)
            if match:
                values.append(int(match[1]))
        return values[0] if len(values) == 1 and values[0] <= 18446744073709551615 else None

    _tool = "sd"

    def prepare_external_defer(self, item_id):
        """Bind a writer to the exact gate observed before notes are staged."""
        from functools import partial
        previous = self._external_gate(item_id)
        return previous, partial(self._defer_external, item_id, previous)

    def _external_gate(self, item_id):
        """Only a single gate created by this deferral path may be replaced."""
        return self._gate_state(item_id)[1]

    def external_blocker_kind(self, item):
        """The blocker kind an active deferral gate implies for a blocked item.

        The native gate writes no blocker-kind label, so show read back
        blocker_kind None for a gated item. Deriving it from the active gate
        keeps a lapsed gate from leaving a stale label behind.
        """
        if item.blocker_kind is not None or item.status != "blocked":
            return item.blocker_kind
        try:
            gate = self._external_gate(item.id)
        except Exception:
            # Display derivation only: an unreadable ledger keeps the old None.
            return None
        from .protocols import BLOCKER_KIND_LABELS
        return BLOCKER_KIND_LABELS["external"] if gate else None

    def _gate_state(self, item_id):
        result = self._bd_for(item_id, "show", item_id, "--comments-limit", "0", "--json")
        if result.returncode:
            raise RuntimeError("could not read external gate")
        row, = json.loads(result.stdout)
        ledger = row["gates"]
        if row["id"] != item_id or ledger["status"] != "exact" or not isinstance(ledger["gates"], list):
            raise RuntimeError("external gate read incomplete")
        active = []
        for gate in ledger["gates"]:
            # Even an exact ledger can report "unknown" without a live clock.
            state = gate.get("state") if isinstance(gate, dict) else None
            if state == "active":
                active.append(gate)
            elif state != "lapsed":
                raise RuntimeError("external gate state indeterminate")
        if not active:
            return row["status"], None
        if len(active) != 1 or not active[0]["reason"].startswith("st work defer external: "):
            raise ExternalGateConflict("cannot replace unrelated or multiple active gates")
        return row["status"], active[0]

    def _defer_external(self, item_id, previous, who, reason, deadline, matches):
        """sd ungate clears all gates. Recheck ownership after staging notes."""
        def change(verb, *args):
            try:
                result = self._bd_for(item_id, "blockers", verb, item_id, *args, "--json")
            finally:
                observed = self._external_gate(item_id)
            if result.returncode:
                from .br import redact_cause
                cause = redact_cause(result.stderr.strip() or result.stdout.strip())
                raise RuntimeError(f"sd blockers {verb} failed (exit {result.returncode}): {cause}")
            return observed

        status, current = self._gate_state(item_id)
        if current != previous:
            raise RuntimeError("external gate changed during deferral")
        # A matching gate on an item that never projected to blocked (gated
        # while in_progress) does not hold it; replace it from open.
        if matches(current) and status == "blocked":
            return current
        if previous and change("ungate") is not None:
            raise RuntimeError("previous gate still active")
        args = [f"--who={who}", f"--reason={reason}"]
        if deadline:
            args.append(f"--recheck-at={deadline}")
        return change("gate", *args)

    def _has_dependency(self, item_id, blocker):
        observed = self._bd_for(item_id, "dep", "list", item_id, "--json")
        if observed.returncode != 0:
            raise RuntimeError("dependency readback failed; edge outcome UNKNOWN")
        rows = json.loads(observed.stdout)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise RuntimeError("dependency list unreadable")
        return any(row.get("issue_id") == item_id and row.get("depends_on_id") == blocker
                   and row.get("type") == "blocks" for row in rows)

    def defer_dependency(self, item_id, blocker, reason):
        """Verify the native edge before releasing the active item to its gate."""
        if not self._has_dependency(item_id, blocker):
            result = self._bd_for(item_id, "dep", "add", item_id, blocker,
                                  "--done-when", "closed", "--json")
            # Even an error may follow commit. Observe the exact edge, never retry.
            if not self._has_dependency(item_id, blocker):
                raise RuntimeError("dependency edge not verified")
            if result.returncode != 0:
                from .br import redact_cause
                cause = redact_cause(result.stderr.strip() or result.stdout.strip())
                raise RuntimeError(f"sd dep add failed (exit {result.returncode}); edge observed: {cause}")
        current = self.defer_read(item_id)
        from .protocols import BLOCKER_KIND_LABELS
        notes, force = self._merged_notes(item_id, reason)
        args = ["update", item_id, "--status=open", "--defer=", f"--notes={notes}"]
        args.extend(f"--remove-label={label}" for label in sorted(
            set(current.labels) & set(BLOCKER_KIND_LABELS.values())))
        if force:
            args.append("--force")
        updated = self._bd_for(item_id, *args)
        current = self.defer_read(item_id)
        if (updated.returncode != 0 or current.status != "open" or current.defer_until
                or current.notes != notes
                or set(current.labels) & set(BLOCKER_KIND_LABELS.values())):
            raise RuntimeError("dependency release update readback unproven")

    def create(self, title: str, **fields):
        """Forward repeatable duplicate IDs as separate argv entries."""
        overrides = fields.pop("new_despite", None)
        args = ["create", title, "--json"]
        for key, value in fields.items():
            if value is not None:
                flag = SD_CREATE_FLAGS.get(key, key.replace("_", "-"))
                args.append(f"--{flag}={value}")
        args.extend(f"--new-despite={item}" for item in (overrides or []))
        result = self._bd(*args)
        if result.returncode == 5:
            from .br import redact_cause
            raise CreateRefused(redact_cause(result.stderr.strip() or result.stdout.strip()))
        if result.returncode != 0:
            from .beads import _bd_failure
            raise _bd_failure("sd create", result, tool="sd")
        value = json.loads(result.stdout)
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if not isinstance(value, dict) or not value.get("id"):
            raise RuntimeError("sd create receipt UNKNOWN; read back before retrying")
        return WorkItem(id=value["id"], title=title, status="open", assignee=fields.get("assignee"),
                        due_at=fields.get("due_at"))

    def defer_read(self, item_id):
        """Deferral needs exact fields, not comments or reverse dependencies."""
        if not self.quipu:
            return self.get(item_id)
        from .seeds_item import read_item
        return read_item(self, item_id)

    def present_ids(self, identifiers):
        """Which exact ids have any board fact, batched; None where defer_read
        would not use the native projection (the caller then reads each id)."""
        if not self.quipu or not self._use_remote_projection():
            return None
        from .seeds_item import present_items
        return present_items(self, identifiers)

    def capacity_read(self, item_id):
        """Fresh seed fields for producer admission, retaining the owner fence."""
        return self.defer_read(item_id)

    def stranded_read(self, item_id):
        """Exact SDK revision, never the revision-less plate projection."""
        # Release reconciliation, dispatch and reviewer reservations use old
        # transition comments as witnesses. The SDK's last-five default can
        # hide a landed write; an incomplete window cannot prove absence.
        result = self._bd_for(item_id, 'show', item_id, '--json', '--all-comments')
        if result.returncode != 0:
            # Keep the store's own reason (bounded): a bare refusal hid why the
            # read failed, and the same read often succeeds a moment later
            # (aegis-5q2r, bz7 2026-11-27).
            reason = ' '.join((result.stderr or '').split())[-300:] or 'no stderr'
            raise RuntimeError(
                f'stranded item read refused (sd exit {result.returncode}): {reason}')
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError('stranded item read incomplete')
        row = rows[0]
        if (row.get('id') != item_id or type(row.get('revision')) is not int
                or row['revision'] < 1):
            raise ValueError('stranded item revision unproven')
        return row

    @property
    def close_fence_covers_children(self):
        # Only the shared server can compare child membership and status in
        # the update transaction. An older SDK must refuse the required flag.
        return bool(self.quipu)

    def fenced_close(self, item_id, *, revision, comment, closed_children):
        """One guarded update. Never retry an unsupported flag without it."""
        from .crew_velocity import CloseConflict, valid_children
        if not self.close_fence_covers_children or not valid_children(item_id, closed_children):
            raise ValueError('shared server and exact closed child inventory required')
        if type(revision) is not int or revision < 1 or not comment:
            raise ValueError('fenced close requires an exact revision and a comment')
        result = self._bd_for(item_id, 'update', item_id, '--status=closed',
                              f'--if-revision={revision}',
                              '--if-closed-children=' + json.dumps(closed_children),
                              '--transition-comment=' + comment, '--json')
        if result.returncode == 4:
            raise CloseConflict(item_id)
        if result.returncode != 0:
            raise RuntimeError('fenced close outcome UNKNOWN; read back before retry')

    def job_status(self, item_id, *, revision, comment=None, closed_children=None, **fields):
        """One guarded write of a job's own item: claim it, release it or close it.

        `sd close` has no revision guard and would leave the claim to a second
        write. Not update(): its capacity notice reads the owner's whole plate,
        and giving an item back to its owner assigns no new work.
        """
        if type(revision) is not int or revision < 1 or set(fields) - {
                'status', 'assignee', 'external_ref', 'add_labels', 'remove_labels'}:
            raise ValueError('job status write requires an exact revision and known fields')
        guard = []
        labels = [f'--{verb}-label={label}' for verb in ('add', 'remove')
                  for label in fields.pop(verb + '_labels', ())]
        if fields.get('status') == 'closed':
            from .crew_velocity import valid_children
            if not comment or not valid_children(item_id, closed_children):
                raise ValueError('closing requires a comment and the exact closed children')
            if self.close_fence_covers_children:
                # A local store refuses this flag; only this host writes there.
                guard = ['--if-closed-children=' + json.dumps(closed_children)]
        result = self._bd_for(
            item_id, 'update', item_id,
            *(f"--{key.replace('_', '-')}={value}" for key, value in fields.items()),
            *labels, f'--if-revision={revision}', *guard,
            *(['--transition-comment=' + comment] if comment else []), '--json')
        if result.returncode == 4:
            from .br import UpdateConflict
            raise UpdateConflict(dict(code='CONFLICT', message='item revision changed', details={}))
        if result.returncode != 0:
            raise RuntimeError(f'job status write refused or UNKNOWN (sd exit {result.returncode})')

    def release_stranded(self, row, comment, *, operator_stopped=False):
        """One CAS transaction includes its preservation comment; no fallback."""
        from .stranded_work import eligible
        if (not eligible(row, operator_stopped=operator_stopped)
                or not operator_stopped and row.get('status') != 'open'
                or type(row.get('revision')) is not int or row['revision'] < 1):
            raise ValueError('stranded release requires eligible revision-bound row')
        # In-progress work with no assignee is in no plate and outside ready
        # work: the orphan that dispatch.repool exists to prevent. It returns
        # to open in the same CAS. Deferred/blocked/open keep their status:
        # an assignee-only release never ends a deferral or a gate (aegis-byt).
        reopen = operator_stopped and row.get('status') == 'in_progress'
        result = self._bd_for(row['id'], 'update', row['id'],
            '--assignee=', *(['--status=open'] if reopen else []),
            f'--if-revision={row["revision"]}',
            '--transition-comment=' + comment, '--json')
        if result.returncode == 4:
            return 'conflict'  # SDK guarantees nothing was committed.
        if result.returncode != 0:
            raise RuntimeError('stranded release outcome UNKNOWN; reconcile before retry')
        # A successful process exit alone does not prove the committed fields.
        current = self.stranded_read(row['id'])
        comments = current.get('comments')
        # Compare the governed fields a release must not change. The full read
        # also returns derived counters (comments_total, comments_folded,
        # dependents, dependency_count); the release's own comment bumps
        # comments_total, so comparing them made every correct release read
        # back UNKNOWN and fenced the owner (aegis-byt, measured 2026-11-11).
        preserved = {key for key in GOVERNED_RELEASE_FIELDS if key in row}
        if reopen:
            preserved.discard('status')
        if (any(current.get(key) != row.get(key) for key in preserved)
                or reopen and current.get('status') != 'open'
                or current.get('assignee')
                or current['revision'] <= row['revision']
                or not isinstance(comments, list)
                or not any(c.get('text') == comment for c in comments if isinstance(c, dict))):
            raise RuntimeError('stranded release read-back UNKNOWN')
        return 'released'

    def dispatch_assignment(self, receipt, updates):
        """One native CAS, retaining the SDK's conflict/indeterminate error.

        Called only after submission proof by the receipt coordinator. Reuse
        update(), including its installed capacity guard; never a raw write or
        a second claim after a timeout. Read-back can repair an interrupted
        coordinator later without writing another transition.
        """
        from .dispatch_receipts import assignment_comment, ReceiptConflict
        if (updates.get('status') != 'in_progress'
                or updates.get('assignee') != receipt.get('worker')
                or updates.get('defer_until') not in (None, '')
                or set(updates) - {'status', 'assignee', 'defer_until'}):
            raise ReceiptConflict('dispatch assignment fields differ from receipt')
        comment = assignment_comment(receipt)
        self.update(receipt['item'], **updates, if_revision=receipt['revision'],
                    transition_comment=comment)
        return self.dispatch_assignment_read(receipt)

    def dispatch_assignment_read(self, receipt):
        """Read only: owner/status without the exact receipt is insufficient."""
        from .dispatch_receipts import assignment_proof
        return assignment_proof(receipt, self.stranded_read(receipt['item']))

    def claim_ranked_pickup(self, row, owner):
        """One revision-guarded unowned claim, after a fresh readiness proof."""
        from .priority_advisory import workable
        from .backlog_rank import ordinary
        from .seeds_plate import unblocked_ids
        if (not isinstance(owner, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', owner)
                or row.get('status') != 'open' or row.get('assignee')
                or type(row.get('revision')) is not int or row['revision'] < 1
                or not workable(row) or not ordinary(row)):
            raise ValueError('ranked pickup requires an exact unowned open revision')
        from .plate_capacity import ensure_room
        ensure_room(self, owner, candidate=row)
        from .seeds_read_cache import exact_reads
        with exact_reads():  # aegis-jve: the claim proof is never a stale-tier read
            ready = unblocked_ids(self.prove_store(), [row], timeout=self.timeout)
        if row['id'] not in ready:
            return False
        comment = 'Backlog rank pickup at completed-anchor stop; previous queue retained.'
        result = self._bd_for(row['id'], 'update', row['id'], '--status=in_progress',
            '--assignee=' + owner, f'--if-revision={row["revision"]}',
            '--transition-comment=' + comment, '--json')
        if result.returncode == 4:
            return False
        if result.returncode != 0:
            raise RuntimeError('ranked pickup outcome UNKNOWN; reconcile before retry')
        current = self.stranded_read(row['id'])
        if (current.get('status') != 'in_progress' or current.get('assignee') != owner
                or current['revision'] <= row['revision']):
            raise RuntimeError('ranked pickup read-back UNKNOWN')
        return True

    def __init__(self, repo: "str | None" = None, timeout: int = 30, *,
                 store: "str | None" = None, quipu: "str | None" = None,
                 prefix: "str | None" = None):
        # One store, no fan-out: extra br repos are br stores, not seeds.
        super().__init__(repo=repo, timeout=timeout, extra_repos=None)
        self.store = store or None
        self.quipu = quipu or None
        self.prefix = prefix or None
        self._proof: "StoreProof | None" = None
        self._plate_projection_candidates: dict[str, list[dict]] = {}
        self._native_projection: bool | None = None
        self._decision_candidates: dict[str, Answer[list[dict]]] = {}

    # --- message windows: mail that is not a seed -------------------
    # `sd msg` writes schema:Message records into per-week window graphs that no
    # board read sees. Exit 8 (indeterminate) is never retried blindly: a keyed
    # resend is safe, but the caller decides.

    def inbox_snapshot(self, recipient, legacy_read, fetch):
        """Cache only a proven remote store; local stores retain their SDK path."""
        proof = self.prove_store()
        if not proof.quipu_url:
            return fetch()
        from .inbox_snapshot import read
        return read(proof.quipu_url, proof.graph, recipient, legacy_read,
                    self.timeout, fetch)

    def counted_inbox_snapshot(self, recipient, legacy_read, fetch):
        proof = self.prove_store()
        if not proof.quipu_url:
            return fetch()
        from .inbox_snapshot import read
        return read(proof.quipu_url, proof.graph, recipient, legacy_read,
                    self.timeout, fetch, counted=True)

    def supports_message_inbox(self) -> bool:
        if getattr(self, '_message_inbox_supported', None) is None:
            probe = self._bd('msg', 'inbox', '--help')
            reason = _failure_reason(probe)
            if probe.returncode and "unrecognized subcommand 'inbox'" not in reason:
                raise RuntimeError(f'sd msg inbox probe UNKNOWN: {reason}')
            self._message_inbox_supported = probe.returncode == 0
        return self._message_inbox_supported

    def message_inbox(self, to: str, *, limit: int = NATIVE_INBOX_LIMIT):
        """Counted live page, or None when the compatibility reader is needed.

        Smaller pages still carry the full unread count.
        """
        if type(limit) is not int or not 1 <= limit <= NATIVE_INBOX_LIMIT:
            raise ValueError(f'inbox limit must be 1..{NATIVE_INBOX_LIMIT}')
        if not self.supports_message_inbox():
            return None
        result = self._bd('msg', 'inbox', '--to', to, '--limit', str(limit), '--json')
        if result.returncode:
            # A busy quipu (a shed read: sd exit 9 / BUSY) never widens: the
            # compatibility enumeration is a LARGER read against a server that
            # has just said it is full. Checked before the 408
            # rule, because a background sd reports a shed 408 with
            # Retry-After as busy and its message still says "HTTP 408".
            if _sd_busy(result):
                raise RuntimeError(f'sd msg inbox UNKNOWN: quipu busy, read not started; '
                                   f'not widening: {_failure_reason(result)}')
            # Native query timeouts permit the compatibility enumeration;
            # other failures retain their refusal rather than widen reads.
            if re.search(r'HTTP 408\b', _failure_reason(result)):
                return None
            raise RuntimeError(f'sd msg inbox UNKNOWN: {_failure_reason(result)}')
        try:
            value = json.loads(result.stdout)
            rows, total, more = value['messages'], value['total'], value['has_more']
            if (not isinstance(rows, list) or type(total) is not int or total < 0
                    or type(more) is not bool or value.get('to') != to
                    or type(value.get('returned')) is not int
                    or value['returned'] != len(rows) or len(rows) != min(total, limit)
                    or more != (total > len(rows))
                    or not isinstance(value.get('since'), str) or not value['since']
                    or not isinstance(value.get('windows'), list)):
                raise ValueError('invalid counted page')
            ids = set()
            for row in rows:
                if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                        or not row['id'].startswith('msg-') or row['id'] in ids
                        or row.get('to') != to or row.get('read_at') is not None
                        or not isinstance(row.get('text'), str)
                        or row.get('window') not in value['windows']):
                    raise ValueError('invalid unread recipient row')
                ids.add(row['id'])
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError('sd msg inbox answer UNKNOWN') from error
        return value

    def send_message(self, to: str, body: str, *, key: str, frm: str | None = None,
                     kind: str = "note") -> Answer[dict]:
        from .inbox import validate_delivery_key
        validate_delivery_key(key)
        args = ["msg", "send", "--to", to, "--key", key, "--kind", kind, "-m", body, "--json"]
        if frm:
            args += ["--from", frm]
        result = self._bd(*args)
        if result.returncode:
            raise RuntimeError(f"sd msg send failed: {_failure_reason(result)}")
        try:
            value = json.loads(result.stdout)
            if not isinstance(value, dict) or not str(value.get("id", "")).startswith("msg-"):
                raise ValueError("missing message id")
        except (ValueError, TypeError) as error:
            raise RuntimeError("sd msg send receipt identity UNKNOWN") from error
        return Answer.complete_read(value, how="sd msg send: validated delivery receipt")

    def list_messages(self, to: str, *, unread: bool = True, weeks: int = 2,
                      all_windows: bool = False,
                      include_expired: bool = False) -> Answer[list[dict]]:
        """List a recipient's window messages.

        sd hides messages older than its configured TTL (seeds `[msg] ttl`,
        default 7 days; aegis-9qx). `include_expired` is for readers that must
        see old mail: delivery idempotence and acknowledgment lookups. An sd
        that predates expiry refuses the flag; it also hides nothing, so the
        same read is repeated without it.
        """
        scope = ["--all-windows"] if all_windows else ["--weeks", str(weeks)]
        args = ["msg", "list", "--to", to, *scope, "--json"]
        if unread:
            args.append("--unread")
        expired_flag = ["--include-expired"] if include_expired else []
        result = self._bd(*args, *expired_flag)
        # Only clap's own unknown-flag refusal means "this sd predates expiry".
        # Any other error that merely mentions the flag (an argv echo) must
        # refuse: dropping expired rows there could resend an old key.
        if (result.returncode and expired_flag
                and "unexpected argument '--include-expired'" in _failure_reason(result)):
            result = self._bd(*args)
        if result.returncode:
            raise RuntimeError(f"sd msg list failed: {_failure_reason(result)}")
        value = json.loads(result.stdout)
        if not isinstance(value, list) or not all(isinstance(v, dict) and v.get("id") for v in value):
            raise RuntimeError("sd msg list answer unreadable")
        scope_name = "all registered live recipient windows" if all_windows else f"requested {weeks}-week recipient window"
        if include_expired:
            scope_name += ", expired messages included"
        return Answer.complete_read(value, how=f"sd msg list: complete {scope_name}")

    def get_message(self, ident: str) -> Answer[dict]:
        """Exact receipt read, including already delivered/read messages."""
        result = self._bd('msg', 'show', ident, '--all-windows', '--json')
        if result.returncode:
            raise RuntimeError(f'sd msg show failed: {_failure_reason(result)}')
        value = json.loads(result.stdout)
        if (not isinstance(value, dict) or value.get('id') != ident
                or not isinstance(value.get('to'), str)
                or not isinstance(value.get('text'), str)):
            raise RuntimeError('sd msg show answer unreadable')
        return Answer.complete_read(value, how='sd msg show exact receipt')

    def message_receipt(self, ident: str) -> Answer[dict | None]:
        """One known receipt by ID; only sd's own NOT_FOUND answer is absent.

        The overdue sweep used to confirm a known receipt by listing the
        recipient's every window, expired mail included: for a lead with
        thousands of messages that list ran past its 30s deadline on every
        tend pass, so each pass ended in a client-closed Quipu read and the
        pending reminder could never be confirmed. `msg show --all-windows`
        answers the same question in one point read, expired mail included.
        """
        result = self._bd('msg', 'show', ident, '--all-windows', '--json')
        if result.returncode:
            try:
                code = json.loads(result.stdout or 'null')['error']['code']
            except (ValueError, TypeError, KeyError):
                code = None
            if code == 'NOT_FOUND':
                return Answer.complete_read(None, how='sd msg show: no such message in any window')
            raise RuntimeError(f'sd msg show failed: {_failure_reason(result)}')
        value = json.loads(result.stdout)
        if (not isinstance(value, dict) or value.get('id') != ident
                or not isinstance(value.get('to'), str)
                or not isinstance(value.get('text'), str)):
            raise RuntimeError('sd msg show answer unreadable')
        return Answer.complete_read(value, how='sd msg show exact receipt')

    def read_messages(self, ids: list[str], *, weeks: int = 2,
                      all_windows: bool = False) -> Answer[list[dict]]:
        scope = ["--all-windows"] if all_windows else ["--weeks", str(weeks)]
        result = self._bd("msg", "read", *ids, *scope, "--json")
        if result.returncode:
            raise RuntimeError(f"sd msg read failed: {_failure_reason(result)}")
        value = json.loads(result.stdout)
        if (not isinstance(value, list)
                or not all(isinstance(v, dict) and isinstance(v.get("id"), str)
                           and isinstance(v.get("marked"), bool) for v in value)
                or len(value) != len(set(ids))
                or {v["id"] for v in value} != set(ids)):
            raise RuntimeError("sd msg read receipts incomplete or unreadable")
        return Answer.complete_read(value, how="sd msg read: receipts cover every requested ID")

    def ack_message(self, ident: str, *, to: str, window: str) -> bool | None:
        """Conditionally mark one message read; None when this sd has no `msg ack`.

        False means `to` had no unread message `ident` in `window`, and does not
        say which part failed. Support is learned from the first call's refusal:
        a `--help` probe would cost the call this verb exists to save.
        """
        if getattr(self, "_message_ack_unsupported", False):
            return None
        try:
            result = self._bd("msg", "ack", ident, "--to", to, "--window", window, "--json")
        except subprocess.TimeoutExpired as error:
            # The mark may have landed. Repeating the same ack is safe.
            raise RuntimeError(f"sd msg ack UNKNOWN: no answer in {error.timeout}s") from error
        if result.returncode:
            if _unknown_msg_ack(result):
                self._message_ack_unsupported = True
                return None
            raise RuntimeError(f"sd msg ack UNKNOWN: {_failure_reason(result)}")
        try:
            value = json.loads(result.stdout)
            if value["id"] != ident or type(value["marked"]) is not bool:
                raise ValueError("receipt differs")
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError("sd msg ack answer UNKNOWN") from error
        return value["marked"]

    def create_inbox_message(self, title: str, *, delivery_key: str, **fields) -> WorkItem:
        """Retry only CAS conflicts, using the SDK's existing keyed create.

        The run/step/visit identity survives every retry. Unknown outcomes stop;
        the broadcast caller retains its explicit key rather than minting mail.
        This optional seam is message-only, never an assignment-guard bypass.
        """
        import hashlib
        import random
        import time
        from .inbox import validate_delivery_key
        validate_delivery_key(delivery_key)
        if (not is_message(title) or fields.get("labels") != "inbox"
                or not fields.get("assignee")
                or set(fields) - {"assignee", "labels", "description", "slug"}):
            raise ValueError("stable inbox create requires only message identity fields")
        identity = json.dumps([delivery_key, fields.get("description")], separators=(",", ":"))
        run = "urn:shantytown:inbox:" + hashlib.sha256(identity.encode()).hexdigest()
        args = ["create", title, "--json", f"--workflow-run={run}",
                f"--step={fields['assignee']}", "--visit=1"]
        args.extend(f"--{key}={value}" for key, value in fields.items() if value is not None)
        for attempt in range(16):
            result = self._bd(*args)
            if result.returncode == 4 and attempt < 15:
                time.sleep(random.uniform(0.002, 0.01) * (attempt + 1))
                continue
            if result.returncode == 4:
                raise RuntimeError(f"sd inbox create conflict after 16 attempts: {_failure_reason(result)}")
            if result.returncode:
                raise RuntimeError(f"sd inbox create failed: {_failure_reason(result)}")
            try:
                value = json.loads(result.stdout)
                if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
                    raise ValueError("missing exact receipt id")
                item = self.get(value["id"])
            except (ValueError, TypeError, KeyError) as error:
                raise RuntimeError("stable inbox receipt identity UNKNOWN") from error
            if (item.id != value["id"] or item.title != title
                    or item.assignee != fields["assignee"]):
                raise RuntimeError("delivery key binds a different receipt identity/content")
            return item
        raise AssertionError("bounded inbox retry exhausted")

    def create_duty_issue(self, payload, *, target, key):
        """One SDK workflow identity per duty, including after a lost reply.

        This is a repair task, not an inbox pointer. It does not claim a duty
        has been rebound, dispatch an agent, or change an ASK-class decision.
        """
        import hashlib
        from .duties import KINDS, _name
        ident = _name(payload['id'])
        _name(payload['holder'])
        _name(target)
        expected = 'stranded-duty:' + hashlib.sha256(ident.encode()).hexdigest()
        if key != expected or payload.get('kind') not in KINDS:
            raise ValueError('invalid duty repair identity')
        title = 'P0 orphaned duty: ' + ident
        description = key + '\n' + json.dumps(payload, sort_keys=True)
        run = 'urn:shantytown:duty:' + hashlib.sha256(key.encode()).hexdigest()
        result = self._bd('create', title, '--json', '--type=ops', '--priority=0',
            '--assignee=' + target, '--labels=orphaned-duty',
            '--description=' + description, '--workflow-run=' + run,
            '--step=repair', '--visit=1')
        if result.returncode:
            raise RuntimeError('duty create outcome UNKNOWN; retain the same workflow identity')
        value = json.loads(result.stdout)
        if not isinstance(value, dict) or not isinstance(value.get('id'), str) or not value['id']:
            raise ValueError('duty repair identity UNKNOWN')
        item = self.get(value['id'])
        if item.title != title or not (item.description or '').startswith(key + '\n'):
            raise ValueError('duty repair read-back identity mismatch')
        if item.status == 'closed':
            row = self.stranded_read(item.id)
            # Reopen the same unresolved repair, never mint a fresh seed for
            # every firing. Native CAS and a transition comment retain custody.
            result = self._bd_for(item.id, 'update', item.id, '--status=open',
                '--priority=0', '--if-revision=' + str(row['revision']),
                '--transition-comment=Duty remains orphaned at a fresh stranded-owner pass', '--json')
            if result.returncode:
                raise RuntimeError('duty repair reopening UNKNOWN; inspect before retry')
            item = self.get(item.id)
        if item.status == 'closed' or item.priority != 0:
            raise ValueError('duty repair not an open P0')
        return item

    def resolve_duty_issue(self, payload, identifier, *, target, evidence, reconcile_only=False):
        """Close the exact producer record after a fresh live duty binding.

        The controller journals intent before calling. Reconciliation reads a
        previous result; it never automatically resends an uncertain close.
        """
        import hashlib
        from .duties import KINDS, _name
        ident = _name(payload['id'])
        _name(payload['holder'])
        _name(target)
        if payload.get('kind') not in KINDS or not isinstance(evidence, str) or not evidence.strip():
            raise ValueError('duty resolution identity/evidence UNKNOWN')
        key = 'stranded-duty:' + hashlib.sha256(ident.encode()).hexdigest()
        description = key + '\n' + json.dumps(payload, sort_keys=True)

        def exact():
            row = self.stranded_read(identifier)
            labels = {operator_policy.normalize_label(str(label)) for label in row.get('labels') or []}
            if (row.get('id') != identifier or row.get('title') != 'P0 orphaned duty: ' + ident
                    or row.get('description') != description or 'orphaned-duty' not in labels
                    # Any configured ASK label is an operator intervention.
                    or labels & operator_policy.current().ask_labels
                    or row.get('priority') != 0
                    or row.get('status') not in {'open', 'closed'}
                    # An operator may re-route the repair and then close it
                    # themselves: that closed record is the resolution. Only an
                    # automatic close still requires the original target.
                    or (row.get('status') == 'open' and row.get('assignee') != target)):
                raise ValueError('duty resolution identity or operator disposition changed')
            return row

        row = exact()
        if row['status'] == 'closed':
            return True
        if reconcile_only:
            raise RuntimeError('prior duty close UNKNOWN; no automatic resend')
        self._bd_for(identifier, 'update', identifier, '--status=closed',
                     '--if-revision=' + str(row['revision']),
                     '--transition-comment=Duty binding recovered: ' + evidence, '--json')
        if exact()['status'] != 'closed':
            raise RuntimeError('duty close outcome UNKNOWN; retain resolution intent')
        return True

    @property
    def _bin(self) -> str:
        return os.environ.get("SHANTY_SD_BIN", "sd")

    def _location(self) -> list[str]:
        if self.store and self.quipu:
            raise StoreUnproven(
                "seeds backend: both SHANTY_SD_STORE and SHANTY_SD_QUIPU are set; "
                "name exactly one store")
        if self.store:
            return ["--store", self.store]
        if self.quipu:
            return ["--quipu", self.quipu]
        raise StoreUnproven(
            "seeds backend: no store configured (set SHANTY_SD_STORE or "
            "SHANTY_SD_QUIPU). Refusing: sd would fall back to a default local "
            "store and report an empty board.")

    def prove_store(self) -> StoreProof:
        """`sd where --json` for the configured store, or raise StoreUnproven.

        Run once per tracker and before any other command, so every read this
        tracker returns, empty or not, sits behind it. The proof is CACHED on the
        tracker object: right for one st invocation, but a long-lived process
        holding one tracker never re-proves.

        `sd where` reports the same for a store path that does not exist as for a
        real one (measured, sd 0.0.4), and sd then creates the store on the first
        write. So a local store must EXIST, and the prefix must match: creating a
        board is an explicit admin act, never a side effect of st.
        """
        if self._proof is not None:
            return self._proof
        loc = self._location()
        named = loc[1]
        if not self.prefix:
            raise StoreUnproven(
                f"seeds backend: SHANTY_SD_PREFIX is not set for {named}. It is "
                "required: a missing or wrong store reports the default prefix, and "
                "only the prefix check can tell it from the real board")
        from .actor_identity import config_environment
        proof_options = sdk_subprocess_options(read_operation="where")
        pinned_config = config_environment()
        if pinned_config:
            proof_options['env'] = dict(proof_options.get('env') or os.environ, **pinned_config)
        from .mini_dispatch import home_environment
        proof_options['env'] = home_environment(proof_options.get('env'))
        spawn_attempt.sd_environment(proof_options['env'])
        try:
            r = subprocess.run([self._bin, *loc, "where", "--json"], cwd=self.repo,
                               capture_output=True, text=True, timeout=self.timeout,
                               **proof_options)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise StoreUnproven(f"seeds backend: `sd where` for {named} failed: {e}") from e
        if r.returncode != 0:
            raise StoreUnproven(f"seeds backend: `sd where` for {named} exited "
                                f"{r.returncode}: {_failure_reason(r)[:160]}")
        try:
            w = json.loads(r.stdout)
        except ValueError as e:
            raise StoreUnproven(f"seeds backend: `sd where` for {named} returned "
                                f"no JSON: {r.stdout[:120]!r}") from e
        source = w.get("location_source")
        expect_source = loc[0]
        if source != expect_source:
            raise StoreUnproven(
                f"seeds backend: sd resolved its store from {source!r}, not from "
                f"{expect_source} {named}; refusing to read an unproven store")
        if self.store and not os.path.isfile(w.get("database_path") or ""):
            raise StoreUnproven(
                f"seeds backend: no seeds store at {w.get('database_path')!r} "
                f"(SHANTY_SD_STORE={self.store!r}). Refusing: sd would read it as an "
                "empty board and create it on the first write")
        if self.store and w.get("database_path") != os.path.abspath(self.store):
            raise StoreUnproven(
                f"seeds backend: sd reads {w.get('database_path')!r}, configured "
                f"store is {self.store!r}")
        if self.quipu and (w.get("quipu_url") or "").rstrip("/") != self.quipu.rstrip("/"):
            raise StoreUnproven(
                f"seeds backend: sd reads {w.get('quipu_url')!r}, configured "
                f"quipu is {self.quipu!r}")
        if w.get("prefix") != self.prefix:
            raise StoreUnproven(
                f"seeds backend: store {named} has prefix {w.get('prefix')!r}, "
                f"expected {self.prefix!r}")
        self._proof = StoreProof(location_source=source,
                                 database_path=w.get("database_path"),
                                 quipu_url=w.get("quipu_url"), prefix=w.get("prefix"),
                                 graph=w.get("graph"))
        return self._proof

    def ready_hauls(self):
        result = self._bd("ready", "--hauls", "--json", "--limit", "0")
        if result.returncode:
            raise RuntimeError(f"sd ready --hauls exited {result.returncode}")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("malformed grouped ready answer")
        return self.directive_rows(rows)

    def haul(self, verb, item_id, *args):
        result = self._bd("haul", verb, item_id, *args, "--json")
        if result.returncode:
            # Only a definite rejection can cancel pending cleanup. Even busy
            # (9) can come from the read-back after an update without counts.
            refused = result.returncode in {2, 3, 4, 5, 6, 20, 21}
            error = HaulRefused if refused else RuntimeError
            raise error(result.stderr.strip()[:300] or f"sd exited {result.returncode}")
        return json.loads(result.stdout)

    def show_with_comments(self, item_id):
        """(item, raw row) from ONE `sd show --all-comments` read.

        A spawn used to read its item, then the comment family with a separate
        `sd comments list`, then the newest and the lead comments with two more
        queries, then the item twice again for its grant: a median of about 47
        Seeds requests per launch, measured on the server. The raw row carries the
        complete comment list, so every one of those readers can share it.
        """
        return self._shown(item_id, self._bd_for(
            item_id, "show", item_id, "--json", "--all-comments"))

    def gate_details(self, identifiers):
        """Exact candidate metadata only; no imported payload or SDK snapshot."""
        if self._use_remote_projection():
            from .seeds_plate import deferred_rows
            rows = deferred_rows(self.prove_store(), timeout=self.timeout,
                                 target_ids=identifiers).exact()
            return {row["id"]:row for row in rows}
        from .br import show
        return {identifier:show(self, identifier) for identifier in identifiers}

    def gate_detail(self, identifier):
        rows = self.gate_details([identifier])
        if identifier not in rows:
            raise ValueError("gate target metadata UNKNOWN")
        return rows[identifier]

    def _blocker_result(self, *args):
        result = self._bd("blockers", *args, "--json")
        if result.returncode:
            raise BlockerCommandError(result.returncode)
        value = json.loads(result.stdout)
        if not isinstance(value,dict):
            raise ValueError("invalid blocker response")
        return value

    def reconcile_blockers(self, identifier=None):
        args = () if identifier is None else (self._unlock_target(identifier),)
        value = self._blocker_result("reconcile", *args)
        if not isinstance(value.get("changed"),list):
            raise ValueError("blocker reconciliation result UNKNOWN")
        if identifier is not None and any(not isinstance(row,dict) or row.get("issue_id") != identifier for row in value["changed"]):
            raise ValueError("blocker reconciliation escaped target")

    @staticmethod
    def _unlock_target(identifier):
        if not isinstance(identifier,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*",identifier):
            raise ValueError("unlock target identity UNKNOWN")
        return identifier

    def unlock_events(self, identifier=None, *, include_observed=False):
        args = () if identifier is None else (self._unlock_target(identifier),)
        value = self._blocker_result("events", *args)
        events = value.get("events")
        if not isinstance(events,list) or len(events) >= 1000 or value.get("has_more") is True or value.get("truncated") is True:
            raise ValueError("unlock event completeness UNKNOWN")
        rows=[]
        identities=set()
        for event in events:
            if (not isinstance(event,dict)
                    or not all(isinstance(event.get(k),str) and event[k] for k in ("event_id","issue_id"))
                    or (event.get("assignee") is not None and not isinstance(event["assignee"],str))
                    or "receipt" not in event or event["receipt"] is not None
                    or event["event_id"] in identities):
                raise ValueError("invalid unlock event")
            generation = event.get("ready_generation")
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*",event["issue_id"])
                    or type(generation) is not int or generation < 1
                    or event["event_id"] != f"seeds:unlock:{event['issue_id']}:{generation}"):
                raise ValueError("unlock event identity/generation UNKNOWN")
            identities.add(event["event_id"])
            if identifier is not None and event["issue_id"] != identifier:
                raise ValueError("unlock event escaped target")
            rows.append({"kind":"unlock","id":event["issue_id"],
                         "episode":event["event_id"],"recipient":event.get("assignee")})
            if include_observed:
                rows[-1]["observed_at"] = event.get("observed_at")
        return Answer.complete_read(rows,how="selected Seeds persistent pending unlock events")

    def unlock_receipt(self, identifier, event_id):
        value=self._blocker_result("receipt",identifier,event_id)
        event=value.get("event")
        if (not isinstance(event,dict) or event.get("event_id") != event_id
                or event.get("issue_id") != identifier or "receipt" not in event
                or (event["receipt"] is not None and not isinstance(event["receipt"],str))):
            raise ValueError("exact unlock receipt UNKNOWN")
        return event["receipt"]

    def ack_unlock(self, identifier, event_id, receipt):
        if not isinstance(receipt,str) or not receipt:
            raise ValueError("verified inbox receipt required")
        value=self._blocker_result("ack",identifier,event_id,"--receipt",receipt)
        if "tx" not in value or (value["tx"] is not None and type(value["tx"]) is not int):
            raise ValueError("unlock ACK result UNKNOWN")

    def board_dependencies(self, ids):
        """One bounded detail read for links the open listing only counts."""
        result = self._bd("show", *ids, "--comments-limit", "0", "--json")
        result.check_returncode()
        return json.loads(result.stdout)

    def blocked_alert_snapshot(self):
        """Keep dependency evidence local to one sweep. A correction can run between sweeps."""
        if not self._use_remote_projection():
            return None
        from .board_rank import dependency_states
        from .seeds_plate import blocked_alert_rows
        rows = blocked_alert_rows(self.prove_store(), timeout=self.timeout)
        details = {}
        for start in range(0, len(rows), 125):
            batch = dependency_states(self, rows[start:start + 125], per_item=True)
            for ident, states in batch.items():
                details[ident] = None if states is None else {"dependencies": [
                    {"id": dep, "dependency_type": "blocks", "status": state}
                    for dep, state in states.items()]}

        def show(ident):
            # Raising sends only this item down the sweeps' per-item UNKNOWN path.
            if details[ident] is None:
                raise ValueError(f"dependency state UNKNOWN for {ident}")
            detail = details[ident]
            if "gates" not in detail and all(
                    d["status"] == "closed" for d in detail["dependencies"]):
                # The projection carries no gates. Without them an item held
                # only by an active gate was paged as having no blocker. Read
                # them only where no open dependency already holds the item.
                detail["gates"] = self.gate_ledger(ident)
            return detail
        return rows, show

    def gate_ledger(self, item_id):
        """The item's `gates` object from one exact show; unreadable is UNKNOWN."""
        try:
            result = self._bd_for(item_id, "show", item_id, "--comments-limit", "0", "--json")
            if result.returncode:
                return {"status": "unknown"}
            row, = json.loads(result.stdout)
            if row.get("id") != item_id or not isinstance(row.get("gates"), dict):
                return {"status": "unknown"}
            return row["gates"]
        except (OSError, ValueError, TypeError, AttributeError,
                subprocess.TimeoutExpired):
            return {"status": "unknown"}

    def due_rows(self):
        if self._use_remote_projection():
            from .seeds_plate import due_rows
            return due_rows(self.prove_store(), timeout=self.timeout)
        result = self._bd("list", "--overdue", "--json", "--limit", "0")
        if result.returncode:
            raise RuntimeError(_failure_reason(result))
        rows = json.loads(result.stdout)
        if isinstance(rows,dict):
            if rows.get("has_more") is not False:
                raise ValueError("overdue CLI did not prove completeness")
            rows = rows.get("issues")
        if not isinstance(rows, list):
            raise ValueError("overdue CLI did not return a complete list")
        return Answer.complete_read(rows, how="sd list overdue --limit0, proven store")

    def backstop_rows(self) -> Answer[list[dict]]:
        return self.deferred_rows(include_asks=True)

    def deferred_rows(self, *, include_asks=False) -> Answer[list[dict]]:
        """Both deferral representations, selecting dated open rows remotely."""
        try:
            projected = self._use_remote_projection()
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            return Answer.capped([], how="Seeds deferral format proof", caveat=str(error))
        if projected:
            from .seeds_plate import deferred_rows
            return deferred_rows(self.prove_store(), timeout=self.timeout, include_asks=include_asks)
        rows = {}
        how = "sd list deferred + open --defer-until-present, --limit 0"
        try:
            for status in ("deferred", "open"):
                args = ["list", "--status", status, "--json", "--limit", "0"]
                if status == "open":
                    args.append("--defer-until-present")
                result = self._bd(*args)
                if result.returncode:
                    raise RuntimeError(_failure_reason(result))
                payload = json.loads(result.stdout)
                candidates = payload.get("issues") if isinstance(payload, dict) else None
                if (not isinstance(candidates, list) or payload.get("has_more") is not False
                        or payload.get("total") != len(candidates)):
                    raise ValueError("deferral listing did not prove completeness")
                for row in candidates:
                    if not isinstance(row, dict) or not row.get("id"):
                        raise ValueError("deferral listing returned an invalid issue")
                    if status == "open" and row.get("defer_until") is None:
                        raise ValueError("open deferral listing included an undated issue")
                    rows[row["id"]] = row
            return Answer.complete_read(list(rows.values()), how=how)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            return Answer.capped(list(rows.values()), how=how,
                                 caveat=f"deferral candidates unreadable: {error}")

    def open_children(self, parents) -> Answer[dict[str, int]]:
        """Only a complete projection can corroborate the closure candidates."""
        parents = list(dict.fromkeys(parents))
        how = "bounded Seeds open-child counts"
        if not parents:
            return Answer.complete_read({}, how=how)
        if not self._use_remote_projection():
            return Answer.capped({}, how=how, caveat="no remote projection")
        from .seeds_plate import open_children
        counts = open_children(self.prove_store(), parents, timeout=self.timeout)
        known = {key: count for key, count in counts.items() if count is not None}
        if len(known) != len(parents):
            return Answer.capped(known, how=how, caveat="incomplete child inventory")
        return Answer.complete_read(known, how=how)

    def _use_remote_projection(self) -> bool:
        if not self.quipu or not self.prove_store().graph:
            return False
        if self._native_projection is None:
            from .seeds_plate import uses_native_schema
            try:
                self._native_projection = uses_native_schema(self.prove_store(), timeout=self.timeout)
            except (OSError, ValueError, TypeError, KeyError) as error:
                raise StoreUnproven(f"seeds plate format unproven: {error}") from error
        return self._native_projection

    def capacity_rows(self, agent: str) -> Answer[list[dict]]:
        """Whole owner queue, never the plate reader's in-hand early return."""
        try:
            roster = getattr(self, "_roster_capacity", {})
            # Only the explicit crew render may reuse its frozen observation.
            # Admission callers without that render scope still read live.
            if getattr(self, "render_shape_reads", None) is not None and agent in roster:
                return roster[agent]
            return self.capacity_admission_rows(agent)
        except (OSError, ValueError, RuntimeError) as error:
            return Answer.capped([], how="Seeds capacity owner scope", caveat=str(error))

    def capacity_admission_rows(self, agent: str) -> Answer[list[dict]]:
        """A mutation cannot borrow a frozen crew-render membership snapshot."""
        try:
            if self._use_remote_projection():
                from .seeds_plate import owner_rows
                return owner_rows(self.prove_store(), agent, timeout=self.timeout, capacity=True)
            return self._owner_rows(agent)
        except (OSError, ValueError, RuntimeError) as error:
            return Answer.capped([], how="Seeds capacity owner scope", caveat=str(error))

    def capacity_waiting_ids(self, agent, rows, *, admission=False):
        """Positive external-blocker witnesses; never hydrate a whole board."""
        try:
            if not admission and agent in getattr(self, '_roster_waiting', {}):
                answer = self._roster_waiting[agent]
                if not answer.complete:
                    return answer
                ids = {row['id'] for row in rows}
                return Answer.complete_read(answer.exact() & ids, how=answer.how)
            if self._use_remote_projection():
                from .seeds_plate import external_blocked_ids
                found = external_blocked_ids(self.prove_store(), agent, rows,
                                             timeout=self.timeout)
                return Answer.complete_read(found, how='Seeds external blocking dependencies')
            # Old SDK rows carry open_blockers. Keep that bounded legacy path.
            from .plate_capacity import _external_dependencies
            from types import SimpleNamespace
            return Answer.complete_read(_external_dependencies(SimpleNamespace(get=self.get), rows, agent),
                                        how='SDK open blocking dependencies')
        except (OSError, ValueError, RuntimeError) as error:
            return Answer.capped(set(), how='Seeds external blocking dependencies', caveat=str(error))

    def _candidate_ready(self, rows, proof=None):
        """aegis-jve: readiness for a candidate SCAN (plates, tend, haul, ranking).

        Outside one tend pass every batch runs live; inside stale_ok() batches share
        one recent /watermark observation (at most stale_ttl() old, dropped by
        own writes) instead of an exact before/after fence per 125-row batch.
        Within tend, identical candidate queries share a pass-local observation.
        Never a claim proof: claim_ranked_pickup re-reads readiness under
        exact_reads(), and release gates are exact projections.
        """
        from .seeds_plate import unblocked_ids
        from .seeds_read_cache import stale_ok
        from .tend_read_reuse import candidate_scan
        with stale_ok(), candidate_scan():
            return unblocked_ids(proof or self.prove_store(), rows, timeout=self.timeout)

    def prepare_roster(self, agents):
        """One bounded native observation for this reader's named roster.

        No failed native read falls back to SDK hydration. The tracker belongs
        to one render; callers must construct a fresh reader for a fresh view.
        """
        if not self._use_remote_projection():
            return
        from .seeds_plate import owner_rows
        from .inbox import drop_parked
        agents = tuple(dict.fromkeys(agents))
        answer = owner_rows(self.prove_store(), None, plate_owners=agents, capacity=True,
                            timeout=self.timeout,
                            shape_reads=getattr(self, "render_shape_reads", None))
        self._roster_answers = {}
        self._roster_capacity = {}
        self._roster_ready = {}
        self._roster_waiting = {}
        if not answer.complete:
            self._roster_answers = {agent: answer for agent in agents}
            self._roster_capacity = {agent: answer for agent in agents}
            return
        rows = answer.exact()
        # Batch the named roster; mutation admission never reuses this render.
        try:
            from .seeds_plate import external_blocked_ids
            external = external_blocked_ids(self.prove_store(), None, rows, timeout=self.timeout)
            for agent in agents:
                ids = {r['id'] for r in rows if r.get('assignee') in {agent, agent.split('/')[-1]}}
                self._roster_waiting[agent] = Answer.complete_read(
                    ids & external, how='roster-scoped external blockers')
        except (OSError, ValueError, RuntimeError) as error:
            self._roster_waiting = {agent: Answer.capped(set(), how='roster external blockers',
                                                       caveat=str(error)) for agent in agents}
        for agent in agents:
            owners = {agent, agent.split("/")[-1]}
            own = [row for row in rows if row.get("assignee") in owners]
            self._roster_capacity[agent] = Answer.complete_read(own, how=answer.how)
            plate = [row for row in own if row["status"] in PLATE_STATUSES]
            self._roster_answers[agent] = Answer.complete_read(plate, how=answer.how)
            self._plate_projection_candidates[agent] = plate
        candidates = [row for row in drop_parked(rows) if row["status"] == "open"]
        try:
            ready = self._candidate_ready(candidates)
            self._roster_ready = {agent: Answer.complete_read(
                {row["id"] for row in self._plate_projection_candidates[agent]
                 if row["id"] in ready}, how="roster-scoped readiness") for agent in agents}
        except (OSError, ValueError, RuntimeError) as error:
            self._roster_ready = {agent: Answer.capped(set(), how="roster readiness",
                                      caveat=str(error)) for agent in agents}

    def directive_rows(self, rows):
        """One flat link read per tracker invocation; capacity never calls it."""
        from .directive_rank import read_links, annotate
        if not hasattr(self, '_directive_index'):
            try:
                self._directive_index = read_links(None, proof=self.prove_store())
            except Exception:
                self._directive_index = None
        return annotate(rows, self._directive_index)

    def plate_rows(self, agent: str, *, readiness: bool = False) -> Answer[list[dict]]:
        """Query both accepted owner spellings before selecting the plate.

        `readiness` adds a `ready` verdict to each projected row, inside the
        same requests. Other transports cannot and return their rows without it.

        Reading every active issue and filtering its owner locally costs a
        whole-board read on a remote store. Selection still uses br's ranking,
        readiness and partial-read rules; only the candidate set is narrower.
        """
        if agent in getattr(self, "_roster_answers", {}):
            return self._roster_answers[agent]
        # Remote plates need candidate fields, not bodies/comments/dependency
        # hydration. Local and older SDK transports retain their CLI contract.
        try:
            projected = self._use_remote_projection()
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            return Answer.capped([], how="Seeds owner plate format proof", caveat=str(error))
        if projected:
            from .seeds_plate import owner_rows
            self._plate_projection_candidates.pop(agent, None)
            full = owner_rows(self.prove_store(), agent, timeout=self.timeout, decision=True,
                              **({"readiness": True} if readiness else {}))
            self._decision_candidates[agent] = full
            answer = (Answer.complete_read([row for row in full.exact()
                      if row["status"] in PLATE_STATUSES], how=full.how)
                      if full.complete else full)
            if answer.complete:
                self._plate_projection_candidates[agent] = answer.exact()
            return answer
        # Most plate polls already hold work. Loading the open queue also
        # hydrates every unread message, then discards it. Probe each held
        # rank in precedence order; uncertainty stops discovery.
        from .protocols import _PLATE_RANK
        for status in sorted(_PLATE_RANK, key=_PLATE_RANK.get):
            held = self._owner_rows(agent, status=status)
            if not held.complete:
                return held
            if any(not is_board_message(row.get("title", "")) and not is_unworkable(row)
                   for row in held.exact()):
                return held
        return self._owner_rows(agent)

    @declared_read_operation("spec-boundary")
    def spec_rows(self, owner):
        if self.store:
            self.prove_store()
            value = self._spec_json("spec-changes")
            events = value.get("events")
            if not isinstance(events,list) or len(events) > 500:
                raise StoreUnproven("local spec changes UNKNOWN or capped")
            rows = []
            for event in events:
                recipient = event.get("recipient")
                if owner is not None and recipient not in (owner,owner.split("/")[-1]):
                    continue
                rows.append({"id":event["id"],"title":event["title"],"status":event["status"],
                    "priority":event["priority"],"labels":event["labels"],"assignee":recipient,
                    "spec_version":event["version"],"spec_previous_version":event["previous_version"],
                    "spec_changed_at":event["changed_at"]})
            return Answer.complete_read(rows,how="explicit local Seeds spec changes")
        if not self._use_remote_projection():
            raise StoreUnproven("spec boundary projection requires the selected remote schema")
        from .seeds_plate import owner_rows
        return owner_rows(self.prove_store(), owner, timeout=min(self.timeout,1), decision=True, only_specs=True, include_deferred=True)

    def _spec_json(self, *args):
        result = self._bd(*args, "--json")
        if result.returncode != 0:
            raise StoreUnproven(f"Seeds spec operation failed: {_failure_reason(result)[:160]}; no retry")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise StoreUnproven("invalid Seeds spec operation envelope")
        return value

    def spec_state(self, identifier):
        value = self._spec_json("spec-state", identifier)
        if (value.get("id") != identifier or type(value.get("version")) is not int
                or value["version"] < 0 or type(value.get("unacked")) is not bool):
            raise StoreUnproven("invalid spec state readback")
        return value

    def ack_spec(self, identifier, version, *, session=None):
        args = ["ack", identifier, "--version", str(version)]
        if session:
            args.extend(["--session",session])
        return self._spec_json(*args)

    def rescope(self, identifier, path, *, quote, requester, summary, urgent, session, dry_run=False):
        args = ["rescope", identifier, "--spec-file", str(path), "--quote", quote,
                "--requester", requester, "--summary", summary, "--session", session]
        if urgent:
            args.append("--urgent")
        if dry_run:
            args.append("--dry-run")
        value = self._spec_json(*args)
        if value.get("id") != identifier or type(value.get("version")) is not int:
            raise StoreUnproven("rescope result UNKNOWN; do not retry")
        return value

    def decision_rows(self, agent: str | None) -> Answer[list[dict]]:
        """Advisory fields; reuse a fresh worker plate's complete projection."""
        if agent is not None and agent in self._decision_candidates:
            return self._decision_candidates[agent]
        try:
            if not self._use_remote_projection():
                raise ValueError("decision projection unavailable on this transport")
            from .seeds_plate import owner_rows
            return owner_rows(self.prove_store(), agent, timeout=self.timeout, decision=True, include_deferred=agent is not None)
        except Exception as error:
            return Answer.capped([],how="Seeds decision fields",caveat=str(error))

    def unassigned_open_counts(self) -> tuple[int, int] | None:
        if not self._use_remote_projection():
            return None
        from .seeds_plate import unassigned_counts
        return unassigned_counts(self.prove_store(), timeout=self.timeout)

    def closed_status(self, identifier: str) -> Answer[bool] | None:
        if not self._use_remote_projection():
            return None
        from .seeds_plate import closed_status
        return closed_status(self.prove_store(), identifier, timeout=self.timeout)

    def comment_landed(self, identifier: str, index: int, body: str) -> Answer[bool] | None:
        """One exact comment read (aegis-n0wc); None when no remote projection."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import comment_landed
        return comment_landed(self.prove_store(), identifier, index, body, timeout=self.timeout)

    def pull_request_records(self, address: str, job: str | None = None) -> Answer[list[dict]] | None:
        """None when this board is not the shared one, so nothing is recorded there."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import pull_request_records
        return pull_request_records(self.prove_store(), address, job, timeout=self.timeout)

    def review_results(self, repo: str, pr: int) -> Answer[list[dict]] | None:
        if not self._use_remote_projection():
            return None
        from .seeds_plate import review_results
        return review_results(self.prove_store(), repo, pr, timeout=self.timeout)

    def run_results(self, identifier: str, title: str) -> Answer[list[dict]]:
        """Every item of exactly this title. An incomplete read raises: a caller
        creates one when there is none."""
        if self._use_remote_projection():
            from .seeds_plate import run_results
            return run_results(self.prove_store(), identifier, title, timeout=self.timeout)
        result = self._bd("list", "--all", "--title-contains", title, "--limit", "0", "--json")
        if result.returncode:
            raise RuntimeError(f"sd list exited {result.returncode}: {_failure_reason(result)[:160]}")
        payload = json.loads(result.stdout)
        rows = payload.get("issues") if isinstance(payload, dict) else None
        if (not isinstance(rows, list) or payload.get("has_more") is not False
                or any(not isinstance(row, dict) or not isinstance(row.get("title"), str) for row in rows)):
            raise ValueError("run result listing did not prove completeness")
        from .br import show
        found = []
        for row in rows:
            if row["title"] == title:
                full = show(self, row["id"])
                found.append(dict(id=full["id"], parent=full.get("parent"), status=full.get("status"),
                                  text=full.get("description")))
        return Answer.complete_read(found, how="sd list of one exact title, every status")

    def closed_statuses(self, identifiers, *, batch_size=25) -> Answer[dict[str, bool | None]] | None:
        if not self._use_remote_projection():
            return None
        from .seeds_plate import closed_statuses
        return Answer.complete_read(
            closed_statuses(self.prove_store(), identifiers, timeout=self.timeout, batch_size=batch_size),
            how="candidate condition map; every requested target present, unknown verdicts explicit")

    @staticmethod
    def _tend_order(rows):
        # Haul queues use the first row: retain SDK priority/creation/id order.
        # Missing dates cannot authorize a different dispatch head.
        from datetime import datetime
        def key(row):
            value = row.get("created_at")
            if not isinstance(value, str):
                raise StoreUnproven("tend row lacks creation ordering evidence")
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                raise StoreUnproven("tend creation date lacks timezone")
            from .protocols import rank_order
            return row["priority"], *rank_order(row.get("rank"), row.get("due_at"), value), row["id"]
        return sorted(rows, key=key)

    def tend_rows(self, owners):
        # The sweep reads its anchors separately and logs their gates there.
        result = self.feed_rows(owners, log=lambda text: None)
        if result is None:
            return None
        ready, active = result
        return self._tend_order(ready), self._tend_order(active)

    def haul_resume_revision(self, identifier):
        """Read only the held item's revision before stop-time hydration."""
        if not self.quipu:
            return None
        from .seeds_plate import _iri, _query, SCHEMA
        proof = self.prove_store()
        if not proof.graph:
            return None
        branches = [
            f'{{ GRAPH {_iri(graph)} {{ '
            f'?s <{SCHEMA}identifier> {json.dumps(identifier)} . '
            f'?s <{SCHEMA}version> ?revision }} }}'
            for graph in (proof.graph, proof.graph + '#seeds-ephemeral')]
        query = 'SELECT ?revision WHERE { ' + ' UNION '.join(branches) + ' } LIMIT 2'
        rows = _query(proof, query, self.timeout)['rows']
        if len(rows) != 1 or type(rows[0].get('revision')) is not int or rows[0]['revision'] < 1:
            return None
        return rows[0]['revision']

    def haul_active_rows(self, owner: str) -> Answer[list[dict]] | None:
        """The stop hook's own anchors, including future-dated held work.

        Unlike an idle sweep, a haul must retain parked active anchors. Native
        uncertainty raises rather than falling back to global SDK hydration.
        """
        if not self._use_remote_projection():
            return None
        from .seeds_plate import owner_rows
        proof = self.prove_store()
        from .haul_snapshot import read
        rows = read(proof, owner, self.timeout, lambda: owner_rows(
            proof, None, feed_owners=(owner,), active_only=True,
            include_waits=True, timeout=self.timeout).exact())
        # Active status proves neither closed dependencies nor a lapsed external
        # gate. The shared readiness projection reobserves both each pass, but
        # it drops a gated item without a word, so name those first.
        from .plate_capacity import drop_gated
        rows = drop_gated(rows)
        ready = self._candidate_ready(rows, proof)
        return Answer.complete_read(self._tend_order([r for r in rows if r["id"] in ready]),
                                    how="owner-scoped unblocked haul active anchors")

    def active_rows(self, owners: list[str]) -> Answer[list[dict]] | None:
        """Fresh active fields for the sweep's roster, including final barriers."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import owner_rows
        from .inbox import drop_parked
        # Occupancy and parked-date barriers use lean fields, never wait notes.
        rows = owner_rows(self.prove_store(), None, feed_owners=tuple(owners),
                          active_only=True, timeout=self.timeout).exact()
        return Answer.complete_read(
            self._tend_order([row for row in drop_parked(rows)
                              if row["status"] == "in_progress"]),
            how="fresh roster-scoped active fields")

    def ready_count(self) -> int | None:
        """Global utilization count from readiness metadata, not issue bodies."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import ready_count
        return ready_count(self.prove_store(), timeout=self.timeout)

    def feed_rows(self, owners: list[str], *, log=None) -> tuple[list[dict], list[dict]] | None:
        """Complete Rule Zero fields scoped to idle workers and unassigned work.

        A failed native projection raises; it cannot authorize a hydration
        fallback or an empty plate. Legacy transports keep their SDK path.
        """
        if not self._use_remote_projection():
            return None
        from .seeds_plate import owner_rows
        from .inbox import drop_parked
        rows = drop_parked(owner_rows(self.prove_store(), None,
                                    feed_owners=tuple(owners),
                                    timeout=self.timeout).exact())
        ready = [row for row in rows if row["status"] == "open"]
        # Readiness drops a gated item without a word; name it here.
        from .plate_capacity import drop_gated
        active = drop_gated([row for row in rows if row["status"] == "in_progress"], log)
        ids = self._candidate_ready(ready + active)
        return ([row for row in ready if row["id"] in ids],
                [row for row in active if row["id"] in ids])

    def priority_rows(self, *, ready_candidates=None, include_messages=False) -> tuple[list[dict], list[dict]] | None:
        """Lean fields for fleet priority advice; never change mutation reads."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import owner_rows
        rows = owner_rows(self.prove_store(), None, timeout=self.timeout,
                          include_messages=include_messages).exact()
        from .inbox import drop_parked
        rows = drop_parked(rows)
        ready = [row for row in rows if row["status"] == "open"]
        active = [row for row in rows if row["status"] == "in_progress"]
        # The advice consumer may prove most open items irrelevant before the
        # dependency read. Active rows preserve the SDK list semantics.
        candidates = ready_candidates(ready, active) if ready_candidates else ready
        unblocked = self._candidate_ready(candidates)
        return [row for row in candidates if row["id"] in unblocked], active

    def stopped_owner_rows(self, owners):
        """Work-only stopped-owner census; bounded repair, unchanged time ceiling."""
        if not self._use_remote_projection():
            raise ValueError('stopped-owner census requires native Seeds projection')
        if not owners or len(owners) > 100 or len(set(owners)) != len(owners):
            raise ValueError('stopped-owner scope unproven')
        from .seeds_plate import owner_rows
        return owner_rows(self.prove_store(), None, timeout=self.timeout,
                          plate_owners=tuple(owners), capacity=True,
                          include_deferred=True, include_messages=False,
                          recovery_tokens=8)

    def stranded_rows(self, owners):
        """Complete owner-scoped census of parked and active WORK.

        Inbox pointers are excluded at the query. They are never release
        candidates, and hydrating them overflowed the plate field budget once
        open pointers reached the thousands: every pass then refused, so no
        work was ever observed or released (aegis-byt).
        """
        if not self._use_remote_projection():
            raise ValueError('stranded owner census requires native Seeds projection')
        if not owners or len(owners) > 100 or len(set(owners)) != len(owners):
            raise ValueError('stranded owner scope unproven')
        return self.stopped_owner_rows(owners).exact()

    def ranking_rows(self):
        """Complete lean active/deferred metadata and proven unowned READY rows."""
        if not self._use_remote_projection():
            return None
        from .seeds_plate import ranking_rows
        from .priority_advisory import workable
        # aegis-bzc: the dedicated bounded cohort reader. owner_rows(None,
        # include_deferred=True) is refused before any query by design.
        rows = ranking_rows(self.prove_store(), timeout=self.timeout).exact()
        candidates = [r for r in rows if r.get("status") == "open" and workable(r)]
        ready = self._candidate_ready(candidates)
        return [r for r in candidates if r["id"] in ready], rows

    def queue_rows(self, lanes=('now', 'next')):
        from .seeds_plate import queue_rows
        return queue_rows(self.prove_store(), timeout=self.timeout, lanes=lanes).exact()

    def queue_owner_rows(self, owner):
        from .seeds_plate import owner_rows
        return self.directive_rows(owner_rows(self.prove_store(), owner, timeout=self.timeout,
                          include_deferred=True).exact())

    def _owner_rows(self, agent: str, *, include_closed: bool = False,
                    messages_only: bool = False, status: str | None = None) -> Answer[list[dict]]:
        rows = {}
        how = f"sd list --assignee for {agent!r} and its short spelling, --limit 0"
        for owner in dict.fromkeys((agent, agent.split("/")[-1])):
            for prefix in (MESSAGE_PREFIXES if messages_only else (None,)):
                try:
                    arguments = ["list", "--assignee", owner, "--json", "--limit", "0"]
                    if status is not None:
                        arguments += ["--status", status]
                    if include_closed:
                        arguments.append("--all")
                    if prefix is not None:
                        arguments += ["--title-contains", prefix]
                    result = self._bd(*arguments)
                    if result.returncode:
                        raise RuntimeError(_failure_reason(result))
                    payload = json.loads(result.stdout)
                    candidates = payload.get("issues") if isinstance(payload, dict) else None
                    if not isinstance(candidates, list):
                        raise ValueError("listing returned no issue array")
                    if payload.get("has_more") is not False or payload.get("total") != len(candidates):
                        raise ValueError("owner listing did not prove completeness")
                    source_tx = self._read_tx(result)
                    for row in candidates:
                        if not isinstance(row, dict) or not row.get("id"):
                            raise ValueError("listing returned an invalid issue")
                        # Only the list transport can date this observation.
                        if source_tx is not None or "tx" in row:
                            row = dict(row, tx=source_tx)
                        rows[row["id"]] = row
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    # Once completeness is lost, more prefix/owner reads only amplify
                    # an overloaded backend; preserve observed rows and stop.
                    return Answer.capped(list(rows.values()), how=how,
                        caveat=f"sd plate listing failed for owner {owner}: {error}; list fan-out stopped")
        return Answer.complete_read(list(rows.values()), how=how)

    def inbox_items(self, agent: str, include_closed: bool = False) -> Answer[list[WorkItem]]:
        """aegis-jve J3: inbox views tolerate stale_ttl() (own writes invalidate)."""
        from .seeds_read_cache import stale_ok
        with stale_ok():
            return self._inbox_items_live(agent, include_closed=include_closed)

    def _inbox_items_live(self, agent: str, include_closed: bool = False) -> Answer[list[WorkItem]]:
        """Read only this recipient's messages, with closed receipt support."""
        try:
            answer = self._inbox_metadata(agent, include_closed=include_closed)
        except (OSError, ValueError, RuntimeError) as error:
            return Answer.capped([], how="Seeds inbox format proof", caveat=str(error))
        if answer is None:
            answer = self._owner_rows(agent, include_closed=include_closed, messages_only=True)
        # Each bounded read is ordered, but their union must keep the SDK's
        # global priority/creation/id order before dates leave the projection.
        rows = sorted(answer.at_least(), key=lambda row: (
            row.get("priority", 2), row.get("created_at", ""), row["id"]))
        items = [WorkItem(id=row["id"], title=row.get("title", ""),
                          status=row.get("status", "open"), assignee=row.get("assignee"),
                          priority=row.get("priority", 2)) for row in rows
                 if is_message(row.get("title", ""))]
        how = answer.how + ", --title-contains each of " + "/".join(MESSAGE_PREFIXES) + (", --all" if include_closed else "")
        if answer.complete:
            return Answer.complete_read(items, how=how)
        return Answer.capped(items, how=how, caveat=answer.caveat)

    def _inbox_metadata(self, agent, *, include_closed=False, identifiers=None):
        """One fresh read; only a positive legacy marker permits SDK fallback."""
        proof = self.prove_store()
        if not self.quipu or not proof.graph or self._native_projection is False:
            return None
        from .seeds_inbox import LegacyInboxSchema, read
        from .query_identity import declared_read_operation
        try:
            with declared_read_operation("show" if identifiers is not None else "owner-rows"):
                answer = read(proof, agent, include_closed=include_closed,
                              identifiers=identifiers, timeout=self.timeout)
        except LegacyInboxSchema:
            self._native_projection = False
            return None
        if answer.complete:
            self._native_projection = True
        return answer

    def inbox_count(self, agent):
        """aegis-jve J3: inbox views tolerate stale_ttl() (own writes invalidate)."""
        from .seeds_read_cache import stale_ok
        with stale_ok():
            return self._inbox_count_live(agent)

    def _inbox_count_live(self, agent):
        """Count membership independently of the metadata field budget."""
        from .seeds_inbox import LegacyInboxSchema
        from .seeds_inbox_window import count
        try:
            proof = self.prove_store()
            if not self.quipu or not proof.graph or self._native_projection is False:
                return None
            return count(proof, agent, timeout=self.timeout)
        except LegacyInboxSchema:
            self._native_projection = False
            return None
        except (OSError, ValueError, RuntimeError) as error:
            return Answer.capped(0, how="Seeds inbox membership count", caveat=str(error))

    def inbox_page(self, agent, *, limit=100, oldest_first=False):
        """A counted view, never a claim that the window is the whole queue."""
        from .seeds_inbox_window import page_ids
        from .answer import PartialAnswer
        try:
            observed = self._inbox_count_live(agent)  # count and window: one live view
            if observed is None:
                return None
            total = observed.exact()
            if not total:
                return Answer.complete_read((0, []), how=observed.how)
            ids = page_ids(self.prove_store(), agent, limit=limit,
                           oldest_first=oldest_first, timeout=self.timeout).exact()
            if not ids:
                raise ValueError("inbox changed between count and identity window; retry read")
            items = self.inbox_receipts(agent, ids).exact()
            by_id = {item.id: item for item in items}
            values = [by_id[i] for i in ids if by_id[i].status not in ("closed", "tombstone")]
            if not values or len(values) > total:
                raise ValueError("inbox membership changed during the view; retry read")
            return Answer.complete_read((total, values),
                how="membership count then bounded identities and fresh exact metadata; not atomic")
        except (OSError, ValueError, RuntimeError, KeyError, PartialAnswer) as error:
            return Answer.capped((0, []), how="Seeds bounded inbox view", caveat=str(error))

    def _delivery_marker_sdk(self, agent, marker):
        """Legacy compatibility: capped marker query, never recipient history."""
        from .inbox import _body_of
        from .seeds_inbox import STATUSES
        how = "sd list exact recipient, all statuses, opaque marker, limit 3"
        try:
            if not isinstance(marker, str) or not marker or len(marker.encode()) > 512:
                raise ValueError("invalid delivery marker")
            owners = tuple(dict.fromkeys((agent, agent.split('/')[-1])))
            if any(not owner for owner in owners):
                raise ValueError("empty inbox owner")
            found = {}
            for owner in owners:
                result = self._bd("list", "--assignee", owner, "--all", "--title-contains",
                                  marker, "--limit", "3", "--json")
                if result.returncode:
                    raise RuntimeError(_failure_reason(result))
                payload = json.loads(result.stdout)
                rows = payload.get("issues") if isinstance(payload, dict) else None
                if (not isinstance(rows, list) or len(rows) >= 3
                        or payload.get("has_more") is not False
                        or type(payload.get("total")) is not int
                        or payload['total'] != len(rows)):
                    raise ValueError("marker listing did not prove bounded completeness")
                for row in rows:
                    if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                            or not row['id'] or not isinstance(row.get('title'), str)
                            or row.get('assignee') not in owners or row.get('status') not in STATUSES
                            or type(row.get('priority')) is not int or not 0 <= row['priority'] <= 4):
                        raise ValueError("invalid marker receipt metadata")
                    if not is_message(row['title']) or not _body_of(row['title']).startswith(marker + ' '):
                        continue
                    item = WorkItem(id=row['id'],title=row['title'],assignee=row['assignee'],
                                    status=row['status'],priority=row['priority'])
                    if item.id in found and found[item.id] != item:
                        raise ValueError("ambiguous marker receipt metadata")
                    found[item.id] = item
            if len(found) > 1:
                raise ValueError("ambiguous durable delivery: multiple receipts")
            return Answer.complete_read(list(found.values()), how=how)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            return Answer.capped([], how=how, caveat=str(error))

    def inbox_delivery(self, agent, marker):
        """Bounded marker recovery, with positive legacy compatibility only."""
        from .seeds_inbox import LegacyInboxSchema, marker_ids
        from .answer import PartialAnswer
        try:
            proof = self.prove_store()
            if not self.quipu or not proof.graph or self._native_projection is False:
                return self._delivery_marker_sdk(agent, marker)
            identifiers = marker_ids(proof, agent, marker, timeout=self.timeout).exact()
            if not identifiers:
                return Answer.complete_read([], how="complete bounded marker lookup, no receipt")
            return self.inbox_receipts(agent, identifiers)
        except LegacyInboxSchema:
            self._native_projection = False
            return self._delivery_marker_sdk(agent, marker)
        except (OSError, ValueError, RuntimeError, LookupError, PartialAnswer) as error:
            return Answer.capped([], how="bounded delivery marker recovery", caveat=str(error))

    def inbox_receipts(self, agent, identifiers):
        """Fresh exact identity fields before acknowledging known receipts.

        Do not hydrate descriptions/comments just to prove id/title/recipient.
        The subsequent SDK close retains its own current-state CAS checks.
        """
        try:
            identifiers = list(dict.fromkeys(identifiers))
            items = []
            for start in range(0, len(identifiers), 25):
                batch = identifiers[start:start + 25]
                answer = self._inbox_metadata(agent, include_closed=True, identifiers=batch)
                if answer is None:
                    items.extend(self.get(i) for i in batch)
                    continue
                if not answer.complete:
                    return Answer.capped([], how=answer.how, caveat=answer.caveat)
                items.extend(WorkItem(id=r["id"], title=r["title"], status=r["status"],
                                      assignee=r["assignee"], priority=r["priority"])
                             for r in answer.exact())
            return Answer.complete_read(items, how="fresh exact inbox receipt batches")
        except (OSError, ValueError, RuntimeError, LookupError) as error:
            return Answer.capped([], how="exact inbox receipts", caveat=str(error))

    def plate_ready_ids(self, agent: str) -> Answer[set[str]]:
        """Read readiness only for the owner spellings used by plate selection."""
        if agent in getattr(self, "_roster_ready", {}):
            return self._roster_ready[agent]
        try:
            projected = self._use_remote_projection()
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            return Answer.capped(set(), how="Seeds owner readiness format proof", caveat=str(error))
        if projected:
            from .seeds_plate import owner_rows
            from .answer import PartialAnswer
            from .inbox import drop_parked
            try:
                rows = self._plate_projection_candidates.get(agent)
                if rows is None:
                    rows = owner_rows(self.prove_store(), agent, timeout=self.timeout).exact()
                candidates = [row for row in drop_parked(rows)
                              if row["status"] == "open" and not is_board_message(row["title"])]
                ready = self._candidate_ready(candidates)
                return Answer.complete_read(ready, how="Seeds scoped readiness of projected owner IDs")
            except (OSError, ValueError, RuntimeError, PartialAnswer) as error:
                return Answer.capped(set(), how="Seeds scoped readiness", caveat=str(error))
        ready = set()
        how = f"sd ready --assignee for {agent!r} and its short spelling, --limit 0"
        try:
            for owner in dict.fromkeys((agent, agent.split("/")[-1])):
                result = self._bd("ready", "--assignee", owner, "--json", "--limit", "0")
                if result.returncode:
                    raise RuntimeError(_failure_reason(result))
                payload = json.loads(result.stdout)
                candidates = payload.get("issues") if isinstance(payload, dict) else payload
                if not isinstance(candidates, list):
                    raise ValueError("readiness returned no issue array")
                if isinstance(payload, dict) and (
                        payload.get("has_more") is not False
                        or payload.get("total") != len(candidates)):
                    raise ValueError("owner readiness did not prove completeness")
                for row in candidates:
                    if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                            or not row["id"].strip()):
                        raise ValueError("owner readiness returned an invalid issue ID")
                    ready.add(row["id"])
            return Answer.complete_read(ready, how=how)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            return Answer.capped(ready, how=how, caveat=f"owner readiness unreadable: {error}")

    @staticmethod
    def _translate(args: "tuple[str, ...]") -> "tuple[str, ...]":
        # br: `comments <id> [--json]`; sd: `comments list <id> [--json]`.
        if len(args) >= 2 and args[0] == "comments" and args[1] not in (
                "add", "list", "delete", "edit", "--help", "-h"):
            return ("comments", "list", *args[1:])
        return args

    def _bd_in(self, repo: "str | None", *args: str) -> subprocess.CompletedProcess:
        self.prove_store()
        from .actor_identity import authenticated_actor
        actor = authenticated_actor() or os.environ.get("SHANTY_AGENT", "").strip()
        explicit_actor = any(arg == "--actor" or arg.startswith("--actor=") for arg in args)
        # A write the st controller makes FOR an ephemeral job (its result
        # evidence after a refused launch) carries the job's name as the actor;
        # the signing profile, and so the recorded principal, stay this process.
        declared = getattr(self, "declared_actor", None)
        named = declared or actor
        identity = ["--actor", named] if named and not explicit_actor else []
        translated = list(self._translate(args))
        from .tracker_result import active
        if active() and "--json" not in translated:
            translated.append("--json")
        verb = translated[0] if translated else ""
        read_only = verb in _READ_VERBS or (
            verb in ("msg", "comments") and len(translated) > 1
            and translated[1] in ("list", "show", "inbox"))
        cmd = [self._bin, *self._location(), *identity, *translated]
        options = dict(cwd=repo, capture_output=True, text=True,
                              timeout=self.timeout, **sdk_subprocess_options(
                                  read_operation=verb if read_only else None))
        from .actor_identity import config_environment
        pinned_config = config_environment()
        if pinned_config:
            options['env'] = dict(options.get('env') or os.environ, **pinned_config)
        from .mini_dispatch import home_environment
        options['env'] = home_environment(options.get('env'))
        # aegis-jve J3: inside stale_ok(), sd list/ready answers are shared per
        # host for at most stale_ttl() seconds; any non-read through st bumps
        # the generation so no earlier answer is served again.
        from . import seeds_read_cache
        hit = publish = None
        if verb in ("list", "ready") and "--hauls" not in translated:
            def _valid(value):
                if not isinstance(value, str):
                    raise ValueError("cached sd stdout is not text")
                return value
            # Only inside an explicit stale_ok() scope (stop hooks, inbox views);
            # every other caller keeps a live read.
            # Everything that can change what this child answers is in the key:
            # the argv (store, location, --actor), the working directory, the
            # pinned config and the seeds/quipu identity environment.
            env = options.get('env') or os.environ
            identity_env = sorted((k, v) for k, v in env.items()
                                  if k.startswith(("SEEDS_", "SD_", "QUIPU_", "SHANTY_"))
                                  or k in ("HOME", "XDG_CONFIG_HOME", "USER"))
            cache_parts = ["sd", cmd, repo or os.getcwd(),
                           sorted(pinned_config.items()) if pinned_config else [], identity_env]
            hit, publish = seeds_read_cache.stale_lookup(cache_parts, _valid)
        if hit is not None:
            result = subprocess.CompletedProcess(cmd, 0, hit, "")
            from .tracker_result import observe
            observe(result)
            return result
        spawn_attempt.sd_environment(options['env'], show=verb == "show")
        # Reads retain their original route and budget. Optional signing
        # observation belongs only to the actual Seeds mutation child.
        from .advise_signing import mutation, run
        def execute():
            result = None
            try:
                if mutation(self._translate(args)) and not pinned_config:
                    asserted = named
                    for i, arg in enumerate(args):
                        if arg.startswith('--actor='):
                            asserted = arg.partition('=')[2]
                        elif arg == '--actor' and i + 1 < len(args):
                            asserted = args[i + 1]
                    result = run(cmd, actor=actor, asserted_actor=asserted,
                               identity_command=[self._bin, *self._location(), 'identity', '--json'],
                               options=options, runner=subprocess.run)
                else:
                    result = subprocess.run(cmd, **options)
                return result
            finally:
                # A write that timed out or raised may still have landed.
                if not read_only:
                    if (translated[:2] in (["msg", "send"], ["msg", "read"], ["msg", "ack"])
                            and result is not None and result.returncode == 0):
                        seeds_read_cache.invalidate_stale(message_only=True)
                    else:
                        # A comment cannot change whose hook an item is on.
                        seeds_read_cache.invalidate_stale(
                            hook_change=translated[:1] != ["comments"])

        if publish is not None:
            from .seeds_read_flight import coalesce, SharedReadFailed

            def lookup():
                text, save = seeds_read_cache.stale_lookup(cache_parts, _valid)
                cached = subprocess.CompletedProcess(cmd, 0, text, "") if text is not None else None

                def save_result(result):
                    if result.returncode == 0 and isinstance(result.stdout, str):
                        save(result.stdout)

                return cached, save_result if save is not None else None

            class FailedRead(Exception):
                def __init__(self, result):
                    self.result = result

            def fetch_read():
                result = execute()
                if result.returncode != 0:
                    # The leader retains its actual child evidence. Recording
                    # failure in the flight prevents each waiter spawning sd.
                    raise FailedRead(result)
                return result

            try:
                result = coalesce(seeds_read_cache._directory(), cache_parts, self.timeout,
                                  lookup=lookup, fetch=fetch_read)
            except FailedRead as error:
                result = error.result
            except SharedReadFailed as error:
                # Adapter refusal, not an observed SDK exit: no child ran for
                # this waiter and no cached success/empty stdout is claimed.
                result = subprocess.CompletedProcess(cmd, 75, "",
                    f"shared read refused before SDK dispatch: {error}")
        else:
            result = execute()
        from .tracker_result import observe
        observe(result)
        return result

    def _get_failure(self, item_id, result) -> str:
        where = self.store or self.quipu
        return (f"sd show {item_id} failed: {_failure_reason(result)} — "
                f"seeds store {where}")


def br_like_tracker(get, backend: "str | None" = None, *, repo: "str | None" = None,
                    timeout: "int | None" = None) -> BrTracker:
    """The tracker for a br-like backend, from a deployment-default getter.

    `get(key)` returns a SHANTY_* deployment value or None. `backend` overrides
    SHANTY_BACKEND (an explicit --backend). Every site that builds a br-like
    tracker goes through here, so `seeds` cannot reach one site and miss another.
    """
    from .beads import EXTRA_REPOS_KEY, parse_extra_repos
    backend = backend or get("SHANTY_BACKEND") or "files"
    repo = repo or get("SHANTY_BR_REPO") or get("SHANTY_BEADS_REPO")
    kw = {"timeout": timeout} if timeout is not None else {}
    if backend == "seeds":
        return SdTracker(repo=repo, store=get("SHANTY_SD_STORE"),
                         quipu=get("SHANTY_SD_QUIPU"), prefix=get("SHANTY_SD_PREFIX"),
                         **kw)
    return BrTracker(repo=repo, extra_repos=parse_extra_repos(get(EXTRA_REPOS_KEY)), **kw)
