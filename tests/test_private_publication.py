import json
import os
import stat

import pytest

from shantytown import ephemeral as eph, ephemeral_archive as archive


OWNER = 'eph-task-fox-12'


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))


@pytest.mark.parametrize('existing', [False, True])
def test_private_from_creation_even_with_permissive_umask(tmp_path, monkeypatch, existing):
    ledger = eph.ledger_dir(tmp_path)
    if existing:
        ledger.mkdir()
        ledger.chmod(0o775)
    opened = []
    original = os.open

    def observe(path, flags, mode=0o777, **kwargs):
        fd = original(path, flags, mode, **kwargs)
        if flags & os.O_EXCL:
            opened.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(os, 'open', observe)
    old = os.umask(0o002)
    try:
        rec = dict(name=OWNER, ended_at=1)
        with eph.lock(tmp_path):
            eph.write(tmp_path, rec)
            assert stat.S_IMODE(ledger.stat().st_mode) == 0o700
            archived = archive.move(tmp_path, rec)
            eph.write(tmp_path, dict(rec, updated=True))
            assert stat.S_IMODE(archived.stat().st_mode) == 0o600
            assert json.loads(archived.read_text())['updated']
            assert opened == [0o600, 0o600]
    finally:
        os.umask(old)


def test_never_reseal_untrusted_data_or_follow_links(tmp_path):
    ledger = eph.ledger_dir(tmp_path)
    victim = tmp_path / 'target'
    victim.mkdir()
    ledger.symlink_to(victim)
    rec = dict(name=OWNER)
    with pytest.raises(OSError):
        eph.write(tmp_path, rec)
    assert not list(victim.iterdir())
    ledger.unlink()
    ledger.mkdir()
    path = ledger / f'{OWNER}.json'
    path.symlink_to(victim / 'missing')
    with pytest.raises(OSError):
        eph.write(tmp_path, rec)
    assert path.is_symlink()
    path.unlink()
    path.write_text('{}')
    path.chmod(0o664)
    with pytest.raises(eph.Refused):
        eph.write(tmp_path, rec)
    assert path.read_text() == '{}'
    assert stat.S_IMODE(path.stat().st_mode) == 0o664


def test_failed_replace_preserves_original(tmp_path, monkeypatch):
    eph.write(tmp_path, dict(name=OWNER))

    def fail(*args, **kwargs):
        raise OSError('full')

    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError, match='full'):
        eph.write(tmp_path, dict(name=OWNER, changed=True))
    assert eph.read(tmp_path, OWNER) == dict(name=OWNER)
    assert not list(eph.ledger_dir(tmp_path).glob('*.tmp'))


@pytest.fixture
def publish(tmp_path, monkeypatch):
    from shantytown import task_checkpoint

    def run(name=OWNER, item='demo-one', head='a' * 40, extras=None, verdict='done', **changes):
        rec = dict(name=name, job='task', state=eph.LIVE, item=item, repo='owner/repo',
                   forge='github', workspace=str(tmp_path))
        eph.write(tmp_path, rec)
        receipt = dict(repo=rec['repo'], branch=f'wt/{OWNER}', head=head, pr=42,
                       verified=True, final=True)
        receipt.update(changes)
        monkeypatch.setattr(task_checkpoint, 'snapshot', lambda *a, **kw: head)
        monkeypatch.setattr(task_checkpoint, 'publish', lambda *a, **kw: receipt)
        return task_checkpoint.preserve(tmp_path, rec, verdict=verdict,
                                        summary='demo-ignored', publication_items=extras)

    return run


def sidecar(root):
    return eph.ledger_dir(root) / f'{OWNER}.binding-v1.json'


def test_exact_binding_and_explicit_opt_in_only(tmp_path, publish):
    from shantytown import config

    policy = config._ephemeral(tmp_path, {'publication_items': {'owner/repo:demo-one': ['demo-two.3']}})
    assert publish(extras=policy.publication_items) == 'end publication: published'
    path = sidecar(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == dict(
        version=1, forge='github', repo='owner/repo', pr=42, branch=f'wt/{OWNER}',
        head='a' * 40, owner_job=OWNER, publisher_job=OWNER, items=['demo-one', 'demo-two.3'],
        verified=True, final=True)
    assert eph.ledger_names(tmp_path) == {OWNER}
    assert [r['name'] for r in eph.records(tmp_path)] == [OWNER]
    assert not eph.haul_holds(tmp_path)[2]
    assert path.name not in [name for _, name in eph.ledger_entries(path.parent)]


@pytest.mark.parametrize('item', ['demo-one', 'demo-umbrella'])
def test_verified_successor_keeps_archived_owner_item(tmp_path, publish, item):
    publish()
    original = eph.read(tmp_path, OWNER)
    original.update(result={'verdict': 'done'}, state=eph.DONE)
    with eph.lock(tmp_path):
        eph.write(tmp_path, original)
        archive.move(tmp_path, original)
    successor = 'eph-task-bird-2'
    assert publish(successor, item, 'b' * 40) == 'end publication: published'
    data = json.loads(sidecar(tmp_path).read_text())
    assert data['items'] == ['demo-one']
    assert data['publisher_job'] == successor
    assert data['owner_job'] == OWNER and data['head'] == 'b' * 40
    assert eph.read(tmp_path, OWNER) == original


@pytest.mark.parametrize('changes', [
    {'head': 'A' * 40}, {'head': 'bad'}, {'pr': True}, {'pr': 0}, {'repo': 'other/repo'},
    {'branch': 'wt/eph-review-abc123'}, {'branch': 'wt/../bad'}, {'item': 'bad item'},
    {'verified': False}, {'final': False}, {'verdict': 'blocked'}, {'name': 'eph-review-abc123'},
    {'name': 'eph-task-other'},
])
def test_no_binding_on_invalid_or_incomplete_publication(tmp_path, publish, changes):
    publish(**changes)
    assert not list(eph.ledger_dir(tmp_path).glob('*.binding-v1.json'))


@pytest.mark.parametrize('extra', [['demo-one'], ['bad'], [False], ['demo-a', 'demo-a'],
                                    ['demo-a', 'demo-b', 'demo-c', 'demo-d', 'demo-e'], 'demo-two'])
def test_bad_opt_in_rejected_at_config_load(tmp_path, extra):
    from shantytown import config

    with pytest.raises(config.ConfigError, match='publication_items'):
        config._ephemeral(tmp_path, {'publication_items': {'owner/repo:demo-one': extra}})


@pytest.mark.parametrize('fault', ['untrusted', 'other-pr', 'other-repo', 'refused', 'symlink'])
def test_failed_repair_never_advances_binding(tmp_path, publish, fault):
    publish()
    path = sidecar(tmp_path)
    before = path.read_bytes()
    original = eph.read(tmp_path, OWNER)
    original.update(result={'verdict': 'done'}, state=eph.DONE)
    if fault == 'other-pr':
        original['publication']['pr'] = 43
    if fault == 'other-repo':
        original['repo'] = 'elsewhere/repo'
    if fault == 'refused':
        original['publication_refusal'] = 'stale'
    eph.write(tmp_path, original)
    if fault == 'untrusted':
        eph.record_path(tmp_path, OWNER).chmod(0o664)
    if fault == 'symlink':
        target = tmp_path / 'target'
        path.rename(target)
        path.symlink_to(target)
    note = publish('eph-task-bird-2', 'demo-other', 'b' * 40)
    assert 'binding UNKNOWN' in note
    assert path.read_bytes() == before


def test_foreign_directory_is_not_chmodded(tmp_path, monkeypatch):
    ledger = eph.ledger_dir(tmp_path)
    ledger.mkdir()
    ledger.chmod(0o775)
    foreign = ledger.stat().st_uid + 1
    monkeypatch.setattr(os, 'geteuid', lambda: foreign)
    with pytest.raises(eph.Refused, match='foreign'):
        eph.write(tmp_path, dict(name=OWNER))
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o775
    assert not list(ledger.iterdir())


def test_symlink_month_cannot_redirect_archived_write(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    archive.archive_dir(tmp_path).mkdir(parents=True)
    (archive.archive_dir(tmp_path) / '2026-01').symlink_to(target)
    with pytest.raises(OSError):
        eph.write(tmp_path, dict(name=OWNER))
    assert not list(target.iterdir())
