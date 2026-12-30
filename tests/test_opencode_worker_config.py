"""Follow the worker launch command without running OpenCode or a pane."""

import json
import shlex

import pytest

from shantytown import provision
from shantytown.cli import _default_settings
from shantytown.harness import get
from shantytown.opencode import PLUGIN_NAME, private_write
from shantytown.opencode_bridge import SOURCE
from shantytown.protocols import Agent
from shantytown.runtime import ClaudeRuntime, LiveWiring, SettingsError, live_wiring


@pytest.fixture
def worker(tmp_path, monkeypatch):
    home = tmp_path / "private home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("shantytown.runtime._hook_interpreter", lambda: "python3")
    root = home / "store"
    card = Agent("local", role="worker", harness="opencode")
    program = get(card.harness)
    role = root / "settings" / program.settings_name(card.role)
    override = root / "settings" / program.agent_settings_name(card.name)
    role.parent.mkdir(parents=True)
    private_write(role, program.render(program.settings(card.role, root=root)))
    runtime = ClaudeRuntime(None, _default_settings(root), root=root)
    return root, card, runtime, role, override


def assert_launch(runtime, card, expected):
    command = runtime.compose(card)
    pointers = [arg for arg in shlex.split(command) if arg.startswith("OPENCODE_CONFIG=")]
    assert pointers == [f"OPENCODE_CONFIG={expected}"]
    assert live_wiring("pane", lambda _: command) == LiveWiring({"send"}, str(expected))
    bridge = expected.parent / PLUGIN_NAME
    assert bridge.read_text() == SOURCE
    assert bridge.stat().st_mode & 0o777 == 0o600
    return command


def test_worker_reselects_and_refreshes_bridge_on_resume(worker, monkeypatch):
    root, card, runtime, role, override = worker
    provision.provision(card, root)
    assert_launch(runtime, card, role)
    original = role.read_bytes()

    # A copied role config still names the shared bridge until refreshed.
    monkeypatch.setenv("OPENCODE_CONFIG", str(role))
    override.parent.mkdir()
    config = json.loads(original)
    config["plugin"].insert(0, ["personal-plugin", {"enabled": True}])
    private_write(override, json.dumps(config))
    bridge = override.parent / PLUGIN_NAME
    private_write(bridge, "obsolete")
    assert runtime.settings_path(card) == str(override)
    provision.provision(card, root)
    command = assert_launch(runtime, card, override)
    assert json.loads(override.read_text())["plugin"] == [
        ["personal-plugin", {"enabled": True}],
        [bridge.as_uri(), config["plugin"][1][1]],
    ]
    assert role.read_bytes() == original

    # A saved launch still points to its missing file. Only a new launch
    # can select the role again.
    override.unlink()
    assert live_wiring("pane", lambda _: command) is None
    (role.parent / PLUGIN_NAME).unlink()
    provision.provision(card, root)
    assert_launch(runtime, card, role)
    role.unlink()
    with pytest.raises(SettingsError, match="refusing to launch"):
        runtime.compose(card)


@pytest.mark.parametrize("copies", [0, 2])
def test_resumed_worker_needs_one_unambiguous_bridge(worker, copies):
    root, card, runtime, role, override = worker
    override.parent.mkdir()
    private_write(override, role.read_text())
    provision.provision(card, root)
    command = assert_launch(runtime, card, override)
    config = json.loads(override.read_text())
    config["plugin"] *= copies
    private_write(override, json.dumps(config))
    assert live_wiring("pane", lambda _: command) is None
