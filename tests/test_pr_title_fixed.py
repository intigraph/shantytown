"""The drain's local title rule must agree with the CI title step it judges."""
import importlib.util
from pathlib import Path

import pytest

from shantytown import pr_title_fixed as tr

# Built at run time so this file carries no literal tracker ID.
TRACKED = "aegis" + "-zzzz9"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-pr-title.py"


def _script():
    spec = importlib.util.spec_from_file_location("check_pr_title", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("title", [
    "fix(ranking): exclude closed leaves from directive ancestry reads",
    "feat!: drop the old flag", "docs: one", "style: not a release type",
    "fix(census): name the reason (#1421)", "Fix the thing", "fix(ranking):no space",
    f"fix({TRACKED}): tracker id", f"fix: mentions {TRACKED}.7", "fix: two\nlines", "", None,
    "fix: mentions task-abc123",
])
@pytest.mark.parametrize("prefixes", [None, "", "task", "task,Bad!"])
def test_local_title_rule_matches_the_ci_script(monkeypatch, title, prefixes):
    if prefixes is not None:
        monkeypatch.setenv(tr.TRACKER_PREFIXES_ENV, prefixes)
    assert tr.title_ok(title) == _script().valid(title)


@pytest.mark.parametrize("prefixes,tracked_ok,notices", [
    (None, False, 1), ("", False, 1), ("task,Bad!", False, 1), ("task", True, 0)])
def test_the_drain_says_once_that_the_built_in_list_is_in_force(
        monkeypatch, capsys, prefixes, tracked_ok, notices):
    if prefixes is not None:
        monkeypatch.setenv(tr.TRACKER_PREFIXES_ENV, prefixes)
    assert [tr.title_ok(f"fix: mentions {TRACKED}") for _ in range(2)] == [tracked_ok] * 2
    assert capsys.readouterr().err.count("built-in tracker prefix list is in force") == notices


def test_the_drain_reads_the_prefixes_from_the_deployment_file(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text('[env]\nSHANTY_TRACKER_ID_PREFIXES = "task"\n')
    monkeypatch.setenv("SHANTY_ROOT", str(tmp_path))
    assert not tr.title_ok("fix: mentions task-abc123")


def test_a_status_context_failure_is_never_title_only():
    ev = dict(reason="ci-red", repo="o/n", head="a" * 40, failing=["status:combined"])
    assert tr.title_only(ev, {"title": "fix: ok"}, api=lambda p: pytest.fail(p)) == (
        [], "not a check-run failure")


HEAD = "a" * 40


def _api(steps, *, status="completed", job_id=41):
    def api(path):
        if "/check-runs" in path:
            return dict(total_count=1, check_runs=[dict(id=job_id, name="test", head_sha=HEAD,
                                                         status=status)])
        assert path == f"repos/o/n/actions/jobs/{job_id}", path
        return dict(head_sha=HEAD, conclusion="failure",
                    steps=[dict(name=n, conclusion=c) for n, c in steps])
    return api


EV = dict(reason="ci-red", repo="o/n", head=HEAD, failing=["check:test"])
TITLE = [("Conventional squash title", "failure"), ("Install", "skipped")]
REAL = [("Conventional squash title", "success"), ("Test", "failure")]


@pytest.mark.parametrize("title,steps,status,want", [
    ("fix: ok", TITLE, "completed", True),
    ("fix: ok", REAL, "completed", False),           # a real failure behind the fixed title
    ("Not conventional", TITLE, "completed", False), # the title fails again: retitle
    ("fix: ok", REAL, "in_progress", None),          # a running rerun proves nothing yet
    ("fix: ok", [("Test", "success")], "completed", None),
])
def test_a_title_fixed_settlement_is_rechecked_against_the_latest_runs(title, steps, status, want):
    still, why = tr.still_title_only(EV, {"title": title}, _api(steps, status=status))
    assert still is want
    assert (why == "") == (want is True)
