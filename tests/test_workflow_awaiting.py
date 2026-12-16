"""Workflow lifecycle waits for an attended approval instead of arming."""
import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, pr_auto_merge as auto, pr_events as pe
from test_pr_auto_merge import HEAD, no_open_prs
from test_workflow_approval import WorkflowForge
from test_ephemeral import store  # noqa: F401


def mark(f, root, **kw):
    return auto.arm('o/n', 7, HEAD, root=root, gh=f.gh, run=f.run, verdict=f.proof, **kw)


@pytest.mark.parametrize('filename', ['.github/workflows/test.yml', '.github/CODEOWNERS'])
def test_ready_workflow_head_comments_once_without_arming(tmp_path, filename):
    f = WorkflowForge()
    f.changed[0]['filename'] = filename
    assert mark(f, tmp_path)[0] == 'awaiting-lead-approval'
    assert mark(f, tmp_path)[0] == 'awaiting-lead-approval'
    assert not f.calls and len(f.comments) == 1
    assert f.comments[0][-1] == f'body=workflow change awaiting lead approval at {HEAD}'
    records = [json.loads(line) for line in (eph.ledger_dir(tmp_path) / 'workflow-awaiting.jsonl').read_text().splitlines()]
    assert [r['outcome'] for r in records] == ['commenting', 'commented']
    assert all(r['classification'] == 'workflow-change' and r['head'] == HEAD for r in records)
    eid = pe.event_id('o/n', 7, HEAD, 'auto-merge')
    assert pe.settled(tmp_path)[eid]['outcome'] == 'awaiting-lead-approval'
    # Marking does not count as approval; only the attended verb can enqueue.
    assert f.approve(tmp_path)[0] == 'enqueued'
    assert len(f.calls) == 1
    assert mark(f, tmp_path)[0] == "enqueued"
    assert len(f.comments) == 2


@pytest.mark.parametrize('fault', ['red', 'pending', 'missing', 'review', 'veto', 'hold', 'head', 'partial', 'required'])
def test_unready_heads_never_comment_or_arm(tmp_path, fault):
    f = WorkflowForge()
    if fault == 'red': f.runs['check_runs'][0]['conclusion'] = 'failure'
    elif fault == 'pending': f.runs['check_runs'][0]['status'] = 'in_progress'
    elif fault == 'missing': f.runs.update(total_count=0, check_runs=[])
    elif fault == 'review': f.proof = None
    elif fault == 'veto': f.proof['blocking'] = ['veto']
    elif fault == 'hold': f.info['labels'] = [{'name': 'hold'}]
    elif fault == 'head': f.info['head']['sha'] = 'b'*40
    elif fault == 'partial': f.info['changed_files'] = 2
    elif fault == 'required': f.required['contexts'].append('missing')
    with pytest.raises(eph.Refused): mark(f, tmp_path)
    assert not f.calls and not f.comments


def test_dry_run_has_no_marker_or_effect(tmp_path):
    f = WorkflowForge()
    assert mark(f, tmp_path, dry_run=True)[0] == 'dry-run'
    assert not f.comments and not f.calls and not pe.settled(tmp_path)


def test_new_head_gets_its_own_marker_only_after_fresh_review(tmp_path):
    f = WorkflowForge()
    mark(f, tmp_path)
    new = 'b'*40
    f.info['head']['sha'] = new
    f.runs['check_runs'][0]['head_sha'] = new
    f.statuses['sha'] = new
    with pytest.raises(eph.Refused): mark(f, tmp_path)
    assert len(f.comments) == 1
    with pytest.raises(eph.Refused):
        auto.arm('o/n', 7, new, root=tmp_path, gh=f.gh, run=f.run, verdict=None)
    assert len(f.comments) == 1
    assert auto.arm('o/n', 7, new, root=tmp_path, gh=f.gh, run=f.run, verdict=f.proof)[0] == 'awaiting-lead-approval'
    assert len(f.comments) == 2 and not f.calls


@pytest.mark.parametrize('failure', ['timeout', 'nonzero'])
def test_uncertain_comment_delivery_is_never_retried(tmp_path, failure):
    f = WorkflowForge()
    attempts = []
    def run(argv, **kw):
        attempts.append(argv)
        if failure == 'timeout': raise TimeoutError('lost reply')
        return CompletedProcess(argv, 1, '', 'unproved')
    f.run = run
    with pytest.raises((TimeoutError, eph.Refused)): mark(f, tmp_path)
    with pytest.raises(eph.Refused, match='no retry'): mark(f, tmp_path)
    assert len(attempts) == 1 and not f.calls


def test_shared_cli_path_marks_workflow(tmp_path, monkeypatch):
    f = WorkflowForge()
    monkeypatch.setattr(cli, '_spawn_verdict_approval', lambda *a, **k: f.proof)
    a = SimpleNamespace(root=tmp_path, dry_run=False)
    assert cli._spawn_auto_merge(a, 'o/n', 7, HEAD, gh=f.gh, run=f.run,
        review_reader=lambda *a, **k: [{'mode': 'none'}])[0] == 'awaiting-lead-approval'
    assert not f.calls and len(f.comments) == 1


def test_drain_settles_marker_without_admission_or_respawn(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, _, launched = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda e, **kw: '')
    calls = []
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a: calls.append(a) or ('awaiting-lead-approval', 'waiting'))
    event = dict(event_id=pe.event_id('o/n', 7, HEAD, 'auto-merge'), repo='o/n', pr=7,
                 head=HEAD, job='auto-merge', item='it-1', reason='review-satisfied')
    path = tmp_path / 'events.jsonl'
    path.write_text(json.dumps(event) + '\n')
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(calls) == 1 and not launched
    assert pe.settled(root)[event['event_id']]['outcome'] == 'awaiting-lead-approval'


def test_rename_source_is_classified_as_workflow(tmp_path):
    f = WorkflowForge()
    f.changed = [{'filename': 'docs/old.yml', 'previous_filename': '.github/workflows/test.yml', 'status': 'renamed'}]
    assert mark(f, tmp_path)[0] == 'awaiting-lead-approval'
    assert not f.calls


def test_head_moving_during_readiness_does_not_post(tmp_path):
    f = WorkflowForge()
    original = f.gh
    def gh(path):
        answer = original(path)
        if '/status?' in path:
            f.info['head'] = {**f.info['head'], 'sha': 'b'*40}
        return answer
    f.gh = gh
    with pytest.raises(eph.Refused, match='changed during approval'): mark(f, tmp_path)
    assert not f.comments and not f.calls
