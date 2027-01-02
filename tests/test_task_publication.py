"""Real disposable Git refs/hooks; only forge metadata and URL identity are fake."""
import json
import subprocess
from pathlib import Path

import pytest

from shantytown import ephemeral as eph, task_publication as pub
from test_ephemeral import store  # noqa: F401


def git(*args):
    return subprocess.run(['git', '-c', 'maintenance.auto=false', '-c', 'gc.auto=0', *map(str, args)],
                          capture_output=True, text=True, timeout=30)


@pytest.fixture
def repair(tmp_path, monkeypatch):
    from shantytown import pr_auto_merge
    monkeypatch.setattr(pr_auto_merge, "disarm", lambda *a, **k: ("unarmed", "verified"))
    remote, ws = tmp_path / 'remote.git', tmp_path / 'work'
    assert git('init', '--bare', remote).returncode == 0
    assert git('clone', remote, ws).returncode == 0
    for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid')]:
        assert git('-C', ws, 'config', key, value).returncode == 0
    assert git('-C', ws, 'switch', '-c', 'main').returncode == 0
    file = ws / 'source'
    file.write_text('base')
    assert git('-C', ws, 'add', 'source').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'base').returncode == 0
    base = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    assert git('-C', ws, 'switch', '-c', 'feature/fix').returncode == 0
    file.write_text('PR baseline')
    assert git('-C', ws, 'commit', '-am', 'PR baseline').returncode == 0
    tip = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    assert git('-C', ws, 'push', 'origin', 'main', 'feature/fix').returncode == 0
    assert git('-C', ws, 'switch', '-c', 'wt/eph-task-abc123').returncode == 0
    file.write_text('tested fix')
    assert git('-C', ws, 'commit', '-am', 'tested fix').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    # The body names the item: an open PR binds implicitly only when it is the item's own.
    info = dict(visibility='private', number=7, state='open', merged=False, author_association='MEMBER',
                body='Repairs it-1.',
                head=dict(ref='feature/fix', sha=tip, repo=dict(full_name='o/n')),
                base=dict(ref='main', repo=dict(full_name='o/n')))
    rec = dict(name='eph-task-abc123', job='task', state=eph.LIVE, workspace=str(ws), repo='o/n', pr=7)
    rec['publication_binding'] = dict(repo='o/n', pr=7, branch='feature/fix', head=tip)
    calls = []
    def run(*args):
        calls.append(args)
        if args[2:4] == ('remote', 'get-url'):
            return subprocess.CompletedProcess(args, 0, 'https://github.com/o/n.git\n', '')
        return git(*args)
    return rec, head, info, run, calls, remote, base


def test_publishes_actual_pr_ref_not_job_branch_and_leaves_main(repair):
    rec, head, info, run, calls, remote, base = repair
    result = pub.publish(rec, head, gh=lambda _: info, git=run)
    assert result == dict(repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/main').stdout.strip() == base
    pushes = [c for c in calls if c[2] == 'push']
    assert len(pushes) == 1 and pushes[0][-1] == head + ':refs/heads/feature/fix'
    assert '--force-with-lease=refs/heads/feature/fix:' + info['head']['sha'] in pushes[0]
    assert all('--force' not in c and '--no-verify' not in c for c in calls)


def test_task_can_publish_after_checking_out_its_pr_branch(repair):
    rec, head, info, run, calls, remote, _ = repair
    ws = rec['workspace']
    assert git('-C', ws, 'switch', 'feature/fix').returncode == 0
    assert git('-C', ws, 'merge', '--ff-only', head).returncode == 0
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head


@pytest.mark.parametrize('how', ['self-named', 'detached'])
def test_a_self_named_or_detached_job_branch_publishes_the_tested_ff(repair, how):
    """aegis-js1 cause 6: b65bd6, dee80f, 2969c4, 252dbd and e381d5 committed on
    branches they named themselves and needed a hand fast-forward."""
    rec, head, info, run, calls, remote, _ = repair
    ws = rec['workspace']
    if how == 'self-named':
        assert git('-C', ws, 'switch', '-c', 'eph-task-abc123-repair').returncode == 0
    else:
        assert git('-C', ws, 'switch', '--detach', head).returncode == 0
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    assert len([c for c in calls if c[2] == 'push']) == 1


@pytest.mark.parametrize('fault', ['missing-pin', 'wrong-repo', 'wrong-pr', 'local-main',
                                 'fork', 'moved-ancestor', 'renamed'])
def test_launch_lease_and_source_branch_are_enforced_before_any_push(repair, fault):
    rec, head, info, run, calls, remote, _ = repair
    tip = info['head']['sha']
    if fault == 'missing-pin': rec.pop('publication_binding')
    elif fault == 'wrong-repo': rec['publication_binding']['repo'] = 'other/n'
    elif fault == 'wrong-pr': rec['publication_binding']['pr'] = 8
    elif fault == 'local-main':
        assert git('-C', rec['workspace'], 'branch', '-f', 'main', head).returncode == 0
        assert git('-C', rec['workspace'], 'switch', 'main').returncode == 0
    elif fault == 'fork': info['head']['repo']['full_name'] = 'other/n'
    elif fault == 'moved-ancestor':
        # Even an advanced remote tip already contained in tested HEAD is a
        # moved launch lease, not permission to overwrite another job's work.
        info['head']['sha'] = head
    elif fault == 'renamed': info['head']['ref'] = 'feature/renamed'
    with pytest.raises(eph.Refused):
        pub.publish(rec, head, gh=lambda _: info, git=run)
    assert not [c for c in calls if c[2] == 'push']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == tip


@pytest.mark.parametrize('association', ['MEMBER', 'CONTRIBUTOR', 'NONE', None])
def test_spawn_records_existing_pr_launch_binding(store, repair, monkeypatch, association):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _, _, info, _, _, remote, _ = repair
    info['author_association'] = association
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', remote, info['head']['sha']).returncode == 0
    monkeypatch.setattr(cli, '_gh_json', lambda path: {'full_name': 'o/n'}
                        if path == 'repos/o/n' else info)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--pr', '7',
               '--item', 'it-1', '--head', info['head']['sha']) == cli.OK
    rec, = eph.records(root)
    assert rec['publication_binding'] == dict(repo='o/n', pr=7, branch='feature/fix',
                                             head=info['head']['sha'])
    assert info['head']['sha'] in eph.prompt(rec)
    assert len(launched) == 1


@pytest.mark.parametrize('fault', ['fork', 'closed', 'base', 'wrong-head'])
def test_spawn_refuses_unsafe_publication_target_before_launch(store, repair, monkeypatch, fault):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _, _, info, _, _, _, _ = repair
    if fault == 'fork': info['head']['repo']['full_name'] = 'other/n'
    elif fault == 'closed': info['state'] = 'closed'
    elif fault == 'base': info['head']['ref'] = 'main'
    monkeypatch.setattr(cli, '_gh_json', lambda path: {'full_name': 'o/n'}
                        if path == 'repos/o/n' else info)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--pr', '7',
               '--item', 'it-1', '--head',
               'b' * 40 if fault == 'wrong-head' else info['head']['sha']) == cli.REFUSED
    assert launched == []


@pytest.mark.parametrize('fault', ['hook', 'dirty', 'untracked', 'wrong-head', 'fork', 'base', 'diverged', 'moved', 'push-url'])
def test_unsafe_publication_never_updates_pr(repair, fault):
    rec, head, info, run, calls, remote, base = repair
    tip = info['head']['sha']
    if fault == 'hook':
        hook = Path(rec['workspace']) / '.git' / 'hooks' / 'pre-push'
        hook.write_text('#!/bin/sh\nexit 1\n'); hook.chmod(0o755)
    elif fault == 'dirty':
        (Path(rec['workspace']) / 'source').write_text('untested')
    elif fault == 'untracked':
        (Path(rec['workspace']) / 'untested-new-source').write_text('uncommitted')
    elif fault == 'wrong-head': head = 'a' * 40
    elif fault == 'fork': info['head']['repo']['full_name'] = 'other/n'
    elif fault == 'base': info['head']['ref'] = 'main'
    elif fault == 'diverged':
        tree = git('-C', rec['workspace'], 'rev-parse', tip + '^{tree}').stdout.strip()
        tip = git('-C', rec['workspace'], 'commit-tree', tree, '-p', tip, '-m', 'parallel fix').stdout.strip()
        assert git('-C', rec['workspace'], 'push', 'origin', tip + ':refs/heads/feature/fix').returncode == 0
        info['head']['sha'] = tip
    elif fault == 'push-url':
        original = run
        def run(*args):
            if args[2:6] == ('remote', 'get-url', '--push', '--all'):
                return subprocess.CompletedProcess(args, 0, 'https://github.com/other/n.git\n', '')
            return original(*args)
    count = [0]
    def gh(_):
        count[0] += 1
        if fault == 'moved' and count[0] > 1:
            return dict(info, head=dict(info['head'], ref='other-branch'))
        return info
    with pytest.raises(eph.Refused):
        pub.publish(rec, head, gh=gh, git=run)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == tip


def test_lost_push_reply_is_unknown_and_does_not_retry(repair):
    rec, head, info, run, calls, remote, _ = repair
    def lost(*args):
        result = run(*args)
        if args[2] == 'push':
            assert result.returncode == 0
            raise subprocess.TimeoutExpired('git push', 60)
        return result
    with pytest.raises(eph.Refused, match='acknowledgement UNKNOWN'):
        pub.publish(rec, head, gh=lambda _: info, git=lost)
    assert len([c for c in calls if c[2] == 'push']) == 1
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head


def test_publish_cli_is_bound_to_its_live_task_identity(repair, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, _ = repair
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    # No pane identity can never invoke task publication.
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: None)
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: None)
    monkeypatch.setattr(pub, 'publish', lambda *a, **k: pytest.fail('unbound publication'))
    assert _st(root, '--publish', '--head', head) == cli.REFUSED


def test_task_policy_grants_publish_only_for_its_existing_pr():
    rec = dict(name='eph-task-abc123', job='task', harness='codex', repo='o/n', pr=7, item='it-1')
    rule = '"--publish"'
    assert rule in eph.codex_job_rules(rec, unattended=False)
    assert rule not in eph.codex_job_rules(dict(rec, pr=None), unattended=False)
    assert rule in eph.codex_job_rules(dict(rec, job='triage'), unattended=False)
    assert rule not in eph.codex_job_rules(dict(rec, job='triage', pr=None), unattended=False)
    assert eph.codex_job_rules(dict(rec, uid_binding={'uid': 1}), unattended=False) is None


def test_lost_readback_is_unknown_after_one_push(repair):
    rec, head, info, run, calls, remote, _ = repair
    def unreadable(*args):
        if args[2] == 'ls-remote':
            return subprocess.CompletedProcess(args, 1, '', 'unavailable')
        return run(*args)
    with pytest.raises(eph.Refused, match='read-back UNKNOWN'):
        pub.publish(rec, head, gh=lambda _: info, git=unreadable)
    assert len([c for c in calls if c[2] == 'push']) == 1
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head


@pytest.mark.parametrize('override', [dict(job='merge'), dict(state=eph.DONE), dict(uid_binding={'uid': 1})])
def test_other_jobs_or_protected_uid_cannot_publish(repair, override):
    rec, head, info, run, calls, remote, _ = repair
    with pytest.raises(eph.Refused, match='live attended task'):
        pub.publish(dict(rec, **override), head, gh=lambda _: pytest.fail('no forge read'),
                    git=lambda *a: pytest.fail('no Git action'))


def test_publish_cli_dispatches_only_its_bound_task(repair, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, _ = repair
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    published = []
    monkeypatch.setattr(pub, 'publish', lambda record, sha, **k: published.append((record, sha)) or dict(verified=True, head=sha, repo=rec['repo'], pr=rec['pr'], branch=rec['publication_binding']['branch']))
    assert _st(root, '--publish', '--head', head) == cli.OK
    assert published == [(rec, head)]


def test_provisioned_kit_does_not_strand_a_clean_repair(repair):
    rec, head, info, run, calls, remote, _ = repair
    kit = Path(rec['workspace']) / '.agents'
    kit.mkdir()
    (kit / 'runtime.json').write_text('{}')
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified'] is True


def test_atomic_lease_refuses_move_after_final_forge_read_even_when_ff(repair):
    rec, head, info, run, calls, remote, base = repair
    original_tip = info['head']['sha']
    def racing(*args):
        if args[2] == 'push':
            # Move to another ancestor immediately before the native push: an
            # ordinary FF push would overwrite this owner change successfully.
            assert git('--git-dir', remote, 'update-ref', 'refs/heads/feature/fix', base, original_tip).returncode == 0
        return run(*args)
    with pytest.raises(eph.Refused):
        pub.publish(rec, head, gh=lambda _: info, git=racing)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == base
    assert len([c for c in calls if c[2] == 'push']) == 1


def test_attended_pr_triage_publishes_with_the_same_ff_guard(repair):
    rec, head, info, run, calls, remote, base = repair
    rec.update(job='triage', head=info['head']['sha'])
    info.update(author_association='MEMBER', labels=[], draft=False)
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head


@pytest.mark.parametrize('job', ['task', 'triage'])
@pytest.mark.parametrize('readonly_controller', [False, True])
def test_publish_cli_persists_receipt_after_verified_push(repair, monkeypatch, job, readonly_controller):
    from shantytown import cli
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, _ = repair
    rec.update(job=job, head=info['head']['sha'])
    info.update(labels=[], draft=False)
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    eph.write(root, rec)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(cli, '_publication_api', lambda _: lambda path: info)
    publish = pub.publish
    monkeypatch.setattr(pub, 'publish', lambda *a, **k: publish(*a, **k, git=run))
    if readonly_controller:
        def readonly(*args):
            raise OSError(30, 'Read-only file system')
        monkeypatch.setattr(eph, 'lock', readonly)
    assert _st(root, '--publish', '--head', head) == cli.OK
    from shantytown import publication_receipt
    receipt = json.loads((Path(rec['workspace']) / publication_receipt.FILE).read_text())
    assert 'publication' not in eph.read(root, rec['name'])
    assert receipt['publication'] == dict(
        repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head
    assert len([c for c in calls if c[2] == 'push']) == 1


@pytest.mark.parametrize('new_task', [False, True])
def test_publish_cli_preserves_refusal_with_readonly_controller(repair, monkeypatch, capsys, new_task):
    from shantytown import cli, task_checkpoint
    from test_ephemeral import _st
    rec, head, _, _, _, _, _ = repair
    if new_task:
        rec.pop('pr')
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    eph.write(root, rec)
    before = eph.read(root, rec['name'])
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])

    def refused(*args, **kwargs):
        raise eph.Refused('binding-moved')

    def readonly(*args, **kwargs):
        raise OSError(30, 'Read-only file system')

    monkeypatch.setattr(pub, 'publish', refused)
    monkeypatch.setattr(task_checkpoint, 'publish', refused)
    monkeypatch.setattr(eph, 'lock', readonly)
    assert _st(root, '--publish', '--head', head) == cli.REFUSED
    assert capsys.readouterr().err.strip() == 'refused: binding-moved'
    assert eph.read(root, rec['name']) == before


@pytest.mark.parametrize('fault', ['hold', 'outside', 'head'])
def test_pr_triage_publication_rechecks_ownership_hold_and_observed_head(repair, fault):
    rec, head, info, run, calls, remote, base = repair
    rec.update(job='triage', head=info['head']['sha'])
    info.update(author_association='MEMBER', labels=[], draft=False)
    if fault == 'hold': info['labels'] = [dict(name='hold')]
    if fault == 'outside': info['author_association'] = 'NONE'
    if fault == 'head': rec['head'] = 'b' * 40
    with pytest.raises(eph.Refused, match='ownership, holds or observed head'):
        pub.publish(rec, head, gh=lambda _: info, git=run)
    assert not any(c[2] == 'push' for c in calls)


def test_public_metadata_refusal_then_own_amend_publishes_once(repair, monkeypatch):
    from types import SimpleNamespace
    from shantytown import publication_text
    rec, head, info, run, calls, remote, base = repair
    info['visibility'] = 'public'
    monkeypatch.setattr(publication_text, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'private-ticket-\d+'}))
    monkeypatch.setattr(publication_text, 'item_checker', lambda: lambda _: False)
    ws = rec['workspace']
    assert git('-C', ws, 'commit', '--amend', '-m', 'fix: private-ticket-123').returncode == 0
    dirty = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    with pytest.raises(eph.Refused, match='configured-tracker-id'):
        pub.publish(rec, dirty, gh=lambda _: info, git=run)
    assert not [c for c in calls if c[2] == 'push']
    assert git('-C', ws, 'commit', '--amend', '-m', 'fix: repair check').returncode == 0
    clean = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    assert pub.publish(rec, clean, gh=lambda _: info, git=run)['verified']
    assert len([c for c in calls if c[2] == 'push']) == 1


def test_injected_files_are_ignored_but_source_is_not(repair):
    from shantytown.workspace_kit import exclude_projections
    rec, *_ = repair
    ws = Path(rec['workspace'])
    assert git('-C', ws, 'status', '--porcelain').stdout == ''
    for name in ('.agents/hooks.json', '.bobbin/config.toml', '.claude/skills/test',
                 '.mcp.json', '.shantytown-tooling.json', '.work/test'):
        path = ws / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('injected')
    assert git('-C', ws, 'status', '--porcelain').stdout
    exclude_projections(ws)
    before = (ws / '.git/info/exclude').read_text()
    exclude_projections(ws)
    assert (ws / '.git/info/exclude').read_text() == before
    assert git('-C', ws, 'status', '--porcelain').stdout == ''
    (ws / 'source').write_text('uncommitted source')
    assert ' M source' in git('-C', ws, 'status', '--porcelain').stdout


def test_blocked_repair_bundle_restores_exact_commit(repair, tmp_path):
    from shantytown.triage_repair import preserve
    rec, head, info, run, calls, remote, base = repair
    saved = preserve(tmp_path / 'ledger', rec)
    assert saved['head'] == head
    restored = tmp_path / 'restored'
    assert git('clone', remote, restored).returncode == 0
    assert git('-C', restored, 'fetch', saved['path'], 'HEAD').returncode == 0
    assert git('-C', restored, 'rev-parse', 'FETCH_HEAD').stdout.strip() == head
    assert git('-C', restored, 'merge-base', '--is-ancestor', saved['base'], head).returncode == 0


@pytest.mark.parametrize('source', ['description', 'comment', 'brief'])
def test_item_link_adopts_reads_and_publishes_existing_pr(store, repair, monkeypatch, source):
    from types import SimpleNamespace
    from shantytown import cli, job_reads, work_item
    from test_ephemeral import _st
    root, _, launched = store
    _, head, info, run, calls, remote, _ = repair
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', remote, info['head']['sha']).returncode == 0
    link = 'Repair https://github.com/o/n/pull/7'
    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(description=link if source == 'description' else '', notes='')
        return link if source == 'brief' else ''
    monkeypatch.setattr(cli, '_spawn_item_context', context)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [{'body': link}] if source == 'comment' else [])
    monkeypatch.setattr(cli, '_gh_json', lambda path: {'full_name': 'o/n'} if path == 'repos/o/n' else info)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    rec, = eph.records(root)
    assert rec['pr'] == 7
    assert rec['pr_adoption']['binding'] == rec['publication_binding']
    assert rec['publication_binding']['head'] == info['head']['sha']
    assert len(launched) == 1
    assert json.loads(job_reads.read(rec, 'pr', request=lambda _: json.dumps(info))) == info
    # Use the disposable repair checkout containing a tested descendant of the
    # adopted SHA; publication still uses the spawn-produced lease and identity.
    rec['workspace'] = repair[0]['workspace']
    moved = dict(info, head=dict(info['head'], sha=head))
    with pytest.raises(eph.Refused, match='moved since task launch'):
        pub.publish(rec, head, gh=lambda _: moved, git=run)
    assert not [c for c in calls if c[2] == 'push']
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    assert all('--force' not in c and '--no-verify' not in c for c in calls)


@pytest.mark.parametrize('links', [
    'https://github.com/o/n/pull/7 https://github.com/o/n/pull/8',
])
def test_ambiguous_item_pr_refuses_before_launch(store, repair, monkeypatch, links):
    from types import SimpleNamespace
    from shantytown import cli, work_item
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(description=links, notes='')
        return ''
    monkeypatch.setattr(cli, '_spawn_item_context', context)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [])
    monkeypatch.setattr(cli, '_gh_json', lambda path: {'full_name': 'o/n'} if path == 'repos/o/n'
                        else dict(info, number=int(path.rsplit('/', 1)[-1])))
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.REFUSED
    assert launched == []


@pytest.mark.parametrize('links', [
    'https://github.com/other/n/pull/7',
    'https://other.example/o/n/pull/7',
    'see other/n#7 for the pin',
])
def test_foreign_item_pr_link_starts_a_fresh_branch_task(store, monkeypatch, links):
    # A PR in another repository or forge is not this job's PR. Refusing the
    # whole task on it blocked new work with nothing to bind.
    from types import SimpleNamespace
    from shantytown import cli, work_item
    from test_ephemeral import _st
    root, _, launched = store
    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(description=links, notes='')
        return ''
    monkeypatch.setattr(cli, '_spawn_item_context', context)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [])
    looked = []
    monkeypatch.setattr(cli, '_gh_json', lambda path: looked.append(path) or {'full_name': 'o/n'})
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    rec, = eph.records(root)
    assert rec['pr'] is None
    assert 'pr_adoption' not in rec
    assert not [p for p in looked if '/pulls/' in p]
    assert len(launched) == 1


def test_foreign_link_is_skipped_but_a_same_repo_link_still_binds(repair):
    info = repair[2]
    seen = []
    def gh(path):
        seen.append(path)
        return dict(info, number=int(path.rsplit('/', 1)[-1]))
    assert pub.linked_pr('o/n', ['https://github.com/other/n/pull/3 o/n#7'], gh=gh) == 7
    assert seen == ['repos/o/n/pulls/7']
    assert pub.linked_pr('o/n', ['https://github.com/other/n/pull/3'], gh=gh) is None


def test_link_discovery_deduplicates_and_ignores_closed_prs(repair):
    info = repair[2]
    assert pub.linked_pr('o/n', ['o/n#7 https://github.com/o/n/pull/7 o/n#8'],
                         gh=lambda path: dict(info, number=int(path.rsplit('/', 1)[-1]),
                                              state='closed' if path.endswith('/8') else 'open')) == 7


@pytest.mark.parametrize('failure,expected', [
    ('missing', 'SHANTY_FORGE_TOKEN or SHANTY_FORGE_TOKEN_FILE'),
    ('file', '0600 token file'),
    ('resolver', 'declared forge_token_ref resolver failed'),
    ('forbidden', 'HTTP 403'),
    ('missing-pr', 'HTTP 404'),
    ('transport', 'transport OSError'),
    ('unsafe', 'read failure ValueError'),
])
def test_launch_binding_names_safe_cause_without_secret_or_response(monkeypatch, failure, expected):
    from shantytown import cli, pr_preflight as pre
    errors = {
        'missing': pre.Refused('Forgejo PR authentication unavailable: set SHANTY_FORGE_TOKEN or SHANTY_FORGE_TOKEN_FILE'),
        'file': pre.Refused('Forgejo PR authentication unavailable: SHANTY_FORGE_TOKEN_FILE must be a readable 0600 regular file containing a nonempty single-line token'),
        'resolver': pre.Refused('Forgejo PR authentication unavailable: forge_token_ref resolution failed'),
        'forbidden': pre.ForgejoError('GET', 'repos/owner/repo/pulls/7', 1, 403, 'token secret-response'),
        'missing-pr': pre.ForgejoError('GET', 'repos/owner/repo/pulls/7', 1, 404, 'token secret-response'),
        'transport': OSError('token secret-response'),
        'unsafe': ValueError('token secret-response'),
    }
    def read(path):
        raise errors[failure]
    monkeypatch.setattr(cli, '_lifecycle_api', lambda _: read)
    with pytest.raises(eph.Refused) as caught:
        cli._spawn_task_publication_binding(dict(forge='forgejo', repo='owner/repo', pr=7))
    assert expected in str(caught.value)
    assert 'secret-response' not in str(caught.value)
    assert caught.value.__cause__ is errors[failure]


def test_forgejo_launch_binding_keeps_in_repository_head_lease(monkeypatch):
    from shantytown import cli
    info = dict(number=7, state='open', merged=False,
                head=dict(ref='repair', sha='a' * 40, repo=dict(full_name='owner/repo')),
                base=dict(ref='main', repo=dict(full_name='owner/repo')))
    monkeypatch.setattr(cli, '_lifecycle_api', lambda _: lambda path: info)
    rec = dict(forge='forgejo', repo='owner/repo', pr=7)
    assert cli._spawn_task_publication_binding(rec) == dict(repo='owner/repo', pr=7, branch='repair', head='a' * 40)
    info['head']['repo']['full_name'] = 'fork/repo'
    with pytest.raises(eph.Refused, match='no fork/base publication'):
        cli._spawn_task_publication_binding(rec)


def test_forgejo_binding_missing_declared_credential_refuses_before_network(monkeypatch):
    from shantytown import cli, deployment_values
    import urllib.request
    for suffix in ('TOKEN', 'TOKEN_FILE', 'AUTH_ERROR'):
        for name in deployment_values.FORGE_KEYS[suffix]:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example.invalid')
    monkeypatch.setattr(urllib.request, 'build_opener', lambda *a: pytest.fail('unauthenticated request'))
    with pytest.raises(eph.Refused, match='SHANTY_FORGE_TOKEN or SHANTY_FORGE_TOKEN_FILE'):
        cli._spawn_task_publication_binding(dict(forge='forgejo', repo='owner/repo', pr=7))


def test_forgejo_publication_reads_native_visibility_and_updates_actual_head(repair):
    rec, head, info, run, calls, remote, base = repair
    rec['forge'] = 'forgejo'
    def native_git(*args):
        if args[2:4] == ('remote', 'get-url'):
            return subprocess.CompletedProcess(args, 0, 'https://forge.example/o/n.git\n', '')
        return run(*args)
    def api(path):
        if path == 'repos/o/n':
            return dict(full_name='o/n', private=True, internal=False)
        assert path == 'repos/o/n/pulls/7'
        return info
    assert pub.publish(rec, head, gh=api, git=native_git)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    assert git('--git-dir', remote, 'rev-parse', 'main').stdout.strip() == base


@pytest.mark.parametrize('refused', [False, True])
def test_publication_disarms_old_head_before_push(repair, monkeypatch, refused):
    from shantytown import pr_auto_merge
    rec, head, info, run, calls, remote, base = repair
    order = []

    def disarm(repo, pr, tip, **kwargs):
        assert (repo, pr, tip) == ('o/n', 7, info['head']['sha'])
        order.append('disarm-readback')
        if refused:
            raise eph.Refused('disarm is unproved')
        return 'unarmed', 'verified'

    def push(*args):
        if args[2] == 'push':
            order.append('push')
            assert order == ['disarm-readback', 'push']
        return run(*args)

    monkeypatch.setattr(pr_auto_merge, 'disarm', disarm)
    if refused:
        with pytest.raises(eph.Refused, match='disarm is unproved'):
            pub.publish(rec, head, gh=lambda _: info, git=push)
        assert order == ['disarm-readback']
        assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == info['head']['sha']
    else:
        assert pub.publish(rec, head, gh=lambda _: info, git=push)['verified']
        assert order == ['disarm-readback', 'push']


@pytest.mark.parametrize('scenario', ['inherited', 'merge-forward', 'new-id', 'new-name'])
def test_public_guard_judges_only_branch_additions(repair, monkeypatch, scenario):
    from types import SimpleNamespace
    from shantytown import publication_text
    rec, _, info, run, calls, remote, _ = repair
    monkeypatch.setattr(publication_text, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'example-ticket-\d+', 'name': r'FAKE_PRIVATE'}))
    monkeypatch.setattr(publication_text, 'item_checker', lambda: lambda _: False)
    info['visibility'] = 'public'
    ws = Path(rec['workspace'])
    assert git('-C', ws, 'switch', 'main').returncode == 0
    (ws / 'inherited').write_text('example-ticket-123\nFAKE_PRIVATE\n')
    assert git('-C', ws, 'add', 'inherited').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'example-ticket-123').returncode == 0
    assert git('-C', ws, 'switch', 'wt/eph-task-abc123').returncode == 0
    assert git('-C', ws, 'merge', '--no-ff', 'main', '-m', 'merge example-ticket-123').returncode == 0
    if scenario == 'inherited':
        tip = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
        assert git('-C', ws, 'push', 'origin', tip + ':refs/heads/feature/fix').returncode == 0
        info['head']['sha'] = rec['publication_binding']['head'] = tip
    text = {'new-id': 'example-ticket-456', 'new-name': 'FAKE_PRIVATE'}.get(scenario, 'safe')
    (ws / 'addition').write_text(text + '\n')
    assert git('-C', ws, 'add', 'addition').returncode == 0
    assert git('-C', ws, 'commit', '-m', 'fix: update source').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    if scenario.startswith('new-'):
        with pytest.raises(eph.Refused, match='added lines: configured-'):
            pub.publish(rec, head, gh=lambda _: info, git=run)
        assert not any(c[2] == 'push' for c in calls)
    else:
        assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
        assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head


@pytest.mark.parametrize('job', ['task', 'triage'])
def test_forgejo_publication_rechecks_real_pr_branch(repair, job):
    rec, head, info, run, calls, remote, base = repair
    rec.update(forge='forgejo', job=job, head=info['head']['sha'])
    info.pop('author_association')
    def request(path):
        if path == 'repos/o/n':
            return dict(full_name='o/n', private=True, internal=False)
        return info
    def forge_git(*args):
        if args[2:4] == ('remote', 'get-url'):
            return subprocess.CompletedProcess(args, 0, 'https://forge.example/o/n.git\n', '')
        return run(*args)
    assert pub.publish(rec, head, gh=request, git=forge_git)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/main').stdout.strip() == base


@pytest.mark.parametrize('job', ['task', 'triage'])
def test_five_path_conflict_merge_publishes_descendant_without_switching(repair, tmp_path, job):
    rec, _, info, run, calls, remote, _ = repair
    rec.update(job=job, head=info['head']['sha'])
    ws = Path(rec['workspace'])
    main = tmp_path / 'main-writer'
    assert git('clone', '--branch', 'main', remote, main).returncode == 0
    for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid')]:
        assert git('-C', main, 'config', key, value).returncode == 0
    paths = [f'conflict-{i}' for i in range(5)]
    for path in paths:
        (main / path).write_text('current main\n')
        (ws / path).write_text('repair branch\n')
    for tree in (main, ws):
        assert git('-C', tree, 'add', *paths).returncode == 0
        assert git('-C', tree, 'commit', '-m', 'Add source files').returncode == 0
    assert git('-C', main, 'push', 'origin', 'main').returncode == 0
    current_main = git('-C', main, 'rev-parse', 'HEAD').stdout.strip()
    branch = git('-C', ws, 'symbolic-ref', 'HEAD').stdout.strip()
    assert git('-C', ws, 'fetch', 'origin').returncode == 0
    assert git('-C', ws, 'merge', 'origin/main').returncode == 1
    assert set(git('-C', ws, 'diff', '--name-only', '--diff-filter=U').stdout.split()) == set(paths)
    assert git('-C', ws, 'restore', '--ours', '--worktree', '--', *paths).returncode == 0
    (ws / paths[0]).write_text('combined resolution\n')
    assert git('-C', ws, 'add', *paths).returncode == 0
    assert git('-C', ws, 'commit', '-m', 'Merge current base and resolve conflicts').returncode == 0
    head = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    assert git('-C', ws, 'symbolic-ref', 'HEAD').stdout.strip() == branch
    for ancestor in (info['head']['sha'], current_main):
        assert git('-C', ws, 'merge-base', '--is-ancestor', ancestor, head).returncode == 0
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    assert git('--git-dir', remote, 'rev-parse', 'main').stdout.strip() == current_main
    assert len([call for call in calls if call[2] == 'push']) == 1


@pytest.mark.parametrize('outcome', ['updated', 'guard-sanitized', 'title-kept'])
def test_publish_cli_sets_pr_body_and_keeps_the_receipt_clean(repair, monkeypatch, capsys, tmp_path, outcome):
    """--publish carries the PR body a job may not gh-edit.

    title-kept: a corrected explicit --publish on a PR that already has a real
    title keeps that title; its kept-title note once rode into the receipt and
    the publication was refused as an invalid receipt."""
    from types import SimpleNamespace
    from shantytown import cli, publication_receipt, publication_text as guard
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, _ = repair
    rec.update(head=info['head']['sha'], item='it-1')
    info.update(labels=[], draft=True, title='wip(task): x', body='old')
    if outcome == 'title-kept':
        info.update(draft=False, title='feat(module): the real scope')
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    eph.write(root, rec)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(guard, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'example-ticket'}, publication_item_prefix='',
        publication_public_forgejo_repos=()))
    monkeypatch.setattr(guard, 'item_checker', lambda: None)
    patches = []

    def api(path, body=None, *, method=None):
        if path == 'repos/o/n':
            visibility = 'public' if outcome == 'guard-sanitized' else 'private'
            return dict(id=1, full_name='o/n', visibility=visibility,
                        private=visibility == 'private', internal=False)
        if body is not None:
            patches.append(body)
            info.update(body)
        # Like the forge, report the branch's real current tip.
        info['head']['sha'] = git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip()
        return info
    monkeypatch.setattr(cli, '_publication_api', lambda _: api)
    publish = pub.publish
    monkeypatch.setattr(pub, 'publish', lambda *a, **k: publish(*a, **k, git=run))
    text = ('Fixed example-ticket.' if outcome == 'guard-sanitized'
            else 'Pre-existing failures\n\n- t::x pre-existing on base')
    body_file = tmp_path / 'body.md'
    body_file.write_text(text)
    capsys.readouterr()
    assert _st(root, '--publish', '--head', head, '--pr-title', 'fix(module): finish it',
               '--pr-body-file', str(body_file)) == cli.OK
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    receipt = json.loads((Path(rec['workspace']) / publication_receipt.FILE).read_text())
    assert receipt['publication'] == dict(repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head
    if outcome == 'title-kept':
        assert printed['metadata'] == ['body'] and 'title_kept' in printed
        assert info['title'] == 'feat(module): the real scope' and info['body'].startswith(text)
    elif outcome == 'updated':
        assert printed['metadata'] == ['body', 'title']
        assert info['title'] == 'fix(module): finish it' and info['body'].startswith(text)
        assert info['draft'] is True                         # draft state untouched
    else:
        # A guarded token is redacted rather than refusing the job's own metadata.
        assert printed['metadata'] == ['body', 'title'] and printed['redacted'] == ['configured-tracker-id']
        assert info['body'] == 'Fixed [redacted].' and 'metadata_refused' not in printed


# --- a job's own earlier publish moves the head past the lease (aegis-n27d.8.2 P4)

def _receipt(rec, head, *, job=None):
    path = Path(rec['workspace']) / '.work' / 'publication-receipt.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'job': job or rec['name'], 'publication': dict(
        repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)}))


def _checkpoint_then_commit(rec, head, info, run, remote):
    """First publish (the focused checkpoint), then more tested work locally."""
    assert pub.publish(rec, head, gh=lambda _: info, git=run)['head'] == head
    info['head']['sha'] = head                       # the forge now shows our checkpoint
    ws = Path(rec['workspace'])
    (ws / 'source').write_text('final tested fix')
    assert git('-C', ws, 'commit', '-am', 'final').returncode == 0
    return git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()


@pytest.mark.parametrize('evidence', ['pending-receipt-file', 'ledger-receipt'])
def test_a_second_publish_after_the_jobs_own_checkpoint_publishes(repair, evidence):
    """Measured: 7 jobs (7.4 h) refused their own final --publish because their
    automatic checkpoint had moved the PR past the launch lease."""
    rec, head, info, run, calls, remote, _ = repair
    final = _checkpoint_then_commit(rec, head, info, run, remote)
    if evidence == 'pending-receipt-file':
        _receipt(rec, head)
    else:
        rec['publication'] = dict(repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)
    assert pub.publish(rec, final, gh=lambda _: info, git=run)['head'] == final
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == final
    pushes = [c for c in calls if c[2] == 'push']
    assert '--force-with-lease=refs/heads/feature/fix:' + head in pushes[-1]   # leases the observed tip


def test_without_own_receipt_a_moved_head_still_refuses(repair):
    rec, head, info, run, calls, remote, _ = repair
    final = _checkpoint_then_commit(rec, head, info, run, remote)
    with pytest.raises(eph.Refused, match='binding moved since task launch'):
        pub.publish(rec, final, gh=lambda _: info, git=run)
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head


@pytest.mark.parametrize('fault', ['other-job', 'not-local', 'renamed-branch'])
def test_a_receipt_never_admits_someone_elses_head(repair, fault):
    rec, head, info, run, calls, remote, base = repair
    final = _checkpoint_then_commit(rec, head, info, run, remote)
    if fault == 'other-job':
        _receipt(rec, head, job='eph-task-ffffff')
    elif fault == 'not-local':
        foreign = 'f' * 40                            # named by a receipt, never in this workspace
        info['head']['sha'] = foreign
        _receipt(rec, foreign)
    else:
        _receipt(rec, head)
        info['head']['ref'] = 'feature/renamed'
    pushes = len([c for c in calls if c[2] == 'push'])
    with pytest.raises(eph.Refused):
        pub.publish(rec, final, gh=lambda _: info, git=run)
    assert len([c for c in calls if c[2] == 'push']) == pushes
    assert git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip() == head


def _linked_item(monkeypatch, info, reads, link='Watch main only. Earlier work: https://github.com/o/n/pull/7'):
    from types import SimpleNamespace
    from shantytown import cli, work_item
    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(description=link, notes='')
        return ''
    monkeypatch.setattr(cli, '_spawn_item_context', context)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [])
    def gh(path):
        reads.append(path)
        return {'full_name': 'o/n'} if path == 'repos/o/n' else info
    monkeypatch.setattr(cli, '_gh_json', gh)


@pytest.mark.parametrize("case", ["merged", "comment", "review", "signed", "explicit"])
def test_task_refuses_landed_or_approved_pr(store, repair, monkeypatch, capsys, case):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    head = info['head']['sha']
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], head).returncode == 0
    _linked_item(monkeypatch, info, [], link='Earlier work: o/n#7')
    if case == 'merged':
        info.update(state='closed', merged=True)
    if case == 'signed':
        info['node_id'] = 'node'
        monkeypatch.setattr(cli, '_spawn_verdict_approval',
                            lambda a, repo, pr, node, sha: {'approved': sha == head})
    read = cli._gh_json

    def gh(path):
        if '/comments?' in path:
            return [dict(author_association='MEMBER', body=f'APPROVE at head {head}')] if case == 'comment' else []
        if '/reviews?' in path:
            return [dict(user=dict(login='reviewer'), state='APPROVED', commit_id=head)] if case in ('review', 'explicit') else []
        return read(path)

    monkeypatch.setattr(cli, '_gh_json', gh)
    args = ['--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1']
    if case == 'explicit':
        args.extend(['--pr', '7'])
    assert _st(root, *args) == cli.REFUSED
    err = capsys.readouterr().err
    assert 'o/n#7' in err and '--despite-landed REASON' in err
    assert ('already merged' if case == 'merged' else head[:12]) in err
    assert not launched and not eph.records(root)
    assert _st(root, *args, '--despite-landed', 'next slice') == cli.OK
    rec, = eph.records(root)
    assert rec['preflight_overrides']['landed'] == 'next slice'
    assert rec.get('pr') == (None if case == 'merged' else 7)


@pytest.mark.parametrize('explicit', [True, False])
def test_only_an_explicit_pr_passes_a_waiting_branch(store, repair, monkeypatch, capsys, explicit):
    """A fix round on the pull request somebody opened is not a second build."""
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], info['head']['sha']).returncode == 0
    _linked_item(monkeypatch, info, [], link='Earlier work: o/n#7')
    eph.write(root, dict(name='eph-task-abc124', job='task', item='it-1', repo='o/n', state=eph.DONE,
                         spawned_at=1, ended_at=2,
                         result=dict(verdict='done', cause='report', summary='done'),
                         end_publication=dict(state='pushed', branch='wt/eph-task-abc124', head='d' * 40)))
    args = ['--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1']
    if explicit:
        assert _st(root, *args, '--pr', '7') == cli.OK and len(launched) == 1
        return
    assert _st(root, *args) == cli.REFUSED
    err = capsys.readouterr().err
    assert 'wt/eph-task-abc124' in err and 'pass --pr N' in err and not launched


def test_unattended_task_refuses_approved_explicit_pr(store, repair, monkeypatch, capsys):
    from shantytown import cli, job_launch
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    head = info['head']['sha']
    (root / 'shantytown.toml').write_text(
        '[ephemeral]\nunattended = true\nunattended_uid_ready = true\nrequire_verified_identity = true\n')
    monkeypatch.setattr(job_launch, 'select', lambda *args, **kwargs: (
        {'principal': 'eph-task-123abc', 'uid': 10002, 'workspace': str(root / 'job')}, 'a' * 64))

    def gh(path):
        if '/comments?' in path:
            return [dict(author_association='MEMBER', body=f'APPROVE at head {head}')]
        return {'full_name': 'o/n'} if path == 'repos/o/n' else info

    monkeypatch.setattr(cli, '_gh_json', gh)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n',
               '--pr', '7', '--item', 'it-1') == cli.REFUSED
    assert 'approved head' in capsys.readouterr().err
    assert not launched and not eph.records(root)


def test_task_ignores_stale_or_withdrawn_approvals(repair):
    from shantytown import cli
    rec, _, info, *_ = repair
    head = info['head']['sha']
    comments = [dict(author_association='MEMBER', body=f'{word} at head {head}')
                for word in ('APPROVE', 'REQUEST CHANGES')]
    reviews = [dict(user=dict(login='one'), state='APPROVED', commit_id='a' * 40),
               dict(user=dict(login='two'), state='APPROVED', commit_id=head),
               dict(user=dict(login='two'), state='CHANGES_REQUESTED', commit_id=head)]
    assert not cli._spawn_task_approval(None, rec, info,
                                        lambda path: comments if '/comments?' in path else reviews)


def test_an_adopted_item_pr_is_announced_at_launch(store, repair, monkeypatch, capsys):
    """aegis-prt: the launcher passed no --pr and was never told the job would
    work the item's linked PR; the launch line and the spawned line now say so."""
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _, _, info, *_ = repair
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], info['head']['sha']).returncode == 0
    # A neutral brief: a main-only one now refuses the implicit binding instead.
    _linked_item(monkeypatch, info, [], link='Earlier work: https://github.com/o/n/pull/7')
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    out = capsys.readouterr().out
    assert 'bound to PR o/n#7: linked from it-1 (no --pr given); pass --no-pr' in out
    assert 'for PR o/n#7' in out
    rec, = eph.records(root)
    assert rec['pr'] == 7 and len(launched) == 1


def test_no_pr_keeps_a_task_job_off_the_items_linked_pr(store, repair, monkeypatch, capsys):
    """The #1818 case: a main-only watch job on an item that links a PR."""
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    reads = []
    _linked_item(monkeypatch, repair[2], reads)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1',
               '--no-pr') == cli.OK
    out = capsys.readouterr().out
    assert 'no PR binding (--no-pr)' in out and 'for PR' not in out
    rec, = eph.records(root)
    assert rec.get('pr') is None and 'pr_adoption' not in rec and 'publication_binding' not in rec
    assert rec['no_pr'] is True
    assert not [p for p in reads if '/pulls/' in p]          # the linked PR is not even read
    assert len(launched) == 1


@pytest.mark.parametrize('extra,why', [
    (['--pr', '7'], 'conflicts with --pr'),
    (['--job', 'review', '--pr', '7'], 'only to --job task'),
])
def test_no_pr_refuses_a_conflicting_launch(store, repair, monkeypatch, capsys, extra, why):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _linked_item(monkeypatch, repair[2], [])
    job = [] if '--job' in extra else ['--job', 'task']
    assert _st(root, '--ephemeral', *job, '--repo', 'o/n', '--item', 'it-1',
               '--no-pr', *extra) == cli.REFUSED
    assert why in capsys.readouterr().err
    assert launched == [] and eph.records(root) == []


def _watch_item(monkeypatch, info, *, brief, comment):
    """An item whose only PR link is an old job-result comment (the shape that
    bound two exact-main watch jobs to an unrelated open PR)."""
    from types import SimpleNamespace
    from shantytown import cli, work_item
    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(description=brief, notes='')
        return ''
    monkeypatch.setattr(cli, '_spawn_item_context', context)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [{'body': '[ephemeral task o/n#7] earlier job: DONE'}]
                        + ([{'body': comment}] if comment else []))
    looked = []
    monkeypatch.setattr(cli, '_gh_json', lambda path: looked.append(path) or (
        {'full_name': 'o/n'} if path == 'repos/o/n' else info))
    return looked


@pytest.mark.parametrize('brief, comment, phrase', [
    ('exact-main watch only; edit nothing.', None, 'exact-main'),
    ('Watch main CI.', 'lead: relaunching with the PR binding excluded', 'PR binding excluded'),
    ('This is main-only work.', None, 'main-only'),
    ('Do not touch the PR; read main.', None, 'Do not touch the PR'),
])
def test_a_brief_that_excludes_pr_work_refuses_an_implicit_binding_loudly(
        store, repair, monkeypatch, capsys, brief, comment, phrase):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _watch_item(monkeypatch, repair[2], brief=brief, comment=comment)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.REFUSED
    err = capsys.readouterr().err
    assert repr(phrase) in err and 'o/n#7' in err and '--no-pr' in err and '--pr 7' in err, err
    assert launched == [] and eph.records(root) == []


def test_only_current_text_excludes_and_ordinary_wording_does_not(store, repair, monkeypatch):
    # An OLD comment saying main-only, followed by a newer brief, does not refuse;
    # nor does "no PR yet". Each binds and is announced.
    from shantytown import cli, work_item
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], info['head']['sha']).returncode == 0
    _watch_item(monkeypatch, info, brief='There is no PR yet for the docs part.', comment=None)
    monkeypatch.setattr(work_item, '_comments', lambda *a: [
        {'body': 'old: main-only watch'}, {'body': '[ephemeral task o/n#7] earlier job: DONE'},
        {'body': 'now repair o/n#7 please'}])
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    rec, = eph.records(root)
    assert rec['pr'] == 7 and len(launched) == 1
    # Every text that linked the PR is recorded on the adoption.
    assert rec['pr_adoption']['sources'] == ['comment 2', 'comment 3']


def test_pr_exclusion_phrases_are_narrow():
    for text in ('no PR yet', 'the PR is green', 'mainly', 'domain-only', 'exact main-tenance'):
        assert pub.pr_exclusion(text) is None, text
    for text in ('main only', 'Main-Only', 'exact main', 'pass --no-pr', 'no PR binding',
                 'excluding the PR', 'do not push to a PR'):
        assert pub.pr_exclusion(text), text


def test_the_main_only_item_that_bound_silently_now_refuses(store, repair, monkeypatch, capsys):
    """The #1818 shape end to end: a main-only description that also links the PR."""
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _linked_item(monkeypatch, repair[2], [])
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.REFUSED
    err = capsys.readouterr().err
    assert "('main only')" in err and 'o/n#7' in err and '--no-pr' in err, err
    assert launched == [] and eph.records(root) == []


@pytest.mark.parametrize('how', ['--summary', '--summary-file'])
def test_a_main_only_task_brief_refuses_the_items_linked_pr(store, repair, monkeypatch, capsys,
                                                            tmp_path, how):
    """The two watch jobs had their main-only instruction in the launcher's brief,
    on an item whose own text said nothing about it."""
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    _linked_item(monkeypatch, repair[2], [], link='Earlier work: https://github.com/o/n/pull/7')
    brief = 'This is main-only: watch the next run and report.'
    if how == '--summary-file':
        path = tmp_path / 'brief.txt'
        path.write_text(brief)
        brief = str(path)
    launch = ['--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1', how, brief]
    assert _st(root, *launch) == cli.REFUSED
    err = capsys.readouterr().err
    assert "the task brief excludes PR work ('main-only')" in err, err
    assert 'o/n#7' in err and '--no-pr' in err and '--pr 7' in err, err
    assert launched == [] and eph.records(root) == [] and eph.tickets(root) == []

    assert _st(root, *launch, '--no-pr') == cli.OK
    rec, = eph.records(root)
    assert rec.get('pr') is None and rec['no_pr'] is True and len(launched) == 1


@pytest.mark.parametrize('brief, extra', [
    ('There is no PR yet for the docs part; write it.', []),
    ('This is main-only: watch the next run.', ['--pr', '7']),
])
def test_a_task_brief_that_does_not_exclude_or_an_explicit_pr_still_binds(
        store, repair, monkeypatch, brief, extra):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    info = repair[2]
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], info['head']['sha']).returncode == 0
    _linked_item(monkeypatch, info, [], link='Earlier work: https://github.com/o/n/pull/7')
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1',
               '--summary', brief, *extra) == cli.OK
    rec, = eph.records(root)
    assert rec['pr'] == 7 and len(launched) == 1


def test_names_item_matches_the_whole_id_only():
    assert pub.names_item('Repairs x-1.', 'x-1')
    assert pub.names_item('fix/x-1', 'x-1')
    for text in ('x-12', 'x-1.2', 'x-1-2', 'ax-1', 'x-1_b', '', None):
        assert not pub.names_item(text, 'x-1'), text


@pytest.mark.parametrize('proof, owned', [
    (dict(title='fix: it-1'), True),
    (dict(body='Closes it-1.'), True),
    (dict(head=dict(ref='fix/it-1')), True),
    (dict(head=dict(ref='wt/eph-task-own')), True),
    (dict(head=dict(ref='wt/eph-task-else')), False),
    (dict(body='Closes it-1.2'), False),
    ({}, False),
])
def test_pr_ownership_needs_the_pr_or_the_ledger_to_name_the_item(proof, owned):
    info = {'number': 9, 'title': 'fix: other', 'body': 'other work', 'head': {'ref': 'feature/x'}, **proof}
    assert pub.pr_owned(info, 'it-1', job_names={'eph-task-own'}) is owned
    # A job for this item that recorded the PR proves it whatever the PR says.
    assert pub.pr_owned(info, 'it-1', job_prs={9}) is True


@pytest.mark.parametrize('checkpoint', [True, False])
def test_another_items_open_pr_named_in_a_comment_is_never_bound(
        store, repair, monkeypatch, capsys, checkpoint):
    """The quipu#1672 shape: the item's comment text (an auto-written checkpoint)
    named an open PR of a different item, and the task job was bound to it."""
    from types import SimpleNamespace
    from shantytown import cli, work_item
    from shantytown.precompact import CHECKPOINT_MARKER
    from test_ephemeral import _st
    root, _, launched = store
    foreign = dict(repair[2], title='fix: other item', body='Repairs other-9.')
    body = ((CHECKPOINT_MARKER + ' agent: context compacted.\n') if checkpoint else 'Seen: ') + \
        'reading https://github.com/o/n/pull/7'
    monkeypatch.setattr(cli, '_spawn_item_context', lambda a, item: setattr(
        a, '_spawn_item_snapshot', SimpleNamespace(description='Fix the bug.', notes='')) or '')
    monkeypatch.setattr(work_item, '_comments', lambda *a: [{'body': body}])
    reads = []
    monkeypatch.setattr(cli, '_gh_json', lambda path: reads.append(path) or (
        {'full_name': 'o/n'} if path == 'repos/o/n' else foreign))
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1') == cli.OK
    captured = capsys.readouterr()
    assert 'bound to PR' not in captured.out and 'for PR' not in captured.out
    rec, = eph.records(root)
    assert rec.get('pr') is None and 'pr_adoption' not in rec and 'publication_binding' not in rec
    assert len(launched) == 1
    if checkpoint:
        # A checkpoint is not a binding source at all: the PR is not even read.
        assert not [p for p in reads if '/pulls/' in p]
    else:
        assert 'o/n#7 is linked from it-1 but does not name it' in captured.err


def test_a_pr_recorded_by_an_earlier_job_for_the_item_still_binds(store, repair, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    root, _, launched = store
    info = dict(repair[2], body='A neutral public body.')
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], info['head']['sha']).returncode == 0
    with eph.lock(root):
        eph.write(root, dict(name='eph-task-old111', job='task', item='it-1', repo='o/n', pr=7,
                             state=eph.DONE))
    _linked_item(monkeypatch, info, [], link='Earlier work: https://github.com/o/n/pull/7')
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1',
               '--despite-live', 'test') == cli.OK
    rec = next(r for r in eph.records(root) if r['name'] != 'eph-task-old111')
    assert rec['pr'] == 7 and len(launched) == 1


@pytest.mark.parametrize("carried", [True, False])
def test_requeued_launch_keeps_its_despite_landed_reason(store, repair, monkeypatch, capsys, carried):
    """A launch requeued for busy admission is retried with the caller's
    --despite-landed reason; a queued launch without it is still refused."""
    from shantytown import cli
    from test_ephemeral import _st
    root, panes, launched = store
    info = repair[2]
    head = info['head']['sha']
    assert git('-C', cli._resolve_repo('o/n'), 'fetch', repair[5], head).returncode == 0
    _linked_item(monkeypatch, info, [], link='Earlier work: o/n#7')
    monkeypatch.setattr(eph, 'kick_drain', lambda r: None)
    monkeypatch.setattr(cli, '_spawn_item_state', lambda *a: 'open')
    read = cli._gh_json

    def gh(path):
        if '/comments?' in path:
            return []
        if '/reviews?' in path:
            return [dict(user=dict(login='reviewer'), state='APPROVED', commit_id=head)]
        return read(path)

    monkeypatch.setattr(cli, '_gh_json', gh)

    def busy(a):
        a._admission_busy = True
        a._startup_failure = 'account admission busy'

    panes.behaviour.update(rc=cli.REFUSED, delivered=False, during=busy)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1',
               '--pr', '7', '--despite-landed', 'next slice',
               '--despite-blocker', 'independent slice') == cli.OK
    ticket, = eph.tickets(root)
    out = capsys.readouterr().out
    assert "keeps original override(s) --despite-landed 'next slice'" in out
    assert ticket['preflight_overrides'] == {'landed': 'next slice'}
    assert ticket['despite_blocker'] == 'independent slice'
    if not carried:
        # The defect: a queue entry without the caller's reasons.
        path = eph.queue_dir(root) / f"{ticket['id']}.json"
        raw = json.loads(path.read_text())
        raw.pop('preflight_overrides')
        path.write_text(json.dumps(raw))
    panes.behaviour.update(rc=cli.OK, delivered=True, during=None)
    _st(root, '--drain')
    err = capsys.readouterr().err
    if carried:
        assert "launching with original override(s) --despite-landed 'next slice'" in err
        rec, = eph.records(root)
        assert rec['preflight_overrides'] == {'landed': 'next slice'}
        assert rec['despite_blocker']['reason'] == 'independent slice'
        assert rec['ticket'] == ticket['id'] and rec.get('pr') == 7
    else:
        assert not eph.records(root) and not eph.tickets(root)
        assert 'has an approved head' in err and '--despite-landed REASON' in err


# --- the receipt's boolean title outcome, through the real --publish command --

REAL = 'feat(module): the real scope'
WANT = 'fix(module): finish it'


@pytest.fixture
def title_cli(repair, monkeypatch, capsys, tmp_path):
    """Run --publish against a real repository and a fake forge."""
    from types import SimpleNamespace
    from shantytown import cli, publication_receipt, publication_text as guard
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, _ = repair
    rec.update(head=info['head']['sha'], item='it-1')
    info.update(labels=[], draft=False, title=REAL, body='old')
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    eph.write(root, rec)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(guard, 'policy', lambda: SimpleNamespace(
        publication_denylist={'tracker-id': r'example-ticket'}, publication_item_prefix='',
        publication_public_forgejo_repos=()))
    monkeypatch.setattr(guard, 'item_checker', lambda: None)
    repo = dict(id=1, full_name='o/n', visibility='private', private=True, internal=False)

    def api(path, body=None, *, method=None):
        if path == 'repos/o/n':
            return repo
        if body is not None:
            info.update(body)
        info['head']['sha'] = git('--git-dir', remote, 'rev-parse', 'refs/heads/feature/fix').stdout.strip()
        return info
    monkeypatch.setattr(cli, '_publication_api', lambda _: api)
    publish = pub.publish
    monkeypatch.setattr(pub, 'publish', lambda *a, **k: publish(*a, **k, git=run))

    def configure(on):
        (root / 'shantytown.toml').write_text(
            f'[ephemeral]\nreceipt_title_kept = {str(on).lower()}\n')

    def go(*args, body=None, at=None):
        if body is not None:
            (tmp_path / 'body.md').write_text(body)
            args = (*args, '--pr-body-file', str(tmp_path / 'body.md'))
        capsys.readouterr()
        assert _st(root, '--publish', '--head', at or head, *args) == cli.OK
        printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        path = Path(rec['workspace']) / publication_receipt.FILE
        return printed, json.loads(path.read_text())['publication']
    configure(True)
    return SimpleNamespace(rec=rec, head=head, info=info, repo=repo, root=root, api=api,
                           go=go, configure=configure)


ABSENT = object()
SEVEN = {
    # outcome: (existing title, command arguments, body, title_kept in the receipt)
    'placeholder-replaced': ('wip(task): x', ('--pr-title', WANT), None, False),
    'scope-change-applied': (REAL, ('--pr-title', 'feat(module): rescope', '--pr-scope-change'), None, False),
    'kept': (REAL, ('--pr-title', WANT), 'new body', True),
    'already-equal': (WANT, ('--pr-title', WANT), None, False),
    'body-only': (REAL, (), 'new body', ABSENT),
    'no-metadata': (REAL, (), None, ABSENT),
    'title-refused': (REAL, ('--pr-title', 'not conventional'), None, ABSENT),
}


@pytest.mark.parametrize('emit', [True, False])
@pytest.mark.parametrize('outcome', SEVEN)
def test_each_publish_outcome_has_its_own_receipt(title_cli, outcome, emit):
    """Seven different outcomes used to leave seven identical receipts."""
    title, args, body, want = SEVEN[outcome]
    title_cli.info['title'] = title
    title_cli.configure(emit)
    printed, receipt = title_cli.go(*args, body=body)
    plain = dict(repo='o/n', pr=7, branch='feature/fix', head=title_cli.head, verified=True)
    if emit and want is not ABSENT:
        assert receipt == {**plain, 'title_kept': want} and type(receipt['title_kept']) is bool
    else:
        assert receipt == plain
    # The command's own answer keeps its sentence, and only when a title was kept.
    if outcome == 'kept':
        assert printed['title_kept'].startswith('existing PR title kept: ')
        assert title_cli.info['title'] == REAL
    else:
        assert 'title_kept' not in printed
    assert ('metadata_refused' in printed) == (outcome == 'title-refused')


def test_emission_is_off_until_it_is_configured(title_cli):
    (title_cli.root / 'shantytown.toml').unlink()
    assert 'title_kept' not in title_cli.go('--pr-title', WANT)[1]


def test_a_redacted_title_is_not_reported_as_the_requested_one(title_cli):
    title_cli.info['title'] = 'wip(task): x'
    title_cli.repo.update(visibility='public', private=False)
    printed, receipt = title_cli.go('--pr-title', 'fix(module): finish example-ticket')
    assert title_cli.info['title'] == 'fix(module): finish [redacted]'
    assert printed['redacted'] == ['configured-tracker-id'] and 'title_kept' not in receipt
    # Redaction elsewhere says nothing about the title.
    assert title_cli.go('--pr-title', 'feat(module): rescope', '--pr-scope-change',
                        body='Fixed example-ticket.')[1]['title_kept'] is False


@pytest.mark.parametrize('body', [None, 'new body'])
def test_a_redacted_title_that_was_not_applied_is_reported_as_kept(title_cli, body):
    """The PR kept its title, whatever redaction did to the one it turned down."""
    title_cli.repo.update(visibility='public', private=False)
    printed, receipt = title_cli.go('--pr-title', 'fix(module): finish example-ticket', body=body)
    assert title_cli.info['title'] == REAL
    assert receipt['title_kept'] is True
    assert printed['title_kept'].startswith('existing PR title kept: ')


def test_a_redacted_title_the_pr_already_has_is_unknown(title_cli):
    title_cli.info['title'] = 'fix(module): finish [redacted]'
    title_cli.repo.update(visibility='public', private=False)
    printed, receipt = title_cli.go('--pr-title', 'fix(module): finish example-ticket')
    assert printed['metadata'] == [] and 'metadata_refused' not in printed
    assert 'title_kept' not in receipt and 'title_kept' not in printed


@pytest.mark.parametrize('kept', [True, False])
@pytest.mark.parametrize('later', ['no-metadata', 'body-only'])
def test_a_later_publish_without_a_title_keeps_the_outcome(title_cli, kept, later):
    """The focused runner publishes again on its own and used to erase it."""
    title_cli.info['title'] = REAL if kept else 'wip(task): x'
    assert title_cli.go('--pr-title', WANT)[1]['title_kept'] is kept
    body = 'new body' if later == 'body-only' else None
    printed, receipt = title_cli.go(body=body)
    assert receipt['title_kept'] is kept and 'title_kept' not in printed


@pytest.mark.parametrize('kept', [True, False])
@pytest.mark.parametrize('args', [(), ('--pr-title', WANT)], ids=['body-only', 'title-and-body'])
@pytest.mark.parametrize('cause', ['empty', 'oversized', 'not-read-back'])
def test_a_refused_body_drops_the_earlier_outcome_for_good(title_cli, monkeypatch, cause, args, kept):
    """A refused update proves nothing about the PR, so no older answer stands in for it."""
    from shantytown import cli
    title_cli.info['title'] = REAL if kept else 'wip(task): x'
    assert title_cli.go('--pr-title', WANT)[1]['title_kept'] is kept

    def forgets_the_body(path, body=None, *, method=None):
        if body is not None:
            body = {key: value for key, value in body.items() if key != 'body'}
        return title_cli.api(path, body, method=method)
    if cause == 'not-read-back':
        monkeypatch.setattr(cli, '_publication_api', lambda _: forgets_the_body)
    body = {'empty': ' \n', 'oversized': 'x' * 60001, 'not-read-back': 'new body'}[cause]
    printed, receipt = title_cli.go(*args, body=body)
    assert ('read-back UNKNOWN' if cause == 'not-read-back' else 'PR body must be') in printed['metadata_refused']
    assert receipt['verified'] is True and 'title_kept' not in receipt
    # A later publish without a title has nothing left to carry.
    assert 'title_kept' not in title_cli.go()[1]


def test_a_refused_title_clears_the_earlier_outcome_for_good(title_cli):
    title_cli.go('--pr-title', WANT)
    assert 'title_kept' not in title_cli.go('--pr-title', 'not conventional')[1]
    # The ledger may still hold the earlier outcome; it must not come back.
    title_cli.rec['publication'] = dict(repo='o/n', pr=7, branch='feature/fix', verified=True,
                                        head=title_cli.head, title_kept=True)
    eph.write(title_cli.root, title_cli.rec)
    assert 'title_kept' not in title_cli.go()[1]


def test_a_later_publish_at_a_moved_head_drops_the_outcome(title_cli):
    assert title_cli.go('--pr-title', WANT)[1]['title_kept'] is True
    ws = title_cli.rec['workspace']
    (Path(ws) / 'source').write_text('more tested work')
    assert git('-C', ws, 'commit', '-am', 'more').returncode == 0
    moved = git('-C', ws, 'rev-parse', 'HEAD').stdout.strip()
    receipt = title_cli.go(at=moved)[1]
    assert receipt['head'] == moved and 'title_kept' not in receipt


@pytest.mark.parametrize('change', [{'pr': 8}, {'head': 'b' * 40}, {'title_kept': None},
                                    {'title_kept': 1}, {'title_kept': 0}, {'title_kept': 'kept'}])
def test_only_a_valid_outcome_of_this_pr_and_head_is_carried(title_cli, change):
    receipt = title_cli.go('--pr-title', WANT)[1]
    # The ledger names the pushed head, so the lease gate still admits the next
    # publish although the receipt file no longer describes it.
    title_cli.rec['publication'] = {k: v for k, v in receipt.items() if k != 'title_kept'}
    eph.write(title_cli.root, title_cli.rec)
    path = Path(title_cli.rec['workspace']) / '.work' / 'publication-receipt.json'
    path.write_text(json.dumps({'version': 1, 'job': title_cli.rec['name'],
                                'publication': {**receipt, **change}}))
    assert 'title_kept' not in title_cli.go()[1]


def test_an_emitted_outcome_reaches_the_ledger(title_cli, monkeypatch):
    from shantytown import pr_preflight, publication_receipt
    receipt = title_cli.go('--pr-title', WANT)[1]
    # Only the URL is fake: the fixture's origin is a local directory.
    monkeypatch.setattr(pr_preflight, 'parse_remote', lambda url: ('github.com', 'o', 'n'))
    monkeypatch.setattr(pr_preflight, 'verify_origin', lambda *a, **k: None)
    assert publication_receipt.merge(title_cli.root, title_cli.rec['name'],
                                     api=title_cli.api) == 'publication recorded'
    assert eph.read(title_cli.root, title_cli.rec['name'])['publication'] == receipt
    assert receipt['title_kept'] is True


@pytest.mark.parametrize('allowed', [True, False])
def test_the_command_checks_the_description_and_reports_the_title(
        title_cli, publication_tool, monkeypatch, allowed):
    """A dropped ledger root refused every edit; a dropped outcome hid the title result."""
    if not allowed:
        from types import SimpleNamespace
        from shantytown import github_publication
        monkeypatch.setattr(github_publication, 'subprocess', SimpleNamespace(
            run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=b''), PIPE=-1, DEVNULL=-3))
    printed, receipt = title_cli.go('--pr-title', WANT, body='new body')
    assert receipt['verified'] is True
    if allowed:
        edit, = publication_tool
        assert edit['operation'] == 'pull.edit' and receipt['title_kept'] is True
        assert title_cli.info['body'].startswith('new body\n')
        assert title_cli.info['body'].endswith(f"agent `{edit['agent']}`")
    else:
        assert 'operator' in printed['metadata_refused'] and 'title_kept' not in receipt
        assert title_cli.info['body'] == 'old' and title_cli.info['title'] == REAL
