"""deferrals — evaluate resume conditions and retain judgement gates.

THE FAILURE (aegis-boj8a2). `deferred` is the one status invisible to EVERY feeder:
`br ready` excludes it by design, hauls take only ready items, stop_event/tend/
feed_check all read ready, and the stop policy flags free workers against
dispatchable beads. So a resume condition written as prose — "until franklin's
converge lands" — has no mechanism behind it except the author's memory.

Measured 2026-09-03: **115 deferred beads, 12 of them LAPSED**, three of those P1
and lapsed for 26 days. aegis-6noan was deferred "until franklin's converge lands";
it landed the SAME DAY and the bead sat nine days, found by a human checking
whether someone else's queue was dry. `aegis-o2w6v`, the campaign bead to burn down
the deferral queue, is itself deferred.

TWO REPRESENTATIONS, AND BOTH ARE LIVE. The clbx2 cutover (aegis-vyc3aa) moved
deferral from `status = 'deferred'` to a `defer_until` TIMESTAMP with status left
`open`. Measured on the live store the same day: 115 rows still carry
`status = deferred` (14 of them WITH a defer_until) and 2 `open` rows carry a
defer_until. A sweeper that reads only one of those shapes is blind to most of the
board, so everything here keys off the FIELD and ignores the status entirely.

Mechanical conditions are released by tend after a fresh read. Prose and
judgement gates still go to the administrator. Unreadable conditions are retried
on the next scheduled pass rather than becoming a human ruling.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path


# A resume condition a MACHINE can test, as opposed to prose. Kept deliberately
# small: `closed:<id>` covers the specimen that produced this bead and 30 of the
# 101 prose deferrals name another bead in their notes, so it is where the value
# is. `date:` is the degenerate case of defer_until and is accepted because
# authors write it. `sha-serving:` is in the bead's proposal and is NOT
# implemented — see `UNSUPPORTED`, which reports it as untested rather than
# silently treating it as absent.
_CONDITION = re.compile(
    r"resume[_ -]?when\s*[:=]\s*([a-z-]+)\s*:\s*(\S+)", re.IGNORECASE)

#: Condition kinds this module can actually decide.
SUPPORTED = ("closed", "date", "event", "release", "installed", "pr-merged", "ci-terminal", "ruling", "activation", "cold-launch", "recurring-quiet", "evidence-count")
#: Kinds the vocabulary defines and this module cannot yet test. Reported as
#: UNTESTABLE, never as unmet — "we did not look" and "we looked and it is not
#: met" must not render the same, which is the whole defect this bead is about.
UNSUPPORTED = ("sha-serving",)


def parse_stamp(value) -> datetime | None:
    """An ISO stamp as an aware UTC datetime, or None.

    NAIVE IS READ AS UTC rather than crashed on: br writes Z-suffixed UTC, but a
    hand-edited or pre-cutover row may be naive, and comparing naive to aware
    raises TypeError — which a caller sees as a crashed sweep, not a bad row.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def reading_list(rows, now, *, snapshot_ok=True):
    """Age is a reading prompt, never permission to release a deferral.

    Consume only tend's already admitted snapshot. Missing touch timestamps stay
    UNKNOWN rather than silently shrinking the old-work band (aegis-wqc).
    """
    report = {"schema": 1, "observed_at": now.isoformat(),
              "confidence": "CONFIRMED" if snapshot_ok else "UNKNOWN",
              "scope": "admitted tend deferred snapshot only", "threshold_days": 30,
              "untouched_30d": [], "age_unknown": []}
    if not snapshot_ok:
        report["error"] = "deferred snapshot unreadable"
        return report
    for row in rows:
        if row.get("status") in ("closed", "done"):
            continue
        if row.get("status") != "deferred" and not row.get("defer_until"):
            continue
        item = {key: row.get(key) for key in ("id", "title", "assignee", "priority")}
        stamp = parse_stamp(row.get("updated_at"))
        if stamp is None or stamp > now:
            item["reason"] = "updated_at missing, malformed or in the future"
            report["age_unknown"].append(item)
            continue
        age = (now - stamp).days
        if age >= 30:
            item.update(updated_at=stamp.isoformat(), age_days=age)
            report["untouched_30d"].append(item)
    report["untouched_30d"].sort(key=lambda item: (-item["age_days"], str(item["id"])))
    report["age_unknown"].sort(key=lambda item: str(item["id"]))
    if report["age_unknown"]:
        report["confidence"] = "UNKNOWN"
    return report


@dataclass(frozen=True)
class Condition:
    """A parsed resume condition. `kind` is lowercase; `arg` is verbatim."""
    kind: str
    arg: str

    def testable(self) -> bool:
        return self.kind in SUPPORTED

    def render(self) -> str:
        return f"{self.kind}:{self.arg}"


def parse_condition(text: str) -> Condition | None:
    """The FIRST `resume_when: <kind>:<arg>` in `text`, or None.

    First, not last: a bead's notes accumulate, and the earliest declaration is
    the one whose author was deferring. Prose with no such marker returns None and
    is reported as a lapsed date only — this module never guesses a condition out
    of a sentence, because a wrong guess here reports work as ready that is not.
    """
    if not text:
        return None
    m = _CONDITION.search(text)
    if not m:
        return None
    return Condition(m.group(1).lower(), m.group(2).rstrip(".,;)"))


def parse_conditions(text: str) -> list[Condition]:
    """EVERY `resume_when:` marker in `text`, in order, deduplicated.

    `parse_condition` answers "which one does this module honour"; this answers
    "how many did the author write". They are different questions and the gap
    between them is the defect (aegis-4xwfzw): notes ACCUMULATE across
    re-deferrals, so a bead can carry several markers while exactly one is
    honoured, silently.

    Order is preserved and duplicates are dropped, because the same condition
    written twice is one condition and must not read as an ambiguity.
    """
    if not text:
        return []
    seen: list[Condition] = []
    for kind, arg in _CONDITION.findall(text):
        cond = Condition(kind.lower(), arg.rstrip(".,;)"))
        if cond not in seen:
            seen.append(cond)
    return seen


# A `<kind>:<arg>` token of a KNOWN kind, with or without its own `resume_when:`
# prefix. `_CONDITION` requires the prefix on every match, so the specimen that
# produced aegis-4xwfzw parses as ONE condition:
#
#     resume_when: closed:aegis-A (and closed:aegis-B — BOTH required)
#
# The author named two blockers and a human reads two; the structured field can
# hold one and the regex can SEE one. Catching the second needs a pattern that
# does not demand the prefix, which is what this is for — detection only, never
# for deciding a condition.
_NAMED = re.compile(
    r"\b(" + "|".join(SUPPORTED + UNSUPPORTED) + r")\s*:\s*(\S+)", re.IGNORECASE)


def named_conditions(text: str) -> list[Condition]:
    """Every known-kind `<kind>:<arg>` token in `text`, deduplicated, in order.

    Used at WRITE time to refuse a reason that names more conditions than the
    field can carry. Deliberately not used at read time: a bead's notes are full
    of prose that mentions other beads, and a detector that guessed a condition
    out of a sentence would report work ready that is not — the rule
    `parse_condition` already keeps.
    """
    if not text:
        return []
    seen: list[Condition] = []
    for kind, arg in _NAMED.findall(text):
        cond = Condition(kind.lower(), arg.rstrip(".,;)"))
        if cond not in seen:
            seen.append(cond)
    return seen


# PROSE GATES (aegis-152). Detection for REPORTING only, never a condition: the
# rule above still holds that prose is not parsed into a releasable gate. These are
# the sentences an author writes when the real gate is another item closing but the
# field got a date ("Resume as soon as qbl closes; the date is a backstop").
_PROSE_GATE_SHAPE = (
    r"\b(?:resume|un-?defer|restart|continue|pick (?:it|this) up)\b[^\n.]{{0,80}}?"
    r"\b(?:when|once|after|as soon as)\s+{prefix}([a-z0-9]{{3,8}}(?:\.[0-9]+)*)\b"
    r"[^\n.]{{0,30}}?\b(?:closes|closed|is closed|lands|has landed|merges|completes)\b")
PROSE_GATE_LIMIT = 2


@lru_cache(maxsize=8)
def _prose_gate(prefix: str) -> re.Pattern:
    optional = f"(?:{re.escape(prefix)})?" if prefix else ""
    return re.compile(_PROSE_GATE_SHAPE.format(prefix=optional), re.IGNORECASE)


def configured_item_prefix(root) -> str:
    """The deployment's item id prefix, `publication.item_prefix`; "" without one.

    The prefix used to be built in, so every install read prose gates as one
    deployment's ids. A malformed or unreadable config ALSO returns "", and
    that is deliberate: prose gates are report-only, so the cost of no prefix
    is a bare token looked up as itself (usually reporting nothing), while
    raising would take the whole deferral alert down with it. It is not
    silent: one line on stderr names the failure, because a config that
    stopped parsing otherwise reads exactly like one that never set a prefix.
    """
    if root is None:
        return ""
    from . import config
    try:
        return config.load(root).publication_item_prefix
    except (config.ConfigError, OSError) as exc:
        import sys
        print(f"prose gates: config unreadable ({type(exc).__name__}); "
              "publication.item_prefix treated as unset", file=sys.stderr)
        return ""


def prose_gate_targets(notes: str, prefix: str = "") -> list[str]:
    """Item ids that the notes' PROSE names as the resume gate, at most two.

    Bare short ids ("qbl") are returned with `prefix`; whether one names a real
    item is the caller's lookup to decide, and an unknown answer reports nothing.
    """
    out: list[str] = []
    prefix = prefix.lower()
    for token in _prose_gate(prefix).findall(notes or ""):
        target = prefix + token.lower()
        if target not in out:
            out.append(target)
    return out[:PROSE_GATE_LIMIT]


# The one label that makes "no resume condition" a DECISION rather than a strand.
# Deliberately a single exact label, not a prefix match: `blocked:human` and
# `blocked:external` mean "waiting on someone", which is precisely the state that
# gets forgotten and therefore precisely what must still be reported.
PARKED_LABEL = "parked:by-design"

# `backend_adapter.deferred()` returns deferred AND OPEN rows on purpose, because
# `defer_until` lives under both statuses since the cutover (aegis-boj8a2). That is
# right for the lapsed-date leg and WRONG for the condition-less leg: an OPEN bead
# with no defer_until is not parked at all, it is in the ready pool where feeders
# serve it. Flagging those said "nothing will ever surface this" about 42 beads
# that every feeder was already serving — 100% of the open rows.
_DEFERRED_STATUS = "deferred"

# An `inbox:` pointer has its OWN resurface path: it is redelivered in the startup
# inbox on the recipient's next launch. Its recipient being down is why it is still
# sitting there, not evidence that nothing can reach it. Excluded by REASON rather
# than as a subset of the status rule above, because the two are independent — the
# day a deferred pointer exists, it is still not blind.
_INBOX_PREFIX = "inbox:"

# Just the LABEL, with no opinion about what follows it. Used only to tell
# "no marker was written" apart from "a marker was written and is wrong".
_MARKER_PRESENT = re.compile(r"resume_when\s*:", re.I)


@dataclass
class Finding:
    """One deferral worth the admin's attention, and WHY.

    `lapsed` and `met` are separate because they are different claims and have
    different remedies: a lapsed date means the author's own deadline passed, a
    met condition means the thing they were waiting for happened. A bead can be
    both, and collapsing them would lose which one to say.
    """
    bead: str
    title: str = ""
    assignee: str = ""
    priority: int | None = None
    lapsed_at: datetime | None = None
    lapsed_days: int = 0
    condition: Condition | None = None
    met: bool = False
    untestable: str = ""
    # NO defer_until AND no `resume_when:` marker. Such a bead is invisible to
    # BOTH paths at once — feeders skip status=deferred, and the two guards in
    # evaluate() used to drop it here — so it is not "waiting", it is off every
    # automated path there is. 101 of 112 deferrals were in this state when the
    # check was added (aegis-hm8994).
    conditionless: bool = False
    read_error: bool = False
    # A gate stated only in PROSE ("resume when aegis-qbl closes") whose named
    # item IS closed, while the stored condition is a date that has not lapsed
    # (aegis-152; specimen aegis-tnr, parked 9h after qbl closed). Report-only:
    # it never sets `met`, so can_release() can never act on it.
    prose_gate: str = ""
    # UNKNOWN due to bounded observation capacity, not a failed attempted read.
    read_deferred: bool = False

    def key(self) -> str:
        """The transition key: bead + the STATE being reported.

        Includes the condition and both verdicts, so a bead whose condition later
        becomes met re-reports (the state changed) while an unchanged lapsed
        deferral stays silent however many passes run over it.
        """
        cond = self.condition.render() if self.condition else ""
        raw = (f"{self.bead}|{cond}|{int(bool(self.lapsed_at))}|{int(self.met)}"
               f"|{self.untestable}|{int(self.conditionless)}"
               f"|{self.priority}|{int(self.read_error)}")
        if self.prose_gate:
            # Only when set: every pre-existing finding keeps its key, so installing
            # this does not re-alert the whole backlog once (aegis-152 review C1).
            raw += f"|prose:{self.prose_gate}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def render(self) -> str:
        bits = []
        if self.lapsed_at:
            # Keep the actual instant visible: a date-only message made
            # correctly retained same-day rechecks look like truncation.
            stamp = self.lapsed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            bits.append(f"LAPSED {self.lapsed_days}d ago "
                        f"({stamp})")
        if self.met:
            bits.append(f"CONDITION MET [{self.condition.render()}]")
        elif self.untestable:
            bits.append(f"condition UNTESTABLE [{self.untestable}] — "
                        f"not evaluated, NOT unmet")
        if self.prose_gate:
            bits.append(f"PROSE GATE MET [{self.prose_gate} is closed] — the notes "
                        f"say resume when it closes, but the stored condition "
                        f"is still waiting; un-defer, or correct the marker")
        if self.conditionless:
            bits.append("NO RESUME CONDITION — invisible to feeders AND to this "
                        "sweeper; needs a resume_when:/defer_until or a close")
        who = self.assignee or "unassigned"
        pri = "" if self.priority is None else f"P{self.priority} "
        return (f"{self.bead} {pri}({who}): {'; '.join(bits)}"
                f"{' — ' + self.title if self.title else ''}")


def evaluate(rows, now: datetime, is_closed=None, ruling_reader=None, forge_reader=None, *, root=None,
             item_prefix: str | None = None) -> list:
    """Findings for `rows`, newest-lapse last. Reads only; mutates nothing.

    `is_closed(bead_id) -> bool | None` decides a `closed:` condition. **None
    means CANNOT TELL and is reported as untestable, never as met** — the same
    rule the cycle guard keeps for an unreadable tree. Reporting a condition met
    on a lookup that failed would send an admin to un-defer work whose blocker may
    still be open, which is worse than staying quiet.
    """
    out: list[Finding] = []
    # Closure can retain historical defer fields. Remove terminal rows before
    # planning gate reads as well as before emitting any pacing findings.
    rows = [row for row in rows if not isinstance(row, dict)
            or row.get("status") not in ("closed", "done")]
    # A fixed prefix would consume every pass's bounded forge reads forever.
    # Rotate *facts*, not owners, once per natural five-minute slot; duplicate
    # waiters remain adjacent and share one observation. Non-forge gates retain
    # their order and semantics. A fresh singleton recheck is unchanged.
    def forge_key(row):
        condition = parse_condition(str(row.get('notes') or '')) if isinstance(row, dict) else None
        return ((condition.kind, condition.arg) if condition is not None
                and condition.kind in ('pr-merged', 'ci-terminal') else None)
    targets = sorted({key for row in rows if (key := forge_key(row)) is not None})
    if targets:
        offset = (int(now.timestamp()) // 300) % len(targets)
        turns = targets[offset:] + targets[:offset]
        rank = {key: index for index, key in enumerate(turns)}
        rows.sort(key=lambda row: rank.get(forge_key(row), len(rank)))
    # Typed gates share a separate bounded reader. Rotate waiting-item
    # identities without moving other gate kinds. Two waiters for one target
    # can have different deferral boundaries and cannot share an observation.
    def typed_key(row):
        condition = parse_condition(str(row.get('notes') or '')) if isinstance(row, dict) else None
        return ((condition.kind, condition.arg, str(row.get('id') or ''))
                if condition is not None and condition.kind in ('ruling', 'activation') else None)
    typed_targets = sorted({key for row in rows if (key := typed_key(row)) is not None})
    if typed_targets:
        offset = (int(now.timestamp()) // 300) % len(typed_targets)
        turns = typed_targets[offset:] + typed_targets[:offset]
        rank = {key: index for index, key in enumerate(turns)}
        slots = [index for index, row in enumerate(rows) if typed_key(row) is not None]
        ordered = sorted((rows[index] for index in slots), key=lambda row: rank[typed_key(row)])
        for index, row in zip(slots, ordered):
            rows[index] = row
    event_answers = {}  # bounded reads, only within this candidate pass
    producer_snapshots = {}  # shared recurring state is read once, never across passes
    for row in rows:
        if not isinstance(row, dict):
            continue
        bead = str(row.get("id") or "").strip()
        if not bead:
            continue
        raw_when = row.get("defer_until")
        when = parse_stamp(raw_when)
        # A stamp that was WRITTEN but cannot be parsed is not the same as no
        # stamp at all. Both are invisible — nothing will ever make either lapse
        # — but the remedies differ and so must the wording: one needs a
        # condition, the other needs its existing one CORRECTED. Reporting
        # `defer_until: "soon"` as "no resume condition" would send the reader
        # looking for a field that is already there (aegis-hm8994).
        malformed = raw_when is not None and when is None
        lapsed = when is not None and when <= now
        notes_text = str(row.get("notes") or "")
        cond = parse_condition(notes_text)
        # SEVERAL MARKERS, ONE HONOURED. Notes accumulate across re-deferrals, so
        # a bead can carry more than one `resume_when:` while `parse_condition`
        # honours the first. Two live specimens when this was added (aegis-4xwfzw):
        # aegis-jito (a lapsed `date:` before a `closed:`) and aegis-0sp38d, whose
        # first marker is `human:2026-09-23` — a kind this module cannot test — in
        # front of a perfectly testable `closed:aegis-u6mdxf`. So the sweeper
        # reports that bead UNTESTABLE while a condition it could decide sits in
        # the same notes.
        #
        # Reported, NOT silently resolved. Preferring the testable one would be
        # this module guessing which blocker the author meant, and the wrong guess
        # reports work ready that is not — the rule parse_condition already keeps.
        # The remedy is a human deleting the marker that no longer applies.
        extra = parse_conditions(notes_text)
        # A `resume_when:` that was WRITTEN but does not parse into <kind>:<arg>.
        # Measured on the live store: aegis-902vnu carries `resume_when: st`,
        # which has no colon and so yields no condition at all. Reporting that as
        # "NO RESUME CONDITION" sends its author to ADD one when the fix is to
        # CORRECT the one already there — the same wrong-remedy trap as a
        # malformed defer_until, one level down (aegis-hm8994).
        botched = cond is None and _MARKER_PRESENT.search(notes_text) is not None

        met, untestable = False, ""
        read_error = False
        read_deferred = False
        if cond is not None:
            if cond.kind == "date":
                stamp = parse_stamp(cond.arg)
                met = stamp is not None and stamp <= now
                if stamp is None:
                    untestable = f"{cond.render()} (unparseable date)"
            elif cond.kind == "closed":
                # A RAISING LOOKUP IS CANNOT-TELL, NOT A CRASHED SWEEP. The
                # guard lives here rather than in each caller because the whole
                # point of this leg is that one unreadable bead must not cost the
                # other 114 — and a caller that forgot would fail in the loudest
                # possible way, taking the tend pass with it.
                verdict = None
                if is_closed is not None:
                    try:
                        verdict = is_closed(cond.arg)
                    except Exception:
                        verdict = None
                if verdict is None:
                    untestable = f"{cond.render()} (could not read {cond.arg})"
                    read_error = True
                else:
                    met = bool(verdict)
            elif cond.kind in ('recurring-quiet', 'evidence-count'):
                from .resume_producers import evaluate as producer_evaluate
                key = (cond.kind, cond.arg, bead)
                if key not in event_answers:
                    event_answers[key] = producer_evaluate(
                        cond.kind, cond.arg, row, now, snapshots=producer_snapshots)
                verdict = event_answers[key]
                met = verdict.state == 'MET'
                if verdict.state == 'UNKNOWN':
                    untestable = f'{cond.render()} (UNKNOWN: {verdict.reason})'
                    read_error = True
            elif cond.kind == "event":
                from .resume_events import evaluate as event_evaluate
                key = (cond.arg, bead)
                if key not in event_answers:
                    event_answers[key] = event_evaluate(cond.arg, bead, now)
                verdict = event_answers[key]
                met = verdict.state == "MET"
                if verdict.state == "UNKNOWN":
                    untestable = f"{cond.render()} (UNKNOWN: {verdict.reason})"
            elif cond.kind in ('ruling', 'activation'):
                key = (cond.kind, cond.arg, bead)
                if key not in event_answers:
                    try:
                        event_answers[key] = (ruling_reader(cond, row) if ruling_reader else
                            (None, 'typed ruling reader is unavailable'))
                    except Exception:
                        event_answers[key] = (None, 'typed ruling read failed')
                answer, why = event_answers[key]
                if answer is None:
                    untestable = f"{cond.render()} (UNKNOWN: {why})"
                    read_error = True
                    from .resume_rulings import BUDGET_DEFERRED
                    read_deferred = why == BUDGET_DEFERRED
                elif type(answer) is not bool:
                    untestable = f"{cond.render()} (UNKNOWN: invalid ruling verdict)"
                    read_error = True
                else:
                    met = answer
            elif cond.kind in ("release", "installed", "pr-merged", "ci-terminal"):
                from .resume_kinds import evaluate as kind_evaluate
                key = (cond.kind, cond.arg)
                if key not in event_answers:
                    if cond.kind in ('pr-merged', 'ci-terminal'):
                        from .resume_forge_events import Reader, evaluate as forge_evaluate
                        if forge_reader is None:
                            forge_reader = Reader()
                        event_answers[key] = forge_evaluate(cond.kind, cond.arg, read=forge_reader)
                    else:
                        event_answers[key] = kind_evaluate(cond.kind, cond.arg)
                answer, why = event_answers[key]
                if answer is None:
                    untestable = f"{cond.render()} (UNKNOWN: {why})"
                    read_error = True
                    if cond.kind in ('pr-merged', 'ci-terminal'):
                        from .resume_forge_events import BUDGET_DEFERRED
                        read_deferred = why == BUDGET_DEFERRED
                else:
                    met = answer
            elif cond.kind == "cold-launch":
                from .resume_launch import evaluate as launch_evaluate
                # Bare bindings have a per-item write boundary, not a shared
                # agent-only answer. Never reuse an older waiter's result.
                key = (cond.kind, cond.arg, str(row.get("notes") or ""))
                if key not in event_answers:
                    event_answers[key] = launch_evaluate(cond.arg, root, now, row=row)
                answer, why = event_answers[key]
                if answer is None:
                    untestable = f"{cond.render()} (UNKNOWN: {why})"
                    read_error = True
                else:
                    met = answer
            else:
                untestable = cond.render()

        # SEVERAL CONDITIONS MEANS CANNOT TELL, NEVER MET. Only the first was
        # evaluated above, so this module has no verdict on the rest and must not
        # imply one — the same rule it already keeps for a `closed:` lookup that
        # returns None. Reporting `met` off the first marker while a second
        # blocker stands is precisely the resume-too-early failure aegis-4xwfzw
        # is about, and it is the expensive direction.
        #
        # NOT gated on `defer_until` being absent, which is how the first cut of
        # this check missed its worst specimen: aegis-0sp38d carries a
        # defer_until of 2026-09-17 AND three distinct conditions including two
        # open blockers, so the date lapses first and the bead resurfaces while
        # both stand. The ambiguity is a property of the notes, not of the date.
        if len(extra) > 1:
            met = False
            untestable = (
                f"{len(extra)} resume conditions present ("
                + ", ".join(c.render() for c in extra)
                + f") — only the FIRST, {extra[0].render()}, is honoured, so "
                  "whether this is resumable CANNOT BE TOLD from the field. "
                  "Delete the marker that no longer applies; if they must ALL "
                  "hold, record them as dependency edges, which this field "
                  "cannot express")

        if botched and when is None:
            out.append(Finding(
                bead=bead, title=str(row.get("title") or "")[:70],
                assignee=str(row.get("assignee") or ""),
                priority=row.get("priority"),
                untestable="a `resume_when:` marker is present but does not parse "
                           "as <kind>:<arg> — correct the marker, do not add one"))
            continue
        if malformed and cond is None:
            out.append(Finding(
                bead=bead, title=str(row.get("title") or "")[:70],
                assignee=str(row.get("assignee") or ""),
                priority=row.get("priority"),
                untestable=f"defer_until {raw_when!r} is unparseable — "
                           f"nothing will ever make it lapse"))
            continue
        conditionless = not lapsed and cond is None and when is None
        if conditionless and str(row.get("status") or "") != _DEFERRED_STATUS:
            continue        # OPEN: visible to every feeder, so never a strand
        if conditionless and str(row.get("title") or "").startswith(_INBOX_PREFIX):
            continue        # redelivered by the startup inbox on next launch
        if (conditionless
                and PARKED_LABEL in {str(x) for x in (row.get("labels") or ())}):
            # DELIBERATELY parked, and the label says so. Reporting these as
            # missing a condition would be crying wolf on the 12 beads whose
            # owners made an explicit decision — and a blind-set block that is
            # never empty is one the admin stops reading, which is the whole
            # failure this sweeper exists to avoid. Measured on the live store:
            # 12 of 100 blind deferrals carry it (aegis-hm8994).
            continue
        if conditionless:
            # NOT "nothing to say at all" — that was the bug (aegis-hm8994).
            # No date and no condition means nothing will EVER make this lapse or
            # be met, so the two `continue`s below could never fire for it and it
            # was dropped on every pass forever. Report it as its own kind.
            out.append(Finding(
                bead=bead, title=str(row.get("title") or "")[:70],
                assignee=str(row.get("assignee") or ""),
                priority=row.get("priority"), conditionless=True))
            continue
        prose = ""
        if (not lapsed and not met and not untestable and is_closed is not None
                and (cond is None or cond.kind == "date") and len(extra) <= 1):
            if item_prefix is None:
                item_prefix = configured_item_prefix(root)
            for target in prose_gate_targets(notes_text, item_prefix):
                try:
                    verdict = is_closed(target)
                except Exception:
                    verdict = None
                if verdict is True:      # None (unknown / no such item) says nothing
                    prose = target
                    break
        if prose:
            out.append(Finding(
                bead=bead, title=str(row.get("title") or "")[:70],
                assignee=str(row.get("assignee") or ""),
                priority=row.get("priority"), condition=cond, prose_gate=prose))
            continue
        if not lapsed and not met and not untestable:
            continue        # deferred, on time, condition genuinely unmet — quiet
        if not lapsed and cond is None:
            continue        # a future defer_until with no marker: on time, quiet
        out.append(Finding(
            bead=bead, title=str(row.get("title") or "")[:70],
            assignee=str(row.get("assignee") or ""),
            priority=row.get("priority"),
            lapsed_at=when if lapsed else None,
            lapsed_days=(now - when).days if lapsed else 0,
            condition=cond, met=met, untestable=untestable, read_error=read_error,
            read_deferred=read_deferred))
    out.sort(key=lambda f: (-(f.lapsed_days), f.bead))
    return out


def _mechanical_notes(notes: str, condition: Condition) -> bool:
    """A marker alone, or the exact informational metadata the closed writer adds.

    Free prose, historical notes, unknown fields and additional markers retain
    judgement. Dependency metadata is closed-only and matches the writer's
    order and complete scope-flag values. The final provenance envelope is
    informational for every condition, never arbitrary key/value lines.
    """
    from .deferral_notes import parse_provenance
    lines = notes.strip().splitlines()
    # The writer's last provenance envelope is information, not another gate.
    # Only that exact validated envelope is ignored. Malformed/extra metadata,
    # earlier prose and duplicate envelopes still require judgement.
    if lines and parse_provenance(lines[-1]) is not None:
        lines.pop()
    text = "\n".join(lines).strip()
    if _CONDITION.fullmatch(text) is not None:
        return True
    lines = text.splitlines()
    if (condition.kind != "closed" or len(lines) not in (2, 3)
            or _CONDITION.fullmatch(lines[0]) is None
            or parse_condition(lines[0]) != condition):
        return False
    prefix = "dependency_reason: "
    if not lines[1].startswith(prefix):
        return False
    reason = lines[1][len(prefix):]
    if not reason or reason != reason.strip():
        return False
    return len(lines) == 2 or lines[2] in (
        "gate_scope_flag: cross-repo/epic; Sattler notification pending natural tend",
        "gate_scope_flag: UNKNOWN repo/epic; Sattler verification pending natural tend",
    )


def can_release(row: dict, finding: Finding, now: datetime) -> bool:
    """Only an unambiguous mechanical condition may change tracker state.

    A parsed prefix is enough to REPORT, not enough to mutate: trailing prose,
    multiple markers, future timestamps and human gates must keep their hold.
    """
    from .unblocked_events import HOLDING_LABEL, BEAD_BLOCK_LABEL, TOPIC_LABELS
    if row.get("status") not in ("open", "deferred"):
        return False
    if row.get("status") == "open" and not row.get("defer_until"):
        return False
    labels = row.get("labels") or []
    mechanical_labels = {BEAD_BLOCK_LABEL}
    # A definite closed/released/installed fact can satisfy its external hold.
    # A review date is not that fact; human/access labels remain independent.
    if (finding.met is True and finding.condition is not None
            and finding.condition.kind in ("closed", "release", "installed", "pr-merged", "ci-terminal", "ruling", "activation", "cold-launch", "recurring-quiet", "evidence-count")):
        mechanical_labels.add("blocked:external")
    if any(HOLDING_LABEL.match(l) and l not in mechanical_labels and l not in TOPIC_LABELS
           for l in labels):
        return False
    if any(d.get("dependency_type") == "blocks" and d.get("status") != "closed"
           for d in (row.get("dependencies") or [])):
        return False
    if finding.untestable or finding.read_error:
        return False
    raw = row.get("defer_until")
    if raw is not None:
        stamp = parse_stamp(raw)
        cold_ready = (finding.met is True and finding.condition is not None
                      and finding.condition.kind in ("cold-launch", "recurring-quiet", "evidence-count"))
        if stamp is None or (stamp > now and not cold_ready):
            return False
    notes = str(row.get("notes") or "")
    markers = list(_CONDITION.finditer(notes))
    if finding.condition is not None:
        if (len(markers) != 1 or len(_MARKER_PRESENT.findall(notes)) != 1
                or not finding.met):
            return False
        # The closed writer appends required dependency metadata even to a
        # marker-only reason. Recognize that exact envelope without discarding
        # prose that may carry an additional approval gate.
        return _mechanical_notes(notes, finding.condition)
    return bool(finding.lapsed_at and not notes.strip())


class Reported:
    """What has already been said, so a steady state is said ONCE.

    wu's constraint on this bead, and it is the difference between a mechanism and
    noise: 115 lapsed deferrals printed every tend cycle is a channel the admin
    mutes within a day — the exact failure grant fixed in dfllto (advisories
    repeating on an unchanged cause) and that gh-ci-watch solves with a three-state
    log. So: report a deferral once when its state first changes, stay silent while
    it is unchanged, re-report when it changes again.

    Keyed by bead id -> state key, NOT a growing log: the newest state is the only
    one worth holding, and a file that only grows is its own outage eventually.
    """

    def __init__(self, root):
        self.path = Path(root) / "notify" / "deferral-sweep.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            # NEVER raises. A malformed ledger degrades to "nothing reported yet"
            # — which re-reports once and is self-healing — rather than wedging
            # the sweep for the whole fleet. Same conservative direction as
            # cycle.Requests._load.
            return {}

    def unreported(self, findings) -> list:
        """The findings whose state has CHANGED since the last sweep."""
        seen = self._load()
        return [f for f in findings if seen.get(f.bead) != f.key()]

    def record(self, findings, preserve=()) -> None:
        """Mark the CURRENT state of every finding as said.

        Beads absent from `findings` are DROPPED: a deferral that stopped being
        lapsed (re-deferred to a new date, or closed) should re-report if it
        lapses again, and keeping its old key would silence exactly that.
        """
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        previous = self._load()
        current = {f.bead: f.key() for f in findings}
        current.update({b: previous[b] for b in preserve if b in previous})
        write_json_atomic(self.path, current)


class RetryBudget:
    """Three consecutive scheduled failures become one persistent finding.

    Healthy sweeps reset the count. Counts are capped, and the reported finding
    has stable wording so another failed pass does not wake the admin again.
    """
    limit = 3

    def __init__(self, root):
        self.path = Path(root) / "notify" / "deferral-retries.json"
        try:
            self.previous = json.loads(self.path.read_text())
            if not isinstance(self.previous, dict):
                self.previous = {}
        except (OSError, ValueError):
            self.previous = {}
        self.current = {}

    def failed(self, bead):
        old = self.previous.get(bead, 0)
        old = old if isinstance(old, int) and old >= 0 else 0
        count = min(old + 1, self.limit)
        self.current[bead] = count
        return count >= self.limit

    def save(self):
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, self.current)


def report(findings, cap: int = 12, blind_cap: int = 6) -> list:
    """Lines for the admin, most-lapsed first, capped.

    The cap is a display bound, and the tail is COUNTED rather than dropped
    silently — "and 40 more" is information; a quietly truncated list is the
    aegis-bro88 defect (an instrument reporting its own blindness as a clean
    answer).

    CONDITION-LESS deferrals are reported in their OWN block, not merged into the
    list above, and that separation is load-bearing (aegis-hm8994). There were 101
    of them against 11 actionable findings when this was written; interleaving them
    would have buried every lapsed date and met condition under a wall of beads
    that are merely parked — which is precisely the aegis-1gy64 mechanism this
    sweeper's own design notes refuse, reproduced inside the fix for it. They are
    a BACKLOG (drive it down once), not a queue of rulings (act on each), so they
    are summarised by count and shown worst-priority-first.
    """
    actionable = [f for f in findings if not f.conditionless]
    blind = [f for f in findings if f.conditionless]
    lines = []
    if actionable:
        lines.append(f"{len(actionable)} deferral(s) need a ruling "
                     f"(judgement required):")
        lines += [f"    {f.render()}" for f in actionable[:cap]]
        if len(actionable) > cap:
            lines.append(f"    ... and {len(actionable) - cap} more — "
                         f"`br list --status deferred --limit 0`")
    if blind:
        worst = sorted(blind, key=lambda f: (f.priority if f.priority is not None
                                             else 99, f.bead))
        lines.append(f"{len(blind)} deferral(s) have NO RESUME CONDITION — no "
                     f"defer_until and no `resume_when:`. Nothing will ever "
                     f"surface these; they need a condition or a close:")
        lines += [f"    {f.render()}" for f in worst[:blind_cap]]
        if len(blind) > blind_cap:
            lines.append(f"    ... and {len(blind) - blind_cap} more — "
                         f"`br list --status deferred --limit 0`")
    return lines
