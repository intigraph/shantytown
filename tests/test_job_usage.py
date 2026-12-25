"""za4f.2 c5: the ephemeral ledger records harness session id, model and token
usage per job, at report and at forced teardown; unreadable is UNKNOWN, not 0."""
import json
import os
import time

import pytest

from shantytown import ephemeral as eph, job_usage
from shantytown.stats import _claude_project_dir


def _codex_rollout(state, name, ws, sid="01a2-sess", model="gpt-test", total=150):
    path = state / "shantytown" / "codex" / name / "sessions" / "2026" / "11" / "22" / f"rollout-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "session_meta", "payload": {"id": sid, "cwd": str(ws)}},
        {"type": "turn_context", "payload": {"model": model, "cwd": str(ws)}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 50,
            "reasoning_output_tokens": 0, "total_tokens": total}}}},
    ]
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return path


def test_codex_job_usage_is_read_from_its_own_rollout(tmp_path):
    ws = tmp_path / "ws" / "eph-task-a1b2c3"
    _codex_rollout(tmp_path / "state", "eph-task-a1b2c3", ws)
    _codex_rollout(tmp_path / "state", "eph-task-a1b2c3", tmp_path / "elsewhere", sid="other")
    got = job_usage.collect({"name": "eph-task-a1b2c3", "harness": "codex", "workspace": str(ws)},
                            home=tmp_path / "home", state_base=tmp_path / "state", now=1.0)
    assert got["state"] == "known"
    assert [s["id"] for s in got["sessions"]] == ["01a2-sess"]   # other cwd excluded
    assert got["sessions"][0]["model"] == "gpt-test"
    assert got["totals"]["input_tokens"] == 100 and got["totals"]["cached_input_tokens"] == 40
    assert got["totals"]["output_tokens"] == 50 and got["totals"]["total_tokens"] == 150


def test_claude_job_usage_sums_message_deltas(tmp_path):
    ws = tmp_path / "ws" / "eph-review-a1b2c3"
    d = tmp_path / "home" / ".claude" / "projects" / _claude_project_dir(str(ws))
    d.mkdir(parents=True)
    msg = lambda i, o: {"message": {"model": "claude-test", "usage": {
        "input_tokens": i, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5,
        "output_tokens": o}}}
    (d / "sess-1.jsonl").write_text(json.dumps(msg(3, 7)) + "\n" + json.dumps(msg(2, 1)) + "\n")
    got = job_usage.collect({"name": "eph-review-a1b2c3", "harness": "claude", "workspace": str(ws)},
                            home=tmp_path / "home", state_base=tmp_path / "state")
    assert got["state"] == "known"
    assert got["sessions"] == [{"id": "sess-1", "model": "claude-test", "usage": got["sessions"][0]["usage"]}]
    t = got["totals"]
    assert (t["input_tokens"], t["cached_input_tokens"], t["cache_write_input_tokens"],
            t["output_tokens"]) == (5, 20, 10, 8)


def test_missing_or_usage_free_transcripts_are_unknown_not_zero(tmp_path):
    rec = {"name": "eph-task-a1b2c3", "harness": "codex", "workspace": str(tmp_path / "ws")}
    got = job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state")
    assert got["state"] == "unknown" and "totals" not in got
    path = _codex_rollout(tmp_path / "state", rec["name"], tmp_path / "ws")
    path.write_text(path.read_text().splitlines()[0] + "\n")      # meta only, no usage
    got = job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state")
    assert got["state"] == "unknown" and got["totals"] is None
    assert job_usage.collect(dict(rec, harness="opencode"), home=tmp_path)["state"] == "unknown"


def test_first_result_records_usage_once_and_a_capture_error_never_fails_it(tmp_path, monkeypatch):
    rec = {"name": "eph-task-a1b2c3", "job": "task", "harness": "codex",
           "workspace": str(tmp_path / "ws"), "state": eph.LAUNCHING}
    eph.write(tmp_path, rec)
    calls = []
    monkeypatch.setattr(job_usage, "collect",
                        lambda r, now=None, root=None: calls.append(r["name"]) or {"state": "known", "totals": {"total_tokens": 9}})
    eph.record_result(tmp_path, rec["name"], "done", "ok", "report", time.time())
    assert eph.read(tmp_path, rec["name"])["usage"]["totals"]["total_tokens"] == 9
    eph.record_result(tmp_path, rec["name"], "failed", "late", "timeout", time.time())
    assert calls == [rec["name"]]                                  # second ending keeps the first

    other = dict(rec, name="eph-task-d4e5f6")
    eph.write(tmp_path, other)
    def boom(r, now=None, root=None):
        raise RuntimeError("disk")
    monkeypatch.setattr(job_usage, "collect", boom)
    out = eph.record_result(tmp_path, other["name"], "failed", "x", "timeout", time.time())
    assert out["result"]["verdict"] == "failed"
    assert eph.read(tmp_path, other["name"])["usage"]["state"] == "unknown"


def test_terminal_observations_survive_second_ending(tmp_path, monkeypatch):
    rec = dict(name='eph-task-observed', state=eph.LAUNCHING, turns=3)
    eph.write(tmp_path, rec)
    eph.record_delivery(tmp_path, rec['name'], True, 10)
    monkeypatch.setattr(eph, 'first_commit_at', lambda rec, now: 12)
    monkeypatch.setattr(job_usage, 'collect', lambda rec, now, root=None: {'state': 'unknown'})
    got = eph.record_result(tmp_path, rec['name'], 'done', 'ok', 'report', 20)
    assert got['delivery'] == {'state': 'verified', 'at': 10}
    assert got['first_commit_at'] == 12
    assert got['terminal_turns'] == 4          # 3 completed + the reporting turn
    got = eph.record_result(tmp_path, rec['name'], 'failed', 'late', 'timeout', 30)
    assert got['first_commit_at'] == 12 and got['terminal_turns'] == 4


def test_delivery_failure_and_unobserved_turns(tmp_path):
    rec = dict(name='eph-task-failed', state=eph.LAUNCHING, turns=0)
    eph.write(tmp_path, rec)
    eph.record_delivery(tmp_path, rec['name'], False, 10)
    got = eph.record_result(tmp_path, rec['name'], 'failed', 'no prompt', 'launch failed', 20)
    assert got['delivery']['state'] == 'failed'
    assert got['terminal_turns'] is None and got['first_commit_at'] is None


def test_first_commit_uses_baseline_and_first_parent(tmp_path):
    import subprocess
    def git(*args):
        return subprocess.run(['git', '-C', str(tmp_path), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git('init')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.com')
    git('commit', '--allow-empty', '-m', 'baseline')
    base = git('rev-parse', 'HEAD')
    rec = dict(workspace=str(tmp_path), worktree_base_sha=base, spawned_at=0)
    assert eph.first_commit_at(rec, time.time()+1) is None
    git('commit', '--allow-empty', '-m', 'first')
    stamp = int(git('show', '-s', '--format=%ct', 'HEAD'))
    git('commit', '--allow-empty', '-m', 'second')
    assert eph.first_commit_at(rec, time.time()+1) == stamp
    assert eph.first_commit_at(dict(rec, spawned_at=stamp+1), time.time()+1) is None
    assert eph.first_commit_at(dict(rec, worktree_base_sha='missing'), time.time()+1) is None


# --- aegis-n27d.8.1: codex jobs write rollouts into their own CODEX_HOME -------

def _job_home_rollout(root, name, ws, sid="01a3-job", turns=2, total=900, usage=True):
    path = (root / "settings" / "codex" / f"agent-{name}" / "sessions" / "2026" / "12" / "09"
            / f"rollout-{sid}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session_meta", "payload": {"id": sid, "cwd": str(ws)}}]
    lines += [{"type": "turn_context", "payload": {"model": "gpt-job", "cwd": str(ws)}}] * turns
    if usage:
        lines.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 800, "cached_input_tokens": 700, "output_tokens": 100,
            "reasoning_output_tokens": 0, "total_tokens": total}}}})
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return path


def test_codex_job_usage_is_read_from_the_jobs_own_codex_home(tmp_path):
    root, ws = tmp_path / "root", tmp_path / "ws" / "eph-task-c0ffee"
    rec = {"name": "eph-task-c0ffee", "harness": "codex", "workspace": str(ws)}
    _job_home_rollout(root, rec["name"], ws, turns=3)
    # Before: the durable XDG store alone has nothing, which was every codex job.
    assert job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state")["state"] == "unknown"
    got = job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state", root=root)
    assert got["state"] == "known" and got["totals"]["total_tokens"] == 900
    assert got["sessions"][0]["model"] == "gpt-job" and got["sessions"][0]["turns"] == 3
    assert got["turns"] == 3


def test_a_rollout_reachable_from_both_homes_is_counted_once(tmp_path):
    root, ws = tmp_path / "root", tmp_path / "ws" / "eph-task-c0ffee"
    rec = {"name": "eph-task-c0ffee", "harness": "codex", "workspace": str(ws)}
    real = _job_home_rollout(root, rec["name"], ws)
    link = tmp_path / "state" / "shantytown" / "codex" / rec["name"] / "sessions"
    link.parent.mkdir(parents=True)
    link.symlink_to(real.parents[3])
    got = job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state", root=root)
    assert len(got["sessions"]) == 1 and got["totals"]["total_tokens"] == 900


def test_transcript_turns_are_unknown_unless_every_session_counted(tmp_path):
    root, ws = tmp_path / "root", tmp_path / "ws" / "eph-task-c0ffee"
    rec = {"name": "eph-task-c0ffee", "harness": "codex", "workspace": str(ws)}
    _job_home_rollout(root, rec["name"], ws, sid="a", turns=2)
    _job_home_rollout(root, rec["name"], ws, sid="b", turns=0)
    got = job_usage.collect(rec, home=tmp_path, state_base=tmp_path / "state", root=root)
    assert got["turns"] is None                                   # never a partial sum


def test_terminal_turns_fall_back_to_the_transcript_only_when_the_hook_never_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(eph, "first_commit_at", lambda rec, now: None)
    monkeypatch.setattr(job_usage, "collect", lambda rec, now=None, root=None: {"state": "known", "turns": 4})
    eph.write(tmp_path, dict(name="eph-task-hookless", state=eph.LAUNCHING, turns=0))
    got = eph.record_result(tmp_path, "eph-task-hookless", "failed", "late", "timeout", 20)
    assert (got["terminal_turns"], got["terminal_turns_source"]) == (4, "transcript")
    eph.write(tmp_path, dict(name="eph-task-hooked", state=eph.LAUNCHING, turns=6))
    got = eph.record_result(tmp_path, "eph-task-hooked", "done", "ok", "report", 20)
    assert (got["terminal_turns"], got["terminal_turns_source"]) == (7, "stop_hook")   # 6 + reporting turn
    monkeypatch.setattr(job_usage, "collect", lambda rec, now=None, root=None: {"state": "unknown"})
    eph.write(tmp_path, dict(name="eph-task-blind", state=eph.LAUNCHING, turns=0))
    got = eph.record_result(tmp_path, "eph-task-blind", "failed", "late", "timeout", 20)
    assert (got["terminal_turns"], got["terminal_turns_source"]) == (None, None)


def test_record_result_passes_the_ledger_root_to_usage_capture(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(eph, "first_commit_at", lambda rec, now: None)
    monkeypatch.setattr(job_usage, "collect",
                        lambda rec, now=None, root=None: seen.setdefault("root", root) and {"state": "unknown"})
    eph.write(tmp_path, dict(name="eph-task-rooted", state=eph.LAUNCHING))
    eph.record_result(tmp_path, "eph-task-rooted", "done", "ok", "report", 20)
    assert seen["root"] == tmp_path


def test_a_single_turn_job_that_reports_counts_its_reporting_turn(tmp_path, monkeypatch):
    """n27d.8.1.1: codex usually works in ONE turn and reports from inside it.
    The turn's Stop arrives after the result, when on_stop ignores the job, so
    the completed-turn counter stays 0. Measured: 244 of 267 codex jobs."""
    monkeypatch.setattr(eph, "first_commit_at", lambda rec, now: None)
    monkeypatch.setattr(job_usage, "collect", lambda rec, now=None, root=None: {"state": "unknown"})
    name = "eph-task-oneturn"
    eph.write(tmp_path, dict(name=name, state=eph.LIVE, turns=0, deadline=None,
                             max_turns=40, max_context_k=500))
    got = eph.record_result(tmp_path, name, "done", "ok", "report", 20)   # inside turn 1
    assert eph.on_stop(tmp_path, name, None, 21) == ""                   # turn 1 ends: ignored
    assert eph.read(tmp_path, name)["turns"] == 0                        # before: recorded 0
    assert (got["terminal_turns"], got["terminal_turns_source"]) == (1, "stop_hook")


def test_endings_outside_a_report_do_not_invent_a_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(eph, "first_commit_at", lambda rec, now: None)
    monkeypatch.setattr(job_usage, "collect", lambda rec, now=None, root=None: {"state": "unknown"})
    for i, cause in enumerate(("timeout", "launch failed", "turn budget")):
        name = f"eph-task-end{i}"
        eph.write(tmp_path, dict(name=name, state=eph.LIVE, turns=0))
        got = eph.record_result(tmp_path, name, "failed", "x", cause, 20)
        assert (got["terminal_turns"], got["terminal_turns_source"]) == (None, None)
    eph.write(tmp_path, dict(name="eph-task-end9", state=eph.LIVE, turns=7))
    got = eph.record_result(tmp_path, "eph-task-end9", "failed", "x", "timeout", 20)
    assert (got["terminal_turns"], got["terminal_turns_source"]) == (7, "stop_hook")


def test_live_codex_list_includes_first_turn_without_changing_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    rec = dict(name="eph-task-example", harness="codex", workspace="/work", turns=0,
               job="task", state=eph.LIVE, max_turns=40, deadline=None, item="example")
    def listed():
        return eph.listing(tmp_path, [rec])[0]
    _job_home_rollout(tmp_path, rec["name"], "/other", sid="foreign")
    assert listed()["turns"] is None
    assert "turn UNKNOWN/40" in eph.render([listed()], 0)[0]
    path = _job_home_rollout(tmp_path, rec["name"], "/work", turns=0, usage=False)
    with path.open("a") as stream:
        stream.write(json.dumps({"type": "event_msg", "payload": {
            "type": "task_started", "turn_id": "first"}}) + "\n")
    assert "turn 1/40" in eph.render([listed()], 0)[0]
    _job_home_rollout(tmp_path, rec["name"], "/work", turns=2, usage=False)
    assert listed()["turns"] == 2
    assert rec["turns"] == 0


def _assistant(mid, usage, kind="text"):
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "model": "claude-test", "content": [{"type": kind}], "usage": usage}}) + "\n"


def test_claude_job_usage_counts_each_message_once_and_names_its_counting(tmp_path):
    from shantytown.harness import USAGE_COUNTING_VERSION
    ws = tmp_path / "ws" / "eph-task-a1b2c3"
    d = tmp_path / "home" / ".claude" / "projects" / _claude_project_dir(str(ws))
    d.mkdir(parents=True)
    u = {"input_tokens": 1, "cache_read_input_tokens": 10, "output_tokens": 4}
    (d / "sess-1.jsonl").write_text(_assistant("msg_a", u, "thinking")
                                    + _assistant("msg_a", u, "tool_use")
                                    + _assistant("msg_b", u))
    got = job_usage.collect({"name": "eph-task-a1b2c3", "harness": "claude", "workspace": str(ws)},
                            home=tmp_path / "home", state_base=tmp_path / "state")
    assert got["counting_version"] == USAGE_COUNTING_VERSION == 2
    assert got["totals"]["total_tokens"] == 2 * 15


def test_a_resumed_claude_session_does_not_recount_the_carried_messages(tmp_path):
    ws = tmp_path / "ws" / "eph-task-a1b2c3"
    d = tmp_path / "home" / ".claude" / "projects" / _claude_project_dir(str(ws))
    d.mkdir(parents=True)
    u = {"input_tokens": 1, "output_tokens": 4}
    first, resumed = d / "zz-first.jsonl", d / "aa-resumed.jsonl"
    first.write_text(_assistant("msg_a", u) + _assistant("msg_b", u))
    resumed.write_text(_assistant("msg_a", u) + _assistant("msg_b", u) + _assistant("msg_c", u))
    os.utime(first, (1_000, 1_000))
    os.utime(resumed, (2_000, 2_000))
    rec = {"name": "eph-task-a1b2c3", "harness": "claude", "workspace": str(ws)}
    got = job_usage.collect(rec, home=tmp_path / "home", state_base=tmp_path / "state")
    assert got["state"] == "known"
    assert got["totals"]["total_tokens"] == 3 * 5
    by_id = {s["id"]: s["usage"]["total_tokens"] for s in got["sessions"]}
    assert by_id == {"zz-first": 10, "aa-resumed": 5}
    # A copy holding only carried messages observed usage: zero, not UNKNOWN.
    resumed.write_text(_assistant("msg_a", u))
    got = job_usage.collect(rec, home=tmp_path / "home", state_base=tmp_path / "state")
    assert got["state"] == "known" and got["totals"]["total_tokens"] == 10


def test_a_message_tied_to_its_request_id_only_in_a_later_file_counts_once(tmp_path):
    """The older transcript names msg_a's lines by request id alone; the
    resumed one carries the message with both ids. One message, one count."""
    ws = tmp_path / "ws" / "eph-task-a1b2c3"
    d = tmp_path / "home" / ".claude" / "projects" / _claude_project_dir(str(ws))
    d.mkdir(parents=True)
    u = {"input_tokens": 1, "output_tokens": 4}
    first, resumed = d / "first.jsonl", d / "resumed.jsonl"
    first.write_text(json.dumps({"type": "assistant", "requestId": "req_a",
                                 "message": {"content": [], "usage": u}}) + "\n")
    resumed.write_text(json.dumps({"type": "assistant", "requestId": "req_a",
                                   "message": {"id": "msg_a", "content": [], "usage": u}}) + "\n"
                       + _assistant("msg_b", u))
    os.utime(first, (1_000, 1_000))
    os.utime(resumed, (2_000, 2_000))
    rec = {"name": "eph-task-a1b2c3", "harness": "claude", "workspace": str(ws)}
    got = job_usage.collect(rec, home=tmp_path / "home", state_base=tmp_path / "state")
    assert got["totals"]["total_tokens"] == 2 * 5
    by_id = {s["id"]: s["usage"]["total_tokens"] for s in got["sessions"]}
    assert by_id == {"first": 5, "resumed": 5}


@pytest.mark.parametrize("rec, version", [
    ({"harness": "claude", "usage": {"state": "known"}}, 1),
    ({"harness": "claude", "usage": {"state": "known", "counting_version": 2}}, 2),
    ({"harness": "codex", "usage": {"state": "known"}}, 2),
    ({"usage": {"state": "known", "harness": "claude"}}, 1),
    ({"harness": "claude"}, None),
])
def test_counting_version_reads_unversioned_claude_records_as_version_one(rec, version):
    assert job_usage.counting_version(rec) == version
    assert job_usage.comparable_totals(rec) is (version == 2)
