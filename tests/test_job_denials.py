"""A job's report says who refused a call: kind, source and, if the harness names
it, the rule. Made-up transcripts only, and never a word of the command."""
import json
import os

import pytest

from shantytown import ephemeral as eph, job_denials
from shantytown.events import FilesEvents
from shantytown.stats import _claude_project_dir
from test_ephemeral import NOW, _rec

COMMAND_TEXT = "made-up command text"
RULE = "Bash(gh api:*)"


def _line(call="toolu_1", *, decision="reject", kind="permission-rule", **more):
    """A tool result line as Claude Code writes it, with a command in every free text."""
    line = {"type": "user", "uuid": f"u-{call}", "toolUseResult": f"Error: {COMMAND_TEXT}",
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call, "is_error": decision == "reject",
                 "content": f"Permission to use Bash with command {COMMAND_TEXT} has been denied."}]},
            "permissionDecision": {"decision": decision, "source": "config",
                                   "reasonType": "rule", "ruleSource": "localSettings", **more}}
    if kind is not None and decision == "reject":
        line["toolDenialKind"] = kind
    return line


def _write(home, ws, *lines, session="sess-1"):
    folder = home / ".claude" / "projects" / _claude_project_dir(str(ws))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.jsonl"
    path.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines))
    return path


@pytest.fixture
def collect(tmp_path):
    ws = tmp_path / "ws" / "eph-task-a1b2c3"

    def run(*lines, harness="claude", **more):
        if lines:
            _write(tmp_path / "home", ws, *lines, **more)
        return job_denials.collect({"name": ws.name, "harness": harness, "workspace": str(ws)},
                                   home=tmp_path / "home")
    return run


def _report(found, cause="report"):
    return job_denials.report_lines({"denials": found, "result": {"cause": cause}})


def test_a_rule_denial_without_an_identifier_says_unknown(collect):
    found = collect(_line())
    assert found["groups"] == [{"kind": "permission-rule", "source": "localSettings",
                                "rule": "unknown", "count": 1}]
    assert "- 1x kind=permission-rule, source=localSettings, rule=unknown" in _report(found)


@pytest.mark.parametrize("named", [
    {"rule": RULE}, {"matched": {"toolName": "Bash", "ruleContent": "gh api:*"}}])
def test_a_rule_the_harness_names_is_reported(collect, named):
    found = collect(_line(**named))
    assert found["groups"][0]["rule"] == RULE
    assert f"rule={RULE}" in _report(found)


@pytest.mark.parametrize("named", [
    {"rule": f"Bash({COMMAND_TEXT})"},                                  # not a rule st writes
    {"rule": RULE + " " + COMMAND_TEXT},
    {"rule": {"toolName": "Bash", "ruleContent": COMMAND_TEXT}},
    {"rule": {"toolName": COMMAND_TEXT, "ruleContent": ["x"]}},
    {"rule": [RULE]}, {"rule": 7},
    {"rule": RULE, "other": "Bash(gh pr merge:*)"}])              # two rules: ambiguous
def test_an_identifier_st_cannot_prove_is_unknown_and_not_copied(collect, named):
    found = collect(_line(**named))
    assert found["groups"][0]["rule"] == "unknown"
    assert COMMAND_TEXT not in json.dumps(found) + _report(found)


@pytest.mark.parametrize("bad", [COMMAND_TEXT, "rm -rf x", "a" * 33, "", {"x": COMMAND_TEXT}, 3])
def test_a_label_that_is_not_a_harness_label_is_unknown(collect, bad):
    found = collect(_line(kind=bad, reasonType=bad, ruleSource=bad, source=bad))
    assert found["groups"] == [{"kind": "unknown", "source": "unknown", "rule": "unknown",
                                "count": 1}]


def test_nothing_of_the_command_reaches_the_record_or_the_report(collect):
    found = collect(_line(decision_reason=COMMAND_TEXT, message=COMMAND_TEXT))
    assert found["count"] == 1
    assert COMMAND_TEXT not in json.dumps(found) + _report(found)


def test_other_kinds_are_told_apart_and_equal_ones_are_grouped(collect):
    hook = _line("toolu_3", kind=None, reasonType="hook", ruleSource=None, source="hook")
    found = collect(_line("toolu_1"), _line("toolu_2"), hook)
    assert [(g["count"], g["kind"], g["source"]) for g in found["groups"]] == [
        (2, "permission-rule", "localSettings"), (1, "hook", "hook")]


def test_allowed_calls_only_is_a_known_zero_and_adds_nothing_to_the_report(collect):
    found = collect(_line(decision="accept"))
    assert (found["state"], found["count"]) == ("known", 0)
    assert _report(found) == ""


def test_the_field_names_inside_a_command_or_its_output_are_not_a_denial(collect):
    quoted = _line(decision="accept")
    quoted["message"]["content"][0]["content"] = json.dumps(_line())
    quoted["toolUseResult"] = {"toolDenialKind": "permission-rule",
                               "permissionDecision": {"decision": "reject"}}
    assert collect(quoted)["count"] == 0


def test_a_resumed_session_counts_a_carried_denial_once(collect):
    collect(_line())
    assert collect(_line(), _line("toolu_2"), session="sess-2")["count"] == 2


def test_what_st_cannot_read_is_unknown_never_none(collect):
    assert _report(collect()).startswith("Denied calls: UNKNOWN (no transcript")
    cut = json.dumps(_line())[:-9]
    assert "unreadable" in _report(collect(cut))
    old = {k: v for k, v in _line().items() if k not in ("permissionDecision", "toolDenialKind")}
    assert "records no permission decisions" in _report(collect(old))


def test_a_truncated_line_beside_a_readable_denial_says_the_count_may_be_low(collect):
    found = collect(_line(), json.dumps(_line("toolu_2"))[:-9])
    assert (found["state"], found["count"]) == ("partial", 1)
    assert "1 or more" in _report(found)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_session_does_not_hide_another_ones_denial(collect, tmp_path):
    collect(_line())
    path = _write(tmp_path / "home", tmp_path / "ws" / "eph-task-a1b2c3", _line("toolu_2"),
                  session="sess-2")
    path.chmod(0)
    assert (collect()["state"], collect()["count"]) == ("partial", 1)


def test_the_listed_groups_are_bounded_and_the_rest_is_counted(collect):
    kinds = [f"kind-{chr(97 + n)}" for n in range(job_denials.MAX_GROUPS + 2)]
    found = collect(*(_line(f"toolu_{k}", kind=k) for k in kinds))
    assert (len(found["groups"]), found["groups_omitted"]) == (job_denials.MAX_GROUPS, 2)
    assert "2 more kinds of denial not listed" in _report(found)


def test_another_harness_is_unsupported_and_a_job_that_never_ran_is_silent(collect):
    assert collect(_line(), harness="codex") == {"state": "unsupported"}
    assert _report({"state": "unsupported"}) == ""
    unknown = {"state": "unknown", "reason": "no transcript found"}
    assert _report(unknown, cause="launch failed") == ""
    assert _report(unknown, cause="timeout") != ""


def _end(root, rec, cause="report"):
    bodies = []
    eph.finish(root, rec["name"], "blocked", "stopped at a refusal", cause,
               persist_event=FilesEvents(root / "events").persist,
               comment=lambda item, body: bodies.append(body),
               create_evidence=lambda record, body: bodies.append(body) or "run-1",
               schedule_teardown=lambda name: None, now=NOW)
    return bodies


@pytest.mark.parametrize("cause", ["report", "timeout"])
def test_the_denial_reaches_the_full_report_of_every_ending(tmp_path, monkeypatch, cause):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    rec = _rec(tmp_path, harness="claude", workspace=str(tmp_path / "ws"))
    eph.write(tmp_path, rec)
    _write(tmp_path / "home", tmp_path / "ws", _line())
    bodies = _end(tmp_path, rec, cause)
    assert "kind=permission-rule, source=localSettings, rule=unknown" in bodies[0]
    assert COMMAND_TEXT not in "".join(bodies)
    assert COMMAND_TEXT not in json.dumps(eph.read(tmp_path, rec["name"]))


def test_a_reader_that_fails_never_stops_the_ending(tmp_path, monkeypatch):
    def boom(rec, **_):
        raise RuntimeError(COMMAND_TEXT)
    monkeypatch.setattr(job_denials, "collect", boom)
    rec = _rec(tmp_path, harness="claude", workspace=str(tmp_path / "ws"))
    eph.write(tmp_path, rec)
    bodies = _end(tmp_path, rec)
    assert "Denied calls: UNKNOWN" in bodies[0] and COMMAND_TEXT not in "".join(bodies)
    assert eph.read(tmp_path, rec["name"])["result"]["verdict"] == "blocked"


def test_the_deny_rules_a_job_gets_can_all_be_named():
    job = {"job": "task", "harness": "claude"}
    assert set(eph._task_deny(job)) <= job_denials.st_deny_rules()
    assert set(eph._DENY) <= job_denials.st_deny_rules()
