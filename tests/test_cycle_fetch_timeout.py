"""Real Git transport preflights, with only pane lifecycle calls replaced."""
from argparse import Namespace
import json
import os
import time

import pytest

from shantytown import cli, config
from shantytown.cycle import DurableGate, Requests
from shantytown.files import FilesRegistry
from shantytown.workspace import tree_staleness
from test_staleness import _repo, _clone, _run, _commit


class _NoPane:
    """No pane for this fixture's session, so cycle can only take the relaunch path.

    These tests are about the Git transport preflight, not about which mechanism
    a cycle picks. Reporting the session as absent is what keeps them that way:
    it is the one answer that leaves no in-place option to weigh, so the assertion
    below still reads stop/launch/dispatch for the reason it always did.
    """

    def exists(self, session: str) -> bool:
        return False


def world(tmp_path, monkeypatch):
    upstream = _repo(tmp_path / "upstream")
    clone = _clone(upstream, tmp_path / "clone", remote="tracked")
    root = tmp_path / "deployment"
    (root / "crew").mkdir(parents=True)
    card = root / "crew" / "worker.json"
    card.write_text(json.dumps({"role": "worker", "workspace": str(clone),
                                "pane": "fixture-worker"}))
    requests = Requests(root)
    requests.request("worker", "fixture checkpoint")
    monkeypatch.setattr(cli, "_registry", lambda a: FilesRegistry(root / "crew"))
    monkeypatch.setattr(cli, "_agent_trees", lambda *a, **kw: [clone])
    monkeypatch.setattr(cli, "_durable_checkpoint_gate",
                        lambda *a: DurableGate("worker", ok=True))
    actions = []
    monkeypatch.setattr(cli, "_cmd_stop", lambda a: actions.append("stop") or cli.OK)
    monkeypatch.setattr(cli, "_panes", lambda a: _NoPane())
    monkeypatch.setattr(cli, "_runtime", lambda *a: object())
    monkeypatch.setattr(cli, "_launch_admitted", lambda *a, **kw: cli.OK)
    monkeypatch.setattr(cli, "_launch", lambda *a: actions.append("launch") or cli.OK)
    monkeypatch.setattr(cli, "_redispatch_after_cycle", lambda *a: actions.append("dispatch"))
    args = Namespace(root=root, agent="worker", reason="fixture checkpoint",
                     allow_loss=False, dry_run=False)
    return args, upstream, clone, card, requests, actions


@pytest.mark.usefixtures("dead_forge_transport")
@pytest.mark.parametrize("already_refused", [False, True])
def test_hanging_fetch_refuses_without_mutating_state(tmp_path, monkeypatch, capsys,
                                                     already_refused):
    args, _, clone, card, requests, actions = world(tmp_path, monkeypatch)
    # Shared callers run real local fetches that can exceed 0.3s under CI load.
    (args.root / "shantytown.toml").write_text(
        "[keep_current]\nfetch_timeout_seconds = 0.3\n")
    if already_refused:
        requests.mark_unknown("worker", "prior indeterminate observation")
    card_before, request_before = card.read_bytes(), requests.path.read_bytes()
    _run(clone, "remote", "set-url", "tracked", "ssh://fixture.invalid/repo")
    pidfile = tmp_path / "transport.pid"
    transport = tmp_path / "transport"
    transport.write_text(f'#!/bin/sh\necho $$ > "{pidfile}"\nexec sleep 120\n')
    transport.chmod(0o700)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(transport))
    monkeypatch.setenv("GIT_SSH_VARIANT", "ssh")
    started = time.monotonic()
    assert cli._cmd_cycle(args) == cli.CANNOT_TELL
    assert time.monotonic() - started < 10
    output = capsys.readouterr()
    assert not output.out
    assert len(output.err.strip().splitlines()) == 1
    assert "fetch timed out after 0.3s" in output.err
    assert "Traceback" not in output.err
    assert card.read_bytes() == card_before
    before_record = json.loads(request_before)['worker']
    after_record = requests.pending()['worker']
    assert after_record['refused'] is None
    assert after_record['observation']['kind'] == 'unknown'
    assert after_record['observation']['reason'] == 'fetch timed out after 0.3s'
    assert {k:v for k,v in after_record.items() if k != 'observation'} == {
        k:v for k,v in before_record.items() if k != 'observation'}
    assert actions == []
    pid = int(pidfile.read_text())
    # A timed-out fetch must not leave its transport running in the background.
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("timed-out transport survived")


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("why", ["config", "timeout", "dirty", "no handoff"])
def test_a_previewed_refusal_leaves_the_pending_request_alone(tmp_path, monkeypatch, capsys, why, dry_run):
    """tend withdraws a request marked refused, so a preview of another agent's
    cycle could cancel the cycle that agent had asked for."""
    import subprocess
    args, _, clone, _card, requests, actions = world(tmp_path, monkeypatch)
    args.dry_run = dry_run

    def fail(error):
        def raising(*a, **kw):
            raise error
        monkeypatch.setattr(cli, "_agent_trees", raising)
    if why == "config":
        fail(config.ConfigError("bad key"))
    elif why == "timeout":
        fail(subprocess.TimeoutExpired(["git", "fetch"], 1))
    elif why == "dirty":
        (clone / next(p.name for p in clone.iterdir() if p.is_file())).write_text("not committed")
    else:
        monkeypatch.setattr(cli, "_durable_checkpoint_gate", lambda *a: DurableGate("worker", ok=False))
    before = requests.path.read_bytes()
    assert cli._cmd_cycle(args) in (cli.REFUSED, cli.CANNOT_TELL)
    assert capsys.readouterr().err and actions == []
    assert (requests.path.read_bytes() == before) is dry_run


def test_normal_cycle_skips_broken_untracked_remote(tmp_path, monkeypatch):
    args, _, clone, card, requests, actions = world(tmp_path, monkeypatch)
    _run(clone, "remote", "add", "unused", str(tmp_path / "does-not-exist"))
    before = card.read_bytes()
    assert cli._cmd_cycle(args) == cli.OK
    assert actions == ["stop", "launch", "dispatch"]
    assert requests.pending() == {}
    assert card.read_bytes() == before


def test_skipped_remote_cannot_hide_an_orphan(tmp_path):
    upstream = _repo(tmp_path / "upstream")
    clone = _clone(upstream, tmp_path / "clone")
    other = _clone(upstream, tmp_path / "other")
    _run(clone, "remote", "add", "unused", str(other))
    _commit(other, "only-on-other")
    _run(clone, "fetch", "unused")
    _run(clone, "merge", "--ff-only", "unused/main")
    _run(other, "checkout", "--detach", "HEAD~1")
    _run(other, "branch", "-D", "main")
    assert tree_staleness(clone).unpushed == 0  # stale ref falsely reassures
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 1


@pytest.mark.parametrize("value", ["0", "-1", "true", '"slow"', "inf", "nan"])
def test_invalid_fetch_budget_refuses(tmp_path, value):
    (tmp_path / "shantytown.toml").write_text(
        f"[keep_current]\nfetch_timeout_seconds = {value}\n")
    with pytest.raises(config.ConfigError, match="finite positive"):
        config.load(tmp_path)


def test_default_fetch_budget(tmp_path):
    assert config.load(tmp_path).keep_current_fetch_timeout_seconds == 180


def test_scoped_publication_refusal_names_what_was_checked(tmp_path):
    from shantytown.cycle import assess
    upstream = _repo(tmp_path / "upstream")
    clone = _clone(upstream, tmp_path / "clone")
    _commit(clone, "not-published")
    verdict = assess("worker", [clone], "checkpoint",
                     lambda t: tree_staleness(t, fetch=True, tracked_only=True),
                     reachable=lambda t: True)
    assert not verdict.ok
    assert "not verified on remote origin" in verdict.render()
    assert "on no remote ref" not in verdict.render()


def test_feature_tracks_fork_not_main_upstream(tmp_path):
    upstream = _repo(tmp_path / 'upstream')
    fork = _clone(upstream, tmp_path / 'fork')
    clone = _clone(upstream, tmp_path / 'clone')
    _run(clone, 'remote', 'add', 'fork', str(fork))
    _run(clone, 'checkout', '-b', 'feature')
    _commit(clone, 'published-on-fork')
    _run(clone, 'push', '-u', 'fork', 'feature')
    # No contact with main's remote is needed; it may belong to someone else.
    _run(clone, 'remote', 'set-url', 'origin', str(tmp_path / 'absent'))
    measured = tree_staleness(clone, fetch=True, tracked_only=True)
    assert measured.error is None and measured.unverified is None
    assert measured.unpushed == 0
    assert measured.publication_remote == 'fork'
    _run(fork, 'branch', '-D', 'feature')
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 1


def test_explicit_trusted_peer_can_prove_publication(tmp_path):
    upstream = _repo(tmp_path / 'upstream')
    fork = _clone(upstream, tmp_path / 'fork')
    clone = _clone(upstream, tmp_path / 'clone')
    _run(clone, 'remote', 'add', 'fork', str(fork))
    _commit(clone, 'published-on-fork')
    _run(clone, 'push', 'fork', 'HEAD:feature')
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 1
    _run(clone, 'config', 'remote.fork.st-push-allowed', 'true')
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 0
    _run(fork, 'branch', '-D', 'feature')
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 1


def test_other_worktrees_unpublished_branches_do_not_block(tmp_path):
    upstream = _repo(tmp_path / 'upstream')
    clone = _clone(upstream, tmp_path / 'clone')
    sibling = tmp_path / 'sibling'
    _run(clone, 'worktree', 'add', '-b', 'other-agent', str(sibling))
    _commit(sibling, 'other-agents-work')
    assert tree_staleness(clone, fetch=True, tracked_only=True).unpushed == 0
    assert tree_staleness(sibling, fetch=True, tracked_only=True).unpushed == 1


def test_failed_trusted_fetch_cannot_certify_stale_publication(tmp_path):
    upstream = _repo(tmp_path / 'upstream')
    fork = _clone(upstream, tmp_path / 'fork')
    clone = _clone(upstream, tmp_path / 'clone')
    _run(clone, 'remote', 'add', 'fork', str(fork))
    _run(clone, 'config', 'remote.fork.st-push-allowed', 'true')
    _commit(clone, 'published-on-fork')
    _run(clone, 'push', 'fork', 'HEAD:feature')
    _run(clone, 'remote', 'set-url', 'fork', str(tmp_path / 'absent'))
    measured = tree_staleness(clone, fetch=True, tracked_only=True)
    assert measured.unverified
    assert measured.unpushed == 1


def test_many_trees_each_receive_the_full_fetch_budget(tmp_path, monkeypatch):
    from shantytown import workspace
    args, upstream, clone, _, requests, actions = world(tmp_path, monkeypatch)
    (args.root / "shantytown.toml").write_text(
        "[keep_current]\nfetch_timeout_seconds = 180\n")
    trees = [clone] + [_clone(upstream, tmp_path / f"tree-{i}") for i in range(39)]
    monkeypatch.setattr(cli, "_agent_trees", lambda *a, **kw: trees)
    observed = []
    original = workspace.run_with_group_timeout
    def transport(argv, timeout, **kw):
        if "fetch" in argv:
            observed.append((argv[2], timeout))
        return original(argv, timeout, **kw)
    monkeypatch.setattr(workspace, "run_with_group_timeout", transport)
    assert cli._cmd_cycle(args) == cli.OK
    assert observed == [(str(tree), 180) for tree in trees]
    assert actions == ["stop", "launch", "dispatch"]
    assert requests.pending() == {}


@pytest.mark.parametrize('status,terminal',[(400,True),(403,True),(408,False),(429,False),(503,False)])
def test_explicit_http_refusal_is_distinct_from_transient_transport(tmp_path,monkeypatch,status,terminal):
    from urllib.error import HTTPError
    args,_,_,_,requests,actions=world(tmp_path,monkeypatch)
    def fail(*a,**kw):raise HTTPError('https://example.test/preflight',status,'fixture',None,None)
    monkeypatch.setattr(cli,'_agent_trees',fail)
    assert cli._cmd_cycle(args)==(cli.REFUSED if terminal else cli.CANNOT_TELL)
    record=requests.pending()['worker']
    if terminal:
        assert record['refused']['kind']=='refused'
        assert requests.withdraw_refused()
        assert requests.pending()=={}
    else:
        assert record['observation']['kind']=='unknown' and record['refused'] is None
        assert requests.withdraw_refused()=={}
        assert requests.pending()['worker']['checkpoint']=='fixture checkpoint'
    assert actions==[]
