"""Capacity warns while preserving explicit assignment intent."""
import pytest

from shantytown.files import FilesTracker
from shantytown.plate_capacity import ensure_room


@pytest.mark.parametrize('priority', [0, 1, 2, 3, 4])
def test_ten_real_items_warn_for_every_new_priority(tmp_path, monkeypatch, capsys, priority):
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker = FilesTracker(tmp_path / 'items')
    for i in range(10):
        tracker.create(f'Work {i}', assignee='worker')
    ensure_room(tracker, 'worker', candidate={'title': 'New work', 'priority': priority})
    assert 'plate capacity warning:' in capsys.readouterr().err
    assert not (tmp_path / '.local/state/shantytown/plate-capacity').exists()
