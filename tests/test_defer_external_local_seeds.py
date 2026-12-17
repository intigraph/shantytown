"""An external defer of active work must read back blocked on real Seeds."""
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
from argparse import Namespace
import subprocess

import pytest

from shantytown.files import FilesRegistry
from shantytown import feed_check, stop_event, work_item
from shantytown.dispatch import DeferUnconfirmed, Dispatcher
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes


@pytest.mark.skipif(not shutil.which("sd"), reason="requires Seeds CLI")
@pytest.mark.parametrize("fail_read", [False, True])
@pytest.mark.parametrize("dated", [True, False])
def test_external_defer_keeps_active_item_out_of_ready(tmp_path, monkeypatch, fail_read, dated):
    tracker = SdTracker(store=str(tmp_path / "test.db"))

    def run(*args):
        return subprocess.run(["sd", *args], cwd=tmp_path,
                              env={"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                                   "SEEDS_ACTOR": "bob"},
                              capture_output=True, text=True)
    tracker._bd = run
    assert run("init", "--prefix", "lab").returncode == 0
    key = json.loads(run("create", "held work", "--assignee", "bob", "--priority", "1",
                         "--json").stdout)["id"]
    assert run("update", key, "--status=in_progress").returncode == 0

    monkeypatch.setattr(feed_check, "_br_tracker", lambda root, reg: tracker)

    def haul():
        return [r["id"] for r in stop_event._haul_active("bob", None, root=tmp_path)]

    assert key in haul()
    until = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    stamp = until.strftime("%Y-%m-%dT%H:%M:%SZ")
    dispatcher = Dispatcher(FilesRegistry(tmp_path / "crew"), tracker, NullPanes(),
                            external_defer=tracker.prepare_external_defer)
    released = []
    update = tracker.update
    read = tracker.defer_read

    def observe_update(item_id, **fields):
        update(item_id, **fields)
        if fields.get("status") == "open":
            released.append(json.loads(run("ready", "--json").stdout))

    def observe_read(item_id):
        if released and fail_read:
            raise TimeoutError("post-release read")
        return read(item_id)

    tracker.update = observe_update
    tracker.defer_read = observe_read
    reason = "provider response" if dated else "resume_when: release:example/project@v1.2.3"

    def defer():
        dispatcher.defer(key, "external", reason, until=stamp if dated else "")

    if fail_read:
        with pytest.raises(DeferUnconfirmed, match="post-release read"):
            defer()
    else:
        defer()
    assert key not in haul()
    ready_at_release, = released
    assert key not in [r["id"] for r in ready_at_release]
    if fail_read:
        row, = json.loads(run("show", key, "--json").stdout)
        assert row["status"] == "open"
        assert "resume_when:" in row["notes"]
        assert key not in [r["id"] for r in json.loads(run("ready", "--json").stdout)]
        return

    row, = json.loads(run("show", key, "--json").stdout)
    assert row["status"] == "blocked"
    assert row.get("defer_until") == (stamp if dated else None)
    assert [g["state"] for g in row["gates"]["gates"]] == ["active"]
    shown = work_item.command(Namespace(item_action="show", item=key), tracker)
    assert (shown["status"], shown["blocker_kind"]) == ("blocked", "blocked:external")
    ready = json.loads(run("ready", "--json").stdout)
    assert key not in [r["id"] for r in ready]
