"""[[doctor.local_checks]]: host-declared status commands shown when they fail.

Each check here is shown saying no as well as yes: a failing script must
produce a row, a timeout and a missing command must too, and a check the
anchor's budget cut short must read UNKNOWN rather than passing.
"""
from __future__ import annotations

import json
import sys
import time

import pytest

from shantytown import cli, config, local_checks


def _write(root, text: str):
    root.mkdir(parents=True, exist_ok=True)
    (root / config.CONFIG_NAME).write_text(text)
    return root


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _check_toml(name: str, command: list[str], extra: str = "") -> str:
    return (f'[[doctor.local_checks]]\nname = "{name}"\n'
            f"command = {json.dumps(command)}\n{extra}")


# --- config load ------------------------------------------------------------

def test_absent_table_declares_no_checks(tmp_path):
    assert config.load(tmp_path).local_checks == ()
    _write(tmp_path, "[startup]\nmode = \"lite\"\n")
    assert config.load(tmp_path).local_checks == ()


def test_a_declared_check_parses_with_defaults(tmp_path):
    _write(tmp_path, _check_toml("nightly-publish", ["/bin/true", "--x"], 'hint = "see the log"\n'))
    (check,) = config.load(tmp_path).local_checks
    assert check == local_checks.LocalCheck(
        "nightly-publish", ("/bin/true", "--x"), local_checks.TIMEOUT_DEFAULT, "see the log")


@pytest.mark.parametrize("body", [
    '[doctor]\nchecks = []\n',                                         # unknown [doctor] key
    '[doctor]\nlocal_checks = "x"\n',                                  # not an array
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\nshell = true\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = "/bin/true; rm -rf x"\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = []\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = [""]\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true", 3]\n',
    '[[doctor.local_checks]]\ncommand = ["/bin/true"]\n',             # no name
    '[[doctor.local_checks]]\nname = "bad name!"\ncommand = ["/bin/true"]\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\ntimeout = 61\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\ntimeout = 0\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\ntimeout = true\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\nhint = 3\n',
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/true"]\n'
    '[[doctor.local_checks]]\nname = "a"\ncommand = ["/bin/false"]\n',  # duplicate name
])
def test_a_malformed_table_is_refused_at_load(tmp_path, body):
    _write(tmp_path, body)
    with pytest.raises(config.ConfigError, match="doctor"):
        config.load(tmp_path)


# --- running ----------------------------------------------------------------

def test_exit_zero_passes():
    r = local_checks.run_one(local_checks.LocalCheck("ok", tuple(_py("print('fine')"))))
    assert (r.state, r.status, r.line) == (local_checks.PASS, "exit 0", "fine")


def test_exit_one_fails_with_status_and_first_line():
    r = local_checks.run_one(local_checks.LocalCheck(
        "pub", tuple(_py("import sys; print(); print('stale: 3 days'); print('more'); sys.exit(1)"))))
    assert (r.state, r.status, r.line) == (local_checks.FAIL, "exit 1", "stale: 3 days")


def test_a_timeout_fails():
    r = local_checks.run_one(local_checks.LocalCheck(
        "slow", tuple(_py("import time; time.sleep(30)")), timeout=0.5))
    assert r.state == local_checks.FAIL
    assert r.status == "timed out after 0.5s"


def test_a_grandchild_holding_output_does_not_outlast_the_timeout():
    # The check exits at once but leaves a grandchild with its stdout open: a
    # pipe would block the read until the grandchild ends, holding the anchor.
    spawn = ("import subprocess, sys; "
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
             "print('left a sleeper'); sys.exit(1)")
    started = time.monotonic()
    r = local_checks.run_one(local_checks.LocalCheck("orphan", tuple(_py(spawn)), timeout=5))
    assert time.monotonic() - started < 4
    assert (r.state, r.status, r.line) == (local_checks.FAIL, "exit 1", "left a sleeper")


def test_a_hung_group_is_killed_whole_at_the_timeout():
    spawn = ("import subprocess, sys, time; "
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
             "time.sleep(30)")
    started = time.monotonic()
    r = local_checks.run_one(local_checks.LocalCheck("hung", tuple(_py(spawn)), timeout=0.5))
    assert time.monotonic() - started < 4
    assert r.state == local_checks.FAIL


def test_a_missing_command_fails(tmp_path):
    r = local_checks.run_one(local_checks.LocalCheck("gone", (str(tmp_path / "no-such-tool"),)))
    assert (r.state, r.status) == (local_checks.FAIL, "command not found")


def test_a_budget_that_runs_out_is_unknown_never_passing():
    slow = local_checks.LocalCheck("slow", tuple(_py("import time; time.sleep(30)")), timeout=10)
    later = local_checks.LocalCheck("later", tuple(_py("pass")))
    first, second = local_checks.run_all([slow, later], budget=0.5)
    assert first.state == local_checks.UNKNOWN
    assert second.state == local_checks.UNKNOWN
    assert local_checks.anchor_lines([first, second]) == [
        "LOCAL CHECK UNKNOWN: slow: time budget spent before it finished",
        "LOCAL CHECK UNKNOWN: later: not run: time budget spent",
    ]


def test_output_is_untrusted_text():
    hostile = "\x1b[2J\x1b]0;title\x07red\u202eflip\r" + "x" * 500
    r = local_checks.run_one(local_checks.LocalCheck(
        "loud", tuple(_py(f"import sys; sys.stdout.write({hostile!r}); sys.exit(2)"))))
    assert r.state == local_checks.FAIL
    assert not any(ord(ch) < 32 or ord(ch) == 0x7f or ch == "\u202e" for ch in r.line)
    assert len(r.line) <= local_checks.OUTPUT_CAP
    assert r.line.startswith("[2J]0;titleredflip")


# --- rendering through the doctor and the anchor ----------------------------

def test_doctor_with_no_table_prints_nothing_and_keeps_its_code(tmp_path, capsys):
    assert cli._doctor_local_checks(tmp_path, 0) == 0
    assert cli._doctor_local_checks(tmp_path, 2) == 2
    assert capsys.readouterr().out == ""


def test_doctor_passing_check_prints_no_row(tmp_path, capsys):
    _write(tmp_path, _check_toml("nightly-publish", _py("pass")))
    assert cli._doctor_local_checks(tmp_path, 0) == 0
    out = capsys.readouterr().out
    assert "nightly-publish" not in out
    assert "1 of 1 passing" in out


def test_doctor_failing_check_prints_one_row_naming_it(tmp_path, capsys):
    _write(tmp_path, _check_toml("nightly-publish", _py("import sys; print('stale'); sys.exit(1)"),
                                 'hint = "read the log"\n')
           + _check_toml("backup", _py("pass")))
    assert cli._doctor_local_checks(tmp_path, 0) == 1
    rows = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  !")]
    assert rows == ["  ! nightly-publish: exit 1: stale (hint: read the log)"]


def test_doctor_reports_a_refused_table_as_could_not_tell(tmp_path, capsys):
    _write(tmp_path, '[doctor]\nbogus = 1\n')
    assert cli._doctor_local_checks(tmp_path, 0) == 2
    assert "config refused" in capsys.readouterr().out


def test_anchor_shows_nothing_when_all_pass(tmp_path):
    assert cli._anchor_local_checks(tmp_path) == []
    _write(tmp_path, _check_toml("nightly-publish", _py("pass")))
    assert cli._anchor_local_checks(tmp_path) == []


def test_anchor_shows_one_line_naming_a_failing_check(tmp_path):
    _write(tmp_path, _check_toml("nightly-publish", _py("import sys; print('stale'); sys.exit(1)")))
    assert cli._anchor_local_checks(tmp_path) == [
        "LOCAL CHECK FAILING: nightly-publish: exit 1: stale"]
