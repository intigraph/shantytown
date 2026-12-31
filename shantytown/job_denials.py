"""Which of a job's tool calls the harness refused, for the job's report.

A job stops when a call is denied, and its report used to say only "denied".
Nobody could tell a deny rule from a person, a hook or a classifier without
opening the job's transcript, which also holds every command the job ran. This
reads the harness's own decision metadata once, when the result is recorded, and
keeps three facts per denial: kind, source and rule.

It never keeps the command, the tool input, the message the model saw, or any
other free text. Kind and source must look like the harness's fixed labels. A
rule is kept only when it equals a deny rule that st writes, so a transcript
cannot put its own words into a report that way.

Claude Code writes the metadata on the line of the tool result (seen in 2.1.358;
the transcript format is not a published interface):
- ``toolDenialKind``, for example ``permission-rule``;
- ``permissionDecision``: ``decision``, ``source``, ``reasonType``, ``ruleSource``.
None of these names the rule, so the rule is normally "unknown". It is never
worked out by comparing the command with the rules: that would be st's guess at
the harness's matcher, written down as if the harness had said it.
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


def _label(*values) -> str:
    """The first value that looks like one of the harness's labels."""
    for value in values:
        if isinstance(value, str) and _LABEL.fullmatch(value):
            return value
    return UNKNOWN


def st_deny_rules() -> frozenset:
    """Every Claude deny rule st itself writes into a job's settings."""
    from . import ephemeral, read_only_job
    return frozenset([*ephemeral._DENY, *ephemeral._TASK_DENY, *ephemeral.ROOT_DENY,
                      *read_only_job.CLAUDE_DENY])


def _named_rule(decision: dict, rules) -> str:
    """The rule the harness named, or "unknown".

    No version seen names one, so no field name can be relied on: any field of
    the decision counts, as rule text or in the ``toolName``/``ruleContent`` form
    the hooks reference documents. Two different rules are ambiguous: unknown."""
    named = set()
    for value in decision.values():
        if isinstance(value, dict) and isinstance(value.get("toolName"), str):
            content = value.get("ruleContent")
            value = (f"{value['toolName']}({content})" if isinstance(content, str)
                     else value["toolName"])
        if isinstance(value, str) and value in rules:
            named.add(value)
    return named.pop() if len(named) == 1 else UNKNOWN


def _call_key(record: dict, fallback):
    """One key per denied call: a resumed session copies the earlier lines."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and isinstance(block.get("tool_use_id"), str):
            return block["tool_use_id"]
    return record["uuid"] if isinstance(record.get("uuid"), str) else fallback


def _read(paths, rules) -> dict:
    denied, results, decisions, unreadable = {}, 0, 0, 0
    for path in paths:
        try:
            lines = Path(path).open(encoding="utf-8", errors="replace")
        except OSError:
            unreadable += 1         # the other sessions' denials still count
            continue
        with lines:
            for number, line in enumerate(lines):
                results += '"tool_result"' in line
                if '"permissionDecision"' not in line and '"toolDenialKind"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    unreadable += 1
                    continue
                # Only the line's own fields count. The same words inside a
                # command or its output are the job's text, not a decision.
                if not isinstance(record, dict):
                    continue
                decision = record.get("permissionDecision")
                decision = decision if isinstance(decision, dict) else {}
                decisions += bool(decision)
                if decision.get("decision") != "reject" and not record.get("toolDenialKind"):
                    continue
                denied[_call_key(record, (str(path), number))] = (
                    _label(record.get("toolDenialKind"), decision.get("reasonType")),
                    _label(decision.get("ruleSource"), decision.get("source")),
                    _named_rule(decision, rules))
    if not denied and unreadable:
        return {"state": UNKNOWN, "reason": "part of the job transcript is unreadable"}
    if not denied and results and not decisions:
        # An older harness writes no decisions: that is no answer, not "none".
        return {"state": UNKNOWN, "reason": "this harness version records no permission decisions"}
    groups = {}
    for facts in denied.values():
        groups[facts] = groups.get(facts, 0) + 1
    ordered = sorted(groups.items(), key=lambda entry: (-entry[1], entry[0]))
    return {"state": "partial" if unreadable else "known", "count": len(denied),
            "groups": [{"kind": kind, "source": source, "rule": rule, "count": count}
                       for (kind, source, rule), count in ordered[:MAX_GROUPS]],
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
        return _read(paths, st_deny_rules())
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
    lines = [f"Denied calls recorded by the harness: {found['count']}"
             + (" or more (part of the transcript is unreadable)."
                if found["state"] == "partial" else ".")]
    lines += [f"- {g['count']}x kind={g['kind']}, source={g['source']}, rule={g['rule']}"
              for g in found["groups"]]
    if found.get("groups_omitted"):
        lines.append(f"- {found['groups_omitted']} more kinds of denial not listed")
    lines.append("This says who decided, not whether the refusal was right.")
    return "\n".join(lines)
