"""Which of a job's tool calls the harness refused, for the job's report.

A job stops when a call is denied, and its report used to say only "denied".
Nobody could tell a deny rule from a person, a hook or a classifier without
opening the job's transcript, which also holds every command the job ran. This
reads the harness's own decision metadata once, when the result is recorded, and
keeps three facts per denial: kind, source and rule.

It never keeps the command, the tool input, the message the model saw, or any
other free text. Kind and source must look like the harness's fixed labels.

Claude Code writes the metadata on the line of the tool result (seen in 2.1.358;
the transcript format is not a published interface):
- ``toolDenialKind``, for example ``permission-rule``;
- ``permissionDecision``: ``decision``, ``source``, ``reasonType``, ``ruleSource``.

The rule is always "unknown". The published documentation names no field that says
which rule refused a call, and st does not fill the gap. An earlier version took
any value equal to one of st's deny rules for the rule, so a bare tool name such
as "Write" passed as one: equal text does not show that the harness meant a rule.
Comparing the command with the rules would be a guess at the harness's matcher.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

UNKNOWN = "unknown"
MAX_GROUPS = 10
#: The harness's labels are short words: permission-rule, localSettings,
#: user_reject. Digits, spaces and punctuation are what commands and tokens have.
_LABEL = re.compile(r"[A-Za-z][A-Za-z_-]{0,31}")
#: The decision words the monitoring reference documents. Any other word may be a
#: denial under a new name, so it is a gap in the coverage and never "allowed".
ALLOWED, REJECTED = "accept", "reject"
UNREADABLE = "part of the job transcript is unreadable"
UNRECOGNISED = "the transcript holds permission decisions that st does not recognise"
UNDECIDED = "the transcript holds tool results without a permission decision"


def _label(*values) -> str:
    """The first value that looks like one of the harness's labels."""
    for value in values:
        if isinstance(value, str) and _LABEL.fullmatch(value):
            return value
    return UNKNOWN


def _result_keys(record: dict, place) -> list:
    """One key per tool result on the line. The call's id, where there is one, is
    the same on the copies that a resumed session or a request record holds."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block["tool_use_id"] if isinstance(block.get("tool_use_id"), str)
            else (*place, index)
            for index, block in enumerate(content if isinstance(content, list) else ())
            if isinstance(block, dict) and block.get("type") == "tool_result"]


def _read(paths) -> dict:
    denied, results, decided, decisions, gaps = {}, set(), set(), 0, set()
    for path in paths:
        try:
            lines = Path(path).open(encoding="utf-8", errors="replace")
        except OSError:
            gaps.add(UNREADABLE)    # the other sessions' denials still count
            continue
        with lines:
            for number, line in enumerate(lines):
                if not line.strip():
                    continue
                # Every line is parsed. Looking for telling words first skipped a
                # refusal that was cut before them, and the report read as clean.
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    record = None
                if not isinstance(record, dict):
                    gaps.add(UNREADABLE)
                    continue
                keys = _result_keys(record, (str(path), number))
                results.update(keys)
                # Only the line's own fields count. The same words inside a
                # command or its output are the job's text, not a decision.
                if "permissionDecision" not in record and "toolDenialKind" not in record:
                    continue
                decisions += 1
                # A decision is about one call, so it covers one result.
                decided.update(keys[:1])
                decision = record.get("permissionDecision")
                decision = decision if isinstance(decision, dict) else {}
                word = decision.get("decision")
                if word != REJECTED and not record.get("toolDenialKind"):
                    if word != ALLOWED:
                        gaps.add(UNRECOGNISED)
                    continue
                uuid = record.get("uuid")
                key = keys[0] if keys and isinstance(keys[0], str) else (
                    uuid if isinstance(uuid, str) else (str(path), number))
                denied[key] = (
                    _label(record.get("toolDenialKind"), decision.get("reasonType")),
                    _label(decision.get("ruleSource"), decision.get("source")))
    if decisions and results - decided:
        gaps.add(UNDECIDED)     # a refusal may be among them
    reason = "; ".join(sorted(gaps))
    if not denied and gaps:
        return {"state": UNKNOWN, "reason": reason}
    if not denied and results and not decisions:
        # An older harness writes no decisions: that is no answer, not "none".
        return {"state": UNKNOWN, "reason": "this harness version records no permission decisions"}
    groups = {}
    for facts in denied.values():
        groups[facts] = groups.get(facts, 0) + 1
    ordered = sorted(groups.items(), key=lambda entry: (-entry[1], entry[0]))
    return {"state": "partial" if gaps else "known", "count": len(denied),
            **({"reason": reason} if gaps else {}),
            "groups": [{"kind": kind, "source": source, "rule": UNKNOWN, "count": count}
                       for (kind, source), count in ordered[:MAX_GROUPS]],
            "groups_omitted": max(0, len(ordered) - MAX_GROUPS)}


def collect(rec: dict, *, home: Path | None = None) -> dict:
    """The job's denials for its ledger record. Never raises for a bad transcript."""
    if rec.get("harness") != "claude":
        return {"state": "unsupported"}
    from .job_usage import claude_transcripts
    try:
        paths = claude_transcripts(rec, Path(home) if home is not None else Path.home())
        if not paths:
            return {"state": UNKNOWN, "reason": "no transcript found for the job workspace"}
        return _read(paths)
    except OSError:
        # The error text can hold a private path; its class says enough.
        return {"state": UNKNOWN, "reason": "the job transcript could not be read"}


def report_lines(rec: dict) -> str:
    """The report's paragraph on denied calls, or "" when there is nothing to say."""
    found = rec.get("denials") or {}
    if found.get("state") == UNKNOWN:
        from .job_evidence import NEVER_RAN
        if (rec.get("result") or {}).get("cause") in NEVER_RAN:
            return ""       # a job that never ran made no calls
        return f"Denied calls: UNKNOWN ({found['reason']})."
    if not found.get("count"):
        return ""
    partial = found["state"] == "partial"
    lines = [f"Denied calls recorded by the harness: {found['count']}"
             + (f" or more. Coverage is incomplete: {found['reason']}." if partial else ".")]
    lines += [f"- {g['count']}x kind={g['kind']}, source={g['source']}, rule={g['rule']}"
              for g in found["groups"]]
    if found.get("groups_omitted"):
        lines.append(f"- {found['groups_omitted']} more kinds of denial not listed")
    lines.append("This says who decided, not whether the refusal was right.")
    return "\n".join(lines)
