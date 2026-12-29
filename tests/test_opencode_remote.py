"""Synthetic OpenCode launches and native bridge dispatch, without a listener."""
import json
import os
import shutil
import subprocess
import sys

import pytest

from shantytown.harness import Unsupported, get
from shantytown.opencode_bridge import SOURCE
from shantytown.protocols import Agent


def launch(root, name="alpha", dangerous=False, config="config with spaces.json"):
    card = Agent(name, harness="opencode", model="provider/model", dangerous=dangerous,
                 workspace=str(root))
    return get("opencode").launch(card, root / config, root)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "true"\n')
    binary = tmp_path / "opencode"
    binary.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path
Path(__file__).with_name("invoked").touch()
if sys.argv[1:] == ["--version"]:
    print("1.18.35")
else:
    print(json.dumps([sys.argv[1:], "OPENCODE_SERVER_PASSWORD" in os.environ,
                      "OPENCODE_SERVER_USERNAME" in os.environ]))
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.defpath)
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "stale")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "stale")
    return tmp_path


def test_version_probe_marks_workspace_from_another_cwd(workspace):
    caller = workspace / "caller"
    caller.mkdir()
    subprocess.run([workspace / "opencode", "--version"], cwd=caller, check=True, timeout=15)
    assert (workspace / "invoked").is_file()
    assert not (caller / "invoked").exists()


@pytest.mark.parametrize("dangerous", [False, True])
def test_remote_refused_before_binding_or_workspace_probe(workspace, monkeypatch, dangerous):
    from shantytown import crew_credentials

    binding = workspace / "opencode-remote.json"
    binding.write_text(json.dumps({"alpha": dict(
        port=12345, session="ses_alpha1", password="synthetic-only-" * 3,
        authenticated_transport=True)}))
    binding.chmod(0o600)
    monkeypatch.setattr(crew_credentials, "_private",
                        lambda path: pytest.fail("read credentials before establishing trust"))
    with pytest.raises(Unsupported, match="outside workspace control.*tool children"):
        launch(workspace, dangerous=dangerous)
    assert not (workspace / "invoked").exists()


@pytest.mark.parametrize("name", ["alpha", "eph-task-abcdef", "rex-abcdef", "eph-unknown"])
def test_disabled_or_job_launch_is_local(workspace, name, monkeypatch):
    if name == "alpha":
        (workspace / "shantytown.toml").unlink()
        monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "true")
    line = launch(workspace, name)
    assert get("opencode").carries_settings(line, workspace / "config with spaces.json")
    result = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True,
                            timeout=15, check=True)
    assert json.loads(result.stdout) == [["--model", "provider/model"], False, False]


def test_job_settings_skip_remote_control(workspace):
    assert " opencode --model" in launch(workspace, config="job-one/opencode.json")


def test_malformed_opt_in(workspace):
    (workspace / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "maybe"\n')
    with pytest.raises(Unsupported, match="SHANTY_REMOTE_CONTROL"):
        launch(workspace)


@pytest.mark.skipif(shutil.which("node") is None, reason="native bridge requires Node")
def test_hook_shell_has_session_but_no_server_credentials(tmp_path):
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "runner.mjs").write_text("""
import plugin from './bridge.mjs';
const command = 'test -z "${OPENCODE_SERVER_PASSWORD+x}${OPENCODE_SERVER_USERNAME+x}" && ' +
                'printf "%s %s %s" "$QUIPU_AGENT" "$QUIPU_SESSION" "$OPENCODE_SESSION_ID" > seen';
const bridge = await plugin({directory:process.cwd()}, {
  hooks:{PreToolUse:[{hooks:[{type:"command",command}]}]}
});
await bridge["tool.execute.before"]({sessionID:"ses_native",tool:"bash"},{args:{}});
""")
    env = dict(os.environ, OPENCODE_SERVER_PASSWORD="synthetic", OPENCODE_SERVER_USERNAME="user",
               SHANTY_AGENT="alpha", QUIPU_SESSION="stale", OPENCODE_SESSION_ID="stale")
    subprocess.run(["node", "runner.mjs"], cwd=tmp_path, env=env, check=True, timeout=15)
    assert (tmp_path / "seen").read_text() == "alpha ses_native ses_native"
