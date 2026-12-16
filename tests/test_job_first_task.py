"""A job declares its real session task before reads; no invented hook pairing."""
import sqlite3
import shlex

import pytest

from shantytown import cli, ephemeral, native_trace, task_order


def job(job="task", harness="codex", protected=False):
    return dict(name="eph-task-example", item="work-1", job=job, harness=harness,
                repo="owner/repo", pr=3, head="a" * 40, deadline=1800000000,
                max_turns=10, administrator="lead", worktree_of="source",
                uid_binding={"profile": "review"} if protected else None)


@pytest.mark.parametrize("kind", ["task", "triage", "review", "merge"])
@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "agy"])
@pytest.mark.parametrize("protected", [False, True])
def test_first_instruction_declares_before_every_job_path(kind, harness, protected):
    text = ephemeral.prompt(job(kind, harness, protected))
    first = text.split("```", 2)[1].strip()
    assert first == "st agent stats --begin-task work-1"
    assert text.index(first) < text.index("You are")
    assert "standalone" in text[:text.index("You are")]
    assert "task boundary requested: work-1" in text
    assert "UNKNOWN" in text[:text.index("You are")]
    assert "NO startup steps" not in text


def test_boundary_in_attended_allowlists_is_exact_item_only():
    rec = job("review", "claude")
    rules = ephemeral.attended_settings(rec, unattended=False)["permissions"]
    assert "Bash(st agent stats --begin-task work-1)" in rules["allow"]
    assert "Bash(st agent stats:*)" not in rules["allow"]
    assert "Bash(git:*)" in rules["deny"]
    rec["harness"] = "codex"
    rules = ephemeral.codex_job_rules(rec, unattended=False)
    assert 'pattern=["st", "agent", "stats", "--begin-task", "work-1"]' in rules
    assert 'pattern=["st", "agent", "stats"]' not in rules


@pytest.mark.parametrize("control", ["paired", "no-start", "failed", "foreign-session", "foreign-agent"])
def test_real_first_boundary_then_work_retains_unknown_controls(control, tmp_path, capsys):
    conn = sqlite3.connect(":memory:")
    command = ephemeral.prompt(job()).split("```", 2)[1].strip()
    payload = dict(tool_name="Bash", tool_input={"command": command},
                   hook_event_name="PreToolUse", session_id="job-session", tool_use_id="first")
    if control != "no-start":
        task_order.capture(conn, payload, 1, "eph-task-example")
    rc = cli.main(["--root", str(tmp_path), *shlex.split(command)[1:]])
    output = capsys.readouterr().out
    assert rc == 0 and task_order.marker("work-1") in output
    payload.update(hook_event_name="PostToolUse",
                   tool_response={"stdout": output,
                                  "exit_code":1 if control == "failed" else rc})
    task_order.capture(conn, payload, 2, "eph-task-example")
    session = "foreign" if control == "foreign-session" else "job-session"
    agent = "foreign" if control == "foreign-agent" else "eph-task-example"
    assert native_trace._item(conn, session, agent, 3) == ("work-1" if control == "paired" else None)
    # The first control itself predates confirmation; never relabel it.
    assert native_trace._item(conn, "job-session", "eph-task-example", 1.5) is None


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_protected_permissions_are_not_expanded(harness):
    rec = job("review", harness, protected=True)
    assert ephemeral.attended_settings(rec, unattended=True) is None
    assert ephemeral.codex_job_rules(rec, unattended=True) is None


@pytest.mark.parametrize("item", ["work-1; id", "work-1 *", "", None])
def test_malformed_items_never_get_boundary_permission(item):
    rec = dict(job("review", "claude"), item=item)
    assert not any("--begin-task" in s for s in ephemeral.attended_settings(rec, unattended=False)["permissions"]["allow"])
    rec["harness"] = "codex"
    assert "--begin-task" not in ephemeral.codex_job_rules(rec, unattended=False)
