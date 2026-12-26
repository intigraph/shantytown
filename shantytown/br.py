"""br — SQLite+JSONL tracker backend, beside the legacy bd adapter."""
from __future__ import annotations

from .ask_visibility import is_ask

import json
import os
import re
import subprocess
import sys
import tempfile

from .beads import (BeadsTracker, _PLATE_RANK, _priority, plate_key,
                    ready_ids_or_none, name_the_blocker)
from .protocols import is_blocked
from .inbox import OperationClaimRefused, is_deploy_operation, drop_parked, is_board_message, is_ops_record, is_unworkable
from .protocols import BLOCKER_KIND_LABELS, WorkItem
from .deferral_notes import MARKER_PREFIX, historical_notes, merge_deferral_notes


class TrackerUpdateError(RuntimeError):
    """Complete structured write diagnostics; never retry automatically."""

    def __init__(self, error):
        self.error = error
        self.details = error.get("details")
        self.code = error.get("code")
        super().__init__(json.dumps({"error": error}, ensure_ascii=False, sort_keys=True))


class UpdateConflict(TrackerUpdateError):
    """The guarded update refused without mutation."""


class UpdateIndeterminate(TrackerUpdateError):
    """The write may have landed; retain its operation identity for readback."""


class BrTracker(BeadsTracker):
    """The three-operation Tracker protocol implemented through ``br``."""

    #: Nearly every method here is inherited from BeadsTracker, which builds its
    #: error text from this name. Without it those messages say "bd" for a
    #: failure `br` produced (aegis-7okaae).
    _tool = "br"

    def _bd_in(self, repo: "str | None", *args: str,
               stdin: "str | None" = None) -> subprocess.CompletedProcess:
        cmd = [os.environ.get("SHANTY_BR_BIN", "br"), *args]
        return subprocess.run(cmd, cwd=repo, capture_output=True, text=True,
                              timeout=self.timeout, input=stdin)

    def _get_failure(self, item_id, result) -> str:
        transport = os.environ.get("SHANTY_BR_BIN", "br")
        return (f"br show {item_id} failed: {_failure_reason(result)} — "
                f"configured board via {transport}, cwd={self.repo or '(default)'}; "
                "check this deployment's board transport, not unrelated local stores")

    def _bd(self, *args: str) -> subprocess.CompletedProcess:
        # Defined here (rather than inherited) so bd-specific test guards and
        # monkeypatches cannot accidentally turn a br call into a bd call.
        return self._bd_in(self.repo, *args)

    def _merged_notes(self, item_id: str, reason: str) -> "tuple[str, bool]":
        """Existing notes + `reason`, and whether the write needs --force.

        CANNOT-TELL MUST NOT FORCE. If the item cannot be read, this returns the
        bare reason with force=False, so br's own guard refuses the write rather
        than this code overwriting notes it never saw. A refusal costs a retry; a
        blind force costs the resume_when condition permanently.
        """
        try:
            reader = getattr(self, "defer_read", None)
            if callable(reader):
                existing = reader(item_id).notes
            else:
                r = self._bd_for(item_id, "show", item_id, "--json")
                if r.returncode != 0:
                    return reason, False
                value = json.loads(r.stdout) if r.stdout.strip() else {}
                if isinstance(value, dict) and "issues" in value:
                    value = value["issues"]
                if isinstance(value, list):
                    value = value[0] if value else {}
                existing = value.get("notes") if isinstance(value, dict) else None
        except Exception:
            return reason, False
        merged, force = merge_notes(existing, reason)
        if force and existing and existing not in merged and historical_notes(existing) not in merged:
            # Belt and braces: never force a write that drops what was there.
            return reason, False
        return merged, force

    def update(self, item_id: str, **fields) -> None:
        replace_text = fields.pop("replace_text", False)
        if type(replace_text) is not bool or (replace_text and not any(
                isinstance(fields.get(key), str) for key in ("notes", "description"))):
            raise ValueError("text replacement requires explicit notes or description")
        selected = fields.pop("blocker_kind", None)
        reason = fields.pop("defer_reason", None)
        status = fields.pop("status", None)
        # THE PROTOCOL FIELD IS `defer_until`; br'S FLAG IS `--defer`. The generic
        # loop below would emit `--defer-until`, which br rejects — so the mapping
        # lives here, with the backend that owns the spelling, rather than leaking
        # a br-ism into the dispatcher. Unlike the notes route, this writes a
        # first-class column and is NOT subject to the non-empty-notes overwrite
        # protection (aegis-bqcjws).
        defer_until = fields.pop("defer_until", None)

        # br protects terminal transitions behind dedicated verbs.
        if status == "closed":
            close_reason = fields.pop("close_reason", None)
            close_args = ["close", item_id, "--json"]
            if close_reason is not None:
                close_args.extend(["--reason", close_reason])
            r = self._bd_for(item_id, *close_args)
            if r.returncode != 0:
                # An observe warning can precede the real refusal, while the
                # JSON reason may be on stdout. Keep both through the CLI's
                # structured-error path rather than truncating the warning.
                raise TrackerUpdateError({
                    "code": "CLOSE_FAILED",
                    "message": (f"{self._tool} close {item_id} failed; outcome unproven, "
                                "read back before retry"),
                    "details": {"backend": self._tool, "exit_code": r.returncode,
                                "stdout": _close_diagnostic(r.stdout),
                                "stderr": _close_diagnostic(r.stderr)},
                })
            if not fields and selected is None and reason is None:
                return

        args = ["update", item_id]
        for operation in ("add", "remove"):
            for label in fields.pop(operation + "_labels", ()):
                args.append(f"--{operation}-label={label}")
        if replace_text:
            args.append("--force")
        if status is not None and status != "closed":
            args.append(f"--status={status}")
        for key, value in fields.items():
            if value is not None:
                flag = "type" if key == "issue_type" else key.replace("_", "-")
                args.append(f"--{flag}={value}")
        if defer_until is not None:
            args.append(f"--defer={defer_until}")
        if selected is not None:
            args.append(f"--add-label={selected}")
            args.extend(
                f"--remove-label={old}"
                for old in sorted(set(BLOCKER_KIND_LABELS.values()) - {selected}))
        if reason is not None:
            merged, force = self._merged_notes(item_id, reason)
            args.append(f"--notes={merged}")
            if force:
                args.append("--force")
        if len(args) == 2:
            return
        if "if_revision" in fields:
            args.append("--json")
        r = self._bd_for(item_id, *args)
        if r.returncode != 0:
            if "if_revision" in fields and r.returncode in (4, 8):
                try:
                    error = json.loads(r.stdout)["error"]
                except (ValueError, KeyError, TypeError):
                    error = None
                expected = {4: "CONFLICT", 8: "INDETERMINATE"}[r.returncode]
                if isinstance(error, dict) and error.get("code") == expected:
                    exception = UpdateConflict if r.returncode == 4 else UpdateIndeterminate
                    raise exception(error)
            raise TrackerUpdateError({
                "code": "UPDATE_FAILED",
                "message": (f"{self._tool} update {item_id} failed; outcome unproven, "
                            "read back before retry"),
                "details": {"backend": self._tool, "exit_code": r.returncode,
                            "stdout": _close_diagnostic(r.stdout),
                            "stderr": _close_diagnostic(r.stderr)},
            })


NOTES_SEPARATOR = "\n\n"


def merge_notes(existing: str | None, addition: str) -> tuple[str, bool]:
    """(notes to write, whether --force is required) for APPENDING a defer reason.

    `st work defer` used to write `--notes={reason}` unconditionally, and `br update`
    refuses to replace non-empty notes with different content (beads #467). So
    defer failed on exactly the population it is most often aimed at: a bead that
    has been deferred BEFORE carries `resume_when:` in its Notes, and re-deferring
    after a cycle of work is the commonest defer there is. st fleet tend's self-heal
    told agents to run that very command (aegis-c14kn6 is a sibling of this: a
    tool advising an action it makes impossible).

    ⚠ THE OBVIOUS FIX IS DATA LOSS. Adding `--force` alone makes the write
    succeed by DESTROYING the existing notes — on these beads that is the
    machine-readable `resume_when` gate and the only record of how to re-test.
    The br guard is right; what was wrong is replacing instead of appending.

    Ordinary prose retains the original verbatim. A new resume marker retains
    the original prose with old marker prefixes made inert; the caller verifies
    that preserved history before permitting force.
    """
    if MARKER_PREFIX.search(addition):
        return merge_deferral_notes(existing, addition)
    old = existing or ""
    if not old.strip():
        return addition, False
    if old.strip() == addition.strip():
        # Byte-identical is not a replacement; br permits it without --force.
        return addition, False
    if old in addition:
        # The caller already merged (the documented two-step). Preserving.
        return addition, True
    return old + NOTES_SEPARATOR + addition, True


_BEARER_ANY = re.compile(r"(?i)(bearer\s+)(\S+)")


def redact_cause(text: str) -> str:
    """Mask credential-shaped text in a failure message. Call it BEFORE any cut.

    The shared output redactor needs 24+ token characters, so a cut that lands
    inside a token leaves a shorter fragment it cannot see (grant's review of
    aegis-epi #360: a 400-char bound kept 10 token chars). Redact the whole
    text first, then mask any value after "bearer" whatever its length.
    """
    from .stats import _redact_bearer_output
    text = _redact_bearer_output(text.encode())[0].decode(errors="replace")
    return _BEARER_ANY.sub(lambda m: m.group(1) + "[REDACTED]", text)


def _close_diagnostic(text: str) -> str:
    """Redact before bounding; retain the final refusal after leading warnings."""
    text = redact_cause(text.strip())
    if len(text) <= 2048:
        return text
    omitted = len(text) - 2048
    return text[:768] + f"\n[{omitted} characters omitted]\n" + text[-1280:]


_TIMING = re.compile(r"sd [a-z-]+: \w*phase_span ")


def _unknown_msg_ack(result) -> bool:
    # A server can quote the parser error in either stream. Only clap's own
    # usage failure proves that no write ran, before _failure_reason extracts
    # JSON messages or truncates the diagnostic.
    return (result.returncode == 2 and not result.stdout
            and re.fullmatch(
                r"error: unrecognized subcommand 'ack'"
                r"(?:\n\nUsage: sd msg (?:\[OPTIONS\] )?<COMMAND>"
                r"\n\nFor more information, try '--help'\.)?\n?",
                result.stderr) is not None)


def _failure_reason(r) -> str:
    """The human reason a br call failed.

    br reports failures as a JSON envelope on STDOUT and frequently leaves
    STDERR EMPTY, so the obvious `r.stderr` read renders a real fault as a blank
    reason. That is how the NA store took `st anchor` down fleet-wide while the
    only message anyone saw ended at the colon with nothing after it
    (aegis-r2isg's shantytown seam) - an outage that named its own cause and
    still read as a mystery. Prefer the envelope, fall back to stderr, and never
    return "" so a caller can always print something.
    """
    try:
        err = (json.loads(r.stdout) or {}).get("error") or {}
        code, msg = err.get("code"), err.get("message")
        if code or msg:
            return redact_cause(f"{code}: {msg}" if code and msg else str(code or msg))
    except (ValueError, AttributeError, TypeError):
        pass
    # sd prints its timing line before the refusal, and a cut kept only the timing.
    lines = r.stderr.strip().splitlines()
    text = "\n".join([line for line in lines if not _TIMING.match(line)] or lines)
    return redact_cause(text)[:200] or f"br exited {r.returncode} with no message"


def rows_partial(tracker: BrTracker) -> "tuple[list[dict], list[str]]":
    """Rows from every READABLE store, plus one named note per store that failed.

    The union-query contract (`rows()`, below) is unchanged and still refuses a
    partial answer. This is the seam underneath it, for the one caller that must
    survive an unreadable store: `plate()`. See its docstring for why the answer
    there is "degrade LOUDLY", not "raise" and not "shorten quietly".
    """
    out: list[dict] = []
    failures: list[str] = []
    repos = tracker.repos or [None]
    for repo in repos:
        r = tracker._bd_in(repo, "list", "--json", "--limit", "0")
        if r.returncode != 0:
            failures.append(
                f"br list failed for store {repo or '(default)'}: "
                f"{_failure_reason(r)}")
            continue
        payload = json.loads(r.stdout) if r.stdout.strip() else {}
        out.extend(payload.get("issues", []) if isinstance(payload, dict) else payload)
    return out, failures


def rows(tracker: BrTracker) -> list[dict]:
    """Every issue in every configured br store, refusing partial unions."""
    out, failures = rows_partial(tracker)
    if failures:
        raise RuntimeError(failures[0])
    return out


def _union_listing(tracker: BrTracker, *args: str, what: str) -> list[dict]:
    """One br listing across the PRIMARY and every EXTRA store.

    The primary failing RAISES, exactly as the single-store reader did: it holds
    nearly every agent's work, so a short answer there is a wrong answer. An EXTRA
    store failing DEGRADES LOUDLY instead (the plate() rule, aegis-r2isg): its rows
    are skipped and the store is NAMED on stderr. Without this the haul feed read
    only the primary, so work living in a repo store was on a plate but never fed.
    """
    first = tracker._bd(*args)
    if first.returncode != 0:
        raise RuntimeError(f"{what} failed: {_failure_reason(first)}")
    out = _issues(first)
    for repo in getattr(tracker, "extra_repos", None) or []:
        if repo == tracker.repo:
            continue
        r = tracker._bd_in(repo, *args)
        if r.returncode != 0:
            print(f"st: {what} SKIPPED extra store {repo}: {_failure_reason(r)}; "
                  "its work is missing from this answer", file=sys.stderr)
            continue
        out.extend(_issues(r))
    return out


def _issues(r) -> list[dict]:
    payload = json.loads(r.stdout) if r.stdout.strip() else []
    return payload.get("issues", []) if isinstance(payload, dict) else payload


def ready(tracker: BrTracker) -> list[dict]:
    """The complete br ready set, preserving dependency filtering, across stores."""
    return _union_listing(tracker, "ready", "--json", "--limit", "0", what="br ready")


def in_progress(tracker: BrTracker) -> list[dict]:
    """The complete active-anchor set from br: in_progress, minus rows parked
    by a future defer_until (aegis-1d3fze; see inbox.drop_parked)."""
    rows = _union_listing(tracker, "list", "--status", "in_progress", "--json",
                          "--limit", "0", what="br list")
    return drop_parked(rows)


def _warn_stderr(note: str) -> None:
    """Default degradation channel: loud, unmissable, and impossible to forget.

    A caller silences this by passing its own `warn`, never by omission.
    """
    print(f"  \u26a0 PLATE INCOMPLETE - {note}", file=sys.stderr)


def _scoped_candidates(reader, agent):
    answer = reader(agent)
    return answer.at_least(), [] if answer.complete else [answer.note()]


def _scoped_readiness(reader, agent):
    from .answer import PartialAnswer
    try:
        return reader(agent).exact()
    except PartialAnswer:
        # Unknown readiness retains the previous ranking. A partial ready set
        # would incorrectly brand unseen owned work blocked.
        return None


def plate(tracker: BrTracker, agent: str,
          warn: "callable | None" = None) -> WorkItem | None:
    """The agent's ONE held item, surviving an unreadable extra store.

    WHY THIS DOES NOT RAISE, AND DOES NOT GO QUIET (aegis-r2isg seam).

    `rows()` refuses a partial union and that is correct FOR A QUERY: a shorter
    answer at exit 0 is a wrong answer, not a small one. But `plate()` is not a
    query, it is the FIRST STEP OF EVERY CREW SESSION - `st anchor`, the stop
    event, the governor and the dashboard all read it. Raising there converted
    one unreadable store into a fleet-wide outage of the propulsion loop:
    measured 2026-08-30, `st anchor` died with a traceback for EVERY agent while
    the primary store - the one holding essentially every plate - was healthy.

    So the answer is the third one: return the plate we can actually see, and
    say LOUDLY which store we could not read. `warn` defaults to a stderr print,
    so silence has to be asked for explicitly; a caller that forgets is loud, not
    quiet. That keeps the aegis-tisp property the raise was protecting - an
    agent holding an item in the unreadable store still never reads as a clean
    empty plate, because the warning names the store the answer is missing.
    """
    scoped = getattr(tracker, "plate_rows", None)
    seen, failures = _scoped_candidates(scoped, agent) if callable(scoped) else rows_partial(tracker)
    scoped_ready = getattr(tracker, "plate_ready_ids", None)
    read_ready = (lambda: _scoped_readiness(scoped_ready, agent)) if callable(scoped_ready) else (lambda: ready_ids_or_none(tracker))
    return _select_plate(tracker, agent, seen, failures, read_ready, warn)


def plate_reader(tracker: BrTracker, *, require_complete: bool = False, owners=None):
    """One lazy read snapshot for a roster; discard it after each render.

    A per-agent plate call rereads the entire store and readiness set. Keep the
    selection rules identical while bounding those reads independently of crew
    size. No cache survives this reader, so the next roster observes new work.
    Reporting callers can require completeness before inferring availability.
    """
    from functools import cache

    prepare = getattr(tracker, "prepare_roster", None)
    if owners is not None and callable(prepare):
        prepare(owners)

    scoped = getattr(tracker, "plate_rows", None)
    snapshot = cache(lambda agent: _scoped_candidates(scoped, agent)) if callable(scoped) else None
    # The ordinary br reader still shares ONE whole-board snapshot; a remote
    # Seeds reader instead shares only the requested owner's assignments.
    ordinary = cache(lambda: rows_partial(tracker))
    scoped_ready = getattr(tracker, "plate_ready_ids", None)
    # Strict readers cannot rank an open plate as known when readiness was shed.
    ready = cache(lambda agent: scoped_ready(agent).exact() if require_complete
                  else _scoped_readiness(scoped_ready, agent)) if callable(scoped_ready) else cache(lambda: ready_ids_or_none(tracker))

    def read(agent):
        seen, failures = snapshot(agent) if callable(scoped) else ordinary()
        if require_complete and failures:
            raise RuntimeError("; ".join(failures))
        read_ready = (lambda: ready(agent)) if callable(scoped_ready) else ready
        return _select_plate(tracker, agent, seen, failures, read_ready, None)

    return read


def resume_plate(tracker: BrTracker, agent: str, held: list) -> WorkItem | None:
    """The item a context cycle may put back on the hook.

    The plate answers "what does this agent hold", and in-hand work always wins.
    A cycle asks "what may run now": resuming an in-hand item whose gate is not
    due restarted work that was waiting for a person. Each in-hand item passed
    over is appended to `held` as one line, so it stays visible to the agent.

    Only the Seeds projection carries gates in its plate rows. Any other
    transport keeps the strict plate answer rather than paying a read per item.
    """
    if not callable(getattr(tracker, "plate_rows", None)):
        return plate_reader(tracker, require_complete=True)(agent)
    answer = tracker.plate_rows(agent, readiness=True)
    if not answer.complete:
        raise RuntimeError(answer.note())
    rows = answer.exact()

    def read_ready():
        if all("ready" in row for row in rows):
            return {row["id"] for row in rows if row["ready"]}
        return tracker.plate_ready_ids(agent).exact()

    return _select_plate(tracker, agent, rows, [], read_ready, None, held=held)


def _drop_held(mine, held):
    """(rows no future gate holds, {id: why its gate state is UNKNOWN})."""
    from . import seeds_gates
    from .plate_capacity import future_gate
    free, unknown = [], {}
    for row in mine:
        gate = None
        try:
            gate = future_gate(row)
        except ValueError as error:
            unknown[row.get("id")] = str(error)
        if gate is None:
            free.append(row)
        elif row.get("status") in _PLATE_RANK:
            held.append(f"{row['id']} stays open (held at selection): {seeds_gates.describe(gate)}")
    return free, unknown


def _select_plate(tracker, agent, seen, failures, read_ready, warn, *, held=None):
    annotate = getattr(tracker, 'directive_rows', None)
    if callable(annotate):
        seen = annotate(seen)
    else:
        from .directive_rank import annotate
        seen = annotate(seen, None)
    for note in failures:
        (warn or _warn_stderr)(note)
    mine = [
        row for row in seen
        if row.get("assignee") in (agent, agent.split("/")[-1])
        and row.get("status") != "closed"
        and not is_board_message(row.get("title", ""))
        and not is_ops_record(row) and not is_ask(row)   # aegis-8dda.1
        and not is_unworkable(row)   # the ROW: deferral is a FIELD on br (aegis-vyc3aa)
    ]
    unknown = {}
    if held is not None:
        mine, unknown = _drop_held(mine, held)
    if not mine:
        return None
    # Readiness is read from the SAME tracker the rows came from, and a failure
    # degrades to None (previous ordering) rather than to an empty set — the
    # could-not-look-is-not-empty rule this function's docstring is built on
    # applies to the readiness call exactly as it does to the rows.
    # In-hand ranks precede every open item and ignore readiness in plate_key.
    # A remote ready poll hydrates the open queue; it cannot change this choice.
    ready_ids = None if any(row.get("status") in _PLATE_RANK for row in mine) else read_ready()
    # Rank, due and creation were never passed here, so the Seeds backend (a
    # BrTracker) ignored work rank that beads/files already honoured (#314).
    # "Next by rank" (aegis-6vto.4) needs it; rows without these keys order
    # exactly as before apart from oldest-first replacing id among unranked ties.
    mine.sort(key=lambda row: plate_key(row.get("status"), _priority(row),
                                        row.get("id", ""), ready_ids, rank=row.get("rank"),
                                        due_at=row.get("due_at"),
                                        created_at=row.get("created_at"),
                                        lane=row.get("lane"), directive=bool(row.get("directive_links"))))
    row = mine[0]
    if row.get("id") in unknown:
        # Neither "held" nor "free" is proven. Only a loser may be ignored.
        reason = f"{row['id']} gate state UNKNOWN ({unknown[row['id']]})"
        # Both resume prompts cap the list at five. The reason dispatch
        # stopped must survive even when five other items are held.
        held.insert(0, f"{reason}; read its exact gates before resuming it")
        raise RuntimeError(reason)
    revision, tx = row.get("revision"), row.get("tx")
    item = WorkItem(id=row.get("id", ""), title=row.get("title", ""),
                    status=row.get("status", "open"),
                    assignee=row.get("assignee"), priority=_priority(row),
                    updated_at=row.get("updated_at"),
                    # The stop drain reads these to tell a no-repo standing item
                    # from work a job can do (job_first.no_job_reason).
                    labels=tuple(v for v in (row.get("labels") if isinstance(row.get("labels"), list) else ()) if isinstance(v, str)),
                    revision=revision if type(revision) is int and 1 <= revision < 2**64 else None,
                    tx=tx if type(tx) is int and 0 <= tx < 2**64 else None)
    # Same rule as beads.plate: a blocked plate must name its blocker. One extra
    # read, only in the case that would otherwise burn a whole turn.
    if is_blocked(row.get("status"), row.get("id", ""), ready_ids):
        # A resume has nothing to run when its best item is not ready. The
        # dispatcher refuses an open dependency but not an external blocker.
        if held is not None:
            return None
        item = name_the_blocker(tracker, item)
    return item


def items(tracker: BrTracker, *, include_closed: bool = False) -> list[WorkItem]:
    """Every item in the primary store, for durable inbox reads."""
    args = ["list", "--json", "--limit", "0"]
    if include_closed:
        args.append("--all")
    r = tracker._bd(*args)
    if r.returncode != 0:
        raise RuntimeError(f"br list failed: {r.stderr.strip()[:120]}")
    payload = json.loads(r.stdout) if r.stdout.strip() else {}
    source = payload.get("issues") if isinstance(payload, dict) else payload
    if include_closed and (not isinstance(source, list) or any(
            not isinstance(x, dict) or not x.get("id") or "title" not in x
            or "status" not in x for x in source)):
        raise RuntimeError("br receipt read returned an incomplete response")
    source = source or []
    return [WorkItem(id=x.get("id", ""), title=x.get("title", ""),
                     status=x.get("status", "open"), assignee=x.get("assignee"),
                     priority=_priority(x)) for x in source]

def blocked(tracker: BrTracker) -> list[dict]:
    """The blocked set — the population `ready` cannot see BY DEFINITION.

    A separate read on purpose (same reasoning as the bd original): `ready`
    excludes blocked items, so no filter over it can reach these.
    """
    r = tracker._bd("list", "--status", "blocked", "--json", "--limit", "0")
    if r.returncode != 0:
        raise RuntimeError(f"br list --status blocked failed: {r.stderr.strip()[:120]}")
    payload = json.loads(r.stdout) if r.stdout.strip() else {}
    return payload.get("issues", []) if isinstance(payload, dict) else payload


def deferred(tracker: BrTracker) -> list[dict]:
    """Every row a deferral sweep must judge — BOTH representations (aegis-boj8a2).

    The clbx2 cutover (aegis-vyc3aa) moved deferral from `status = 'deferred'` to
    a `defer_until` FIELD with status left `open`, and BOTH shapes are live:
    measured 2026-09-03, 115 rows still carry `status = deferred` and 2 `open`
    rows carry a defer_until. So this reads the deferred set AND the open set and
    hands both over; the caller keys off the field, never the status. Reading one
    shape would be blind to most of the board — the same migration-kills-READERS
    error the cutover already produced once (aegis-vyc3aa).
    """
    out: list[dict] = []
    for status in ("deferred", "open"):
        r = tracker._bd("list", "--status", status, "--json", "--limit", "0")
        if r.returncode != 0:
            raise RuntimeError(
                f"br list --status {status} failed: {r.stderr.strip()[:120]}")
        payload = json.loads(r.stdout) if r.stdout.strip() else {}
        out.extend(payload.get("issues", []) if isinstance(payload, dict)
                   else payload)
    return out


def show(tracker: BrTracker, bead_id: str) -> dict:
    """One full item including dependency rows.

    `list` carries only a dependency COUNT, which cannot tell an open blocker
    from a closed one — the detail read is what stops a count being used as a
    status classifier.
    """
    failures: list[str] = []
    found = _owning_store(tracker, bead_id, failures=failures)
    if found is None:
        # Preserve the failed observation instead of issuing the same read
        # again just to obtain its diagnostic. Each independent show still
        # reads afresh; this is not a cached absence or an availability verdict.
        detail = "; ".join(failures) or "no exact match in any store"
        raise RuntimeError(f"br show {bead_id} failed: {detail}")
    return found[1]


def _show_in(tracker: BrTracker, repo, bead_id: str, *, failures=None):
    run = tracker._bd if repo == tracker.repo else (lambda *a: tracker._bd_in(repo, *a))
    r = run("show", bead_id, "--json")
    if r.returncode != 0:
        if failures is not None:
            failures.append(r.stderr.strip()[:120] or f"show exited {r.returncode}")
        return None
    value = json.loads(r.stdout) if r.stdout.strip() else {}
    if isinstance(value, dict) and "issues" in value:
        value = value["issues"]
    value = value[0] if isinstance(value, list) and value else value
    return value if isinstance(value, dict) else None


def _owning_store(tracker: BrTracker, bead_id: str, *, failures=None):
    """(repo, row) of the store holding EXACTLY `bead_id`, primary first, or None.

    EXACT, not "first success": br can fuzzy-resolve a missing id to a DIFFERENT
    bead and exit 0 (aegis-m6t0oi). With more than one store, the primary would
    answer a question about an extra store's bead with someone else's row, and a
    claim routed by that answer would write to the wrong bead.
    """
    for repo in (tracker.repos or [tracker.repo]):
        row = _show_in(tracker, repo, bead_id, failures=failures)
        if row is not None and row.get("id") == bead_id:
            return repo, row
    return None


def claim(tracker: BrTracker, bead_id: str) -> None:
    """Mark an item in_progress — the dispatcher's WRITE.

    This one is a write, and post-cutover that matters more than the reads
    beside it: a claim that still went through retired `bd` would resolve UP
    into the town store (aegis-qx43o) rather than failing usefully, so the
    tracker would disagree with the board about who holds what.
    """
    # The claim lands in the store that HOLDS the id, exactly. The haul feed now
    # reads extra stores, so a fed extra-store bead claimed on the primary would
    # fail (or fuzzy-hit another bead) and be re-fed forever (sattler, #140).
    found = _owning_store(tracker, bead_id)
    if found is None:
        # NEVER fall back to the primary: br prefix-resolves a missing id to a
        # different bead with rc 0 (sattler measured `show aegis-krkdd` -> krkddi),
        # so a blind update could claim someone else's work.
        raise RuntimeError(f"br update {bead_id} refused: no store holds exactly {bead_id}")
    if is_deploy_operation(found[1]):
        raise OperationClaimRefused(f"claim {bead_id} refused: deployment operation requires its phase-CAS runner")
    repo = found[0]
    run = tracker._bd if repo == tracker.repo else (lambda *a: tracker._bd_in(repo, *a))
    r = run("update", bead_id, "--status", "in_progress")
    if r.returncode != 0:
        raise RuntimeError(f"br update {bead_id} failed: {r.stderr.strip()[:120]}")


def comments(tracker: BrTracker, bead_id: str) -> list[dict]:
    """Every comment on an item, oldest-first, each with `author` and `created_at`.

    The READ half of append_comment, and it exists for one question: has this
    agent already written a handoff on the bead it holds? (aegis-902vnu). That
    question cannot be answered from `show` — the detail read carries the item,
    not the comment timestamps a gate has to compare against a boundary.

    An EMPTY list and an unreadable store must never render the same, so this
    RAISES rather than returning [] on failure. A caller that swallows the
    exception is choosing to treat cannot-tell as absent; the two callers here
    both choose to WRITE in that case, which is the safe direction for a
    checkpoint (a duplicate costs a comment, a miss costs the reasoning).
    """
    r = tracker._bd_for(bead_id, "comments", bead_id, "--json")
    if r.returncode != 0:
        raise RuntimeError(
            f"br comments {bead_id} failed: {_failure_reason(r)[:160]}")
    value = json.loads(r.stdout) if r.stdout.strip() else []
    if isinstance(value, dict):
        value = value.get("comments", [])
    return [c for c in value if isinstance(c, dict)] if isinstance(value, list) else []


class NothingWritten(RuntimeError):
    """The tracker refused the write and says it wrote NOTHING (sd exit 4).

    sd's exit 4 is a lost compare-and-set: its guard did not match, so the
    server committed nothing. That is a definite outcome, not an unproven one,
    and it must not read like a write that may have landed (aegis-epi: a lost
    comment-index race printed only "RuntimeError" and tripped a rollback).
    """


SD_CONFLICT_EXIT = 4


def _comment_failure_reason(result) -> str:
    """Keep the terminal error after SDK warnings, with the actual exit code.

    Observe-only identity warnings precede the error on stderr. Keeping only
    its first 160 characters hid the error and made a warning look like a
    policy refusal. Redact the full text before bounding its tail.
    """
    reason = redact_cause(result.stderr.strip()) if result.stderr.strip() else _failure_reason(result)
    if len(reason) > 300:
        reason = "…" + reason[-299:]
    return f"exit {result.returncode}: {reason}"


def comment_receipt(stdout: str, bead_id: str) -> "int | None":
    """The new comment's position from sd's `comments add --json` receipt.

    Only an exact receipt for this item with a positive integer position and a
    positive committed transaction counts; anything else is None, and callers
    fall back to reading the comment list. The receipt alone never verifies a
    write: the caller still reads the comment it names (aegis-n0wc).
    """
    try:
        value = json.loads(stdout) if stdout and stdout.strip() else None
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get("result"), dict):
        value = value["result"]
    if not isinstance(value, dict) or value.get("issue_id") != bead_id:
        return None
    index, tx = value.get("id"), value.get("tx")
    if type(index) is not int or index < 1 or type(tx) is not int or tx < 1:
        return None
    return index


def append_comment(tracker: BrTracker, bead_id: str, body: str) -> "int | None":
    """Append a comment through br's file-safe comments subcommand.

    Returns the new comment's position when sd's receipt names one (see
    comment_receipt), else None.
    """
    path = None
    sd = getattr(tracker, "_tool", "br") == "sd"
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as f:
            f.write(body)
            path = f.name
        r = tracker._bd_for(bead_id, "comments", "add", bead_id, "--file", path,
                            *(("--json",) if sd else ()))
        if r.returncode != 0 and "No such file" in (r.stderr or ""):
            # THE RELAY CASE (aegis-oj2z7m): br is an ssh wrapper to another host,
            # where this host's temp path does not exist. stdin crosses ssh; a
            # path does not, and the body as argv would be re-split by the remote
            # shell. Retry once on the primary store with the body on stdin.
            r = tracker._bd_in(tracker.repo, "comments", "add", bead_id,
                               "--file", "/dev/stdin", stdin=body)
        if r.returncode == SD_CONFLICT_EXIT and getattr(tracker, "_tool", "br") == "sd":
            raise NothingWritten(
                f"sd comments add {bead_id} wrote nothing: {_comment_failure_reason(r)}")
        if r.returncode != 0:
            raise RuntimeError(
                f"br comments add {bead_id} failed: {_comment_failure_reason(r)}")
        return comment_receipt(r.stdout, bead_id) if sd else None
    finally:
        if path:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
