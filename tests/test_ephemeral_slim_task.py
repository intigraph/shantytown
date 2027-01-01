"""opencode task jobs get a slim prompt: the bounded task, the item text and
the report command only (aegis-j550, sattler ruling A). eph-task-693fd9
(gemma4:12b-32k) spent its whole deadline reading crew rules from the full
prompt and never ran its two-command task."""
import time

import pytest

from shantytown import ephemeral as eph
from shantytown.protocols import WorkItem

CTX = eph.item_context(WorkItem(
    id="aegis-b1n7", title="smoke {braces}", status="open",
    description="DO: run `git rev-parse HEAD` and `ls`, then report DONE."))
REC = dict(job="task", repo="intigraph/shantytown", harness="opencode",
           name="eph-task-a1b2c3", item="aegis-b1n7", administrator="sattler",
           deadline=time.time() + 600, max_turns=40, worktree_of="intigraph/shantytown",
           item_context=CTX,
           quipu_context={"state": "PARTIAL", "nodes": [{"iri": "http://example/x"}]})


def test_opencode_task_prompt_is_task_item_and_report_only():
    text = eph.prompt(REC)
    assert "Do ONLY the task below" in text
    assert "Only one ACCEPTED report counts. A refused report does not count." in text
    assert "run `git rev-parse HEAD` and `ls`" in text
    assert "smoke {braces}" in text          # item text never passes through str.format
    assert "st agent spawn --report --verdict <" in text and "--summary '" in text
    assert text.rstrip().endswith("say what is missing.")


def test_opencode_task_prompt_says_the_startup_steps_do_not_apply():
    text = eph.prompt(REC)
    assert "After the task declaration above, this job has no crew startup steps" in text
    assert "Do not read crew rules" in text
    for word in ("st anchor", "st-context", "sd", "AGENTS.md"):
        assert word in text


def test_opencode_task_prompt_carries_no_quipu_context_or_crew_card():
    full = eph.prompt(dict(REC, harness="claude"))
    slim = eph.prompt(REC)
    assert "http://example/x" in full and "http://example/x" not in slim
    assert "Commit on your own branch" in full and "Commit on your own branch" not in slim
    assert len(slim) < len(full)


def test_unreadable_item_reports_blocked_not_empty():
    text = eph.prompt(dict(REC, item_context=""))
    assert "UNKNOWN: st could not read the item" in text and "--verdict blocked" in text


@pytest.mark.parametrize("change", [dict(harness="claude"), dict(harness="codex"),
                                     dict(harness="agy"), dict(job="review", pr=7),
                                     dict(job="triage")])
def test_every_other_job_and_harness_keeps_the_full_prompt(change):
    rec = dict(REC, **change)
    assert not eph.slim_task(rec)
    assert "NO startup steps" not in eph.prompt(rec)


def test_custom_verdicts_reach_the_slim_report_line():
    rec = dict(REC, jobspec={"resolved": {"verdicts": ["done", "blocked"]}})
    assert "--verdict <done|blocked>" in eph.prompt(rec)


def test_slim_prompt_keeps_commit_and_pr_for_code_changes():
    """eph-review-645375 (P2): a coding task must not strand its changes."""
    text = eph.prompt(REC)
    assert "commit on your own branch and open a PR with `st repo pr`" in text
    assert "never push to main" in text and "PR link in your report" in text


@pytest.mark.parametrize('harness', ['opencode', 'codex', 'claude', 'agy'])
@pytest.mark.parametrize('executable', ['/usr/bin/python3', '/opt/job/bin/python'])
def test_task_prompts_name_validation_runner_and_squash_title_rule(harness, executable, monkeypatch):
    import shlex, sys
    monkeypatch.setattr(sys, 'executable', executable)
    text = eph.prompt(dict(REC, harness=harness))
    assert f'{shlex.quote(sys.executable)} -m shantytown.job_validation -- just check' in text
    # /usr/bin/python3 is a valid pinned interpreter, not the bare PATH command.
    import re
    assert not re.search(r'(?<![\w/])python3 -m shantytown\.job_validation', text)
    assert "uv run --no-project --with-editable . --with '.[test]'" in text
    assert '`type(scope): description` PR title with no tracker ID' in text


@pytest.mark.parametrize('harness', ['opencode', 'codex', 'claude', 'agy'])
def test_task_prompt_requires_proven_base_comparison(harness):
    text = eph.prompt(dict(REC, harness=harness))
    assert '--base-ref <PR/target branch>' in text
    assert 'pre-existing on base' in text
    assert 'Pre-existing failures' in text
    assert 'publish and report done' in text
    assert 'not blocked for those failures' in text
    assert 'base may have additional failures' in text
    assert 'PR body' in text
    assert 'UNKNOWN/missing/timed-out base evidence block publication' in text
    assert 'CI stays the judge' in text


@pytest.mark.parametrize('harness', ['opencode', 'codex', 'claude', 'agy'])
def test_task_prompt_routes_pr_body_through_publication(harness):
    """aegis-n27d.8.2 M1: the prompt required a PR body section that no job
    command could write (gh pr edit and gh api are forbidden to jobs)."""
    text = eph.prompt(dict(REC, harness=harness))
    assert '--pr-body-file <file>' in text
    assert '`gh pr edit` and `gh api` are not available to jobs.' in text


@pytest.mark.parametrize('harness', ['opencode', 'codex', 'claude', 'agy'])
def test_task_brief_says_not_to_wait_for_a_build_hold(harness):
    text = " ".join(eph.prompt(dict(REC, harness=harness)).split())
    assert text.count("BUILD HOLD:") == 1
    assert "do not wait for the hold to lift" in text
    assert "leave a background wait running" in text
    assert "commit, push (`st agent spawn --publish --head <sha>`) and open the PR" in text
    assert "CI is the first build. Then report done" in text
    assert "This waives no CI, publication gate or refusal." in text


def test_review_brief_has_no_build_hold_publication_steps():
    assert "BUILD HOLD:" not in eph.prompt(dict(REC, harness="claude", job="review", pr=7))


@pytest.mark.parametrize("harness", ["opencode", "codex", "claude"])
def test_test_tree_limits_in_generated_prompt(harness):
    text = eph.prompt(dict(REC, harness=harness))
    for rule in ("own scratch folder", "git worktree add --detach", "git clone --shared",
                 "never `cp -a`", "Link node_modules read-only", "at most 2 trees",
                 "Before reporting, remove only your own test trees", "another session's folder",
                 "uncommitted or unpushed work", "Keep review logs and small results"):
        assert rule in text
