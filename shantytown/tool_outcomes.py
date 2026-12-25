"""Stack tool calls with their end state, joined weekly to the job ledger.

The legacy `events` table counts tool calls but has no result field: it records
PostToolUse only, so a failed call and a call that never finished are both
invisible, and its Bash attribution takes the first non-navigation binary, so
`X=$(sd show ...)`, `bash -c 'cy ...'` and `git log && sd close ...` never
count as Seeds or Camayoc calls. A weekly view built on it could only say how
often the crew reached for the stack, never whether the reach worked.

This table records one row per harness call ID: the redacted stack families it
touched (never the arguments), when it started and ended, and how it ended.
Every gap is a counted UNKNOWN, never a zero: a call with no end hook stays
`open`, an end hook without a readable response is `unknown`, and a call
without a start hook has no latency.

Context that st injected at spawn (the Seeds item read and the Quipu snapshot)
is not a tool call the job made, so it is counted from the ledger record in its
own section and never added to the call totals.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import math
from pathlib import Path
import re
import shlex
import sqlite3

FAMILIES = ("quipu", "bobbin", "yupana", "camayoc", "seeds")
OTHER = "other"
STATES = ("success", "failed", "unknown", "open")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_outcomes (
 session TEXT NOT NULL, agent TEXT NOT NULL, call_id TEXT NOT NULL,
 tool TEXT NOT NULL, families TEXT NOT NULL, task TEXT,
 started REAL, ended REAL, state TEXT NOT NULL,
 PRIMARY KEY(session, agent, call_id));
CREATE INDEX IF NOT EXISTS tool_outcomes_time ON tool_outcomes(started, ended);
"""

# Binary basenames that are the family's own CLI.
_BINS = {"quipu": "quipu", "bobbin": "bobbin", "yupana": "yupana", "hank": "yupana",
         "cy": "camayoc", "camayoc": "camayoc", "sd": "seeds", "seeds": "seeds",
         "st-context": "seeds"}
# MCP server or tool-name tokens. `mcp__homelab__quipu_search` names its family
# in the tool part, `mcp__bobbin__search` in the server part.
_MCP = re.compile(r"(quipu|bobbin|yupana|hank|camayoc|seeds)")
_MCP_ALIASES = {"hank": "yupana"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_WRAPPERS = {"env", "sudo", "command", "nice", "nohup", "time", "exec", "doas", "uv", "uvx",
             "xargs", "stdbuf", "timeout", "run", "--"}
# Wrapper options whose next word is a value, not the command (`uv run --with
# x sd`, `sudo -u user cy`, `timeout -k 5 30 sd`).
_VALUE_OPTS = {"--with", "--from", "--python", "-p", "-k", "--kill-after", "-s", "--signal",
               "-u", "--user", "--unset", "-C", "--chdir", "-g", "--group"}
_DURATION = re.compile(r"^[0-9]+(\.[0-9]+)?[smhd]?$")
_PUNCT = set("();<>|&")
_MAX_DEPTH = 3


def _tokens(cmd: str) -> list[str]:
    # Backticks are command substitution; as separators they expose the call.
    cmd = cmd.replace("`", " ; ")
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return cmd.split()


def _segments(cmd: str):
    """Command words of every list, pipeline, subshell and $( ) segment.

    `X=$(sd show y)` lexes as `X=$`, `(`, `sd`, ...: treating every punctuation
    run as a separator is what finds the wrapped call the first-binary rule
    missed. A redirection's target is a file name, not a command."""
    seg, skip = [], False
    for tok in _tokens(cmd):
        if tok and set(tok) <= _PUNCT:
            if seg:
                yield seg
            seg, skip = [], ("<" in tok or ">" in tok)
            continue
        if skip:
            skip = False
            continue
        seg.append(tok)
    if seg:
        yield seg


def _command_families(toks: list[str], depth: int) -> set[str]:
    i = 0
    while i < len(toks):
        t = toks[i]
        name = Path(t).name
        if "=" in t and not t.startswith(("-", "/")) and t.split("=", 1)[0].isidentifier():
            i += 1
        elif t in _VALUE_OPTS and i:
            i += 2
        elif name in _WRAPPERS or t.startswith("-") or (i and _DURATION.match(t)):
            i += 1
        else:
            break
    if i >= len(toks):
        return set()
    name, rest = Path(toks[i]).name, toks[i + 1:]
    if name in _SHELLS:
        # `bash -c`, `bash -lc`, `sh -ec`: the command string follows the flag.
        flag = next((j for j, w in enumerate(rest) if re.fullmatch(r"-[a-z]*c[a-z]*", w)), None)
        if flag is not None and flag + 1 < len(rest) and depth < _MAX_DEPTH:
            return _shell_families(rest[flag + 1], depth + 1)
        return set()
    if name in _BINS:
        return {_BINS[name]}
    if name == "st":
        words = [w for w in rest if not w.startswith("-")]
        return {"seeds"} if words[:1] == ["work"] else set()
    if name in ("curl", "wget", "http", "xh"):
        # The URL is inspected here and dropped; only the family is stored.
        return {"quipu"} if any("quipu" in w.lower() for w in rest) else set()
    return set()


def _shell_families(cmd: str, depth: int = 0) -> set[str]:
    found: set[str] = set()
    for seg in _segments(cmd):
        found |= _command_families(seg, depth)
    return found


def families(tool: str, tool_input) -> tuple[str, ...]:
    """The stack families one call touched, from its name and shell words only."""
    found: set[str] = set()
    if isinstance(tool, str) and tool.startswith("mcp__"):
        for match in _MCP.findall(tool.lower()):
            found.add(_MCP_ALIASES.get(match, match))
    elif tool in ("Bash", "shell", "exec_command", "local_shell") and isinstance(tool_input, dict):
        cmd = tool_input.get("command") or tool_input.get("cmd")
        if isinstance(cmd, list):
            cmd = shlex.join(str(c) for c in cmd)
        if isinstance(cmd, str):
            found = _shell_families(cmd)
    return tuple(sorted(found))


def end_state(payload) -> str:
    """success, failed or unknown: a missing response is never a success."""
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return "failed"
    response = payload.get("tool_response")
    if response is None:
        return "unknown"
    if isinstance(response, dict):
        if (response.get("is_error") or response.get("isError") or response.get("error")
                or response.get("interrupted")):
            return "failed"
        for key in ("exit_code", "exitCode", "returncode"):
            if response.get(key) not in (None, 0):
                return "failed"
    if payload.get("is_error"):
        return "failed"
    return "success"


def _task(conn, session, agent):
    try:
        row = conn.execute("SELECT task FROM task_contexts WHERE session=? AND agent=? "
                           "AND paired_start=1 ORDER BY id DESC LIMIT 1", (session, agent)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def capture(conn, payload, now, agent) -> None:
    """One hook firing -> insert or complete one row. Arguments are not stored."""
    event = payload.get("hook_event_name")
    if event not in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        return
    session = payload.get("session_id") or ""
    call = payload.get("tool_use_id") or payload.get("tool_call_id") or ""
    tool = payload.get("tool_name") or ""
    if not (isinstance(session, str) and isinstance(call, str) and isinstance(tool, str)
            and session and call and tool):
        # Without a call ID a start cannot be paired with its end; the legacy
        # events row still counts the call.
        return
    conn.executescript(_SCHEMA)
    fams = ",".join(families(tool, payload.get("tool_input")))
    if event == "PreToolUse":
        conn.execute("INSERT OR IGNORE INTO tool_outcomes(session,agent,call_id,tool,families,task,"
                     "started,ended,state) VALUES (?,?,?,?,?,?,?,NULL,'open')",
                     (session, agent, call, tool, fams, _task(conn, session, agent), now))
        return
    state = end_state(payload)
    updated = conn.execute("UPDATE tool_outcomes SET ended=?, state=? WHERE session=? AND agent=? "
                           "AND call_id=? AND state='open'", (now, state, session, agent, call))
    if updated.rowcount == 0:
        conn.execute("INSERT OR IGNORE INTO tool_outcomes(session,agent,call_id,tool,families,task,"
                     "started,ended,state) VALUES (?,?,?,?,?,?,NULL,?,?)",
                     (session, agent, call, tool, fams, _task(conn, session, agent), now, state))


# --- weekly report -----------------------------------------------------------

def week_window(week: str | None, now: float) -> tuple[float, float, str]:
    """[Monday 00:00 UTC, next Monday) for an ISO week such as 2026-W51."""
    if week:
        m = re.fullmatch(r"(\d{4})-W(\d{2})", week)
        if not m:
            raise ValueError("week must look like 2026-W51")
        monday = date.fromisocalendar(int(m[1]), int(m[2]), 1)
    else:
        today = datetime.fromtimestamp(now, timezone.utc).date()
        monday = today - timedelta(days=today.weekday())
    start = datetime(monday.year, monday.month, monday.day, tzinfo=timezone.utc).timestamp()
    iso = monday.isocalendar()
    return start, start + 7 * 86400, f"{iso[0]}-W{iso[1]:02d}"


def _p(values, q):
    return sorted(values)[max(0, math.ceil(len(values) * q) - 1)] if values else None


def _bucket():
    return {"calls": 0, **{s: 0 for s in STATES}, "latency_known": 0, "latency_unknown": 0,
            "latency_p50_s": None, "latency_p90_s": None, "_lat": []}


def _add(bucket, state, latency):
    bucket["calls"] += 1
    bucket[state] += 1
    if latency is None:
        bucket["latency_unknown"] += 1
    else:
        bucket["latency_known"] += 1
        bucket["_lat"].append(latency)


def _close(bucket):
    lat = bucket.pop("_lat")
    bucket["latency_p50_s"] = _p(lat, .5)
    bucket["latency_p90_s"] = _p(lat, .9)
    return bucket


# Latency percentiles retain samples per family and group. Refuse an
# oversized week before a partial prefix can be mistaken for a report.
MAX_WEEKLY_CALLS = 250_000
_WINDOW = " WHERE COALESCE(started, ended) >= ? AND COALESCE(started, ended) < ?"


def _count(conn, start, end):
    return conn.execute("SELECT COUNT(*) FROM tool_outcomes" + _WINDOW, (start, end)).fetchone()[0]


def _snapshot(root, start, end):
    p = Path(root) / "stats.sqlite"
    if not p.is_file():
        return "absent", [], None
    try:
        conn = sqlite3.connect(p.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            # Hooks can commit between the two SELECTs. Pin one read snapshot
            # and release it before the bounded ledger scan.
            conn.execute("BEGIN")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tool_outcomes'").fetchone():
                return "table absent", [], None
            rows = conn.execute(
                "SELECT agent, families, task, started, ended, state FROM tool_outcomes" + _WINDOW +
                " LIMIT ?", (start, end, MAX_WEEKLY_CALLS + 1)).fetchall()
            if len(rows) > MAX_WEEKLY_CALLS:
                raise ValueError(f"weekly tool call limit exceeded ({MAX_WEEKLY_CALLS})")
            return "read", rows, _count(conn, start, end)
        finally:
            conn.close()
    except sqlite3.Error:
        return "unreadable", [], None


def _injected(rec):
    """Spawn-time context st delivered: known, unknown, or not recorded."""
    out = {}
    ctx = rec.get("item_context")
    out["seeds"] = ("not recorded" if ctx is None else
                    "known" if isinstance(ctx, str) and ctx.strip() else "unknown")
    q = rec.get("quipu_context")
    state = q.get("state") if isinstance(q, dict) else None
    out["quipu"] = ("not recorded" if q is None else
                    "known" if state in ("OBSERVED", "PARTIAL") else "unknown")
    return out


def _usage(rec):
    """A job's token total and the counting that made it.

    Claude totals of counting 1 counted each message once per content block
    (1.4x-2.9x high per job), so a total is never read without its version."""
    from .job_usage import counting_version
    usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
    totals = usage.get("totals") if isinstance(usage.get("totals"), dict) else {}
    tokens = totals.get("total_tokens")
    known = (usage.get("state") == "known" and not usage.get("truncated")
             and isinstance(tokens, (int, float)) and not isinstance(tokens, bool))
    return {"state": "known" if known else str(usage.get("state") or "UNKNOWN"),
            "total_tokens": tokens if known else None,
            "counting_version": counting_version(rec) if known else None}


def _usage_by_counting(rows):
    """Known job totals summed within each counting version, never across."""
    out = {}
    for row in rows:
        usage = row["usage"]
        if usage["state"] != "known":
            continue
        bucket = out.setdefault(str(usage["counting_version"]), {"jobs": 0, "total_tokens": 0})
        bucket["jobs"] += 1
        bucket["total_tokens"] += usage["total_tokens"]
    return dict(sorted(out.items()))


def _group():
    return {"families": defaultdict(_bucket), "declared_tasks": set(), "calls": 0}


def _weekly_records(root, start, end, errors):
    from .ephemeral import ledger_dir
    from .job_economics import iter_ledger

    directory = ledger_dir(root)
    if not directory.is_dir():
        errors["ledger directory absent"] += 1
        return
    try:
        for record, _ in iter_ledger(directory, start=start, end=end, errors=errors):
            yield record
    except OSError:
        errors["ledger scan interrupted"] += 1


def report(root, *, week: str | None = None, now: float, ledger=None) -> dict:
    """The week's stack calls by family and end state, per job and per crew agent.

    `ledger` is (records, errors) for tests; otherwise the job ledger is read
    through job_economics' bounded reader. Every total is reconciled: calls
    joined to a ledger job + crew calls + unmatched job calls == all calls."""
    start, end, label = week_window(week, now)
    store, rows, counted = _snapshot(root, start, end)
    scan_start = max(0.0, start - 2 * 86400)
    from .ephemeral import is_ephemeral_name
    from .job_economics import number
    if ledger is None:
        errors = Counter()
        source = _weekly_records(root, scan_start, end, errors)
    else:
        source, problems = ledger
        errors = Counter(problems)
    records = []
    by_name = defaultdict(list)
    in_window = set()
    for rec in source:
        if (not isinstance(rec, dict) or not isinstance(rec.get("name"), str)
                or not rec["name"] or not number(rec.get("spawned_at"))):
            errors["invalid job identity"] += 1
            continue
        if not scan_start <= rec["spawned_at"] < end:
            continue
        # Keep only join keys and output fields. Spawn context can dominate
        # the ledger and must never accumulate in memory with the cohort.
        index = len(records)
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        records.append({
            "job": rec["name"], "spawned_at": rec["spawned_at"], "ended_at": rec.get("ended_at"),
            "role": rec.get("job") or "UNKNOWN", "harness": rec.get("harness") or "UNKNOWN",
            "item": rec.get("item"), "verdict": result.get("verdict") or "UNKNOWN",
            "usage": _usage(rec), "injected_context": _injected(rec),
        })
        if rec["spawned_at"] >= start:
            in_window.add(index)
        stop = rec.get("ended_at")
        if stop is not None and (not number(stop) or stop < rec["spawned_at"]):
            errors["invalid job interval"] += 1
            continue
        by_name[rec["name"]].append(index)

    totals = {s: 0 for s in STATES}
    fam = {f: _bucket() for f in (*FAMILIES, OTHER)}
    jobs = defaultdict(_group)
    crew = defaultdict(_group)
    unattributed = _group()
    unmatched_agents = set()
    den = Counter()
    for agent, fams, task, started, ended, state in rows:
        state = state if state in STATES else "unknown"
        latency = (ended - started) if started is not None and ended is not None else None
        totals[state] += 1
        names = [f for f in (fams or "").split(",") if f] or [OTHER]
        for f in names:
            _add(fam[f], state, latency)
        den["state_known" if state in ("success", "failed") else "state_unknown"] += 1
        den["latency_known" if latency is not None else "latency_unknown"] += 1
        # A reused name alone cannot identify a job. Never break ties by
        # ledger iteration order or attach a call to a future spawn.
        at = started if started is not None else ended
        matches = [i for i in by_name.get(agent, ())
                   if records[i]["spawned_at"] <= at and
                   (records[i].get("ended_at") is None or at < records[i]["ended_at"])]
        if len(matches) == 1:
            group = jobs[matches[0]]
            den["calls_joined_to_job"] += 1
        elif is_ephemeral_name(agent) or agent in by_name:
            if matches:
                den["ambiguous_job_calls"] += 1
            group = unattributed
            unmatched_agents.add(agent)
            den["calls_job_without_record"] += 1
        else:
            key = agent if agent and agent != "unknown" else "UNKNOWN"
            group = crew[key]
            den["calls_crew" if key != "UNKNOWN" else "calls_agent_unknown"] += 1
        group["calls"] += 1
        den["task_declared" if task else "task_undeclared"] += 1
        if task:
            group["declared_tasks"].add(task)
        for f in names:
            _add(group["families"][f], state, latency)

    def families_of(group):
        return {f: _close(b) for f, b in sorted(group["families"].items())}

    job_rows = []
    cohort = set(jobs) | in_window
    for index in sorted(cohort, key=lambda i: (records[i]["job"], records[i]["spawned_at"])):
        rec = records[index]
        group = jobs.get(index)
        rec.pop("ended_at")
        rec["declared_tasks"] = sorted(group["declared_tasks"]) if group else []
        rec["calls"] = group["calls"] if group else 0
        rec["families"] = families_of(group) if group else {}
        job_rows.append(rec)

    def agent_row(agent, group):
        return {"agent": agent, "role": "UNKNOWN", "harness": "UNKNOWN",
                "declared_tasks": sorted(group["declared_tasks"]), "calls": group["calls"],
                "families": families_of(group)}

    crew_rows = [agent_row(k, g) for k, g in sorted(crew.items())]
    missing = agent_row("UNATTRIBUTED", unattributed)
    missing["agents"] = len(unmatched_agents)

    injected = {f: Counter() for f in ("quipu", "seeds")}
    for row in job_rows:
        for f, state in row["injected_context"].items():
            injected[f][state] += 1
    total = len(rows)
    crew_total = den["calls_crew"] + den["calls_agent_unknown"]
    # Family counts overlap, so compare each family with its own groups.
    grouped_families = Counter()
    for row in job_rows + crew_rows + [missing]:
        for family, bucket in row["families"].items():
            grouped_families[family] += bucket["calls"]
    balanced = (
        all(grouped_families[f] == bucket["calls"] for f, bucket in fam.items())
        and counted == total == sum(totals.values())
        and total == den["calls_joined_to_job"] + crew_total + missing["calls"]
        and missing["calls"] == den["calls_job_without_record"]
        and sum(row["calls"] for row in job_rows) == den["calls_joined_to_job"]
        and sum(row["calls"] for row in crew_rows) == crew_total
        and total == den["state_known"] + den["state_unknown"]
        and total == den["latency_known"] + den["latency_unknown"]
        and total == den["task_declared"] + den["task_undeclared"]
    )
    return {
        "week": label, "start": start, "end": end, "observed_at": now,
        "store": store,
        "calls": {"total": total, **totals},
        "families": {f: _close(b) for f, b in fam.items()},
        "usage_by_counting": _usage_by_counting(job_rows),
        "injected_context": {"note": "spawn-time context st delivered; not counted as calls",
                             **{f: dict(c) for f, c in injected.items()}},
        "denominators": {k: den[k] for k in (
            "state_known", "state_unknown", "latency_known", "latency_unknown",
            "task_declared", "task_undeclared", "calls_joined_to_job", "calls_crew",
            "calls_job_without_record", "calls_agent_unknown")},
        "reconciliation": {
            "ledger_window_start": scan_start,
            "ledger_coverage": "partial" if errors else "complete",
            "ledger_jobs": len(cohort),
            "ledger_jobs_carried_in": len(cohort - in_window),
            "ambiguous_job_calls": den["ambiguous_job_calls"],
            "ledger_jobs_spawned_in_week": len(in_window),
            "ledger_jobs_with_calls": len(jobs),
            "ledger_jobs_without_calls": len(in_window - set(jobs)),
            "job_agents_without_record": len(unmatched_agents),
            "ledger_read_errors": dict(errors),
            "store_rows": counted,
            "balanced": balanced,
            "fully_reconciled": balanced and not errors and not den["calls_job_without_record"]
                                and not den["calls_agent_unknown"],
        },
        "jobs": job_rows, "crew": crew_rows, "unattributed": missing,
    }
