from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from shantytown import lapsed_blocks as lapse, ranking_check
from shantytown.answer import Answer
from shantytown.overdue import OverdueAlerter
from shantytown.protocols import Agent
from shantytown.sd import SdTracker
from shantytown.unlock_reader import UnlockReader


def crew(up):
    cards = {n: Agent(name=n, pane=n, role=r) for n, r in
             (("bob", "worker"), ("admin", "administrator"))}
    return (SimpleNamespace(get=cards.__getitem__, all=lambda: Answer.complete_read(
        list(cards.values()), how="fixture")), SimpleNamespace(exists=lambda n: up or n == "admin"))


def sweep(root, tracker, up, sent):
    reg, panes = crew(up)
    reader = UnlockReader(tracker, root, registry=reg, panes=panes)
    return OverdueAlerter(root, reg, read=lambda: Answer.complete_read([], how="fixture"),
                          deliver=lambda *args: sent.append(args) or "receipt-1",
                          events=reader.events, ack=reader.ack, log=print).sweep()


@pytest.mark.parametrize("up", [False, True])
def test_lapse_replay_and_ranking(tmp_path, up):
    tracker = SdTracker(store=str(tmp_path / "fixture"))
    event = dict(issue_id="lab-1", event_id="seeds:unlock:lab-1:1", ready_generation=1,
                 receipt=None, observed_at="2026-01-01T12:00:00Z", assignee="bob")
    row = dict(id="lab-1", assignee="bob", status="blocked", priority=1,
               gates=dict(status="exact", gates=[dict(state="lapsed", recheck_at=event["observed_at"])]))
    calls = []

    def run(*args):
        calls.append(args)
        assert args == ("show", "lab-1", "--json")
        return subprocess.CompletedProcess(args, 0, json.dumps([row]))
    tracker._bd = run
    tracker._blocker_result = lambda verb, *args: dict(changed=[], events=[event], event=event, tx=1)
    sent = []
    assert sweep(tmp_path, tracker, up, sent) == ["bob" if up else "admin"]
    assert sweep(tmp_path, tracker, up, sent) == []
    assert len(sent) == 1 and "1 lapsed blocks" in sent[0][2]
    assert "on your plate" in lapse.digest(tmp_path, owner="bob", stop=True)[0]
    assert not lapse.digest(tmp_path, owner="bob", stop=True)[0]
    assert not lapse.digest(tmp_path, owner="other")[0]
    text, _, urgent = ranking_check.report(tmp_path, [], [], *crew(False), counts_reader=lambda _: "counts")
    assert urgent and "Needs live owner — lab-1" in text and "P0/P1 re-check blocker" in text
    with pytest.raises(ValueError, match="future"):
        lapse.recheck(tmp_path, tracker, "lab-1", "still-blocked", who="human", reason="waiting")
    assert len(calls) == 2
    row["gates"]["gates"][0]["state"] = "active"
    with pytest.raises(ValueError, match="matching"):
        lapse.recheck(tmp_path, tracker, "lab-1", "unblocked")
    row.update(status="open", gates=dict(status="exact", gates=[]))
    event.update(ready_generation=2, event_id="seeds:unlock:lab-1:2")
    assert sweep(tmp_path, tracker, True, sent) == ["bob"]
    assert "1 unlocked" in sent[-1][2] and lapse.digest(tmp_path) == ("", False)


@pytest.mark.skipif(not shutil.which("sd"), reason="requires Seeds CLI")
def test_natural_lapse_local_seeds(tmp_path):
    tracker = SdTracker(store=str(tmp_path / "test.db"))

    def run(*args):
        return subprocess.run(["sd", *args], cwd=tmp_path,
                              env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                              capture_output=True, text=True, check=True)
    tracker._bd = run
    run("init", "--prefix", "lab")
    key = json.loads(run("create", "test lapse", "--assignee", "bob", "--priority", "1", "--json").stdout)["id"]
    sent = []
    for outcome in ("still-blocked", "unblocked"):
        deadline = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
        if not sent:
            run("blockers", "gate", key, "--who", "human", "--reason", "answer",
                "--recheck-at", deadline.isoformat())
        time.sleep(max(0, deadline.timestamp() - time.time()) + 0.2)
        assert sweep(tmp_path, tracker, True, sent) == ["bob"]
        assert sweep(tmp_path, tracker, True, sent) == []
        assert "1 lapsed blocks" in sent[-1][2] and key in lapse.digest(tmp_path)[0]
        if outcome == "still-blocked":
            future = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
            lapse.recheck(tmp_path, tracker, key, outcome, who="human", reason="next",
                          recheck_at=future.isoformat())
        else:
            lapse.recheck(tmp_path, tracker, key, outcome)
        assert lapse.digest(tmp_path) == ("", False)
    assert len(sent) == 2
