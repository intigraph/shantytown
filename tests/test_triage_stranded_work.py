"""Blocked triage reports recover only through the existing PR publication lease."""
import subprocess

import pytest

from shantytown import ephemeral as eph
from test_task_publication import repair, git  # noqa: F401


def triage(repair):
    rec, head, info, run, calls, remote, base = repair
    rec.update(job='triage', head=info['head']['sha'])
    info.update(draft=False, labels=[])
    return rec, head, info, run, calls, remote, base


def test_stranded_triage_publishes_actual_pr_and_records_receipt(repair):
    rec, head, info, run, calls, remote, base = triage(repair)
    note = eph.push_stranded_work(rec, git=run, gh=lambda _: info)
    assert note == f'published {head} to o/n#7 head feature/fix; remote SHA verified'
    assert rec['publication']['head'] == head and rec['publication']['verified']
    assert git('--git-dir', remote, 'rev-parse', 'feature/fix').stdout.strip() == head
    assert git('--git-dir', remote, 'rev-parse', 'main').stdout.strip() == base
    assert len([c for c in calls if c[2] == 'push']) == 1


@pytest.mark.parametrize('fault,reason', [
    ('moved', 'PR triage ownership, holds or observed head changed'),
    ('dirty', 'tracked or staged change'),
    ('origin', "publication origin does not match this task job's GitHub repository"),
])
def test_stranded_triage_names_exact_refusal(repair, fault, reason):
    rec, head, info, run, calls, remote, base = triage(repair)
    if fault == 'moved':
        info['head']['sha'] = head
    elif fault == 'dirty':
        from pathlib import Path
        (Path(rec['workspace']) / 'source').write_text('dirty')
    else:
        original = run
        def run(*args):
            if args[2:4] == ('remote', 'get-url'):
                return subprocess.CompletedProcess(args, 0, 'https://forge.example/o/n.git\n', '')
            return original(*args)
    note = eph.push_stranded_work(rec, git=run, gh=lambda _: info)
    assert note.startswith(f'triage commit {head} NOT published: ')
    assert reason in note and note.endswith('; work is local-only')
    assert 'publication' not in rec
    assert not [c for c in calls if c[2] == 'push']


@pytest.mark.parametrize('position', ['equal', 'behind', 'unrelated'])
def test_no_commit_ahead_of_lease_is_silent(repair, position):
    rec, head, info, run, calls, remote, base = triage(repair)
    if position != 'unrelated':
        target = info['head']['sha'] if position == 'equal' else base
        assert git('-C', rec['workspace'], 'checkout', '--detach', target).returncode == 0
    else:
        rec['publication_binding']['head'] = 'f' * 40
    assert eph.push_stranded_work(rec, git=run, gh=lambda _: pytest.fail('must not publish')) == ''
    assert not [c for c in calls if c[2] == 'push']


def test_lost_push_reply_is_unknown_and_never_retried(repair):
    rec, head, info, run, calls, remote, base = triage(repair)
    original = run
    attempts = []
    def run(*args):
        if args[2] == 'push':
            attempts.append(args)
            raise subprocess.TimeoutExpired('git push', 1)
        return original(*args)
    note = eph.push_stranded_work(rec, git=run, gh=lambda _: info)
    assert note.startswith(f'publication UNKNOWN for {head}: ')
    assert 'inspect before retrying' in note and len(attempts) == 1
    assert 'local-only' not in note and 'publication' not in rec


@pytest.mark.parametrize('verdict', ['blocked', 'failed'])
def test_report_appends_one_publication_line_and_persists_receipt(repair, monkeypatch, verdict):
    from pathlib import Path
    from shantytown import cli, publication_receipt, pr_preflight
    from test_ephemeral import _st
    rec, head, info, run, calls, remote, base = triage(repair)
    root = Path(rec['workspace']).parent / 'controller'
    (root / 'crew').mkdir(parents=True)
    eph.write(root, rec)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(cli, '_gh_json', lambda _: info)
    recovery = eph.push_stranded_work
    monkeypatch.setattr(eph, 'push_stranded_work', lambda rec, **kw: recovery(rec, git=run, **kw))
    monkeypatch.setattr(cli, '_spawn_write_verdict', lambda *a: ('', ''))
    summaries = []
    def end(a, name, verdict, summary, reason, **kw):
        summaries.append(summary)
        return dict(result=dict(verdict=verdict), administrator='lead', item='work'), []
    monkeypatch.setattr(cli, '_spawn_end', end)
    assert _st(root, '--report', '--verdict', verdict, '--summary', 'Tests passed; dependency remains') == cli.OK
    assert summaries[0].count('remote SHA verified') == 1
    assert 'publication receipt pending supervisor merge' in summaries[0]
    # The job defers controller writes; the mocked supervisor above has not run.
    assert 'publication' not in eph.read(root, rec['name'])
    assert (Path(rec['workspace']) / publication_receipt.FILE).is_file()
    monkeypatch.setattr(pr_preflight, 'git', lambda workspace, *args:
                        run('-C', workspace, *args).stdout.strip())
    published = {**info, 'head': {**info['head'], 'sha': head}}
    assert publication_receipt.merge(root, rec['name'], api=lambda _: published) == 'publication recorded'
    assert eph.read(root, rec['name'])['publication'] == dict(
        repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)


def test_triage_is_not_skipped_by_task_only_recovery_gate(repair, monkeypatch):
    from shantytown import task_publication
    rec, head, info, run, calls, remote, base = triage(repair)
    seen = []
    receipt = dict(repo='o/n', pr=7, branch='feature/fix', head=head, verified=True)
    def publish(job, candidate, **kw):
        seen.append((job, candidate))
        return receipt
    monkeypatch.setattr(task_publication, 'publish', publish)
    assert 'remote SHA verified' in eph.push_stranded_work(rec, git=run)
    assert seen == [(rec, head)] and rec['publication'] == receipt
