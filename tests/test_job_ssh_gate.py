"""A job may not open a login on another host. Each refusal is shown on the
generated files themselves, with a stand-in for the real ssh that answers -G and
records what would have connected. No test opens a connection."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import types

import pytest

from shantytown import config, ephemeral as eph, harness, job_ssh, provision
from shantytown.protocols import Agent as Card
from test_job_root_deny import denied

PUSH = "git-receive-pack 'o/n.git'"
#: What the gate puts in front of the caller's own arguments.
PINS = [word for option in ("User=USER", "HostName=HOST", "Port=22", "ProxyCommand=none",
                            "PermitLocalCommand=no", "KnownHostsCommand=none")
        for word in ("-o", option)]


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
        elif a[i] in ("-F", "-i", "-p"): i += 1
        elif not a[i].startswith("-") and host is None: host = a[i]
        i += 1
    if host == "broken": sys.exit(255)
    if user is None: user = host.split("@")[0] if "@" in host else {{"rootalias": "root"}}.get(host, "crew")
    print("user " + user); print("hostname " + host.split("@")[-1]); print("port 22"); sys.exit()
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
    ("scp", "f", "root@h:f"), ("sftp", "root@h"),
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
def test_git_transport_passes_with_the_checked_login_in_front(box, argv):
    assert run(box, *argv).returncode == 0
    (call,) = connected(box)
    sent = eval(call)
    assert sent[len(PINS):] == list(argv[1:])
    user = "git" if argv[-2] == "git@h" else "crew"
    assert sent[:len(PINS)] == [p.replace("USER", user).replace("HOST", argv[-2].split("@")[-1])
                                for p in PINS]


def _refusal(box, *argv):
    result = run(box, "ssh", *argv, "git@h", PUSH)
    assert result.returncode == 255 and connected(box) == []
    return result.stderr


@pytest.mark.parametrize("argv, named", [
    (("-J", "root@jump"), "-J"), (("-Jroot@jump",), "-J"), (("-TJ", "root@jump"), "-J"),
    (("-o", "ProxyJump=root@jump"), "ProxyJump"), (("-o", "proxyjump root@jump"), "proxyjump"),
    (("-o", "ProxyCommand=ssh -W h:22 root@jump"), "ProxyCommand"),
    (("-oProxyCommand=id",), "ProxyCommand"), (("-o", "ProxyCommand\tid"), "ProxyCommand\tid"),
    (("-o", "LocalCommand=id"), "LocalCommand"), (("-o", "PermitLocalCommand=yes"), "PermitLocalCommand"),
    (("-o", "KnownHostsCommand=/bin/id"), "KnownHostsCommand"), (("-o", "Include=/f"), "Include"),
    (("-D", "1080"), "-D"), (("-L", "1:h:2"), "-L"), (("-R", "1:h:2"), "-R"),
    (("-o", "LocalForward=1 h:2"), "LocalForward"), (("-S", "/s"), "-S"), (("-W", "h:22"), "-W"),
    (("-F", "/tmp/other"), "-F"), (("-F", "none"), "-F"), (("-A",), "-A"), (("-N",), "-N"),
    (("-l", "git"), "-l"), (("-o", "User=git"), "User"), (("-o", "HostName=x"), "HostName"),
    (("-o", "SendEnv=PATH"), "SendEnv"), (("-o", "SendEnv=GIT_PROTOCOL PATH"), "SendEnv"),
    (("-o", ""), ""), (("-o", '"ProxyJump"=x'), '"ProxyJump"')],
    ids=lambda v: v if isinstance(v, str) else " ".join(v)[:40])
def test_an_option_git_does_not_need_is_refused_by_name(box, argv, named):
    assert f"option {named} " in _refusal(box, *argv)


@pytest.mark.parametrize("argv", [
    ("-4",), ("-6",), ("-T",), ("-q",), ("-vv",), ("-p", "2222"), ("-Tp", "2222"), ("-i", "/k"),
    ("-o", "Port=2222"), ("-o", "StrictHostKeyChecking=accept-new"), ("-o", "UserKnownHostsFile=/k"),
    ("-o", "HostKeyAlias=forge"), ("-o", "BatchMode=yes"), ("-oConnectTimeout=5",),
    ("-o", "SendEnv=GIT_PROTOCOL"), ("-o", "SendEnv GIT_PROTOCOL"),
    ("-oControlMaster=auto", "-oControlPath=/s", "-oControlPersist=60"),
    ("-o", "IdentityFile=/k", "-o", "IdentitiesOnly=yes")], ids=lambda v: " ".join(v)[:40])
def test_an_option_git_needs_passes(box, argv):
    assert run(box, "ssh", *argv, "git@h", PUSH).returncode == 0
    assert eval(connected(box)[0])[len(PINS):] == [*argv, "git@h", PUSH]


def test_the_accounts_own_config_file_passes_because_git_settings_name_it(box):
    # `core.sshCommand = ssh -F ~/.ssh/config` is a common setting.
    assert run(box, "ssh", "-F", f"{box.home}/.ssh/config", "git@h", PUSH).returncode == 0
    assert len(connected(box)) == 1


def test_an_identity_file_does_not_help_root(box):
    assert run(box, "ssh", "-i", "/k", "root@h", PUSH).returncode == 255
    assert connected(box) == []


def _repo(tmp_path):
    repo = tmp_path / "r"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return repo


@pytest.mark.parametrize("args, env, want", [
    (["fetch", "git@forge.invalid:o/n.git"], {}, ["git@forge.invalid", "git-upload-pack 'o/n.git'"]),
    (["push", "git@forge.invalid:o/n.git", "HEAD:refs/heads/x"], {},
     ["git@forge.invalid", "git-receive-pack 'o/n.git'"]),
    (["fetch", "ssh://git@forge.invalid:2222/o/n.git"], {},
     ["-p", "2222", "git@forge.invalid", "git-upload-pack '/o/n.git'"]),
    (["archive", "--remote=git@forge.invalid:o/n.git", "HEAD"], {},
     ["git@forge.invalid", "git-upload-archive 'o/n.git'"]),
    (["fetch", "git@forge.invalid:o/n.git"],
     {"GIT_SSH_COMMAND": "ssh -F ~/.ssh/config -i ~/k -o IdentitiesOnly=yes -o BatchMode=yes"},
     ["-o", "BatchMode=yes", "git-upload-pack 'o/n.git'"]),
    (["fetch", "git@forge.invalid:o/n.git"],
     {"GIT_SSH_COMMAND": "ssh -o ControlMaster=auto -o ControlPath=/s/%C -o ControlPersist=60"},
     ["ControlMaster=auto", "git-upload-pack 'o/n.git'"]),
    (["-c", "protocol.ext.allow=never", "submodule", "add", "git@forge.invalid:o/sub.git", "sub"], {},
     ["git@forge.invalid", "git-upload-pack 'o/sub.git'"])],
    ids=["fetch", "push", "ssh-url-port", "archive", "GIT_SSH_COMMAND", "ControlMaster", "submodule"])
def test_each_git_form_reaches_the_forge(box, tmp_path, monkeypatch, args, env, want):
    repo = _repo(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    result = run(box, "git", "-C", str(repo), *args)
    assert "refused" not in result.stderr
    sent = eval(connected(box)[0])
    assert [w for w in want if w not in sent] == []


def test_a_match_exec_cannot_change_the_login_after_the_check(box, tmp_path, monkeypatch):
    """Real OpenSSH reads the config twice. The second answer differs here, and
    only `ssh -G` is ever run: the last call is resolved, not connected."""
    ssh = shutil.which("ssh", path=os.defpath)
    if not ssh:
        pytest.skip("OpenSSH is unavailable")
    marker, log = tmp_path / "checked", tmp_path / "resolved"
    real = tmp_path / "ssh-resolve-only"
    real.write_text(f"""#!/bin/sh
case " $* " in *" -G "*) {ssh} "$@"; touch {marker}; exit ;; esac
exec {ssh} -G "$@" > {log}
""")
    real.chmod(0o755)
    monkeypatch.setattr(job_ssh, "real_ssh", lambda: str(real))
    (box.home / ".ssh").mkdir()
    (box.home / ".ssh" / "config").write_text(
        f'Match exec "test -e {marker}"\n  User root\n  HostName other.invalid\n  Port 2200\n'
        "Host forge\n  User git\n  HostName forge.invalid\n  Port 2222\n")
    rec = dict(box.rec, harness="codex")
    eph.write_codex_job_ssh(rec)
    env = {**os.environ, **eph.codex_job_ssh_env(rec), "SHELL": "/bin/sh"}
    result = subprocess.run(["ssh", "forge", PUSH], env=env, capture_output=True, text=True,
                            timeout=20, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    assert marker.exists()
    lines = log.read_text().splitlines()
    assert {"user git", "hostname forge.invalid", "port 2222"} <= set(lines)
    # The marker does change the answer for a call that does not pin it.
    bare = subprocess.run([ssh, "-F", str(box.home / ".ssh" / "config"), "-G", "forge"],
                          env=env, capture_output=True, text=True, timeout=20)
    assert "user root" in bare.stdout


@pytest.fixture
def resolving(box, tmp_path, monkeypatch):
    """Real OpenSSH that only ever resolves: the gate's last call becomes `ssh -G`
    into a log. `later` is what a config file says once the check has run."""
    ssh = shutil.which("ssh", path=os.defpath)
    if not ssh:
        pytest.skip("OpenSSH is unavailable")
    marker, log, included = tmp_path / "checked", tmp_path / "resolved", tmp_path / "included"
    later, real = tmp_path / "later", tmp_path / "ssh-resolve-only"
    later.write_text(""), included.write_text("")
    real.write_text(f"""#!/bin/sh
case " $* " in *" -G "*) {ssh} "$@"; code=$?; touch {marker}; cat {later} > {included}; exit $code ;; esac
exec {ssh} -G "$@" > {log}
""")
    real.chmod(0o755)
    monkeypatch.setattr(job_ssh, "real_ssh", lambda: str(real))
    monkeypatch.setenv("SHELL", "/bin/sh")
    config = box.home / ".ssh" / "config"
    config.parent.mkdir()

    def start(text):
        config.write_text(text + "Host *\n  User git\n  HostName forge.invalid\n")
        # Named, because ssh finds its default config by the passwd entry, not HOME.
        result = run(box, "ssh", "-F", str(config), "forge", PUSH)
        return result, log.read_text().splitlines() if log.exists() else None

    return types.SimpleNamespace(start=start, marker=marker, included=included, later=later,
                                 config=config, ssh=ssh)


#: {config keyword: (its line, what `ssh -G` prints when it is active)}
ROUTES = {
    "ProxyJump": ("ProxyJump root@jump.invalid", "proxyjump root@jump.invalid"),
    "ProxyCommand": ("ProxyCommand /bin/false %h", "proxycommand /bin/false %h"),
    "KnownHostsCommand": ("KnownHostsCommand /bin/false", "knownhostscommand /bin/false"),
    "PermitLocalCommand": ("PermitLocalCommand yes\nLocalCommand /bin/false", "permitlocalcommand yes"),
}


@pytest.mark.parametrize("where", ["plain", "Include", "Match exec"])
@pytest.mark.parametrize("keyword", ["ProxyJump", "ProxyCommand", "KnownHostsCommand"])
def test_a_config_that_sets_another_route_is_refused_by_name(resolving, keyword, where):
    line = ROUTES[keyword][0] + "\n"
    resolving.included.write_text(line), resolving.later.write_text(line)
    result, started = resolving.start({"plain": line, "Include": f"Include {resolving.included}\n",
                                       "Match exec": f'Match exec "true"\n{line}'}[where])
    assert result.returncode == 255 and started is None
    assert f"refused: the ssh config sets {keyword} for this host" in result.stderr


@pytest.mark.parametrize("how", ["Include", "Match exec"])
@pytest.mark.parametrize("keyword", ROUTES)
def test_a_config_that_changes_after_the_check_brings_no_route_back(box, resolving, keyword, how):
    line, active = ROUTES[keyword]
    resolving.later.write_text(line + "\n")
    result, started = resolving.start(
        f"Include {resolving.included}\n" if how == "Include"
        else f'Match exec "test -e {resolving.marker}"\n{line}\n')
    assert result.returncode == 0, result.stderr
    assert {"user git", "hostname forge.invalid"} <= set(started)
    assert active not in started
    assert [l for l in started if l.startswith(("proxyjump ", "proxycommand ", "knownhostscommand "))] == []
    # The same file does set it for a call that pins nothing.
    bare = subprocess.run([resolving.ssh, "-F", str(resolving.config), "-G", "forge"],
                          capture_output=True, text=True, timeout=20)
    assert active in bare.stdout.splitlines()


def test_a_local_command_in_the_config_is_switched_off(resolving):
    result, started = resolving.start(ROUTES["PermitLocalCommand"][0] + "\n")
    assert result.returncode == 0, result.stderr
    assert "permitlocalcommand no" in started


def test_a_proxy_set_to_none_is_no_proxy(resolving):
    result, started = resolving.start("ProxyCommand none\nKnownHostsCommand none\n")
    assert result.returncode == 0 and started, result.stderr


@pytest.mark.parametrize("link", [".ssh/config", ".ssh", ""], ids=["file", "folder", "home"])
def test_a_link_in_place_of_the_accounts_config_is_refused(box, tmp_path, link):
    (box.home / ".ssh").mkdir()
    (box.home / ".ssh" / "config").write_text("Host x\n")
    argv = ("ssh", "-F", f"{box.home}/.ssh/config", "git@h", PUSH)
    assert run(box, *argv).returncode == 0 and len(connected(box)) == 1
    path = box.home / link
    path.rename(tmp_path / "moved")
    path.symlink_to(tmp_path / "moved")
    result = run(box, *argv)
    assert result.returncode == 255 and len(connected(box)) == 1
    assert f"{path} is a symbolic link" in result.stderr


@pytest.mark.parametrize("link", ["ssh/config", "ssh"], ids=["file", "folder"])
def test_a_link_in_place_of_the_job_copy_is_refused(box, tmp_path, link):
    rec = dict(box.rec, harness="codex")
    # A link above the workspace is the host's own layout, and git must work there.
    (tmp_path / "layout").symlink_to(box.ws)
    rec["workspace"] = str(tmp_path / "layout")
    eph.write_codex_job_ssh(rec)
    env = {**os.environ, **eph.codex_job_ssh_env(rec)}
    gate = job_ssh.base_dir(rec) / "bin" / "ssh"
    copy = tmp_path / "gate"
    copy.write_text(gate.read_text()), copy.chmod(0o755)

    def push():
        return subprocess.run([str(copy), "-F", str(job_ssh.base_dir(rec) / "config"), "git@h", PUSH],
                              env=env, capture_output=True, text=True, timeout=20)

    assert push().returncode == 0 and len(connected(box)) == 1
    path = tmp_path / "layout" / ".work" / "job-env" / link
    path.rename(tmp_path / "moved")
    path.symlink_to(tmp_path / "moved")
    result = push()
    assert result.returncode == 255 and len(connected(box)) == 1
    assert f"{path} is a symbolic link" in result.stderr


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


@pytest.fixture
def gate_key(box):
    key = box.home / ".ssh" / "ro_gate"
    key.parent.mkdir()
    key.write_text("not a real key\n")
    key.chmod(0o600)
    box.rec["ssh_gates"] = GATES
    return key


def test_a_read_gate_uses_only_its_own_key_and_no_user_config(box, gate_key):
    assert run(box, "ssh-gate", "nas", "zpool list").returncode == 0
    (call,) = connected(box)
    argv = eval(call)
    assert argv[-3:] == ["--", "root@nas.example", "zpool list"]
    # `-i` is dropped by ssh when the file cannot be opened; the option is not.
    assert f"IdentityFile={gate_key}" in argv and "-i" not in argv
    # The user's config would add a second identity.
    assert argv[:2] == ["-F", "/dev/null"]
    assert "IdentitiesOnly=yes" in argv and "IdentityAgent=none" in argv


@pytest.mark.parametrize("argv", [("other", "id"), ("nas",), ("nas", ""), ("nas", "-oProxyCommand=id"),
                                  ("nas", "zpool", "list")])
def test_a_read_gate_refuses_other_names_and_shapes(box, gate_key, argv):
    assert run(box, "ssh-gate", *argv).returncode == 2
    assert connected(box) == []


def _spoil(key, how):
    if how == "missing":
        key.unlink()
    elif how == "unreadable":
        key.chmod(0)
    else:
        key.unlink()
        key.mkdir()


@pytest.mark.parametrize("how", ["missing", "unreadable", "directory"])
def test_a_gate_without_a_usable_key_starts_nothing(box, gate_key, how):
    if how == "unreadable" and os.geteuid() == 0:
        pytest.skip("root can read a file without a read bit")
    _spoil(gate_key, how)
    result = run(box, "ssh-gate", "nas", "zpool list")
    assert result.returncode == 2 and "missing or unreadable" in result.stderr
    assert connected(box) == []


def test_real_ssh_has_no_default_key_left_for_a_gate(box, gate_key):
    """The key vanishes after the gate's own check: ssh must not fall back."""
    ssh = shutil.which("ssh", path=os.defpath)
    if not ssh:
        pytest.skip("OpenSSH is unavailable")
    assert run(box, "ssh-gate", "nas", "zpool list").returncode == 0
    (call,) = connected(box)
    gate_key.unlink()
    out = subprocess.run([ssh, "-G", *eval(call)], capture_output=True, text=True, timeout=20).stdout
    assert [l for l in out.splitlines() if l.startswith("identityfile ")] == [f"identityfile {gate_key}"]
    assert "identityagent none" in out and "identitiesonly yes" in out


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


@pytest.mark.parametrize("command", [
    "{ws}/.work/job-env/ssh/peer/ssh root@h id", ".work/job-env/ssh/peer/ssh root@h",
    "./.work/job-env/ssh/peer/ssh root@h", "env .work/job-env/ssh/peer/ssh root@h",
    "bash -c '.work/job-env/ssh/peer/ssh root@h id'", "cd .work/job-env/ssh/peer && ./ssh root@h"])
def test_claude_rules_deny_the_ungated_wrapper(command):
    assert denied(command.format(ws="/w"))


@pytest.mark.parametrize("job", ["task", "review", "triage"])
def test_codex_rules_forbid_the_ungated_wrapper(job):
    rec = dict(job=job, harness="codex", name="eph-x", item="it-1", repo="o/n", pr=1,
               workspace="/w", head="a" * 40)
    body = eph.codex_job_rules(rec, unattended=False)
    for path in ("/w/.work/job-env/ssh/peer/ssh", ".work/job-env/ssh/peer/ssh",
                 "./.work/job-env/ssh/peer/ssh"):
        for pattern in ([path], ["env", path]):
            assert f'pattern={json.dumps(pattern)}, decision="forbidden"' in body
    allowed = eph.codex_job_rules(dict(rec, allow_root={"reason": "r", "by": "b"}), unattended=False)
    assert "peer/ssh" not in (allowed or "")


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
