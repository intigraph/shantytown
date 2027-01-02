"""A job's report says who refused a call: kind and source, and that the rule is
unknown. Made-up transcripts only, and never a word of the command."""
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
    {"rule": RULE},                                       # equals a rule st writes
    {"reason": "Write"}, {"toolName": "Write"},           # a bare tool name is one too
    {"matched": {"toolName": "Bash", "ruleContent": "gh api:*"}},
    {"rule": {"toolName": "Write"}},
    {"rule": RULE, "other": "Bash(gh pr merge:*)"},
    {"rule": f"Bash({COMMAND_TEXT})"}, {"rule": [RULE]}, {"rule": 7}])
def test_no_undocumented_field_is_taken_for_the_rule(collect, named):
    found = collect(_line(**named))
    assert found["groups"] == [{"kind": "permission-rule", "source": "localSettings",
                                "rule": "unknown", "count": 1}]
    assert "rule=unknown" in _report(found)
    for text in (COMMAND_TEXT, RULE, "Write"):
        assert text not in json.dumps(found) + _report(found)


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


@pytest.mark.parametrize("decision", [
    "deny", "Reject", "cancelled", "", None, 3, ["reject"], {"decision": "reject"}, COMMAND_TEXT])
def test_an_unfamiliar_decision_without_a_kind_is_never_no_denials(collect, decision):
    found = collect(_line(decision="accept"), _line("toolu_2", decision=decision, kind=None))
    assert found["state"] == "unknown"
    assert _report(found).startswith("Denied calls: UNKNOWN (")
    assert "does not recognise" in _report(found)
    assert COMMAND_TEXT not in json.dumps(found) + _report(found)


@pytest.mark.parametrize("value", [None, {}, [], "reject", COMMAND_TEXT, {"source": "config"}])
def test_a_decision_record_in_another_shape_is_not_no_denials(collect, value):
    odd = _line("toolu_2", kind=None)
    odd["permissionDecision"] = value
    found = collect(_line(decision="accept"), odd)
    assert found["state"] == "unknown" and "does not recognise" in _report(found)
    assert COMMAND_TEXT not in json.dumps(found) + _report(found)


def test_a_known_denial_stays_beside_an_unfamiliar_decision(collect):
    found = collect(_line(decision="accept"), _line("toolu_2"),
                    _line("toolu_3", decision="deny", kind=None, message=COMMAND_TEXT))
    assert (found["state"], found["count"]) == ("partial", 1)
    report = _report(found)
    assert "harness: 1 or more" in report and "Coverage is incomplete" in report
    assert "- 1x kind=permission-rule, source=localSettings, rule=unknown" in report
    assert "does not recognise" in report
    assert COMMAND_TEXT not in json.dumps(found) + report


def test_every_reason_for_incomplete_coverage_is_named(collect):
    odd, cut = _line("toolu_2", decision="deny", kind=None), json.dumps(_line("toolu_3"))[:-9]
    for lines, state in (((odd, cut), "unknown"), ((_line(), odd, cut), "partial")):
        found = collect(*lines)
        assert found["state"] == state
        assert "does not recognise" in _report(found) and "unreadable" in _report(found)


def test_a_denial_kind_counts_whatever_the_decision_word_is(collect):
    odd = _line(decision="deny", kind=None)
    odd["toolDenialKind"] = "permission-rule"
    assert (collect(odd)["state"], collect(odd)["count"]) == ("known", 1)


@pytest.mark.parametrize("extra", [{}, {"reasonType": None, "ruleSource": None}])
def test_recognised_decisions_leave_no_note_on_coverage(collect, extra):
    found = collect(_line(decision="accept", **extra), _line("toolu_2", kind=None))
    assert (found["state"], found["count"]) == ("known", 1)
    assert "incomplete" not in _report(found) and "or more" not in _report(found)


def test_a_denial_without_a_call_id_is_still_counted(collect):
    bare = _line()
    del bare["message"], bare["uuid"]
    assert collect(bare, bare)["count"] == 2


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


@pytest.mark.parametrize("cut", [True, False])
def test_an_interrupted_last_result_is_not_no_denials(collect, tmp_path, cut):
    """Cut before its decision, the line holds no word that marks a denial."""
    whole = json.dumps({k: v for k, v in _line("toolu_2").items() if k != "toolDenialKind"})
    last = whole[:whole.index('"permissionDecision"') - 2] if cut else whole
    path = _write(tmp_path / "home", tmp_path / "ws" / "eph-task-a1b2c3",
                  _line(decision="accept"), last)
    path.write_text(path.read_text().rstrip("\n"))
    found = collect()
    if not cut:             # only the newline is missing: the denial is readable
        assert (found["state"], found["count"]) == ("known", 1)
    else:
        assert found["state"] == "unknown" and "unreadable" in _report(found)


def _cut(line, word):
    text = json.dumps(line)
    return text[:text.index(word)]


@pytest.mark.parametrize("bad", [
    _cut(_line("toolu_2"), '"message"'),            # a refusal cut before every telling word
    _cut(_line("toolu_2"), '"permissionDecision"'),  # cut after the result, then a newline
    '{"type": "user", "uu', '"permission-rule"}', "\x00\x00", "[" * 100_000,
    "null", "3", '"text"', "[]"])                   # JSON, but no transcript record
@pytest.mark.parametrize("last", [True, False])
def test_a_malformed_line_anywhere_is_a_gap_whatever_words_it_holds(collect, bad, last):
    accepted = _line(decision="accept")
    for first, state in ((accepted, "unknown"), (_line(), "partial")):
        found = collect(first, bad) if last else collect(bad, first)
        assert found["state"] == state and "unreadable" in _report(found)
        assert found.get("count", 0) == (state == "partial")
        assert COMMAND_TEXT not in json.dumps(found) + _report(found)


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_lines_and_records_that_are_no_result_are_not_gaps(collect, blank):
    found = collect({"type": "mode"}, blank, {"type": "user", "message": {"content": "hi"}},
                    {"type": "assistant", "message": None}, _line(decision="accept"), blank)
    assert (found["state"], found["count"]) == ("known", 0)
    assert _report(found) == ""


def _undecided(call="toolu_9"):
    return {k: v for k, v in _line(call).items()
            if k not in ("permissionDecision", "toolDenialKind")}


@pytest.mark.parametrize("undecided_first", [True, False])
def test_a_result_without_a_decision_beside_decided_ones_is_a_gap(collect, undecided_first):
    for other, state in ((_line(decision="accept"), "unknown"), (_line(), "partial")):
        pair = [_undecided(), other] if undecided_first else [other, _undecided()]
        found = collect(*pair)
        assert found["state"] == state
        assert "without a permission decision" in _report(found)
        assert COMMAND_TEXT not in json.dumps(found) + _report(found)


def test_a_result_without_decision_or_call_id_is_a_gap(collect):
    bare = _undecided()
    del bare["message"]["content"][0]["tool_use_id"]
    assert collect(_line(decision="accept"), bare)["state"] == "unknown"


def test_one_decision_does_not_cover_a_second_result_on_its_line(collect):
    double = _line(decision="accept")
    double["message"]["content"] += _undecided()["message"]["content"]
    assert "without a permission decision" in _report(collect(double))


def test_a_copy_of_a_decided_result_is_not_a_gap(collect):
    """The harness repeats results in its request records, and there without decisions."""
    copies = {"type": "api-request-blob", "message": {"role": "user", "content": [
        *_undecided("toolu_1")["message"]["content"],
        *_undecided("toolu_2")["message"]["content"]]}}
    found = collect(copies, _line("toolu_1", decision="accept"), _line("toolu_2"), copies)
    assert (found["state"], found["count"]) == ("known", 1)
    assert collect(_undecided("toolu_1"), session="sess-2")["state"] == "known"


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
