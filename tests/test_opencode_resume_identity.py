"""Completion identity across isolated OpenCode launches, offline.

One bridge claims each session and call in memory. A relaunched job gets its own
private state back but a new bridge, so that claim is gone and a replay reaches
the receiver again. These cases record that limit beside the cases that hold; a
durable claim must change the resumed rows here on purpose.

The host and the receiver are both synthetic. Nothing here shows which call IDs
or replays a native resume sends.
"""

import json
import shlex
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace

import pytest

from shantytown import ephemeral as eph, job_tools as jobs
from shantytown.harness import get as get_harness
from shantytown.opencode import PLUGIN_NAME
from shantytown.opencode_bridge import SOURCE
from test_job_tool_profiles import _opencode_job
from test_opencode_completions import HOOK, call_id, command, journal

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="OpenCode bridge requires Node")

# Loads the bridge and options that the launched job's own config selects.
HOST = """
import {appendFileSync, readFileSync} from 'node:fs';

const {plugin: [[uri, options]]} = JSON.parse(readFileSync(process.env.OPENCODE_CONFIG));
const source = readFileSync(new URL(uri)).toString('base64');
const {default: plugin} = await import('data:text/javascript;base64,' + source);
const bridge = await plugin({directory:process.cwd(), client:{}}, options);
appendFileSync(process.env.PROBE_HOMES, process.env.HOME + '\\n');
for (const [event, sessionID, callID] of JSON.parse(process.env.PROBE_STEPS)) {
  const args = {command:'echo synthetic'};
  const input = {sessionID, tool:'bash', callID, args};
  if (event === 'pre') await bridge['tool.execute.before'](input, {args});
  else await bridge['tool.execute.after'](input,
    event === 'error' ? {error:'synthetic failure'} : {output:event});
}
"""


class Fleet:
    """Two profiled jobs that share one stats store and one fake dp receiver."""

    def __init__(self, tmp_path, monkeypatch):
        rec, a, self.base, workspace = _opencode_job(tmp_path, monkeypatch)
        other = tmp_path / "other"
        other.mkdir()
        shutil.copy(workspace / ".mcp.json", other)
        b = replace(a, name="eph-task-d4e5f6", workspace=str(other))
        eph.write(tmp_path, dict(rec, name=b.name, workspace=b.workspace))
        self.root, self.cards = tmp_path, {"A": a, "B": b}
        self.names = {card.name: job for job, card in self.cards.items()}

        self.shared = tmp_path / "shared"
        self.shared.mkdir()
        (self.shared / "hook.py").write_text(HOOK)
        enter = f"cd {shlex.quote(str(self.shared))} && "
        capture = {"type": "command", "command": enter + shlex.join(command("capture"))}
        # The dp payload names no agent; only the hook environment does.
        dp = {"type": "command", "command": enter + 'echo "$QUIPU_AGENT" >> receivers && '
              + shlex.join(command("dp"))}
        config = json.loads(self.base.read_text())
        config["plugin"][0][1]["hooks"] = {"PreToolUse": [{"hooks": [capture]}],
                                           "PostToolUse": [{"hooks": [capture, dp]}]}
        self.base.write_text(json.dumps(config))
        (self.base.parent / PLUGIN_NAME).write_text(SOURCE)

        # Only env and the synthetic host are on PATH, never an installed OpenCode.
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "env").symlink_to("/usr/bin/env")
        (tmp_path / "host.mjs").write_text(HOST)
        stub = self.bin / "opencode"
        host = shlex.join([shutil.which("node"), str(tmp_path / "host.mjs")])
        stub.write_text(f"#!/bin/sh\nexec {host}\n")
        stub.chmod(0o700)

    def launch(self, job, steps):
        """One process, so one new bridge, through the real job launch line."""
        card = self.cards[job]
        target = jobs.prepare_settings(self.root, card, str(self.base))
        line = get_harness("opencode").launch(card, target, root=self.root)
        subprocess.run(["/bin/sh", "-c", line], check=True, timeout=60, env={
            "HOME": str(self.root / "ambient"), "PATH": str(self.bin),
            # A named agent would otherwise try to publish its heartbeat.
            "SHANTY_OWNED_WORK_PUBLISH": "0",
            "PROBE_HOMES": str(self.root / "homes"),
            "PROBE_STEPS": json.dumps([step.split(":") for step in steps.split()])})

    def homes(self):
        return (self.root / "homes").read_text().splitlines()

    def effects(self):
        receivers = self.shared / "receivers"
        agents = receivers.read_text().splitlines() if receivers.exists() else []
        return [f"{self.names[agent]}:{p['session_id']}:{call_id(p)}"
                for agent, p in zip(agents, journal(self.shared, "dp"), strict=True)]

    def stats(self):
        with closing(sqlite3.connect(self.shared / "stats.sqlite")) as db:
            events, = db.execute("SELECT count(*) FROM events WHERE kind='tool'").fetchone()
            rows = db.execute("SELECT agent, session, call_id, started IS NOT NULL, state "
                              "FROM tool_outcomes ORDER BY agent, session, call_id").fetchall()
        return events, [(f"{self.names[agent]}:{session}:{call}", "paired" if started else "unpaired", state)
                        for agent, session, call, started, state in rows]


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    return Fleet(tmp_path, monkeypatch)


# Each launch is (job, steps); a step is event:session:call.
@pytest.mark.parametrize("launches, effects, outcomes", [
    pytest.param([("A", "pre:s:c ok:s:c ok:s:c")], ["A:s:c"],
                 [("A:s:c", "paired", "success")], id="one-bridge-replay-is-dropped"),
    pytest.param([("A", "pre:s:c ok:s:c ok:t:c")], ["A:s:c", "A:t:c"],
                 [("A:s:c", "paired", "success"), ("A:t:c", "unpaired", "success")],
                 id="one-bridge-separates-sessions"),
    pytest.param([("A", "pre:s:c"), ("A", "ok:s:c")], ["A:s:c"],
                 [("A:s:c", "paired", "success")], id="resume-completes-an-open-call-once"),
    # LIMIT: the claim died with the first bridge, so dp and events count twice.
    pytest.param([("A", "pre:s:c ok:s:c"), ("A", "ok:s:c ok:s:c")], ["A:s:c", "A:s:c"],
                 [("A:s:c", "paired", "success")], id="resume-replay-is-delivered-once-more"),
    # LIMIT: dp gets both answers; the outcome row keeps the first end.
    pytest.param([("A", "pre:s:c error:s:c"), ("A", "ok:s:c")], ["A:s:c", "A:s:c"],
                 [("A:s:c", "paired", "failed")], id="resume-replay-can-contradict-the-first-end"),
    pytest.param([("A", "pre:s:c ok:s:c"), ("B", "pre:t:c ok:t:c")], ["A:s:c", "B:t:c"],
                 [("A:s:c", "paired", "success"), ("B:t:c", "paired", "success")],
                 id="separate-job-and-session"),
    pytest.param([("A", "pre:s:c"), ("B", "ok:s:c")], ["B:s:c"],
                 [("A:s:c", "paired", "open"), ("B:s:c", "unpaired", "success")],
                 id="separate-job-cannot-end-the-same-ids"),
])
def test_completion_identity_across_launches(fleet, launches, effects, outcomes):
    for job, steps in launches:
        fleet.launch(job, steps)
    assert fleet.effects() == effects
    assert fleet.stats() == (len(effects), outcomes)
    # A resume did return to the job's own state, and only to it.
    assert fleet.homes() == [
        str(fleet.root / f"settings/opencode/job-{fleet.cards[job].name}/home") for job, _ in launches]


def test_lost_receipt_is_not_retried_until_a_resume_repeats_the_effect(fleet):
    (fleet.shared / "lose-ack").touch()
    fleet.launch("A", "pre:s:c ok:s:c ok:s:c")
    assert not (fleet.shared / "lose-ack").exists()
    assert fleet.effects() == ["A:s:c"]
    fleet.launch("A", "ok:s:c")
    assert fleet.effects() == ["A:s:c", "A:s:c"]


def test_receiver_needs_more_than_the_ids_to_tell_a_replay_from_another_job(fleet):
    for job in ("A", "A", "B"):
        fleet.launch(job, "ok:s:c")
    first, replay, other = journal(fleet.shared, "dp")
    # A replay carries no attempt or bridge marker.
    assert replay == first
    # Another job with the same IDs differs by its workspace alone.
    assert first.keys() == other.keys()
    assert {key for key in first if first[key] != other[key]} == {"cwd"}
    assert fleet.effects() == ["A:s:c", "A:s:c", "B:s:c"]
