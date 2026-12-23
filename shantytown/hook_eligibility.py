"""Was there an event a hook should have run for? Read from st's own record.

WHY THIS EXISTS. The firing check used to treat ANY recent agent activity as proof
that EVERY hook should have run. So a SessionEnd hook read as silent while its
session was still open, and an edit-only PreToolUse hook read as silent after an
hour of Bash. Those false alarms sat beside a real one (capture switched off for
weeks) and made it easy to dismiss.

This module answers one question per hook with three values:

    an Opportunity  an event of this kind, which this matcher selects, was recorded
                    after `since`, in a process that carries the hook
    None            the record is readable and holds no such event
    UNKNOWN         st keeps no record that could show one, or cannot read it

UNKNOWN is never rounded to None: "we do not record this" is not "it did not happen".
An Opportunity says only that the harness raised the event. Whether the hook's tool
then stored anything is for that tool's own receipt to say.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

UNKNOWN = "unknown"

#: A hook's receipt and st's own record of the same event are written by separate
#: processes, some truncated to a whole second. Two times closer than this are one
#: event, and an event younger than this may not have its receipt yet.
SKEW_S = 30
#: A launch is stamped once delivery is confirmed, which can be well after the
#: session (and its SessionStart hook) began.
LAUNCH_SKEW_S = 600
#: Bounds the read. Older events are not evidence either way.
LOOKBACK_S = 7 * 86400

TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
SESSION_EVENTS = ("SessionStart", "SessionEnd")
#: Events decided here. The caller keeps its own rule for the others.
EVENTS = frozenset({*TOOL_EVENTS, *SESSION_EVENTS,
                    "PreCompact", "Notification", "SubagentStop"})


@dataclass(frozen=True)
class Opportunity:
    at: float
    agent: str
    event: str
    tool: str | None = None

    def to_json(self) -> dict:
        return {"at": self.at, "agent": self.agent, "event": self.event, "tool": self.tool}


@dataclass
class EventLog:
    """Newest event per agent, bounded to LOOKBACK_S and to the agents asked for."""
    until: float
    #: event -> agent -> tool -> newest time. An event absent from the map has no
    #: record at all, which is different from an empty one.
    tools: dict[str, dict[str, dict[str, float]]] = field(default_factory=dict)
    #: agent -> tool -> newest end of a call whose start was also recorded.
    paired: dict[str, dict[str, float]] = field(default_factory=dict)
    #: agent -> [(first, last)] for each session, oldest first.
    sessions: dict[str, list[tuple[float, float]]] = field(default_factory=dict)


def read(root, agents, now: float) -> EventLog | None:
    """The record for `agents`, READ-ONLY. None when it cannot be read."""
    p = Path(root) / "stats.sqlite"
    if not p.is_file():
        return None
    agents = sorted(set(agents))
    log = EventLog(until=now - SKEW_S)
    since = now - LOOKBACK_S
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        try:
            calls = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='tool_outcomes'").fetchone()
            for name in agents:
                window = (name, since, log.until)
                _put(log, "PostToolUse", name, conn.execute(
                    "SELECT tool, MAX(ts) FROM events WHERE agent=? AND ts>=? AND ts<=?"
                    " AND kind='tool' GROUP BY tool", window))
                log.sessions[name] = [(f, l) for f, l in conn.execute(
                    "SELECT MIN(ts), MAX(ts) FROM events WHERE agent=? AND ts>=?"
                    " AND session<>'' GROUP BY session ORDER BY 1", (name, since))]
            if calls:
                marks = ",".join("?" * len(agents))
                for event in ("PreToolUse", "PostToolUseFailure"):
                    log.tools.setdefault(event, {})
                for name, tool, at, ended in conn.execute(
                        "SELECT agent, tool, MAX(started), MAX(CASE WHEN ended<=? THEN ended END)"
                        " FROM tool_outcomes WHERE started>=?"
                        f" AND started<=? AND agent IN ({marks}) GROUP BY agent, tool",
                        (log.until, since, log.until, *agents)):
                    _put(log, "PreToolUse", name, [(tool, at)])
                    if ended is not None:
                        log.paired.setdefault(name, {})[tool] = float(ended)
                # state='failed' also covers a completed call whose response reports an
                # error. That one raised PostToolUse, and only then is there an events
                # row, written with the same timestamp.
                for name, tool, at in conn.execute(
                        "SELECT agent, tool, MAX(ended) FROM tool_outcomes o WHERE state='failed'"
                        f" AND ended>=? AND ended<=? AND agent IN ({marks}) AND NOT EXISTS"
                        " (SELECT 1 FROM events e WHERE e.agent=o.agent AND e.ts=o.ended)"
                        " GROUP BY agent, tool", (since, log.until, *agents)):
                    _put(log, "PostToolUseFailure", name, [(tool, at)])
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return log


def _put(log: EventLog, event: str, agent: str, rows) -> None:
    log.tools.setdefault(event, {}).setdefault(agent, {}).update(
        {tool: float(at) for tool, at in rows if tool and at is not None})


def matches(matcher: str | None, value: str) -> bool | None:
    """Does the harness's matcher select `value`? None when it cannot be evaluated.

    Plain names joined by `|` are compared whole, so `Edit` does not select
    `NotebookEdit`; anything else is an unanchored regular expression."""
    if matcher in (None, "", "*"):
        return True
    if re.fullmatch(r"[A-Za-z0-9_|]+", matcher):
        return value in matcher.split("|")
    try:
        return re.search(matcher, value) is not None
    except re.error:
        return None


def _selects(matcher: str | None, tool: str, harness: str | None) -> bool | None:
    """`matches`, except where the recorded name may not be the one the harness tests.

    Codex records every edit as `apply_patch`. Whether it also offers that call to a
    matcher written for `Edit` or `Write` has not been measured (see codex.py), so
    such a matcher not naming `apply_patch` does not show that the hook was not due."""
    verdict = matches(matcher, tool)
    if (verdict is False and harness == "codex" and tool == "apply_patch"
            and any(matches(matcher, name) for name in ("Edit", "Write", "MultiEdit"))):
        return None
    return verdict


def _all_match(matcher: str | None, values: tuple[str, ...]) -> bool:
    return all(matches(matcher, v) for v in values)


def find(log: EventLog | None, event: str, matcher: str | None, agent: str,
         launched_at: float | None, last_run: float | None, harness: str | None = None):
    """Opportunity, None or UNKNOWN: did `agent`'s RUNNING process raise `event`
    after `last_run` (None: the hook has never left a receipt)?

    Events before `launched_at` are not counted. An earlier process may not have
    carried the hook, so its silence there proves nothing."""
    if log is None or (launched_at is None and last_run is None):
        return UNKNOWN
    since = max(launched_at if launched_at is not None else float("-inf"),
                last_run + SKEW_S if last_run is not None else float("-inf"))
    if event in TOOL_EVENTS:
        return _find_tool(log, event, matcher, agent, since, harness)
    if event in SESSION_EVENTS:
        return _find_session(log, event, matcher, agent, launched_at, last_run)
    # No record of this event exists. An agent that has done nothing cannot have
    # raised it; one that worked might have.
    return UNKNOWN if _worked(log, agent, since) else None


def _worked(log: EventLog, agent: str, since: float) -> bool:
    return any(at > since for at in log.tools.get("PostToolUse", {}).get(agent, {}).values())


def _find_tool(log, event, matcher, agent, since, harness):
    seen = {t: at for t, at in log.tools.get(event, {}).get(agent, {}).items() if at > since}
    verdicts = {t: _selects(matcher, t, harness) for t in seen}
    hits = [t for t, v in verdicts.items() if v]
    if hits:
        tool = max(hits, key=seen.get)
        return Opportunity(seen[tool], agent, event, tool)
    if None in verdicts.values():
        return UNKNOWN
    # Calls are recorded complete but none is recorded starting: the start record is
    # missing for this agent, so an unmatched tool cannot be told from an unseen one.
    # A call that began before `since` and ended after it is not that. Its start is on
    # record, and calling it missing left an agent that edited, ran its tests and
    # stopped at "cannot tell" for as long as it stayed idle.
    if event != "PostToolUse":
        started = log.tools.get("PreToolUse", {}).get(agent, {}).values()
        ended = log.tools.get("PostToolUse", {}).get(agent, {})
        paired = log.paired.get(agent, {})
        if (not any(at > since for at in started)
                and any(at > since and paired.get(t, float("-inf")) < at
                        for t, at in ended.items())):
            return UNKNOWN
    return None


def _find_session(log, event, matcher, agent, launched_at, last_run):
    if launched_at is None:
        return UNKNOWN
    sessions = log.sessions.get(agent, [])
    found = []
    # The launch itself starts a session, once the agent has been seen working in it.
    # Whether it was fresh or resumed is not recorded, so the matcher must cover both.
    if (event == "SessionStart"
            and (last_run is None or launched_at > last_run + LAUNCH_SKEW_S)
            and any(launched_at < last for _, last in sessions)):
        found.append((launched_at, ("startup", "resume")))
    # A session is over only when the same process has moved on to a later one. The
    # newest session is open as far as anyone can tell, and its end is in the future.
    # The time used is the ended session's last event: a receipt for its end, or for
    # the start of the next, cannot be older than that.
    for (_, last), (first, _) in zip(sessions, sessions[1:]):
        if (last > launched_at and last < first <= log.until
                and (last_run is None or last > last_run + SKEW_S)):
            found.append((last, ("clear", "resume")))
    hits = [at for at, sources in found if _all_match(matcher, sources)]
    if hits:
        return Opportunity(max(hits), agent, event)
    return UNKNOWN if found else None
