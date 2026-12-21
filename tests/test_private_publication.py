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
