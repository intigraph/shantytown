"""Weekly stack tool outcomes: end states, wrapped calls, unknowns and the ledger join."""
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from shantytown import stats, tool_outcomes
from shantytown.tool_outcomes import families, report

PRIVATE_ARG = "private-argument-must-not-persist"
# Monday 2026-12-14 00:00 UTC, ISO week 2026-W51.
MONDAY = datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp()
NOW = MONDAY + 5 * 86400

# One shell and one MCP spelling per family; each is run once ok, once failing.
CALLS = {
    "quipu": ("mcp__homelab__quipu_search", {"query": PRIVATE_ARG}),
    "bobbin": ("mcp__bobbin__search", {"query": PRIVATE_ARG}),
    "yupana": ("Bash", {"command": f"cd /repo && yupana impact {PRIVATE_ARG}"}),
    "camayoc": ("Bash", {"command": f"bash -c 'cy record decision --text {PRIVATE_ARG}'"}),
    "seeds": ("Bash", {"command": f"X=$(st work item show {PRIVATE_ARG}) && echo ok"}),
}


@pytest.fixture
def emit(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "_maybe_export", lambda *args: None)
    monkeypatch.setattr(stats, "_safe_scrub_transcript", lambda *args, **kw: None)
    clock = iter(MONDAY + 3600 + i for i in range(0, 100000, 2))
    monkeypatch.setattr(stats.time, "time", lambda: next(clock))

    def emit(agent, tool, inputs, *, call, event="PostToolUse", response=None, session="s1",
             pre=True):
        monkeypatch.setenv("SHANTY_AGENT", agent)
        base = dict(tool_name=tool, session_id=session, tool_use_id=call, tool_input=inputs)
        if pre:
            stats.capture(tmp_path, base | {"hook_event_name": "PreToolUse"})
        if event is None:
            return
        payload = base | {"hook_event_name": event}
        if response is not None:
            payload["tool_response"] = response
        stats.capture(tmp_path, payload)
    return emit


def job(name, **extra):
    return dict(name=name, job="task", harness="claude", item="demo-1", spawned_at=MONDAY + 60,
                result=dict(verdict="done"),
                usage=dict(state="known", totals=dict(total_tokens=1234)), **extra)


@pytest.mark.parametrize("family", sorted(CALLS))
def test_each_family_records_one_success_and_one_failure(emit, tmp_path, family):
    tool, inputs = CALLS[family]
    emit("eph-task-a", tool, inputs, call="ok", response={"exit_code": 0, "stdout": "x"})
    emit("eph-task-a", tool, inputs, call="bad", event="PostToolUseFailure",
         response={"error": "boom"})
    data = report(tmp_path, now=NOW, ledger=([job("eph-task-a")], {}))
    row = data["families"][family]
    assert (row["calls"], row["success"], row["failed"]) == (2, 1, 1)
    assert row["latency_known"] == 2 and row["latency_p50_s"] > 0
    assert data["jobs"][0]["families"][family]["failed"] == 1
    assert data["reconciliation"]["balanced"] is True


def test_no_raw_arguments_are_persisted(emit, tmp_path):
    for i, (tool, inputs) in enumerate(CALLS.values()):
        emit("eph-task-a", tool, inputs, call=str(i), response={})
    conn = sqlite3.connect(tmp_path / "stats.sqlite")
    dump = "\n".join(conn.iterdump())
    rows = conn.execute("SELECT * FROM tool_outcomes").fetchall()
    assert len(rows) == 5
    assert PRIVATE_ARG not in "\n".join(str(r) for r in rows)
    # The legacy events table never stored arguments either; the whole store is clean.
    assert PRIVATE_ARG not in dump


@pytest.mark.parametrize("command,expected", [
    ("sd show x", ("seeds",)),
    ("env FOO=1 timeout 30 sd close x", ("seeds",)),
    ("git status && sd update x", ("seeds",)),
    ("echo `cy recall y`", ("camayoc",)),
    ("sh -c \"bobbin search 'x'\" | head", ("bobbin",)),
    ("st-context demo-1", ("seeds",)),
    ("/usr/bin/st work item show demo-1", ("seeds",)),
    ("st agent stats --begin-task demo-1", ()),
    ("curl -s \"$QUIPU_SERVER/search\" -d '{}'", ("quipu",)),
    ("curl -s https://kb.example/quipu/search && hank callers f", ("quipu", "yupana")),
    ("git log > sd", ()),
    ("echo sd cy bobbin", ()),
    ("uv run --with x sd show y", ("seeds",)),
])
def test_wrapped_shell_calls_are_attributed(command, expected):
    assert families("Bash", {"command": command}) == expected


def test_codex_shell_lists_and_mcp_aliases():
    assert families("exec_command", {"cmd": ["bash", "-lc", "sd show x"]}) == ("seeds",)
    assert families("mcp__yupana__yupana_callers", {}) == ("yupana",)
    assert families("mcp__camayoc__recall", {}) == ("camayoc",)
    assert families("Read", {"file_path": "/quipu/x"}) == ()


def test_unknown_states_are_denominators_not_successes(emit, tmp_path):
    tool, inputs = CALLS["seeds"]
    emit("eph-task-a", tool, inputs, call="open", event=None)              # no end hook
    emit("eph-task-a", tool, inputs, call="silent")                         # no response
    emit("eph-task-a", tool, inputs, call="late", pre=False, response={})   # no start hook
    data = report(tmp_path, now=NOW, ledger=([job("eph-task-a")], {}))
    assert data["calls"] == {"total": 3, "success": 1, "failed": 0, "unknown": 1, "open": 1}
    den = data["denominators"]
    assert (den["state_known"], den["state_unknown"]) == (1, 2)
    assert (den["latency_known"], den["latency_unknown"]) == (1, 2)


def test_injected_context_is_counted_apart_from_calls(tmp_path):
    rec = job("eph-task-a", item_context="title: x",
              quipu_context={"state": "UNKNOWN", "nodes": []})
    other = job("eph-task-b", item_context="", quipu_context={"state": "PARTIAL"})
    data = report(tmp_path, now=NOW, ledger=([rec, other], {}))
    assert data["calls"]["total"] == 0
    assert data["injected_context"]["seeds"] == {"known": 1, "unknown": 1}
    assert data["injected_context"]["quipu"] == {"known": 1, "unknown": 1}
    assert data["families"]["quipu"]["calls"] == 0


def test_weekly_totals_reconcile_to_job_records(emit, tmp_path):
    tool, inputs = CALLS["quipu"]
    emit("eph-task-a", tool, inputs, call="1", response={})
    emit("eph-task-gone", tool, inputs, call="2", response={})        # no ledger record
    emit("dearing", tool, inputs, call="3", response={})              # crew agent
    emit("unknown", "Edit", {"file_path": "/x"}, call="4", response={})
    idle = job("eph-task-idle")
    data = report(tmp_path, now=NOW, ledger=([job("eph-task-a"), idle], {}))
    rec = data["reconciliation"]
    assert rec == {"ledger_window_start": MONDAY - 2 * 86400, "ledger_coverage": "complete",
                   "ledger_jobs": 2, "ledger_jobs_carried_in": 0, "ambiguous_job_calls": 0,
                   "fully_reconciled": False,
                   "ledger_jobs_spawned_in_week": 2, "ledger_jobs_with_calls": 1,
                   "ledger_jobs_without_calls": 1, "job_agents_without_record": 1,
                   "ledger_read_errors": {}, "store_rows": 4, "balanced": True}
    den = data["denominators"]
    assert (den["calls_joined_to_job"], den["calls_job_without_record"],
            den["calls_crew"], den["calls_agent_unknown"]) == (1, 1, 1, 1)
    assert data["families"]["other"]["calls"] == 1
    a = next(r for r in data["jobs"] if r["job"] == "eph-task-a")
    assert (a["role"], a["harness"], a["item"], a["verdict"]) == ("task", "claude", "demo-1", "done")
    assert a["usage"] == {"state": "known", "total_tokens": 1234, "counting_version": 1}
    assert next(r for r in data["jobs"] if r["job"] == "eph-task-idle")["calls"] == 0
    assert {r["agent"] for r in data["crew"]} == {"dearing", "UNKNOWN"}
    missing = data["unattributed"]
    assert (missing["agent"], missing["agents"], missing["calls"]) == ("UNATTRIBUTED", 1, 1)
    assert (sum(r["calls"] for r in data["jobs"]) + sum(r["calls"] for r in data["crew"])
            + missing["calls"] == data["calls"]["total"] == 4)


def test_reconciliation_can_report_unbalanced(emit, tmp_path, monkeypatch):
    """The balance check must be able to say no: a store count the grouping
    does not match is reported, never smoothed over."""
    tool, inputs = CALLS["seeds"]
    emit("eph-task-a", tool, inputs, call="1", response={})
    assert report(tmp_path, now=NOW, ledger=([job("eph-task-a")], {}))["reconciliation"]["balanced"]
    monkeypatch.setattr(tool_outcomes, "_count", lambda *a: 2)
    rec = report(tmp_path, now=NOW, ledger=([job("eph-task-a")], {}))["reconciliation"]
    assert rec["store_rows"] == 2 and rec["balanced"] is False


def test_declared_task_is_joined(emit, tmp_path):
    command = "st agent stats --begin-task demo-1"
    emit("eph-task-a", "Bash", {"command": command}, call="b",
         response={"stdout": "task boundary requested: demo-1", "exit_code": 0})
    tool, inputs = CALLS["bobbin"]
    emit("eph-task-a", tool, inputs, call="x", response={})
    data = report(tmp_path, now=NOW, ledger=([job("eph-task-a")], {}))
    assert data["jobs"][0]["declared_tasks"] == ["demo-1"]
    assert data["denominators"]["task_declared"] == 1


def test_other_weeks_and_absent_store(emit, tmp_path):
    assert report(tmp_path, now=NOW, ledger=([], {}))["store"] == "absent"
    tool, inputs = CALLS["seeds"]
    emit("eph-task-a", tool, inputs, call="1", response={})
    assert report(tmp_path, week="2026-W50", now=NOW, ledger=([], {}))["calls"]["total"] == 0
    assert report(tmp_path, week="2026-W51", now=NOW, ledger=([], {}))["calls"]["total"] == 1
    with pytest.raises(ValueError):
        report(tmp_path, week="2026-51", now=NOW, ledger=([], {}))


def test_capture_failure_never_breaks_legacy_events(emit, tmp_path, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(tool_outcomes, "capture", broken)
    tool, inputs = CALLS["seeds"]
    emit("eph-task-a", tool, inputs, call="1", response={})
    conn = sqlite3.connect(tmp_path / "stats.sqlite")
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='tool'").fetchone() == (1,)


def test_cli_prints_the_report(emit, tmp_path, capsys):
    from shantytown import cli
    tool, inputs = CALLS["seeds"]
    emit("eph-task-a", tool, inputs, call="1", response={})
    assert cli.main(["--root", str(tmp_path), "agent", "stats", "--tool-outcomes",
                     "--week", "2026-W51"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["week"] == "2026-W51" and data["calls"]["total"] == 1
    assert cli.main(["--root", str(tmp_path), "agent", "stats", "--week", "2026-W51"]) == 2


def test_multi_family_calls_count_once_per_group(emit, tmp_path):
    for agent in ("eph-task-one", "eph-task-lost", "crew", "unknown"):
        emit(agent, "Bash", {"command": "cy recall && sd list"}, call=agent, response={})
    data = report(tmp_path, now=NOW, ledger=([job("eph-task-one")], {}))
    groups = data["jobs"] + data["crew"] + [data["unattributed"]]
    assert data["calls"]["total"] == sum(g["calls"] for g in groups) == 4
    for family in ("camayoc", "seeds"):
        assert data["families"][family]["calls"] == 4
        assert all(g["families"][family]["success"] == g["calls"] == 1 for g in groups)
    assert data["reconciliation"]["balanced"]


def test_concurrent_insert_does_not_change_snapshot(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / "stats.sqlite") as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        payload = dict(hook_event_name="PreToolUse", session_id="s", tool_name="Edit")
        tool_outcomes.capture(writer, dict(payload, tool_use_id="first"), NOW, "crew")
        writer.commit()
        count = tool_outcomes._count

        def concurrent_count(*args):
            tool_outcomes.capture(writer, dict(payload, tool_use_id="second"), NOW, "crew")
            writer.commit()
            return count(*args)

        monkeypatch.setattr(tool_outcomes, "_count", concurrent_count)
        data = report(tmp_path, now=NOW, ledger=([], {}))
        assert writer.execute("SELECT COUNT(*) FROM tool_outcomes").fetchone()[0] == 2
        assert data["calls"]["total"] == data["reconciliation"]["store_rows"] == 1
        assert data["reconciliation"]["fully_reconciled"]


def test_reused_name_and_week_boundaries(tmp_path):
    end = MONDAY + 7 * 86400
    agent = "eph-task-repeat"
    with sqlite3.connect(tmp_path / "stats.sqlite") as conn:
        for i, at in enumerate((MONDAY - 1, MONDAY, MONDAY + 60, end - 1, end)):
            payload = dict(session_id="s", tool_name="Edit", tool_use_id=str(i),
                           hook_event_name="PostToolUse" if i == 2 else "PreToolUse")
            tool_outcomes.capture(conn, payload, at, agent)
    prior = job(agent, ended_at=MONDAY + 60) | {"spawned_at": MONDAY - 1}
    current = job(agent, ended_at=end)
    future = job(agent) | {"spawned_at": end}
    data = report(tmp_path, now=NOW, ledger=([current, future, prior], {}))
    assert [r["calls"] for r in data["jobs"]] == [1, 2]
    rec = data["reconciliation"]
    assert rec["ledger_jobs"] == rec["ledger_jobs_with_calls"] == 2
    assert rec["ledger_jobs_carried_in"] == rec["ledger_jobs_spawned_in_week"] == 1
    assert rec["fully_reconciled"]
    assert data["calls"]["total"] == data["denominators"]["calls_joined_to_job"] == 3
    prior.pop("ended_at")
    data = report(tmp_path, now=NOW, ledger=([prior, current], {}))
    assert data["reconciliation"]["ambiguous_job_calls"] == 2
    assert data["unattributed"]["calls"] == 2
    assert data["unattributed"]["agents"] == 1
    assert data["crew"] == []
    assert data["denominators"]["calls_job_without_record"] == 2
    assert not data["reconciliation"]["fully_reconciled"]


def test_week_reads_past_snapshot_limits(emit, tmp_path, monkeypatch):
    from shantytown import job_economics
    directory = tmp_path / "ephemeral"
    directory.mkdir()
    for i in range(4):
        agent = f"eph-task-demo-{i}"
        (directory / (agent + ".json")).write_text(json.dumps(job(agent, item_context="x" * 512)))
        emit(agent, *CALLS["quipu"], call=str(i), response={})
    monkeypatch.setattr(job_economics, "MAX_TOTAL", 1024)
    monkeypatch.setattr(job_economics, "MAX_FILES", 3)
    data = report(tmp_path, now=NOW)
    assert data["reconciliation"]["ledger_read_errors"] == {}
    assert data["reconciliation"]["fully_reconciled"]
    assert [r["calls"] for r in data["jobs"]] == [1] * 4
    assert data["injected_context"]["seeds"] == {"known": 4}


def test_interrupted_ledger_marks_week_partial(emit, tmp_path, monkeypatch):
    from shantytown import ephemeral
    directory = tmp_path / "ephemeral"
    directory.mkdir()
    agent = "eph-task-one"
    (directory / (agent + ".json")).write_text(json.dumps(job(agent)))
    emit(agent, *CALLS["quipu"], call="one", response={})
    entries = ephemeral.ledger_entries

    def interrupted(*args, **kwargs):
        yield from entries(*args, **kwargs)
        raise OSError("interrupted")

    monkeypatch.setattr(ephemeral, "ledger_entries", interrupted)
    data = report(tmp_path, now=NOW)
    rec = data["reconciliation"]
    assert rec["ledger_read_errors"] == {"ledger scan interrupted": 1}
    assert rec["ledger_coverage"] == "partial"
    assert rec["balanced"] and not rec["fully_reconciled"]
    assert data["calls"]["total"] == data["jobs"][0]["calls"] == 1


def test_missing_or_unreadable_store_is_not_a_balanced_week(tmp_path):
    for state in ("absent", "table absent", "unreadable"):
        rec = report(tmp_path, now=NOW, ledger=([], {}))
        assert rec["store"] == state
        assert rec["reconciliation"]["store_rows"] is None
        assert not rec["reconciliation"]["balanced"]
        (tmp_path / "stats.sqlite").write_bytes(b"" if state == "absent" else b"invalid")


def test_store_bound_refuses_partial_week(emit, tmp_path, monkeypatch):
    monkeypatch.setattr(tool_outcomes, "MAX_WEEKLY_CALLS", 1)
    emit("crew", *CALLS["quipu"], call="one", response={})
    assert report(tmp_path, now=NOW, ledger=([], {}))["reconciliation"]["balanced"]
    emit("crew", *CALLS["quipu"], call="two", response={})
    with pytest.raises(ValueError, match="weekly tool call limit exceeded"):
        report(tmp_path, now=NOW, ledger=([], {}))


def test_weekly_report_sums_job_tokens_only_within_one_counting_version(tmp_path):
    """Unversioned Claude totals (line sum, 1.4x-2.9x high) and version-2 totals
    are reported apart, never added together."""
    jobs = [job("eph-task-old"), job("eph-task-old2"),
            job("eph-task-new") | {"usage": dict(state="known", counting_version=2,
                                                            totals=dict(total_tokens=500))},
            job("eph-task-none") | {"usage": dict(state="unknown")}]
    data = report(tmp_path, now=NOW, ledger=(jobs, {}))
    assert data["usage_by_counting"] == {"1": {"jobs": 2, "total_tokens": 2468},
                                         "2": {"jobs": 1, "total_tokens": 500}}
    new = next(r for r in data["jobs"] if r["job"] == "eph-task-new")
    assert new["usage"]["counting_version"] == 2
    none = next(r for r in data["jobs"] if r["job"] == "eph-task-none")
    assert none["usage"] == {"state": "unknown", "total_tokens": None, "counting_version": None}
