"""codex — the Codex CLI half of the harness split, and nothing else.

Everything in this file is a claim about SOMEBODY ELSE'S PROGRAM, which is the
kind of claim this repo has been burned by twice (the unmeasured READY_MARKERS,
the `python` vs `python3` hook interpreter). harness.py's own docstring set the
bar: *"a guess about somebody else's CLI flags is exactly the kind of thing that
looks shipped and has never run"*. So every fact below was READ OUT OF CODEX'S
SOURCE — openai/codex, branch `main`, fetched 2026-08-06 — and the file it came
from is named beside it. There is no codex binary on the host that wrote this,
so source is the strongest evidence available; where source could not answer, we
DO NOT EMIT (see MATCHERS_NOT_EMITTED below) rather than guess.

The four facts this file rests on:

1.  THE CONFIG FILE.  codex has no `--settings <file>` flag. It reads
    `config.toml` out of its home directory, and `$CODEX_HOME` names that
    directory (codex-rs/config/src/lib.rs: `CONFIG_TOML_FILE = "config.toml"`;
    the `--profile` help text in codex-rs/utils/cli/src/shared_options.rs reads
    "Layer $CODEX_HOME/<name>.config.toml on top of the base user config"). So
    the settings artifact for a codex card is a config.toml, and the launch
    "points at it" by exporting CODEX_HOME to its DIRECTORY.

2.  THE HOOKS SCHEMA.  codex takes hooks in `[hooks]`, keyed by event name, and
    the shape is matcher-group-identical to Claude Code's
    (codex-rs/config/src/hook_config.rs):

        HookEventsToml { "PreToolUse" | "SessionStart" | "Stop" | ... :
                         Vec<MatcherGroup> }
        MatcherGroup   { matcher: Option<String>, hooks: Vec<HookHandlerConfig> }
        HookHandlerConfig::Command { type = "command", command: String, ... }

    That is why role_stop_hooks/session_start_hooks live in runtime.py and are
    shared: WHICH events a role needs and WHAT commands they run is
    SHANTYTOWN's decision (it is our own `python -m shantytown.stop_event …`),
    and only the FILE those events are written into is the harness's.

3.  THE STOP CONTRACT IS BLOCKING.  This is the one that changes what codex is
    allowed to be, so it is quoted precisely. codex-rs/hooks/src/events/stop.rs
    parses a Stop hook's stdout for `{"decision":"block","reason":"…"}` (or exit
    code 2 with the reason on stderr) and turns the reason into a
    `HookPromptFragment` continuation prompt — i.e. it REACHES THE MODEL, which
    is exactly the capability docs/adapters.md defines. A `decision:block` with
    a blank reason is rejected as invalid rather than silently swallowed. So
    CodexHarness declares blocking_stop=True and a codex lead/administrator is
    hostable. See harness.CodexHarness.hooks for what that costs if the codex on
    the host is older than the hooks system.

3b. THE WHOLE STOP GROUP RUNS, AND THE REASON LANDS.  Fact 3 is a claim about
    what codex's source PARSES; this is a claim about what the binary on this
    host DOES, and it is the one the lead half rests on. `send` was proven end to
    end long before `drain` was, and drain is where the cost is: a lead with
    seven reports that cannot drain silently swallows every one of their stop
    events while its config looks perfect. st emits send and drain as two hooks
    in ONE Stop group, so the risk was that codex ran the first and stopped, or
    stopped as soon as a hook returned a block decision.

    MEASURED live against codex-cli 0.146.1 (scripts/probe-codex-stop-hooks.sh):
    all three hooks in the group ran; the hook AFTER the one returning
    `{"decision":"block"}` still ran; the reason reached the MODEL (it replied
    with the word the reason asked for); and the block drove a second turn on
    which the whole group ran again — block-once is what terminates that.

    ⚠ ORDER IS NOT GUARANTEED and is NONDETERMINISTIC between runs (2,1,3 then
    1,2,3). Nothing here may depend on send preceding drain. It does not: send
    writes THIS agent's stop event for its lead to collect, drain collects events
    addressed to THIS agent, so the two commute even for an agent that is both a
    lead and a report — which dearing is.

4.  HOOK TRUST.  codex will not run hooks it has no persisted trust record for;
    `--dangerously-bypass-hook-trust` is documented in shared_options.rs as "Run
    enabled hooks without requiring persisted hook trust for this invocation."
    The trust record is a `trusted_hash` in `[hooks.state]`
    (hook_config.rs::HookStateToml) whose hash function we cannot compute from
    outside. Emitting a Stop hook the program then declines to run is the
    declared-but-inert failure this repo exists to not ship — so the launch
    carries the flag. See harness.CodexHarness.launch for why that flag is a
    default here while every other `dangerously-` flag is opt-in per card.

WHAT A CODEX AGENT DOES NOT GET, so nobody has to discover it from a missing
metric: the PostToolUse capture, the untracked-work nudge and the stale guard are
delivered through provision.py's `<ws>/.claude/settings.local.json` rather than
through the emitted settings, deliberately (that file is re-applied on every
launch, so it self-heals — aegis-rcyd). It is Claude Code's file. A codex agent
therefore carries its stop routing and its session-start directive and none of
those three. Named in docs/adapters.md as a gap with a shape, not a TODO.

The TOML writer at the bottom is ours because the package has ZERO dependencies
and the stdlib reads TOML (tomllib) but does not write it.
"""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import json
import re
import threading
import tomllib
from pathlib import Path
from typing import Any

# The env var that names codex's home directory — the directory config.toml
# lives in. This is the whole "how does the launch point at the settings file"
# answer for codex, and it is an ENV EXPORT rather than a flag because codex
# offers no flag (fact 1 above).
HOME_VAR = "CODEX_HOME"
CONFIG_FILE = "config.toml"

# WHAT WE DELIBERATELY DO NOT EMIT, and why it is a constant rather than a
# comment: a matcher is a claim about the host program's TOOL NAMES, and this
# repo has already paid for one matcher that looked specific and fired zero
# times (aegis-ac5x/18e0, the `Bash(pattern)` matcher that was permissions
# syntax). A guard emitted with the wrong program's vocabulary is not a weaker
# guard, it is a guard that never runs WHILE READING AS WIRED.
#
# ⚠️ THIS CONSTANT USED TO BE `("PreToolUse",)` — the whole event — and that
# was correct on the evidence available then and EXPENSIVE once it stopped
# being (aegis-610jv). It meant a codex agent ran with NO bd-store-guard and NO
# crew-only-guard: nothing between it and a `bd doctor` that wedges one of the
# 14 exposed stores (aegis-lmi — gastown is the crater), and nothing between it
# and a `gt up` that puts a live witness on a crew-only host (aegis-bah2). Both
# are ENFORCEMENT on claude, and every card converted to codex silently lost
# them. It blocked the codex expansion outright, which is the cost of a
# not-yet-measured being read as a settled no.
#
# What retired it was a MEASUREMENT, not an argument. scripts/probe-codex-
# pretooluse.sh, live against codex-cli 0.146.1: tool_name is `Bash`, tool_input
# is `{"command": …}` — byte-identical to Claude Code — and matcher "Bash" fired
# while "shell", "exec_command", "unified_exec", "local_shell", "bash" and
# "apply_patch" all stayed silent, so the matcher discriminates and the one
# firing candidate is a result rather than a match-all.
#
# WHAT REMAINS UNMEASURED, and stays unemitted for exactly the original reason:
# the yupana edit guard's `Edit|Write|MultiEdit` and the MCP guard's `mcp__.*`.
# That probe only ever made codex call a SHELL tool, so it observed nothing
# about edit or MCP vocabulary. The six silent candidates are silent about
# shell, not about editing. Measuring those is the same script with a different
# prompt; until somebody runs it, absence of an observation is not an
# observation of absence.
MATCHERS_NOT_EMITTED = ("PreToolUse:Edit|Write|MultiEdit", "PreToolUse:mcp__.*")

# HOW MUCH OF THE PROJECT DOC THE AGENT ACTUALLY GETS, and why this is not a
# tuning knob but a correctness fix (aegis-ovffp).
#
# codex reads AGENTS.md from its cwd and TRUNCATES IT AT `project_doc_max_bytes`,
# whose default is 32 KiB. MEASURED on codex-cli 0.146.1 with `codex debug
# prompt-input`, which renders the model-visible prompt at zero model cost:
#
#     crew rulebook on disk                          65367 B
#     delivered to the model at the default          32690 B   (50% LOST)
#     a canary on the last line                      ABSENT
#     any truncation notice, in the prompt or stderr NONE
#
# It cuts MID-WORD ("`~/gt/aegis` IS NOT TH") and says nothing to anybody. That
# is the failure mode this repo keeps paying for — a thing that reads as wired
# and is half-inert — and it is worse than the stale AGENTS.md that prompted the
# bead, because a stale file is at least a file somebody can diff. Nothing on
# either side of this reports a byte count.
#
# The number is deliberately far above the rulebook rather than snug to it: the
# rulebook GROWS (it grew the day this was measured), and a snug limit means the
# newest rule — the one added because something just went wrong — is the first
# one silently dropped. selfcheck asserts headroom rather than trusting it.
PROJECT_DOC_MAX_BYTES = 262144

# ⚠️ NOT EMITTED, and this one is a MEASUREMENT rather than a caution:
# `project_doc_fallback_filenames = ["CLAUDE.md"]` is real and it works — with
# AGENTS.md absent, codex reads CLAUDE.md in full. But it is consulted ONLY when
# AGENTS.md is ABSENT: measured with a stale AGENTS.md beside a configured
# fallback, the STALE FILE WINS and CLAUDE.md is never read. So it cannot be the
# mechanism that keeps codex and claude on one rulebook — `bd init` regenerates
# AGENTS.md (`--skip-agents` exists precisely because it writes one), and the day
# it does, the fallback goes quiet and the agent is back on the generic file with
# nothing announcing the change. The rulebook is delivered by AGENTS.md being a
# SYMLINK to CLAUDE.md instead: one inode, so there is no second file to drift.
# Emitting a fallback here as "belt and braces" would be decoration — it can
# never fire while the symlink is intact, and it cannot save us when it is not.
FALLBACK_NOT_EMITTED = ("project_doc_fallback_filenames",)


def settings_for_role(role: str, root=None, agent: str | None = None) -> dict:
    """The codex config.toml a role needs, as a dict (render() turns it to TOML).

    The hook COMMANDS are the same ones Claude Code's settings carry — they are
    shantytown's own CLI, not Claude Code's — so they come from the shared
    builders in runtime.py. What differs is the container: no
    `enableAllProjectMcpServers` (a Claude Code key), no `env` block (codex has
    its own `shell_environment_policy`; the launch line already exports
    BOBBIN_ROLE and friends into the process the hooks are re-exec'd from), and
    no matcher-scoped guards (MATCHERS_NOT_EMITTED).

    Call-time import, same one-directional reason as harness.py's: runtime
    imports harness imports codex, never back.

    `project_doc_max_bytes` is a ROOT scalar, not a hook, and it is here rather
    than left to the operator because the thing it fixes is invisible: without it
    the agent is handed half its rulebook and neither the agent nor the operator
    is told (PROJECT_DOC_MAX_BYTES). It merges the same way everything else does —
    merge_one_level takes emitted-wins per key — so an operator who has set their
    own is overridden on `roles set`, which is the same contract the hook events
    already carry and the reason `roles set` exists.

    THE BASH GUARD IS EMITTED HERE (aegis-610jv), from the SAME builder the
    Claude emitter uses, so the two cannot drift into two different matchers for
    one measured fact. It appears only when the deployment configures one
    (SHANTY_BASH_GUARD) — shantytown ships no guard and hardcodes no path — and
    the key is absent entirely rather than empty when it does not, because an
    empty PreToolUse array is a claim of coverage this file cannot back.
    """
    from .runtime import bash_group, role_stop_hooks, session_start_hooks, incident_recall_hooks, operator_capture_hooks
    hooks: dict[str, Any] = {
        "SessionStart": session_start_hooks(),
        "UserPromptSubmit": incident_recall_hooks("codex") + operator_capture_hooks(role, root, agent),
        "Stop": [{"hooks": role_stop_hooks(role, root=root)}],
    }
    # The SAME group Claude gets (runtime.bash_group): the deployment's guard
    # when configured, and yupana's action trace always. Emitted unconditionally
    # now, because there is always something real in it — see the note on
    # `test_NO_deployment_guard_means_NO_PreToolUse_key_at_all`, whose original
    # objection was to an EMPTY array claiming coverage nobody could back.
    hooks["PreToolUse"] = [bash_group(root)]
    return {
        # Root scalars first: TOML puts bare keys before any [table] header, and
        # dumps() emits scalars ahead of children for exactly that reason.
        "project_doc_max_bytes": PROJECT_DOC_MAX_BYTES,
        # Keep the interactive client from independently checking for and
        # swapping a managed binary while role peers share one packages tree.
        # Remote Control has its own updater, so harness.py also normalizes the
        # shared pointer after daemon start (aegis-z50a0z).
        "check_for_update_on_startup": False,
        "hooks": hooks,
    }


def _apply_mcp_approval(config: dict, root=None) -> dict:
    """Set `default_tools_approval_mode = "approve"` on the deployment's servers.

    APPLIED HERE, AFTER THE MERGE, AND NOT EMITTED AS SETTINGS — because
    `merge_one_level` is one level deep and `mcp_servers` is two. Emitting
    `{"mcp_servers": {"homelab": {"default_tools_approval_mode": ...}}}` would
    make the merge replace homelab's WHOLE sub-table, destroying its `command`
    and `args`: every codex worker would lose the server it was being granted
    access to, and the config would still parse. So the key is written into the
    already-merged table, preserving whatever is there.

    A SERVER THAT IS NOT IN THE CONFIG IS SKIPPED, not created. An approval mode
    for a server nobody defined configures nothing and would read, in the file,
    as though that server existed.

    AUTHORITATIVE, NOT ADDITIVE — IT REVOKES TOO (aegis-n549ii). This first
    shipped as add-only, with an early return when the list was empty. Both
    halves made the setting a ONE-WAY RATCHET: removing a server from
    SHANTY_CODEX_MCP_APPROVE left the key it had already written sitting in the
    merged config, so the server stayed pre-approved forever and emptying the
    list revoked nothing at all.

    That fails in the worst available direction. The operator edits the
    deployment setting, `codex_mcp_approve_servers` reads back the new list, and
    every check short of re-rendering the file agrees the narrowing happened —
    while the emitted config is unchanged and the tools stay unattended-callable.
    Measured 2026-09-05 while narrowing homelab from blanket approve to
    annotation-governed: the resolver reported the new list and the re-render
    still carried `homelab ... = "approve"`.

    THE COST, stated because it is real: this key is now ST'S, and an operator's
    hand-set `default_tools_approval_mode` for a server st knows about is removed
    on the next emission. That is the deliberate trade. A grant that cannot be
    withdrawn through the mechanism that made it is not a setting, it is a
    latch — and this one governs whether an agent may call destructive tools
    with nobody watching. Operators express the intent through the deployment
    setting, which is the thing that was built for it.
    """
    from .runtime import codex_mcp_approve_servers
    names = set(codex_mcp_approve_servers(root))
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        return config
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            continue
        if name in names:
            entry["default_tools_approval_mode"] = "approve"
        else:
            # Only the key WE manage. Everything else in the sub-table is the
            # operator's and survives untouched.
            entry.pop("default_tools_approval_mode", None)
    return config


_NOTIFY_MARKER = "# shantytown-notify-sha256: "


def _notify_hash(argv) -> str | None:
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return None
    return hashlib.sha256(json.dumps(argv, ensure_ascii=True).encode()).hexdigest()


def _notify_owner(existing: str) -> str | None:
    markers = [line[len(_NOTIFY_MARKER):] for line in existing.splitlines()
               if line.startswith(_NOTIFY_MARKER)]
    # Ambiguous or damaged ownership is not authority to delete operator data.
    if (existing.startswith(_NOTIFY_MARKER) and len(markers) == 1
            and re.fullmatch(r"[0-9a-f]{64}", markers[0])):
        return markers[0]
    return None


def render(settings: dict, existing: str = "", root=None) -> str:
    """The bytes to write, merging what the operator already had.

    SAME MERGE RULE AS CLAUDE'S (harness.merge_one_level): st replaces the hook
    EVENTS it emits, and every other key — including `[hooks.state]`, which is
    codex's trust ledger and emphatically not ours to rewrite — survives.

    A notify emitted by st carries a per-file ownership fingerprint. When its
    bundle stops emitting it, only that unchanged value is removed. Unmarked
    legacy values and operator edits remain; matching argv alone is not ownership.

    THE COST, stated because it is real and TOML-specific: this is a
    parse-and-re-emit, so an operator's COMMENTS and key ORDER in config.toml do
    not survive a re-emission. JSON had nothing to lose here; TOML does. The
    alternative — a surgical text edit of somebody's TOML — is a parser we would
    have to be right about every time, and being wrong there corrupts the file
    that decides how the agent runs. Losing a comment is recoverable; losing the
    file is not.
    """
    from .harness import merge_one_level
    try:
        current = tomllib.loads(existing) if existing.strip() else {}
    except (ValueError, TypeError):
        # Unparseable existing content is not a merge base. Treat it as empty
        # and let the emission stand: a config we cannot read is a config we
        # cannot honour, and the alternative is refusing to emit hooks at all.
        current = {}
    owned = _notify_owner(existing)
    if "notify" not in settings and owned is not None and _notify_hash(current.get("notify")) == owned:
        current.pop("notify", None)
    merged = _apply_mcp_approval(merge_one_level(current, settings), root)
    emitted = _notify_hash(settings.get("notify"))
    if emitted is not None:
        # A comment keeps ownership local to this artifact without introducing
        # an unknown Codex config key or repeating potentially private argv.
        return _NOTIFY_MARKER + emitted + "\n" + dumps(merged)
    return dumps(merged, existing=existing)


def with_workspace_hooks(existing: str, role: str, root=None, *, agent=None) -> str:
    """Add the launch-time workspace hooks to an existing Codex config.

    These are deliberately not part of :func:`settings_for_role`: role settings
    are emitted only by ``st fleet roles set`` while workspace provisioning runs on
    every launch.  Keeping the transform here also keeps TOML ownership in the
    Codex adapter; provision.py must not learn Codex's serialization format.

    Existing event groups survive.  Only prior copies of the owned commands
    are replaced, making repeated launches idempotent without disturbing stop
    routing, the deployment Bash guard, hook trust state, or operator keys.
    """
    from .runtime import _capture_cmd, _stale_hook, _untracked_hook, incident_recall_hooks

    try:
        cfg = tomllib.loads(existing) if existing.strip() else {}
    except (ValueError, TypeError):
        return existing
    if not isinstance(cfg, dict):
        return existing

    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return existing

    def without(event: str, needle: str) -> list:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            return []
        return [g for g in groups if not any(
            needle in h.get("command", "")
            for h in g.get("hooks", []) if isinstance(h, dict)
        )]

    capture = _capture_cmd(root)
    hooks["PostToolUse"] = without("PostToolUse", "shantytown.stats capture") + [
        {"matcher": ".*", "hooks": [capture]}
    ]
    hooks["PostToolUseFailure"] = without("PostToolUseFailure", "shantytown.stats capture") + [
        {"matcher": ".*", "hooks": [capture]}
    ]
    hooks["Stop"] = without("Stop", "shantytown.stats capture") + [
        {"hooks": [capture]}
    ]

    pre = without("PreToolUse", "shantytown.untracked")
    pre = [g for g in pre if not any(
        "shantytown.stale_guard" in h.get("command", "")
        for h in g.get("hooks", []) if isinstance(h, dict)
    )]
    if role != "administrator":
        pre.append(_untracked_hook(root))
    pre.append(_stale_hook(root))
    pre = [g for g in pre if not any(
        "shantytown.stats capture" in h.get("command", "")
        for h in g.get("hooks", []) if isinstance(h, dict))]
    pre.append({"matcher": ".*", "hooks": [capture]})
    hooks["PreToolUse"] = pre
    prompt = []
    for group in hooks.get("UserPromptSubmit", []):
        commands = [h for h in group.get("hooks", [])
                    if "shantytown.incident_recall" not in h.get("command", "")]
        if commands:
            prompt.append({**group, "hooks": commands})
    from .runtime import notice_prompt_hooks
    hooks["UserPromptSubmit"] = notice_prompt_hooks(prompt + incident_recall_hooks("codex"), agent, root)
    return dumps(cfg, existing=existing)


_locked_homes = threading.local()


@contextmanager
def config_lock(config: Path):
    """Lock the home directory since replacing config.toml changes its inode."""
    import fcntl
    import os
    fd = os.open(config.resolve().parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Provisioning, trust grants and their undo run inside the launch
        # lock. A second flock on a new descriptor would wait on ourselves.
        stat = os.fstat(fd)
        key = (os.getpid(), stat.st_dev, stat.st_ino)
        held = vars(_locked_homes).setdefault("held", set())
        if key in held:
            yield
            return
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)
    finally:
        os.close(fd)


def update_config(config: Path, transform, *, private=False, create=False):
    from .files import write_text_atomic
    with config_lock(config):
        try:
            before = config.read_text()
        except FileNotFoundError:
            if not create:
                raise
            before = None
        after = transform(before or "")
        if after != before or private:
            write_text_atomic(config, after, expected=before, private=private,
                              require_absent=before is None)


def publish_rendered(config: Path, existing: str | None, rendered: str):
    """Role emission can spend time rendering hooks before taking the lock."""
    from .files import write_text_atomic
    with config_lock(config):
        write_text_atomic(config, rendered, expected=existing, require_absent=existing is None)


def trust_projects(existing: str, workspaces) -> str:
    """`existing` config.toml with each workspace recorded as a TRUSTED project.

    WHAT THIS PREVENTS, and it is not a nicety (aegis-wc43h). codex asks
    "Do you trust the contents of this directory?" the FIRST time it opens a
    given (CODEX_HOME, directory) pair, and blocks on a two-option picker whose
    option 2 is `No, quit`. An agent launched into that dialog is NOT running —
    the pane's process is the runtime, so every liveness check that looks at the
    process says it is fine. Then a dispatch types a line into that picker and
    sends Enter, the picker resolves, codex EXITS, and the pane falls back to the
    login shell. From that moment every message routed to the agent is executed
    by bash. Measured end to end on this host: two agents died exactly that way.

    The dialog is shown ONCE per pairing, which is what made it look
    nondeterministic and cost five correctly-refuted hypotheses: it reproduces on
    a FRESH pairing and never again in the same one. So an agent that survives is
    not evidence of a fix, only of having answered already — and any new card, or
    any change of workspace or CODEX_HOME, is armed again.

    Trust is keyed by (home, directory). CODEX_HOME here is per-ROLE while a
    workspace is per-AGENT, so a role's config needs one entry per agent
    workspace and the caller must pass the workspaces of the cards it just wrote.

    RETURNS `existing` UNCHANGED when every workspace has a trust decision. This is
    not an optimisation: render() is a parse-and-re-emit, so it drops an
    operator's comments and key order (see there). Rewriting a file we had
    nothing to add to would spend that cost on every `roles set`.
    """
    wanted = [str(w) for w in workspaces if w]
    if not wanted:
        return existing
    try:
        current = tomllib.loads(existing) if existing.strip() else {}
    except (ValueError, TypeError):
        # Unparseable config: refuse to rewrite it. We would be guessing at the
        # operator's file, and a config we cannot read is one we must not clobber
        # — the same judgement render() makes, in the safer direction, because
        # here there is no emission that has to happen regardless.
        return existing
    projects = current.get("projects")
    if not isinstance(projects, dict):
        projects = {}
    missing = [w for w in wanted
               if not (isinstance(projects.get(w), dict)
                       and "trust_level" in projects[w])]
    if not missing:
        return existing
    merged = dict(projects)
    for w in missing:
        entry = dict(merged[w]) if isinstance(merged.get(w), dict) else {}
        # Only the one key. An operator may have other per-project settings here
        # and they are theirs; this records trust and states nothing else.
        entry["trust_level"] = "trusted"
        merged[w] = entry
    return dumps({**current, "projects": merged}, existing=existing)


def check_switch_workspace(text: str, workspace: str) -> bool:
    """Reject explicit denial and report whether trust is already granted."""
    projects = tomllib.loads(text).get("projects", {})
    entry = projects.get(workspace, {}) if isinstance(projects, dict) else None
    if not isinstance(entry, dict) or entry.get("trust_level", "trusted") != "trusted":
        raise ValueError("refusing to override Codex workspace trust policy")
    return entry.get("trust_level") == "trusted"


def trust_switch_workspace(config: Path, workspace: str, *, rollback=None) -> None:
    """Record only the admitted workspace, respecting explicit operator policy."""
    from .files import write_text_atomic

    with config_lock(config):
        if config.is_symlink():
            raise OSError("Codex config redirected during trust grant")
        before = config.read_text()
        if check_switch_workspace(before, workspace):
            return
        after = trust_projects(before, [workspace])
        if after != before:
            write_text_atomic(config, after, expected=before)
            if rollback is not None:
                rollback.callback(_undo_switch_trust, config, workspace, before, after)
        if not check_switch_workspace(config.read_text(), workspace):
            raise ValueError("could not verify Codex workspace trust")


def _undo_switch_trust(config: Path, workspace: str, before: str, after: str) -> None:
    """Restore the exact file when possible, otherwise undo only our grant."""
    def undo(current):
        if config.is_symlink():
            raise OSError("Codex config redirected during trust rollback")
        if current == after:
            return before
        tomllib.loads(current)  # A malformed rollback target needs operator attention.
        return untrust_projects(current, [workspace])

    update_config(config, undo)


def _role_settings(data: bytes) -> tuple[set[str], str]:
    """Separate job-owned workspace trust from the settings a role needs to reload."""
    from .ephemeral import is_ephemeral_name

    text = data.decode("utf-8")
    config = tomllib.loads(text)
    projects = config.get("projects")
    transient = set()
    if isinstance(projects, dict):
        for key, entry in list(projects.items()):
            path = Path(key)
            if (path.is_absolute() and path.parent.name.endswith("-wt")
                    and is_ephemeral_name(path.name) and isinstance(entry, dict)
                    and entry.get("trust_level") == "trusted"):
                transient.add(key)
                del entry["trust_level"]
                if not entry:
                    del projects[key]
        if transient and not projects:
            del config["projects"]
    return transient, dumps(config, existing=text)


def only_ephemeral_trust_changed(before: bytes, after: bytes) -> bool:
    """Spawn and reap rewrite the shared role config even for unrelated agents."""
    try:
        old_paths, old_settings = _role_settings(before)
        new_paths, new_settings = _role_settings(after)
    except (ValueError, TypeError, RecursionError):
        # An unreadable or unsupported config cannot prove a harmless rewrite.
        return False
    return old_paths != new_paths and old_settings == new_settings


def untrust_projects(existing: str, workspaces) -> str:
    """`existing` with st's trust record for each workspace removed (aegis-e579).

    The inverse of trust_projects, for workspaces that live only as long as one
    ephemeral job. Removes only the `trust_level` key st wrote; an entry that
    holds other operator settings keeps them. Returns `existing` UNCHANGED when
    there is nothing to remove or the file cannot be parsed, for the same reason
    trust_projects does: a config we cannot read is one we must not clobber.
    """
    gone = {str(w) for w in workspaces if w}
    if not gone or not existing.strip():
        return existing
    try:
        current = tomllib.loads(existing)
    except (ValueError, TypeError):
        return existing
    projects = current.get("projects")
    if not isinstance(projects, dict):
        return existing
    merged = dict(projects)
    changed = False
    for w in gone:
        entry = merged.get(w)
        if not isinstance(entry, dict) or entry.get("trust_level") != "trusted":
            continue
        rest = {k: v for k, v in entry.items() if k != "trust_level"}
        if rest:
            merged[w] = rest
        else:
            del merged[w]
        changed = True
    if not changed:
        return existing
    out = dict(current)
    if merged:
        out["projects"] = merged
    else:
        out.pop("projects", None)
    return dumps(out, existing=existing)


def stop_directions(text: str) -> set[str] | None:
    """Which stop directions this config.toml carries — {"send"}, {"send",
    "drain"}, … — or None for CANNOT TELL.

    None is not an empty set, the same contract as the Claude Code reader
    (runtime.stop_directions_in): a file we could not parse is not a file with
    no hooks. Unparseable TOML, or TOML not shaped like settings we emitted,
    both return None.
    """
    try:
        data = tomllib.loads(text)
    except (ValueError, TypeError):
        return None
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or "Stop" not in hooks:
        return None
    found: set[str] = set()
    try:
        for group in hooks["Stop"]:
            for hook in group["hooks"]:
                cmd = hook.get("command", "")
                # Identical rules to the Claude Code reader, deliberately: the
                # unified stop_policy entry PROVIDES drain, and a mode must be
                # its own TOKEN rather than a substring of some path.
                if "shantytown.stop_policy" in cmd:
                    found.add("drain")
                    continue
                if "shantytown.stop_event" not in cmd:
                    continue
                for mode in ("send", "drain"):
                    if mode in cmd.split():
                        found.add(mode)
    except (KeyError, TypeError, AttributeError):
        return None
    return found


def bash_guard(text: str) -> str | None:
    """The Bash guard COMMAND this config.toml carries, or None for none/unreadable.

    Same contract shape as stop_directions above and the same reason for it: a
    file we could not parse is not a file with no guard. The caller renders None
    as CANNOT TELL, never as a pass — reporting "no guard" for a config we failed
    to read would be the false-clear this whole module keeps refusing to emit.

    It reads the MATCHER, not just the presence of a PreToolUse block: a group
    scoped to some other tool name would leave Bash unguarded while a
    presence-only reader called it wired, which is aegis-ac5x's defect wearing
    the checker's uniform.
    """
    from .runtime import BASH_MATCHER, is_trace_command
    try:
        data = tomllib.loads(text)
    except (ValueError, TypeError):
        return None
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return None
    groups = hooks.get("PreToolUse")
    if not isinstance(groups, list):
        # A config with hooks but no PreToolUse is READABLE and carries no
        # guard — that is an observation, so "" rather than None. The caller
        # distinguishes them: "" is a finding, None is a failure to look.
        return "" if "Stop" in hooks or "SessionStart" in hooks else None
    try:
        for group in groups:
            if group.get("matcher") != BASH_MATCHER:
                continue
            for hook in group["hooks"]:
                cmd = hook.get("command", "")
                # yupana's action trace shares this matcher and is NOT a guard:
                # it never denies. Counting it as one would report coverage for
                # a deployment that configured none — the false clear this
                # function's three-state contract exists to refuse.
                if cmd and not is_trace_command(cmd):
                    return cmd
    except (KeyError, TypeError, AttributeError):
        return None
    return ""


# --- the TOML writer -----------------------------------------------------------
# Small on purpose. It emits exactly the shapes settings_for_role produces —
# tables, arrays of tables, and scalar values — and RAISES on anything else
# rather than inventing a syntax for it. A writer that silently mis-encodes a
# value it did not expect would produce a config.toml codex rejects at launch,
# which is a failure a long way from its cause.

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\f": "\\f",
            "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def dumps(data: dict, *, existing: str = "") -> str:
    """A dict -> TOML, retaining proven notify ownership through rewrites."""
    lines: list[str] = []
    _table(data, [], lines)
    rendered = "\n".join(lines).strip("\n") + "\n"
    owned = _notify_owner(existing)
    if owned is not None and _notify_hash(data.get("notify")) == owned:
        rendered = _NOTIFY_MARKER + owned + "\n" + rendered
    return rendered


def _table(table: dict, path: list[str], lines: list[str], *, header: bool = True) -> None:
    """One table's body. `header=False` for a table whose header the caller has
    already written — the ROOT (which has none) and each `[[array]]` element
    (whose header IS the `[[…]]` line, and which would otherwise be declared
    twice: `[[hooks.Stop.hooks]]` followed by `[hooks.Stop.hooks]`, which tomllib
    rejects outright — caught by the round-trip test, which is why the writer's
    output is parsed back rather than eyeballed)."""
    scalars = [(k, v) for k, v in table.items() if not _is_table(v) and not _is_tables(v)]
    children = [(k, v) for k, v in table.items() if _is_table(v)]
    arrays = [(k, v) for k, v in table.items() if _is_tables(v)]
    # A header is emitted for any non-root table that has scalars of its own, or
    # that has nothing at all (an empty table is still a fact the file states).
    if header and path and (scalars or not (children or arrays)):
        lines.append(f"[{'.'.join(path)}]")
    for key, value in scalars:
        lines.append(f"{_key(key)} = {_value(value)}")
    if scalars:
        lines.append("")
    for key, value in children:
        _table(value, path + [_key(key)], lines)
    for key, value in arrays:
        for item in value:
            lines.append(f"[[{'.'.join(path + [_key(key)])}]]")
            _table(item, path + [_key(key)], lines, header=False)
            if lines[-1] != "":
                lines.append("")


def _is_table(v) -> bool:
    return isinstance(v, dict)


def _is_tables(v) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(i, dict) for i in v)


def _key(key: str) -> str:
    return key if _BARE_KEY.match(key) else f'"{_escape(key)}"'


def _value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return f'"{_escape(v)}"'
    if isinstance(v, list):
        return "[" + ", ".join(_value(i) for i in v) + "]"
    raise TypeError(
        f"codex.dumps cannot encode {type(v).__name__} — refusing to guess a TOML "
        f"syntax for it rather than write a config codex will reject at launch."
    )


def _escape(s: str) -> str:
    out = []
    for ch in s:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return "".join(out)
