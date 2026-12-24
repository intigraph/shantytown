"""A named member's context survives a move to another host and harness.

The claim under test is narrow: a target that starts EMPTY can recover who the
member is and what it was doing from the shared graph and the shared board,
with the source host gone. Two stores stand in for two hosts on one machine, so
this says nothing about SSH, credentials or a live harness.

Real code runs at every read: `fleet roles sync` and tooling over HTTP against
a localhost graph, `ops provision`, the SessionStart anchor, and the checkpoint
gate through the br transport. Only the graph server and the `br` binary are
fixtures. The member is disposable and no pane or agent is ever started.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

import pytest
from rdflib import Graph, URIRef

from shantytown import br, cli, provision, resume_brief, session_anchor
from shantytown.files import FilesRegistry
from shantytown.owned_work import OwnedWork
from tests.offline_quipu import OfflineQuipu

# The br transport guard is lifted because the only `br` reachable here is the
# fixture script below, selected by SHANTY_BR_BIN.
pytestmark = pytest.mark.real_store

NS = "https://fleet.example/ontology/"
CREW = "urn:test:crew"
MANIFEST = "urn:test:tools"
MEMBER = "fixture-member"
LEAD = "fixture-lead"
ITEM = "demo-7"
PRIVATE = "source-only-private-note"

HANDOFF = {
    "Task": f"{ITEM}, slice two of the poller",
    "Hold": "admission OFF; the reviewer holds the branch",
    "Pending": "may the root pointer stay group-writable",
    "Owner": LEAD,
    "Evidence": "3f" * 20,
    "Next": f"read {ITEM} for the ruling, relay it, change nothing before that",
}

FAKE_BR = '''\
#!{python}
"""One shared board, kept in ./board.json. Unknown verbs fail loudly."""
import json, os, pathlib, sys
from datetime import datetime, timezone
path = pathlib.Path("board.json")
if not path.exists():
    sys.exit("board unreachable")
board, args = json.loads(path.read_text()), sys.argv[1:]
if args[0] in ("list", "ready"):
    print(json.dumps({{"issues": board["issues"]}}))
elif args[0] == "show":
    print(json.dumps([row for row in board["issues"] if row["id"] == args[1]]))
elif args[:2] == ["comments", "add"]:
    board["comments"].setdefault(args[2], []).append(dict(
        author=os.environ["SHANTY_AGENT"], text=pathlib.Path(args[4]).read_text(),
        created_at=datetime.now(timezone.utc).isoformat()))
    path.write_text(json.dumps(board))
elif args[0] == "comments":
    print(json.dumps(board["comments"].get(args[1], [])))
else:
    sys.exit("unsupported: " + " ".join(args))
'''


class CrewGraph(OfflineQuipu):
    """Unscoped queries read the whole graph, as the registry's do in service."""

    def _scope(self, body):
        if body.get("graph") or body.get("include_kinds"):
            return super()._scope(body)
        union = Graph()
        for name in self.kinds:
            for triple in self.ds.graph(URIRef(name)):
                union.add(triple)
        return union

    def place(self, host):
        """Say where the member runs. The attended placement step of a move."""
        with self.lock:
            self.ds.remove_graph(URIRef(CREW))
        self.load(CREW, textwrap.dedent(f"""
            @prefix a: <{NS}> .
            a:{LEAD} a a:CrewMember ; a:runsOn a:alpha .
            a:target-admin a a:CrewMember ; a:runsOn a:beta .
            a:target-worker a a:CrewMember ; a:reports_to a:target-admin ; a:runsOn a:beta .
            a:{MEMBER} a a:CrewMember ; a:reports_to a:{LEAD} ; a:runsOn a:{host} .
        """))


class Host:
    """One deployment: its own store and workspaces, sharing graph and board."""

    def __init__(self, base, name, graph, board):
        self.name, self.base, self.root = name, base / name, base / name / "store"
        self.workspace = self.base / "workspaces" / MEMBER
        self.workspace.mkdir(parents=True)
        (self.root / "crew").mkdir(parents=True)
        (self.root / "provision").mkdir()
        (self.root / "provision" / provision.CONSENT_TEMPLATE).write_text("{}")
        (self.root / "shantytown.toml").write_text(textwrap.dedent(f"""
            [host]
            name = "{name}"
            [env]
            QUIPU_SERVER = "{graph.url}"
            SHANTY_ONTO_NS = "{NS}"
            SHANTY_TOOLING_MANIFEST = "{MANIFEST}"
            SHANTY_BACKEND = "br"
            SHANTY_BR_REPO = "{board}"
        """))

    def st(self, *args):
        return cli.main(["--root", str(self.root), *args])

    def sync(self):
        return self.st("fleet", "roles", "sync", "--from", "quipu", "--require-host-sync", "1")

    def equip(self, harness):
        """The host-local half of a card. The graph carries none of it."""
        registry = FilesRegistry(self.root / "crew")
        registry.set(replace(registry.get(MEMBER), harness=harness,
                             workspace=str(self.workspace)))
        if harness == "codex":
            config = self.root / "settings" / "codex" / f"agent-{MEMBER}" / "config.toml"
            config.parent.mkdir(parents=True)
            config.write_text('model = "fixture-model"\n')

    def provision(self, *options):
        return self.st(*options, "ops", "provision", MEMBER, "--json")

    def anchor(self):
        return session_anchor.render(str(self.root), MEMBER)

    def gate(self):
        args = Namespace(root=self.root, registry="files", backend=None, repo=None,
                         checkpoint_bead="")
        return cli._durable_checkpoint_gate(args, MEMBER)

    def comments(self):
        args = Namespace(root=self.root, registry="files", backend=None, repo=None)
        return br.comments(cli._tracker(args), ITEM)

    def files(self):
        return [path for path in self.base.rglob("*") if path.is_file()]


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    board = tmp_path / "board"
    board.mkdir()
    (board / "board.json").write_text(json.dumps({"comments": {}, "issues": [
        {"id": ITEM, "title": "Build the poller", "status": "in_progress",
         "assignee": MEMBER, "priority": 1}]}))
    fake = tmp_path / "br"
    fake.write_text(FAKE_BR.format(python=sys.executable))
    fake.chmod(0o755)
    monkeypatch.setenv("SHANTY_BR_BIN", str(fake))
    monkeypatch.setattr(cli, "_panes", lambda *a, **kw: Panes())
    with CrewGraph() as graph:
        graph.place("alpha")
        manifest = json.dumps({"version": 1, "skills": {},
                               "instructions": "Use the shared tools.",
                               "mcpServers": {"code": {"command": "code", "args": ["serve"]}}})
        graph.load(MANIFEST, f"""
            @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
            <{MANIFEST}> rdf:value {json.dumps(manifest)} .
        """)
        yield Namespace(graph=graph, board=board / "board.json",
                        source=Host(tmp_path, "alpha", graph, board),
                        target=Host(tmp_path, "beta", graph, board))


class Panes:
    """No pane exists on either host; anything beyond that question fails."""

    def exists(self, pane):
        return False


def start_source(fleet, harness, monkeypatch, handoff=HANDOFF):
    """The member works on the source, then leaves a checkpoint with the real verb."""
    source = fleet.source
    assert source.sync() == cli.OK
    source.equip(harness)
    assert source.provision() == cli.OK
    stamp = source.root / "launched" / f"{MEMBER}.json"
    stamp.parent.mkdir()
    stamp.write_text("{}")
    os.utime(stamp, (1700000000, 1700000000))
    (source.workspace / "scratch.md").write_text(PRIVATE)
    resume_brief.Briefs(source.root).put(MEMBER, PRIVATE)
    if handoff is None:
        return
    notes = source.base / "notes.md"
    notes.write_text("\n".join(f"{key}: {value}" for key, value in handoff.items()))
    monkeypatch.setenv("SHANTY_AGENT", MEMBER)
    assert source.st("agent", "cycle", "--self", "--checkpoint-file", str(notes),
                     "--no-graph-context", "fixture") == cli.OK
    monkeypatch.delenv("SHANTY_AGENT")


def move(fleet, harness):
    """Place the member on the target, then make every source file unreachable."""
    fleet.graph.place("beta")
    fleet.source.base.rename(fleet.source.base.with_name("alpha-offline"))
    assert list(fleet.target.workspace.iterdir()) == []
    assert fleet.target.sync() == cli.OK
    fleet.target.equip(harness)
    assert fleet.target.provision() == cli.OK


@pytest.mark.parametrize("before,after", [("codex", "claude"), ("claude", "codex")])
def test_an_empty_target_recovers_the_member_with_the_source_gone(
        fleet, monkeypatch, capsys, before, after):
    start_source(fleet, before, monkeypatch)
    # The source's own gate accepts this handoff, so the target is judged on
    # the same evidence a real cycle would have been allowed to rely on.
    accepted = fleet.source.gate()
    assert accepted.ok is True

    move(fleet, after)
    target = fleet.target

    text = target.anchor()
    assert f"You are {MEMBER} — worker, reports to {LEAD}." in text
    assert re.search(rf"\b{ITEM}\b", text)

    [comment] = target.comments()
    assert comment["author"] == MEMBER and comment["text"] == accepted.checkpoint
    recovered = dict(line.split(": ", 1) for line in comment["text"].splitlines())
    assert recovered == HANDOFF

    # The kit comes from the graph and is written for the NEW harness.
    assert provision.servers_in(target.workspace / ".mcp.json") == ["code"]
    if after == "codex":
        config = target.root / "settings" / "codex" / f"agent-{MEMBER}" / "config.toml"
        assert list(tomllib.loads(config.read_text())["mcp_servers"]) == ["code"]
    assert FilesRegistry(target.root / "crew").get(MEMBER).harness == after

    # Nothing private or host-local came along, including the pending brief.
    assert not any(PRIVATE in path.read_text(errors="replace") for path in target.files())
    monkeypatch.setenv("SHANTY_AGENT", MEMBER)
    capsys.readouterr()
    assert resume_brief.main(["--root", str(target.root)]) == 0
    assert capsys.readouterr().out == ""


def test_the_graph_does_not_supply_harness_model_or_workspace(fleet):
    """The projected card is identity and placement only. Until the graph holds
    the rest, a move needs an operator to choose them on the target."""
    fleet.graph.place("beta")
    assert fleet.target.sync() == cli.OK
    card = FilesRegistry(fleet.target.root / "crew").get(MEMBER)
    assert (card.host, card.reports_to) == ("beta", LEAD)
    assert (card.harness, card.model, card.workspace) == (None,) * 3
    assert fleet.target.provision() == cli.REFUSED
    assert list(fleet.target.workspace.iterdir()) == []


def test_no_handoff_is_reported_missing_on_both_hosts(fleet, monkeypatch):
    start_source(fleet, "codex", monkeypatch, handoff=None)
    assert fleet.source.gate().ok is False
    move(fleet, "claude")
    assert fleet.target.comments() == []
    # The target never launched this member, so it cannot date a handoff. That
    # must read as UNKNOWN, never as a pass.
    gate = fleet.target.gate()
    assert gate.ok is None and "no launch stamp" in gate.note


def test_another_authors_comment_is_not_the_members_handoff(fleet, monkeypatch):
    start_source(fleet, "codex", monkeypatch)
    board = json.loads(fleet.board.read_text())
    board["comments"][ITEM][0]["author"] = LEAD
    fleet.board.write_text(json.dumps(board))
    assert fleet.source.gate().ok is False


def test_a_handoff_older_than_the_source_launch_is_stale(fleet, monkeypatch):
    start_source(fleet, "codex", monkeypatch)
    board = json.loads(fleet.board.read_text())
    board["comments"][ITEM][0]["created_at"] = "2020-01-01T00:00:00Z"
    fleet.board.write_text(json.dumps(board))
    assert fleet.source.gate().ok is False


def test_an_unreadable_board_is_unknown_not_an_empty_plate(fleet, monkeypatch):
    start_source(fleet, "codex", monkeypatch)
    move(fleet, "claude")
    fleet.board.unlink()
    with pytest.raises(RuntimeError, match="board unreachable"):
        fleet.target.comments()
    gate = fleet.target.gate()
    assert gate.ok is None
    text = fleet.target.anchor()
    assert "could not read your plate" in text and ITEM not in text


def test_a_member_missing_from_the_graph_cannot_be_projected(fleet):
    with fleet.graph.lock:
        fleet.graph.ds.remove_graph(URIRef(CREW))
    assert fleet.target.sync() == cli.CANNOT_TELL
    with pytest.raises(LookupError):
        FilesRegistry(fleet.target.root / "crew").get(MEMBER)
    assert "could not read your plate" in fleet.target.anchor()


def test_the_target_cannot_take_a_member_still_placed_on_the_source(fleet):
    assert fleet.target.sync() == cli.OK                  # projects its own crew only
    with pytest.raises(LookupError):
        FilesRegistry(fleet.target.root / "crew").get(MEMBER)
    assert fleet.target.provision() == cli.REFUSED
    assert list(fleet.target.workspace.iterdir()) == []


def test_the_old_host_is_refused_when_it_reads_the_placement(fleet, monkeypatch, capsys):
    start_source(fleet, "codex", monkeypatch)
    fleet.graph.place("beta")
    capsys.readouterr()
    assert fleet.source.provision("--registry", "quipu") == cli.REFUSED
    assert "not in this rig's local crew" in capsys.readouterr().err


@pytest.mark.xfail(
    reason="no crew lease with a takeover counter: the old host trusts its own card, "
    "and roles sync leaves the card of a member placed elsewhere untouched",
    strict=True, raises=AssertionError)
def test_the_old_host_is_refused_from_its_own_stale_card(fleet, monkeypatch):
    """The takeover fence a safe move needs. Strict, so landing it turns this red
    and forces the marker off."""
    start_source(fleet, "codex", monkeypatch)
    fleet.graph.place("beta")
    assert fleet.source.sync() == cli.OK
    assert fleet.source.provision() == cli.REFUSED


def test_a_stale_launch_generation_cannot_stop_its_successor(fleet):
    """The one generation fence that exists. It is local to a store: each host
    mints its own, so it orders launches on one host and not across a move."""
    work = OwnedWork(fleet.target.root)
    work.launch(MEMBER, now=100, roster_recorded=True)
    old = work.snapshot()[MEMBER]["generation"]
    work.launch(MEMBER, now=200, roster_recorded=True)
    work.stop(MEMBER, at=300, generation=old)
    assert work.snapshot()[MEMBER]["state"] == "live"
    work.stop(MEMBER, at=300, generation=work.snapshot()[MEMBER]["generation"])
    assert work.snapshot()[MEMBER]["state"] == "stopped"
