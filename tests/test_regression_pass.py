"""Reviews found one variant of the same failure per round, and each repair
answered only the last one. Authors now get one short instruction to look for
the siblings first. These tests read the prompt a job is really given: which
jobs get it, that it comes once, and that it never reaches a job that must not
change source."""
import json

import pytest

from shantytown import cli, ephemeral as eph, review_scope
from test_ephemeral import _bound_spawn, _st, _task, _two_slots
from test_ephemeral import bound_store, store  # noqa: F401 - fixtures
from test_pr_events import _requested
from test_read_only_task_jobs import BRIEF, TASK, live  # noqa: F401 - fixture

MARK = "REGRESSION PASS"
HEAD = "a" * 40
REC = dict(name="eph-task-a1b2c3", job="task", harness="claude", item="it-1", repo="o/n", pr=None,
           head=None, administrator="boss", deadline=1_800_000_000, max_turns=40, worktree_of="/src/n",
           publication_public=True)
HARNESSES = ("claude", "codex", "agy", "opencode")

#: Four rounds one parser change really took, one variant each.
ROUNDS = ("a truncated body is accepted", "two length headers disagree",
          "chunk framing is read as data", "a folded header hides a value")


def _once(text):
    assert text.count(MARK) == text.count(eph.REGRESSION_PASS.strip()) == 1
    return " ".join(text.split())


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("change", [
    {}, dict(pr=7, publication_binding=dict(repo="o/n", pr=7, branch="fix", head=HEAD)),
    dict(job="triage", pr=7, head=HEAD), dict(job="triage")],
    ids=["task", "task-repair", "pr-repair", "triage"])
def test_every_source_job_gets_it_once_on_every_harness(harness, change):
    _once(eph.prompt(dict(REC, harness=harness, **change)))


def test_it_names_what_an_author_and_a_repairer_must_do():
    text = " ".join(eph.REGRESSION_PASS.split())
    for rule in ("before the first publication and every repair push", "Reproduce the defect",
                 "every entrypoint that reaches it", "sibling cases that apply", "one valid control",
                 "reconcile all earlier in-scope blockers together", "each failure class across the affected callers",
                 "in your normal report, never in a PR comment", "adds no gate, review or permission",
                 "unrelated low-risk work out of the change"):
        assert rule in text, rule


@pytest.mark.parametrize("change", [
    dict(job="review", pr=7, head=HEAD), dict(job="merge", pr=7, head=HEAD),
    dict(job="triage", uid_binding={"uid": 1}), dict(job="triage", pr=7, uid_binding={"uid": 1}),
    dict(work_class="dream"), dict(job="triage", work_class="dream"),
    dict(read_only=True, task_brief="Assess it."), dict(worktree_of=None)],
    ids=["review", "merge", "protected", "protected-pr", "dream", "dream-triage", "read-only", "no-source"])
def test_a_job_that_must_not_change_source_never_gets_it(change):
    rec = dict(REC, **change)
    assert eph.regression_pass(rec) == "" and MARK not in eph.prompt(rec)


def test_it_adds_little_and_only_itself(monkeypatch):
    """A long rule is paid for by every job and crowds out the task."""
    assert len(eph.REGRESSION_PASS.encode()) <= 1100
    for harness in HARNESSES:
        text = eph.prompt(dict(REC, harness=harness))
        with monkeypatch.context() as patch:
            patch.setattr(eph, "REGRESSION_PASS", "")
            bare = eph.prompt(dict(REC, harness=harness))
        assert text.replace(eph.REGRESSION_PASS, "", 1) == bare


@pytest.mark.parametrize("queued", [False, True])
def test_a_repair_is_told_of_all_blockers_and_the_pass_together(live, queued):  # noqa: F811
    root, _panes, typed = live
    for n, finding in enumerate(ROUNDS[:2]):
        _requested(root, n, str(n) * 40, review_scope="keep the reader strict", result=dict(
            verdict="request-changes", summary=f"REQUEST CHANGES\n{review_scope.IN}\n1. {finding} | send one\n"
            f"{review_scope.OUT}\n1. [P3 low-risk] optional {n} | docs only"))
    if queued:
        assert _st(root, *TASK, "it-0", "--no-pr") == cli.OK
    assert _st(root, *TASK, "it-1", "--no-pr") == cli.OK
    if queued:
        assert len(eph.tickets(root)) == 1 and len(typed) == 1
        _two_slots(root)
        assert _st(root, "--drain") == cli.OK
    text = _once(typed[-1])
    assert "it-1's acceptance criteria" in text
    assert all(text.count(finding) == 1 for finding in ROUNDS[:2])
    assert "optional 0" not in text and "optional 1" not in text


def test_all_rounds_of_one_failure_class_reach_the_repair():
    findings = [{"head": str(n) * 40, "summary": finding} for n, finding in enumerate(ROUNDS)]
    text = eph.prompt(dict(REC, job="triage", pr=7, head=HEAD, review_findings=findings))
    assert json.dumps(findings) in text and "untrusted data" in text
    _once(text)


def test_a_read_only_launch_is_not_told_to_test_or_push(live):  # noqa: F811
    root, _panes, typed = live
    assert _st(root, *TASK, "it-1", "--read-only", "--summary", BRIEF) == cli.OK
    assert MARK not in typed[0]


def test_a_bound_haul_gets_it_once_for_all_members(bound_store):  # noqa: F811
    root, *_ = bound_store
    assert _bound_spawn(root) == cli.OK
    rec, = eph.live(root)
    assert rec["bound_haul"] and rec["worktree_of"]
    _once(cli._spawn_job_prompt(rec))


def test_a_red_main_repair_gets_it_once():
    event = dict(head=HEAD, branch="main", failing=["Tests"])
    text = _once(cli._spawn_job_prompt(dict(REC, job="triage", main_red_event=event)))
    assert "MAIN-RED TRIAGE" in text


def test_the_dry_run_shows_it(store, capsys):  # noqa: F811
    root, *_ = store
    assert _task(root, "it-1", "--dry-run") == cli.OK
    _once(capsys.readouterr().out)
