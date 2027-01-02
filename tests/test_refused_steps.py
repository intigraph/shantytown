"""Jobs whose shell call was refused did the same with the file tool or from a
script. These tests read the prompt each kind of job is really given."""
import pytest

from shantytown import cli, ephemeral as eph, refused_steps
from test_ephemeral import _st
from test_ephemeral import store  # noqa: F401 - fixture
from test_read_only_task_jobs import BRIEF, TASK, live  # noqa: F401 - fixture
from test_regression_pass import HARNESSES, HEAD, REC

THREAD = dict(repo="o/n", thread="issue", number=5, kind="comment", actor="someone",
              activity_at="2027-01-01T00:00:00Z", url="https://example.invalid/5")


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("change, writes", [
    ({}, True), (dict(job="triage", pr=7, head=HEAD), True),
    (dict(read_only=True, task_brief="Assess it."), False),
    (dict(job="review", pr=7, head=HEAD), False), (dict(job="merge", pr=7, head=HEAD), False),
    (dict(job="triage", uid_binding={"uid": 1}), False), (dict(job="triage", external_thread=THREAD), False),
], ids=["task", "pr-repair", "read-only", "review", "merge", "protected", "thread"])
def test_every_job_is_told_once_what_to_do_about_a_refused_step(harness, change, writes):
    text = cli._spawn_job_prompt(dict(REC, harness=harness, **change))
    assert text.count(refused_steps.REFUSED_STEP) == 1
    # A job without a file tool must not be sent to one.
    assert text.count(refused_steps.WRITE_FILES) == writes


def test_the_text_closes_each_way_that_was_taken():
    for words in ("not with another tool", "not in smaller pieces", "not from a file", "Go on with the work",
                  "heading REFUSED", "leave the decision to your lead"):
        assert words in refused_steps.REFUSED_STEP
    assert "from the start" in refused_steps.WRITE_FILES
    assert "no way to repeat a write that was already refused" in refused_steps.WRITE_FILES


@pytest.mark.parametrize("extra", [(), ("--read-only", "--summary", BRIEF)], ids=["task", "read-only"])
def test_the_dry_run_and_the_started_job_both_carry_it(live, capsys, extra):  # noqa: F811
    root, _panes, typed = live
    assert _st(root, *TASK, "it-1", "--no-pr", *extra, "--dry-run") == cli.OK
    assert capsys.readouterr().out.count(refused_steps.REFUSED_STEP) == 1
    assert _st(root, *TASK, "it-1", "--no-pr", *extra) == cli.OK
    assert typed[0].count(refused_steps.REFUSED_STEP) == 1
    assert len(eph.live(root)) == 1
