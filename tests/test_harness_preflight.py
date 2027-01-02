"""Conversion may prepare a target but must leave a working pane alone on refusal."""
from dataclasses import replace
import json
import tomllib
from pathlib import Path

import pytest

from shantytown import cli, harness, provision
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent
from shantytown.tmux import NullPanes


@pytest.fixture
def conversion(tmp_path, monkeypatch, harness_home):
    root = tmp_path / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reg = FilesRegistry(root / "crew")
    reg.set(Agent(name="scratch", role="worker", pane="original", harness="claude",
                  chrome=True, workspace=str(workspace)))
    monkeypatch.setattr(cli, "_harness_lane_held", lambda *args: False)
    monkeypatch.setattr(cli, "_panes", lambda *_: pytest.fail("unexpected pane access"))

    def switch(target, *args):
        return cli.main(["--root", str(root), "--backend", "files", "agent",
                         "harness", "scratch", target, *args])

    return root, reg, switch


@pytest.mark.parametrize("target", ["claude", "codex", "opencode", "agy"])
def test_prepare_each_target(conversion, target):
    root, reg, switch = conversion
    card = reg.get("scratch")
    if target == "claude":
        card = replace(card, harness="codex")
        reg.set(card)
    assert switch(target) == cli.OK
    updated = reg.get("scratch")
    assert updated.harness == target
    assert updated.chrome == (target == "claude")
    path = root / "settings" / harness.get(target).settings_name("worker")
    assert path.is_file()
    if target == "agy":
        assert json.loads(path.with_name("launch-settings.json").read_text()) == {
            "useG1Credits": False}


@pytest.mark.parametrize("failure", ["binary", "settings", "effort", "transport"])
@pytest.mark.parametrize("now", [(), ("--now",)])
def test_refusal_preserves_card_and_workspace(conversion, harness_home, failure, now, capsys):
    root, reg, switch = conversion
    card = reg.get("scratch")
    directory = Path(card.workspace) / ".agents"
    directory.mkdir()
    controls = [directory / "hooks.json", directory / "mcp_config.json"]
    for path in controls:
        path.write_text('{"personal": {}}')
    if failure == "binary":
        (harness_home / "agy").unlink()
    elif failure == "settings":
        path = root / "settings" / harness.get("agy").agent_settings_name(card.name)
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    elif failure == "effort":
        card = replace(card, harness_options={"agy": {"effort": "unknown"}})
        reg.set(card)
    else:
        template = provision.provision_dir(root) / provision.MCP_TEMPLATE
        template.parent.mkdir(parents=True)
        template.write_text(json.dumps({"mcpServers": {
            "sample": {"url": "https://example.invalid", "headersHelper": "helper"}}}))
    original = (root / "crew/scratch.json").read_bytes()
    assert switch("agy", *now) == cli.REFUSED
    expected = {"binary": "executable unavailable", "settings": "missing lifecycle hooks",
                "effort": "invalid agy effort", "transport": "dynamic MCP header helper"}
    assert expected[failure] in capsys.readouterr().err
    assert (root / "crew/scratch.json").read_bytes() == original
    assert not list((root / "crew").glob("*.bak*"))
    assert all(path.read_text() == '{"personal": {}}' for path in controls)


@pytest.mark.parametrize("current", ["claude", "codex"])
@pytest.mark.parametrize("auth", ["linked", "independent", "provider", "trust_failure"])
def test_admin_restart_and_partial_recovery(conversion, monkeypatch, current, harness_home, auth):
    root, reg, switch = conversion
    reg.set(replace(reg.get("scratch"), role="administrator", harness=current))
    monkeypatch.setattr(cli, "_refresh_clone", lambda *_: pytest.fail("live checkout"))
    panes = NullPanes(live={"original"})
    monkeypatch.setattr(cli, "_panes", lambda *_: panes)
    monkeypatch.setattr(cli, "_window_launch_gate", lambda *_: None)
    from shantytown import codex_daemon
    from unittest.mock import Mock
    monkeypatch.setattr(codex_daemon, "repair", Mock(return_value=Mock(blocked=False)))

    workspace = Path(reg.get("scratch").workspace)
    config = root / "settings/codex/administrator/config.toml"
    login = config.with_name("auth.json")
    source = harness_home.parent / ".codex/auth.json"
    source.parent.mkdir()
    if auth == "provider":
        cli._emit_role_settings(root, {"administrator"}, harness_name="codex")
        config.write_text('model_provider = "sample"\n' + config.read_text()
                          + '\n[model_providers.sample]\nenv_key = "SAMPLE_KEY"\n')
        monkeypatch.setenv("SAMPLE_KEY", "fixture")
    else:
        source.write_text('{"tokens":{"access_token":"fixture"}}')
    if auth == "independent":
        cli._emit_role_settings(root, {"administrator"}, harness_name="codex")
        config.write_text(config.read_text() + '\n[projects."/existing"]\ntrust_level = "trusted"\n')
        config.chmod(0o600)
        login.write_text('{"OPENAI_API_KEY":"independent"}')
    if auth == "trust_failure":
        from shantytown import codex
        monkeypatch.setattr(codex, "trust_projects", lambda text, workspaces: text)
    mcp = workspace / ".mcp.json"
    consent = workspace / ".claude" / provision.CONSENT_TEMPLATE
    mcp.write_text('{"mcpServers": {}}')

    def refuse(card, *args, **kwargs):
        assert reg.get(card.name).harness == current
        assert reg.get(card.name).chrome
        mcp.write_text('{"mcpServers": {"partial": {}}}')
        consent.parent.mkdir(exist_ok=True)
        consent.write_text("{}")
        raise cli.ProvisionError("fixture refusal")

    monkeypatch.setattr(cli, "provision_ws", refuse)
    assert switch("codex", "--now") == cli.REFUSED
    assert reg.get("scratch").chrome
    assert panes.exists("original")
    assert mcp.read_text() == '{"mcpServers": {}}'
    assert not consent.exists()
    assert str(workspace) not in tomllib.loads(config.read_text()).get("projects", {})
    assert not list((root / "crew").glob("*.bak*"))

    monkeypatch.setattr(cli, "provision_ws", lambda *args, **kw: [])
    replaced = []

    def replace_pane(session, cwd):
        updated = reg.get("scratch")
        assert updated.harness == "codex" and not updated.chrome
        assert updated.harness_options["claude"]["chrome"]
        projects = tomllib.loads(config.read_text())["projects"]
        assert projects[str(workspace)]["trust_level"] == "trusted"
        if auth == "independent":
            assert config.stat().st_mode & 0o777 == 0o600
            assert projects["/existing"]["trust_level"] == "trusted"
            assert not login.is_symlink()
            assert json.loads(login.read_text())["OPENAI_API_KEY"] == "independent"
        elif auth == "provider":
            assert not login.is_symlink()
        else:
            assert login.resolve() == source
        replaced.append(session)
        raise RuntimeError("stop before launching a process")

    monkeypatch.setattr(panes, "respawn", replace_pane)
    assert switch("codex", "--now") == cli.REFUSED
    if auth == "trust_failure":
        assert not replaced and reg.get("scratch").chrome and panes.exists("original")
    else:
        assert replaced == ["original"]


def test_invalid_native_mcp_preserves_hooks(conversion):
    root, reg, switch = conversion
    directory = Path(reg.get("scratch").workspace) / ".agents"
    directory.mkdir()
    hooks = directory / "hooks.json"
    hooks.write_text('{"personal": {}}')
    mcp = directory / "mcp_config.json"
    mcp.write_text('{"mcpServers": []}')
    assert switch("agy", "--now") == cli.REFUSED
    assert reg.get("scratch").harness == "claude"
    assert hooks.read_text() == '{"personal": {}}'
    assert mcp.read_text() == '{"mcpServers": []}'


def test_native_controls_restored_after_late_failure(conversion):
    from contextlib import ExitStack
    root, reg, switch = conversion
    card = replace(reg.get("scratch"), harness="agy")
    directory = Path(card.workspace) / ".agents"
    directory.mkdir()
    hooks = directory / "hooks.json"
    mcp = directory / "mcp_config.json"
    hooks.write_bytes(b'{"personal": {}}\n')
    mcp.write_bytes(b'{"mcpServers": {}}\n')
    with ExitStack() as rollback:
        provision.preserve_switch_controls(card, rollback)
        hooks.write_text("{}")
        mcp.unlink()
    assert hooks.read_bytes() == b'{"personal": {}}\n'
    assert mcp.read_bytes() == b'{"mcpServers": {}}\n'


@pytest.mark.parametrize("contents", [None, "invalid", "{}", '{"tokens":{"access_token":" "}}'])
def test_restart_needs_selected_login(conversion, contents, capsys):
    root, reg, switch = conversion
    before = reg.get("scratch")
    if contents is not None:
        login = root / "settings/codex/worker/auth.json"
        login.parent.mkdir(parents=True)
        login.write_text(contents)
    assert switch("codex", "--now") == cli.REFUSED
    assert "authentication" in capsys.readouterr().err
    assert reg.get("scratch") == before
    assert not list((root / "crew").glob("*.bak*"))


@pytest.mark.parametrize("event", ["SessionStart", "Stop", "receiver"])
def test_restart_requires_role_routing(conversion, event, capsys):
    root, reg, switch = conversion
    before = replace(reg.get("scratch"), harness="codex")
    reg.set(before)
    path = cli._emit_role_settings(root, {"worker"})[0]
    if event == "receiver":
        reg.set(Agent(name="report", role="worker", reports_to="scratch"))
    else:
        settings = json.loads(path.read_text())
        settings["hooks"][event] = [{"hooks": [{"type": "command", "command": "true"}]}]
        path.write_text(json.dumps(settings))
    path.rename(root / "settings" / harness.get("claude").agent_settings_name("scratch"))
    assert switch("claude", "--now") == cli.REFUSED
    assert "lifecycle hooks" in capsys.readouterr().err
    assert reg.get("scratch") == before


def test_missing_provider_key_never_links_an_unrelated_login(conversion, harness_home, monkeypatch):
    root, reg, switch = conversion
    source = harness_home.parent / ".codex/auth.json"
    source.parent.mkdir()
    source.write_text('{"OPENAI_API_KEY":"fixture"}')
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    config.write_text('model_provider = "sample"\n' + config.read_text()
                      + '\n[model_providers.sample]\nenv_key = "SAMPLE_KEY"\n')
    monkeypatch.delenv("SAMPLE_KEY", raising=False)
    assert switch("codex", "--now") == cli.REFUSED
    assert reg.get("scratch").harness == "claude"
    assert not config.with_name("auth.json").is_symlink()


def test_explicit_workspace_distrust_survives_conversion(conversion):
    from shantytown import codex

    root, reg, _ = conversion
    workspace = reg.get("scratch").workspace
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    before = config.read_text() + f'\n[projects."{workspace}"]\ntrust_level = "untrusted"\n'
    config.write_text(before)
    with pytest.raises(ValueError, match="trust policy"):
        codex.trust_switch_workspace(config, workspace)
    assert config.read_text() == before


@pytest.mark.parametrize("local", [False, True])
def test_unknown_provider_refuses_unrelated_login(conversion, harness_home, local):
    root, reg, switch = conversion
    before = reg.get("scratch")
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    config.write_text('model_provider = "sampel"\n' + config.read_text()
                      + '\n[model_providers.sample]\nenv_key = "SAMPLE_KEY"\n')
    login = config.with_name("auth.json")
    source = login if local else harness_home.parent / ".codex/auth.json"
    source.parent.mkdir(exist_ok=True)
    source.write_text('{"OPENAI_API_KEY":"fixture"}')
    assert switch("codex", "--now") == cli.REFUSED
    assert reg.get("scratch") == before
    assert not login.is_symlink()
    assert login.exists() == local


@pytest.fixture
def live_admin(conversion, monkeypatch):
    from unittest.mock import Mock
    from shantytown import codex_daemon

    root, reg, switch = conversion
    reg.set(replace(reg.get("scratch"), role="administrator"))
    panes = NullPanes(live={"original"})
    monkeypatch.setattr(panes, "respawn", lambda *a, **kw: pytest.fail("pane replaced"))
    monkeypatch.setattr(cli, "_panes", lambda *_: panes)
    monkeypatch.setattr(cli, "_window_launch_gate", lambda *_: None)
    monkeypatch.setattr(cli, "_refresh_clone", lambda *_: pytest.fail("live checkout"))
    monkeypatch.setattr(codex_daemon, "repair", Mock(return_value=Mock(blocked=False)))
    monkeypatch.setattr(cli, "provision_ws", lambda *a, **kw: [])
    return root, reg, switch, panes


def assert_home_lock(config, *, held):
    import fcntl
    import os

    fd = os.open(config.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        if held:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.parametrize("failure", ["backup", "save", "concurrent", "prior", "distrust"])
def test_failed_commit_preserves_workspace_policy(live_admin, monkeypatch, failure, capsys):
    import shutil
    from shantytown import codex

    root, reg, switch, panes = live_admin
    before = reg.get("scratch")
    config = cli._emit_role_settings(root, {"administrator"}, harness_name="codex")[0]
    config.with_name("auth.json").write_text('{"OPENAI_API_KEY":"fixture"}')
    initial = codex.trust_projects(config.read_text(), ["/existing"])
    if failure == "prior":
        initial = codex.trust_projects(initial, [before.workspace])
    config.write_text(initial)
    undo = codex._undo_switch_trust

    def check_undo(*args):
        # Probe before undo takes its own lock to catch a gap after save.
        assert_home_lock(config, held=True)
        undo(*args)

    monkeypatch.setattr(codex, "_undo_switch_trust", check_undo)

    def fail(*args):
        if failure in ("concurrent", "distrust"):
            data = tomllib.loads(config.read_text())
            project = data["projects"][before.workspace]
            project["extra"] = "keep"
            if failure == "distrust":
                project["trust_level"] = "untrusted"
            config.write_text(codex.dumps(data))
        raise OSError("fixture commit failed")

    if failure == "backup":
        monkeypatch.setattr(shutil, "copy2", fail)
    else:
        monkeypatch.setattr(FilesRegistry, "set", fail)
    assert switch("codex", "--now") == cli.REFUSED
    assert "fixture commit failed" in capsys.readouterr().err
    assert_home_lock(config, held=False)
    expected = tomllib.loads(initial)
    if failure in ("concurrent", "distrust"):
        expected["projects"][before.workspace] = {"extra": "keep"}
        if failure == "distrust":
            expected["projects"][before.workspace]["trust_level"] = "untrusted"
    assert tomllib.loads(config.read_text()) == expected
    assert reg.get("scratch") == before and panes.exists("original")


@pytest.mark.parametrize("override", [True, False])
def test_late_missing_stop_preserves_session(live_admin, monkeypatch, override, capsys):
    root, reg, switch, panes = live_admin
    before = replace(reg.get("scratch"), harness="codex")
    reg.set(before)
    role = cli._emit_role_settings(root, {"administrator"})[0]
    agent = root / "settings" / harness.get("claude").agent_settings_name("scratch")

    def change_settings(*args, **kwargs):
        settings = json.loads(role.read_text())
        del settings["hooks"]["Stop"]
        (agent if override else role).write_text(json.dumps(settings))
        return []

    monkeypatch.setattr(cli, "provision_ws", change_settings)
    assert switch("claude", "--now") == cli.REFUSED
    assert "lifecycle hooks" in capsys.readouterr().err
    assert reg.get("scratch") == before and panes.exists("original")


def test_valid_late_override_reaches_respawn(live_admin, monkeypatch):
    root, reg, switch, panes = live_admin
    reg.set(replace(reg.get("scratch"), harness="codex"))
    role = cli._emit_role_settings(root, {"administrator"})[0]
    agent = root / "settings" / harness.get("claude").agent_settings_name("scratch")

    def add_override(*args, **kwargs):
        agent.write_bytes(role.read_bytes())
        return []

    replaced = []

    def stop_at_respawn(session, cwd):
        replaced.append(session)
        raise RuntimeError("stop before launching a process")

    monkeypatch.setattr(cli, "provision_ws", add_override)
    monkeypatch.setattr(panes, "respawn", stop_at_respawn)
    assert switch("claude", "--now") == cli.REFUSED
    assert replaced == ["original"]
    assert reg.get("scratch").harness == "claude"


@pytest.mark.parametrize("name", ["openai", "ollama", "lmstudio"])
def test_builtin_provider_needs_no_custom_table(conversion, name):
    from shantytown import codex_auth

    root, _, _ = conversion
    config = root / "config.toml"
    config.write_text(f'model_provider = "{name}"\n')
    assert codex_auth.provider_key(config) is None


def named_login(root, reference="secret:TEST_ACCOUNT"):
    from shantytown import account_auth, config

    (root / "shantytown.toml").write_text(f"""
[accounts.sample]
harness = "codex"
model = "model-codex"
credential_ref = "{reference}"
default = true
[accounts.sample.governor]
source = "stub"
stub_pct = 20
max_agents = 2
[[accounts.sample.governor.tier]]
at = 95
action = "drain"
""")
    account = config.load(root).accounts["sample"]
    profile = account_auth.profile(root, account)
    profile.mkdir(parents=True)
    login = profile / "auth.json"
    return login


@pytest.mark.parametrize("now", [(), ("--now",)])
@pytest.mark.parametrize("failure", ["profile-link", "stripped", "missing-role-key"])
def test_auth_refusal_precedes_projection(live_admin, profile_state, monkeypatch, now, failure, capsys):
    root, reg, switch, panes = live_admin
    role = cli._emit_role_settings(root, {"administrator"}, harness_name="codex")[0]
    login = (role.with_name("auth.json") if failure == "missing-role-key"
             else named_login(root))
    source = root / "other.json"
    source.write_text('{"OPENAI_API_KEY":"fixture"}')
    if failure == "profile-link":
        login.symlink_to(source)
    else:
        login.write_bytes(source.read_bytes())
        role.write_text('model_provider = "sample"\n' + role.read_text()
                        + '\n[model_providers.sample]\nenv_key = "OPENAI_API_KEY"\n')
        if failure == "stripped":
            monkeypatch.setenv("OPENAI_API_KEY", "ambient")
        else:
            monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    card = root / "crew/scratch.json"
    before = card.read_bytes(), role.read_bytes(), source.read_bytes()
    monkeypatch.setattr(cli, "_panes", lambda *_: pytest.fail("unexpected pane access"))
    assert switch("codex", *now) == cli.REFUSED
    assert ("unexpected symlink" if failure == "profile-link" else "authentication") in capsys.readouterr().err
    assert before == (card.read_bytes(), role.read_bytes(), source.read_bytes())
    assert not list(card.parent.glob("scratch.json.bak-harness-*"))
    assert login.is_symlink() == (failure == "profile-link")
    assert login.read_bytes() == source.read_bytes()
    assert not (root / "settings/accounts").exists()
    assert not panes.sent


@pytest.mark.parametrize("receiver,named", [
    ("admin", False), ("lead-only", False), ("both", False),
    ("admin", True), ("lead-only", True), ("both", True), ("account-denied", True),
    ("deferred", True), ("file", True), ("provider", True), ("provider", False), ("deferred-denied", False), ("deferred-denied", True),
])
def test_switch_delivers_projected_home(live_admin, profile_state, monkeypatch, receiver, named, capsys):
    root, reg, switch, panes = live_admin
    if receiver in ("lead-only", "both"):
        reg.set(replace(reg.get("scratch"), role="worker"))
        reg.set(Agent(name="report", role="worker", reports_to="scratch"))
    role = "lead" if receiver in ("lead-only", "both") else "administrator"
    selected = cli._emit_role_settings(root, {role}, harness_name="codex")[0]
    if receiver == "provider":
        key = "SAMPLE_KEY" if named else "OPENAI_API_KEY"
        monkeypatch.setenv(key, "fixture")
        selected.write_text('model_provider = "sample"\n' + selected.read_text()
                            + f'\n[model_providers.sample]\nenv_key = "{key}"\n')
    if named:
        if receiver == "file":
            source = root / "reference.json"
            source.write_text('{"OPENAI_API_KEY":"fixture"}')
            login = named_login(root, f"file:{source}")
            login.symlink_to(source)
        else:
            login = named_login(root)
        role_config = selected
        original = role_config.read_bytes()
        selected = root / "settings/accounts/sample/scratch/config.toml"
    else:
        login = selected.with_name("auth.json")
    if receiver != "file":
        login.write_text('{"OPENAI_API_KEY":"fixture"}')
    if receiver in ("account-denied", "deferred-denied"):
        before = reg.get("scratch")
        card = root / "crew/scratch.json"
        card_bytes = card.read_bytes()
        selected.parent.mkdir(parents=True, exist_ok=True)
        with selected.open("a") as stream:
            stream.write(f'\n[projects."{before.workspace}"]\ntrust_level = "untrusted"\n')
        if receiver == "deferred-denied":
            monkeypatch.setattr(cli, "_panes", lambda *_: pytest.fail("unexpected pane access"))
            assert switch("codex") == cli.REFUSED
        else:
            assert switch("codex", "--now") == cli.REFUSED
        assert "trust policy" in capsys.readouterr().err
        assert card.read_bytes() == card_bytes
        assert not list(card.parent.glob("scratch.json.bak-harness-*"))
        assert reg.get("scratch") == before
        project = tomllib.loads(selected.read_text())["projects"][before.workspace]
        assert project["trust_level"] == "untrusted"
        return
    if receiver == "both":
        worker = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
        worker_before = worker.read_bytes()
    kit = provision.provision_dir(root)
    kit.mkdir(parents=True, exist_ok=True)
    (kit / provision.MCP_TEMPLATE).write_text(
        '{"mcpServers":{"sample":{"command":"fixture-tool","args":["test"]}}}')
    monkeypatch.setattr(cli, "provision_ws", provision.provision)
    monkeypatch.setattr(panes, "respawn", lambda *args, **kw: None)
    monkeypatch.setattr(cli, "_observe_live", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_verify_live_hooks", lambda *args: cli.OK)
    monkeypatch.setattr(cli, "_deliver_job_startup", lambda *args: True)
    override = root / "settings" / harness.get("codex").agent_settings_name("scratch")
    save = FilesRegistry.set

    import fcntl
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from copy import copy

    owner = threading.get_ident()
    prepare = cli._prepare_harness_switch
    flock = fcntl.flock
    attempts = []
    prepared = []

    def remember(a, card, agents):
        prepared.append(threading.get_ident())
        if prepared != [owner]:
            pytest.fail("second switch reached projection during save")
        attempts.append(copy(a))
        return prepare(a, card, agents)

    def nonblocking_competitor(fd, operation):
        if threading.get_ident() != owner and operation == fcntl.LOCK_EX:
            operation |= fcntl.LOCK_NB
        return flock(fd, operation)

    monkeypatch.setattr(cli, "_prepare_harness_switch", remember)
    monkeypatch.setattr(fcntl, "flock", nonblocking_competitor)

    emitted = []

    def emit_without_hooks():
        from shantytown import codex
        existing = selected.read_text()
        data = tomllib.loads(existing)
        del data["hooks"]["Stop"]
        try:
            codex.publish_rendered(selected, existing, codex.dumps(data))
        except BlockingIOError:
            return
        emitted.append(True)

    def change_during_save(registry, card):
        projected = selected.read_bytes()
        # Fail immediately at the real lock rather than waiting for this
        # save to finish. A late lock would already have allowed projection.
        with ThreadPoolExecutor(max_workers=1) as pool:
            attempt = pool.submit(cli._cmd_harness, attempts[0])
            with pytest.raises(BlockingIOError):
                attempt.result(timeout=5)
        assert selected.read_bytes() == projected
        assert prepared == [owner]
        if not named:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(emit_without_hooks).result(timeout=5)
        save(registry, card)
        override.parent.mkdir(exist_ok=True)
        override.write_text("")

    send = panes.send

    def inspect_at_send(pane, text, **kwargs):
        assert f"CODEX_HOME={selected.parent}" in text
        if named:
            assert "SHANTY_ACCOUNT=sample" in text
        assert provision.codex_servers_in(selected) == ["sample"]
        cli._check_switch_hooks(harness.get("codex"), selected, role, root)
        assert_home_lock(selected, held=True)
        with (root / "lifecycle-locks/scratch.lock").open("a") as other:
            with pytest.raises(BlockingIOError):
                flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return send(pane, text, **kwargs)

    monkeypatch.setattr(panes, "send", inspect_at_send)
    if receiver == "deferred":
        assert switch("codex") == cli.OK
        assert reg.get("scratch").workspace not in tomllib.loads(selected.read_text()).get("projects", {})
        assert not provision.codex_servers_in(role_config)
        panes._live.clear()
        monkeypatch.setattr(cli, "_refresh_clone", lambda *_: None)
        args = attempts[0]
        assert cli._launch(args, reg.get("scratch"), panes, cli._runtime(args, panes)) == cli.OK
    else:
        monkeypatch.setattr(FilesRegistry, "set", change_during_save)
        assert switch("codex", "--now") == cli.OK
        assert not emitted
    assert_home_lock(selected, held=False)
    assert len(panes.sent) == 1
    pane, command = panes.sent[0]
    assert pane == "original"
    assert f"CODEX_HOME={selected.parent}" in command
    assert str(override.parent) not in command
    assert provision.codex_servers_in(selected) == ["sample"]
    if receiver != "deferred":
        assert tomllib.loads(selected.read_text())["projects"][reg.get("scratch").workspace][
            "trust_level"] == "trusted"
    if named:
        assert "SHANTY_ACCOUNT=sample" in command
        assert role_config.read_bytes() == original
        assert not role_config.with_name("auth.json").exists()
    if receiver == "both":
        assert worker.read_bytes() == worker_before


@pytest.fixture
def delivered(live_admin, monkeypatch):
    """Reach the send without a pane process and report what provisioning saw."""
    from shantytown import job_tools

    root, reg, switch, panes = live_admin
    events = []
    monkeypatch.setattr(cli, "provision_ws",
                        lambda *a, settings_path=None, **kw: events.append(settings_path) or [])
    prepare = job_tools.prepare_settings
    monkeypatch.setattr(job_tools, "prepare_settings",
                        lambda *a, **kw: events.append("compose") or prepare(*a, **kw))
    monkeypatch.setattr(panes, "respawn", lambda *args, **kw: None)
    monkeypatch.setattr(cli, "_refresh_clone", lambda *_: None)
    monkeypatch.setattr(cli, "_observe_live", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_verify_live_hooks", lambda *args: cli.OK)
    monkeypatch.setattr(cli, "_deliver_job_startup", lambda *args: True)
    stamps = []
    monkeypatch.setattr(cli, "_launched_now", lambda a, name, path: stamps.append(path))
    return events, stamps


@pytest.mark.parametrize("target", ["opencode", "agy"])
def test_ordinary_launch_composes_after_provisioning(live_admin, delivered, monkeypatch, target):
    """A job config copies the kit that provisioning wrote, so a command kept
    from before provisioning starts the agent without its tools."""
    import argparse
    root, reg, _, panes = live_admin
    reg.set(replace(reg.get("scratch"), role="worker", harness=target, chrome=False))
    cli._emit_role_settings(root, {"worker"}, harness_name=target)
    panes._live.clear()
    args = argparse.Namespace(root=root, registry="files", agent="scratch")
    assert cli._launch(args, reg.get("scratch"), panes, cli._runtime(args, panes)) == cli.OK
    events, _ = delivered
    provisioned = next(i for i, event in enumerate(events) if event != "compose")
    assert "compose" in events[provisioned + 1:]
    assert len(panes.sent) == 1


def test_switch_to_claude_pins_the_provisioned_copy(live_admin, delivered, monkeypatch):
    """Claude reads a derived copy of the role file. Checks, provisioning, the
    command and the stamp must name that copy, even if an override appears late."""
    import shlex
    root, reg, switch, panes = live_admin
    reg.set(replace(reg.get("scratch"), harness="codex"))
    role = cli._emit_role_settings(root, {"administrator"})[0]
    data = json.loads(role.read_text())
    del data["autoMemoryEnabled"]  # A role file from before the memory switch.
    role.write_text(json.dumps(data))
    save = FilesRegistry.set

    def override_during_save(registry, card):
        save(registry, card)
        (root / "settings" / harness.get("claude").agent_settings_name("scratch")).write_text("{}")

    monkeypatch.setattr(FilesRegistry, "set", override_during_save)
    assert switch("claude", "--now") == cli.OK
    events, stamps = delivered
    selected = next(event for event in events if event != "compose")
    assert Path(selected) != role and Path(selected).is_file()
    assert json.loads(Path(selected).read_text())["autoMemoryEnabled"] is False
    assert stamps == [selected]
    words = shlex.split(panes.sent[0][1])
    assert words[words.index("--settings") + 1] == selected


@pytest.mark.parametrize("undo", [False, True])
def test_trust_conflict_during_write(conversion, monkeypatch, undo):
    from contextlib import ExitStack
    from shantytown import codex, files

    root, reg, _ = conversion
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    workspace = reg.get("scratch").workspace
    rollback = ExitStack()
    if undo:
        codex.trust_switch_workspace(config, workspace, rollback=rollback)
    write = files.write_text_atomic
    edited = f'[projects."{workspace}"]\ntrust_level = "untrusted"\nextra = "keep"\n'

    def intervene(path, *args, **kwargs):
        config.write_text(edited)
        write(path, *args, **kwargs)

    monkeypatch.setattr(files, "write_text_atomic", intervene)
    with pytest.raises(OSError, match="changed"):
        if undo:
            rollback.close()
        else:
            codex.trust_switch_workspace(config, workspace)
    assert config.read_text() == edited


def test_shared_config_writers_hold_same_lock(conversion, monkeypatch):
    import fcntl
    import os
    from contextlib import ExitStack
    from shantytown import codex, ephemeral

    root, reg, _ = conversion
    card = replace(reg.get("scratch"), harness="codex")
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    replace_file = os.replace
    writes = []

    def check_lock(source, target):
        if Path(target) == config:
            fd = os.open(config.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                writes.append(target)
            finally:
                os.close(fd)
        replace_file(source, target)

    monkeypatch.setattr(os, "replace", check_lock)
    with ExitStack() as rollback:
        codex.trust_switch_workspace(config, card.workspace, rollback=rollback)
        job = {"workspace": str(root / "job")}
        job["codex_trust_config"] = ephemeral.trust_codex_workspace(job, config)
        provision._project_codex_mcp(card, root, '{"mcpServers":{"sample":{"command":"tool"}}}')
        cli._emit_role_settings(root, {"worker"}, harness_name="codex")
    data = tomllib.loads(config.read_text())
    assert card.workspace not in data["projects"]
    assert data["projects"][job["workspace"]]["trust_level"] == "trusted"
    assert "sample" in data["mcp_servers"]
    assert ephemeral.untrust_codex_workspace(job) == "removed"
    assert len(writes) == 6


@pytest.mark.parametrize("writer", [
    "role", "capture", "drift", "provision", "hooks", "kit", "job-trust", "job-untrust",
    "switch-trust", "account"])
def test_each_config_writer_waits_for_a_held_home(conversion, profile_state, monkeypatch, writer):
    """A launch holds the home until its command is sent. Every writer that st
    itself runs must wait for it, each one alone, or the launch loses its hooks."""
    import fcntl
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from shantytown import account_auth, codex, ephemeral, settings_drift

    root, reg, _ = conversion
    card = replace(reg.get("scratch"), harness="codex")
    config = cli._emit_role_settings(root, {"worker"}, harness_name="codex")[0]
    # Stale in every way that one of the writers repairs.
    data = tomllib.loads(config.read_text())
    del data["hooks"]["SessionStart"]
    config.write_text(codex.dumps(data))
    job = {"workspace": str(root / "job"), "codex_trust_config": str(config)}
    if writer == "job-untrust":
        config.write_text(codex.trust_projects(config.read_text(), [job["workspace"]]))
    if writer == "capture":
        agent = config.parent.parent / "agent-scratch" / config.name
        agent.parent.mkdir()
        agent.write_bytes(config.read_bytes())
        config = agent
        (root / "settings/.operator-capture-scratch").write_text("managed\n")
    if writer == "account":
        source = config
        named_login(root)
        card = replace(card, account="sample")
        config = root / "settings/accounts/sample/scratch" / source.name
        config.parent.mkdir(parents=True)
        config.write_text("")
    write = {
        "role": lambda: cli._emit_role_settings(root, {"worker"}, harness_name="codex"),
        "capture": lambda: cli._default_settings(root)(card),
        "drift": lambda: settings_drift.reemit_drifted(
            root, lambda h, role: cli._render_role_settings(root, role, harness_name=h),
            cli.write_text_atomic),
        "provision": lambda: harness.get("codex").provision(
            str(config), root=root, workspaces=[card.workspace]),
        "hooks": lambda: codex.update_config(config, lambda text: codex.with_workspace_hooks(
            text, card.role, root, agent=card.name)),
        "kit": lambda: provision._project_codex_mcp(
            card, root, '{"mcpServers":{"sample":{"command":"tool"}}}'),
        "job-trust": lambda: ephemeral.trust_codex_workspace(job, config),
        "job-untrust": lambda: ephemeral.untrust_codex_workspace(job),
        "switch-trust": lambda: codex.trust_switch_workspace(config, card.workspace),
        "account": lambda: account_auth.settings_path(card, str(source), root, prepare=True),
    }[writer]
    owner = threading.get_ident()
    flock = fcntl.flock
    blocked = []

    def refuse_to_wait(fd, operation):
        if threading.get_ident() == owner:
            return flock(fd, operation)
        try:
            return flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            blocked.append(writer)
            raise

    monkeypatch.setattr(fcntl, "flock", refuse_to_wait)
    before = config.read_bytes()
    with codex.config_lock(config), ThreadPoolExecutor(max_workers=1) as pool:
        # Some callers turn an OSError into a note, so look at the lock itself.
        pool.submit(write).exception(timeout=30)
        assert blocked == [writer]
        assert config.read_bytes() == before
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(write).result(timeout=30)
    assert blocked == [writer] and config.read_bytes() != before


def test_distrust_survives_shared_trust_writers(conversion):
    from shantytown import codex

    _, reg, _ = conversion
    workspace = reg.get("scratch").workspace
    denied = f'[projects."{workspace}"]\ntrust_level = "untrusted"\n'
    assert codex.trust_projects(denied, [workspace]) == denied
    assert codex.untrust_projects(denied, [workspace]) == denied


@pytest.mark.parametrize("writer", ["update", "publish"])
@pytest.mark.parametrize("race", ["render", "publish"])
def test_missing_config_never_replaces_new_distrust(tmp_path, monkeypatch, writer, race):
    import os
    from shantytown import codex

    config = tmp_path / "config.toml"
    distrust = b'[projects."/example"]\ntrust_level = "untrusted"\n'

    def render(text):
        if race == "render":
            config.write_bytes(distrust)
        return text + "# generated\n"

    if race == "publish":
        for method in ("replace", "link"):
            original = getattr(os, method)

            def compete(src, dest, *args, original=original, **kwargs):
                if Path(dest) == config:
                    config.write_bytes(distrust)
                return original(src, dest, *args, **kwargs)

            monkeypatch.setattr(os, method, compete)
    with pytest.raises(OSError):
        if writer == "update":
            codex.update_config(config, render, create=True)
        else:
            codex.publish_rendered(config, None, render(""))
    assert config.read_bytes() == distrust
    assert list(tmp_path.iterdir()) == [config]


@pytest.mark.parametrize("now", [(), ("--now",)])
def test_account_preparation_requires_card_lock(live_admin, monkeypatch, now):
    import fcntl

    root, reg, switch, panes = live_admin
    before = reg.get("scratch")
    seen = []

    def prepare(a, card, agents):
        path = root / "lifecycle-locks" / "scratch.lock"
        path.parent.mkdir(exist_ok=True)
        with path.open("a") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seen.append(card.name)
        raise ValueError("preparation refused")

    monkeypatch.setattr(cli, "_prepare_harness_switch", prepare)
    assert switch("codex", *now) == cli.REFUSED
    assert seen == ["scratch"]
    assert reg.get("scratch") == before
    assert not panes.sent


def test_render_keeps_absence_distinct_from_empty_and_inherited(conversion):
    from shantytown import codex

    root, _, _ = conversion
    cli._emit_role_settings(root, {"worker"}, harness_name="codex")
    dest, original, rendered, _ = cli._render_role_settings(
        root, "worker", "codex", agent="scratch")
    assert original is None and rendered
    assert not dest.parent.exists()  # Previews render too and must not write.
    dest.parent.mkdir()
    dest.write_text("")
    with pytest.raises(FileExistsError):
        codex.publish_rendered(dest, original, rendered)
    assert dest.read_bytes() == b""
    dest, original, rendered, _ = cli._render_role_settings(
        root, "worker", "codex", agent="scratch")
    assert original == ""
    dest.unlink()
    with pytest.raises(FileNotFoundError):
        codex.publish_rendered(dest, original, rendered)
    assert not dest.exists()


@pytest.mark.parametrize("now", [(), ("--now",)])
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("delivery", ["none", "jobs", "crew"])
def test_isolated_provider_delivery(live_admin, profile_state, monkeypatch, now, named, delivery, capsys):
    import os
    import shlex
    import subprocess
    from shantytown import account_auth, actor_identity, credentials

    root, reg, switch, panes = live_admin
    role = cli._emit_role_settings(root, {"administrator"}, harness_name="codex")[0]
    role.write_text('model_provider = "sample"\n' + role.read_text()
                    + '\n[model_providers.sample]\nenv_key = "SAMPLE_KEY"\n')
    login = named_login(root) if named else role.with_name("auth.json")
    login.write_text('{}')
    row = dict(uid=os.geteuid(), home=str(root), principal="scratch")
    monkeypatch.setattr(actor_identity, "_policy",
                        lambda *a, **kw: row if kw.get("for_principal") == "scratch" else None)
    monkeypatch.setenv("SAMPLE_KEY", "ambient")
    monkeypatch.setenv("TEST_SOURCE", "synthetic")
    if delivery != "none":
        with (root / "shantytown.toml").open("a") as stream:
            stream.write(f'\n[[credentials]]\nname="SAMPLE_KEY"\nsource="env:TEST_SOURCE"\n'
                         f'deliver="env"\nto=["{delivery}"]\n')
    if delivery != "crew":
        card = root / "crew/scratch.json"
        before = card.read_bytes(), role.read_bytes(), login.read_bytes()
        monkeypatch.setattr(cli, "_panes", lambda *_: pytest.fail("unexpected pane access"))
        assert switch("codex", *now) == cli.REFUSED
        assert "authentication" in capsys.readouterr().err
        assert before == (card.read_bytes(), role.read_bytes(), login.read_bytes())
        assert not list(card.parent.glob("scratch.json.bak-harness-*"))
        assert not (root / "settings/accounts").exists()
        assert not panes.sent
        return

    monkeypatch.delenv("SAMPLE_KEY")
    monkeypatch.setattr(panes, "respawn", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_observe_live", lambda *a, **kw: True)
    monkeypatch.setattr(cli, "_verify_live_hooks", lambda *a: cli.OK)
    monkeypatch.setattr(cli, "_deliver_job_startup", lambda *a: True)
    assert switch("codex", *now) == cli.OK
    card = reg.get("scratch")
    # Substitute a presence probe for the harness and skip account initialization.
    # Keep the real account unset list and run the resulting shell in the child.
    probe = 'test -n "$SAMPLE_KEY" && test -z "$TEST_SOURCE"'
    command = account_auth.wrap(card, probe, root)
    if named:
        command = command.split(" && ", 1)[1]
    argv = shlex.split(credentials.wrap(card, command, root))
    assert "synthetic" not in str(argv) + str(panes.sent)

    results = []

    def child(path, args, env):
        results.append(subprocess.run(args, env=env, check=True).returncode)

    monkeypatch.setattr(os, "execve", child)
    credentials.main(argv[argv.index("--root"):])
    assert results == [0]
