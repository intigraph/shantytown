"""stats — PART B of st observability (aegis-5lwl): capture, aggregate, query.

The harness already KNOWS everything worth counting — Claude Code's PostToolUse
hook sees every tool call (name, file, skill) and the Stop hook can read the
session transcript's token usage. This module only has to CAPTURE it locally.

Three faces, one file:
  capture   the hook entry: `python -m shantytown.stats capture --root <shanty>`
            reads the hook's JSON payload from stdin, appends to a local sqlite
            store. FAIL OPEN BY CONTRACT: whatever happens — corrupt payload,
            locked db, missing dir, no stdin — it exits 0. A telemetry hook that
            can block a tool call is a control inversion nobody signed up for,
            so the ONLY unguarded line in main() is the exit itself.
  st agent stats  the query surface (cli.py wires it): files touched, skills used,
            activity from the capture store; token consumption from each
            harness's local session records, labelled by provider.
  export    OPTIONAL push to a Prometheus pushgateway, and only when
            ST_STATS_PUSHGATEWAY is set (st's env-var config discipline —
            local-first, the exporter is a bonus, never a dependency). Absent
            env -> the code path does not run at all.

The store is .shanty/stats.sqlite (WAL, busy_timeout) — append-only in spirit:
capture only INSERTs (events) or UPSERTs monotonically (tokens). Optional lifecycle
publication sends changed or unacknowledged graph observations; unchanged hooks
remain local and make no claim of fresh remote validation. It also scrubs Quipu bearer
values from the transcript output before they can persist there (aegis-02k5sq).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from .files import FilesRegistry
from .harness import Usage, for_card, get as harness_get

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts      REAL NOT NULL,
    agent   TEXT NOT NULL,
    kind    TEXT NOT NULL,          -- 'tool' | 'stop'
    tool    TEXT,
    file    TEXT,
    skill   TEXT,
    session TEXT,
    detail  TEXT,                   -- Bash: invoked binary (CLI attribution, rcyd)
    risk    TEXT                    -- 'deploy' | 'restart' | NULL (xxae9)
);
CREATE INDEX IF NOT EXISTS idx_events_agent_ts ON events(agent, ts);
CREATE TABLE IF NOT EXISTS tokens (
    session      TEXT PRIMARY KEY,  -- one row per harness session, monotonic
    agent        TEXT NOT NULL,
    input_toks   INTEGER NOT NULL DEFAULT 0,
    output_toks  INTEGER NOT NULL DEFAULT 0,
    updated      REAL NOT NULL
);
-- Where the capture found each token-file key, per agent: names and sources
-- only, never a path or a value. `st ops hooks check` reads it back, because
-- the check's own environment is not the agent's.
CREATE TABLE IF NOT EXISTS token_sources (
    agent    TEXT PRIMARY KEY,
    ts       REAL NOT NULL,
    sources  TEXT NOT NULL          -- JSON, see token_file_sources()
);
-- One row per transcript a capture could not prove masked. The per-agent row
-- above is overwritten by every capture, so a later clean session would erase
-- the only record that an earlier transcript still holds a bare token. A row
-- stays open until THAT transcript is scrubbed again with masking covered, or
-- an operator records that it is gone from disk; nothing expires it by time.
CREATE TABLE IF NOT EXISTS masking_refusals (
    transcript   TEXT PRIMARY KEY,  -- local path, or "session:<id>" with none
    agent        TEXT NOT NULL,
    ts           REAL NOT NULL,
    state        TEXT NOT NULL,     -- refused | unknown (source lookup failed)
    resolved     TEXT,              -- NULL while open; rescrubbed | gone
    resolved_ts  REAL
);
"""


def _db(root: Path) -> sqlite3.Connection:
    p = Path(root) / "stats.sqlite"
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=3)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=2000")
    conn.executescript(_SCHEMA)
    # Migrate pre-detail stores in place (aegis-rcyd): CREATE TABLE IF NOT EXISTS
    # won't add a column to an existing events table. Idempotent — the duplicate-
    # column error just means it's already there.
    for col in ("detail TEXT", "risk TEXT"):
        try:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    return conn


def _agent() -> str:
    # Workers are launched with SHANTY_AGENT in env (compose seam). An unset
    # value is recorded honestly as 'unknown', never guessed from cwd.
    return os.environ.get("SHANTY_AGENT", "unknown")


def _file_of(tool_input: dict) -> str | None:
    for k in ("file_path", "path", "notebook_path"):
        v = tool_input.get(k)
        if isinstance(v, str) and v:
            return v
    return None


# Wrappers that PREFIX the real command. `timeout` and `xargs` take an argument
# of their own, so skipping the bare word is not enough — see _segment_bin.
_WRAPPERS = ("env", "sudo", "command", "nice", "nohup", "time", "exec", "doas")
# Wrappers that take operands of their own before the real command. `timeout`
# takes a DURATION (and -k takes one too), so a fixed skip count gets
# `timeout -k 5 30 yupana …` wrong — it lands on `5`. Durations are skipped by
# SHAPE instead.
_DURATION_WRAPPERS = ("timeout",)
_FLAG_WRAPPERS = ("xargs", "stdbuf")
_DURATION = re.compile(r"^[0-9]+(\.[0-9]+)?[smhd]?$")
# Leaders that are NAVIGATION, not work. A command is almost never `cd` FOR the
# cd — it is `cd somewhere && <the thing you actually ran>`.
_NAVIGATION = ("cd", "pushd", "popd", "source", ".", "true", ":")
_SEGMENT_SPLIT = ("&&", "||", ";", "|", "&")

_SCRUB_TAIL_BYTES = 1024 * 1024
# THE HEADER FORM IS NOT THE ONLY FORM, AND THE JSON ONE IS THE DANGEROUS ONE
# (aegis-nbworj, wu 2026-09-11). This matched `Authorization: Bearer <tok>` and
# could NOT match `"Authorization": "Bearer <tok>"` — a quote sits between the
# colon and `Bearer`, so `\s*` never reaches it. That JSON shape is exactly how
# `.mcp.json` stores auth, across 24 crew clones, so a `cat`/`rg` of the kit
# recorded a live credential in the clear AND the scrubber reported ZERO
# redactions: a silent miss, which is worse than a loud one.
#
# Two shapes beyond wu's report also leaked and are covered here: compact JSON
# (`"Authorization":"Bearer …"`, no space) and single quotes. And the one that
# matters most in practice — transcripts are JSONL, so captured file content
# arrives with ESCAPED quotes (`\"Authorization\": \"Bearer …`), which is the
# literal byte shape this has to match to protect a real transcript.
#
# Group semantics are load-bearing and unchanged: group(1) is echoed verbatim
# and group(2) is masked at EQUAL LENGTH, which is what preserves byte offsets,
# JSONL validity and the inode a running harness holds open. The token class
# excludes quotes, so group(2) stops at the closing quote on its own.
_BEARER_OUTPUT = re.compile(
    rb"""(?i)((?:\\?["'])?authorization(?:\\?["'])?\s*:\s*(?:\\?["'])?\s*bearer\s+)"""
    rb"""([a-z0-9._~+/=-]{24,})"""
)


def _strip_heredocs(cmd: str) -> str:
    """Drop heredoc BODIES, keeping the command line that introduced them.

    A heredoc body is DATA — a commit message, a bead comment, a config file.
    shlex has no idea, so it tokenises the prose as bare words, and a message
    that merely MENTIONS `systemctl restart foo` then classifies as a restart.
    That is the aegis-0214 hazard read backwards: there, prose was executed;
    here, prose is measured. Both come from the same place — a body is not a
    command, and only the delimiter says where it ends."""
    if "<<" in cmd:
        out, lines, i = [], cmd.split("\n"), 0
        while i < len(lines):
            line = lines[i]
            out.append(line)
            m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
            i += 1
            if m:
                delim = m.group(1)
                while i < len(lines) and lines[i].strip() != delim:
                    i += 1
                i += 1               # consume the closing delimiter too
        return "\n".join(out)
    return cmd


def _segments(cmd: str) -> list[list[str]]:
    """A shell command split into its pipeline/list segments, tokenised.

    Only the structure `_bash_bin` needs — not a shell parser. shlex keeps quoted
    strings whole, so a `;` inside quotes does not split (which a naive
    `cmd.split(';')` would get wrong)."""
    cmd = _strip_heredocs(cmd)
    try:
        import shlex
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        toks = list(lexer)
    except ValueError:
        toks = cmd.split()
    out: list[list[str]] = [[]]
    for t in toks:
        if t in _SEGMENT_SPLIT:
            out.append([])
        else:
            out[-1].append(t)
    return [s for s in out if s]


def _segment_bin(toks: list[str]) -> str | None:
    """The executable a single segment invokes, past assignments and wrappers."""
    i = 0
    while i < len(toks):
        t = toks[i]
        if "=" in t and not t.startswith(("-", "/")) and t.split("=", 1)[0].isidentifier():
            i += 1                       # leading FOO=bar assignment
            continue
        if t in _WRAPPERS:
            i += 1                       # simple wrapper — the real binary is next
            continue
        if t in _DURATION_WRAPPERS:
            i += 1
            # `timeout [-k DUR] [--flags] DURATION cmd` — flags and durations in
            # any order, then the command. Skipping a fixed count landed on the
            # duration; skipping by shape does not.
            while i < len(toks) and (toks[i].startswith("-")
                                     or _DURATION.match(toks[i])):
                i += 1
            continue
        if t in _FLAG_WRAPPERS:
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                i += 1
            continue
        break
    if i >= len(toks):
        return None
    from os.path import basename
    return basename(toks[i]) or None


def _bash_bin(tool_input: dict) -> str | None:
    """The executable a Bash command actually RAN, so CLI-via-Bash usage (yupana,
    bobbin, bd, git, curl to a service…) is attributable — 'Bash×313' cannot tell
    you whether the crew is reaching for yupana/bobbin (aegis-rcyd Phase 0).

    THIS LOOKS PAST `cd X &&`, AND THAT IS THE WHOLE POINT (aegis-xxae9). The
    first version took the first token of the whole string, so every
    `cd repo && ansible-playbook …` was recorded as `cd`. Measured before the
    fix: `cd` was 6178 of the fleet's Bash rows — the largest bucket by 12x, and
    every one of them was hiding the command that actually ran. A session that
    built and deployed three binaries and restarted two production services
    showed ZERO deploy-shaped commands in the store. An attribution column that
    is blind to the risky half of the fleet's commands cannot support a budget
    that is supposed to be TIGHTER on risk, which is what sent this back here.

    So: split into segments, and return the first one that is not pure
    navigation. `cd /tmp && ls` is an `ls`. A command that really is only
    navigation still reports `cd` — honest, just no longer the default answer.

    Returns None on anything unparseable — the row is still recorded, just
    without a CLI attribution (fail-soft)."""
    cmd = tool_input.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    first = None
    for seg in _segments(cmd):
        b = _segment_bin(seg)
        if b is None:
            continue
        if first is None:
            first = b
        if b not in _NAVIGATION:
            return b
    return first                         # all navigation — say so rather than lie


# --- risk classification (aegis-xxae9) -------------------------------------
#
# WHY AT CAPTURE TIME. The classifier needs the WHOLE command — `ansible-playbook
# --check` is a dry run and must not count, and `ssh host 'systemctl restart x'`
# must. `detail` holds only a basename, so a governor reading it back later
# cannot tell those apart. The hook is the one place the full text exists, so the
# verdict is computed here and stored beside the row.
#
# CONSERVATIVE BY CONSTRUCTION. Under-counting is the bug this exists to fix, but
# OVER-counting is what gets a budget switched off — a governor that trips on
# `git status` is noise, and noise is uninstalled. So nothing lands here on a
# guess: each entry is a subcommand that changes something outside this host, or
# restarts something serving traffic.

_RESTART_VERBS = {"restart", "reload", "start", "stop", "up", "down", "recreate"}
# `mcp__…` tools that ARE the production action, no shell involved.
_RISK_TOOLS = {
    "mcp__homelab__service_restart": "restart",
    "mcp__homelab__container_restart": "restart",
}


def _is_remote(word: str) -> bool:
    """`host:path` — an scp/rsync endpoint on another machine."""
    head = word.split(":", 1)[0]
    return ":" in word and bool(head) and "/" not in head


def _pushes_remote(toks: list[str]) -> bool:
    """Does an scp/rsync call PUSH to a remote destination?

    DIRECTION IS THE WHOLE QUESTION, and getting it wrong is what made this
    over-count: `scp root@host:/opt/svc/data.db ./` is a FETCH — reading a
    production file down to look at it — and the first version counted it as a
    deploy because it only asked whether any argument was remote. Measured
    against the fleet's real history, fetches were a large share of the scp/rsync
    hits. Only the LAST positional (the destination) decides."""
    words = [t for t in toks[1:] if not t.startswith("-")]
    return bool(words) and _is_remote(words[-1])


# ansible invocations that inspect rather than apply. `--check` is a dry run and
# the rest never touch a host at all.
_ANSIBLE_INERT = {"--check", "-C", "--syntax-check", "--list-tasks", "--list-hosts",
                  "--list-tags", "--version", "--help", "-h"}
# Ad-hoc modules that only READ. shell/command/raw are neither — they are
# whatever they were handed, so they recurse.
_ANSIBLE_READ_MODULES = {"setup", "ping", "debug", "slurp", "fetch", "gather_facts"}
_ANSIBLE_PASSTHROUGH_MODULES = {"shell", "command", "raw", "script"}
# ssh flags that consume the NEXT token, so a key path is not mistaken for the
# host and the host is not mistaken for the remote command.
_SSH_ARG_FLAGS = {"-i", "-o", "-p", "-l", "-F", "-E", "-b", "-c", "-D", "-e",
                  "-I", "-J", "-L", "-m", "-O", "-Q", "-R", "-S", "-W", "-w"}


def _opt_value(toks: list[str], flag: str) -> str | None:
    """The value of `--flag value` or `--flag=value`, if present."""
    for i, t in enumerate(toks):
        if t == flag and i + 1 < len(toks):
            return toks[i + 1]
        if t.startswith(flag + "="):
            return t.split("=", 1)[1]
    return None


def _ssh_remote_command(toks: list[str]) -> str | None:
    """The command an `ssh` invocation runs on the far side, or None for a plain
    session/tunnel. Skips flag operands so `ssh -i key host 'cmd'` finds `cmd`."""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in _SSH_ARG_FLAGS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(toks) - 1:
        return None                      # host only (or nothing) — no command
    return " ".join(toks[i + 1:])


def _risk_of_segment(toks: list[str]) -> str | None:
    """The production-risk class of ONE command segment, or None."""
    b = _segment_bin(toks)
    if not b:
        return None
    # Re-find the binary's index so subcommand lookups are relative to it.
    try:
        rest = toks[toks.index(b) + 1:] if b in toks else toks[1:]
    except ValueError:                                    # pragma: no cover
        rest = toks[1:]
    words = [w for w in rest if not w.startswith("-")]
    flags = [w for w in rest if w.startswith("-")]
    sub = words[0] if words else ""

    if b in ("ansible-playbook", "ansible"):
        # --check is a DRY RUN. The session this module was written for ran one
        # deliberately, caught unrelated drift, and stopped — exactly the
        # behaviour a budget must not tax. --syntax-check and --version do not
        # reach a host at all; both showed up as false "deploys" when this only
        # tested for --check.
        if any(f.split("=", 1)[0] in _ANSIBLE_INERT for f in flags):
            return None
        if b == "ansible-playbook":
            return "deploy"
        # AD-HOC ansible is only as risky as the module it runs. `-m shell -a
        # "journalctl -u foo"` is a log read that happens to travel over ansible;
        # counting it as a deploy taxes exactly the diagnostic work an agent
        # should feel free to do. So passthrough modules recurse into their -a.
        mod = _opt_value(rest, "-m") or _opt_value(rest, "--module-name") or "command"
        if mod in _ANSIBLE_READ_MODULES:
            return None
        if mod in _ANSIBLE_PASSTHROUGH_MODULES:
            arg = _opt_value(rest, "-a") or _opt_value(rest, "--args") or ""
            for seg in _segments(arg):
                r = _risk_of_segment(seg)
                if r:
                    return r
            return None
        return "deploy"                  # copy/template/service/systemd/…
    if b == "systemctl":
        # --user units are this host's own agents, not a production service.
        if "--user" in flags:
            return None
        return "restart" if sub in _RESTART_VERBS else None
    if b in ("docker", "podman"):
        if sub == "compose":
            nxt = words[1] if len(words) > 1 else ""
            return "deploy" if nxt in _RESTART_VERBS else None
        return "restart" if sub in _RESTART_VERBS else None
    if b == "kubectl":
        return "deploy" if sub in ("apply", "rollout", "delete", "scale") else None
    if b == "helm":
        return "deploy" if sub in ("upgrade", "install", "rollback", "uninstall") else None
    if b in ("scp", "rsync"):
        return "deploy" if _pushes_remote(toks) else None
    if b == "ssh":
        # `ssh host <cmd>` is whatever <cmd> is. `ssh host` alone is a session.
        # Recursing is what keeps `ssh host 'systemctl restart svc'` honest
        # without taxing `ssh host 'cat /etc/hosts'`.
        remote = _ssh_remote_command(toks)
        if not remote:
            return None
        for seg in _segments(remote):
            r = _risk_of_segment(seg)
            if r:
                return r
        return None
    return None


def _risk_class(tool: str, tool_input: dict) -> str | None:
    """'deploy' | 'restart' | None — is this call a production-class action?

    Labelled rather than counted so a tripped budget can NAME what spent it.
    Never raises: an unclassifiable command is None, and the row still records."""
    try:
        if tool in _RISK_TOOLS:
            return _RISK_TOOLS[tool]
        if tool != "Bash":
            return None
        cmd = tool_input.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        for seg in _segments(cmd):
            r = _risk_of_segment(seg)
            if r:
                return r
        return None
    except Exception:                    # noqa: BLE001 — capture never blocks
        return None


def _transcript_tokens(path: str) -> tuple[int, int]:
    """Sum assistant-message usage over a transcript jsonl. ABSOLUTE totals for
    the session — the tokens table upserts, so re-summing on every stop is
    idempotent, not double-counting. Corrupt lines are skipped (the ev-172
    lesson: one bad record must not dam the readable ones)."""
    inp = out = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            u = (d.get("message") or {}).get("usage") or {}
            inp += int(u.get("input_tokens") or 0)
            out += int(u.get("output_tokens") or 0)
    return inp, out


_TOKEN_FILE_KEYS = ('QUIPU_AUTH_TOKEN_FILE', 'QUIPU_TOKEN_FILE')


def _config_env(root) -> tuple[dict, bool]:
    """The raw [env] table of <root>/shantytown.toml, and whether it was read.

    The capture hook runs as its own process, so the CLI never folded [env]
    into its environment: a token file named only there stayed unmasked in the
    transcript. Read the table directly rather than through config.load, which
    refuses a whole file for one unknown key elsewhere; masking must not depend
    on every other table being valid.
    """
    if root is None:
        return {}, True
    import tomllib
    from .config import config_path
    try:
        data = tomllib.loads(config_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, True
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return {}, False
    table = data.get("env")
    if not isinstance(table, dict):
        return {}, True
    return {k: v for k, v in table.items() if isinstance(v, str)}, True


ENV_SOURCE, CONFIG_SOURCE = "environment", "config [env]"


#: Shorter values are never masked: replacing a misconfigured value such as
#: "yes" would destroy unrelated transcript content rather than protect a secret.
_MIN_BEARER = 16


def _read_token_file(path: Path) -> tuple[str, str]:
    """(state, value) for one token file: ok, missing, unreadable, empty or too-short.

    A readable file with no usable value is a state of its own, not "ok": the
    coverage check once passed an empty file as covered while the value read
    later dropped it, so a refusal closed with the token it should hold unknown.
    """
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "missing", ""
    except (OSError, UnicodeError):
        return "unreadable", ""
    if not value:
        return "empty", ""
    if len(value) < _MIN_BEARER:
        return "too-short", ""
    return "ok", value


def _resolve_masking(root=None) -> tuple[dict, tuple[bytes, ...]]:
    """(sources, values): what masking covers and the values, from ONE read.

    Coverage and the values come from the same read of each file, so a file
    that changes or fails between two reads cannot be judged covered by the
    first and then skipped by the second. Every named file that yields no
    value is listed in sources["files"]; the default ~/.config/quipu/token is
    optional, but one that exists and cannot be read is listed too.
    Values are never rendered: sources holds key names, labels and states only.

    "agent_override" is set when the process QUIPU_AUTH_TOKEN_FILE is a
    per-agent credential, which replaces the shared key in the environment;
    without a shared key in [env] the shared token is then masked nowhere.
    """
    from .crew_credentials import managed_cli_path
    configured, readable = _config_env(root)
    out = {name: [label for label, source in ((ENV_SOURCE, os.environ),
                                               (CONFIG_SOURCE, configured))
                  if (source.get(name) or '').strip()]
           for name in _TOKEN_FILE_KEYS}
    out["config"] = "read" if readable else "unreadable"
    values: list[str] = []
    env_value = os.environ.get("QUIPU_AUTH_TOKEN", "").strip()
    if env_value:
        values.append(env_value)
    seen: dict[Path, tuple[str, str]] = {}

    def read(path: Path) -> tuple[str, str]:
        if path not in seen:
            seen[path] = _read_token_file(path)
            if seen[path][0] == "ok":
                values.append(seen[path][1])
        return seen[path]

    files = []
    for label, source in ((ENV_SOURCE, os.environ), (CONFIG_SOURCE, configured)):
        for name in _TOKEN_FILE_KEYS:
            value = (source.get(name) or '').strip()
            if value:
                state = read(Path(value).expanduser())[0]
                if state != "ok":
                    files.append({"key": name, "source": label, "state": state})
    if read(Path.home() / '.config/quipu/token')[0] == "unreadable":
        files.append({"key": "default token file", "source": "home", "state": "unreadable"})
    out["files"] = files
    agent_file = (os.environ.get("QUIPU_AUTH_TOKEN_FILE") or "").strip()
    out["agent_override"] = bool(agent_file) and managed_cli_path(agent_file)
    return out, tuple(dict.fromkeys(v.encode() for v in values if len(v) >= _MIN_BEARER))


def token_file_sources(root=None) -> dict:
    """{key: [sources]} for both token-file keys, plus what masking cannot cover.

    The values the hook resolves (two keys, two sources) are reported by name
    and source only, so a read-back can prove them without a path or a token
    ever leaving the process. "files" lists each named file that is missing,
    unreadable, empty or too short: its token is not masked, and saying
    nothing would read as covered.
    """
    return _resolve_masking(root)[0]


def _known_quipu_bearers(root=None) -> tuple[bytes, ...]:
    """Return bearer values without ever rendering them in hook output.

    Best effort, for the capture's masking: a file that cannot be read masks
    nothing, and the capture's own coverage check opens the refusal for it.
    Both sources are read: a session can retain the pre-rotation environment
    value while the file already contains its replacement, and either value
    is sensitive transcript content. A deployment-specific token path is named
    through QUIPU_AUTH_TOKEN_FILE (or QUIPU_TOKEN_FILE), not built in.
    """
    return _resolve_masking(root)[1]


class MaskingNotCovered(Exception):
    """Raised with the problem lines when an operation needs every value known."""


def covered_bearers(root=None) -> tuple[bytes, ...]:
    """Every token value, from one validated read; raise MaskingNotCovered on doubt.

    For the operations that close a refusal or clear a transfer: a value
    missing from the set they clean and verify against is a token they would
    pass, so any missing, unreadable, empty or too-short source stops them.
    """
    sources, values = _resolve_masking(root)
    problems = token_file_problems(sources)
    if problems:
        raise MaskingNotCovered(problems)
    if not values:
        raise MaskingNotCovered(["stats capture: no token value could be read; "
                                 "masking UNKNOWN"])
    return values


#: A refusal opened because a transcript scrub did not finish; the gate treats
#: it as refused, since the file may still hold a bare token.
SCRUB_FAILED = "scrub-failed"


TOKEN_FILE_REFUSAL = ("stats capture: REFUSED token-file masking: neither "
                      "QUIPU_AUTH_TOKEN_FILE nor QUIPU_TOKEN_FILE is set in the "
                      "environment or [env]; a token kept in a file is NOT masked")
AGENT_OVERRIDE_REFUSAL = ("stats capture: REFUSED token-file masking: QUIPU_AUTH_TOKEN_FILE "
                          "is this agent's own credential and [env] names no shared token "
                          "file (QUIPU_AUTH_TOKEN_FILE or QUIPU_TOKEN_FILE); the shared "
                          "token is NOT masked")


def token_file_problems(sources) -> list[str]:
    """One line per reason masking cannot cover a token file; [] when covered.

    With no key set anywhere the capture cannot know which file holds a token,
    so it refuses to claim masking, on every firing, rather than leave an
    unmasked transcript in silence. A named file that is missing or unreadable,
    and a per-agent credential with no shared key in [env], are refusals for
    the same reason. Known values (QUIPU_AUTH_TOKEN, ~/.config/quipu/token) and
    bearer-shaped output are still masked. An unreadable config is said too: it
    hides [env] keys the operator set. A record that is not a dict proves nothing.
    """
    if not isinstance(sources, dict):
        return ["stats capture: token-file sources record unreadable; masking UNKNOWN"]
    lines = []
    if sources.get("config") == "unreadable":
        lines.append("stats capture: shantytown.toml unreadable; token files named in "
                     "[env] are NOT masked")
    if not any(sources.get(name) for name in _TOKEN_FILE_KEYS):
        lines.append(TOKEN_FILE_REFUSAL)
    for entry in sources.get("files") or []:
        if not isinstance(entry, dict):
            continue
        lines.append(f"stats capture: REFUSED token-file masking: {entry.get('key')} from "
                     f"{entry.get('source')} names a file that is {entry.get('state')}; "
                     f"the token it should hold is NOT masked")
    if sources.get("agent_override") and CONFIG_SOURCE not in [
            label for name in _TOKEN_FILE_KEYS for label in sources.get(name) or []]:
        lines.append(AGENT_OVERRIDE_REFUSAL)
    return lines


def token_file_notice(sources: dict) -> str:
    """The capture's stderr report: the problem lines joined, "" when covered."""
    return "\n".join(token_file_problems(sources))


def _record_token_sources(conn, agent: str, sources: dict, now: float) -> None:
    conn.execute("INSERT INTO token_sources(agent, ts, sources) VALUES (?,?,?) "
                 "ON CONFLICT(agent) DO UPDATE SET ts=excluded.ts, sources=excluded.sources",
                 (agent, now, json.dumps(sources, sort_keys=True)))


def _transcript_key(payload: dict, agent: str) -> str:
    tp = payload.get("transcript_path")
    if isinstance(tp, str) and tp:
        return os.path.abspath(tp)
    return f"session:{payload.get('session_id') or agent}"


def _record_masking_refusal(conn, key: str, agent: str, state: str, now: float) -> None:
    """Open (or reopen) the refusal for one transcript; never touches another."""
    conn.execute("INSERT INTO masking_refusals(transcript, agent, ts, state) VALUES (?,?,?,?) "
                 "ON CONFLICT(transcript) DO UPDATE SET agent=excluded.agent, ts=excluded.ts, "
                 "state=CASE WHEN masking_refusals.resolved IS NULL "
                 "AND masking_refusals.state='refused' THEN 'refused' ELSE excluded.state END, "
                 "resolved=NULL, resolved_ts=NULL", (key, agent, now, state))


def _resolve_masking_refusal(conn, key: str, how: str, now: float) -> int:
    return conn.execute("UPDATE masking_refusals SET resolved=?, resolved_ts=? "
                        "WHERE transcript=? AND resolved IS NULL", (how, now, key)).rowcount


def open_masking_refusals(root: Path) -> list[dict] | None:
    """Open per-transcript refusals, READ-ONLY; None when the store or table is absent."""
    p = Path(root) / "stats.sqlite"
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        try:
            rows = conn.execute("SELECT transcript, agent, ts, state FROM masking_refusals "
                                "WHERE resolved IS NULL ORDER BY transcript").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return [{"transcript": t, "agent": a, "ts": float(ts), "state": st}
            for t, a, ts, st in rows]


# Where the history scripts keep their copies of a transcript. Each directory
# is the script's own variable when set here, and the root's default beside it:
# a resolve that cleaned only one of them would close a refusal while the
# other still held the token.
_COPY_DIRS = (("raw", "ST_HISTORY_DIR", "history"),
              ("scrubbed", "ST_HISTORY_SCRUBBED_DIR", "history-scrubbed"),
              ("corpus", "ST_HISTORY_CORPUS_DIR", "history-corpus"))


def _copy_dirs(root) -> list[tuple[str, Path]]:
    out = []
    for kind, var, name in _COPY_DIRS:
        value = (os.environ.get(var) or "").strip()
        for d in ([Path(value).expanduser()] if value else []) + (
                [Path(root) / name] if root is not None else []):
            if (kind, d) not in out:
                out.append((kind, d))
    return out


def _is_copy_of(path: Path, key: str) -> bool:
    """Whether an archived, scrubbed or corpus file is a copy of this transcript.

    The capture keeps the transcript's file name; the corpus keeps its stem. A
    key without a path (session:<id>) matches the harness names that carry the
    id: <id>.jsonl, and rollout-...-<id>.jsonl.
    """
    stem = path.stem
    if key.startswith("session:"):
        sid = key[len("session:"):]
        return bool(sid) and (stem == sid or stem.endswith("-" + sid))
    return stem == Path(key).stem


def _walk_files(base: Path):
    """Every file (and symlink) under base, in order; raise on any unread directory.

    Path.rglob skips a subdirectory it cannot list without a word, so a walk
    that missed a copy, or a scan that missed a file, still reported success.
    """
    def fail(err):
        raise err
    for dirpath, dirnames, filenames in os.walk(base, onerror=fail):
        dirnames.sort()
        here = Path(dirpath)
        links = [d for d in dirnames if (here / d).is_symlink()]
        for name in sorted(filenames + links):
            yield here / name


def transcript_copies(root, key: str) -> list[tuple[str, Path]]:
    """Every copy of one transcript under the history directories.

    A directory that exists but cannot be walked, at any depth, raises: an
    unread directory may hold a copy, and a resolve must not close on what it
    could not see.
    """
    found = []
    for kind, d in _copy_dirs(root):
        if not d.exists():
            continue
        if not d.is_dir():
            raise NotADirectoryError(f"{kind} history location is not a directory")
        for f in _walk_files(d):
            if kind != "corpus" and f.suffix != ".jsonl":
                continue
            if _is_copy_of(f, key):
                found.append((kind, f))
    return found


def _assert_masked(path: Path, secrets) -> None:
    data = path.read_bytes()
    if any(secret in data for secret in secrets):
        raise ValueError("a known token survived the scrub")


def clean_transcript_copies(root, key: str, secrets=None) -> list[str]:
    """Clean every copy of one transcript BEFORE its refusal closes; raise on doubt.

    The source was scrubbed in place at equal length, so the capture's
    grown-only copy skipped it and the archived copy kept the token; the history
    scrubber matches token shapes, not values, so it passed the token on into
    the scrubbed and corpus copies the sync sends (the review finding). Here an
    archived raw copy is scrubbed in place with the known values, because it
    may be the only one left; a scrubbed or corpus copy, and its scrub record,
    is scrubbed (a relocated target included) and then removed, so the next
    scrub and projection rebuild it from the clean archive. Every file is read
    back afterwards. Returns one "<kind>: <name>" line per copy; any error
    propagates and the caller keeps the refusal open. The values come from
    one validated read (covered_bearers), and the same set scrubs and verifies
    every copy: no value is dropped between the check and the cleaning.
    """
    if secrets is None:
        secrets = covered_bearers(root)
    done = []
    for kind, f in transcript_copies(root, key):
        _scrub_transcript(str(f), full=True, root=root, secrets=secrets)
        _assert_masked(f, secrets)
        if kind != "raw":
            f.unlink()
            if kind == "scrubbed":
                f.with_name(f.name + ".scrub-policy").unlink(missing_ok=True)
        done.append(f"{kind}: {f.name}")
    return done


def _open_masking_refusal(conn, key: str) -> bool:
    return conn.execute("SELECT 1 FROM masking_refusals WHERE transcript=? AND resolved IS NULL",
                        (key,)).fetchone() is not None


def token_file_missing(records: dict | None) -> list[str]:
    """Agents with a transcript still open as refused or unknown. A record read
    without that count (built by hand) falls back to its last capture's sources,
    and an unparseable one counts too."""
    def refused(rec):
        if "open_refusals" in rec:
            return rec["open_refusals"] > 0
        return bool(token_file_problems(rec.get("sources")))
    return sorted(agent for agent, rec in (records or {}).items() if refused(rec))


def token_source_lines(records: dict | None) -> list[str]:
    """One line per agent for `st ops hooks check`: key names and sources only."""
    if records is None:
        return ["token-file  no capture has recorded its sources (UNKNOWN)"]
    missing = set(token_file_missing(records))
    lines = []
    for agent, rec in sorted(records.items()):
        src = rec.get("sources") if isinstance(rec.get("sources"), dict) else {}
        said = "; ".join(f"{name}: {', '.join(src.get(name) or []) or 'unset'}"
                         for name in _TOKEN_FILE_KEYS)
        flag = "TOKEN-FILE" if agent in missing else "token-file"
        lines.append(f"{flag:11} {agent}: {said}; config {src.get('config', 'UNKNOWN')}")
        for entry in src.get("files") or []:
            if isinstance(entry, dict):
                lines.append(f"{'':11} {agent}: {entry.get('key')} from {entry.get('source')} "
                             f"names a file that is {entry.get('state')}")
        if agent in missing and src.get("agent_override"):
            lines.append(f"{'':11} {agent}: per-agent credential; [env] names no shared token file")
        if rec.get("open_refusals"):
            lines.append(f"{'':11} {agent}: {rec['open_refusals']} transcript(s) not proven masked; "
                         f"see python -m shantytown.stats masking-resolve --list")
    return lines


def recorded_token_sources(root: Path) -> dict[str, dict] | None:
    """{agent: {"ts", "sources"}} as the capture last saw them, READ-ONLY.

    None when no store or no table: no capture has recorded anything, which is
    UNKNOWN, not a missing key.
    """
    p = Path(root) / "stats.sqlite"
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        try:
            rows = conn.execute("SELECT agent, ts, sources FROM token_sources").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    out = {}
    for agent, ts, raw in rows:
        try:
            out[agent] = {"ts": float(ts), "sources": json.loads(raw)}
        except (TypeError, ValueError):
            out[agent] = {"ts": float(ts or 0), "sources": None}
    # The per-agent row is only the last capture; what a check may pass on is
    # whether any transcript of the agent is still open. A store without the
    # table proves nothing for any agent, so each one counts as open.
    refusals = open_masking_refusals(root)
    for rec in out.values():
        rec["open_refusals"] = 1 if refusals is None else 0
    for row in refusals or []:
        rec = out.setdefault(row["agent"], {"ts": row["ts"], "sources": None, "open_refusals": 0})
        rec["open_refusals"] = rec.get("open_refusals", 0) + 1
    return out


def _mask(length: int) -> bytes:
    marker = b"[REDACTED]"
    return (marker + b"*" * length)[:length]


def _redact_bearer_output(data: bytes, root=None, secrets=None) -> tuple[bytes, int]:
    """Redact credential-shaped OUTPUT while preserving every byte offset."""
    count = 0
    for secret in _known_quipu_bearers(root) if secrets is None else secrets:
        hits = data.count(secret)
        if hits:
            data = data.replace(secret, _mask(len(secret)))
            count += hits

    def redact_match(match: re.Match[bytes]) -> bytes:
        nonlocal count
        count += 1
        return match.group(1) + _mask(len(match.group(2)))

    return _BEARER_OUTPUT.sub(redact_match, data), count


def _scrub_transcript(path: str, *, full: bool = False, root=None, secrets=None) -> int:
    """Scrub a transcript in place; PostToolUse tails, Stop checks all of it.

    Equal-length replacement preserves JSONL validity, offsets, and the inode a
    still-running harness may have open. PostToolUse is synchronous, so its most
    recent tool result is in the tail; Stop is the full-file backstop.
    """
    with open(path, "r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if secrets is None:
            secrets = _known_quipu_bearers(root)
        overlap = max((len(v) for v in secrets), default=256)
        start = 0 if full else max(0, size - _SCRUB_TAIL_BYTES - overlap)
        fh.seek(start)
        before = fh.read()
        after, count = _redact_bearer_output(before, root, secrets)
        if count:
            fh.seek(start)
            fh.write(after)
            fh.flush()
        return count


def _safe_scrub_transcript(path: object, *, full: bool = False, root=None) -> bool:
    """Best-effort wrapper preserving capture's fail-open hook contract.
    True only when the scrub ran to the end."""
    if not isinstance(path, str) or not os.path.isfile(path):
        return False
    try:
        count = _scrub_transcript(path, full=full, root=root)
        if count:
            print(f"stats capture: redacted {count} credential occurrence(s)",
                  file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001 — observer must never block a tool
        print(f"stats capture: transcript scrub failed: {type(exc).__name__}",
              file=sys.stderr)
        return False


def _scrub_failed(conn, payload, agent, now) -> None:
    try:
        _record_masking_refusal(conn, _transcript_key(payload, agent), agent, SCRUB_FAILED, now)
        conn.commit()
    except Exception:
        print("stats capture: masking refusal record UNKNOWN", file=sys.stderr)


def _close_after_cleanup(root, conn, key: str, now: float, transcript=None) -> None:
    """Close a local refusal after cleaning copies with the currently known values.

    The values are read once here and that one set verifies the transcript
    and cleans its copies: the coverage check at the start of the firing is an
    earlier read, and a file that turned empty or unreadable since then must
    keep the refusal open, not close it with that value unchecked.
    """
    try:
        if not _open_masking_refusal(conn, key):
            return
        secrets = covered_bearers(root)
        if transcript is not None:
            _assert_masked(Path(transcript), secrets)
        clean_transcript_copies(root, key, secrets)
        _resolve_masking_refusal(conn, key, "rescrubbed", now)
    except Exception as exc:  # noqa: BLE001 -- the refusal stays open
        print(f"stats capture: copies of a refused transcript not cleaned "
              f"({type(exc).__name__}); its refusal stays open", file=sys.stderr)


def capture(root: Path, payload: dict) -> None:
    """One hook firing -> at most one events row (+ a tokens upsert on stop)."""
    now = time.time()
    agent = _agent()
    session = payload.get("session_id") or ""
    hook = payload.get("hook_event_name") or ""
    if agent and agent != "unknown" and session:
        try:
            from .owned_work import OwnedWork
            OwnedWork(root).heartbeat(agent, now=now)
            from .owned_work_graph import publish
            from .quipu_provenance import hook_session
            with hook_session(session):
                publish(root, agents={agent}, only_if_changed=True)
        except Exception:
            print("liveness heartbeat UNKNOWN", file=sys.stderr)
    conn = _db(root)
    try:
        # Masking is proven for this firing only when the lookup ran and named
        # no problem; anything else opens a refusal on THIS transcript.
        covered = False
        try:
            key = _transcript_key(payload, agent)
            try:
                sources = token_file_sources(root)
                notice = token_file_notice(sources)
                if notice:
                    print(notice, file=sys.stderr)
                covered = not notice
                _record_token_sources(conn, agent, sources, now)
                state = "refused"
            except Exception:
                print("stats capture: token-file sources UNKNOWN", file=sys.stderr)
                state = "unknown"
            if not covered:
                _record_masking_refusal(conn, key, agent, state, now)
            conn.commit()
        except Exception:
            print("stats capture: masking refusal record UNKNOWN", file=sys.stderr)
        from . import task_order
        capture_ok = True
        try:
            task_order.capture(conn, payload, now, agent)
        except Exception:
            capture_ok = False
            # Optional ordering evidence must never suppress legacy statistics.
            # Do not print exception values: hook input may contain credentials.
            try:
                task_order.capture_fault(conn, payload, now, agent)
            except Exception:
                pass
        # End state and latency per call ID; the events row below has neither.
        try:
            from . import tool_outcomes
            tool_outcomes.capture(conn, payload, now, agent)
        except Exception:
            # Optional outcome evidence must never alter legacy statistics.
            pass
        # Native transcript cells retain their own exact call IDs. Shell hook
        # payloads can lose process status; recording UNKNOWN is deliberate.
        try:
            from . import native_trace
            native_trace.capture(conn, payload, agent)
        except Exception:
            # Optional trace observation must never alter tool/cost outcomes.
            pass
        if hook == "Stop":
            try:
                from . import spec_observation
                spec_observation.observe(root, agent, payload)
            except Exception:
                # Missing/partial native receiver evidence stays UNKNOWN.
                # Never print private payloads or let diagnostics alter a Stop.
                pass
        if hook in ("PreToolUse", "PostToolUseFailure"):
            conn.commit()
            _publish_task_order(root, conn, payload, agent, capture_ok)
            return
        if hook == "PostToolUse" or payload.get("tool_name"):
            # Inspect RESULT CONTENT, not command text. The five motivating
            # leaks were stdout shaped like `token present: yes<bearer>`; a
            # command-text guard would have caught zero of them (aegis-02k5sq).
            tp = payload.get("transcript_path")
            if (not _safe_scrub_transcript(tp, root=root)
                    and isinstance(tp, str) and os.path.isfile(tp)):
                # A scrub that did not finish proves nothing about this file,
                # covered or not: the bare token may still be in it.
                _scrub_failed(conn, payload, agent, now)
            ti = payload.get("tool_input") or {}
            tool = payload.get("tool_name") or "?"
            # `detail` holds the invoked binary for Bash, so CLI-via-Bash usage
            # (yupana/bobbin/bd/git/…) is attributable, not just "Bash×N"
            # (aegis-rcyd Phase 0). `file` stays the edited/read path — keeping
            # the file-touch metrics clean.
            conn.execute(
                "INSERT INTO events(ts, agent, kind, tool, file, skill, session,"
                " detail, risk) VALUES (?,?,?,?,?,?,?,?,?)",
                (now, agent, "tool", tool, _file_of(ti),
                 ti.get("skill") if tool == "Skill" else None, session,
                 _bash_bin(ti) if tool == "Bash" else None,
                 _risk_class(tool, ti)),
            )
        else:  # Stop (or anything stop-shaped): record the stop + token totals
            conn.execute(
                "INSERT INTO events(ts, agent, kind, session) VALUES (?,?,?,?)",
                (now, agent, "stop", session),
            )
            tp = payload.get("transcript_path")
            if tp and os.path.isfile(tp):
                # Only a full scrub with masking covered proves the whole file;
                # a tail scrub leaves an earlier bare token where it was. A full
                # scrub that failed opens a refusal even when masking is covered.
                if not _safe_scrub_transcript(tp, full=True, root=root):
                    _scrub_failed(conn, payload, agent, now)
                elif covered:
                    _close_after_cleanup(root, conn, _transcript_key(payload, agent), now, tp)
                inp, out = _transcript_tokens(tp)
                conn.execute(
                    "INSERT INTO tokens(session, agent, input_toks, output_toks,"
                    " updated) VALUES (?,?,?,?,?) ON CONFLICT(session) DO UPDATE"
                    " SET input_toks=excluded.input_toks,"
                    " output_toks=excluded.output_toks, updated=excluded.updated",
                    (session, agent, inp, out, now),
                )
        conn.commit()
        _publish_task_order(root, conn, payload, agent, capture_ok)
    finally:
        conn.close()
    _maybe_export(root, agent)



def _publish_task_order(root, conn, payload, agent, capture_ok):
    from .ephemeral import is_ephemeral_name
    if not is_ephemeral_name(agent):
        return
    from . import task_order_projection as projection
    try:
        projection.publish(root, conn, payload, agent, capture_ok=capture_ok)
    except Exception:
        # A publication fault cannot undo committed evidence or expose payloads.
        # Invalidate an older cut if possible; otherwise it expires in five seconds.
        try:
            projection.invalidate(root, agent)
        except Exception:
            pass
        print("task-order projection UNKNOWN", file=sys.stderr)


def last_activity(root: Path, *, kind: str | None = None,
                  until: float | None = None) -> dict[str, float] | None:
    """{agent: newest event ts} from the store, READ-ONLY. None when there is no
    store or it cannot be read: "no evidence of activity" is not "idle", and a
    caller must be able to tell the two apart (aegis-68j0ys, the firing layer).
    An optional kind restricts evidence to that event, such as an actual Stop, and
    `until` ignores anything newer, such as an event whose hooks may still be running.
    """
    p = Path(root) / "stats.sqlite"
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        try:
            where = [("kind=?", kind)] * (kind is not None) + [("ts<=?", until)] * (until is not None)
            sql = "SELECT agent, MAX(ts) FROM events"
            if where:
                sql += " WHERE " + " AND ".join(clause for clause, _ in where)
            rows = conn.execute(sql + " GROUP BY agent", [v for _, v in where]).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return {a: float(t) for a, t in rows if a and t is not None}

# --- optional export -------------------------------------------------------

def _maybe_export(root: Path, agent: str) -> None:
    """Push per-agent aggregates to a Prometheus pushgateway IFF configured.
    ST_STATS_PUSHGATEWAY=http://[user:pass@]host[:port] — nothing set, nothing
    sent, no import-time side effects: 'export cleanly absent when not
    configured' is an acceptance line, not a nice-to-have."""
    url = os.environ.get("ST_STATS_PUSHGATEWAY", "").strip()
    if not url:
        return
    conn = _db(root)
    try:
        ev, files = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT file) FROM events WHERE agent=?",
            (agent,)).fetchone()
        inp, out = conn.execute(
            "SELECT COALESCE(SUM(input_toks),0), COALESCE(SUM(output_toks),0)"
            " FROM tokens WHERE agent=?", (agent,)).fetchone()
    finally:
        conn.close()
    body = (
        f"# TYPE st_events_total gauge\nst_events_total {ev}\n"
        f"# TYPE st_files_touched gauge\nst_files_touched {files}\n"
        f"# TYPE st_tokens_input_total gauge\nst_tokens_input_total {inp}\n"
        f"# TYPE st_tokens_output_total gauge\nst_tokens_output_total {out}\n"
    ).encode()
    from urllib.parse import urlsplit, urlunsplit
    import base64
    parts = urlsplit(url)
    headers = {"Content-Type": "text/plain"}
    netloc = parts.netloc
    if "@" in netloc:  # basic-auth userinfo in the env var
        cred, netloc = netloc.rsplit("@", 1)
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
    push = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", "")) \
        + f"/metrics/job/st_stats/agent/{agent}"
    req = urllib.request.Request(push, data=body, headers=headers, method="PUT")
    urllib.request.urlopen(req, timeout=3).read()


# --- query surface (st agent stats) ---------------------------------------------

def _codex_cwd(path: Path) -> str | None:
    """The workspace Codex records in its session metadata, if readable.

    The path is deliberately read from Codex's record rather than inferred from
    a filename.  Unlike Claude's project directory, Codex's session hierarchy is
    date-based, so its path cannot identify an agent.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    payload = json.loads(line).get("payload") or {}
                except (ValueError, AttributeError):
                    continue
                cwd = payload.get("cwd")
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        pass
    return None


def _claude_project_dir(workspace: str) -> str:
    """Claude Code's on-disk project slug for an absolute workspace path.

    EVERY non-alphanumeric character becomes "-", not only "/" (aegis-zl7jwm).
    Replacing only the slash mapped a workspace like /srv/my_repo/crew/x to a
    directory that does not exist, so every workspace with an underscore read as
    having no transcripts. Measured on disk: 96 project dirs, none containing
    "_", and ~/.cache appearing as "--cache"."""
    return re.sub(r"[^A-Za-z0-9]", "-", workspace)


def session_usage(root: Path, since_h: float = 24.0, home: Path | None = None
                  ) -> dict[str, dict[str, tuple[Usage, int, int]]]:
    """Observed per-agent, per-provider transcript usage in the requested window.

    A tuple is ``(known totals, sessions whose usage is UNKNOWN, known
    sessions)``. UNKNOWN is kept separate from zero: local records exist for
    sessions with no usage snapshot, and rendering those as zero would
    understate consumption exactly when the instrument is incomplete. This
    scans harness-owned stores instead of the hook capture database because
    Codex's Stop payload is not Claude's payload and Codex has no Claude
    consent-file hook.
    """
    try:
        cards = FilesRegistry(Path(root) / "crew").all().exact()
    except (OSError, ValueError, LookupError):
        return {}
    base = Path.home() if home is None else Path(home)
    cutoff = time.time() - since_h * 3600
    out: dict[str, dict[str, tuple[Usage, int, int]]] = {}

    # First resolve the card workspaces once.  Harness selection is a card fact;
    # a Claude transcript under a Codex card's workspace must not be credited to
    # that card merely because the paths happen to agree.
    cards_by_harness: dict[str, dict[str, str]] = defaultdict(dict)
    for card in cards:
        if card.workspace:
            program = for_card(card, root=root)
            cards_by_harness[program.name][str(Path(card.workspace))] = card.name

    def add(agent: str, provider: str, usage: Usage | None) -> None:
        prior, unknown, known = out.setdefault(agent, {}).get(provider, (Usage(), 0, 0))
        if usage is None:
            out[agent][provider] = (prior, unknown + 1, known)
            return
        out[agent][provider] = (Usage(
            prior.input_tokens + usage.input_tokens,
            prior.cached_input_tokens + usage.cached_input_tokens,
            prior.cache_write_input_tokens + usage.cache_write_input_tokens,
            prior.output_tokens + usage.output_tokens,
            prior.reasoning_output_tokens + usage.reasoning_output_tokens,
            prior.total_tokens + usage.total_tokens,
        ), unknown, known + 1)

    claude_cards = cards_by_harness.get("claude", {})
    for path in (base / ".claude" / "projects").glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        # The slug conversion is non-reversible for hyphenated directories, so
        # compare the *encoded* card path instead of attempting to decode it.
        agent = next((name for ws, name in claude_cards.items()
                      if _claude_project_dir(ws) == path.parent.name), None)
        if agent:
            add(agent, "claude", harness_get("claude").read_usage(path))

    codex_cards = cards_by_harness.get("codex", {})
    # Codex agents do NOT write to ~/.codex: their launch receives CODEX_HOME
    # from the settings resolver.  Use that resolver, rather than a second path
    # formula here, because it also owns the per-agent-before-role precedence.
    # A human's default-home transcript is not crew usage and must not leak in.
    from .cli import _default_settings
    resolve_settings = _default_settings(Path(root))
    codex_homes = set()
    for card in cards:
        if for_card(card, root=root).name != "codex":
            continue
        settings = resolve_settings(card)
        if settings:
            codex_homes.add(Path(settings).parent)
    for codex_home in codex_homes:
        for path in (codex_home / "sessions").glob("*/*/*/*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            agent = codex_cards.get(_codex_cwd(path) or "")
            if agent:
                add(agent, "codex", harness_get("codex").read_usage(path))
    return out


def _render_usage(by_provider: dict[str, tuple[Usage, int, int]]) -> str:
    """Machine-readable dimensions plus provider-labelled consumption.

    ``usage_in`` is prompt traffic, not merely uncached input. Claude reports
    base, cache-read and cache-creation input as disjoint fields, while Codex's
    input total already contains its cached subset. Normalising here makes
    ``cache_read / usage_in`` the same hit-rate question for both providers.
    """
    bits = []
    usage_in = usage_out = cache_read = known_sessions = 0
    for provider, (usage, unknown, known_count) in sorted(by_provider.items()):
        bit = f"{provider}_tokens={usage.total_tokens}"
        if unknown:
            bit += f" ({unknown} session{'s' if unknown != 1 else ''} unknown)"
        bits.append(bit)
        # The tuple's third member says a zero-valued snapshot was observed;
        # totals alone cannot distinguish that from no known session.
        known_sessions += known_count
        usage_out += usage.output_tokens
        cache_read += usage.cached_input_tokens
        if provider == "claude":
            usage_in += (usage.input_tokens + usage.cached_input_tokens
                         + usage.cache_write_input_tokens)
        else:
            usage_in += usage.input_tokens
    machine = (f" usage_known=1 usage_in={usage_in} usage_out={usage_out}"
               f" cache_read={cache_read}" if known_sessions else "")
    human = " usage=" + ", ".join(bits) if bits else ""
    return machine + human

def stats_report(root: Path, agent: str | None = None, since_h: float = 24.0,
                 out=sys.stdout) -> int:
    """The default `st agent stats` answer: per-agent activity, files, skills,
    and provider-labelled transcript consumption from local sources."""
    p = Path(root) / "stats.sqlite"
    observed = session_usage(root, since_h=since_h)
    if agent:
        observed = {agent: observed[agent]} if agent in observed else {}
    if not p.is_file():
        # Transcript consumption is a separate, harness-owned local source.  It
        # remains useful before the Claude-only activity hook has ever fired;
        # refusing to show it would make Codex consumption disappear behind an
        # unrelated empty SQLite file.
        if observed:
            print(f"st agent stats — last {since_h:g}h", file=out)
            for ag in sorted(observed):
                print(f"  {ag:<14} events=? files=? stops=? tokens=? (no capture store)"
                      f"{_render_usage(observed[ag])}", file=out)
            return 0
        print("st agent stats — no capture store yet (.shanty/stats.sqlite absent).\n"
              "The capture hook writes it on the first tool call after the\n"
              "hooks are wired (settings PostToolUse/Stop).", file=out)
        return 1
    cutoff = time.time() - since_h * 3600
    conn = _db(root)
    try:
        where, args = ("AND agent=?", [agent]) if agent else ("", [])
        rows = conn.execute(
            f"SELECT agent, COUNT(*), COUNT(DISTINCT file),"
            f" SUM(kind='stop') FROM events WHERE ts>? {where}"
            f" GROUP BY agent ORDER BY 2 DESC", [cutoff] + args).fetchall()
        row_by_agent = {row[0]: row for row in rows}
        print(f"st agent stats — last {since_h:g}h", file=out)
        if not rows and not observed:
            print("  (no activity captured in the window)", file=out)
        measured = 0
        for ag in sorted(set(row_by_agent) | set(observed)):
            _, ev, files, stops = row_by_agent.get(ag, (ag, 0, 0, 0))
            # BOUNDED BY THE SAME WINDOW AS THE EVENTS BESIDE IT (aegis-u5u98).
            # This query had NO time filter while the events query had one, so
            # the line read `st agent stats — last 24h` and printed ALL-TIME token
            # totals next to 24h event counts. That is what turned a total,
            # fleet-wide, 12-day capture outage into something that looked like
            # a per-agent quirk: the only agents showing tokens were the four
            # with rows left over from the last day the Stop path ever fired,
            # and the bug report reasonably went hunting for what made those
            # four special. Nothing did. The window did.
            n, inp, outt = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(input_toks),0),"
                " COALESCE(SUM(output_toks),0)"
                " FROM tokens WHERE agent=? AND updated>?", (ag, cutoff)).fetchone()
            measured += n
            # NO ROW IS NOT A ZERO, and this is the whole reason the outage was
            # invisible for twelve days. `tokens_out=0` is a MEASUREMENT — it
            # says this agent ran and produced nothing — and it renders
            # identically to "nothing has ever recorded a token for this agent".
            # One invites a shrug, the other is a broken pipeline. Same rule
            # `roles --check` follows with `hooks: ?`, and `crew --governor`
            # with `?/?/?`: never print a word you did not measure.
            toks = (f"tokens_in={inp} tokens_out={outt}" if n
                    else "tokens=? (none captured)")
            print(f"  {ag:<14} events={ev:<6} files={files:<4} stops={stops:<4}"
                  f" {toks}{_render_usage(observed.get(ag, {}))}", file=out)
        if rows and not measured:
            # THE TELL. Every agent reading `tokens=?` is a fleet-wide fault,
            # not twenty independent gaps, and it has exactly one cause worth
            # naming: tokens are written ONLY on the Stop branch of `capture`,
            # so if nothing registers that hook nothing can ever record one.
            # Without this line the reader sees twenty question marks and no
            # sentence telling them it is one thing and where to look.
            print("  ⚠ NO TOKENS CAPTURED FOR ANY AGENT in this window. Tokens are"
                  " recorded only on the Stop hook; events (above) come from"
                  " PostToolUse and prove the store itself is healthy. Check that"
                  " `shantytown.stats capture` is registered on Stop —"
                  " `st ops doctor` reports it.", file=out)
        sk = conn.execute(
            f"SELECT skill, COUNT(*) FROM events WHERE skill IS NOT NULL"
            f" AND ts>? {where} GROUP BY skill ORDER BY 2 DESC LIMIT 10",
            [cutoff] + args).fetchall()
        if sk:
            print("  skills: " + ", ".join(f"{s}×{n}" for s, n in sk), file=out)
        tools = conn.execute(
            f"SELECT tool, COUNT(*) FROM events WHERE kind='tool' AND ts>?"
            f" {where} GROUP BY tool ORDER BY 2 DESC LIMIT 8",
            [cutoff] + args).fetchall()
        if tools:
            print("  tools:  " + ", ".join(f"{t}×{n}" for t, n in tools), file=out)
        # CLI-via-Bash attribution (aegis-rcyd): which binaries the crew reached
        # for — the leverage signal 'Bash×N' hides (yupana/bobbin/bd/git/curl…).
        cli = conn.execute(
            f"SELECT detail, COUNT(*) FROM events WHERE kind='tool'"
            f" AND tool='Bash' AND detail IS NOT NULL AND ts>? {where}"
            f" GROUP BY detail ORDER BY 2 DESC LIMIT 10",
            [cutoff] + args).fetchall()
        if cli:
            print("  cli:    " + ", ".join(f"{c}×{n}" for c, n in cli), file=out)
    finally:
        conn.close()
    return 0


def stats_files(root: Path, agent: str, since_h: float = 24.0,
                out=sys.stdout) -> int:
    conn = _db(root)
    try:
        rows = conn.execute(
            "SELECT file, COUNT(*) FROM events WHERE agent=? AND file IS NOT"
            " NULL AND ts>? GROUP BY file ORDER BY 2 DESC LIMIT 50",
            (agent, time.time() - since_h * 3600)).fetchall()
    finally:
        conn.close()
    print(f"files touched by {agent} (last {since_h:g}h):", file=out)
    for f, n in rows:
        print(f"  {n:>4}  {f}", file=out)
    if not rows:
        print("  (none captured)", file=out)
    return 0


# --- hook entry ------------------------------------------------------------

def main(argv=None) -> int:
    """`python -m shantytown.stats capture --root <shanty>` — the hook entry.
    THIS FUNCTION MUST NEVER RETURN NONZERO from the capture path. The except
    below is not lazy error handling; it is the fail-open contract (constraint
    #1 of aegis-5lwl): a broken stats layer must be invisible to the tool call
    it observes. Diagnostics go to stderr, which Claude Code surfaces in
    hook-error output without failing the call on exit 0."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args[:1] == ["masking-refusals"]:
        return _masking_refusals_main(args[1:])
    if args[:1] == ["masking-resolve"]:
        return _masking_resolve_main(args[1:])
    try:
        import argparse
        ap = argparse.ArgumentParser(prog="shantytown.stats")
        ap.add_argument("cmd", choices=["capture"])
        ap.add_argument("--root", required=True)
        try:
            a = ap.parse_args(argv)
        except SystemExit:
            # argparse exits 2 on malformed arguments, which blocks PreToolUse.
            # It already printed a diagnostic (or help); do not capture anything.
            return 0
        payload = json.load(sys.stdin)
        try:
            capture(Path(a.root), payload)
        finally:
            from .context_hint import tool_feedback
            tool_feedback(Path(a.root), _agent(), payload)
    except Exception as e:  # noqa: BLE001 — the contract IS the breadth
        print(f"stats capture (fail-open, tool call unaffected): "
              f"{type(e).__name__}: {e}", file=sys.stderr)
    return 0


def _scan_for_known_tokens(root, dirs, snapshot: Path | None = None) -> int:
    """0 when no known token value is in any file under dirs, 1 on a hit, 2 unproven.

    The last check before a transfer, on the bytes that would leave: a copy a
    resolve could not reach (another directory, a race with a running scrub)
    still holds the value, and only the value finds it, since the token has no
    shape the history scrubber knows. Without masking covered here the values
    are not all known, so a clean scan would prove nothing; the values come
    from one validated read, and a file or directory that cannot be read
    raises, which the caller turns into UNKNOWN.
    """
    try:
        secrets = covered_bearers(root)
    except MaskingNotCovered as e:
        for line in e.args[0]:
            print(line.replace("stats capture:", "masking UNKNOWN: cannot scan:"))
        return 2
    # Neither Stop nor manual cleanup can reconstruct the original credentials
    # from the ledger. Even a closed row must exclude rebuilt and stale copies.
    conn = sqlite3.connect((Path(root) / "stats.sqlite").as_uri() + "?mode=ro", uri=True)
    try:
        excluded = [key for key, in conn.execute("SELECT transcript FROM masking_refusals")]
    finally:
        conn.close()
    hits = []
    for d in dirs:
        base = Path(d)
        if not base.is_dir():
            print("masking UNKNOWN: a directory to scan is missing")
            return 2
        for f in _walk_files(base):
            if f.is_symlink() or not f.is_file():
                raise ValueError("cannot verify a non-regular corpus entry")
            relative = f.relative_to(base)
            if any(_is_copy_of(f, key) for key in excluded):
                if base != snapshot:
                    print(f"masking REFUSED: previously refused transcript in {relative}")
                    return 1
                f.unlink()
                continue
            data = f.read_bytes()
            if any(secret in data for secret in secrets):
                hits.append(str(relative))
    for name in hits:
        print(f"masking REFUSED: a known token is in {name}")
    return 1 if hits else 0


def _masking_refusals_main(argv) -> int:
    """`python -m shantytown.stats masking-refusals [--root <shanty>] [--scan <dir>]...`.

    With --snapshot, check one private copy and exclude past refusals there.

    The gate a transcript-derived transfer off the host asks first: exit 0 when
    no transcript is open as refused, scrub-failed or unknown, at least one
    capture has recorded its sources and, with --scan, no file under each named
    directory holds a known token value; 1 naming each agent with a refused
    transcript or each file with a token; 2 when nothing proves it either way
    (no store, no rows, a failed source lookup, masking not covered for the
    scan). The opposite of capture's contract on purpose: here every doubt
    stops the transfer.
    """
    try:
        import argparse
        ap = argparse.ArgumentParser(prog="shantytown.stats masking-refusals")
        ap.add_argument("--root")
        ap.add_argument("--scan", action="append", default=[])
        ap.add_argument("--snapshot", type=Path)
        a = ap.parse_args(argv)
        if a.snapshot is not None:
            import shutil
            if len(a.scan) != 1 or a.snapshot.resolve().is_relative_to(Path(a.scan[0]).resolve()):
                ap.error("--snapshot needs one scan directory and a separate new destination")
            # Freeze the projection before reading the ledger. Never follow
            # links into live files or reuse a snapshot from an earlier run.
            shutil.copytree(a.scan[0], a.snapshot, symlinks=True)
            a.scan = [a.snapshot]
        from .deployment import resolve_root
        root = resolve_root(a.root)[0]
        records = recorded_token_sources(root)
        refusals = open_masking_refusals(root)
        # An empty table is what a plain `st stats` leaves: no capture has
        # proven anything, and a gate that passed on it would pass on nothing.
        if not records or refusals is None:
            print("masking UNKNOWN: no capture has recorded its token-file sources")
            return 2
        refused = sorted({r["agent"] for r in refusals if r["state"] == "refused"})
        failed = sorted({r["agent"] for r in refusals if r["state"] == SCRUB_FAILED})
        unknown = sorted({r["agent"] for r in refusals
                          if r["state"] not in ("refused", SCRUB_FAILED)})
        for agent in refused:
            print(f"masking REFUSED for {agent}")
        for agent in failed:
            print(f"masking REFUSED for {agent}: a transcript scrub failed")
        for agent in unknown:
            print(f"masking UNKNOWN for {agent}: its token-file source lookup failed")
        if refused or failed:
            return 1
        if unknown:
            return 2
        return _scan_for_known_tokens(root, a.scan, a.snapshot) if a.scan else 0
    except SystemExit:
        return 2
    except Exception as e:  # noqa: BLE001 -- any doubt stops the transfer
        print(f"masking UNKNOWN: {type(e).__name__}")
        return 2


def _masking_resolve_main(argv) -> int:
    """`python -m shantytown.stats masking-resolve (--list | --transcript <path>) [--root]`.

    Closes ONE open refusal, for an agent that may no longer exist to fire a
    Stop of its own, and only when this process proves masking covered: the
    token values are what every copy is cleaned of. A transcript still on disk
    is scrubbed again in full; one gone from disk is recorded as gone. Either
    way its archived, scrubbed and corpus copies are cleaned first (see
    clean_transcript_copies). Closure never restores export eligibility because
    the original sources may differ from those known here. Only the named
    transcript can be closed. Exit 0 closed, 1 refused or nothing
    open, 2 error (the refusal stays open).
    """
    try:
        import argparse
        ap = argparse.ArgumentParser(prog="shantytown.stats masking-resolve")
        ap.add_argument("--root")
        g = ap.add_mutually_exclusive_group(required=True)
        g.add_argument("--list", action="store_true")
        g.add_argument("--transcript")
        a = ap.parse_args(argv)
        from .deployment import resolve_root
        root = resolve_root(a.root)[0]
        if a.list:
            rows = open_masking_refusals(root)
            if rows is None:
                print("masking UNKNOWN: no masking record")
                return 2
            for r in rows:
                print(f"{r['state']:8} {r['agent']}: {r['transcript']}")
            return 0
        key = a.transcript if a.transcript.startswith("session:") else os.path.abspath(a.transcript)
        if not any(r["transcript"] == key for r in open_masking_refusals(root) or []):
            print("masking-resolve: no open refusal for that transcript")
            return 1
        now = time.time()
        try:
            secrets = covered_bearers(root)
        except MaskingNotCovered as e:
            for line in e.args[0]:
                print(line.replace("stats capture:", "masking-resolve:"))
            print("masking-resolve: NOT resolved; masking is not covered here either")
            return 1
        if os.path.exists(key):
            _scrub_transcript(key, full=True, root=root, secrets=secrets)
            _assert_masked(Path(key), secrets)
            how = "rescrubbed"
        else:
            how = "gone"
        for line in clean_transcript_copies(root, key, secrets):
            print(f"masking-resolve: cleaned {line}")
        conn = _db(root)
        try:
            _resolve_masking_refusal(conn, key, how, now)
            conn.commit()
        finally:
            conn.close()
        print(f"masking-resolve: {how}")
        return 0
    except SystemExit:
        return 2
    except Exception as e:  # noqa: BLE001 -- a failed scrub must leave it open
        print(f"masking-resolve: UNKNOWN: {type(e).__name__}")
        return 2


# --- is the capture actually WIRED? (aegis-u5u98) ---------------------------

WIRING_OK, WIRING_BROKEN, WIRING_UNKNOWN = "ok", "BROKEN", "unknown"


def _hook_census(agents, event: str, needle: str):
    """(wired, missing, unknown) — which agents' LIVE consent files register
    `needle` on `event`.

    Factored out of capture_wiring when a SECOND provision-delivered hook needed
    the identical question asked of it (the PreCompact checkpoint, aegis-902vnu).
    The argument for reading the artifact rather than asking the emitter is in
    capture_wiring's docstring and is unchanged; what is new is only that it is
    now asked twice, and asking it twice in two spellings is how one of the two
    answers silently stops meaning what it says.

    UNKNOWN IS NOT OK, in both callers: a workspace we could not read is not a
    workspace that is wired.
    """
    wired, missing, unknown = [], [], []
    for ag in agents:
        ws = getattr(ag, "workspace", None)
        name = getattr(ag, "name", "?")
        if not ws:
            unknown.append(name)
            continue
        path = Path(ws) / ".claude" / "settings.local.json"
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            groups = cfg.get("hooks", {}).get(event) or []
            cmds = [h.get("command", "") for b in groups for h in b.get("hooks", [])]
        except Exception:      # noqa: BLE001 — unreadable is UNKNOWN, never ok
            unknown.append(name)
            continue
        (wired if any(needle in c for c in cmds) else missing).append(name)
    return wired, missing, unknown


def precompact_wiring(agents) -> tuple[str, str]:
    """(verdict, why) — do the agents' LIVE consent files register the
    handoff-before-compaction hook? (aegis-902vnu, the operator 2026-09-03.)

    SAME NON-RETROACTIVITY as capture_wiring, and here it bites harder. The
    population this hook must reach is precisely the LONG-LIVED sessions — the
    ones deep enough to be near a compaction boundary — and those are exactly the
    agents that have not relaunched since the deploy. So the interval where the
    code is right and the fleet is unprotected is not a footnote, it is the
    normal state for hours after landing, and it is invisible from the repo.

    CLAUDE ONLY, by construction: codex has no PreCompact event. A codex card
    counted as `missing` here would be a permanent false alarm about a hook that
    cannot exist, so cards declaring another harness are skipped rather than
    failed — their arm is the pre-handoff nudge and the `st agent cycle` durable gate.
    """
    claude = [ag for ag in agents
              if (getattr(ag, "harness", "claude") or "claude") == "claude"]
    if not claude:
        return WIRING_UNKNOWN, "no claude agents to check"
    wired, missing, unknown = _hook_census(claude, "PreCompact",
                                           "shantytown.precompact")
    if not wired and not missing and not unknown:
        return WIRING_UNKNOWN, "no agent workspaces to check"
    bits = []
    if missing:
        bits.append(
            f"{len(missing)} of {len(wired) + len(missing)} readable claude agents "
            f"have NO PreCompact checkpoint, so a compaction would summarise their "
            f"reasoning away unrecorded: {', '.join(sorted(missing)[:8])}. "
            f"provision writes it at LAUNCH — these pick it up when they next "
            f"relaunch")
    elif wired:
        bits.append(f"all {len(wired)} readable claude agents checkpoint before "
                    f"compaction")
    if unknown:
        bits.append(f"could not read the consent file for {len(unknown)}: "
                    f"{', '.join(sorted(unknown)[:6])}")
    if unknown:
        return WIRING_UNKNOWN, "; ".join(bits)
    if missing:
        return WIRING_BROKEN, bits[0]
    return WIRING_OK, bits[0]


def capture_wiring(agents) -> tuple[str, str]:
    """(verdict, why) — do the agents' LIVE consent files register capture on Stop?

    THIS EXISTS BECAUSE THE FIX IS NOT RETROACTIVE, and saying so in a commit
    message helps nobody at 3am. `provision._with_capture_hook` writes the
    registration on every launch, so a corrected st only reaches an agent when
    that agent RELAUNCHES. Between the deploy and the relaunch, the code is right
    and the fleet still captures nothing — and that interval is indistinguishable,
    from `st agent stats` alone, from the bug not being fixed.

    So this reads the ARTIFACT EACH AGENT IS ACTUALLY RUNNING WITH rather than
    asking the emitter what it would write. The emitter's answer is already
    guaranteed by its own tests; the question a human has at 3am is "has it
    reached anybody yet", and only the on-disk consent file answers that.

    UNKNOWN IS NOT OK. A workspace we could not read is not a workspace that is
    wired — same rule the hooks leg of `roles --check` follows, and the one this
    module's own report now follows for a token count it never measured.
    """
    wired, missing, unknown = _hook_census(agents, "Stop", "shantytown.stats capture")

    if not wired and not missing and not unknown:
        return WIRING_UNKNOWN, "no agent workspaces to check"

    # AN UNKNOWN MUST NOT SWALLOW A BROKEN. The VERDICT stays conservative — a
    # fleet we could not fully read is `?`, never `ok` — but the SENTENCE reports
    # both halves, because they have different remedies and a reader who sees only
    # "could not read 3" learns nothing about the seventeen that are provably not
    # capturing. Letting the weaker finding hide the actionable one is the bug this
    # whole bead is about, one layer up; `roles --check`'s worst-wins verdict is
    # the right rule for a VERDICT and the wrong rule for the line beside it.
    bits = []
    if missing:
        bits.append(
            f"{len(missing)} of {len(wired) + len(missing)} readable agents do NOT "
            f"register `stats capture` on Stop, so they can record no tokens: "
            f"{', '.join(sorted(missing)[:8])}. provision writes it at LAUNCH — "
            f"these pick it up when they next relaunch")
    elif wired:
        bits.append(f"all {len(wired)} readable agents register capture on Stop")
    if unknown:
        bits.append(f"could not read the consent file for {len(unknown)}: "
                    f"{', '.join(sorted(unknown)[:6])}")

    if unknown:
        return WIRING_UNKNOWN, "; ".join(bits)
    if missing:
        return WIRING_BROKEN, bits[0]
    return WIRING_OK, bits[0]


def render_wiring(verdict: str, why: str, label: str = "capture") -> str:
    mark = {WIRING_OK: "✓", WIRING_BROKEN: "✗", WIRING_UNKNOWN: "?"}[verdict]
    return f"  {mark} {label:<9} {why}"


if __name__ == "__main__":
    sys.exit(main())
