"""Signed report -> existing binding/native path; no real forge or queue writes.

Only the native process and forge transport are synthetic. Signature checking,
private custody, preparation, adapter parsing and duplicate handling are real.
Native CI refusal is separately tested in aegis's pr-risk controls.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from test_job_review import job  # noqa: F401
from test_review_enqueue import custody  # noqa: F401
from shantytown import config, review_enqueue as custody_module
from shantytown import review_enqueue_bindings as bindings, review_enqueue_native as native
from shantytown.actor_identity import IdentityError


@pytest.fixture
def handoff(custody, monkeypatch):
    root, directory, spec, q, message = custody
    spec.update(controller_root=str(root.resolve()), controller_uid=os.geteuid())
    rec = dict(name=spec['principal'], job='review',
               **{k: spec['review'][k] for k in ('repo', 'pr', 'head')})
    policy = config.Ephemeral(review_enqueue_enabled=True)
    monkeypatch.setattr(native.config, 'load_or_default', lambda _: (
        SimpleNamespace(ephemeral=policy), None))
    monkeypatch.setattr(native, 'controller_ready', lambda: None)
    monkeypatch.setattr(native.native_source_pin, 'policy', lambda _: {})
    @contextmanager
    def lease(_):
        yield native.native_source_pin.Lease(-1, {})
    monkeypatch.setattr(native.native_source_pin, 'verified', lease)
    state = SimpleNamespace(ci='green', effects=[], calls=[], lost=False, bad=None,
                            moved=False, merged=False, merge_after=False)
    private = root / 'bindings'; private.mkdir(mode=0o700)
    repositories = private / 'repositories.json'
    repositories.write_text(json.dumps(dict(version=1, repositories={
        rec['repo']: dict(checkout='/fixture/checkout')})))
    repositories.chmod(0o600)
    def run(argv, **kwargs):
        state.calls.append(argv)
        if argv[:3] == ['gh', 'api', 'graphql']:
            if state.merge_after: state.merged = True
            assert json.loads(kwargs['input'])['variables'] == dict(id=spec['review']['pr_node'])
            pr = dict(id=spec['review']['pr_node'], number=rec['pr'], headRefOid=rec['head'],
                baseRefName='main', repository=dict(nameWithOwner=rec['repo']),
                isInMergeQueue=not state.merged, mergeQueueEntry=None if state.merged else dict(id='MQ_fixture'),
                merged=state.merged, mergeCommit=dict(oid='e'*40) if state.merged else None)
            if state.bad == 'head': pr['headRefOid'] = 'f'*40
            if state.bad == 'repo': pr['repository']['nameWithOwner'] = 'other/project'
            if state.bad == 'node': pr['id'] = 'PR_other'
            if state.bad == 'missing': pr['isInMergeQueue'] = False; pr['mergeQueueEntry'] = None
            if state.bad == 'boolean': pr['merged'] = 'false'
            result = dict(data=dict(node=pr))
            if state.bad == 'errors': result['errors'] = [dict(message='incomplete')]
            return CompletedProcess(argv, 0, json.dumps(result), '')
        if argv[:2] == ['gh', 'api']:
            return CompletedProcess(argv, 0, json.dumps(dict(node_id=spec['review']['pr_node'],
                number=rec['pr'], state='open', head=dict(sha='f'*40 if state.moved else rec['head']),
                base=dict(repo=dict(full_name=rec['repo'])))), '')
        if 'classify' in argv:
            record = dict(id='c'*64, author=spec['review']['author_agent'], snapshot=dict(
                forge='github', repo=rec['repo'], number=rec['pr'], head=rec['head'],
                base_ref='main', one_way=False, merge_method='squash'))
            path = Path(argv[argv.index('--output')+1])
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream: json.dump(record, stream)
            return CompletedProcess(argv, 0, '', '')
        assert 'enqueue' in argv and 'merge' not in argv
        # This assertion is independent of the native fixture's CI model: the
        # real native CLI otherwise re-targets a legacy record to its live head.
        assert argv[argv.index('--expected-head')+1] == rec['head']
        assert argv.count('--execute') == 1
        if state.ci != 'green':
            return CompletedProcess(argv, 1, '', 'native CI not complete green')
        state.effects.append(rec['head'])
        if state.lost: raise TimeoutError('remote effect may have happened')
        result = dict(repo=rec['repo'], number=rec['pr'], head=rec['head'], ready=True,
            executed=True, mode='internal-green', state='merged' if state.merged else 'submitted',
            merge_sha='e'*40 if state.merged else None)
        if state.bad == 'submission': result['head'] = 'f'*40
        if state.bad == 'merge-sha': result['merge_sha'] = 'd'*40
        return CompletedProcess(argv, 0, json.dumps(result), '')
    def action(intent):
        request = dict(schema='review-enqueue-action/v1', intent=intent['id'],
                       attempt=intent['attempt'], candidate=intent['candidate'])
        result = bindings.execute(request, root=root, bindings=private,
            native=Path('/fixture/pr-risk.py'), quipu=q, run=run)
        return result['state'], result['receipt']
    def report():
        return custody_module.report(root, rec, spec, message, policy, quipu=q, action=action)
    return SimpleNamespace(state=state, report=report, message=message, rec=rec, directory=directory)


def test_signed_report_current_native_result_readback_and_replay(handoff):
    first = handoff.report()
    assert first['state'] == 'queued' and first['receipt'] == 'MQ_fixture'
    count = len(handoff.state.calls)
    assert handoff.report() == first
    assert len(handoff.state.calls) == count
    assert handoff.state.effects == [handoff.rec['head']]
    intent, = handoff.directory.glob('*.json')
    assert json.loads(intent.read_text()) == first


@pytest.mark.parametrize('fault', ['pending', 'red', 'missing-ci', 'old-head', 'changes'])
def test_unqualified_report_or_native_ci_never_enqueues(handoff, fault):
    if fault == 'old-head': handoff.state.moved = True
    elif fault == 'changes': handoff.message['verdict'] = 'request-changes'
    else: handoff.state.ci = fault
    if fault == 'changes':
        assert handoff.report() is None
        assert not handoff.state.calls
    else:
        with pytest.raises(IdentityError): handoff.report()
        assert handoff.report()['state'] == 'unknown'
    assert handoff.state.effects == []


@pytest.mark.parametrize('fault', ['lost', 'head', 'repo', 'node', 'missing', 'errors', 'boolean', 'submission'])
def test_uncertain_submission_or_readback_is_not_queued_or_resent(handoff, fault):
    handoff.state.lost = fault == 'lost'
    handoff.state.bad = fault
    with pytest.raises((IdentityError, TimeoutError)):
        handoff.report()
    count = len(handoff.state.calls)
    assert handoff.report()['state'] == 'unknown'
    assert len(handoff.state.calls) == count
    assert handoff.state.effects == [handoff.rec['head']]


def test_already_merged_exact_head_is_terminal_without_resubmission(handoff):
    handoff.state.merged = True
    result = handoff.report()
    assert result['state'] == 'queued' and result['receipt'] == 'merged:' + 'e'*40
    assert handoff.report() == result
    assert len(handoff.state.effects) == 1


def test_submission_that_merges_before_queue_readback_is_terminal(handoff):
    handoff.state.merge_after = True
    result = handoff.report()
    assert result['receipt'] == 'merged:' + 'e'*40
    assert handoff.report() == result
    assert len(handoff.state.effects) == 1


def test_merged_commit_disagreement_is_unknown_without_resend(handoff):
    handoff.state.merged = True
    handoff.state.bad = 'merge-sha'
    with pytest.raises(IdentityError): handoff.report()
    assert handoff.report()['state'] == 'unknown'
    assert len(handoff.state.effects) == 1
