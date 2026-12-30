"""Completion identity across isolated OpenCode launches, offline.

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
from pathlib import Path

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
    pytest.param([("A", "pre:s:c ok:s:c"), ("A", "ok:s:c ok:s:c")], ["A:s:c"],
                 [("A:s:c", "paired", "success")], id="resume-replay-is-dropped"),
    pytest.param([("A", "pre:s:c error:s:c"), ("A", "ok:s:c")], ["A:s:c"],
                 [("A:s:c", "paired", "failed")], id="resume-keeps-first-end-on-contradiction"),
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


def test_lost_receipt_is_not_retried_on_resume(fleet):
    (fleet.shared / "lose-ack").touch()
    fleet.launch("A", "pre:s:c ok:s:c ok:s:c")
    assert not (fleet.shared / "lose-ack").exists()
    assert fleet.effects() == ["A:s:c"]
    fleet.launch("A", "ok:s:c")
    assert fleet.effects() == ["A:s:c"]


def test_same_ids_are_independent_across_jobs(fleet):
    for job in ("A", "A", "B"):
        fleet.launch(job, "ok:s:c")
    assert fleet.effects() == ["A:s:c", "B:s:c"]
    assert fleet.stats() == (2, [("A:s:c", "unpaired", "success"),
                                 ("B:s:c", "unpaired", "success")])


def test_claim_retains_no_payload_or_raw_ids(fleet):
    fleet.launch("A", "private-output:private-session:private-call")
    state = Path(fleet.homes()[0]) / ".state"
    marker, = state.iterdir()
    assert "private" not in marker.name
    assert marker.read_bytes() == b""
    assert marker.stat().st_mode & 0o077 == 0


def test_bridge_refuses_redirected_state_before_dispatch(fleet, capfd):
    fleet.launch("B", "pre:s:c")
    other = Path(fleet.homes()[0]) / ".state"
    host = fleet.root / "host.mjs"
    host.write_text(f"process.env.XDG_STATE_HOME = {json.dumps(str(other))};\n" + HOST)
    with pytest.raises(subprocess.CalledProcessError):
        fleet.launch("A", "ok:s:c")
    assert "completion state does not match job" in capfd.readouterr().err
    assert not list(other.iterdir())
    assert fleet.effects() == []


# Independent module instances meet just before the real exclusive open.
# A timeout fails the test even if only one worker got far enough to dispatch.
RACING_HOST = """
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
import {Worker, isMainThread, workerData} from 'node:worker_threads';
import {once} from 'node:events';
import assert from 'node:assert/strict';

if (isMainThread) {
  const arrivals = new Int32Array(new SharedArrayBuffer(4));
  const run = async () => {
    const worker = new Worker(new URL(import.meta.url), {workerData: arrivals});
    const [code] = await once(worker, 'exit');
    assert.equal(code, 0);
  };
  await Promise.all([run(), run()]);
  assert.equal(Atomics.load(arrivals, 0), 2);
} else {
  const open = fs.openSync;
  fs.openSync = (path, ...args) => {
    if (String(path).startsWith(process.env.XDG_STATE_HOME + '/completion-')) {
      if (Atomics.add(workerData, 0, 1) === 0) {
        assert.notEqual(Atomics.wait(workerData, 0, 1, 10000), 'timed-out');
      } else {
        Atomics.notify(workerData, 0);
      }
    }
    return open(path, ...args);
  };
  syncBuiltinESMExports();
  await import('./single.mjs');
}
"""


def test_simultaneous_bridges_claim_once_per_private_job(fleet):
    (fleet.root / "single.mjs").write_text(HOST)
    (fleet.root / "host.mjs").write_text(RACING_HOST)
    for job in ("A", "B"):
        fleet.launch(job, "ok:s:c")
    a, b = (str(fleet.root / f"settings/opencode/job-{card.name}/home")
            for card in fleet.cards.values())
    assert fleet.homes() == [a, a, b, b]
    assert fleet.effects() == ["A:s:c", "B:s:c"]
    assert fleet.stats() == (2, [("A:s:c", "unpaired", "success"),
                                 ("B:s:c", "unpaired", "success")])


def test_interruption_before_first_observer_loses_completion_on_resume(fleet):
    """At-most-once dispatch trades recovery for duplicate suppression."""
    fleet.launch("A", "pre:s:c")
    state = Path(fleet.homes()[0]) / ".state"
    assert not list(state.iterdir())
    host = fleet.root / "host.mjs"
    host.write_text("""
import childProcess from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
childProcess.spawn = () => process.exit(73);
syncBuiltinESMExports();
""" + HOST)
    with pytest.raises(subprocess.CalledProcessError) as interrupted:
        fleet.launch("A", "ok:s:c")
    assert interrupted.value.returncode == 73
    marker, = state.glob("completion-*")
    assert marker.is_file()
    assert fleet.effects() == []
    assert fleet.stats() == (0, [("A:s:c", "paired", "open")])

    # Unlike a lost acknowledgement, no receiver committed an effect. The
    # surviving claim still suppresses replay, leaving the original call open.
    host.write_text(HOST)
    fleet.launch("A", "ok:s:c ok:s:c ok:s:other")
    assert fleet.effects() == ["A:s:other"]
    assert fleet.stats() == (1, [("A:s:c", "paired", "open"),
                                 ("A:s:other", "unpaired", "success")])


SECOND_OBSERVER_HOST = """
import childProcess from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
const spawn = childProcess.spawn;
let attempts = 0;
childProcess.spawn = (...args) => {
  if (++attempts !== 2) return spawn(...args);
  if (interrupt) process.exit(73);
  const child = spawn(...args);
  let reply = '';
  child.stdout.on('data', chunk => {reply += chunk;});
  child.on('close', code => console.log(JSON.stringify([code, reply.trim()])));
  return child;
};
syncBuiltinESMExports();
""" + HOST


def interrupt_after_capture(fleet):
    (fleet.root / "host.mjs").write_text("const interrupt = true;\n" + SECOND_OBSERVER_HOST)
    with pytest.raises(subprocess.CalledProcessError) as interrupted:
        fleet.launch("A", "ok:s:c")
    assert interrupted.value.returncode == 73

    (fleet.root / "host.mjs").write_text(HOST)


def test_interruption_between_observers_loses_second_delivery_on_resume(fleet):
    fleet.launch("A", "pre:s:c")
    interrupt_after_capture(fleet)

    def captures():
        return [(p["hook_event_name"], p["session_id"], call_id(p))
                for p in journal(fleet.shared, "capture")]

    captured = [("PreToolUse", "s", "c"), ("PostToolUse", "s", "c")]
    completed = [("A:s:c", "paired", "success")]
    assert captures() == captured
    assert fleet.effects() == []
    assert fleet.stats() == (1, completed)

    # The claim covers both observers. Replay neither repeats capture nor
    # delivers the missed notification to the second receiver.
    fleet.launch("A", "ok:s:c")
    assert captures() == captured
    assert fleet.effects() == []
    assert fleet.stats() == (1, completed)

    fleet.launch("A", "pre:s:other ok:s:other")
    assert len(set(fleet.homes())) == 1
    assert captures() == captured + [("PreToolUse", "s", "other"), ("PostToolUse", "s", "other")]
    assert fleet.effects() == ["A:s:other"]
    assert fleet.stats() == (2, completed + [("A:s:other", "paired", "success")])


def restart_evidence(state, database):
    """Compare logical records across runs, ignoring clocks and filesystem metadata."""
    files = {path.name: path.read_bytes() for path in state.iterdir()}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        events = db.execute("SELECT count(*) FROM events WHERE kind='tool'").fetchone()[0]
        outcomes = db.execute(
            "SELECT agent, session, call_id, started IS NOT NULL, ended IS NOT NULL, state "
            "FROM tool_outcomes ORDER BY agent, session, call_id"
        ).fetchall()
    return files, events, outcomes


def test_secondary_delivery_unknown_after_restart(tmp_path, monkeypatch, capfd):
    records = {}
    oracles = {}
    for case in ("partial", "lost-ack", "confirmed"):
        root = tmp_path / case
        root.mkdir()
        fleet = Fleet(root, monkeypatch)
        fleet.launch("A", "pre:s:c")
        if case == "partial":
            interrupt_after_capture(fleet)
        else:
            if case == "lost-ack":
                (fleet.shared / "lose-ack").touch()
            host = root / "host.mjs"
            host.write_text("const interrupt = false;\n" + SECOND_OBSERVER_HOST)
            fleet.launch("A", "ok:s:c")
            host.write_text(HOST)
        reply = capfd.readouterr().out.strip()

        # Restart without sending another completion. Only the private claim and
        # the stats store are available to a diagnostic in the new process.
        fleet.launch("A", "")
        agent = fleet.cards["A"].name
        state = root / "settings" / "opencode" / f"job-{agent}" / "home" / ".state"
        records[case] = restart_evidence(state, fleet.shared / "stats.sqlite")
        files, events, outcomes = records[case]
        marker, = files
        assert marker.startswith("completion-") and files[marker] == b""
        assert events == 1
        assert outcomes == [(agent, "s", "c", 1, 1, "success")]
        oracles[case] = fleet.effects(), json.loads(reply) if reply else None

    assert records["partial"] == records["lost-ack"] == records["confirmed"]
    # A unique history could identify delivery. These records admit all three,
    # even though the first observer has a paired, successful completion.
    for observed in records.values():
        possible = [case for case, evidence in records.items() if evidence == observed]
        diagnosis = possible[0] if len(possible) == 1 else "UNKNOWN"
        assert diagnosis == "UNKNOWN"

    assert oracles["partial"] == ([], None)
    assert oracles["lost-ack"] == (["A:s:c"], [1, ""])
    effects, (code, ack) = oracles["confirmed"]
    assert effects == ["A:s:c"] and code == 0
    assert json.loads(ack) == {"received": True}
