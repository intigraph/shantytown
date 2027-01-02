"""Exercise the SDK transport with a fake subprocess and no board access."""
import json
import os
import re
import subprocess

import pytest

from shantytown import spawn_attempt, work_item
from shantytown.sd import SdTracker


@pytest.mark.real_store
def test_attempt_scopes_only_sdk_children_and_counts_failed_reads(tmp_path, monkeypatch):
    key = "SEEDS_SPAWN_ATTEMPT_ID"
    monkeypatch.delenv(key, raising=False)
    calls = []
    board = tmp_path / "board"
    board.touch()
    tracker = SdTracker(store=str(board), prefix="test")

    def run(cmd, **options):
        ident = options["env"].get(key)
        assert key not in os.environ
        assert not ident or ident not in str(cmd)
        calls.append((ident, "where" if "where" in cmd else "show"))
        if "where" in cmd:
            proof = dict(location_source="--store", database_path=str(board), prefix="test")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(proof), "")
        assert "show" in cmd
        raise OSError("private failure")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(OSError, match="private failure"):
        with spawn_attempt.observe(tmp_path, dry_run=False) as outer:
            with pytest.raises(OSError):
                work_item.show_with_comments(tracker, "private-item")
            with spawn_attempt.observe(tmp_path, dry_run=True) as inner:
                with pytest.raises(OSError):
                    work_item.exact(tracker, "private-item")
            work_item.exact(tracker, "private-item")
    with pytest.raises(OSError):
        work_item.exact(tracker, "private-item")
    assert calls == [(outer.identifier, "where"), (outer.identifier, "show"),
                     (inner.identifier, "show"), (outer.identifier, "show"), (None, "show")]
    assert re.fullmatch("[0-9a-f]{32}", outer.identifier)
    assert inner.identifier != outer.identifier
    raw = (tmp_path / "ephemeral" / "spawn-attempts.jsonl").read_text()
    assert "private" not in raw and inner.identifier not in raw
    start, end = map(json.loads, raw.splitlines())
    assert start["attempt_id"] == end["attempt_id"] == outer.identifier
    assert end["item_reads"] == end["sd_shows"] == 2
    assert end["disposition"] == "error"


def test_release_attempt_reads(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from shantytown import cli

    tracker = Mock()
    tracker.get.side_effect = [SimpleNamespace(assignee="old", revision=3), None]
    monkeypatch.setattr(cli, "_tracker", lambda a: tracker)
    with spawn_attempt.observe(tmp_path, dry_run=False) as attempt:
        assert cli._spawn_clear_assignee(None, dict(item="private", name="old")) is None
    assert attempt.item_reads == tracker.get.call_count == 2
