"""Unattended jobs run as a protected job UID whose settings the operator
stages; st cannot write them. The root denies st writes for attended jobs
must reach those settings too. Each check here is shown saying no: a staged
copy that lacks any one deny is MISSING, and one that cannot be read is
UNKNOWN, never OK."""
import json
from textwrap import indent

import pytest

from shantytown import ephemeral as eph
from shantytown import unattended_root_deny as urd

ATTENDED = {"name": "eph-task-abc123", "job": "task", "item": "it-1", "harness": "codex",
            "repo": "o/n", "forge": "github"}


def _staged(tmp_path, harness, text=None):
    path = tmp_path / ("settings.json" if harness == "claude" else "job.rules")
    path.write_text(urd.emit(harness) if text is None else text)
    return path


def test_the_required_set_is_what_an_attended_claude_job_gets():
    # The drift test: a deny added to the attended route is required here.
    attended = set(eph._task_deny({"job": "task", "harness": "claude"}))
    assert set(urd.required("claude")) <= attended


def test_the_required_set_is_what_an_attended_codex_job_gets():
    rules = eph.codex_job_rules(ATTENDED, unattended=False)
    for pattern in urd.required("codex"):
        assert eph._codex_forbid(pattern) in rules


@pytest.mark.parametrize("harness", urd.HARNESSES)
def test_the_emitted_file_checks_ok(tmp_path, harness, capsys):
    path = _staged(tmp_path, harness)
    assert urd.check(harness, path) == (urd.OK, [])
    assert urd.main(["check", "--harness", harness, str(path)]) == 0
    assert "unattended root denies: OK" in capsys.readouterr().out


def test_an_operator_file_with_more_rules_still_checks_ok(tmp_path):
    cfg = {"permissions": {"allow": ["Bash(st agent spawn --report:*)"],
                           "deny": ["Bash(gh api:*)", *eph.ROOT_DENY]}}
    assert urd.check("claude", _staged(tmp_path, "claude", json.dumps(cfg)))[0] == urd.OK


@pytest.mark.parametrize("deny", eph.ROOT_DENY)
def test_a_claude_file_lacking_any_one_deny_is_missing(tmp_path, deny):
    cfg = {"permissions": {"deny": [d for d in eph.ROOT_DENY if d != deny]}}
    path = _staged(tmp_path, "claude", json.dumps(cfg))
    assert urd.check("claude", path) == (urd.MISSING, [deny])


@pytest.mark.parametrize("pattern", [list(p) for p in eph.CODEX_ROOT_FORBID])
def test_a_codex_file_lacking_any_one_forbid_is_missing(tmp_path, pattern):
    text = "".join(eph._codex_forbid(p) + "\n" for p in urd.required("codex") if p != pattern)
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, [pattern])


def test_a_codex_allow_rule_is_not_a_forbid(tmp_path):
    text = urd.emit("codex").replace('decision="forbidden"', 'decision="allow"', 1)
    state, missing = urd.check("codex", _staged(tmp_path, "codex", text))
    assert state == urd.MISSING and missing == [urd.required("codex")[0]]


def test_missing_names_each_absent_deny_and_exits_1(tmp_path, capsys):
    path = _staged(tmp_path, "claude", json.dumps({"permissions": {"deny": []}}))
    assert urd.main(["check", "--harness", "claude", str(path)]) == 1
    out = capsys.readouterr().out
    assert f"MISSING ({len(eph.ROOT_DENY)} absent)" in out
    assert "  Bash(sudo:*)" in out


@pytest.mark.parametrize("text", ["not json", "[]", '{"permissions": {}}',
                                  '{"permissions": {"deny": "Bash(sudo:*)"}}'])
def test_a_claude_file_without_a_deny_list_is_unknown(tmp_path, text):
    assert urd.check("claude", _staged(tmp_path, "claude", text))[0] == urd.UNKNOWN


@pytest.mark.parametrize("harness", urd.HARNESSES)
def test_an_unreadable_file_is_unknown_never_ok(tmp_path, harness, capsys):
    # A file private to the job UID reads, to the controller, as an error.
    for path in (tmp_path / "absent", tmp_path):
        assert urd.check(harness, path)[0] == urd.UNKNOWN
    assert urd.main(["check", "--harness", harness, str(tmp_path / "absent")]) == 2
    assert "unattended root denies: UNKNOWN" in capsys.readouterr().out


def test_a_codex_file_with_no_rules_is_missing_not_ok(tmp_path):
    state, missing = urd.check("codex", _staged(tmp_path, "codex", "# empty\n"))
    assert state == urd.MISSING and len(missing) == len(eph.CODEX_ROOT_FORBID)


def test_emit_prints_the_file_to_stage(capsys):
    assert urd.main(["emit", "--harness", "claude"]) == 0
    assert json.loads(capsys.readouterr().out) == {"permissions": {"deny": eph.ROOT_DENY}}


def test_a_commented_out_codex_forbid_is_missing(tmp_path):
    first = urd.required("codex")[0]
    text = urd.emit("codex").replace(eph._codex_forbid(first), "# " + eph._codex_forbid(first), 1)
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, [first])


@pytest.mark.parametrize("prefix", ["#", "# ", "  #", "#\t"])
def test_a_codex_file_with_every_forbid_commented_out_is_not_ok(tmp_path, prefix):
    # The reviewer's reproduction: every rule present as text, none in force.
    text = "".join(prefix + eph._codex_forbid(p) + "\n" for p in urd.required("codex"))
    state, missing = urd.check("codex", _staged(tmp_path, "codex", text))
    assert state == urd.MISSING and missing == urd.required("codex")


def test_a_trailing_comment_after_a_codex_forbid_still_counts(tmp_path):
    text = "".join(eph._codex_forbid(p) + "  # staged by the operator\n"
                   for p in urd.required("codex"))
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.OK, [])


def test_a_codex_forbid_inside_a_string_literal_is_missing(tmp_path):
    first = urd.required("codex")[0]
    rule = eph._codex_forbid(first)
    for wrapped in (f"note = \'{rule}\'", f'note = """\n{rule}\n"""'):
        text = urd.emit("codex").replace(rule, wrapped, 1)
        assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, [first])


def test_a_hash_inside_a_string_is_not_a_comment(tmp_path):
    text = 'x = "#"\n' + urd.emit("codex")
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.OK, [])


def test_a_codex_file_with_an_unterminated_string_is_unknown(tmp_path):
    text = 'x = "\n' + urd.emit("codex")
    assert urd.check("codex", _staged(tmp_path, "codex", text))[0] == urd.UNKNOWN


def test_codex_stray_parentheses(tmp_path):
    text = urd.emit("codex") + "((((\n"
    assert urd.check("codex", _staged(tmp_path, "codex", text))[0] == urd.UNKNOWN


@pytest.mark.parametrize("header", ["def unused():", "if False:"], ids=["function", "conditional"])
def test_codex_nested_rules(tmp_path, header):
    text = header + "\n" + indent(urd.emit("codex"), "    ")
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, urd.required("codex"))


def test_codex_nonliteral_argument(tmp_path):
    text = urd.emit("codex").replace("justification=", "justification=reason or ", 1)
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, [urd.required("codex")[0]])


@pytest.mark.parametrize("binding", [
    "def prefix_rule(**kwargs): pass",
    "prefix_rule = None",
    "from rules import noop as prefix_rule",
    "from rules import *",
    "if enabled:\n    prefix_rule = noop",
])
def test_codex_shadowed_prefix_rule_is_unknown(tmp_path, binding):
    text = binding + "\n" + urd.emit("codex")
    assert urd.check("codex", _staged(tmp_path, "codex", text))[0] == urd.UNKNOWN


def test_codex_local_binding_does_not_shadow_module_calls(tmp_path):
    text = "def unused():\n    prefix_rule = None\n" + urd.emit("codex")
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.OK, [])


@pytest.mark.parametrize("argument", [
    "justification=set()",
    "justification=42",
    "justification=None",
    "match=[set()]",
])
def test_codex_invalid_rule_argument(tmp_path, argument):
    first = urd.required("codex")[0]
    rule = eph._codex_forbid(first)
    invalid = rule.split("justification=")[0] + argument + ")"
    text = urd.emit("codex").replace(rule, invalid, 1)
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.MISSING, [first])


def test_codex_justification_is_optional(tmp_path):
    first = eph._codex_forbid(urd.required("codex")[0])
    text = urd.emit("codex").replace(first, first.split(", justification=")[0] + ")", 1)
    assert urd.check("codex", _staged(tmp_path, "codex", text)) == (urd.OK, [])
