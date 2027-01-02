"""The short rule set of one job kind, read once by st and printed in the job prompt.

A job was never told its process rules: the ordinary prompt did not mention them
and the slim one forbids reading any. Letting each job ask cost one more read per
pane and returned the general rules of standing crew, most of which a job cannot
follow. So st reads the set of the job's kind when it starts the job.

Off unless the deployment names the identifiers in [ephemeral.process_rules]. A set
is printed whole or not at all: part of a set, or one general rule among it, would
look to the job like the complete list.

The prompt is gone or shortened after a clear or a compaction, so from then on the
session anchor prints the set again. It takes it from the job record, never from the
server, and only if the record still holds the whole set.

# arming: library; `st agent spawn` reads, the prompt builder and the anchor print.
"""
from __future__ import annotations

import re

from .job_profiles import SPAWN_KINDS
from .query_identity import declared_read_operation

COUNT = 12
MAX_CHARS = 200
#: The whole read, connection included. A start waits at most this long for it.
TIMEOUT_S = 2
#: Above the size of a general rule set, so that answer is judged by its rows.
LIMIT = 200

# The value travels inside a query parameter: no quote, backslash, bracket or space.
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"'{}|\\^`]{1,500}")

PRINTED, UNKNOWN = "printed", "unknown"


class Unproven(ValueError):
    """Why an answer is not the complete set. st's own words, never the server's."""


def configuration(table) -> dict:
    """[ephemeral.process_rules]: {job kind: identifier of its rule set}."""
    if not isinstance(table, dict):
        raise ValueError("must be a table")
    for kind, scope in table.items():
        if kind not in SPAWN_KINDS:
            raise ValueError(f"{kind}: unknown job kind; one of {', '.join(SPAWN_KINDS)}")
        if not isinstance(scope, str) or not _IDENTIFIER.fullmatch(scope):
            raise ValueError(f"{kind}: needs one absolute identifier")
    if len(set(table.values())) != len(table):
        raise ValueError("two job kinds name the same identifier")
    return dict(table)


@declared_read_operation("job-process-rules")
def _ask(root, query, scope):
    from .crew_rules import named_rows
    return named_rows(root, query, {"role": scope}, limit=LIMIT, timeout=TIMEOUT_S)


def proven(rows, scope: str) -> list[str]:
    """The sentences of exactly this set, or Unproven."""
    if any(not isinstance(row, dict) for row in rows):
        raise Unproven("malformed row")
    foreign = sum(row.get("scope") != scope for row in rows)
    if foreign:
        raise Unproven(f"{foreign} of {len(rows)} rows are not rules of this job kind")
    if len(rows) != COUNT:
        raise Unproven(f"{len(rows)} rows, expected {COUNT}")
    names = [row.get("rule") for row in rows]
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise Unproven("a rule has no name")
    sentences = _plain([row.get("summary") for row in rows])
    if len(set(names)) != COUNT:
        raise Unproven("a rule is there twice")
    return sentences


def _plain(sentences: list) -> list[str]:
    """Exactly COUNT different sentences, each one plain line, or Unproven."""
    if len(sentences) != COUNT:
        raise Unproven(f"{len(sentences)} sentences, expected {COUNT}")
    for sentence in sentences:
        # isprintable() also refuses line separators and invisible direction marks.
        if (not isinstance(sentence, str) or not sentence.strip() or len(sentence) > MAX_CHARS
                or not sentence.isprintable()):
            raise Unproven(f"a sentence is not one plain line of at most {MAX_CHARS} characters")
    if len({" ".join(s.casefold().split()) for s in sentences}) != COUNT:
        raise Unproven("a rule is there twice")
    return [sentence.strip() for sentence in sentences]


def _reason(error: Exception) -> str:
    from .quipu_read_budget import ReadBudgetRefused
    if isinstance(error, Unproven):
        return str(error)
    # Remote and transport text is left out: it may contain an address.
    if isinstance(error, TimeoutError):
        return f"no answer within {TIMEOUT_S} s"
    if isinstance(error, ReadBudgetRefused):
        return "the local read budget refused the read"
    if isinstance(error, OSError):
        return "the server refused the read or could not be reached"
    if isinstance(error, ValueError):
        return "the answer was incomplete or malformed"
    return f"the read failed ({type(error).__name__})"


def load(root, scopes: dict, rec: dict) -> dict | None:
    """What the job record keeps, after one read at most; None = nothing to say.

    Never raises: a job without its rules is better than no job.
    """
    from . import investigate_alert
    scope = scopes.get(rec["job"])
    # These two have a fixed prompt of their own, which the set is not part of.
    if not scope or rec.get("external_thread") or investigate_alert.alert_ticket(rec):
        return None
    try:
        from .deployment import deployment_default
        query = deployment_default(root, "SHANTY_RULES_QUERY")
        if not query:
            raise Unproven("SHANTY_RULES_QUERY names no stored query")
        return {"state": PRINTED, "kind": rec["job"], "scope": scope,
                "sentences": proven(_ask(root, query, scope), scope)}
    except Exception as error:  # noqa: BLE001 -- a failed read never stops a start
        return {"state": UNKNOWN, "scope": scope, "reason": _reason(error)}


def recorded(rec: dict) -> list[str]:
    """The set in this record, or [] unless it is whole and of this job's kind.

    Checked again at each use: the record is a file, and a cut or foreign list
    would look to the job like the complete one.
    """
    kept = rec.get("process_rules")
    if (not isinstance(kept, dict) or kept.get("state") != PRINTED or kept.get("kind") != rec.get("job")
            or not isinstance(kept.get("sentences"), list)):
        return []
    try:
        return _plain(kept["sentences"])
    except Unproven:
        return []


#: Above every printed list, in the prompt and in the anchor.
RANK = ("The limits, holds, permissions, read-only mode and packet of this job come first: "
        "no rule below lifts, widens or replaces any of them.")


def block(rec: dict) -> str:
    """The set as the job reads it, from the record alone; '' when switched off."""
    if not rec.get("process_rules"):
        return ""
    sentences = recorded(rec)
    if not sentences:
        return (f"\nPROCESS RULES for this kind of job ({rec['job']}): UNKNOWN. "
                "That is no reason to stop; everything else in this prompt holds.\n")
    return (f"\nPROCESS RULES for this kind of job ({rec['job']}). st read them when it started this job; "
            f"do not look up process rules yourself.\n{RANK}\n"
            + "".join(f"{n}. {sentence}\n" for n, sentence in enumerate(sentences, 1)))


def anchor_block(root, agent: str) -> str:
    """The set for this agent's anchor, from its job record; '' keeps the ordinary anchor."""
    from . import ephemeral as eph
    try:
        if not eph.is_ephemeral_name(agent):
            return ""
        # trusted: refuses a record of another job, and one that others could write.
        rec = eph.read(root, agent, trusted=True) or {}
        sentences = recorded(rec)
    except Exception:  # noqa: BLE001 -- an unreadable record keeps the ordinary anchor
        return ""
    if not sentences:
        return ""
    return "\n".join((
        f"  PROCESS RULES for this kind of job ({rec['job']})",
        "    st read them when it started this job; do not look up process rules yourself.",
        "    " + RANK, *(f"    {n}. {sentence}" for n, sentence in enumerate(sentences, 1))))


#: At the first start, where the job prompt with the whole set follows the anchor.
ANCHOR_LINE = "    Process rules: the set for this kind of job is in your job prompt; query no others."
