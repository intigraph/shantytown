"""Local labels and prerequisites must not claim advertised names or phone use."""
import io
import json
import shlex
from pathlib import Path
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
    assert rows["opencode"]["availability"] in ("unsupported", "unavailable")
    assert rows["opencode"]["remote_configured"] is False
    assert rows["opencode"]["connection"] == "unknown"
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
        if row["harness"] == "agy":
            assert row["remote_requested"] is expected
        else:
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


@pytest.mark.parametrize("program,options,expected", [
    ("agy", ["--sandbox", "--settings", "/x", "--model", "--remote-control"], False),
    ("agy", ["--sandbox", "--settings", "/x", "--model", "local", "--remote-control"], True),
    ("agy", ["--effort", "--remote-control"], False),
    ("claude", ["--model", "--rc"], False),
    ("claude", ["--settings", "--remote-control", "--rc"], True),
    ("claude", ["--no-chrome", "--strict-mcp-config", "--mcp-config", "/x",
                "--remote-control", "a", "--model", "local"], True),
    ("claude", ["--model=--rc", "--settings=/x"], False),
    ("claude", ["--unknown", "--rc"], None),
    ("agy", ["--unknown", "--remote-control"], None),
    ("agy", ["--model"], None),
    ("opencode", ["--auto", "--model", "--remote-control"], False),
])
def test_launch_option_values_are_not_switches(monkeypatch, program, options, expected):
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: [program, *options])
    assert remote._launch_flag(None, Agent("a"), program) is expected


@pytest.mark.parametrize("value", ["yes", "off", None])
def test_agy_posture_matches_rendered_launch(value, tmp_path, monkeypatch, capsys):
    from shantytown import runtime

    if value:
        (tmp_path / "shantytown.toml").write_text(f'[env]\nSHANTY_REMOTE_CONTROL = "{value}"\n')
    card = Agent("alice", harness="agy", workspace=str(tmp_path), model="test")
    line = remote.harness.get("agy").launch(card, tmp_path / "settings.json", tmp_path)
    requested = value == "yes"
    effective = True if "--remote-control" in shlex.split(line) else None if requested else False
    monkeypatch.setattr(runtime, "_settings_env", forbidden)
    monkeypatch.setattr(remote.harness, "_crew_launch_identity", forbidden)
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: None)
    args = SimpleNamespace(remote_action="list", root=tmp_path, json=True, timeout=1)
    assert remote.run(args, Registry([card]), control_factory=forbidden) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["remote_requested"] is requested
    assert row["remote_configured"] is effective
    assert row["launch_flag"] is None and row["connection"] == "unknown"
    args.json = False
    assert remote.run(args, Registry([card]), control_factory=forbidden) == 0
    labels = {True: "on", False: "off", None: "unknown"}
    assert f"requested: {labels[requested]}, configured: {labels[effective]}" in capsys.readouterr().out


@pytest.mark.parametrize("children,cmdline,expected", [
    (b"123 ", b"agy\0--settings\0private\0prompt --remote-control\0", False),
    (b"123 ", b"agy\0--remote-control\0private\0", True),
    (b"123 ", b"agy\0--remote-control", None),
    (b"123 124 ", b"", None),
])
def test_linux_observation_uses_only_pane_argv(tmp_path, monkeypatch, capsys, children, cmdline, expected):
    from shantytown import cli, tmux

    args = SimpleNamespace(remote_action="list", root=tmp_path, json=True, timeout=1)
    card = Agent("alice", harness="agy", pane="custom")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(remote, "local_host", lambda _: "here")
    monkeypatch.setattr(cli, "_panes", lambda _: tmux.Tmux())
    monkeypatch.setattr(tmux.Tmux, "_launch_line", forbidden)

    def panes(command, **kwargs):
        assert command[:3] == ["tmux", "list-panes", "-a"]
        return SimpleNamespace(returncode=0, stdout="42 other %1\n100 custom %2\n")

    files = {"/proc/100/cmdline": b"-bash\0", "/proc/100/task/100/children": children,
             "/proc/123/cmdline": cmdline}
    original = Path.open

    def guarded(path, *args, **kwargs):
        if path.is_relative_to("/proc"):
            assert str(path) in files, "unexpected process or environment access"
            return io.BytesIO(files[str(path)])
        return original(path, *args, **kwargs)

    monkeypatch.setattr(tmux.subprocess, "run", panes)
    monkeypatch.setattr(Path, "open", guarded)
    for args.json in (True, False):
        assert remote.run(args, Registry([card]), control_factory=forbidden) == 0
        output = capsys.readouterr()
        assert "private" not in output.out + output.err
        if args.json:
            row, = json.loads(output.out)
            assert row["launch_flag"] is expected


@pytest.mark.parametrize("target,rows,pid,expected", [
    ("custom", "100 custom %2\n101 custom %3\n", None, None),
    ("custom", "101 custom %3\n100 custom %2\n", None, None),
    ("custom", "100 custom extra %2\n", None, None),
    ("custom extra", "100 custom extra %2\n", "100", True),
    ("custom", "100 custom extra %2\n101 custom %3\n", "101", False),
    ("%3", "100 custom %2\n101 custom %3\n", "101", False),
    ("%3", "100 %3 %2\n101 custom %3\n", "101", False),
])
def test_discovery_requires_one_exact_pane(tmp_path, monkeypatch, capsys, target, rows, pid, expected):
    from shantytown import cli, tmux

    args = SimpleNamespace(remote_action="list", root=tmp_path, json=True, timeout=1)
    card = Agent("alice", harness="claude", pane=target)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(remote, "local_host", lambda _: "here")
    monkeypatch.setattr(cli, "_panes", lambda _: tmux.Tmux())
    monkeypatch.setattr(tmux.Tmux, "_launch_line", forbidden)

    def panes(command, **kwargs):
        assert command[:3] == ["tmux", "list-panes", "-a"]
        return SimpleNamespace(returncode=0, stdout=rows)

    reads = []

    def cmdline(root):
        reads.append(root)
        return ["claude", "--remote-control"] if root == "100" else ["claude"]

    monkeypatch.setattr(tmux.subprocess, "run", panes)
    monkeypatch.setattr(remote, "_cmdline", cmdline)
    assert remote.run(args, Registry([card]), control_factory=forbidden) == 0
    row, = json.loads(capsys.readouterr().out)
    assert reads == ([] if pid is None else [pid])
    assert row["launch_flag"] is expected


LOOPBACK = ["/bin/opencode", "--hostname", "127.0.0.1", "--port", "43561",
            "--no-mdns", "--session", "ses_private"]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("argv,observed", [
    (["opencode", "--auto", "--model", "private"], False),
    (LOOPBACK + ["--model=private"], True),
    (None, None),
])
def test_opencode_posture(enabled, argv, observed, tmp_path, monkeypatch, capsys):
    from shantytown import opencode

    root, _ = setup_root(tmp_path, str(enabled).lower())
    monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "off" if enabled else "on")
    monkeypatch.setattr(opencode, "_binding", forbidden, raising=False)
    monkeypatch.setattr(remote, "local_host", lambda _: "here")
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: argv)
    adapter = remote.harness.get("opencode")
    # Exercise the opt-in adapter contract even on builds with only local launch.
    if adapter._remote_control is remote.harness.ClaudeHarness._remote_control:
        monkeypatch.setattr(adapter, "_remote_control", lambda path: enabled if path == root else None)
    args = SimpleNamespace(remote_action="list", root=root, json=True, timeout=1)
    registry = Registry([Agent("alice", harness="opencode")])
    for args.json in (True, False):
        assert remote.run(args, registry, control_factory=forbidden) == 0
        output = capsys.readouterr()
        assert all(token not in output.out + output.err for token in ("private", "43561"))
        if args.json:
            row, = json.loads(output.out)
            assert row["remote_configured"] is enabled
            assert row["launch_flag"] is observed
            assert row["connection"] == "unknown"
            assert row["availability"] == "unavailable"
            detail = row.get("detail", "")
        else:
            assert "connection: unknown" in output.out
            assert f"Remote Control requested: {'on' if enabled else 'off'}" in output.out
            detail = output.out
        assert ("remote launch refused" in detail) is enabled
        if enabled:
            assert "trusted executable" in detail
            assert "credential isolation" in detail


@pytest.mark.parametrize("argv", [
    ["opencode", "--port", "43561"], LOOPBACK[:-1], LOOPBACK + ["--mdns"],
    ["opencode", "--hostname", "0.0.0.0", *LOOPBACK[3:]],
    [*LOOPBACK[:4], "0", *LOOPBACK[5:]], ["other", *LOOPBACK[1:]],
    ["opencode", "--", *LOOPBACK[1:]],
])
def test_opencode_ambiguous_launch_is_unknown(monkeypatch, argv):
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: argv)
    assert remote._launch_flag(None, Agent("alice"), "opencode") is None


def test_local_only_opencode_never_inherits_claude_opt_in(tmp_path, monkeypatch, capsys):
    root, _ = setup_root(tmp_path)
    adapter = remote.harness.get("opencode")
    monkeypatch.setattr(adapter, "_remote_control", remote.harness.ClaudeHarness._remote_control)
    monkeypatch.setattr(remote, "_launch_argv", lambda *_: ["opencode"])
    args = SimpleNamespace(remote_action="list", root=root, json=True, timeout=1)
    registry = Registry([Agent("alice", harness="opencode")])
    assert remote.run(args, registry, control_factory=forbidden) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["availability"] == "unsupported"
    assert row["remote_configured"] is False
    assert row["launch_flag"] is False
    assert row["connection"] == "unknown"
