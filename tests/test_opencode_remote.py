"""Use an inert executable so even a broken launch cannot open a listener."""
import json
import os
import subprocess
import sys

import pytest

from shantytown.harness import Unsupported, get
from shantytown.protocols import Agent

PASSWORD = "synthetic-only-" * 3
ROW = dict(port=12345, session="ses_alpha1", password=PASSWORD, authenticated_transport=True)


def launch(root, name="alpha", dangerous=False):
    card = Agent(name, harness="opencode", model="provider/model", dangerous=dangerous)
    return get("opencode").launch(card, root / "config with spaces.json", root)


@pytest.fixture
def binding(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "true"\n')
    path = tmp_path / "opencode-remote.json"
    path.write_text(json.dumps({"alpha": ROW}))
    path.chmod(0o600)
    binary = tmp_path / "opencode"
    binary.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("STUB_VERSION", "1.18.35"))
else:
    print(json.dumps([sys.argv[1:], os.getenv("OPENCODE_SERVER_PASSWORD"),
                      os.getenv("OPENCODE_SERVER_USERNAME"), os.getenv("SHANTY_AGENT"),
                      os.getenv("OPENCODE_CONFIG")]))
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.defpath)
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "stale")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "stale")
    return path


def execute(line):
    return subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, timeout=15)


def test_authenticated_same_session_in_foreground(binding, tmp_path):
    line = launch(tmp_path)
    assert PASSWORD not in line
    assert get("opencode").carries_settings(line, tmp_path / "config with spaces.json")
    result = execute(line)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        ["--hostname", "127.0.0.1", "--port", "12345", "--no-mdns",
         "--session", "ses_alpha1", "--model=provider/model"],
        PASSWORD, None, "alpha", str(tmp_path / "config with spaces.json")]


@pytest.mark.parametrize("name", ["alpha", "eph-task-abcdef", "rex-abcdef", "eph-unknown"])
def test_disabled_or_job_never_reads_binding(binding, tmp_path, name, monkeypatch):
    binding.unlink()
    if name == "alpha":
        (tmp_path / "shantytown.toml").unlink()
        monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "true")
    result = execute(launch(tmp_path, name))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[:3] == [["--model", "provider/model"], None, None]


@pytest.mark.parametrize("change", [
    {"port": 0}, {"port": 65536}, {"port": True}, {"session": "--continue"},
    {"password": ""}, {"password": " " * 40}, {"hostname": "0.0.0.0"},
    {"mdns": True}, {"authenticated_transport": "true"}, {"authenticated_transport": False},
])
def test_bad_binding_refused_without_disclosure(binding, tmp_path, change):
    binding.write_text(json.dumps({"alpha": {**ROW, **change}}))
    with pytest.raises(Unsupported, match="authenticated transport") as error:
        launch(tmp_path)
    assert PASSWORD not in str(error.value)


def test_card_isolation_and_no_permission_escalation(binding, tmp_path):
    with pytest.raises(Unsupported):
        launch(tmp_path, "beta")
    with pytest.raises(Unsupported):
        launch(tmp_path, dangerous=True)
    binding.write_text(json.dumps({"alpha": ROW, "beta": ROW}))
    with pytest.raises(Unsupported):
        launch(tmp_path)


def test_recheck_private_file_at_execution(binding, tmp_path):
    line = launch(tmp_path)
    binding.chmod(0o644)
    result = execute(line)
    assert result.returncode and not result.stdout
    assert "private user-owned" in result.stderr and PASSWORD not in result.stderr
    target = binding.rename(tmp_path / "target")
    target.chmod(0o600)
    binding.symlink_to(target)
    with pytest.raises(Unsupported):
        launch(tmp_path)


def test_unknown_binary_refuses_before_launch(binding, tmp_path, monkeypatch):
    monkeypatch.setenv("STUB_VERSION", "unknown")
    result = execute(launch(tmp_path))
    assert result.returncode and not result.stdout
    assert "authenticated attach --session" in result.stderr


def test_malformed_opt_in(binding, tmp_path):
    (tmp_path / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "maybe"\n')
    with pytest.raises(Unsupported, match="SHANTY_REMOTE_CONTROL"):
        launch(tmp_path)


def test_revoke_before_pane_start(binding, tmp_path):
    line = launch(tmp_path)
    (tmp_path / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "false"\n')
    result = execute(line)
    assert result.returncode and not result.stdout
    assert "no longer enabled" in result.stderr
    assert "_exec_remote" not in launch(tmp_path)


def test_duplicate_card_cannot_replace_transport_decision(binding, tmp_path):
    binding.write_text('{"alpha": {}, "alpha": ' + json.dumps(ROW) + '}')
    with pytest.raises(Unsupported):
        launch(tmp_path)


@pytest.mark.parametrize("field", ["port", "session", "password"])
def test_no_shared_binding_fields(binding, tmp_path, field):
    beta = dict(ROW, port=23456, session="ses_beta1", password=PASSWORD[::-1])
    binding.write_text(json.dumps({"alpha": ROW, "beta": beta}))
    assert "_exec_remote" in launch(tmp_path, "beta")
    beta[field] = ROW[field]
    binding.write_text(json.dumps({"alpha": ROW, "beta": beta}))
    with pytest.raises(Unsupported):
        launch(tmp_path)
