"""Attended approval refuses uncertainty before it can enqueue."""
import json
from subprocess import CompletedProcess

import pytest

from shantytown import ephemeral as eph, workflow_approval as workflow
from test_pr_auto_merge import Forge, HEAD


class WorkflowForge(Forge):
    def __init__(self):
        super().__init__()
        for side in ('head', 'base'):
            self.info[side]['repo'] = {'full_name': 'o/n'}
        self.changed = [{'filename': '.github/workflows/test.yml', 'status': 'modified'}]
        self.rules = [{'type': 'merge_queue'}]
        self.required = {'contexts': ['test']}
        self.runs = {'total_count': 1, 'check_runs': [dict(name='test', head_sha=HEAD,
                      status='completed', conclusion='success')]}
        self.statuses = {'sha': HEAD, 'total_count': 0, 'statuses': []}
        self.comments = []
        self.proof = {'approved': True, 'author_agent_unknown': False,
                      'approvals': [{'by': 'reviewer'}], 'blocking': []}
        self.after = 'queue'

    def gh(self, path):
        if path.endswith('/protection/required_status_checks'): return self.required
        if '/check-runs?' in path: return self.runs
        if '/status?' in path: return self.statuses
        return super().gh(path)

    def run(self, argv, **kw):
        if argv[1:3] == ['api', 'repos/o/n/issues/7/comments']:
            assert argv[-2:] == ['--input', '-']
            self.comments.append(json.loads(kw['input'])['body'])
            return CompletedProcess(argv, 0, '{}', '')
        return super().run(argv, **kw)

    def approve(self, root, **kw):
        return workflow.approve(root, 'o/n#7', HEAD, actor='manager', role_of=lambda _: 'lead',
                                gh=self.gh, run=self.run, verdict=lambda *args: self.proof, **kw)


def test_approval_enqueues_once_and_audits_private_identity_public_head(tmp_path):
    f = WorkflowForge()
    assert f.approve(tmp_path)[0] == 'enqueued'
    assert f.approve(tmp_path)[0] == 'enqueued'
    assert len(f.calls) == len(f.comments) == 1
    assert f.calls[0][-2:] == ['--match-head-commit', HEAD]
    ledger = eph.ledger_dir(tmp_path) / 'workflow-approvals.jsonl'
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert [r['outcome'] for r in records] == ['approving', 'armed', 'commenting', 'commented']
    assert records[1]['actor'] == 'manager' and records[1]['head'] == HEAD
    assert all(r['identity_mode'] == 'verified' for r in records)
    assert 'manager' not in str(f.comments)
    assert f.comments[0] == f'workflow change approved for the merge queue at {HEAD}'
    assert 'admitted' in (eph.ledger_dir(tmp_path) / 'pr-events.jsonl').read_text()


@pytest.mark.parametrize('fault', ['head', 'red', 'pending', 'missing', 'partial', 'wrong-check-head',
    'status-red', 'status-head', 'hold', 'labels', 'no-review', 'veto', 'github-veto',
    'ordinary', 'partial-files', 'missing-files', 'fork', 'no-queue', 'draft', 'closed',
    'required-missing', 'ruleset-missing', 'wrong-app'])
def test_every_refusal_prevents_enqueue(tmp_path, fault):
    f = WorkflowForge()
    if fault == 'head': f.info['head']['sha'] = 'b'*40
    elif fault == 'red': f.runs['check_runs'][0]['conclusion'] = 'failure'
    elif fault == 'pending': f.runs['check_runs'][0]['status'] = 'in_progress'
    elif fault == 'missing': f.runs = {'total_count': 0, 'check_runs': []}
    elif fault == 'partial': f.runs['total_count'] = 2
    elif fault == 'wrong-check-head': f.runs['check_runs'][0]['head_sha'] = 'b'*40
    elif fault == 'status-red': f.statuses.update(total_count=1, statuses=[{'context': 'other', 'state': 'pending'}])
    elif fault == 'status-head': f.statuses['sha'] = 'b'*40
    elif fault == 'hold': f.info['labels'] = [{'name': 'hold'}]
    elif fault == 'labels': del f.info['labels']
    elif fault == 'no-review': f.proof = None
    elif fault == 'veto': f.proof['blocking'] = ['veto']
    elif fault == 'github-veto': f.reviews = [{'user': {'login': 'peer'}, 'state': 'CHANGES_REQUESTED'}]
    elif fault == 'ordinary': f.changed[0]['filename'] = 'src/main.py'
    elif fault == 'partial-files': f.info['changed_files'] = 2
    elif fault == 'missing-files': del f.info['changed_files']
    elif fault == 'fork': f.info['head']['repo']['full_name'] = 'other/n'
    elif fault == 'no-queue': f.rules = []
    elif fault == 'draft': f.info['draft'] = True
    elif fault == 'closed': f.info['state'] = 'closed'
    elif fault == 'required-missing': f.required['contexts'].append('missing')
    elif fault == 'ruleset-missing': f.rules.append({'type': 'required_status_checks', 'parameters': {'required_status_checks': [{'context': 'missing'}]}})
    elif fault == 'wrong-app': f.required['checks'] = [{'context': 'test', 'app_id': 123}]
    with pytest.raises(eph.Refused): f.approve(tmp_path)
    assert not f.calls and not f.comments


@pytest.mark.parametrize('role', ['worker', None])
def test_only_leads_and_administrators(tmp_path, role):
    with pytest.raises(eph.Refused):
        workflow.approve(tmp_path, 'o/n#7', HEAD, actor='caller', role_of=lambda _: role,
                         gh=lambda _: pytest.fail('must refuse before reading'), verdict=None)


def test_new_push_invalidates_approval(tmp_path):
    f = WorkflowForge()
    f.approve(tmp_path)
    f.info['head']['sha'] = 'b'*40
    with pytest.raises(eph.Refused, match='head moved'): f.approve(tmp_path)
    assert len(f.calls) == 1


def test_uncertain_mutation_is_never_retried(tmp_path):
    f = WorkflowForge(); f.after = 'lost'
    with pytest.raises(TimeoutError): f.approve(tmp_path)
    with pytest.raises(eph.Refused, match='no retry'): f.approve(tmp_path)
    assert len(f.calls) == 1


def test_dry_run_writes_nothing(tmp_path):
    f = WorkflowForge()
    assert f.approve(tmp_path, dry_run=True)[0] == 'dry-run'
    assert not f.calls and not f.comments
    assert not (eph.ledger_dir(tmp_path) / 'workflow-approvals.jsonl').exists()


def test_rename_out_of_github_still_requires_attendance(tmp_path):
    f = WorkflowForge()
    f.changed = [{'filename': 'moved.yml', 'previous_filename': '.github/workflows/test.yml', 'status': 'renamed'}]
    assert f.approve(tmp_path)[0] == 'enqueued'


@pytest.mark.parametrize('actor,role', [(None, 'administrator'), ('eph-task-abcdef', 'lead')])
def test_anonymous_and_ephemeral_callers_refuse(tmp_path, actor, role):
    with pytest.raises(eph.Refused):
        workflow.approve(tmp_path, 'o/n#7', HEAD, actor=actor, role_of=lambda _: role,
                         gh=lambda _: pytest.fail('must refuse before reading'), verdict=None)


@pytest.mark.parametrize('value,head', [('o/n#7 o/n#8', HEAD), ('o/n#7', 'a'*7), ('o/n#0', HEAD)])
def test_one_approval_is_one_full_head(value, head):
    with pytest.raises(eph.Refused): workflow.target(value, head)


def test_a_head_moving_during_checks_refuses(tmp_path):
    f = WorkflowForge()
    def gh(path):
        answer = f.gh(path)
        if '/status?' in path:
            f.info['head'] = {**f.info['head'], 'sha': 'b'*40}
        return answer
    with pytest.raises(eph.Refused, match='changed during approval'):
        workflow.approve(tmp_path, 'o/n#7', HEAD, actor='manager', role_of=lambda _: 'administrator',
                         gh=gh, run=f.run, verdict=lambda *a: f.proof)
    assert not f.calls


from test_ephemeral import store  # noqa: E402, F401


def test_cli_routes_explicit_approval_with_protected_identity(store, monkeypatch):
    from shantytown import cli
    root, panes, _ = store
    calls = []
    real_approve = workflow.approve
    def approve(root_arg, target, head, **kwargs):
        assert root_arg == root and target == 'o/n#7' and head == HEAD
        assert kwargs['actor'] == 'boss' and kwargs['role_of']('boss') == 'administrator'
        assert kwargs['identity_mode'] == 'verified'
        calls.append(target)
        return 'enqueued', 'verified receipt'
    monkeypatch.setattr(workflow, 'approve', approve)
    assert cli.main(['--root', str(root), 'agent', 'spawn', '--approve-workflow',
                     'o/n#7', '--head', HEAD]) == cli.OK
    assert calls == ['o/n#7']
    panes.verified_actor = None
    monkeypatch.setattr(workflow, 'approve', real_approve)
    assert cli.main(['--root', str(root), 'agent', 'spawn', '--approve-workflow',
                     'o/n#7', '--head', HEAD]) == cli.REFUSED
    assert len(calls) == 1


def test_lost_comment_is_not_posted_twice(tmp_path):
    f = WorkflowForge()
    def run(argv, **kwargs):
        result = f.run(argv, **kwargs)
        if f.comments:
            raise TimeoutError('comment outcome unknown')
        return result
    with pytest.raises(TimeoutError):
        workflow.approve(tmp_path, 'o/n#7', HEAD, actor='manager', role_of=lambda _: 'lead',
                         gh=f.gh, run=run, verdict=lambda *args: f.proof)
    with pytest.raises(eph.Refused, match='public comment delivery unproved'): f.approve(tmp_path)
    assert len(f.calls) == len(f.comments) == 1


@pytest.mark.parametrize('role', ['lead', 'administrator'])
def test_compat_approval_labels_every_receipt(tmp_path, role):
    f = WorkflowForge()
    state, receipt = workflow.approve(
        tmp_path, 'o/n#7', HEAD, actor='manager', role_of=lambda _: role,
        gh=f.gh, run=f.run, verdict=lambda *args: f.proof,
        identity_mode='compat-unverified')
    assert state == 'enqueued' and 'identity_mode=compat-unverified' in receipt
    records = [json.loads(line) for line in
               (eph.ledger_dir(tmp_path) / 'workflow-approvals.jsonl').read_text().splitlines()]
    assert all(r['identity_mode'] == 'compat-unverified' for r in records)
    events = [json.loads(line) for line in
              (eph.ledger_dir(tmp_path) / 'pr-events.jsonl').read_text().splitlines()]
    assert 'identity_mode=compat-unverified' in events[-1]['detail']
    assert 'approved (unverified caller identity)' in f.comments[0]
    assert 'manager' not in str(f.comments)


@pytest.mark.parametrize('actor,role,admitted', [
    ('lea', 'lead', True), ('boss', 'administrator', True),
    ('lex', 'worker', False), ('eph-task-abcdef', 'lead', False),
    (None, 'administrator', False)])
def test_cli_without_policy_uses_card_role(store, monkeypatch, actor, role, admitted):
    from shantytown import actor_identity, cli
    root, _, _ = store
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: None)
    if actor in {'lea', 'lex'}:
        (root / 'crew' / f'{actor}.json').write_text(json.dumps({'role': role}))
    if actor:
        monkeypatch.setenv('SHANTY_AGENT', actor)
    else:
        monkeypatch.delenv('SHANTY_AGENT', raising=False)
    f = WorkflowForge()
    real_approve = workflow.approve
    def approve(root_arg, target, head, **kwargs):
        assert kwargs['actor'] == actor
        assert kwargs['identity_mode'] == 'compat-unverified'
        # Use the actual CLI card lookup for ordinary callers. Ephemeral and
        # anonymous callers must refuse even if their role lookup were privileged.
        lookup = kwargs['role_of'] if actor in {'lea', 'boss', 'lex'} else lambda _: role
        return real_approve(root_arg, target, head, actor=actor, role_of=lookup,
                                identity_mode=kwargs['identity_mode'], gh=f.gh,
                                run=f.run, verdict=lambda *args: f.proof)
    monkeypatch.setattr(workflow, 'approve', approve)
    result = cli.main(['--root', str(root), 'agent', 'spawn', '--approve-workflow',
                       'o/n#7', '--head', HEAD])
    assert result == (cli.OK if admitted else cli.REFUSED)
    assert bool(f.calls) == admitted


def test_cli_failed_auth_never_falls_back(store, monkeypatch):
    from shantytown import actor_identity, cli
    root, _, _ = store
    monkeypatch.setenv('SHANTY_AGENT', 'boss')
    def failed():
        raise actor_identity.IdentityError('installed policy authentication failed')
    monkeypatch.setattr(actor_identity, 'authenticated_actor', failed)
    monkeypatch.setattr(workflow, 'approve', lambda *a, **kw: pytest.fail('no fallback'))
    assert cli.main(['--root', str(root), 'agent', 'spawn', '--approve-workflow',
                     'o/n#7', '--head', HEAD]) == cli.REFUSED


@pytest.mark.parametrize('approval', [True, False], ids=['approve', 'awaiting'])
@pytest.mark.parametrize('fault', ['denied', 'missing', 'mismatch', 'timeout'])
def test_publication_refusal_leaves_workflow_retryable(
        tmp_path, monkeypatch, publication_tool, approval, fault):
    from shantytown import actor_identity, github_publication

    f = WorkflowForge()
    f.settings.update(id=1, full_name='o/n')
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: 'manager')
    monkeypatch.setenv('SHANTY_AGENT', 'manager')

    def attempt():
        if approval:
            return f.approve(tmp_path)
        return workflow.auto.arm('o/n', 7, HEAD, root=tmp_path, gh=f.gh, run=f.run, verdict=f.proof)

    def refuse(*args, **kwargs):
        if fault == 'timeout':
            raise TimeoutError
        return CompletedProcess(args, 1, b'', b'')

    with monkeypatch.context() as patch:
        if fault in ('missing', 'mismatch'):
            patch.setattr(actor_identity, 'authenticated_actor',
                          lambda: None if fault == 'missing' else 'different')
        else:
            patch.setattr(github_publication.subprocess, 'run', refuse)
        with pytest.raises(github_publication.Refused):
            attempt()
    assert not f.calls and not f.comments
    ledger = eph.ledger_dir(tmp_path)
    for name in ('workflow-approvals', 'workflow-awaiting', 'pr-events'):
        assert not (ledger / f'{name}.jsonl').exists()

    expected = 'enqueued' if approval else 'awaiting-lead-approval'
    assert attempt()[0] == attempt()[0] == expected
    assert len(f.calls) == int(approval)
    assert len(publication_tool) == len(f.comments) == 1
    request = publication_tool[0]
    assert request['agent'] == 'manager' and request['target'] == 'issues/7'
    assert f.comments == [f"{request['body']}\n\n{github_publication._MARKER}`manager`"]


@pytest.mark.parametrize('dry_run', [False, True])
def test_approval_without_policy_names_it_before_any_read_or_effect(
        tmp_path, monkeypatch, publication_tool, dry_run):
    from shantytown import actor_identity
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: None)
    # A claimed name is not a proven one, and must not be used as such.
    monkeypatch.setenv('SHANTY_AGENT', 'manager')
    f = WorkflowForge()
    f.gh = lambda path: pytest.fail('must refuse before reading')
    with pytest.raises(eph.Refused, match='identity policy'):
        f.approve(tmp_path, identity_mode='compat-unverified', dry_run=dry_run)
    assert not f.calls and not f.comments and not publication_tool
    assert not (eph.ledger_dir(tmp_path) / 'workflow-approvals.jsonl').exists()


def test_completed_compat_approval_still_reconciles_after_yupana_arrives(tmp_path, monkeypatch):
    from shantytown import actor_identity, github_publication
    f = WorkflowForge()
    assert f.approve(tmp_path, identity_mode='compat-unverified')[0] == 'enqueued'
    monkeypatch.setattr(github_publication, 'installed', lambda: '/tools/yupana')
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: None)
    assert f.approve(tmp_path, identity_mode='compat-unverified')[0] == 'enqueued'
    assert len(f.calls) == len(f.comments) == 1


def test_waiting_notice_without_policy_refuses_and_blocks_nothing(tmp_path, monkeypatch, publication_tool):
    from shantytown import actor_identity
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: None)
    monkeypatch.setenv('SHANTY_AGENT', 'manager')

    def arm(f):
        return workflow.auto.arm('o/n', 7, HEAD, root=tmp_path, gh=f.gh, run=f.run, verdict=f.proof)

    f = WorkflowForge()
    for _ in range(2):
        with pytest.raises(eph.Refused, match='identity policy'):
            arm(f)
    assert not f.calls and not f.comments and not publication_tool
    assert not (eph.ledger_dir(tmp_path) / 'workflow-awaiting.jsonl').exists()
    # Ordinary work sends no notice, so the same host still lands it.
    ordinary = WorkflowForge()
    ordinary.changed = [{'filename': 'src/main.py', 'status': 'modified'}]
    assert arm(ordinary)[0] in {'enqueued', 'auto-merge'}


def test_drain_passes_a_refused_waiting_notice(store, tmp_path, monkeypatch, publication_tool):
    from shantytown import actor_identity, cli, pr_events as pe
    from test_ephemeral import _st
    from test_pr_auto_merge import no_open_prs
    root, _, _ = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda e, **kw: '')
    monkeypatch.setattr(actor_identity, 'authenticated_actor', lambda: 'boss')
    f = WorkflowForge()

    def admit(a, repo, pr, head):
        if pr == 7:
            # Only the notice lacks a name here; the drain's own admission is not under test.
            with monkeypatch.context() as patch:
                patch.setattr(actor_identity, 'authenticated_actor', lambda: None)
                return workflow.auto.arm(repo, pr, head, root=root, gh=f.gh, run=f.run, verdict=f.proof)
        return 'enqueued', 'queued'

    monkeypatch.setattr(cli, '_spawn_auto_merge', admit)
    events = [dict(event_id=pe.event_id('o/n', pr, HEAD, 'auto-merge'), repo='o/n', pr=pr, head=HEAD,
                   job='auto-merge', item='it-1', reason='review-satisfied') for pr in (7, 8)]
    path = tmp_path / 'events.jsonl'
    path.write_text(''.join(json.dumps(event) + '\n' for event in events))
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    settled = [json.loads(line) for line in
               (eph.ledger_dir(root) / 'pr-events.jsonl').read_text().splitlines()]
    assert {row['pr']: row['outcome'] for row in settled} == {7: 'refused', 8: 'admitted'}
    assert 'identity policy' in settled[0]['detail']
    assert not f.comments
