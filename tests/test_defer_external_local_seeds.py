"""An external defer of active work must read back blocked on real Seeds."""
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
from argparse import Namespace
import subprocess

import pytest

from shantytown.files import FilesRegistry
from shantytown import work_item
from shantytown.dispatch import Dispatcher
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes


@pytest.mark.skipif(not shutil.which("sd"), reason="requires Seeds CLI")
def test_external_defer_of_in_progress_item_blocks_and_leaves_ready(tmp_path):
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

    until = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    stamp = until.strftime("%Y-%m-%dT%H:%M:%SZ")
    dispatcher = Dispatcher(FilesRegistry(tmp_path / "crew"), tracker, NullPanes(),
                            external_defer=tracker.prepare_external_defer)
    dispatcher.defer(key, "external", "provider response", until=stamp)

    row, = json.loads(run("show", key, "--json").stdout)
    assert row["status"] == "blocked"
    assert row["defer_until"] == stamp
    assert [g["state"] for g in row["gates"]["gates"]] == ["active"]
    shown = work_item.command(Namespace(item_action="show", item=key), tracker)
    assert (shown["status"], shown["blocker_kind"]) == ("blocked", "blocked:external")
    ready = json.loads(run("ready", "--json").stdout)
    assert key not in [r["id"] for r in ready]
    active = json.loads(run("list", "--status", "in_progress", "--json").stdout)
    rows = active if isinstance(active, list) else active["issues"]
    assert key not in [r["id"] for r in rows]
