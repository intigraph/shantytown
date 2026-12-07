"""Recovery checkpoints preserve source and keep failed publication falsifiable."""
import subprocess

import pytest

from shantytown import config, ephemeral as eph, task_checkpoint as checkpoint
from shantytown import job_validation
from shantytown.tooling import BEGIN, END


def git(ws, *args):
    return subprocess.run(['git', '-C', str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path):
    ws = tmp_path / 'source'
    ws.mkdir()
    git(ws, 'init', '-q', '-b', 'main')
    git(ws, 'config', 'user.email', 'test@example.org')
    git(ws, 'config', 'user.name', 'Test')
    (ws / 'module.py').write_text('original\n')
    (ws / 'AGENTS.md').write_text('# Instructions\n')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'initial')
    base = git(ws, 'rev-parse', 'HEAD')
    name = 'eph-task-abc123'
    git(ws, 'checkout', '-qb', f'wt/{name}')
    rec = dict(name=name, job='task', state=eph.LIVE, item='sample', repo='owner/repo',
               forge='github', workspace=str(ws), spawned_at=1, worktree_base_sha=base)
    root = tmp_path / 'state'
    eph.write(root, rec)
    return root, ws, rec


def test_snapshot_commits_source_and_excludes_projected_kit(source):
    _, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    (ws / 'new.py').write_text('new\n')
    (ws / '.codex').mkdir()
    (ws / '.codex/hooks.json').write_text('{}')
    (ws / 'AGENTS.md').write_text(f'# Instructions\n\n{BEGIN}\nprojected\n{END}\n')
    head = checkpoint.snapshot(rec)
    assert head != rec['worktree_base_sha']
    assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'
    assert git(ws, 'show', 'HEAD:new.py') == 'new'
    assert git(ws, 'show', 'HEAD:AGENTS.md') == '# Instructions'
    assert '.codex/hooks.json' not in git(ws, 'ls-tree', '-r', '--name-only', 'HEAD')


def test_snapshot_refuses_staged_kit_without_commit(source):
    _, ws, rec = source
    (ws / '.codex').mkdir()
    (ws / '.codex/hooks.json').write_text('{}')
    git(ws, 'add', '.codex')
    with pytest.raises(eph.Refused, match='staged launcher'):
        checkpoint.snapshot(rec)
    assert git(ws, 'rev-parse', 'HEAD') == rec['worktree_base_sha']


@pytest.mark.parametrize('cause', ['timeout', 'turn-bound', 'hold-refusal', 'blocked', 'done'])
def test_every_finish_path_checkpoints_before_teardown(source, monkeypatch, cause):
    root, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    calls = []

    def publish(record, head, **kwargs):
        assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'
        calls.append('publish')
        return dict(repo=record['repo'], pr=7, branch=f"wt/{record['name']}", head=head, verified=True)

    monkeypatch.setattr(checkpoint, 'publish', publish)
    monkeypatch.setattr(eph, 'run_end', lambda *a: None)
    monkeypatch.setattr(eph, 'notify', lambda *a, **k: [])
    def teardown(name):
        saved = eph.read(root, name)
        assert saved['end_publication']['state'] == 'published'
        assert saved['publication']['head'] == git(ws, 'rev-parse', 'HEAD')
        calls.append('teardown')
    eph.finish(root, rec['name'], 'done' if cause == 'done' else 'blocked', '', cause,
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=teardown, now=2)
    assert calls == ['publish', 'teardown']


def test_publication_refusal_is_retained_without_retry(source, monkeypatch):
    root, _, rec = source
    rec['publication_refusal'] = 'policy hold'
    monkeypatch.setattr(checkpoint, 'publish', lambda *a, **k: pytest.fail('bypassed refusal'))
    assert 'unpublished' in checkpoint.preserve(root, rec, api=None)
    assert 'policy hold' in eph.read(root, rec['name'])['end_publication']['reason']
    assert checkpoint.preserve(root, rec, api=None) == ''


def test_lost_publication_reply_is_recorded_once(source, monkeypatch):
    root, ws, rec = source
    (ws / 'module.py').write_text('unfinished\n')
    calls = []
    def lost(*a, **k):
        calls.append(1)
        raise TimeoutError('acknowledgement unknown')
    monkeypatch.setattr(checkpoint, 'publish', lost)
    assert 'unpublished' in checkpoint.preserve(root, rec, api=None)
    assert checkpoint.preserve(root, rec, api=None) == ''
    assert calls == [1]
    assert git(ws, 'show', 'HEAD:module.py') == 'unfinished'


def test_respawn_resumes_only_same_item_repository_and_forge(source):
    root, _, rec = source
    rec.update(result={'verdict': 'blocked'}, publication={'pr': 7, 'verified': True})
    eph.write(root, rec)
    new = {**rec, 'name': 'eph-task-def456', 'publication': None, 'result': None}
    checkpoint.resume(root, new)
    assert new['pr'] == 7 and new['resumed_from'] == rec['name']
    other = {**new, 'repo': 'other/repo'}
    other.pop('pr')
    checkpoint.resume(root, other)
    assert 'pr' not in other


@pytest.mark.parametrize('status', [0, 7])
def test_focused_validation_publishes_only_on_success(monkeypatch, status):
    calls = []
    def validate(workspace, command, **kwargs):
        assert command == ['pytest', '-q']
        assert kwargs['prepare'] == 'export CHECK_READY=yes'
        calls.append('validate')
        return status
    monkeypatch.setattr(job_validation, 'validate', validate)
    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='a' * 40 + '\n')
    monkeypatch.setattr(job_validation.subprocess, 'run', run)
    assert job_validation.main(['--focused', '--prepare', 'export CHECK_READY=yes',
                                '--', 'pytest', '-q']) == status
    assert calls[0] == 'validate'
    assert len(calls) == (3 if status == 0 else 1)
    if status == 0:
        assert calls[-1] == ['st', 'agent', 'spawn', '--publish', '--head', 'a' * 40]


def test_publish_first_configuration_defaults_on_and_rejects_non_bool(tmp_path):
    assert config._ephemeral(tmp_path, {}).task_publish_first is True
    assert config._ephemeral(tmp_path, {'task_publish_first': False}).task_publish_first is False
    with pytest.raises(config.ConfigError, match='must be true or false'):
        config._ephemeral(tmp_path, {'task_publish_first': 'yes'})


@pytest.mark.parametrize('moved', [False, True])
def test_new_checkpoint_uses_draft_preflight_and_checks_actual_head(source, monkeypatch, moved):
    _, ws, rec = source
    head = git(ws, 'rev-parse', 'HEAD')
    seen = []
    def create(*args, **kwargs):
        seen.append(kwargs)
        return {'number': 7, 'created': 'https://github.com/owner/repo/pull/7'}
    monkeypatch.setattr(checkpoint.preflight, 'run', create)
    def api(path):
        return dict(number=7, state='open', draft=True, author_association='OWNER',
                    head=dict(ref=f"wt/{rec['name']}", sha='b' * 40 if moved else head,
                              repo={'full_name': rec['repo']}),
                    base=dict(ref='main', repo={'full_name': rec['repo']}))
    if moved:
        with pytest.raises(eph.Refused, match='UNKNOWN'):
            checkpoint.publish(rec, head, api=api)
    else:
        receipt = checkpoint.publish(rec, head, api=api)
        assert receipt['head'] == head and receipt['verified'] is True
    assert seen[0]['create'] is True and seen[0]['draft'] is True


def test_unchanged_task_does_not_open_empty_pr(source, monkeypatch):
    root, _, rec = source
    monkeypatch.setattr(checkpoint, 'publish', lambda *a, **k: pytest.fail('empty draft'))
    assert checkpoint.preserve(root, rec, api=None) == 'end publication: no-work'
    assert eph.read(root, rec['name'])['end_publication']['state'] == 'no-work'
