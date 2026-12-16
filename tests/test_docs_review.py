"""Documentation exemptions require complete evidence for the pinned head."""
from types import SimpleNamespace

import pytest

from shantytown import cli
from test_pr_auto_merge import Forge, HEAD
from test_ephemeral import store  # noqa: F401


def mode(f, paths, **kwargs):
    f.changed = paths
    f.info['changed_files'] = len(paths)
    return cli._spawn_review_mode(
        SimpleNamespace(root='.'), 'o/n', reader=lambda *a, **k: [{'mode': 'non-author'}],
        pr=7, head=HEAD, gh=f.gh, **kwargs)


@pytest.mark.parametrize('path', ['docs/design.md', 'README.md', 'docs/guide.rst'])
def test_docs_in_reviewed_repo_need_no_approval(path):
    f = Forge()
    detail = {}
    result = mode(f, [{'filename': path, 'status': 'modified'}], detail=detail)
    assert result == 'none'
    assert detail == {'docs_only_exempt': True, 'file_count': 1}
    assert f.arm(review_mode=result)[0] == 'auto-merge'


@pytest.mark.parametrize('path', [
    'src/lib.rs', '.github/README.md', 'docs/CODEOWNERS', 'docs/config/settings.md',
    'docs/shapes/schema.md', 'docs/workflows/build.md', 'docs/example.py', 'config.md',
])
def test_mixed_changes_keep_review(path):
    f = Forge()
    assert mode(f, [{'filename': 'docs/design.md', 'status': 'modified'},
                    {'filename': path, 'status': 'modified'}]) == 'non-author'


@pytest.mark.parametrize('fault', ['unreadable', 'truncated', 'moved', 'base', 'rename', 'duplicate', 'malformed'])
def test_incomplete_or_moving_evidence_keeps_review(fault):
    f = Forge()
    f.changed = [{'filename': 'docs/design.md', 'status': 'modified'}]
    if fault == 'rename':
        f.changed[0].update(status='renamed', previous_filename='src/lib.rs')
    if fault == 'malformed':
        f.changed[0]['previous_filename'] = 42
    if fault == 'duplicate':
        f.changed *= 2
        f.info['changed_files'] = 2
    if fault == 'truncated':
        f.info['changed_files'] = 2
    gh = f.gh
    def read(path):
        if '/files?' in path and fault == 'unreadable':
            raise OSError('unavailable')
        result = gh(path)
        if path.endswith('/pulls/7') and fault in {'moved', 'base'}:
            read.count += 1
            if read.count > 1:
                result = {**result, ('head' if fault == 'moved' else 'base'): {'sha': 'b'*40}}
        return result
    read.count = 0
    assert cli._spawn_review_mode(SimpleNamespace(root='.'), 'o/n',
        reader=lambda *a, **k: [{'mode': 'non-author'}], pr=7, head=HEAD, gh=read) == 'non-author'


def test_none_repo_does_not_need_file_evidence():
    assert cli._spawn_review_mode(SimpleNamespace(root='.'), 'o/n',
        reader=lambda *a, **k: [{'mode': 'none'}], pr=7, head=HEAD,
        gh=lambda p: pytest.fail('unnecessary forge read')) == 'none'


def test_repo_mode_alone_still_requires_approval():
    from shantytown import ephemeral as eph
    f = Forge()
    result = cli._spawn_review_mode(SimpleNamespace(root='.'), 'o/n',
        reader=lambda *a, **k: [{'mode': 'non-author'}])
    assert result == 'non-author'
    assert 'no non-author APPROVE' in eph.auto_merge_gate(HEAD, f.info, [], review_mode=result)


def test_docs_review_event_arms_without_a_job_and_records_evidence(store, tmp_path, monkeypatch):
    import json
    from shantytown import pr_events as pe, ephemeral as eph
    from shantytown import crew_rules, pr_triage
    from test_ephemeral import _st
    root, panes, launched = store
    f = Forge()
    f.changed = [{'filename': 'docs/design.md', 'status': 'modified'}]
    monkeypatch.setattr(cli, '_gh_json', f.gh)
    monkeypatch.setattr(crew_rules, 'named_rows', lambda *a, **k: [{'mode': 'non-author'}])
    monkeypatch.setattr(pr_triage, 'discover', lambda *a, **k: ([], []))
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a: f.arm(review_mode='none'))
    event = dict(event_id=pe.event_id('o/n', 7, HEAD, 'review'),
                 repo='o/n', pr=7, head=HEAD, job='review', item='it-1',
                 reason='new-head-unreviewed')
    path = tmp_path / 'events.jsonl'
    path.write_text(json.dumps(event) + '\n')
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert not launched and not eph.records(root)
    detail = pe.settled(root)[event['event_id']]['detail']
    assert 'docs_only_exempt=true file_count=1' in detail


@pytest.mark.parametrize('count', [0, 101, 3001])
def test_inventory_limits_and_pagination(count):
    f = Forge()
    files = [{'filename': f'docs/design-{n}.md', 'status': 'modified'} for n in range(count)]
    assert mode(f, files) == ('none' if count == 101 else 'non-author')


def test_document_rename_checks_both_paths():
    f = Forge()
    assert mode(f, [{'filename': 'docs/new.md', 'status': 'renamed',
                     'previous_filename': 'docs/old.md'}]) == 'none'


def test_auto_merge_consumer_uses_docs_exemption(tmp_path, monkeypatch):
    from shantytown import ephemeral as eph
    f = Forge()
    f.changed = [{'filename': 'docs/design.md', 'status': 'modified'}]
    monkeypatch.setattr(cli, '_spawn_verdict_approval', lambda *a, **k: {})
    state, receipt = cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
        'o/n', 7, HEAD, gh=f.gh, run=f.run,
        review_reader=lambda *a, **k: [{'mode': 'non-author'}])
    assert state == 'auto-merge'
    assert receipt.startswith('docs_only_exempt=true file_count=1;')
    f.reviews = [{'state': 'CHANGES_REQUESTED', 'user': {'login': 'peer'}}]
    with pytest.raises(eph.Refused, match='requests changes'):
        cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            'o/n', 7, HEAD, gh=f.gh, run=f.run,
            review_reader=lambda *a, **k: [{'mode': 'non-author'}])
