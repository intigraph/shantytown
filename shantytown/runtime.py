"""runtime — the launcher seam. Claude Code first-class, swappable.

This is the SECOND HALF of the anti-handoff seam (arnold's #5 launch ruling). #5a gave Panes no handoff verb; this gives the launcher no
settings-less code path. The invariant is enforced from BOTH sides:

    Panes cannot express a handoff.  The launcher cannot express a settings-less
    start.  Same invariant, two seams.

WHERE THE WORK SPLITS (arnold, restated):
    Runtime.start(card, pane)  COMPOSES the launch string  ->  this module
    Panes.send(pane, string)   DELIVERS it                 ->  tmux.py
Panes stays runtime-blind; the composition never leaks into it, so a second
runtime (codex/opencode) is a drop-in that composes its own string and declares
its own capabilities.

THE INVARIANT (the whole ruling):
    The composed command ALWAYS carries its settings, or it is NOT COMPOSED AT
    ALL. There is no code path that yields a settings-less launch. The settings
    are what wire the hooks; dropping them is the hookless-zombie handoff bug one
    layer up. So compose() either returns a string that points at its settings
    file, or it RAISES. It never returns a launch without one.

    HOW the string points at them is the harness's, not this module's:
    `--settings <path>` for Claude Code, `CODEX_HOME=<dir>` for codex, and the
    check is Harness.carries_settings rather than a grep for one program's flag.
    Below, "--settings" in a comment means "the settings the launch carries".

HONEST BOUNDARY (say it so nobody over-claims):
    compose() guarantees --settings was REQUESTED (the string provably carried
    it). It does NOT guarantee hooks FIRED — that is GT's unanswerable "did I get
    primed?". `st agent new`'s pane-verify proves the PROCESS is live, not that hooks
    registered. Keep the two claims apart: composition guarantees settings were
    requested; pane-verify guarantees the process came up. A green verify must
    never be read as "hooks registered" — it cannot show that.
"""
from __future__ import annotations
import re
import os
import json
import shutil
import shlex
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

from .deployment import deployment_default
from .protocols import Agent
# canonical_source, not this module's own toplevel: selfcheck already owns the
# "where is the real checkout" question, including the refusal to let a linked
# worktree vouch for itself. selfcheck imports nothing from the package, so this
# is not a cycle.
from .selfcheck import canonical_source


@dataclass(frozen=True)
class HookSpec:
    """What stop/start hooks a runtime can declare. A CAPABILITY declaration, not
    metadata (adapters.md). The one that hurts: a runtime whose stop hook cannot
    reach the MODEL cannot host a lead — the whole lead role is "receive your
    reports' stop events". A program that cannot can host workers only.

    BOTH SHIPPED HARNESSES DECLARE IT (Claude Code, and codex since its hooks
    system — harness.CodexHarness.hooks). The gate is keyed on the CAPABILITY
    and never on a program name, so that stayed a one-line change and the
    refusal path is still exercised, by StoplessRuntime below.

    blocking_stop: can this runtime deliver a message to its agent AT STOP, to the
                   MODEL (not just the user's terminal)? Claude Code's non-blocking
                   stop-hook stdout is discarded; only a blocking hook's `reason`
                   reaches the model. So "notify at stop" is blocking-or-nothing,
                   and that is exactly what a lead needs.
    """
    blocking_stop: bool


# Roles that RECEIVE stop events, so they require blocking_stop delivery. A
# worker does not. adapters.md names the lead; an administrator also absorbs
# risen stop events (tier.route_stop), so it needs the same capability.
_ROLES_NEEDING_STOP = frozenset({"lead", "administrator"})


def needs_stop_delivery(card, catalog=None) -> bool:
    """The gate's question, asked the router's way (aegis-vj3uet PR A): a card
    that can RECEIVE stops must run on a harness that DELIVERS them. One
    predicate (traits.receives_stops) answers both, so the router and the gate
    cannot disagree about who is a recipient. _ROLES_NEEDING_STOP stays as the
    built-in answer and the unresolvable-role fallback, not as a second rule."""
    from .traits import receives_stops
    return receives_stops(card, catalog)


class CapabilityError(RuntimeError):
    """The card's ROLE needs a capability the RUNTIME cannot declare. REFUSE:
    write nothing, launch nothing. The loud refusal IS the point (adapters.md) —
    a lead on a runtime that cannot deliver stop events is a tier that exists on
    paper and absorbs nothing, and that failure is silent, the one kind we do not
    ship."""


class SettingsError(RuntimeError):
    """The role's --settings could not be materialized. REFUSE: launch nothing.
    A launch without --settings is the hookless zombie; if we cannot produce the
    settings, we do not launch a settings-less fallback — we refuse."""


def asks_a_question(rt, screen: str) -> bool:
    """Does `rt` say a BLOCKING picker is up on this screen? (aegis-qxc2)

    Tolerates a runtime that cannot answer. Pane-reading is an OPTIONAL capability
    here — StoplessRuntime implements neither this nor shows_ready_ui — and the two
    consumers are `st crew` and the tend supervisor, so a hard AttributeError would
    crash a watchdog over a runtime that simply reads no panes.

    FALSE HERE MEANS "COULD NOT ASK", AND THAT IS SAFE ONLY BECAUSE OF WHERE IT
    LANDS. Normally collapsing "I could not look" into "there is nothing there" is
    the exact bug this codebase keeps paying for (None is not zero; `?` is not
    idle). It is sound in this one spot: the flag can only ever UPGRADE a `?` to
    `waiting`, so failing to ask leaves the verdict at `?` — the honest
    could-not-tell — instead of inventing one. It can never turn a real
    busy/idle/wedged into something else.
    """
    ask = getattr(rt, "awaiting_answer", None)
    return bool(ask(screen)) if callable(ask) else False


def input_stranded(screen: str) -> bool:
    """Is a body sitting UNSUBMITTED in this pane's input box? (aegis-wcjuz)

    A send is TWO facts and st reported the first as if it were the second: the
    keystrokes reached the pane, and the message was SUBMITTED. On a TUI that
    absorbs a large write as a paste the first is true and the second is false —
    the body sits in the box, the agent never sees it, and the sender is told it
    was delivered. Measured: a 1024-char brief to a lead, holding a GO ruling on
    a live deploy, sat unread while the coordinator believed it was working.

    A MODULE FUNCTION, not a Runtime method, because it must be askable on the
    send path where there is no Runtime in hand — and because the answer comes
    from the harness registry rather than from any one program's chrome.

    TAIL-ONLY, like every other text predicate here: the same string further up
    the pane is an agent that PRINTED it (this repo's own source contains it), not
    an agent holding it. Blank padding is dropped first — a TUI that draws its box
    high and pads below would otherwise push the box out of the window.

    FALSE MEANS "no stranded marker found", which for a program whose signature
    nobody has measured is the same as "cannot tell". That asymmetry is
    deliberate: this can only ever DOWNGRADE a claimed success to an honest
    could-not-tell, never invent one, so failing to know leaves the old behaviour
    exactly as it was.
    """
    from . import harness as harness_mod
    markers = harness_mod.stranded_markers()
    if not markers:
        return False
    lines = screen.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    tail = "\n".join(lines[-ClaudeRuntime._QUESTION_TAIL_LINES:])
    return any(m in tail for m in markers)


def reads_a_question(rt, screen: str):
    """Ask `rt` to READ the picker on this screen, or None if it cannot (w30p2).

    The tolerant twin of asks_a_question, and tolerant for the same reason: pane
    reading is an OPTIONAL runtime capability (StoplessRuntime implements none of
    it), so a hard AttributeError here would crash `st agent ask` over a runtime that
    simply draws no pickers we know how to read.

    NONE IS NOT "NO QUESTION", and unlike asks_a_question that distinction has to
    be carried all the way to the operator. False-because-could-not-ask is safe
    over there because the flag can only UPGRADE a `?` to `waiting`. Here the
    return value IS the answer, so a caller that renders None as "no question"
    tells a coordinator an agent is fine while it sits blocked. Callers print
    "could not read it — attach" instead.
    """
    read = getattr(rt, "read_question", None)
    return read(screen) if callable(read) else None


def auth_expired(rt, screen: str) -> bool:
    """Does `rt` say its LOGIN EXPIRED banner is on this screen? (aegis-arma)

    The auth twin of asks_a_question, with the identical tolerance and the
    identical safety argument: a runtime that reads no panes cannot
    answer, and False-because-could-not-ask is safe ONLY because of where it
    lands — the flag can only ever convert some other verdict INTO `auth-dead`,
    so failing to ask leaves the verdict as it was. It can never manufacture
    auth-death, and it can never hide a busy/wedged agent behind it.
    """
    ask = getattr(rt, "auth_dead", None)
    return bool(ask(screen)) if callable(ask) else False


def limit_reached(rt, screen: str) -> bool:
    """Does `rt` say its MODEL IS OUT OF USAGE BUDGET on this screen?

    The third sibling of asks_a_question and auth_expired, with the identical
    tolerance and the identical safety argument: a runtime that reads no panes
    cannot answer, and False-because-could-not-ask is safe ONLY because of where
    it lands — the flag can only ever convert some other verdict INTO `limited`,
    so failing to ask leaves the verdict exactly as it was. It can never
    manufacture a limit, and it can never hide a busy or wedged agent behind one.
    """
    ask = getattr(rt, "limit_reached", None)
    return bool(ask(screen)) if callable(ask) else False


def safeguard_blocked(rt, plain: str) -> bool:
    """An explicit current provider refusal holds every unattended send path."""
    from .safeguard import current
    return bool(current(plain))


@runtime_checkable
class Runtime(Protocol):
    """An agent runtime does three things (adapters.md). start() is this ruling."""
    name: str
    def start(self, card: Agent, pane: str) -> None: ...   # compose + send
    def hooks(self, card: Agent) -> HookSpec: ...          # capability declaration


def require_capability(program, card: Agent,
                       consequence: str = "Nothing written, nothing launched.",
                       catalog=None) -> None:
    """Refuse a card whose ROLE needs a capability the launched PROGRAM lacks.

    `consequence` is the caller's TRUE statement of what did not happen, appended
    verbatim. It must not overclaim: the gate fires at two sites (aegis-w5l9) and
    each has a different true consequence — the role-set/plan site refuses before
    any registry write ("Nothing written."), the launch site refuses a start of a
    card that may already be on disk ("Nothing launched."). The old single string
    "Nothing written, nothing launched." was false at the launch site, where the
    card had already been written by an earlier `role set`.

    `program` is the object that ACTUALLY runs the agent — the Harness the card
    selects (harness.for_card), not a hardcoded runtime. That distinction is the
    whole of aegis-85ox: the CLI only ever builds ClaudeRuntime (blocking_stop=
    True), so asking `self` rubber-stamped every card while the program that ran
    came from card.harness. Ask the harness and the gate sees what it is gating.

    This is the capability gate adapters.md sketches:
        role 'lead' requires on_report_stop delivery; a harness that does not
        declare blocking stop hooks -> malcolm stays worker, nothing written.
    Keyed on the DECLARED hooks(), never a name (adapters.md:86-87), so a third
    capable program passes without editing here — the declaration is the source of
    truth. Duck-typed on `.hooks()`/`.name`: a Harness satisfies it, and so does a
    self-contained runtime that is its own program (StoplessRuntime, the test double).
    """
    if needs_stop_delivery(card, catalog) and not program.hooks(card).blocking_stop:
        raise CapabilityError(
            f"harness {program.name!r} does not declare blocking stop hooks; "
            f"role {card.role!r} requires stop-event delivery to the model. "
            f"{card.name} stays worker. {consequence}"
        )


# A settings resolver maps a card -> the path to the settings file that wires the
# hooks its ROLE needs. Returns None (or raises) if it cannot be materialized.
# INJECTED, not hardcoded: the actual hook-file CONTENT is emitted by role
# set / #6; #5 owns the launch SEAM and its invariant. The default
# resolver expects the role's settings file to already exist and refuses if not
# — that refusal IS the invariant working (no settings -> no launch).
SettingsResolver = Callable[[Agent], "str | None"]


# The internal entry the emitted Stop hooks call (arnold's #6 ruling). NOT an st
# subcommand — plumbing, so the command-count test never sees it.

# The interpreter RUNNING shantytown, never the bare name "python". Stock Ubuntu
# ships python3 with NO unversioned `python`, so the hardcoded name made EVERY
# emitted Stop hook die with `/bin/sh: 1: python: not found` — found in live use
# on the first real launch of the pilot. The hook failed on every
# turn, which silently killed the whole stop-event route (send/drain, #6): the
# feature looked shipped and had never once run. sys.executable is by
# construction an interpreter that exists and can import shantytown.
# ...BUT "by construction" was an ASSUMPTION, and it is false in the case that
# matters. sys.executable is the interpreter that RAN THE EMITTER, which is only
# the interpreter that can import shantytown when the emitter was invoked through
# the installed entry point. Emit from a source checkout with the system python —
# `python3 -m shantytown.cli role set ...`, which is exactly how one regenerates
# settings while developing — and you bake in `/usr/bin/python3`, which cannot
# import shantytown at all.
#
# MEASURED on the live store, 2026-07-20: lead.settings.json carried
#     /usr/bin/python3 -m shantytown.stop_event send|drain
# and `/usr/bin/python3 -c "import shantytown"` is a ModuleNotFoundError. So the
# lead's hooks were dead — the identical silent outcome as the `python: not found`
# bug above, reintroduced through a different door, in the file the whole
# stop-event route depends on. The comment above asserted the property; nothing
# checked it.
#
# So CHECK it. A hook interpreter that cannot import the package is not a hook.
def _usable(py: str) -> bool:
    """Can this interpreter actually import shantytown? Asked, not assumed."""
    if not py:
        return False
    try:
        # cwd="/" ON PURPOSE. Python prepends the CWD to sys.path for -c, so
        # running this from a source checkout imports the LOCAL shantytown/ dir
        # and every interpreter looks usable — my first version of this check
        # returned True for /usr/bin/python3, which cannot import shantytown at
        # all, because I ran it from the worktree. The emitted hook executes in
        # the AGENT'S workspace, which has no shantytown/, so "/" is the honest
        # model of where it will actually run.
        return subprocess.run([py, "-c", "import shantytown"], cwd="/",
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _hook_interpreter() -> str:
    """The interpreter to bake into emitted Stop hooks.

    Prefers the one running us (correct when invoked via the installed `st`), then
    the interpreter beside the installed console script — which is what a
    dev-shell invocation must fall back to, since the settings it writes are for
    the DEPLOYED agents, not for the shell that happened to emit them.

    RAISES rather than emitting a dead hook: this repo refuses settings-less
    launches for the same reason, and a hook that cannot start is indistinguishable
    from a tier with no hooks at all.
    """
    if _usable(sys.executable):
        return sys.executable
    st = shutil.which("st")
    if st:
        cand = str(Path(st).resolve().parent / "python")
        if _usable(cand):
            return cand
    raise SettingsError(
        "no interpreter available that can import shantytown — refusing to emit a "
        f"Stop hook that cannot run (tried {sys.executable!r} and the interpreter "
        "beside the installed `st`). Install shantytown, or run this through the "
        "installed entry point.")


def _stop_cmd(mode: str, root=None) -> dict:
    """One Stop-hook command, with the store's location BAKED IN.

    stop_event resolves its root as `--root`, else $SHANTY_ROOT, else CWD/.shanty
    — and the launcher runs the agent in ITS OWN WORKSPACE, which has no .shanty.
    So an unrooted hook looked for the registry in e.g.
    ~/gt/beads_aegis/crew/gennaro/.shanty, found nothing, and every stop event
    died unpersisted: `events/` was never even created (measured — four live
    workers, zero events). Baking the absolute root is what makes send/drain
    reach the real store no matter where the agent is launched.
    """
    cmd = f"{_hook_interpreter()} -m shantytown.stop_event {mode}"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"type": "command", "command": cmd}


def _capture_cmd(root=None) -> dict:
    """The PostToolUse metrics-capture command, store location BAKED IN.

    Same rooting reason as _stop_cmd: the agent runs in ITS OWN workspace, which
    has no .shanty, so an unrooted capture would look for the store in the wrong
    place and silently record nothing. Wired at the call site with matcher '.*' —
    EVERY tool, including `mcp__*` (bobbin/homelab/quipu MCP) and Skill, not only
    Bash/Read/Edit/Write — so `st agent stats` can actually measure tool leverage
    (aegis-rcyd Phase 0). Capture is fail-open (stats.main never returns nonzero),
    so a broken stats layer is invisible to the tool call it observes.
    """
    cmd = f"{shlex.quote(_hook_interpreter())} -m shantytown.stats capture"
    if root is not None:
        cmd += f" --root {shlex.quote(str(Path(root).resolve()))}"
    return {"type": "command", "command": cmd}


def _history_cmd(root=None) -> dict | None:
    """The per-agent transcript-capture Stop hook (aegis-xfmon3), or None if this
    checkout cannot be located.

    WHY THIS ONE IS SHANTYTOWN'S AND NOT THE DEPLOYMENT'S. `SHANTY_STOP_CAPTURE`
    already exists for deployment session-capture hooks, and it is the obvious
    slot — but it is a SINGLE value and this deployment has already spent it on
    its quipu session-capture dispatcher. Wiring history there would silently
    displace a live mechanism. And the archive is not a deployment concern
    anyway: `st agent history` is a shantytown command and the capture scripts ship in
    this repo, so shantytown owning the hook is where it already lived.

    IDENTITY IS RESOLVED AT RUN TIME, not baked in. Settings are emitted per
    ROLE (worker/lead/administrator), so there is no per-agent file to bake a
    name into — the hook reads $SHANTY_AGENT, the same launcher-exported
    identity `shantytown.stop_event` reads. (An earlier proposal on the bead
    assumed `--agent <name>` could be baked in at emit time; per-role settings
    are why it cannot.)

    Returns None when the checkout is unknown, rather than emitting a hook with
    a guessed path. Same doctrine as bash_guard_command: no hook at all is
    honest, and a Stop hook that dies on a bad path is indistinguishable from a
    tier with no capture — which is exactly the failure this epic exists to fix.
    """
    src = canonical_source()
    if not src:
        return None
    script = Path(src) / "scripts" / "st-history-stop-hook.sh"
    if not script.is_file():
        return None
    # 30s: the measured cost is 1.8s for one agent (capture + scoped scrub), and
    # the archive grows, so the ceiling is generous rather than tight. It is a
    # ceiling and not a budget — this hook must never be the reason a stop hangs.
    return {"type": "command", "command": str(script), "timeout": 30}


# THE PRESENCE GUARD every rendered yupana line starts with. `|| exit 0` allows
# the call on a host without yupana, but the shell has printed "yupana: command
# not found" by then, and it did so on every tool call. A missing tool now ends
# the line before it is tried. Where yupana exists the rest of the line runs
# unchanged, so a refusal stays a refusal.
#
# The guard also removes the only sign that yupana is missing, so `st ops doctor`
# reports that where the deployment expects it (doctor.yupana_hooks).
#
# One literal, spelled as the tool's own installer spells it: hook comparison
# ignores exactly this text and no other spelling.
YUPANA_PRESENT = "command -v yupana >/dev/null 2>&1 || exit 0; "
# What may follow for the guard to add nothing: a line whose FIRST program is
# yupana, bare or inside the `out=$(VAR=x yupana ...)` capture.
_RUNS_YUPANA = re.compile(r"(?:out=\$\()?(?:[A-Z_][A-Z0-9_]*=[\w./:-]* )*yupana ")


def without_presence_guard(cmd: str) -> str:
    """`cmd` without YUPANA_PRESENT, for COMPARING hook commands only.

    The guard is dropped only in front of a yupana call, where both spellings do
    the same work. In front of anything else it decides whether that other
    command runs at all, so the two stay different commands."""
    rest = cmd.removeprefix(YUPANA_PRESENT)
    return rest if _RUNS_YUPANA.match(rest) else cmd


def runs_yupana(cmd: str) -> bool:
    """Whether this hook command is a yupana call, guarded or not."""
    return bool(_RUNS_YUPANA.match(without_presence_guard(cmd)))


def _yupana_post_tool_cmd() -> dict:
    """The PostToolUse advisory channel, including credential-output hygiene.

    Capture records every tool but deliberately emits no user context. Yupana
    owns the advisory semantics and its per-session stable-cause dedupe, so run
    it beside capture and pass through stdout only after a clean exit. A stale
    binary or crashed hook must remain fail-open and must not leak partial JSON
    into the harness protocol.
    """
    return {
        "type": "command",
        "command": YUPANA_PRESENT + 'out=$(yupana hook post-edit) || exit 0; printf %s "$out"',
        "timeout": 5,
    }


def _yupana_action_outcome_cmd() -> dict:
    """The PostToolUse / PostToolUseFailure ACTION OUTCOME record
    (`yupana hook post-bash`, aegis-368cu.10).

    The counterpart to `_yupana_trace_cmd`'s PreToolUse action record. A
    PreToolUse hook fires BEFORE the command runs and structurally cannot know
    whether it succeeded, so the pre-record alone says what was ATTEMPTED and
    never what happened. The two are joined by the harness's `tool_use_id`,
    which is present on both events and identical across a matched pair.

    RECORD-ONLY, like the trace: never denies, prints nothing, always exits 0.

    WIRED ON BOTH EVENTS, and that is not belt-and-braces — it is how the
    outcome is OBSERVED rather than inferred. Claude Code fires `PostToolUse` on
    success and `PostToolUseFailure` on failure, so the event name IS the
    verdict; `tool_response` carries no exit code, and parsing stderr for the
    word "error" would manufacture a verdict the hook cannot see. Wiring only
    the success event would silently record every failed command as `unknown`,
    which is the shape of a trace that looks complete and describes nothing.

    MATCHED ON `Bash`, not `.*`: only the Bash pre-hook writes an `action`
    record, so an outcome for a Read or an Edit would be permanently unjoinable
    — a row that cannot be matched to anything is noise in the denominator the
    replay ladder counts."""
    return {"type": "command",
            "command": YUPANA_PRESENT + "yupana hook post-bash || exit 0",
            "timeout": 5}


def _untracked_hook(root=None) -> dict:
    """The PreToolUse untracked-work nudge (aegis-fv2zc). The COMMAND lives here
    with the other hook composers — the interpreter and root resolution are this
    module's job — but the only caller is provision._with_untracked_hook, NOT
    claude_settings_for_role: see the note in that function for why the consent
    file is the delivery path and why there must be exactly one.

    Same baked-in --root as _stop_cmd, and for the same measured reason: the
    agent runs in ITS OWN workspace, which has no .shanty, so an unrooted hook
    would resolve a registry that is not there and decide nothing — running,
    wired, and inert.

    MATCHER = the ACTING tools. Read/Grep/Glob are deliberately absent: looking
    around is exactly what an agent between beads SHOULD be doing, and warning it
    for orienting itself would fire the nudge at the one moment an empty hook is
    correct. Bash is in, because `bash` is how most real work on this fleet
    happens.

    Fail-open lives INSIDE the module (untracked.main catches everything and
    exits 0), not in a shell wrapper here — the lesson of aegis-w1nd is that
    laundering somebody else's exit code through `||` is not fail-open, and this
    hook cannot emit a permission decision at all, so no partial output of its
    can ever be read as one.
    """
    cmd = f"{_hook_interpreter()} -m shantytown.untracked"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
            "hooks": [{"type": "command", "command": cmd, "timeout": 15}]}


def _stale_hook(root=None) -> dict:
    """The edit-time staleness advisory (aegis-ib65p decision 5).

    MATCHER IS THE EDITING TOOLS ONLY — deliberately NOT Bash, unlike the
    untracked nudge above. This hook's subject is the tree a file is being
    written into, and it reads that tree from the tool's `file_path`. A Bash
    call has no such path, so including Bash would fire it on every shell
    command with nothing to measure but the cwd — noise on the busiest matcher
    there is, which is how an advisory channel dies.

    SHORT TIMEOUT: two `rev-list --count` calls against LOCAL refs and no fetch
    (see stale_guard's cost constraint). If it ever exceeds this, something is
    wrong and the right outcome is that the edit proceeds unadvised.
    """
    cmd = f"{_hook_interpreter()} -m shantytown.stale_guard"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"matcher": "Edit|Write|MultiEdit|NotebookEdit",
            "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}


def _precompact_hook(root=None) -> dict:
    """The PreCompact checkpoint (aegis-902vnu, the operator 2026-09-03).

    MATCHER-FREE. PreCompact matches on its TRIGGER ("auto"|"manual"), not on a
    tool name, and both triggers want this hook: a `/compact` typed by hand
    destroys the same reasoning an automatic one does. A matcher here would be
    the aegis-ac5x failure in a new event — a registration that looks specific
    and fires half the time.

    DELIVERED VIA PROVISION, not via claude_settings_for_role, for the reason
    _untracked_hook and _stale_hook both record and this deployment has measured
    twice: the consent file is re-applied on EVERY launch and self-heals, while
    --settings is emitted only on `role set` and never reaches a running agent.
    A handoff hook that reaches nobody is the bug it was built to fix.

    TIMEOUT is generous by this codebase's standards because the work is a
    tracker WRITE at a moment that will not come again — but it IS bounded:
    compaction is what stands between the agent and the hard context wall, so a
    hook that hangs here costs the session everything. precompact.main returns 0
    on every path, so an expiry degrades to "compacted without a checkpoint",
    never to a blocked compaction.
    """
    cmd = f"{_hook_interpreter()} -m shantytown.precompact"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"hooks": [{"type": "command", "command": cmd, "timeout": 30}]}


def _policy_cmd(root=None) -> dict:
    """The unified Stop decision, with the store's location BAKED IN (same reason
    as _stop_cmd: the agent runs in its own workspace, which has no .shanty)."""
    cmd = f"{_hook_interpreter()} -m shantytown.stop_policy"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"type": "command", "command": cmd}


def _feed_check_cmd(root=None) -> dict:
    """The administrator's Rule Zero feed-check Stop hook (aegis-hfta). Same shape
    and same baked-in --root as _stop_cmd, so it resolves the real store from the
    admin's own workspace. Fail-open lives inside the module, not here."""
    cmd = f"{_hook_interpreter()} -m shantytown.feed_check"
    if root is not None:
        cmd += f" --root {Path(root).resolve()}"
    return {"type": "command", "command": cmd}


def _query_first_cmd() -> dict:
    """The SessionStart QUERY-FIRST hint (aegis-rcyd adoption fix). Prints the
    query-the-knowledge-graph-before-you-act directive into the model's live
    context at every session start — the same injection mechanism as the
    bobbin-first hint, because a CLAUDE.md line alone did not move quipu-query
    adoption. Static and stateless (no --root: it reads nothing, prints a fixed
    directive that uses the agent's own $QUIPU_SERVER), fail-open in the module."""
    return {"type": "command",
            "command": f"{_hook_interpreter()} -m shantytown.query_first"}


def incident_recall_hooks(harness: str = "claude") -> list[dict]:
    """First task prompt recall complements the static query-first directive.

    SessionStart has no prompt. Both harnesses receive this matcher-free event;
    the module claims once, uses the provisioned MCP URL, and bounds network
    work to two seconds. A missing adapter makes no request.
    """
    return [{"hooks": [{"type": "command",
                        "command": f"{_hook_interpreter()} -m shantytown.incident_recall --harness {harness}",
                        "timeout": 3}]}]


def _resume_brief_cmd(root=None) -> dict:
    """The SessionStart RESUME BRIEF (the operator 2026-09-21). See resume_brief.py.

    FIRST in the SessionStart group, ahead of the query-first directive and the
    work-item briefing, and the order is the message: a session that was just
    cycled must learn THAT before it is told how to research. Read top-down, a
    brief that arrived after two paragraphs of standing advice reads as one more
    piece of standing advice.

    ROOTED, unlike _query_first_cmd, because this one READS STATE — and an
    unrooted hook resolves `cwd/.shanty`, which for an agent launched in its own
    workspace is a store that does not exist. That is aegis-nipg exactly: the
    agent stays up, still works, and one mechanism silently addresses nothing.
    $SHANTY_ROOT is also carried into the agent env as the belt, so a hook that
    outlives a settings rewrite still lands in the right store.

    Prints NOTHING at an ordinary session start, which is almost all of them."""
    cmd = f"{_hook_interpreter()} -m shantytown.resume_brief"
    if root:
        cmd += f" --root {Path(root).resolve()}"
    return {"type": "command", "command": cmd}


def _session_anchor_cmd(root=None) -> dict:
    """The SessionStart ANCHOR (aegis-7edci3). See session_anchor.py.

    Identity, plate, lead and role startup instructions, injected at every
    session start — including after a clear and after a compaction, which fire
    SessionStart too. Before this, 0 of 3 emitted role files ran `st anchor`, so
    a session knew its work only if its dispatch note said so.

    ROOTED for the same reason as _resume_brief_cmd: it reads state, and an
    unrooted hook resolves the agent's own workspace, which has no store. The
    codex builder passes no root; the module then falls back to $SHANTY_ROOT.

    SECOND in the group: after the resume brief (a cycle must learn THAT first),
    ahead of standing advice, because the plate is the instruction."""
    cmd = f"{_hook_interpreter()} -m shantytown.session_anchor"
    if root:
        cmd += f" --root {Path(root).resolve()}"
    return {"type": "command", "command": cmd, "timeout": 15}


def _yupana_brief_cmd() -> dict:
    """The SessionStart WORK-ITEM BRIEFING (`yupana hook session-start`).

    yupana builds this and, until now, nothing ran it. The briefing resolves the
    agent's plate and injects the item's observed ground, the central entities
    around it, similar past work with outcomes, related in-flight items and the
    governed rules in force — measured at macro-F1 0.954 with every retrieval
    source ablation-proven (yupana docs/briefing-retrieval-eval.md). It reached
    zero agents, because SessionStart emitted only the static query-first
    directive.

    That is the shape yupana's own docs call a control believed to be working:
    the CONTEXT consumer of the scope ladder was fully built, evaluated, and
    wired to nobody.

    COMPLEMENTARY TO query_first, not a replacement. That one is a static
    directive telling an agent to ASK the graph; this one hands over what the
    graph already knows about the specific item on the agent's hook. Both are
    emitted; neither makes the other redundant.

    SAME LAUNDERED-EXIT SHAPE AS THE EDIT GUARD, and for the same reason: stdout
    is captured and echoed only on exit 0, so a yupana that is absent, stale or
    crashed contributes nothing rather than a fragment. A SessionStart hook's
    stdout is injected as context, so a partial write from a dying process would
    become part of the agent's briefing."""
    return {"type": "command",
            "command": _YUPANA_BRIEF,
            "timeout": SESSION_START_PARENT_TIMEOUT_SECS}


# THE SESSION-START LADDER (aegis-drywac), the same shape and the same reason as
# the pre-edit one below: yupana cannot see the timeout that kills it, so the
# emitter owns both and asserts the ordering once, at import.
#
# WHY THIS WAS NEEDED. This hook was emitted with a 10s parent and NO child
# budget, so yupana opened its 30s default. Its briefing sources then ran a ~12s
# `/context` past the kill, and because stdout is echoed only on exit 0, the
# agent received NOTHING: a briefing that never once printed in a live session.
#
# WHAT THIS BUYS, BY YUPANA VERSION (measured by dearing and grant, 2026-09-26).
# Up to yupana 0.10.5 the briefing's quipu calls honour only the PER-CALL cap;
# the total is ignored (brief_sources used http_timeout()). This ladder then
# caps each call at 5s, but several slow calls can still add up past the parent.
# With yupana #113 the briefing uses the remaining total budget, starts no call
# once it is spent, and runs `/context` (the slowest) last, so it prints the
# sections that finished. Real hook, TOTAL=1: 0.10.5 took 6.0s, #113 took 1.1s.
# Until that release is installed, the ordering below is necessary, not sufficient.
SESSION_START_PARENT_TIMEOUT_SECS = 10
SESSION_START_TOTAL_BUDGET_SECS = 8
SESSION_START_PER_CALL_SECS = 5

assert (
    SESSION_START_PER_CALL_SECS
    < SESSION_START_TOTAL_BUDGET_SECS
    < SESSION_START_PARENT_TIMEOUT_SECS
), (
    "session-start time ladder must be per-call < total < parent, got "
    f"{SESSION_START_PER_CALL_SECS} < {SESSION_START_TOTAL_BUDGET_SECS} "
    f"< {SESSION_START_PARENT_TIMEOUT_SECS}"
)

_YUPANA_BRIEF = (
    YUPANA_PRESENT + "out=$("
    f"YUPANA_PROJECTION_HTTP_TIMEOUT_SECS={SESSION_START_PER_CALL_SECS} "
    f"YUPANA_PROJECTION_TOTAL_BUDGET_SECS={SESSION_START_TOTAL_BUDGET_SECS} "
    'yupana hook session-start) || exit 0; printf %s "$out"'
)


def _yupana_trace_cmd() -> dict:
    """The PreToolUse:Bash ACTION TRACE (`yupana hook pre-bash`).

    Resolves the command, records an action, and evaluates governed policies.
    Policy decisions travel in the output envelope; a process failure is
    swallowed by the command wrapper.

    Why it matters that this runs: yupana's advise-to-enforce promotion ladder
    is gated on REPLAY over recorded actions — "would this rule have blocked
    anything that actually happened" — and with the hook unwired there were no
    records to replay. The whole enforcement roadmap was stalled on missing
    data, not on missing code.

    Emitted ALONGSIDE any deployment Bash guard rather than instead of it. Both
    match `Bash`; Claude Code runs every matching hook, and a recorder that
    displaced a guard would trade enforcement for bookkeeping."""
    return {"type": "command",
            "command": _YUPANA_TRACE,
            "timeout": 5}


# --- yupana policy guard (first-class, the operator 2026-07-19) ------------------------
# Every shantytown-launched agent runs its edits past yupana's guard: the agent's
# edit tool call IS the change event (yupana FR-30), so yupana answers with a
# blast-radius advisory and MAY deny. Wired here, once, rather than per-agent —
# that is what "first class" means: you cannot launch an unguarded agent by
# forgetting a flag.
#
# THE BINARY IS `yupana`. This line retained the former executable name for
# nine days after the v0.6.0 rename, which is the most expensive kind of
# stale reference: the absent command exits 127, `|| exit 0`
# swallows it, stdout is empty — and EMPTY STDOUT IS ALLOW. The wrapper below is
# built to convert any yupana failure into an allow, so it converted "this
# binary does not exist" into an allow too, silently, on every edit by every
# agent, while every settings file still reported the guard as wired. That is
# the could-not-fail failure class yupana's own docs put third in their incident
# list, introduced by a rename nobody propagated. There is no error to notice:
# the only symptom is that nothing is ever denied. `st ops doctor` now names a
# yupana that is expected and not runnable.
#
# So the guard's liveness cannot be inferred from this file. `yupana hook
# pre-edit` emits a `pre_edit_invoked` record on the metrics spool BEFORE it
# inspects its payload, precisely so "never ran" and "ran and allowed" stop
# looking identical. If you are asking whether the guard is live, read the
# spool; do not read this line.
#
# FAIL OPEN, deliberately and non-negotiably. `|| exit 0` swallows ANY yupana
# failure (absent subcommand, crashed daemon, timeout) into "allow". A guard that
# failed CLOSED would brick every crew agent the moment yupana was down or
# lagging a release — turning a code-intelligence nicety into a fleet outage.
# yupana denies by emitting the block JSON on stdout with exit 0, so a real deny
# is never confused with a failure, and this wrapper cannot swallow it.
# 2026-07-19 (window, kelly): the "yupana never exits 2" contract was
# FALSIFIED IN PRODUCTION and this line hard-blocked the whole fleet. Installed
# The pre-rename 0.1.0 binary implemented only `post-edit`; `hook pre-edit` was a clap USAGE
# error, and clap exits 2 — Claude Code's one blocking code. Every Write/Edit by
# every shantytown worker was refused with:
#   PreToolUse:Write hook error: invalid value 'pre-edit' for '<EVENT>'
# The old fail-open test only ever ran with the binary ABSENT (127), so it stayed
# green through the outage. Fail-open cannot be delegated to someone else's exit
# codes — and, per the rename above, neither can liveness.
#
# The wrapper below launders the exit code WITHOUT the hazard the pinned contract
# warned about: stdout is captured, and it is echoed ONLY when yupana exited 0. A
# crashed or stale yupana therefore contributes exactly nothing to stdout, so no
# partial output can ever be read as a forged permission decision.
# ── The pre-edit guard's TIME LADDER — one constant, all three derived ────────
#
# Three numbers bound this hook and they MUST be ordered
# `per-call < total < parent`. They were previously set in two repositories by
# two people and were incoherent: the emitted parent was 5s while yupana's
# per-call ceiling alone is 10s, so not even ONE query could fit (aegis-wiv6ih).
# That is not a mis-sized budget, it is an incoherent one — there is no middle
# ground to tune toward — and the fix for the orphaned reads it causes does not
# defuse it, because a bound the parent does not respect is not a bound.
#
# WHY THE EMITTER OWNS ALL THREE. yupana cannot see the harness timeout that
# kills it, so it cannot check the ordering; the harness cannot see yupana's
# budget. Only the thing that EMITS the hook can know both, so it sets both and
# asserts the ordering here, once, instead of leaving two repos to agree by
# argument.
#
# WHY THESE VALUES. A pre-edit makes 7-9 SERIAL quipu `/query` calls on the
# live-projection fallback (measured, aegis-h9c0no). The common path is the
# resident daemon, which single-flights them and abandons 0.0% of its reads. So
# the live path is the FALLBACK, and on it we would rather degrade to
# cache-or-fail-open QUICKLY than hang: being killed mid-request leaves quipu
# holding a read it cannot cancel, while choosing to stop does not. Hence a
# small per-call ceiling and a total that binds well before the parent does.
PRE_EDIT_PARENT_TIMEOUT_SECS = 30
PRE_EDIT_TOTAL_BUDGET_SECS = 20
PRE_EDIT_PER_CALL_SECS = 5

# Asserted at IMPORT, not in a test, so an incoherent ladder cannot be emitted
# even once. A test can be skipped, and the thing this prevents is a settings
# file that disables the edit guard fleet-wide.
assert (
    PRE_EDIT_PER_CALL_SECS
    < PRE_EDIT_TOTAL_BUDGET_SECS
    < PRE_EDIT_PARENT_TIMEOUT_SECS
), (
    "pre-edit time ladder must be per-call < total < parent, got "
    f"{PRE_EDIT_PER_CALL_SECS} < {PRE_EDIT_TOTAL_BUDGET_SECS} "
    f"< {PRE_EDIT_PARENT_TIMEOUT_SECS}"
)

# The env assignments ride INSIDE the command substitution rather than wrapping
# it: `VAR=x cmd` is a plain command prefix, so the yupana#20 contract below —
# stdout echoed only on exit 0 — is unchanged.
_YUPANA_GUARD = (
    YUPANA_PRESENT + "out=$("
    f"YUPANA_PROJECTION_HTTP_TIMEOUT_SECS={PRE_EDIT_PER_CALL_SECS} "
    f"YUPANA_PROJECTION_TOTAL_BUDGET_SECS={PRE_EDIT_TOTAL_BUDGET_SECS} "
    'yupana hook pre-edit) || exit 0; printf %s "$out"'
)
EDIT_MATCHER = "Edit|Write|MultiEdit"


def pre_edit_guard_command() -> str:
    """The exact fail-open command every supported edit matcher must carry."""
    return _YUPANA_GUARD


def _guard_hook() -> dict:
    """The edit guard, under the yupana#20 contract.

    The line starts with YUPANA_PRESENT. That prefix is there for SILENCE on a
    host without yupana, not for fail-open, and it never sees yupana's answer:
    once the binary is found, the contract below decides alone.

      - Exit 2 is Claude Code's ONLY blocking channel. The capture launders any
        nonzero exit into an allow, so no yupana crash can hard-block an agent.
      - ALLOW IS SILENCE: allow is exit 0 with EMPTY stdout. The guard must never
        emit permissionDecision:"allow", because that value SUPPRESSES the user's
        own permission prompt — a guard that emitted it would silently downgrade
        every agent's permission posture. The guard only ever SUBTRACTS permission.
        Stdout is therefore captured and echoed only on exit 0: partial output
        from a crashed yupana must never be read as a decision.

    The cost of that contract, stated because it has already been paid once: a
    guard nothing can hard-block is also a guard whose ABSENCE is indistinguishable
    from silence. `st ops doctor` reports a yupana that is expected and not
    runnable; whether the guard RAN is answered by yupana's own
    `pre_edit_invoked` spool record, not by this file.

    DENY is exit 0 + hookSpecificOutput{permissionDecision:"deny", ...}.
    """
    return {
        "matcher": EDIT_MATCHER,
        "hooks": [{
            "type": "command",
            "command": _YUPANA_GUARD,
            "timeout": PRE_EDIT_PARENT_TIMEOUT_SECS,
        }],
    }


def bash_guard_command(root=None) -> str | None:
    """The deployment's PreToolUse Bash guard command, or None for none.

    SHANTY_BASH_GUARD names a command the harness runs before every Bash tool
    call — the extension point for host-policy guards (the aegis deployment
    wires its crew-only guard here: agents on that host must not be able to
    start the OTHER orchestrator's machinery, aegis-if4d/bah2). Shantytown
    itself ships NO guard and hardcodes NO path: which commands are dangerous
    is a property of the DEPLOYMENT, not of the tool, so the value lives in
    [env] in shantytown.toml or the ambient env — the same
    source order as the carried env, and absent both the hook is simply not
    emitted. The guard contract is Claude Code's: exit 2 blocks, anything
    else allows — a guard that fails open is the deployment's job to write.
    """
    return deployment_default(root, "SHANTY_BASH_GUARD")


def codex_mcp_approve_servers(root=None) -> list[str]:
    """MCP servers whose tools a codex worker may call WITHOUT approval.

    THE DEFECT (aegis-h3zyq0). st launches codex workers with
    `approval_policy = never`, and codex judges an MCP tool as
    approval-requiring from its ANNOTATIONS:

        codex-rs/core/src/mcp_tool_call.rs:2335   destructive_hint.unwrap_or(true)
                                                  || open_world_hint.unwrap_or(true)

    Our MCP servers ship no annotations, so under the default `Auto` mode both
    hints default to TRUE and EVERY unannotated tool — read or write — is judged
    to need approval, which under `never` is a flat refusal:

        Error: MCP tool call requires approval, but approval policy is never

    It was never about writes as such. It is about missing annotations, and it
    cost a P1 session: an agent read the refusal as a revoked permission and
    stopped, which is the correct response to the wrong diagnosis.

    Resolution order (mcp_tool_call.rs:1205-1213):
        mcp_servers.<server>.tools.<tool>.approval_mode
          .or(mcp_servers.<server>.default_tools_approval_mode)
          .unwrap_or_default()                       # Auto

    So naming a server here sets `default_tools_approval_mode = "approve"` on it.

    A DEPLOYMENT'S LIST, NOT SHANTYTOWN'S — same contract as SHANTY_BASH_GUARD
    above, and for the same reason: which servers a deployment trusts its agents
    to call unattended is a property of that deployment, not of this tool.
    Absent, nothing is emitted and every worker keeps today's behaviour.

    `writes` is NOT offered as a value here and that is deliberate: it means
    `!read_only_hint.unwrap_or(false)`, so with no annotations it still judges
    everything approval-requiring and would look like a working narrowing while
    changing nothing. The real narrowing is annotations on the servers
    themselves (aegis-n549ii); this key is the interim that unblocks workers.
    """
    raw = deployment_default(root, "SHANTY_CODEX_MCP_APPROVE") or ""
    return [s for s in re.split(r"[,\s]+", raw.strip()) if s]


def mcp_guard_command(root=None) -> str | None:
    """The deployment's PreToolUse MCP guard command, or None for none.

    THE GAP THIS CLOSES (aegis-uy8e8). Hook matchers match TOOL NAMES, and the
    emitted matchers were exactly `Edit|Write|MultiEdit` and `Bash` — verified on
    all three role settings. Nothing matched `mcp__*`, so the ENTIRE MCP surface
    ran unguarded on every role, including genuinely mutating actions: an agent
    whose `systemctl restart X` the deployment's Bash guard refuses could reach
    an MCP service-restart tool and nothing looked at it.

    And the gap WIDENS as the guarded path improves: every tightening of the Bash
    guard pushes traffic to this door, invisibly — the Bash guard's own logs
    record the block as a success, so the safer the guarded path looks, the more
    the unguarded one gets used. That is why this exists as its own extension
    point rather than waiting on any action-governance design.

    SEPARATE from SHANTY_BASH_GUARD on purpose, not folded into it. The two see
    different payload shapes — a Bash guard reads `tool_input.command`, an MCP
    guard reads a tool NAME plus an arbitrary argument object — and a deployment
    may reasonably govern one and not the other. Chaining several guards behind
    one command is the deployment's job (the aegis deployment already does this
    for Bash), not this emitter's.

    Same contract and same silence as bash_guard_command: shantytown ships NO
    guard and hardcodes NO path, because which ACTIONS are dangerous is a
    property of the deployment. Absent the setting, no hook is emitted at all —
    an empty matcher is not a guard, and emitting one would claim coverage this
    module cannot provide.
    """
    return deployment_default(root, "SHANTY_MCP_GUARD")


def stop_capture_command(root=None) -> str | None:
    """The deployment's session-capture Stop hook command, or None for none.

    SHANTY_STOP_CAPTURE names a command appended to every role's Stop hook list —
    the extension point for deployment knowledge-capture hooks (aegis-x84i: that
    deployment wires its canonical session-capture dispatcher here; the harness
    override layer it replaces retires with its surface). Shantytown ships NO
    capture hook and hardcodes NO path: what a deployment captures at session end
    is its own business, so the value lives in [env] in shantytown.toml
    config) or the ambient env — the same source order as SHANTY_BASH_GUARD — and
    absent both, nothing extra is emitted.

    Appended AFTER the role's own stop machinery on purpose: send/drain/haul
    semantics (send-first persistence, Rule Zero feed gate) must be settled before
    a capture hook gets a turn. The hook contract is Claude Code's Stop contract;
    solicitation etiquette (block-once, session markers) is the command's own
    responsibility, not the emitter's.
    """
    return deployment_default(root, "SHANTY_STOP_CAPTURE")


def settings_for_role(role: str, root=None, harness_name: str | None = None, agent: str | None = None) -> dict:
    """The settings file a role needs, IN ITS HARNESS'S FORMAT — the CONTENT
    `role set` emits and `st agent new`'s launch reads via --settings (#6, arnold
    gt-wisp-w4j2af).

    This is now a THIN DISPATCH to harness.get(harness_name).settings(); the Claude
    Code schema below it is claude_settings_for_role, which is what ClaudeHarness
    returns. The indirection is the point of the harness split: the file format and
    the argv that reads it are one decision, and they now live in one class. The
    default is unchanged and is Claude Code, so every existing caller gets exactly
    what it got before.
    """
    from . import harness as harness_mod
    program = harness_mod.get(harness_name)
    if agent is not None and program.name in ("claude", "codex"):
        return program.settings(role, root=root, agent=agent)
    return program.settings(role, root=root)


def role_stop_hooks(role: str, root=None) -> list[dict]:
    """The Stop-hook COMMANDS a role runs — SHANTYTOWN'S decision, not any one
    program's, which is why it is out here rather than inside a harness.

    The split this factoring makes literal: WHICH events a role needs and WHAT
    they run is ours (it is our own `python -m shantytown.stop_event …`); the
    FILE those events are written into, and its schema, is the harness's. Claude
    Code and codex happen to take the same matcher-group shape
    (docs/adapters.md; codex.py fact 2), so both harnesses call this and neither
    restates it — a second copy of the routing table is how a lead comes to send
    on one harness and drain on the other.

    Every non-root role SENDs its own stop up (route_stop -> persist). Every
    DESTINATION (lead, admin) also DRAINs received events into its model. A Stop
    hook does not carry a 'blocking' flag — the DRAIN command BLOCKS by printing
    decision:block, which is exactly why a destination needs a runtime whose stop
    hook can reach the model (the capability gate refuses a lead on one that
    can't). So:
        worker        -> [send]          (send-only; never receives)
        lead          -> [send, haul, drain] (continues own work before reports)
        administrator -> [drain]         (root: receives only; its stop terminates)
    """
    # The transcript archiver, placed immediately after `send` and BEFORE the
    # first command that can BLOCK. Ordering is not cosmetic here: codex stops
    # after the first blocking Stop hook (the same fact that forces haul before
    # drain for a lead, just below), and haul/drain/policy all block. Appended
    # last — the obvious slot, and where the deployment capture hook goes — the
    # archiver would simply never run on codex for any role. Which is the half
    # of the fleet whose transcripts live on tmpfs and are the reason this epic
    # exists.
    #
    # It still goes AFTER `send`, because send-first persistence is the rule
    # that makes a stop legible at all, and it does not block.
    history = _history_cmd(root)

    if role == "keeper":
        from .protocols import Agent
        from .tier import deployment_catalog
        from .traits import receives_stops
        catalog = deployment_catalog(root)
        if catalog is None or "keeper" not in catalog.roles or not receives_stops(
                Agent(name="keeper-emission", role="keeper"), catalog):
            raise ValueError("keeper requires a deployment-declared absorbing role")

    if role == "worker":
        # send FIRST (the stop event persists whatever happens), then the HAUL
        # advance — the self-feed for a worker whose queue is already assigned
        # (anchor closed -> block-with-next; fail-open, self-terminating).
        stop = [_stop_cmd("send", root)]
        if history:
            stop.append(history)
        stop.append(_stop_cmd("haul", root))
    elif role in {"lead", "keeper"}:
        # A Codex lead owns work AND receives reports. Its own active anchor must
        # resume before drain: Codex stops after the first blocking Stop hook, so
        # drain-first can consume the boundary and strand the lead's haul. Claude
        # reaches haul too, but _haul is a no-op for Claude leads.
        stop = [_stop_cmd("send", root)]
        if history:
            stop.append(history)
        stop += [_stop_cmd("haul", root), _stop_cmd("drain", root)]
    elif role == "administrator":
        # ONE decision (docs/stop-policy-spec.md). This was [drain, feed_check] —
        # two commands that could each BLOCK the same stop and neither of which
        # could see the other's verdict, which is what made a documented hibernate
        # policy inert and scraped the same panes three times per turn boundary.
        # stop_policy folds delivery, Rule Zero and hibernate into five ordered
        # ranks and emits exactly one verdict with one reason.
        #
        # The administrator has no `send` to sit behind, and _policy_cmd blocks,
        # so the archiver goes first here — an administrator's own transcripts
        # are no less lost to a reboot than anyone else's.
        stop = ([history] if history else []) + [_policy_cmd(root)]
    else:
        raise ValueError(f"unknown role {role!r}; expected worker/lead/administrator")
    # Deployment session-capture hook (aegis-x84i): emitted ONLY when the
    # deployment configures one — see stop_capture_command. Appended last so
    # the role's own stop machinery (send-first, drain, feed gate) is settled
    # before capture gets a turn.
    capture_cmd = stop_capture_command(root)
    if capture_cmd:
        stop.append({"type": "command", "command": capture_cmd})
    return stop


def builtin_hook_bundles(root=None) -> list:
    """The hooks st emits from CODE that `st ops hooks check` must verify
    (aegis-7edci3). Checked, never rendered through the bundle path: they are
    already in the generator. Each harness gets the command it is actually
    emitted with — claude's is rooted, codex's builder passes no root."""
    from .hook_bundles import Bundle, BundleHook
    return [Bundle(
        name="st-session-anchor", version="1", owner="st", roles=("*",),
        hooks=(BundleHook(event="SessionStart", timeout=15, harnesses=("claude",),
                          command=_session_anchor_cmd(root)["command"]),
               BundleHook(event="SessionStart", timeout=15, harnesses=("codex",),
                          command=_session_anchor_cmd()["command"])),
        source="builtin")]


def session_start_hooks(root=None) -> list[dict]:
    """QUERY-FIRST at session start (aegis-rcyd): inject the "ask the knowledge
    graph before you act" directive into live context, the same way the
    bobbin-first hint works. Every role gets it — query-first is not role-scoped.
    Best-effort, fail-open, blocks nothing.

    Plus the yupana WORK-ITEM BRIEFING (_yupana_brief_cmd), which was built,
    evaluated and wired to nobody. The two are complementary: query_first tells
    an agent to ask the graph, the briefing hands over what the graph already
    knows about the item on its hook.

    MATCHER-FREE, which is what makes it emittable for a harness whose tool
    vocabulary we have not measured.

    Plus the RESUME BRIEF (_resume_brief_cmd), which is what makes a cycle
    survivable in place: the clear command fires SessionStart on its way out, so
    the same event that empties the context is the one that refills the part
    worth keeping. `root` is optional so the codex builder and every existing
    caller keep working unchanged; passing it is what lets the brief find a
    store that is not under the agent's cwd.
    """
    pins = {"type": "command", "timeout": 5,
            "command": f"{_hook_interpreter()} -m shantytown.bobbin_session_pins"}
    return [{"hooks": [_resume_brief_cmd(root), _session_anchor_cmd(root),
                       _query_first_cmd(), _yupana_brief_cmd(), pins]}]


# THE MATCHER, once. Both harnesses emit it and both readers look for it, so a
# typo or a well-meant "improvement" in one of the four places cannot leave a
# guard that is emitted under one name and checked under another — which would
# report a green readback for an unguarded agent. Measured for BOTH programs:
# Claude Code (aegis-ac5x, 2026-07-23) and codex-cli 0.146.1 (aegis-610jv,
# scripts/probe-codex-pretooluse.sh). It is the TOOL NAME, exactly; `Bash(...)`
# is permissions syntax and is invalid here.
BASH_MATCHER = "Bash"


def bash_guard_group(root=None) -> dict | None:
    """The deployment's Bash guard as ONE PreToolUse matcher group, or None.

    SHARED BY BOTH HARNESSES, and that sharing is the whole point (aegis-610jv).
    The matcher `Bash` and the payload field `tool_input.command` were Claude
    Code's vocabulary, so this used to be inlined in the Claude-only builder and
    codex agents ran with no host guard at all — no bd-store-guard between an
    agent and a `bd doctor` that wedges one of the 14 exposed stores, and no
    crew-only-guard between an agent and `gt up`. Every claude card converted to
    codex silently lost both, which is why the codex expansion was blocked on it.

    IT IS EMITTABLE FOR CODEX BECAUSE THE VOCABULARY WAS MEASURED, not assumed —
    scripts/probe-codex-pretooluse.sh, live against codex-cli 0.146.1:

        tool_name     'Bash'                    (x2, the only value seen)
        tool_input    {'command': '...'}        exactly Claude Code's shape
        matcher       "Bash" FIRED; "shell", "exec_command", "unified_exec",
                      "local_shell", "bash", "apply_patch" were ALL silent

    That last line is the part that matters and the reason the probe carries
    candidates it expected to fail: it shows the matcher is genuinely
    DISCRIMINATING rather than matching everything, so a single firing candidate
    is a measurement and not a coincidence. The guards themselves needed no
    translation at all — both were run against a real codex payload and refused
    the two commands they exist to refuse, while benign commands passed.

    The shell probe establishes only the Bash contract. Worker edit and
    MCP projections have separate payload fixtures.
    """
    guard_cmd = bash_guard_command(root)
    if not guard_cmd:
        return None
    return {"matcher": BASH_MATCHER,
            "hooks": [{"type": "command", "command": guard_cmd}]}


# The trace command's own name, so the READERS can tell a recorder from a guard.
#
# `roles --check` reads the emitted Bash group back off disk and reports the
# GUARD it finds. Once yupana's action trace rides in that same group, a reader
# that returned the first command it saw would report "guard: <the recorder>"
# for a deployment that configures no guard at all — a false clear, and exactly
# the class of defect `read_bash_guard`'s three-state contract was built to
# prevent. So the predicate lives here, once, beside the emitter, rather than as
# a substring test copied into each harness's parser.
_YUPANA_TRACE = YUPANA_PRESENT + 'yupana hook pre-bash || exit 0'


def is_trace_command(cmd: str) -> bool:
    """Whether an emitted Bash hook is yupana's record-only action trace rather
    than a deployment guard. A recorder cannot refuse anything, so it must never
    be counted as coverage. Settings emitted before the presence guard carry the
    bare line; that is the same recorder, not a deployment guard."""
    return without_presence_guard(cmd.strip()) == without_presence_guard(_YUPANA_TRACE)


def bash_group(root=None) -> dict:
    """The `Bash` matcher group: the deployment's guard when it configures one,
    plus yupana unless the deployment explicitly delegates it to the guard.

    SHARED BY BOTH HARNESSES, which is the point (aegis-610jv). The matcher and
    the payload shape are one measured fact — `tool_name: "Bash"` with
    `tool_input: {"command": …}`, byte-identical on Claude Code and on
    codex-cli 0.146.1 (scripts/probe-codex-pretooluse.sh) — so a group built
    twice could drift into two answers to one question, leaving an agent traced
    under one shape and CHECKED under another.

    By default the trace is unconditional and the guard is not. The explicit
    SHANTY_BASH_GUARD_RUNS_YUPANA=1 contract delegates invocation to a configured
    guard. Without a guard, that setting cannot suppress Yupana.
    `SHANTY_BASH_GUARD` is a deployment's choice about what to REFUSE;
    attribution is not a choice. A deployment with no host guard still
    has to be able to say which agent and which work item caused an action —
    that is the question the whole work-scoped-governance epic exists to answer,
    and yupana's advise-to-enforce promotion is gated on REPLAYING those
    records. With this hook wired nowhere there were none, so the enforcement
    roadmap was stalled on missing data rather than on missing code.

    ONE GROUP, not two, and the guard runs FIRST. Two groups under one matcher
    is legal for Claude Code and confusing for every reader of the emitted
    settings — and `st fleet roles --check` reads that shape back.

    Yupana pre-bash records actions and evaluates governed policies; its JSON
    envelope may deny or advise. The `|| exit 0` wrapper prevents a process
    failure from becoming an exit-2 refusal; it preserves the policy envelope.
    """
    hooks = []
    guard = bash_guard_group(root)
    if guard:
        hooks.extend(guard["hooks"])
    # Some deployment guards already invoke Yupana and carry temporary grants
    # into that invocation. Running it twice duplicates action metrics and
    # evaluates the second call without that grant. Ownership is explicit:
    # never infer it from the guard's executable name or source text.
    delegated = deployment_default(root, "SHANTY_BASH_GUARD_RUNS_YUPANA") == "1"
    if not (guard and delegated):
        hooks.append(_yupana_trace_cmd())
    return {"matcher": BASH_MATCHER, "hooks": hooks}


def pre_tool_use_hooks(root=None) -> list[dict]:
    """The matcher-scoped guards: yupana on every edit, and whatever the deployment
    configures for Bash and MCP.

    MATCHER-SCOPED, and a matcher is a claim about the HOST PROGRAM'S TOOL NAMES
    ("Bash", "mcp__.*" are Claude Code's). That is why this is a separate builder
    from the two above rather than one more key in the settings dict: a harness
    whose vocabulary we have not measured must be able to emit the stop routing
    WITHOUT emitting guards that would read as wired and fire zero times
    (aegis-ac5x/18e0 is that exact bill, already paid once).

    """
    pre_tool = [_guard_hook()]
    # NOTE: the untracked-work nudge (PreToolUse, aegis-fv2zc) is NOT here — it
    # is delivered via the PROVISION consent settings (provision.
    # _with_untracked_hook), for the same reason the metrics capture is, and it
    # is the same measured failure: --settings is written only on `role set`, so
    # a hook wired here reaches nobody already running. Governance that reaches
    # nobody is decoration. ONE home also means it cannot fire twice per tool
    # call (Claude Code merges hooks from every settings source), which would
    # double every strike and escalate at half the threshold.
    # Deployment Bash guard (aegis-if4d): emitted ONLY when the deployment
    # configures one — see bash_guard_command. Matcher Bash, so every shell
    # command an agent runs passes the host's policy first. Built by
    # bash_guard_group so the codex emitter and this one cannot drift into two
    # different matchers for one measured fact.
    pre_tool.append(bash_group(root))
    if group := mcp_guard_group(root):
        pre_tool.append(group)
    return pre_tool


def mcp_guard_group(root=None) -> dict | None:
    # Deployment MCP guard (aegis-uy8e8). The matcher is a NAME REGEX covering
    # the whole MCP surface, because matchers cannot see ARGUMENTS — the handler
    # filters itself. That is not a style choice: `Bash(pattern)` matchers are
    # PERMISSIONS syntax, invalid as hook matchers, and fired ZERO times before
    # anyone checked (aegis-ac5x/18e0). A matcher that looks specific and never
    # runs is worse than a broad one that does.
    mcp_cmd = mcp_guard_command(root)
    if mcp_cmd:
        return {"matcher": "mcp__.*",
                "hooks": [{"type": "command", "command": mcp_cmd}]}
    return None


def notice_prompt_hooks(groups, agent, root):
    """Refresh only the workspace hook owned by this deployment."""
    import shlex
    from .config import load_or_default
    if root is None:
        return groups
    cfg, error = load_or_default(root)
    enabled = not error and agent in cfg.notice_bundle.agents
    if not enabled and not any(" -m shantytown.notice_bundle " in h.get("command", "")
                               for g in groups for h in g.get("hooks", [])):
        return groups
    command = (f"{_hook_interpreter()} -m shantytown.notice_bundle --root "
               + shlex.quote(str(Path(root).resolve())))
    kept = []
    for group in groups:
        hooks = [h for h in group.get("hooks", []) if h.get("command") != command]
        if hooks:
            kept.append({**group, "hooks": hooks})
    if enabled:
        kept.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})
    return kept


def admin_budget_prompt_hooks(role: str, root=None) -> list:
    """An explicit advise/enforce deployment counts external prompt bypasses.

    Default OFF emits no hook. The command reads no prompt body and cannot block.
    """
    if role != "administrator" or root is None:
        return []
    from . import config
    import shlex
    cfg, error = config.load_or_default(root)
    if error or cfg.admin_wake_budget.mode == "off":
        return []
    cmd = (f"{_hook_interpreter()} -m shantytown.admin_wake_budget --root "
           + shlex.quote(str(Path(root).resolve())))
    return [{"hooks": [{"type": "command", "command": cmd, "timeout": 3}]}]


def operator_capture_hooks(role: str, root=None, agent: str | None = None) -> list:
    """Per-agent capture, defaulting to the administrator role.

    The hook spools the prompt verbatim before any network call and never
    blocks; st's own attributed deliveries ("[from x] ...") are not captured.
    """
    if root is None:
        return []
    from .config import load_or_default
    # Settings emission must survive unreadable TOML, like the other hook builders.
    cfg, _ = load_or_default(root)
    enabled = cfg.operator_capture_by_agent.get(agent, role == "administrator")
    if not enabled:
        return []
    cmd = (f"{shlex.quote(_hook_interpreter())} -m shantytown.operator_capture --root "
           + shlex.quote(str(Path(root).resolve())))
    return [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}]


def stop_failure_hooks(root=None) -> list[dict]:
    """API errors bypass Stop; regeneration and old-artifact repair share this."""
    return [{"hooks": [{
        "type": "command", "async": True, "timeout": 30,
        "command": f"{shlex.quote(_hook_interpreter())} -m shantytown.stop_failure"
                   + (f" --root {shlex.quote(str(Path(root).resolve()))}" if root is not None else ""),
    }]}]


def claude_settings_for_role(role: str, root=None, agent: str | None = None) -> dict:
    """The Claude Code settings.json a role needs. CLAUDE-CODE-SPECIFIC (this
    container and its keys) — owned by ClaudeHarness, which is the only thing
    that should call it. The hook EVENTS inside it are shantytown's and come
    from the three shared builders above.
    """
    capture = _capture_cmd(root)
    artifact_hooks = []
    # Deployment-owned publication policy must survive settings regeneration.
    # Scope it to administrators; workers and other harnesses do not publish
    # through Claude's Artifact tool. No deployment paths live in this package.
    artifact_guard = deployment_default(root, "SHANTY_ADMIN_ARTIFACT_GUARD")
    if role == "administrator" and artifact_guard:
        artifact_hooks.append({
            "matcher": "Artifact",
            "hooks": [{"type": "command", "command": artifact_guard, "timeout": 120}],
        })
    settings = {
        "hooks": {
            # QUERY-FIRST at session start (aegis-rcyd). See session_start_hooks.
            "SessionStart": session_start_hooks(root),
            "UserPromptSubmit": (incident_recall_hooks() + admin_budget_prompt_hooks(role, root)
                                 + operator_capture_hooks(role, root, agent)),
            "Stop": [{"hooks": role_stop_hooks(role, root=root)},
                     {"hooks": [capture]}],
            # API errors bypass Stop. This handler is notification-only and
            # asynchronous: its network/plate reads cannot delay the harness.
            "StopFailure": stop_failure_hooks(root),
            # yupana policy guard on every edit-shaped tool call. See _YUPANA_GUARD.
            "PreToolUse": pre_tool_use_hooks(root) + artifact_hooks + [
                {"matcher": ".*", "hooks": [capture]}],
            "PostToolUse": [{"matcher": ".*", "hooks": [capture]}],
            "PostToolUseFailure": [{"matcher": ".*", "hooks": [capture]}],
            # Metrics must work without an MCP consent template. Provisioning
            # removes legacy workspace copies when these registrations exist.
        },
        # Pre-answer the project-MCP consent screen. A FRESH workspace makes Claude
        # Code ask "N new MCP servers found — enable?" and that prompt BLOCKS the
        # ready UI, so is_live sees nothing and st agent new reports could-not-tell for an
        # agent that is actually fine (observed on harding's first launch: it sat on
        # the picker until a human pressed Enter). Same third-state class the launch
        # already handles for chrome with --no-chrome.
        # Not a widening of trust: the launcher already elects the agent's workspace
        # — and therefore ITS .mcp.json — by putting it on the card. This only stops
        # us asking a human to re-affirm a choice the card already made.
        "enableAllProjectMcpServers": True,
        # BOBBIN_ROLE in the SETTINGS env, per yupana's shipped spec — not only as a
        # launch-string export. The launch export sets it for the agent PROCESS;
        # a hook is re-exec'd by the harness, and settings.env is what the shipped
        # contract names as the place yupana reads its tenant from. Without it the
        # guard resolves no scope and decides nothing — running, wired, and inert,
        # which is the failure mode this repo keeps naming.
        "env": _settings_env(role, root),
    }
    from .memory_lifecycle import disable_auto_memory
    disable_auto_memory(settings)
    return settings


# Deployment-supplied environment for emitted settings. NOT a list of values —
# a list of NAMES to carry through, so no internal hostname ever lives in this
# repo (that is what the public scrub was for).
# SHANTY_CANONICAL_SOURCE rides along so every agent's `st ops doctor` self-check
# audits the DEPLOYMENT's canonical checkout, pinned, rather than asking the
# running module to vouch for itself (selfcheck.canonical_source resolution
# order — the pin is the layer that still works for a re-point from a fully
# independent clone, which the linked-worktree fallback cannot see through).
_CARRIED_ENV = ("QUIPU_SERVER", "SHANTY_ONTO_NS", "SHANTY_CANONICAL_SOURCE",
                "QUIPU_HOOK_GROUP")


# DP values can predate canonical delivery. Unlike _CARRIED_ENV, these names
# are not removal-owned: absence preserves them until an explicit migration.
_DP_METRICS_ENV = ("DESIRE_PATH_METRICS_PUSHGATEWAY",
                   "DESIRE_PATH_METRICS_PASSWORD_FILE")


def check_dp_metrics_migration(previous: dict, requested: dict) -> None:
    """Refuse conflicting unowned values without disclosing either value."""
    for key in _DP_METRICS_ENV:
        if key in requested and key in previous and previous[key] != requested[key]:
            raise ValueError("DP metrics migration required: conflicting unowned "
                             "configuration; reconcile explicitly before delivery")


def _dp_metrics_env(root=None) -> dict:
    """Carry the supported URL/file pair; never open the credential file.

    No ownership is inferred from equal values, and no absence means removal.
    Render/launch output is configuration, not evidence of a producer run.
    """
    from urllib.parse import urlsplit
    from .deployment import deployment_default
    pair = {key: deployment_default(root, key) for key in _DP_METRICS_ENV}
    gateway, password_file = pair.values()
    if not gateway and not password_file:
        return {}
    if not gateway or not password_file:
        raise ValueError("DP metrics requires both gateway and password-file configuration")
    try:
        url = urlsplit(gateway)
        # Accessing port validates malformed authorities without making a request.
        _ = url.port
        valid = (url.scheme in ("http", "https") and url.hostname
                 and url.password is None and not url.query and not url.fragment
                 and not any(c.isspace() or ord(c) < 32 for c in gateway))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("DP metrics requires a valid HTTP(S) URL without an inline secret")
    if not Path(password_file).is_absolute() or any(ord(c) < 32 for c in password_file):
        raise ValueError("DP metrics requires an absolute password-file path")
    check_dp_metrics_migration(os.environ, pair)
    return pair


def _settings_env(role: str, root=None) -> dict:
    """The env block an emitted settings file carries.

    BOBBIN_ROLE, plus any deployment config this install was given. The scrub that
    made the graph's URL and namespace env-configurable did NOT teach the emitter
    to emit them, so the live values survived only in two hand-maintained settings
    files — and the next `role set` silently dropped them. That is exactly what
    happened: a lead.settings.json emitted today came out with no QUIPU_SERVER and
    no SHANTY_ONTO_NS, so that lead would launch pointed at the public default,
    which is a dead localhost and a namespace holding none of this crew's facts.

    The failure is quiet in the worst way. `QuipuRegistry.all().exact()` RAISES on an
    unreachable graph rather than returning [], so the agent gets an honest
    "could not tell" — but a wrong-but-reachable namespace would answer "nobody
    exists" with a straight face. Carrying the config is what keeps that from
    being a coin flip.

    Source order is `deployment_default`'s: `[env]` in shantytown.toml, then
    the ambient environment. Absent both, the key
    is OMITTED and the agent falls back to the library default — never a
    placeholder written into a live settings file.

    THROUGH THE SHARED RESOLVER, not a second config reader. This function had
    its own copy, and that copy is what made the config fold a half-migration: a
    deployment could move its keys into shantytown.toml, see every `st` command
    agree, delete the legacy file — and silently stop carrying QUIPU_SERVER and
    SHANTY_ONTO_NS into the agents it launched. By this docstring's own argument
    that is the worst possible place for it: a launched agent pointed at the
    default namespace gets "nobody exists" answered with a straight face.
    """
    env = {"BOBBIN_ROLE": role}
    from .deployment import deployment_default
    for key in _CARRIED_ENV:
        val = deployment_default(root, key) if root is not None \
            else os.environ.get(key)
        if val:
            env[key] = val
    # Bobbin's memory reader does not consult QUIPU_SERVER. Both harnesses
    # must follow the same deployment selection, including graph moves.
    if "QUIPU_SERVER" in env:
        env["BOBBIN_QUIPU_REMOTE"] = env["QUIPU_SERVER"]
    env.update(_dp_metrics_env(root))
    return env


def apply_carried_env(merged: dict, emitted: dict) -> dict:
    """Remove a carried env key the deployment has STOPPED asking for.

    AFTER THE MERGE, and for the same reason codex's `_apply_mcp_approval` is:
    `merge_one_level` is emitted-wins PER SUB-KEY, so `env` keeps every key it
    already had. That is correct for the operator's own variables and wrong for
    ours — a key we stop emitting has nothing to replace it, so it LATCHES.

    Measured 2026-09-06 (aegis-936dop) by rendering twice, which is the only
    shape that can see it: emit with QUIPU_SERVER set, then emit with it unset,
    and all three carried keys survive in the merged output at their OLD values.
    Every previous test rendered once from a clean fixture and could not have
    expressed the question.

    Why it matters more here than a stale key usually would is written in
    `_settings_env`'s own docstring: an agent pointed at a wrong-but-reachable
    graph or namespace gets "nobody exists" answered with a straight face, where
    an unreachable one at least raises. So the latched value is the dangerous
    kind of wrong — and SHANTY_CANONICAL_SOURCE is the pin `st ops doctor` audits
    against, so a stale one makes the self-check vouch for the wrong checkout.

    ONLY THE KEYS WE MANAGE (`_CARRIED_ENV`), never an operator's own variables
    beside them — the same line `_apply_mcp_approval` draws inside a server's
    sub-table. BOBBIN_ROLE is not in that set and needs no removal: it is emitted
    unconditionally, so the merge always replaces it.

    THE COST, stated because it is real and is the same trade n549ii took: an
    operator's hand-set QUIPU_SERVER in an emitted role settings file is removed
    on the next `roles set` when the deployment carries none. That file is st's
    artifact and `roles set` exists to reconcile it; the operator expresses the
    intent through the deployment config, which is the thing built for it.
    """
    env = merged.get("env")
    if not isinstance(env, dict):
        return merged
    still_emitted = emitted.get("env") if isinstance(emitted.get("env"), dict) else {}
    for key in (*_CARRIED_ENV, "BOBBIN_QUIPU_REMOTE"):
        if key not in still_emitted:
            env.pop(key, None)
    return merged


def emitted_stop_directions(root, role: str, harness_name: str | None = None) -> set[str] | None:
    """READ BACK which stop directions a role's EMITTED settings file actually
    carries: a subset of {"send", "drain"}, or None if it could not be read.

    settings_for_role WRITES this artifact; this READS it. They are deliberately
    separate — a check that asks the writer what it would write proves nothing
    about what is on disk, which is the whole complaint in GitHub #6: `roles
    --check` printed "hooks: ok" for every agent while never opening a hook file.

    None is NOT an empty set. Missing file / unparseable JSON means CANNOT TELL,
    and the caller must not render that as a pass — a role whose hooks we failed
    to read is not a role with no hooks.

    harness_name defaults to Claude Code, which is what every caller that does
    not know a card's harness means — and every card in a single-harness store.
    A caller holding a card should pass harness.name_for(card): a codex role's
    artifact is a different file with a different name, and reading the claude
    one would answer about a file that is not there.
    """
    from . import harness as harness_mod
    program = harness_mod.get(harness_name)
    return stop_directions_in(
        Path(root) / "settings" / program.settings_name(role))


def emitted_bash_guard(root, role: str, harness_name: str | None = None) -> str | None:
    """READ BACK the deployment Bash guard a role's EMITTED settings carry: the
    command, "" for none, or None for could-not-read.

    The artifact reader for aegis-610jv's third acceptance clause — `roles
    --check` must read the guard back OFF DISK for a codex role, the same way it
    does the stop directions. Same separation and the same reason: a check that
    asks the WRITER what it would write proves nothing about what is on disk,
    which was GitHub #6's whole complaint. It matters more here than it did
    there, because the emitter is exactly what was wrong — a codex config that
    had never carried a guard would be pronounced fine by any check that
    consulted settings_for_role.

    Reads through the harness whose format it is, so a codex role's config.toml
    is parsed as TOML at the codex path and never as the claude JSON one.
    """
    from . import harness as harness_mod
    program = harness_mod.get(harness_name)
    path = Path(root) / "settings" / program.settings_name(role)
    try:
        text = path.read_text()
    except OSError:
        return None
    return program.read_bash_guard(text)


def emitted_pre_edit_guard(root, role: str,
                           harness_name: str | None = None) -> str | None:
    """Read the edit-policy guard back from the emitted role artifact."""
    from . import harness as harness_mod
    program = harness_mod.get(harness_name)
    path = Path(root) / "settings" / program.settings_name(role)
    try:
        text = path.read_text()
    except OSError:
        return None
    return program.read_pre_edit_guard(text)


def stop_directions_in(path) -> set[str] | None:
    """Parse ONE settings file -> the stop directions it carries, or None.

    Factored out of emitted_stop_directions so the artifact reader and the LIVE
    reader (live_stop_directions) apply the identical parse. If they diverged,
    a mismatch between them would be unattributable: you could not tell a real
    runtime drift from two parsers disagreeing.

    THE FORMAT IS THE HARNESS'S, so this reads the bytes once and asks each
    harness in turn (harness.all_harnesses, default first). Every reader is
    format-anchored and answers None rather than guessing, so first-match is a
    decision and not a coin toss — and a file NO harness recognises is a
    cannot-tell, which is the same answer this function has always given for a
    settings file that is not shaped like ours.
    """
    from . import harness as harness_mod
    try:
        text = Path(path).read_text()
    except OSError:
        return None
    for program in harness_mod.all_harnesses():
        found = program.read_stop_directions(text)
        if found is not None:
            return found
    return None


def settings_path_in_cmdline(cmdline: str) -> str | None:
    """The settings artifact a launch command line points at, whichever program
    it launches — `--settings <path>` for Claude Code, `CODEX_HOME=<dir>` for
    codex. Asked of each harness in turn; see stop_directions_in on the order."""
    if not cmdline:
        return None
    from . import harness as harness_mod
    for program in harness_mod.all_harnesses():
        found = program.settings_in_cmdline(cmdline)
        if found is not None:
            return found
    return None


@dataclass(frozen=True)
class LiveWiring:
    """What a RUNNING process actually carries, and where it came from.

    settings_path is part of the finding, not decoration (dearing, aegis-0v97):
    a report that names only what is MISSING reads as "this agent has no hooks",
    and the reader reasonably concludes aegis-05up — respawn dropped --settings,
    the rm -rf and force-push guards are gone. That is a real emergency and it
    was NOT what we measured. Naming the path says what the agent DOES have and
    makes the foreign launcher self-evident in the output.
    """
    directions: set[str]
    settings_path: str | None   # None = no --settings on the launch line at all


def live_stop_directions(pane: str, cmdline_reader) -> set[str] | None:
    """Back-compat shim: just the directions. Prefer live_wiring()."""
    w = live_wiring(pane, cmdline_reader)
    return None if w is None else w.directions


def live_wiring(pane: str, cmdline_reader) -> LiveWiring | None:
    """What stop directions is the process ACTUALLY RUNNING in `pane` carrying?

    THE GAP THIS CLOSES (aegis-0v97). emitted_stop_directions answers "does the
    ROLE's artifact carry drain?". That is not the question the tier needs. The
    tier needs "will this lead drain?", and the artifact cannot answer it,
    because nothing guarantees the live process was launched from that artifact.

    Measured on the live store, 2026-07-20: dearing is role=lead, lead.settings
    .json emits [send, drain], and `st fleet roles --check` said `hooks: ok` — while
    the process in its pane had been launched by a FOREIGN launcher (gt-crew-up)
    with gastown settings carrying no stop_event hook at all. Seven workers
    routed to it; every one of their stop events was write-only, and the checker
    was green throughout.

    tmux.py already states this rule for the kill path: a pane NAME match must
    never be sufficient permission to reap. Same rule, liveness edition: a pane
    name match must never be sufficient evidence of DRAIN. `st` does not own
    every process that answers to a name it knows.

    None = CANNOT TELL (no such pane, unreadable cmdline, no --settings on it,
    unparseable settings). Never rendered as a pass — same contract as
    emitted_stop_directions.
    """
    cmdline = cmdline_reader(pane)
    if not cmdline:
        return None
    p = settings_path_in_cmdline(cmdline)
    if p is None:
        # A live process with no --settings at all is the hookless zombie this
        # repo refuses to compose. It is not "cannot tell" that it lacks hooks
        # — there is no settings file, so it carries no stop directions. That
        # is an EMPTY SET (a measurement), not None (a failure to measure).
        return LiveWiring(directions=set(), settings_path=None)
    from .harness import running_name
    if running_name(cmdline) == "agy":
        from .agy import live_proof
        if not live_proof(cmdline, p):
            return None
    d = stop_directions_in(p)
    if d is None:
        return None
    return LiveWiring(directions=d, settings_path=p)


class ClaudeRuntime:
    """Claude Code, first-class. Composes `SHANTY_AGENT=<name> claude --settings
    <path>` and delivers it through the injected Panes.

    SHANTY_AGENT carries IDENTITY: `st prime` defaults `me` to $SHANTY_AGENT, so
    the agent resolves who it is by running prime ITSELF. We do NOT wire prime as
    a mutating SessionStart hook — prime is a pure read (cli.md), and GT's --hook
    prime mutated state and made "did I get primed?" unanswerable. The launcher
    exports identity; the agent runs prime.
    """

    name = "claude"

    # Positive signal that Claude Code has taken over the pane. A capture that
    # contains none of these is NOT live (still a shell, an error, or nothing).
    # CONFIRMED by live-fire against real claude v2.1.214 (probe,
    # 2026-07-18): the ready UI carries the version banner "Claude Code v" AND the
    # persistent status line "? for shortcuts". The earlier "Welcome to Claude
    # Code" was a GUESS and never appears — a marker never observed passing is not
    # a marker (my validate-the-instrument rule); it is now replaced with two that
    # were watched to match a real ready pane.
    # "shift+tab to cycle" added 2026-07-20, and it is not a
    # widening — it is a MISS the earlier measurement could not see. Swept all 9
    # live crew panes on this fleet: ZERO carried "? for shortcuts". Every one
    # showed the mode line instead —
    #     ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents
    # — because that line REPLACES the shortcuts hint whenever a permission mode
    # is on, and every crew agent here runs with one. So the pinned markers
    # matched nothing in production: `st agent new` could only ever return
    # could-not-tell (2) for a launch that was fine, and the work column read `?`
    # for eight genuinely idle agents. The lesson from the line above it applies
    # to itself: a marker validated once, on one configuration, is evidence about
    # that configuration. Re-swept, both are kept — "? for shortcuts" is still
    # what a default-mode pane shows.
    READY_MARKERS = ("? for shortcuts", "Claude Code v", "shift+tab to cycle")
    # THE SAME MODE LINE WHILE BACKGROUND WORK RUNS. Claude Code then drops the
    # "(shift+tab to cycle)" hint, so none of the markers above is on the pane:
    #     ⏵⏵ bypass permissions on · 12 background tasks · ↓ to manage
    #     ⏵⏵ auto mode on · 2 shells · esc to interrupt · ↓ to manage
    # Such a pane read `?` on every look, and one of them voided the whole idle
    # count. Read off live panes; an open artifact's title can sit between the
    # count and the arrow. The mode's words are not listed, so every mode that
    # draws this line is covered. A narrow pane cuts the end with "…". The arrow
    # must still be visible: "esc to interrupt" is drawn before it, so a line cut
    # earlier cannot say whether the turn has ended and stays unsure.
    # Matched by _background_footer() at the footer's place only, never as a
    # substring: this comment holds the line twice.
    BACKGROUND_FOOTER = re.compile(
        r"\s{0,4}(?:[^\w\s]{1,3}\s+)?[a-z][a-z'’ ]* on\s+·\s+"
        r"\d+\s+(?:shells?|background tasks?)\s+·\s+(?:.*\s·\s+)?"
        r"(?:↓ to manage(?!\S)|(?:"
        + "|".join("↓ to manage"[:n] for n in range(11, 0, -1))
        + r")(?:…|\.\.\.))", re.IGNORECASE)
    # Definitely-not-live signals — a failed launch, seen as loudly as possible.
    DEAD_MARKERS = ("command not found", "no such file", "not found", "Traceback")
    # A first-run consent screen (e.g. "Claude in Chrome extension detected") is a
    # THIRD state: not live, not failed — WAITING FOR A HUMAN. It blocks the ready
    # UI, so is_live correctly returns False and st agent new reports could-not-tell (2).
    # The real fix is to launch past it (a settings/config that pre-answers), which
    # is entangled with what role-set emits — tracked separately, not guessed here.
    # THE CONSENT SCREEN'S WORDING CHANGED AND THESE STOPPED MATCHING (aegis-neffw).
    # The first two were measured against an older claude and are kept — an older
    # binary is still a binary somebody runs. But on claude 2.1.220, live-fire
    # 2026-08-05, the real screen says none of them: it reads "Claude in Chrome
    # works with the Chrome extension to let you control your..." and links
    # clau.de/chrome/permissions. So `waiting_for_human` returned FALSE while a
    # consent screen was demonstrably blocking the ready UI, and `st agent new` would
    # have reported could-not-tell WITHOUT being able to name the cause — the
    # third state this constant exists to make sayable.
    #
    # A marker list is a claim about somebody else's UI text, and it rots silently:
    # it keeps returning a confident False. Pinned now by a test carrying the
    # captured 2.1.220 screen, so the next wording change goes red instead of quiet.
    CONSENT_MARKERS = ("Claude in Chrome extension detected", "keep browser tools off",
                       "Claude in Chrome works with the Chrome extension",
                       "clau.de/chrome/permissions")
    # THE FOLDER-TRUST GATE, measured 2026-07-20 and bigger than it looks: a
    # FRESH workspace makes Claude Code ask "Do you trust the files in this
    # folder?" and that dialog BLOCKS the ready UI until a human answers. It is
    # not covered by --dangerously-skip-permissions (verified: a card with
    # dangerous=True stalls on it exactly the same), and it is not the MCP
    # consent screen. So EVERY agent launched into a newly cloned directory sat
    # on this prompt, unusable, while `st agent new` reported could-not-tell — the
    # symptom recorded against harding's first launch, and the same one a
    # tend-respawn hits. A provisioning story that stops at files does not
    # produce a working agent.
    # Two renderings (measured). The numbered dialog ("1. Yes, I trust this
    # folder"), where a bare `1` selects and confirms; and Claude Code 2.1.32x's
    # UNNUMBERED menu ("Quick safety check: Is this a project you created or one
    # you trust?") whose cursor starts on "No, exit". See trust_numbered() and
    # trust_selected(): the second one is answered Down, then Enter, never `1`.
    # A third rendering, Claude Code 2.1.358: "Trust this repository?", shown for
    # a linked worktree. Also unnumbered, cursor on "No, exit". Its accepting row
    # must match as a WHOLE row: the same version ships "Yes, I trust this
    # repository and my home folder", which grants more than any card elected.
    TRUST_MARKERS = ("Do you trust the files in this folder",
                     "Yes, I trust this folder")
    TRUST_ACCEPT_ROW = "Yes, I trust this folder"
    TRUST_REPOSITORY_ROW = "Yes, I trust this repository"
    # A first-run chooser's footer, whatever it asks. See unknown_prompt().
    CHOOSER_FOOTER = re.compile(r"\b(enter to (confirm|select|continue)|esc to (cancel|exit))\b", re.I)
    # An interactive picker BLOCKING the pane (aegis-qxc2). See awaiting_answer().
    # Read off live panes 2026-07-20, both the unanswered and the answered shape.
    # "Do you want to proceed?" is the TOOL-PERMISSION prompt — the commonest
    # blocking picker there is, and it was MISSING here until 2026-08-01. Its
    # footer reads "Esc to cancel · Tab to amend · ctrl+e to explain", which
    # matches neither of the other two markers, so every agent stopped on a
    # permission prompt reported `?`: honest, unactionable, and the exact defect
    # aegis-qxc2 added this predicate to fix, still live for the shape that
    # occurs most. Measured on a live pane (ian, blocked on a `bd show`
    # approval) while classifying input boxes for aegis-c6hli — the pane read
    # TYPED "1. Yes", because a picker marks its SELECTED OPTION with the same ❯
    # glyph an input box uses.
    #
    # Tail-only matching is what makes this safe to add: the string is ordinary
    # English an agent could easily write, and this very comment contains it.
    QUESTION_MARKERS = ("Enter to select", "Ready to submit your answers?",
                        "Do you want to proceed?")
    # AUTH EXPIRED (aegis-arma). MEASURED, not guessed: read verbatim off 8 live
    # auth-dead crew panes, 2026-07-22 —
    #     ● Login expired · Please run /login
    # rendered at column 0 as the runtime's own response line, with the ready UI
    # still up and the input box empty underneath. That combination is exactly why
    # the state was invisible: every such pane read `idle`. The banner appears
    # when an API call FAILS — an agent whose auth expired while idle shows
    # nothing until something (a dispatch, a tend prompt) makes it try.
    # Line-anchored via auth_dead(), never a bare substring: this repo's own
    # source, the bead that asked for this, and any grep over a dead pane's
    # scrollback all CONTAIN the string (a `grep -n` hit renders as
    # "sess: 1484:● Login expired · …" — measured in the very session that wrote
    # this), and a substring match on chrome an agent can quote is the trap every
    # marker in this file documents.
    AUTH_MARKERS = ("● Login expired",)
    # USAGE LIMIT REACHED — the model is out of budget for a while.
    #
    # MEASURED, 2026-09-21, read out of the shipped binary (claude 2.1.278,
    # `strings` over the install's versions/ directory — the same technique, and
    # the same confidence caveat, as the compaction arithmetic in precompact).
    # The banners are "Usage limit reached" and, for the credit form, "usage
    # credit limit reached".
    #
    # THIS IS A THIRD KIND OF FAULT and that is why it gets its own markers
    # rather than joining AUTH_MARKERS. An expired login means nothing runs until
    # a HUMAN logs in. A usage limit means the account is healthy, the agent is
    # healthy, the work is still there, and exactly one MODEL is unavailable for
    # a bounded while. Folding the two together would prescribe the wrong
    # recovery for whichever one lost — and the recoveries are opposites: one
    # waits for a person, the other is the only fault in this system a supervisor
    # can clear on its own.
    #
    # Lowercased before matching (see limit_reached), because the same sentence
    # ships in both cases and a case-sensitive tuple would cover one form of the
    # banner and silently miss the other.
    LIMIT_MARKERS = ("usage limit reached", "usage credit limit reached")
    # Matched in the tail only — see awaiting_answer(). 8 lines, same window every
    # text predicate in triage.py uses; the answered shape sits ~5 lines up.
    _QUESTION_TAIL_LINES = 8

    def __init__(self, panes, resolve_settings: SettingsResolver, root=None,
                 *, preview_settings: Callable[[Agent], str | tuple[str, str] | None] | None = None) -> None:
        self._panes = panes
        self._resolve = resolve_settings
        self._preview_settings = preview_settings or resolve_settings
        self._root = root

    def hooks(self, card: Agent) -> HookSpec:
        # FORWARDS to the card's harness — the single source of truth for this
        # capability (aegis-85ox). ClaudeRuntime used to answer blocking_stop=True
        # for itself, which is exactly what let the gate rubber-stamp a card whose
        # harness was not claude. Forwarding keeps one literal declaration (on the
        # harness) and makes this answer honest for a card naming another program.
        from . import harness as harness_mod
        return harness_mod.for_card(card, root=self._root).hooks(card)

    def compose(self, card: Agent, *, preview=False, provisioned_settings=None) -> str:
        return self.compose_launch(card, preview=preview, provisioned_settings=provisioned_settings)[0]

    def compose_launch(self, card: Agent, *, prepare_account=False, preview=False,
                       provisioned_settings=None) -> tuple[str, str]:
        """Build the launch string, or RAISE. Never returns a settings-less launch.

        Order matters. Resolve the harness the CARD names FIRST — an unknown one
        raises UnknownHarness, a clean refusal — then gate on ITS declared
        capability (aegis-85ox: the gate must ask the program that actually
        launches, not this hardcoded ClaudeRuntime), then materialize settings.
        Capability still precedes settings: a lead the program cannot host refuses
        before we bother writing anything.
        """
        from . import job_launch
        prepared = job_launch.for_card(self._root, card)
        if prepared:
            return job_launch.command(*prepared), prepared[0]["settings"]
        # THE ARGV, THE SETTINGS FORMAT, AND THE CAPABILITY ARE ALL THE HARNESS'S
        # (harness.py). This method keeps only what is the RUNTIME's — the
        # settings-or-nothing invariant and the assert below — and asks the harness
        # the CARD names for everything program-specific. One resolve, so the gate
        # and the launch cannot disagree about which program this is.
        from . import harness as harness_mod
        program = harness_mod.for_card(card, root=self._root)   # UnknownHarness -> refuse
        # Launch site: the card may already be on disk (a prior `role set`), so
        # only "Nothing launched." is true here — not "Nothing written" (w5l9).
        # The deployment's catalog, as route_stop uses (aegis-vj3uet): a declared
        # router role on a stopless program must refuse here too.
        from .tier import deployment_catalog
        require_capability(program, card, consequence="Nothing launched.",
                           catalog=deployment_catalog(self._root))
        from .account_auth import settings_path as account_settings_path
        settings_path = provisioned_settings
        source = None
        if settings_path is None:
            resolve = self._preview_settings if preview else self._resolve
            resolved = resolve(card)
            if isinstance(resolved, tuple):
                resolved, source = resolved
            settings_path = account_settings_path(card, resolved, self._root,
                                                  prepare=prepare_account)
        if not settings_path:
            # A new store may have a card whose role has never been emitted.
            # Name the generating command, rooted to THIS store, so repair does
            # not depend on discovering that a no-op role set writes settings.
            repair = ["st"]
            if self._root is not None:
                repair += ["--root", str(Path(self._root).resolve())]
            repair += ["fleet", "roles", "set", card.name, card.role]
            raise SettingsError(
                f"could not materialize settings for {card.name} "
                f"(role {card.role!r}); refusing to launch a settings-less agent. "
                f"Emit the role settings with `{shlex.join(repair)}`, then retry."
            )
        from .job_tools import prepare_settings as prepare_job_settings
        try:
            # A saved card can inherit its harness from the role or fleet.
            job_card = replace(card, harness=program.name) if not card.harness else card
            if preview and provisioned_settings is None:
                settings_path = prepare_job_settings(
                    self._root, job_card, settings_path, preview=True, source=source)
            elif provisioned_settings is None:
                settings_path = prepare_job_settings(self._root, job_card, settings_path)
        except (OSError, ValueError) as exc:
            raise SettingsError(f"job tool profile not prepared: {exc}") from None
        if preview and program.name == "claude":
            launch = program.launch(card, settings_path, root=self._root, prepare=False)
        else:
            launch = program.launch(card, settings_path, root=self._root)
        # The invariant, asserted where it is made. If this ever fails, the bug is
        # here, not downstream — a settings-less string must be UNREACHABLE.
        # ASKED OF THE HARNESS, not grepped for `--settings`: that flag is Claude
        # Code's spelling, and a launcher that checks one program's syntax on
        # every program's argv either rejects a correct launch or passes a broken
        # one the moment a second harness exists.
        assert program.carries_settings(launch, settings_path), \
            "compose produced a settings-less launch"
        if program.name == "claude":
            # Claude reads a derived copy of the role file. Provisioning, the
            # switch checks and the launch stamp must all look at that copy.
            from .memory_lifecycle import launch_settings
            settings_path = launch_settings(settings_path, prepare=False)
        from .account_auth import wrap
        from .credentials import wrap as credential_wrap
        return credential_wrap(card, wrap(card, launch, self._root), self._root), settings_path

    def settings_path(self, card: Agent) -> str | None:
        """The graph-aware settings artifact resolved for this launch."""
        from . import job_launch
        prepared = job_launch.for_card(self._root, card)
        if prepared:
            spec, _ = prepared
            if spec['harness'] == 'claude' and Path(spec['argv'][0]).name == 'claude':
                # The private copy is created after dropping identity. Never
                # substitute the stale source when the controller cannot read it.
                from .memory_lifecycle import launch_settings
                try:
                    effective = launch_settings(spec['settings'], prepare=False)
                    return effective if Path(effective).is_file() else None
                except (OSError, ValueError):
                    return None
            return spec['settings']
        from .account_auth import settings_path
        base = settings_path(card, self._resolve(card), self._root)
        try:
            from .job_tools import selected_settings as job_settings
            selected = job_settings(self._root, card, base)
            from .harness import name_for
            if selected and name_for(card, self._root) == 'claude':
                from .memory_lifecycle import launch_settings
                return launch_settings(selected, prepare=False)
            return selected
        except (OSError, ValueError):
            raise SettingsError('job settings UNKNOWN; preserve prior artifacts') from None

    def prepare_account_settings(self, card: Agent) -> None:
        from . import job_launch
        if job_launch.for_card(self._root, card):
            return
        from .account_auth import settings_path
        settings_path(card, self._resolve(card), self._root, prepare=True)

    def start(self, card: Agent, pane: str, *, launch=None) -> None:
        """The seam: compose (may refuse) THEN deliver via Panes. Panes stays
        runtime-blind — it only ever sees a finished string.

        BARE BY DESIGN (aegis-5vxmz). This send carries no prose: it is the
        LAUNCH COMMAND LINE, typed at a shell. `[from arnold] SHANTY_AGENT=…
        claude …` is not an attributed message, it is a syntax error, and every
        launch on the host would fail. Attribution belongs to the paths that send
        something a reader could mistake for the operator speaking — and this
        docstring's own first sentence is why the prefix is not applied at
        Panes.send for everyone: the transport must keep seeing a finished
        string. Pinned in tests/test_attribution_inventory.py.
        """
        # allow_shell: the launch line is typed INTO A FRESH BASH PANE on
        # purpose — that is what starting an agent IS. The send guard
        # (tmux.PaneNotAgent) refuses shells for message traffic, and this
        # is the one caller for which a shell is the correct target.
        # A caller that provisioned the kit passes the finished command. Another
        # account copy here would erase that kit after the old pane was gone.
        if launch is None:
            self.prepare_account_settings(card)
            launch = self.compose(card)
        self._panes.send(pane, launch, allow_shell=True)

    def is_live(self, screen: str) -> bool:
        """Is the runtime OBSERVED live in this captured pane? Runtime-specific:
        each runtime knows its own ready signal. Claude Code's ready UI shows its
        version banner and a persistent "? for shortcuts" status line; a pane at a
        bare shell prompt, an error, or a first-run consent screen is NOT live.

        LIVE-FIRE CONFIRMED (real claude v2.1.214): the READY_MARKERS
        were watched matching a real ready pane, and "Welcome to Claude Code" (the
        old guess) was watched NEVER appearing and removed. A consent screen is
        deliberately NOT live here — see waiting_for_human().
        """
        if any(bad in screen for bad in self.DEAD_MARKERS):
            return False                       # a failed launch is never live
        if self.waiting_for_human(screen):
            return False                       # blocked on consent — not up yet
        return self.shows_ready_ui(screen)

    def shows_ready_ui(self, screen: str) -> bool:
        """The POSITIVE half of is_live, on its own: is this runtime's UI on the
        screen at all? Separated out for triage.work_state, which
        must NOT use is_live: is_live also fails on DEAD_MARKERS, and one of those
        is "Traceback" — which healthy agents print constantly. Asking is_live
        "can I dispatch to this agent" would answer no for a free agent that had
        just run a failing test. Runtime-specific by construction: a second
        runtime knows its own ready markers, and triage knows none of them."""
        from .harness import task_list_evidence
        if task_list_evidence(screen):
            return False  # a live new-task composer is not ready for task input
        if any(mark in screen for mark in self.READY_MARKERS):
            return True
        if self._background_footer(screen):
            return True
        # Codex's positive signal is a structured status line rather than a
        # stable literal. Tail-only: an agent discussing that line in scrollback
        # is not evidence that the runtime is currently ready.
        from . import harness as harness_mod
        tail = "\n".join((screen or "").splitlines()[-10:])
        return any(re.search(pattern, tail)
                   for pattern in harness_mod.ready_patterns())

    def _background_footer(self, screen: str) -> bool:
        """Is the mode line with a background-work count drawn AS THE FOOTER?

        The words alone prove nothing: an answer, a typed message or this source
        file can hold the whole line. The place does. The footer sits under the
        composer (its `❯` row or its rule), and only indented notices come below
        it. An answer always has the composer below it, and a runtime that died
        leaves its last footer above a shell prompt; both start at column 0."""
        rows = (screen or "").rstrip().splitlines()
        for i in range(len(rows) - 1, max(-1, len(rows) - 9), -1):
            if self.BACKGROUND_FOOTER.match(rows[i]):
                while i and not rows[i - 1].strip():
                    i -= 1
                if not i or not rows[i - 1].startswith("─" * 10):
                    return bool(i and rows[i - 1].startswith("❯"))
                # An answer can draw a divider too. Trace the lower rule back
                # through wrapped input, stopping at the first non-input row.
                for j in range(i - 2, -1, -1):
                    if rows[j].startswith("❯"):
                        return True
                    if rows[j].strip() and not rows[j].startswith("  "):
                        break
                return False
            if rows[i].strip() and not rows[i].startswith("  "):
                return False
        return False

    def trust_prompt(self, screen: str) -> bool:
        """Is the folder-trust dialog up? Distinguished from waiting_for_human
        because this one the LAUNCHER may answer: the card already elected this
        workspace, so trusting it re-affirms a decision that is already made
        rather than making a new one. Every other first-run prompt still needs a
        person."""
        return (any(m in screen for m in self.TRUST_MARKERS)
                or any(self._repository_row(line) for line in (screen or "").splitlines()))

    def _repository_row(self, line: str) -> bool:
        return line.strip().removeprefix("\u276f").strip() == self.TRUST_REPOSITORY_ROW

    def unknown_prompt(self, screen: str) -> str:
        """Describe a chooser blocking a launch that st has no answer for, or "".

        Reports the question and the selected row only, so a path or a sign-in
        link elsewhere on the screen is not copied into a log. Tail-only, like
        awaiting_answer. The caller has already ruled out a live runtime."""
        lines = [line.strip() for line in (screen or "").splitlines() if line.strip()][-16:]
        if (not any(self.CHOOSER_FOOTER.search(line) for line in lines[-3:])
                or self.trust_prompt(screen) or self.waiting_for_human(screen)):
            return ""
        asked = next((line for line in reversed(lines) if line.endswith("?")), "no question found")
        chosen = next((line.removeprefix("\u276f").strip() for line in reversed(lines)
                       if line.startswith("\u276f")), "nothing")
        return f"{asked[:120]!r}, with {chosen[:80]!r} selected"

    def trust_numbered(self, screen: str) -> bool:
        """Is it the NUMBERED trust dialog, the one a bare `1` answers?"""
        return f"1. {self.TRUST_ACCEPT_ROW}" in (screen or "")

    def trust_selected(self, screen: str) -> bool:
        """Is the picker cursor (the composer glyph) ON the accepting row? The
        only state in which Enter may be pressed on the unnumbered dialog: on
        any other row Enter exits the agent."""
        return any(line.strip().startswith("\u276f")
                   and (self.TRUST_ACCEPT_ROW in line or self._repository_row(line))
                   for line in (screen or "").splitlines())

    def trust_answer(self) -> str:
        """The keystroke that accepts. Kept next to the markers so a runtime that
        renders a different dialog answers its own, and nobody hardcodes a "1"
        into the launcher."""
        return "1"

    def chrome_prompt(self, screen: str) -> bool:
        """Is the Chrome-consent screen up? Same shape as `trust_prompt`, and the
        launcher may answer it for the SAME reason: a card that set `chrome = true`
        already elected the browser integration, so confirming re-affirms a decision
        the operator made when they wrote the card rather than making a new one.

        Gated on the CARD at the call site, never here — a card that did not ask
        for chrome must never have a browser confirmed on its behalf, and this
        predicate cannot see the card."""
        return any(m in screen for m in self.CONSENT_MARKERS)

    def chrome_answer(self) -> str:
        """The keystroke that accepts: bare Enter. Next to the markers for the same
        reason `trust_answer` is — a runtime that renders a different dialog answers
        its own, and nobody hardcodes a keystroke into the launcher."""
        return ""

    def waiting_for_human(self, screen: str) -> bool:
        """A THIRD state between live and failed: a first-run prompt (e.g. the
        Chrome-extension consent) is up and blocking the ready UI. Neither "live"
        nor "crashed" — it needs a person. st agent new surfaces this specifically so a
        could-not-tell (2) reads as 'go answer the prompt', not 'it died'."""
        return any(c in screen for c in self.CONSENT_MARKERS)

    def awaiting_answer(self, screen: str) -> bool:
        """Is an interactive option-picker up and BLOCKING this pane? (aegis-qxc2)

        MEASURED 2026-07-20 (sattler): 7 of 10 workers were sitting on pickers at
        once, every one of them printing `?` in `st crew` — which was honest and
        useless. `?` means "I could not tell"; it does not tell a coordinator that
        an agent is stalled on a question only they can answer. Two agents sat on
        ANSWERED pickers for over an hour because a by-hand pane sweep missed them.

        These strings are runtime chrome, so they live here beside CONSENT_MARKERS
        and not in triage — triage stays runtime-blind by construction, and a
        second runtime draws its pickers differently.

        Both shapes were read off live panes with `capture-pane -p -e`, not quoted
        from a doc:
          unanswered  "Enter to select · ↑/↓ to navigate · n to add notes · Esc…"  (lowery)
          answered    "Ready to submit your answers?" over "❯ 1. Submit answers"   (billy, kelly)
        The second matters as much as the first: an answered picker is still
        blocking, and it is the one that silently ate an hour.

        Deliberately broad. A permission prompt or any other blocking chooser is
        also "this pane is waiting on a person", which is exactly the fact the
        coordinator needs; narrowing it to AskUserQuestion would re-hide the rest.

        Caller must hand this the STRIPPED view: the runtime colours these footers
        per WORD, so `Enter to select` arrives as
        `\x1b[38;5;246mEnter\x1b[39m \x1b[38;5;246mto\x1b[39m …` and a substring
        match silently stops matching — the same trap documented on READY_MARKERS.

        TAIL-ONLY, and not as a micro-optimisation. A picker's chrome is a FOOTER;
        the same words further up are an agent TALKING about pickers, not sitting
        on one. That is not hypothetical here — the bead that asked for this
        predicate quotes the marker string verbatim, so any agent reading it would
        match on a whole-screen search and report itself stalled. Every text
        predicate in triage.py is tail-only for this reason, one of them after a
        healthy agent was classified wedged for printing a traceback.

        TRAILING BLANKS ARE DROPPED FIRST. A fixed window off the raw bottom is
        fragile: kelly's real pane carried five blank lines under the picker, which
        pushed "Ready to submit your answers?" out of an 8-line tail and read as `?`
        — the exact agent this predicate exists to catch, missed by padding. Blank
        padding is not content, so it does not get to spend the window.

        TRUST_MARKERS COUNT TOO. The folder-trust dialog is a different dialog
        with the same consequence — a blocking chooser, before the ready UI, that
        `st agent new` normally auto-answers. If one is still up when `st crew` looks,
        the launcher did not answer it and that agent is stopped dead waiting for
        a person. Reporting it as `?` would be the very bug this predicate closes,
        one dialog over.

        EVERY HARNESS'S PICKERS COUNT, not only Claude Code's. This class is
        instantiated for every card regardless of its harness, so until that
        changes the markers above are matched against codex panes too — and
        codex's pickers share none of that text, so an agent stopped on one
        reported `?`. That is the same honest-and-useless verdict this predicate
        was written to remove, one program over. harness.picker_markers() is the
        union across the registry, so a program is covered by declaring its own
        measured chrome rather than by editing this method.
        """
        from . import harness as harness_mod
        lines = screen.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        tail = "\n".join(lines[-self._QUESTION_TAIL_LINES:])
        markers = (self.QUESTION_MARKERS + self.TRUST_MARKERS
                   + (self.TRUST_REPOSITORY_ROW,) + harness_mod.picker_markers())
        return any(m in tail for m in markers)

    def read_question(self, screen: str):
        """READ the blocking picker: its prompt, and its options verbatim (w30p2).

        awaiting_answer says THAT this pane is blocked; this says WHAT ON. That
        gap is what kept the coordinator on raw `capture-pane -p | tail -12`
        after aegis-c6hli shipped the detector, and reading those by eye is how
        an option-2 that had changed meaning between two prompts got answered
        twice.

        The parse lives in picker.py rather than here only because it is long.
        The CAPABILITY belongs to the runtime: these blocks are Claude Code's own
        chrome, exactly like QUESTION_MARKERS above, and a second runtime draws
        its pickers differently and would answer this with its own reader.

        Takes the same screen awaiting_answer does. Returns None when no whole
        option run can be read — a REFUSAL that the caller must not render as
        "nothing is being asked" (see reads_a_question).
        """
        from . import picker
        return picker.parse(screen)

    def auth_dead(self, screen: str) -> bool:
        """Is this pane showing the runtime's LOGIN EXPIRED banner? (aegis-arma)

        The state this names: the operator's shared credential expired (or was
        rotated by a re-login), so every API call this agent makes fails with
        `● Login expired · Please run /login` — while the ready UI stays up and
        the input box stays empty, which is `idle` to every other predicate.
        Measured 2026-07-22: one operator re-login left all 9 crew exactly like
        this; they were counted feedable, prompted, and dispatched into, and
        every send died against the same banner.

        Caller hands this the STRIPPED view, same contract as awaiting_answer:
        the runtime colours its chrome, and a substring under a colour run stops
        matching.

        TAIL-ONLY with trailing blanks dropped first (kelly's blank-padding
        lesson, awaiting_answer): the banner is the FAILED TURN's output, so on a
        live auth-dead pane it sits a few lines above the input box — measured at
        6 lines up with blanks dropped. The same words deeper in scrollback are
        history (possibly from an expiry already healed), or an agent TALKING
        about the banner — this predicate's own bead quotes it verbatim.

        LINE-ANCHORED, not a substring: only a line that BEGINS with the marker
        counts. The runtime renders the banner as its own response line at column
        0; a quoted copy almost never lands there — a `grep -n` over a dead
        pane's scrollback emits "sess: 1484:● Login expired · …", measured in the
        session that wrote this, and a substring match would have called the
        grepping agent auth-dead on the spot.
        """
        lines = screen.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        return any(ln.strip().startswith(m)
                   for ln in lines[-self._QUESTION_TAIL_LINES:]
                   for m in self.AUTH_MARKERS)

    def limit_reached(self, screen: str) -> bool:
        """Is this pane's MODEL out of usage budget? (the operator 2026-09-21)

        TAIL-ONLY, exactly like auth_dead above and for the identical measured
        reason: an agent DISCUSSING a usage limit — reading this source, grepping
        a log, quoting the banner to a colleague — is not an agent that has hit
        one, and a whole-screen substring match cannot tell those apart. The
        banner is the runtime's own current state, so it is in the tail or it is
        not the state.

        SUBSTRING within the tail rather than startswith, which is where this
        differs from auth_dead. The limit sentence is composed INTO a longer line
        (the binary carries it with a trailing reset clause — "resets in …"), so
        anchoring at column 0 would match the bare form and miss every real one.
        The tail window is what keeps that safe.
        """
        lines = [ln.lower() for ln in screen.splitlines()]
        while lines and not lines[-1].strip():
            lines.pop()
        return any(m in ln
                   for ln in lines[-self._QUESTION_TAIL_LINES:]
                   for m in self.LIMIT_MARKERS)


class StoplessRuntime:
    """A runtime that CANNOT deliver blocking stop hooks — the capability leak
    detector, and nothing else.

    IT USED TO BE CALLED CodexRuntime, on the belief that codex was such a
    program. codex is not (harness.CodexHarness.hooks, read out of codex's own
    Stop-hook source), and leaving the name would have made this repo's negative
    control a false claim about a real product — the exact "declared and never
    checked" shape it exists to catch. The name now says what the class IS
    rather than who we thought had the flaw.

    Its whole job: make the capability refusal testable with a positive control.
    lead-on-claude passes, lead-on-stopless refuses. A gate that only ever sees
    capable programs is a gate that has never been shown to close.
    """

    name = "stopless"

    def __init__(self, panes, resolve_settings: SettingsResolver) -> None:
        self._panes = panes
        self._resolve = resolve_settings

    def hooks(self, card: Agent) -> HookSpec:
        return HookSpec(blocking_stop=False)   # the capability it lacks

    def compose(self, card: Agent) -> str:
        require_capability(self, card, consequence="Nothing launched.")  # refuses lead/administrator
        settings_path = self._resolve(card)
        if not settings_path:
            raise SettingsError(
                f"could not materialize settings for {card.name} "
                f"(role {card.role!r}); refusing to launch a settings-less agent."
            )
        launch = f"SHANTY_AGENT={card.name} stopless --settings {settings_path}"
        assert "--settings" in launch, "compose produced a settings-less launch"
        return launch

    def start(self, card: Agent, pane: str) -> None:
        # BARE BY DESIGN — a launch command line, not prose. Same as
        # ClaudeRuntime.start above (aegis-5vxmz).
        # allow_shell: the launch line is typed INTO A FRESH BASH PANE on
        # purpose — that is what starting an agent IS. The send guard
        # (tmux.PaneNotAgent) refuses shells for message traffic, and this
        # is the one caller for which a shell is the correct target.
        self._panes.send(pane, self.compose(card), allow_shell=True)
