from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import launch_health as health


def _fail(root, why="", **flags):
    health.launch_ended(root, SimpleNamespace(_startup_delivered=False, _startup_failure=why, **flags))


def _row(root, reason):
    line, = [l for l in health.metrics(root).splitlines()
             if l.startswith(f'st_launch_failures_in_row{{reason="{reason}"}}')]
    return int(line.split()[-1])


def test_three_failures_for_one_reason_make_a_row_and_a_delivery_ends_it(tmp_path):
    for n in range(1, 4):
        _fail(tmp_path, f"pid {n} has no scope", _pane_scope_unsettled=True)
        assert _row(tmp_path, "pane_scope") == n
    health.launch_ended(tmp_path, SimpleNamespace(_startup_delivered=True))
    assert _row(tmp_path, "pane_scope") == 0
    assert 'st_launch_failures_total{reason="pane_scope"} 3\n' in health.metrics(tmp_path)


def test_another_reason_starts_a_new_row(tmp_path):
    _fail(tmp_path, _pane_scope_unsettled=True)
    _fail(tmp_path, _pane_scope_unsettled=True)
    _fail(tmp_path, _source_unavailable=True)
    assert (_row(tmp_path, "pane_scope"), _row(tmp_path, "source_unavailable")) == (0, 1)


def test_unclassified_failures_are_one_row_only_when_the_cause_agrees(tmp_path):
    _fail(tmp_path, "no settings for eph-task-rex-1")
    _fail(tmp_path, "no settings for eph-task-rex-2")
    assert _row(tmp_path, "other") == 2
    _fail(tmp_path, "workspace is dirty")
    assert _row(tmp_path, "other") == 1


@pytest.mark.parametrize("waiting", [dict(_capacity_wait="16/16"), dict(_admission_busy=True)])
def test_waiting_for_room_neither_extends_nor_ends_a_row(tmp_path, waiting):
    _fail(tmp_path, _pane_scope_unsettled=True)
    _fail(tmp_path, "over cap", **waiting)
    assert _row(tmp_path, "pane_scope") == 1 and _row(tmp_path, "other") == 0


@pytest.mark.parametrize("seconds,settled,outcome", [
    (.02, True, "in_time"), (6.1, True, "late"), (15, False, "timeout")])
def test_scope_waits_are_counted_by_outcome(tmp_path, seconds, settled, outcome):
    health.scope_wait(tmp_path, seconds, settled)
    counted = [l for l in health.metrics(tmp_path).splitlines()
               if l.startswith("st_launch_scope_wait_total") and not l.endswith(" 0")]
    assert counted == [f'st_launch_scope_wait_total{{outcome="{outcome}"}} 1']


def test_an_unreadable_record_is_unknown_and_never_fails_a_launch(tmp_path, capsys):
    assert health.metrics(tmp_path) == ""
    health.scope_wait(tmp_path, 0, True)
    health._path(tmp_path).write_text("{torn")
    _fail(tmp_path, _pane_scope_unsettled=True)
    assert "launch health not recorded" in capsys.readouterr().err
    assert health.metrics(tmp_path) == "# launch health UNKNOWN\n"


def test_alert_rule_fires_at_three_and_names_the_exported_series():
    yaml = pytest.importorskip("yaml")
    alerts = Path(__file__).resolve().parents[1] / "examples/alerts"
    rule, = yaml.safe_load((alerts / "launch-health.yml").read_text())["groups"][0]["rules"]
    assert rule["expr"] == "st_launch_failures_in_row >= 3"
    if not shutil.which("promtool"):
        pytest.skip("promtool unavailable")
    subprocess.run(["promtool", "test", "rules", str(alerts / "launch-health.test.yml")], check=True)
