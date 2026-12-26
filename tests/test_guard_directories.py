"""Guard paths stay private and fresh across tests without numbered allocation."""
import os
import stat
from pathlib import Path

import pytest


@pytest.mark.parametrize('invocation', range(3))
def test_guard_paths_are_fresh_and_wired(_guard_directories, invocation):
    from shantytown import plate_outcomes, steam_appinfo

    paths = _guard_directories
    assert Path(os.environ['CAMAYOC_SOURCE']) == paths['no-camayoc']
    assert Path(os.environ['XDG_CONFIG_HOME']) == paths['xdg-isolated']
    assert plate_outcomes.path() == paths['plate-outcomes'] / plate_outcomes.FILENAME
    assert Path(steam_appinfo.DEFAULT_PATH) == paths['steam-isolated'] / 'appinfo.vdf'
    assert Path(os.environ['GT_ROOT']) == paths['gt']
    assert Path(os.environ['WORKSPACE_ROOT']) == paths['workspace']
    assert len(set(paths.values())) == 6
    for path in paths.values():
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        sentinel = path / 'previous-test'
        assert not sentinel.exists()
        sentinel.write_text(str(invocation))


def test_guard_allocation_does_not_enumerate_siblings(tmp_path, monkeypatch):
    import conftest

    class Factory:
        def getbasetemp(self):
            return tmp_path

        def mktemp(self, *args, **kwargs):
            pytest.fail('numbered allocation scans the session root')

    def refuse_scan(*args, **kwargs):
        pytest.fail('guard allocation enumerated sibling directories')

    monkeypatch.setattr(os, 'scandir', refuse_scan)
    paths = conftest._guard_directories.__wrapped__(Factory())
    assert all(path.is_dir() for path in paths.values())
