"""An ephemeral job does not log in on another host.

Jobs share the crew account, and its key opens root on most hosts. Denying sudo
on the job's own host therefore left `ssh root@other-host` open, and jobs used
it. Three parts, none of which touches a key or a host:

- harness deny rules for ssh, scp and sftp (CLAUDE_DENY, CODEX_FORBID);
- a gate named `ssh` first in the job's PATH. Scripts, Python, ansible and rsync
  start `ssh` by name and never meet a harness rule; the gate passes git's own
  transport and refuses the rest;
- `ssh-gate NAME 'COMMAND'` for read gates the deployment declares, where the
  key is pinned to a forced command on the other side.

This is a SPEED BUMP, not the boundary: a program that starts /usr/bin/ssh by
its absolute path, or speaks SSH itself, still reaches the key, because the job
runs as the account that owns it. The boundary is a separate job account
without that key.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil

_PROGRAMS = ("ssh", "scp", "sftp")
_DIRS = ("", "/usr/bin/", "/bin/", "/usr/local/bin/", "/opt/homebrew/bin/")
_PATHS = tuple(d + p for p in _PROGRAMS for d in _DIRS)
_WRAPPERS = ("env", "command", "command -p", "exec", "xargs", "nohup", "nice", "time")
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")
#: MCP tools that run a command on another host, as whatever user their server is.
REMOTE_EXEC_TOOLS = ("batch_exec",)


def _claude_deny() -> tuple:
    rules = [f"Bash({path}:*)" for path in _PATHS]
    for wrapper in _WRAPPERS:
        rules += [f"Bash({wrapper} {p}:*)" for p in _PROGRAMS]
    # A bare `ssh` inside a shell string meets the PATH gate. Only the absolute
    # path steps around the gate, so only that is matched here: `bash *ssh*`
    # would also refuse every script with ssh in its name.
    for outer in (*_WRAPPERS, *_SHELLS):
        rules += [f"Bash({outer} *bin/{p} *)" for p in _PROGRAMS]
    return tuple(dict.fromkeys(rules))


CLAUDE_DENY = _claude_deny()
CODEX_FORBID = tuple([(path,) for path in _PATHS]
                     + [(*w.split(), p) for w in _WRAPPERS if w not in ("exec", "time")
                        for p in _PROGRAMS])


def mcp_deny(servers) -> list:
    """Claude deny rules for the remote-exec tools of these MCP servers."""
    return [f"mcp__{s}__{t}" for s in sorted(set(servers)) for t in REMOTE_EXEC_TOOLS]


def without_remote_exec(server: dict) -> dict:
    """The same for one Codex MCP server table."""
    have = list(server.get("disabled_tools") or [])
    return dict(server, disabled_tools=have + [t for t in REMOTE_EXEC_TOOLS if t not in have])


# --- declared read gates --------------------------------------------------------

_GATE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_LOGIN = re.compile(r"[a-z_][a-z0-9_-]*@[A-Za-z0-9][A-Za-z0-9.-]*")
_KEY = re.compile(r"(?:~/|/)[A-Za-z0-9_./-]+")


def parse_gates(table) -> dict:
    """[ephemeral.ssh_gates]: {name: {"login": "user@host", "key": path}}."""
    if not isinstance(table, dict):
        raise ValueError("must be a table")
    for name, gate in table.items():
        if (not _GATE_NAME.fullmatch(name) or not isinstance(gate, dict)
                or set(gate) != {"login", "key"}
                or not isinstance(gate["login"], str) or not _LOGIN.fullmatch(gate["login"])
                or not isinstance(gate["key"], str) or not _KEY.fullmatch(gate["key"])):
            raise ValueError(f"{name}: needs exactly login = \"user@host\" and key = an "
                             "absolute or ~/ path")
    return {name: dict(gate) for name, gate in table.items()}


# --- the job's own ssh, scp, sftp and ssh-gate -------------------------------------

_GATE = r'''#!/bin/sh
# Written by st for this job. Only git's own transport passes.
peer=@PEER@
refuse() {
    echo "st job: ssh refused: $1. A job does not log in on another host; only git transport passes. Report what you needed as blocked." >&2
    exit 255
}
query=
check() {
    OPTIND=1
    while getopts ':46AaCfGgKkMNnqsTtVvXxYyB:b:c:D:E:e:F:I:i:J:L:l:m:O:o:P:p:Q:R:S:W:w:' opt; do
        case $opt in
            G|V|Q) query=1; return ;;   # prints and exits, never connects
            '?'|:) refuse "unknown option" ;;
        esac
    done
    shift $((OPTIND - 1))
    [ $# -eq 2 ] || refuse "not a git transport command"
    case $2 in
        "git-upload-pack "*|"git-receive-pack "*|"git-upload-archive "*) ;;
        "git-lfs-authenticate "*|"git-lfs-transfer "*) ;;
        *) refuse "not a git transport command" ;;
    esac
    case $2 in
        *[!A-Za-z0-9_./~@+\ \'-]*) refuse "unexpected character in the git command" ;;
    esac
}
check "$@"
[ -z "$query" ] || exec "$peer" "$@"
# ssh itself resolves the login: an alias, -l and -o User= all count.
user=$("$peer" -G "$@" 2>/dev/null </dev/null | sed -n 's/^user //p')
[ -n "$user" ] || refuse "the login user could not be resolved"
[ "$user" != root ] || refuse "the login user is root"
exec "$peer" "$@"
'''

_REFUSE = '''#!/bin/sh
# Written by st for this job.
echo "st job: @NAME@ refused. A job does not log in on another host." >&2
exit 255
'''

# -F /dev/null: identity files from the user's config are offered even with
# IdentitiesOnly, so a refused gate key would fall back to the crew key and open
# a plain root shell.
_READ_GATE = '''#!/bin/sh
# Written by st for this job. ssh-gate NAME 'COMMAND': the host's forced command decides.
[ $# -eq 2 ] || { echo "usage: ssh-gate NAME 'COMMAND' (gates: @NAMES@)" >&2; exit 2; }
case $2 in -*|'') echo "ssh-gate: the command is empty or an option" >&2; exit 2 ;; esac
case $1 in
@CASES@
    *) echo "ssh-gate: no gate named $1 (gates: @NAMES@)" >&2; exit 2 ;;
esac
exec @SSH@ -F /dev/null -T -o BatchMode=yes -o ConnectTimeout=10 \\
    -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o IdentityAgent=none \\
    -o PreferredAuthentications=publickey -o ClearAllForwardings=yes \\
    -i "$key" -- "$login" "$2"
'''


def base_dir(rec: dict) -> Path:
    return Path(rec["workspace"]).absolute() / ".work" / "job-env" / "ssh"


def gated(rec: dict) -> bool:
    """An apply job's reviewed dispatcher needs ssh; --allow-root is the
    administrator's recorded exception. Every other job is gated."""
    return rec.get("job") != "apply" and not rec.get("allow_root")


def files(rec: dict, ssh: str, config: Path | None = None) -> dict:
    """{path under base_dir: body} of the job's executables.

    `peer/ssh` is the ungated one, for st's own calls to its peer hosts
    (use_peer_path); `bin/` is what the job's PATH starts with."""
    base = base_dir(rec)
    peer = ("#!/bin/sh\nexec " + shlex.quote(ssh)
            + (" -F " + shlex.quote(str(config)) if config else "") + ' "$@"\n')
    if not gated(rec):
        return {"bin/ssh": peer}
    out = {"peer/ssh": peer,
           "bin/ssh": _GATE.replace("@PEER@", shlex.quote(str(base / "peer" / "ssh"))),
           "bin/scp": _REFUSE.replace("@NAME@", "scp"),
           "bin/sftp": _REFUSE.replace("@NAME@", "sftp")}
    if gates := rec.get("ssh_gates"):
        cases = "\n".join(
            f"    {name}) login={shlex.quote(g['login'])} "
            f"key={shlex.quote(os.path.expanduser(g['key']))} ;;"
            for name, g in sorted(gates.items()))
        out["bin/ssh-gate"] = (_READ_GATE.replace("@CASES@", cases)
                               .replace("@NAMES@", ", ".join(sorted(gates)))
                               .replace("@SSH@", shlex.quote(ssh)))
    return out


def real_ssh() -> str | None:
    # os.defpath: a nested launch must not capture another job's gate from PATH.
    return shutil.which("ssh", path=os.defpath)


def claude_env(root, name) -> str:
    """`PATH=<gate>:"$PATH" ` for a Claude job's launch line, or ''."""
    from .ephemeral import is_ephemeral_name, read
    if not root or not is_ephemeral_name(name):
        return ""
    rec = read(root, name)
    if not rec or not rec.get("ssh_gate"):
        return ""
    return f'PATH={shlex.quote(rec["ssh_gate"])}:"$PATH" '


def use_peer_path() -> None:
    """st's own commands and hooks inherit the job's PATH, and st reaches its
    configured peer hosts over ssh (a freed slot, a live inbox relay). Point
    this process at the ungated wrapper; the job's shell keeps the gate."""
    parts = os.environ.get("PATH", "").split(os.pathsep)
    new = []
    for part in parts:
        if part.endswith("/.work/job-env/ssh/bin"):
            peer = Path(part).parent / "peer"
            if (peer / "ssh").is_file():
                part = str(peer)
        new.append(part)
    if new != parts:
        os.environ["PATH"] = os.pathsep.join(new)


START_TEXT = "Logging in on another host is refused as well: ssh, scp, sftp and batch_exec."


def start_text(rec: dict) -> str:
    # A review or merge job may not run git at all, so only a task hears of it.
    text = START_TEXT + (" git push and fetch over ssh work." if rec.get("job") == "task" else "")
    gates = rec.get("ssh_gates") if gated(rec) else None
    if not gates:
        return text + "\n"
    return (text + " Read gates: " + ", ".join(
        f"`ssh-gate {name} '<command>'`" for name in sorted(gates)) + ".\n")
