"""Local labels and prerequisites must not claim advertised names or phone use."""
import json
import os
import sys
from types import SimpleNamespace

import pytest

from shantytown import agent_remote as remote
from shantytown.protocols import Agent, Answer


class Registry:
    def __init__(self, cards):
        self.cards = cards

    def all(self):
        return Answer(self.cards, "fixture", True)


class Connected:
    def __init__(self, *_):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def rpc(self, method, params):
        assert method == "remoteControl/status/read", "discovery must not pair, enable or launch"
        return {"status": "connected", "serverName": "same-host"}


def test_duplicate_names_are_reported_without_inventing_advertised_identity(monkeypatch, capsys):
    monkeypatch.setattr(remote, "local_host", lambda _: "host-a")
    cards = [Agent(name, harness="codex", host="host-a") for name in ("alice", "bob")]
    args = SimpleNamespace(remote_action="list", json=True, timeout=1)
    assert remote.run(args, Registry(cards), control_factory=Connected) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["local_label"] for row in rows] == ["host-a/alice", "host-a/bob"]
    assert all(row["server_name"] == "same-host" for row in rows)
    assert all(row["duplicate_server_name"] for row in rows)
    assert all(row["phone_visibility"] == "unverified" for row in rows)


def test_unresolved_host_does_not_invent_a_unique_host_label(monkeypatch, capsys):
    monkeypatch.setattr(remote, "local_host", lambda _: None)
    args = SimpleNamespace(remote_action="list", json=True, timeout=1)
    assert remote.run(args, Registry([Agent("alice", harness="codex")]), control_factory=Connected) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["local_label"] is None
    assert row["duplicate_server_name"] is False  # Only the observed listing, not all phone entries.


def setup_root(tmp_path, enabled="true"):
    root = tmp_path / "root"
    home = root / "settings/codex/worker"
    home.mkdir(parents=True)
    (home / "config.toml").write_text("")
    (root / "shantytown.toml").write_text(f'[env]\nSHANTY_REMOTE_CONTROL = "{enabled}"\n')
    return root, home


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_missing_payload_and_explicit_optout_are_readonly(tmp_path, enabled):
    root, home = setup_root(tmp_path, enabled)
    before = sorted(root.rglob("*"))
    card = Agent("alice", harness="codex")
    result = remote.prerequisites(card, [card], root)
    assert result == {"remote_configured": enabled == "true", "managed_payload": "missing",
                      "phone_visibility": "unverified"}
    assert sorted(root.rglob("*")) == before
    assert not (home / "packages").exists()


def test_agent_override_takes_precedence_and_stale_pointer_is_not_repaired(tmp_path):
    root, role = setup_root(tmp_path)
    binary = role / "packages/standalone/releases/1.0/codex"
    binary.parent.mkdir(parents=True)
    binary.write_text("fixture")
    binary.chmod(0o700)
    current = binary.parents[2] / "current"
    current.symlink_to("missing-release")
    card = Agent("alice", harness="codex")
    assert remote.prerequisites(card, [card], root)["managed_payload"] == "missing"
    assert os.readlink(current) == "missing-release"
    override = root / "settings/codex/agent-alice"
    override.mkdir(parents=True)
    (override / "config.toml").write_text("")
    selected = override / "packages/standalone/current/codex"
    selected.parent.mkdir(parents=True)
    selected.write_text("fixture")
    selected.chmod(0o700)
    assert remote.prerequisites(card, [card], root)["managed_payload"] == "present"
    assert os.readlink(current) == "missing-release"


def test_non_linux_identity_is_unsupported_not_inactive(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    identity = tmp_path / "shantytown/codex/alice/app-server-daemon/daemon.pid"
    identity.parent.mkdir(parents=True)
    identity.write_text(json.dumps({"pid": os.getpid()}))
    with pytest.raises(remote.RemoteError, match="unsupported") as error:
        with remote.Control("alice", 1):
            pytest.fail("connected without native process/peer proof")
    assert not isinstance(error.value, remote.Inactive)


def forbidden(*_):
    pytest.fail("unexpected probe")


def test_all_harnesses_distinguish_defaults_from_launch_and_connection(tmp_path, monkeypatch, capsys):
    cards = [Agent(h.name, harness=h.name) for h in remote.harness.all_harnesses()]
    monkeypatch.setattr(remote, "local_host", lambda _: "here")
    monkeypatch.setattr(remote, "_launch_argv", lambda _, card: {
        "claude": ["claude", "--settings", "private", "prompt --remote-control"],
        "agy": ["/bin/agy", "--remote-control", "--settings", "private"],
    }[card.name])
    args = SimpleNamespace(remote_action="list", root=tmp_path, json=True, timeout=1)

    def control(name, timeout):
        assert name == "codex"
        return Connected()

    assert remote.run(args, Registry(cards), control_factory=control) == 0
    output = capsys.readouterr()
    assert "private" not in output.out + output.err
    rows = {r["harness"]: r for r in json.loads(output.out)}
    assert set(rows) == {"codex", "agy", "claude", "opencode"}
    assert rows["codex"]["availability"] == "connected"
    assert rows["codex"]["server_name"] == "same-host"
    assert rows["opencode"]["availability"] == "unsupported"
    for name, default in (("claude", True), ("agy", False)):
        assert rows[name]["remote_configured"] is default
        assert rows[name]["launch_flag"] is not default
        assert rows[name]["connection"] == "unknown"
        assert rows[name]["availability"] == "unavailable"

    args.json = False
    assert remote.run(args, Registry(cards), control_factory=control) == 0
    output = capsys.readouterr()
    assert "configured: off, launch flag: present, connection: unknown" in output.out
    assert "configured: on, launch flag: absent, connection: unknown" in output.out
    assert "private" not in output.out + output.err


@pytest.mark.parametrize("value,expected", [("yes", True), ("off", False), ("private", None)])
def test_launch_observation_failure_preserves_deployment_setting(value, expected, tmp_path, monkeypatch, capsys):
    root, _ = setup_root(tmp_path, value)
    monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "off" if expected else "on")

    def unreadable(*_):
        raise OSError("private provider output")

    monkeypatch.setattr(remote, "_launch_argv", unreadable)
    args = SimpleNamespace(remote_action="list", root=root, json=True, timeout=1)
    cards = [Agent("a", harness="agy"), Agent("b", harness="claude")]
    assert remote.run(args, Registry(cards), control_factory=forbidden) == 0
    output = capsys.readouterr()
    assert "private" not in output.out + output.err
    for row in json.loads(output.out):
        assert row["remote_configured"] is expected
        assert row["launch_flag"] is None
        assert row["connection"] == "unknown"


def test_jobs_foreign_and_unknown_never_probed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(remote, "local_host", lambda _: "here")
    monkeypatch.setattr(remote, "launch_posture", forbidden)
    cards = [Agent("eph-task-test", harness="agy"), Agent("rex-012abc", harness="codex"),
             Agent("a", harness="claude", host="away"), Agent("b", harness="private")]
    args = SimpleNamespace(remote_action="list", root=tmp_path, json=True, timeout=1)
    assert remote.run(args, Registry(cards), control_factory=forbidden) == 0
    output = capsys.readouterr()
    assert "private" not in output.out + output.err
    foreign, unknown = json.loads(output.out)
    assert foreign["host"] == "away" and "remote_configured" not in foreign
    assert unknown["availability"] == "unknown" and unknown["harness"] is None

    args.remote_action = "pair"
    for card in cards[:2]:
        args.agent = card.name
        assert remote.run(args, SimpleNamespace(get=lambda _: card), control_factory=forbidden) == 2
        assert not capsys.readouterr().out


@pytest.mark.parametrize("argv,expected", [
    (["bash", "-c", "agy --remote-control"], None),
    (["agy", "--remote-control"], None),
    (["claude", "--", "--remote-control"], False),
    (["claude", "--remote-control-other"], False),
    (["node", "/bin/claude", "--rc"], True),
    (["claude", "--remote-control", "a"], True),
])
def test_flag_requires_matching_process_and_option(monkeypatch, argv, expected):
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: argv)
    assert remote._launch_flag(None, Agent("a"), "claude") is expected


def test_linux_observation_uses_selected_pane_and_original_arguments(tmp_path, monkeypatch):
    from shantytown import cli

    args = SimpleNamespace(root=tmp_path)
    card = Agent("alice", harness="agy", pane="custom")
    monkeypatch.setattr(sys, "platform", "linux")

    def process(pane):
        assert pane == "custom"
        return "123", "agy --settings private prompt --remote-control"

    monkeypatch.setattr(cli, "_panes", lambda a: SimpleNamespace(_runtime_process=process))
    cmdline = tmp_path / "123/cmdline"
    cmdline.parent.mkdir()

    def proc(root, pid, name):
        assert (root, pid, name) == ("/proc", "123", "cmdline")
        return cmdline

    monkeypatch.setattr(remote, "Path", proc)
    cmdline.write_bytes(b"agy\0--settings\0private\0prompt --remote-control\0")
    assert remote._launch_argv(args, card) == ["agy", "--settings", "private", "prompt --remote-control"]
    cmdline.write_bytes(b"agy\0--remote-control")
    assert remote._launch_argv(args, card) is None
