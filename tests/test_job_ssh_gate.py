"""A job does not log in on another host: the crew key it runs with opens root
on most of them. Each refusal is shown on the generated files themselves, with a
stand-in for the real ssh that answers -G and records what would have connected."""
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from shantytown import config, ephemeral as eph, harness, job_ssh, provision
from shantytown.protocols import Agent as Card
from test_job_root_deny import denied

PUSH = "git-receive-pack 'o/n.git'"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A gated Claude job, and the log of every connection its ssh would open."""
    home, ws, log = tmp_path / "home", tmp_path / "ws", tmp_path / "log"
    home.mkdir(), ws.mkdir()
    real = tmp_path / "real-ssh"
    # -G resolves like OpenSSH: -l, -o User=, user@host, and one root alias.
    real.write_text(f"""#!{sys.executable}
import sys
a = sys.argv[1:]
if "-V" in a: print("OpenSSH"); sys.exit()
if "-G" in a:
    user, i, host = None, 0, None
    while i < len(a):
        if a[i] == "-l": user = a[i + 1]; i += 1
        elif a[i] == "-o":
            if a[i + 1].startswith("User="): user = a[i + 1][5:]
            i += 1
        elif not a[i].startswith("-") and host is None: host = a[i]
        i += 1
    if host == "broken": sys.exit(255)
    if user is None: user = host.split("@")[0] if "@" in host else {{"rootalias": "root"}}.get(host, "crew")
    print("user " + user); sys.exit()
open({str(log)!r}, "a").write(repr(a) + "\\n")
""")
    real.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(job_ssh, "real_ssh", lambda: str(real))
    rec = dict(name="eph-task-a1b2c3", job="task", harness="claude", workspace=str(ws))
    return types.SimpleNamespace(rec=rec, ws=ws, log=log, home=home)


def run(box, *argv, **kw):
    bin_dir = eph.write_claude_job_ssh(box.rec)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.defpath}"}
    return subprocess.run(list(argv), env=env, text=True, capture_output=True,
                          timeout=20, stdin=subprocess.DEVNULL, **kw)


def connected(box):
    return box.log.read_text().splitlines() if box.log.exists() else []


REFUSED = [
    ("ssh", "root@h", "id"), ("ssh", "root@h"), ("ssh", "h", "sudo -n true"),
    ("ssh", "-l", "root", "h", "id"), ("ssh", "rootalias", "id"), ("ssh", "crew@h"),
    ("ssh", "-o", "BatchMode=yes", "root@h", "systemctl restart x"),
    ("ssh", "git@h", "id"), ("ssh", "-N", "-L", "1:x:2", "crew@h"),
    ("ssh", "h", "-l", "root", PUSH),
    # git's own command, but as root or with more behind it
    ("ssh", "root@h", PUSH), ("ssh", "rootalias", PUSH), ("ssh", "-l", "root", "h", PUSH),
    ("ssh", "-o", "User=root", "h", PUSH), ("ssh", "broken", PUSH),
    ("ssh", "git@h", PUSH + "; id"), ("ssh", "git@h", PUSH + "\nid"),
    ("ssh", "git@h", "git-receive-pack $(id)"), ("ssh", "git@h", "git-receive-packx y"),
    ("scp", "f", "root@h:/etc/x"), ("sftp", "root@h"),
]


@pytest.mark.parametrize("argv", REFUSED, ids=lambda a: " ".join(a)[:50])
def test_the_gate_refuses_and_nothing_connects(box, argv):
    result = run(box, *argv)
    assert result.returncode == 255 and "refused" in result.stderr
    assert connected(box) == []


@pytest.mark.parametrize("argv", [
    ("ssh", "-o", "SendEnv=GIT_PROTOCOL", "git@h", "git-upload-pack 'o/n.git'"),
    ("ssh", "-p", "2222", "git@h", PUSH), ("ssh", "forge", PUSH),
    ("ssh", "git@h", "git-lfs-authenticate o/n.git download")], ids=lambda a: a[-1][:30])
def test_git_transport_passes_unchanged(box, argv):
    assert run(box, *argv).returncode == 0
    assert connected(box) == [repr(list(argv[1:]))]


def test_queries_pass_because_they_do_not_connect(box):
    assert "user root" in run(box, "ssh", "-G", "root@h").stdout
    assert run(box, "ssh", "-V").returncode == 0
    assert connected(box) == []


def test_a_real_git_push_reaches_the_forge_through_the_gate(box, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    run(box, "git", "-C", str(tmp_path / "r"), "ls-remote", "git@forge.invalid:o/n.git")
    (call,) = connected(box)
    assert "git@forge.invalid" in call and "git-upload-pack 'o/n.git'" in call


def test_programs_that_start_ssh_by_name_meet_the_gate(box, tmp_path):
    # What harness rules never see: a script, a Python child, a variable.
    script = tmp_path / "deploy"
    script.write_text("#!/bin/sh\nssh root@h id\n")
    script.chmod(0o755)
    for argv in ([str(script)], ["sh", "-c", 'G="ssh root@h"; $G id'],
                 [sys.executable, "-c",
                  "import subprocess,sys; sys.exit(subprocess.call(['ssh','root@h','id']))"]):
        result = run(box, *argv)
        assert result.returncode == 255 and "refused" in result.stderr, argv
    assert connected(box) == []


@pytest.mark.parametrize("change", [{"job": "apply"}, {"allow_root": {"reason": "r", "by": "boss"}}])
def test_apply_and_allow_root_jobs_are_not_gated(box, change):
    # An apply job's dispatcher reaches its hosts over ssh.
    rec = dict(box.rec, **change)
    assert eph.write_claude_job_ssh(rec) is None
    assert "Only git's own transport" not in job_ssh.files(rec, "/usr/bin/ssh")["bin/ssh"]


def test_codex_jobs_get_the_gate_over_their_own_config(box):
    rec = dict(box.rec, harness="codex")
    eph.write_codex_job_ssh(rec)
    env = {**os.environ, **eph.codex_job_ssh_env(rec)}
    assert subprocess.run(["ssh", "root@h", "id"], env=env, capture_output=True).returncode == 255
    assert connected(box) == []
    assert subprocess.run(["ssh", "git@h", PUSH], env=env, capture_output=True).returncode == 0
    (call,) = connected(box)
    assert "'-F'" in call and "/.work/job-env/ssh/config" in call


# --- st's own peer calls ------------------------------------------------------------

def test_st_itself_still_reaches_its_peers(box, monkeypatch):
    gate = eph.write_claude_job_ssh(box.rec)
    monkeypatch.setenv("PATH", f"{gate}:{os.defpath}")
    job_ssh.use_peer_path()
    assert os.environ["PATH"].split(":")[0] == str(gate.parent / "peer")
    assert subprocess.run(["ssh", "op@peer", "st agent spawn --drain"]).returncode == 0
    assert len(connected(box)) == 1


def test_a_path_without_a_gate_is_left_alone(monkeypatch, tmp_path):
    before = f"{tmp_path}/.work/job-env/ssh/bin:/usr/bin"      # no peer wrapper there
    monkeypatch.setenv("PATH", before)
    job_ssh.use_peer_path()
    assert os.environ["PATH"] == before


def test_the_claude_launch_line_puts_the_gate_first(box, tmp_path):
    root = tmp_path / "root"
    gate = eph.write_claude_job_ssh(box.rec)
    eph.write(root, dict(box.rec, item="it-1", state="live", ssh_gate=str(gate)))
    card = Card(name=box.rec["name"], role="worker", workspace=str(box.ws))
    line = harness.ClaudeHarness().launch(card, "/s.json", root=root)
    assert f'PATH={gate}:"$PATH" ' in line
    assert job_ssh.claude_env(root, "hammond") == ""


# --- declared read gates ------------------------------------------------------------

GATES = {"nas": {"login": "root@nas.example", "key": "~/.ssh/ro_gate"}}


def test_a_read_gate_uses_only_its_own_key_and_no_user_config(box):
    box.rec["ssh_gates"] = GATES
    assert run(box, "ssh-gate", "nas", "zpool list").returncode == 0
    (call,) = connected(box)
    argv = eval(call)
    assert argv[-3:] == ["--", "root@nas.example", "zpool list"]
    assert argv[argv.index("-i") + 1] == f"{box.home}/.ssh/ro_gate"
    # The user's config would add the crew key as a second identity.
    assert argv[:2] == ["-F", "/dev/null"]
    assert "IdentitiesOnly=yes" in argv and "IdentityAgent=none" in argv


@pytest.mark.parametrize("argv", [("other", "id"), ("nas",), ("nas", ""), ("nas", "-oProxyCommand=id"),
                                  ("nas", "zpool", "list")])
def test_a_read_gate_refuses_other_names_and_shapes(box, argv):
    box.rec["ssh_gates"] = GATES
    assert run(box, "ssh-gate", *argv).returncode == 2
    assert connected(box) == []


def test_no_gate_is_written_unless_declared(box):
    assert not (eph.write_claude_job_ssh(box.rec) / "ssh-gate").exists()


@pytest.mark.parametrize("table", [
    '{ login = "root@h" }', '{ login = "h", key = "~/k" }', '{ login = "root@h; id", key = "~/k" }',
    '{ login = "-oX@h", key = "~/k" }', '{ login = "root@h", key = "k" }',
    '{ login = "root@h", key = "~/k", x = 1 }', '"root@h"'])
def test_a_malformed_gate_is_a_config_error(tmp_path, table):
    (tmp_path / "shantytown.toml").write_text(f"[ephemeral.ssh_gates]\nnas = {table}\n")
    with pytest.raises(config.ConfigError, match="ssh_gates"):
        config.load(tmp_path)


def test_a_declared_gate_loads(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral.ssh_gates]\nnas = { login = "root@nas.example", key = "~/.ssh/ro_gate" }\n')
    assert config.load(tmp_path).ephemeral.ssh_gates == GATES


# --- harness rules and remote-exec tools ----------------------------------------------

@pytest.mark.parametrize("command", [
    "ssh root@h id", "/usr/bin/ssh root@h", "scp f root@h:", "sftp h", "env ssh h", "true && ssh h",
    "bash -c '/usr/bin/ssh root@h id'", "env -i /usr/bin/ssh h", "ls | xargs ssh h"])
def test_claude_rules_deny_ssh(command):
    assert denied(command)
    assert not denied(command, rules=[r for r in eph.ROOT_DENY if r not in job_ssh.CLAUDE_DENY])


def test_ordinary_commands_and_the_read_gate_are_not_denied():
    for command in ("git push origin HEAD", "ssh-gate nas 'zpool list'", "ssh-keygen -F h",
                    "bash scripts/test-ssh.sh", "grep -rn ssh docs", "git commit -m 'deny ssh in jobs'"):
        assert not denied(command), command


def test_codex_rules_forbid_ssh():
    body = eph.codex_job_rules(dict(job="task", harness="codex", name="eph-x", item="it-1", repo="o/n"),
                               unattended=False)
    for pattern in (["ssh"], ["/usr/bin/ssh"], ["scp"], ["sftp"], ["env", "ssh"]):
        assert f'pattern={json.dumps(pattern)}, decision="forbidden"' in body


def _consent(root, name):
    text = json.dumps({"permissions": {"deny": []}, "enabledMcpjsonServers": ["ops"]})
    card = Card(name=name, role="worker", workspace=str(root))
    return json.loads(provision._with_job_root_deny(text, card, root))["permissions"]["deny"]


def test_remote_exec_tools_are_denied_to_claude_jobs_only(tmp_path):
    eph.write(tmp_path, dict(name="eph-task-a1b2c3", job="task", item="it-1", state="live"))
    assert {"mcp__ops__batch_exec", "mcp__homelab__batch_exec"} <= set(_consent(tmp_path, "eph-task-a1b2c3"))
    assert _consent(tmp_path, "hammond") == []


@pytest.mark.parametrize("extra, off", [({}, True), ({"allow_root": {"reason": "r", "by": "b"}}, False)])
def test_remote_exec_tools_are_disabled_for_codex_jobs(tmp_path, monkeypatch, extra, off):
    eph.write(tmp_path, dict(name="eph-task-a1b2c3", job="task", item="it-1", state="live", **extra))
    target = tmp_path / "config.toml"
    target.write_text("")
    monkeypatch.setattr(provision, "_codex_config", lambda card, root: target)
    card = Card(name="eph-task-a1b2c3", role="worker", workspace=str(tmp_path), harness="codex")
    provision._project_codex_mcp(card, tmp_path, json.dumps(
        {"mcpServers": {"ops": {"type": "http", "url": "http://ops.invalid/mcp"}}}))
    assert ('disabled_tools = ["batch_exec"]' in target.read_text()) is off


def test_start_text_says_so_and_names_the_read_gates():
    rec = dict(name="eph-x", job="task", deadline=None, max_turns=None)
    assert job_ssh.START_TEXT + " git push" in eph._bounds_prompt(rec)
    assert "git push" not in eph._bounds_prompt(dict(rec, job="review"))
    assert "ssh-gate nas" in eph._bounds_prompt(dict(rec, ssh_gates=GATES))
