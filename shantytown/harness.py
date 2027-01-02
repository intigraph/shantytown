"""harness — WHICH agent program a card runs, and everything that is specific to it.

The operator, 2026-07-19: the agent harness should be mappable, *"like claude code"* —
i.e. Claude Code is ONE harness, not the shape of the world. Until now it was the
shape of the world in two separate places, and they were not next to each other:

    runtime.ClaudeRuntime.compose()  hardcoded the `claude` binary and its flags
    runtime.settings_for_role()      emitted Claude Code's hooks schema — its own
                                     docstring said so ("a second runtime emits
                                     its own format") and then there was nowhere
                                     for that second format to live.

Those two are ONE decision wearing two hats: if you launch `codex`, you do not
write a Claude Code settings.json, and if you write a Claude Code settings.json,
`--settings` is the flag that reads it. Splitting them across two functions is how
you get a launch composed for one program pointed at a config file for another. So
a Harness owns BOTH:

    launch()   the argv (env + binary + flags + how the settings file is passed)
    settings() the CONTENT of the file that argv points at

THE SECOND HARNESS LANDED (codex), and it moved the seam. `launch()` +
`settings()` was enough while Claude Code was the only program, because the rest
of st quietly agreed with it: the emitter wrote `<role>.settings.json` and JSON
bytes, the compose invariant asserted the literal string `--settings`, the live
reader grepped a cmdline for `--settings`, and the artifact reader parsed Claude
Code's hook schema. Four more places that were Claude Code wearing a generic
name. codex has NO settings flag at all — it reads config.toml out of
$CODEX_HOME — so every one of those four would have quietly answered for the
wrong program. They are now the harness's too:

    settings_name()/agent_settings_name()   WHAT the artifact is called
    render()                                WHAT BYTES it holds (json / toml)
    carries_settings()                      the compose invariant, in ITS argv
    settings_in_cmdline()                   finding it on a RUNNING process
    read_stop_directions()                  reading the routing back off disk
    provision()                             anything the file alone cannot do

The rule the codex work should be judged against, and the reason for the reading
list in codex.py: a guess about somebody else's CLI flags is exactly the kind of
thing that looks shipped and has never run (this repo's `python` vs `python3`,
the unmeasured ready markers, "Welcome to Claude Code"). Every codex fact here
was read out of codex's own source, with the file named beside it.

WHAT IS STILL CLAUDE-SHAPED, named rather than pretended away: the PANE-READING
predicates (READY_MARKERS, TRUST_MARKERS, CONSENT_MARKERS, the auth-dead banner)
live on ClaudeRuntime and are matched against a captured pane. They are the same
KIND of per-program fact as the argv — but a marker is a claim about a UI's
literal text, and this repo's own rule (runtime.READY_MARKERS' comment) is that a
marker never observed passing is not a marker. There is no codex on this host to
watch, so none are written. The honest consequence: `st agent new` on a codex card
verifies liveness with Claude Code's markers, matches nothing, and reports
could-not-tell (2) for an agent that may be fine. That is a WRONG-BUT-LOUD
answer, which is the one this repo prefers to a confident wrong one.

A card with no `harness` field means "claude" — every card that never said
otherwise, and the default is the answer for an UNSET field, never a fallback for
an unrecognised one.
"""
from __future__ import annotations
from dataclasses import dataclass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Protocol, runtime_checkable, TYPE_CHECKING

from .protocols import Agent

if TYPE_CHECKING:
    # Type-only: the capability declaration returns runtime.HookSpec, but harness
    # must not import runtime at module load (the import graph is one-directional —
    # runtime imports harness, never the reverse; see settings() below). The real
    # value is produced by a call-time import inside hooks().
    from .runtime import HookSpec

# The default, and the answer for every card that does not say otherwise.
DEFAULT = "claude"


class UnknownHarness(Exception):
    """A card names a harness we cannot host. It is a REFUSAL, not a fallback:
    launching the default because we did not recognise the card's request would
    start the wrong program with the wrong settings and report success."""


class Unsupported(Exception):
    """A required launch contract cannot be honored by the selected program.

    Optional saved preferences are handled by harness_options: unsupported
    options are retained and reported without becoming command-line flags.
    Identity, permission posture and required capabilities still refuse.
    """


def _bound_job(record, name, harness):
    """Only a current ledger binding distinguishes a job from a crew launch."""
    from . import ephemeral as eph
    return (isinstance(record, dict)
            and record.get("name") == name
            and record.get("harness") == harness
            and record.get("job") in eph.JOBS
            and record.get("state") in (eph.LAUNCHING, eph.LIVE))


def _crew_launch_identity(card, root):
    """Carry a selected CLI credential path, never its contents, into either process."""
    from .crew_credentials import cli_environment, cli_launch_enabled
    try:
        values = cli_environment(root, card.name)
        sanitize = cli_launch_enabled(root)
    except (OSError, ValueError):
        raise Unsupported("crew credential launch configuration unavailable") from None
    if not values:
        if not sanitize:
            return "", ""
        # Resolve inheritance in the child shell, not the composing process:
        # tmux/daemon environments can differ from the caller environment.
        # Pure lexical normalization matches managed_cli_path, including //
        # roots; it neither resolves links nor opens credential targets.
        normalize = shlex.join([sys.executable, "-c",
            "import os; print('/' + os.path.abspath(os.environ.get("
            "'QUIPU_AUTH_TOKEN_FILE', '')).lstrip('/'), end='')"])
        return (
            f'$(case "$({normalize})" in '
            '/run/user/*/shantytown-credentials/*) '
            'printf "%s" "-u QUIPU_AUTH_TOKEN_FILE ";; esac) ', "")
    return "-u QUIPU_AUTH_TOKEN -u QUIPU_AUTH_TOKEN_FILE ", "".join(
        f"{key}={shlex.quote(value)} " for key, value in values.items())


def require_role_harness(card, root=None) -> None:
    """Enforce an opt-in deployment role/harness admission policy."""
    if root is None:
        return
    from .config import load_or_default
    cfg, _err = load_or_default(root)
    required = cfg.harness_required_by_role.get(getattr(card, "role", None))
    if required is None:
        return
    actual = name_for(card, root=root)
    if actual != required:
        raise Unsupported(
            f"card {card.name!r} role={card.role!r} resolves harness {actual!r}, "
            f"but this deployment requires {required!r} for that role")


@dataclass(frozen=True)
class Usage:
    """Absolute token totals from one transcript; absence is ``None``, not zero."""
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0


def _count(value: object) -> int:
    return value if isinstance(value, int) and value >= 0 else 0


# The ledger's ``usage.counting_version``. Records without the field were
# written by version 1, which summed the usage of every transcript line and so
# counted one API message once per content block (about 3x on one Mac session).
# Old records are not rewritten; a reader compares versions instead.
USAGE_COUNTING_VERSION = 2


def claude_message_usages(session_path: str | Path, aliases: dict | None = None) -> dict:
    """One usage dict per API message in a Claude transcript, keyed on message id.

    Claude Code writes each content block of a response (thinking, text, every
    tool_use) as its own ``assistant`` line, and every one repeats the message's
    full usage; streaming rewrites of one message repeat it again. Summing lines
    counted one message once per block, so the key is the message id (else the
    request id), and the LAST usage seen wins because a streamed message's final
    record carries its final output count. Only ``assistant`` lines count:
    ``api-request-blob`` lines replay earlier conversation and must add nothing.
    A line with neither id cannot be matched, so it counts alone, as before.

    One message's lines need not all carry both ids: keyed by message id on one
    line and only by request id on another, it counted twice. A line carrying
    both records the request id as an alias of the message id, and a request-id
    key already stored moves to the message id. ``aliases`` (request id to
    message id) may be shared across the files of one job; it is filled here.
    Raises OSError for an unreadable file."""
    found: dict = {}
    aliases = {} if aliases is None else aliases
    with Path(session_path).open(encoding="utf-8", errors="replace") as fh:
        for number, line in enumerate(fh):
            try:
                record = json.loads(line)
                message = record.get("message") or {}
                usage = message.get("usage") or {}
            except (ValueError, AttributeError):
                continue
            if not isinstance(usage, dict) or not usage:
                continue
            kind = record.get("type")
            if kind is not None and kind != "assistant":
                continue
            mid, rid = message.get("id"), record.get("requestId")
            mid = mid if isinstance(mid, str) and mid else None
            rid = rid if isinstance(rid, str) and rid else None
            if mid and rid:
                aliases[rid] = mid
                found.pop(rid, None)    # an earlier request-id-only line of it
            key = mid or (aliases.get(rid, rid) if rid else ("line", number))
            found.pop(key, None)        # re-insert: order follows the last record
            found[key] = usage
    return found


def usage_from_messages(usages) -> "Usage | None":
    """Totals over per-message usage dicts; None when there were none."""
    inp = cached = written = out = reasoning = 0
    seen = False
    for usage in usages:
        seen = True
        inp += _count(usage.get("input_tokens"))
        cached += _count(usage.get("cache_read_input_tokens"))
        written += _count(usage.get("cache_creation_input_tokens"))
        out += _count(usage.get("output_tokens"))
        reasoning += _count(usage.get("reasoning_output_tokens"))
    if not seen:
        return None
    return Usage(inp, cached, written, out, reasoning,
                 inp + cached + written + out + reasoning)


@runtime_checkable
class Harness(Protocol):
    """One agent program, and everything that is specific to it."""
    name: str

    def launch(self, card: Agent, settings_path: str, root=None) -> str:
        """The full command line for this card. MUST reference settings_path —
        the launcher's invariant (runtime.py) is that a composed launch always
        carries its settings or is not composed at all. HOW it references it is
        the harness's: a flag for Claude Code, an env export for codex, which is
        why the invariant is checked by carries_settings() below rather than by
        the launcher grepping for a flag name it invented."""
        ...

    def settings(self, role: str, root=None, agent: str | None = None) -> dict:
        """The CONTENT of the settings file `launch` points at, for a ROLE. This
        is the file format half — Claude Code's hooks schema is Claude Code's,
        and a second harness emits its own."""
        ...

    def settings_name(self, role: str) -> str:
        """The artifact's path RELATIVE TO <root>/settings — name and extension
        both, because a harness that writes TOML must not be handed a `.json`
        filename by a caller that assumed. May contain directories."""
        ...

    def agent_settings_name(self, agent: str) -> str:
        """Same, for the PER-AGENT override that wins over the role's file
        (GitHub #17). Two names rather than one parameterised one because they
        are two different questions and a harness may answer them differently."""
        ...

    def render(self, settings: dict, existing: str = "", root=None) -> str:
        """The BYTES to write, given what is already on disk.

        Serialization AND merge together, because they are one decision: st owns
        the hook events it emits and replaces those wholesale (a stale stop
        direction surviving a rewrite is exactly the drift `role set` exists to
        remove); everything else in the file is the operator's and survives. A
        harness that could serialize but not merge would force the caller to
        parse a format it does not know."""
        ...

    def read_stop_directions(self, text: str) -> "set[str] | None":
        """The stop directions an emitted artifact carries — a subset of
        {"send", "drain"} — or None for CANNOT TELL.

        None is NOT an empty set, and every implementation owes that contract: a
        file we could not parse is not a file with no hooks. The reader is the
        harness's because the format is."""
        ...

    def read_usage(self, session_path: str | Path) -> Usage | None:
        """Read absolute session token totals, or UNKNOWN when no record exists.

        This belongs to the harness: Claude records deltas per assistant
        message, while Codex records cumulative snapshots.  A generic parser
        would either miss one or multiply the other (aegis-8c1cv).
        """
    def read_bash_guard(self, text: str) -> "str | None":
        """The deployment Bash guard COMMAND an emitted artifact carries, "" for
        none, or None for CANNOT TELL.

        THREE STATES, NOT TWO, and the middle one is the whole reason this
        exists (aegis-610jv). Before it, `roles --check` reported `hooks: ok` on
        the stop routing alone, so a codex agent with NO bd-store-guard and NO
        crew-only-guard checked out green — the surface whose job is catching
        unwired governance could not see this guard at all. "" says READ IT,
        THERE IS NONE; None says COULD NOT READ. Rendering None as "" would be
        a false clear, which is the failure this repo keeps paying for.

        It must read the MATCHER and not merely the presence of a PreToolUse
        block: a group scoped to another tool name leaves Bash unguarded, and a
        presence-only reader would call that wired — aegis-ac5x's own defect,
        committed by the checker built to catch it."""
        ...

    def read_pre_edit_guard(self, text: str) -> "str | None":
        """The edit-policy guard command, "" when absent, None when unreadable."""
        ...

    # The ENVIRONMENT VARIABLE this program's settings ride on, or None for a
    # program that takes a flag instead.
    #
    # It is declared because ARGV IS NOT THE LAUNCH LINE (internal-ref).
    # `CODEX_HOME=<dir> codex …` is a SHELL ASSIGNMENT: the shell consumes it into
    # the child's environment and it never appears in argv. So a reader that
    # scrapes a live process's command line sees `node …/codex --model …` with no
    # pointer in it at all, and concludes the agent carries no hooks — the
    # hookless-zombie verdict, delivered against a perfectly wired agent.
    #
    # Naming the var HERE rather than in the process reader is the point: the
    # reader must not have to know which harness it is looking at, or it becomes
    # the thing it is checking — one program's mechanism, applied to everybody.
    settings_env_var: "str | None"

    # BLOCKING-PICKER CHROME for this program — the footer text that says "this
    # pane is stopped, waiting for a person" (see runtime.awaiting_answer).
    #
    # EMPTY IS A LEGITIMATE VALUE and means NOBODY HAS WATCHED ONE, never "this
    # program has no pickers". A marker never observed matching is not a marker
    # (READY_MARKERS' rule); the honest state for an unwatched program is a loud
    # could-not-tell, not a confident guess.
    #
    # Matched TAIL-ONLY by the caller, which is what makes it safe for these to
    # be ordinary English: a picker's chrome is a FOOTER, and the same words
    # further up a pane are an agent TALKING about pickers, not sitting on one.
    picker_markers: "tuple[str, ...]"

    # Measured persistent chrome that proves this program's ready UI is present.
    # Patterns are matched against the pane TAIL by runtime.shows_ready_ui; an
    # empty tuple means unmeasured, never "this program has no ready UI".
    ready_patterns: "tuple[str, ...]"

    # CHROME THAT MEANS "WHAT I JUST SENT IS STILL IN THE INPUT BOX, UNSUBMITTED".
    #
    # A send is two facts, and st has always reported the first as if it were the
    # second: the KEYSTROKES went to the pane, and the message was SUBMITTED. On a
    # TUI that absorbs a large write as a paste, the first is true and the second
    # is false — the body sits in the box, the agent never sees it, and the sender
    # is told it was delivered. Same false-success family as the other checks this
    # fleet has paid for: the tool reported exactly what it did, and what it did
    # was not what the caller asked.
    #
    # Empty means NOBODY HAS MEASURED THIS PROGRAM'S SIGNATURE — never "this
    # program always submits". Matched tail-only by the caller.
    stranded_markers: "tuple[str, ...]"

    def settings_in_cmdline(self, cmdline: str) -> "str | None":
        """The settings artifact a RUNNING process was launched with, read off
        its command line — or None if this launch is not one of ours. This is
        what makes the foreign-launcher check (runtime.live_wiring) work for a
        program whose settings ride an env export instead of a flag.

        `cmdline` here means the RECONSTRUCTED launch line — argv with the
        harnesses' settings_env_var assignments folded back in (tmux.cmdline) —
        precisely because argv alone cannot answer this for an env-pointer
        program."""
        ...

    def carries_settings(self, launch: str, settings_path: str) -> bool:
        """Does this composed launch actually point at that artifact? The
        compose invariant, asked of the program that owns the syntax."""
        ...

    def provision(self, settings_path: str, root=None,
                  workspaces=()) -> "list[str]":
        """Anything the artifact alone cannot do, run after it is written.
        Returns human-readable notes for the operator (empty is the normal
        answer). It exists because codex needs one — its home directory holds
        credentials as well as config — and inventing that seam at the call site
        would have made the emitter know which harness it was serving.

        `workspaces` are the workspace directories of the cards this artifact was
        just written for. codex needs them because it gates on a per-(home,
        directory) TRUST DIALOG, and an agent launched into that dialog is not
        running at all (see codex.trust_projects). A harness that does not gate
        on the directory ignores them."""
        ...

    #: What st types into a live pane to clear this program's context in place,
    #: or None if this program has no measured way to do that. Declared on the
    #: harness because it is a property of the PROGRAM, exactly like the ready
    #: markers and the stop-hook capability beside it.
    clear_command: "str | None"
    #: Screen text that proves a bypassed session is STILL bypassed. Empty =
    #: unmeasured, which cycle.plan reads as "do not risk it".
    bypass_markers: tuple

    def hooks(self, card: Agent) -> "HookSpec":
        """The CAPABILITY declaration the gate keys on: can the program this
        harness launches deliver a blocking stop hook to the MODEL?

        It lives HERE, on the harness, because it is a property of the PROGRAM —
        and the program is what the card selects (for_card), NOT the Runtime the
        CLI happens to construct. That mismatch was the whole of aegis-85ox: the
        gate asked a hardcoded ClaudeRuntime while the launched program came from
        card.harness. A capability declared on the object the card cannot pick is
        a gate that cannot see what it is gating."""
        ...


class ClaudeHarness:
    """Claude Code. First-class, and — for now — the only one.

    Both halves moved here verbatim from runtime.py; every comment explaining WHY
    a flag or a hook is there moved with it, because those comments are measured
    incidents (the --no-chrome consent screen, the SHANTY_ROOT belt, the yupana
    guard's fail-open) and separating a rule from its reason is how the rule gets
    "cleaned up" by the next reader.
    """

    name = "claude"
    # A FLAG, not an export — so there is nothing to recover from the environment
    # and the reconstructed launch line is just argv.
    settings_env_var = None
    # Claude Code's picker chrome is NOT repeated here. It lives on ClaudeRuntime
    # (QUESTION_MARKERS / TRUST_MARKERS), where it is also used by the consent and
    # trust auto-answer paths, and awaiting_answer already checks it directly.
    # Copying it across would create a second definition of the same strings, and
    # the failure mode of a rotted marker is silence — CONSENT_MARKERS rotted once
    # already and the test that caught it exists for that reason.
    picker_markers = ()
    ready_patterns = ()
    # Extra seconds the launch observer waits for this harness's ready UI, on
    # top of the shared _LIVE_ATTEMPTS x _LIVE_DELAY window (about 5s). Zero
    # keeps the shared window; a harness whose healthy cold start is measured
    # near or past it says so here instead of failing every launch.
    startup_allowance_s = 0.0
    # MEASURED 2026-10-28 on the Mac (aegis-g9w): an ephemeral job prompt sent
    # in one burst sat in the composer as `[Pasted text #1 +N lines]`, never
    # submitted, while st counted it delivered; one later Enter started it. The
    # number and line count vary, so the marker is the stable prefix.
    stranded_markers = ("[Pasted text #",)
    # THE CLEAR COMMAND — what st types into a LIVE pane to empty its context
    # without touching the process (aegis-3laza's successor, the operator 2026-09-21).
    #
    # The original module docstring says an agent cannot clear itself, and that
    # is still true and still the point: `/clear` is user-invoked, so the agent
    # with the best signal about its own degradation has no way to act on it. It
    # does NOT follow that the command is unusable — st is not the agent. st is
    # outside the session, typing at the same prompt the operator types at, which
    # is exactly the actor `/clear` was always waiting for. What was missing was
    # never the authority, it was somebody to press the key.
    clear_command = "/clear"
    # Can this harness PROVE, from a captured pane, that bypass survived a clear?
    #
    # MEASURED, 2026-09-21, from a live pane on the worker host (claude 2.1.x,
    # launched --dangerously-skip-permissions): the footer renders
    #
    #     ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents
    #
    # Only the words are matched, never the glyphs. The ⏵⏵ prefix is decoration
    # and decoration is what gets restyled between releases; a marker that
    # depends on it stops matching SILENTLY, which here would mean quietly
    # routing every bypassed card away from the soft path and nobody noticing
    # that a feature had switched itself off. That trap is documented on
    # READY_MARKERS and has been sprung on this repo before.
    #
    # EMPTY WOULD MEAN UNMEASURED, not "cannot happen" — the same convention as
    # stranded_markers above — and it is load-bearing either way: cycle.plan
    # refuses the soft path for any card running on bypass unless this can
    # answer, so an emptied tuple degrades safely to replacing the process
    # rather than guessing that bypass survived.
    bypass_markers = ("bypass permissions on",)

    @staticmethod
    def _remote_control(root=None) -> bool:
        """The deployment's explicit Remote Control posture.

        Absent stays ``True`` for compatibility with the operator's 2026-07-19
        default-on decision.  A deployment can now record either posture under
        ``[env] SHANTY_REMOTE_CONTROL``; malformed values refuse the launch
        instead of silently exposing a session off-host or silently making it
        unreachable.
        """
        from .deployment import deployment_default
        raw = deployment_default(root, "SHANTY_REMOTE_CONTROL")
        if raw is None:
            return True
        value = raw.strip().lower()
        if value in ("true", "1", "yes", "on"):
            return True
        if value in ("false", "0", "no", "off"):
            return False
        raise Unsupported(
            "SHANTY_REMOTE_CONTROL must be true or false; refusing to guess "
            f"the external-relay posture from {raw!r}")

    def launch(self, card: Agent, settings_path: str, root=None, *, prepare=True) -> str:
        # --no-chrome: crew agents do not use the Chrome integration, and WITHOUT
        # this a first-run claude stops at a "Claude in Chrome extension detected"
        # consent prompt that BLOCKS the ready UI — so st agent new's verify never sees
        # live and returns could-not-tell (2) for an agent that would be fine.
        # Live-fire confirmed (aegis-84z1): `claude --no-chrome` goes straight to
        # the ready UI, is_live True. This is the prod 0-path fix.
        # Remote Control ON BY DEFAULT (the operator 2026-07-19). A fleet you cannot reach
        # is a fleet you cannot run: this session sat unreachable for a day with an
        # unsubmitted prompt in its input line and no way to drive it from outside
        # (the gastown weaver stall). Naming the session after the agent is what
        # makes a 6-agent fleet addressable rather than a wall of anonymous panes.
        # Default, not opt-in — an agent you forgot to enable it on is exactly the
        # one you will need to reach.
        # OPT-IN PER CARD (aegis-neffw, the operator asked for the capability). The
        # DEFAULT stays --no-chrome, so every agent that does not ask for a
        # browser keeps the aegis-84z1 fix: flipping this globally re-breaks
        # `st agent new`'s liveness verify fleet-wide, which is the exact 0-path
        # failure 84z1 was filed to repair. `--chrome` is one agent's decision on
        # one card, never a default anybody inherits.
        from . import harness_options
        harness_options.warn_unsupported(card, self.name)
        from .memory_lifecycle import launch_settings
        chrome = "--chrome" if harness_options.chrome(card) else "--no-chrome"
        flags = chrome
        from . import ephemeral
        job = ephemeral.read(root, card.name) if root and ephemeral.is_ephemeral_name(card.name) else None
        overridden = job and job.get("max_context_k_overridden")
        if overridden:
            # The final per-agent settings can add environment values after
            # admission, and Claude gives the environment priority over argv.
            settings = Path(settings_path)
            env = json.loads(settings.read_text()).get("env", {}) if settings.is_file() else {}
            key = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
            if key in os.environ or key in env:
                raise Unsupported(f"{key} overrides --autocompact")
            window = job.get("autocompact_k")
            if type(window) is not int or window <= job["max_context_k"]:
                raise ValueError("missing or invalid Claude auto-compact window")
            flags += f" --autocompact {window}k"
        from .job_tools import selected as job_profile
        profile = job_profile(root, card.name)
        from .workspace_kit import mcp_path
        kit = mcp_path(card.workspace, card.name) if card.workspace else None
        if profile is not None or (kit is not None and kit.name != ".mcp.json"):
            flags += " --strict-mcp-config --mcp-config " + shlex.quote(str(kit))
        if profile is not None:
            if not profile["skills"]:
                flags += " --disable-slash-commands"
        if not _bound_job(job, card.name, self.name) and self._remote_control(root):
            flags += f" --remote-control {card.name}"
        # --dangerously-skip-permissions is OPT-IN per agent (card.dangerous), never
        # global — a crew worker that must act without prompts sets it on its own
        # card; nobody else inherits it (the pilot, aegis-qdal.5).
        if card.dangerous:
            flags += " --dangerously-skip-permissions"
        settings_path = launch_settings(settings_path, prepare=prepare)
        # HONOUR THE CARD'S MODEL AT LAUNCH (GitHub #17, the other half of #9).
        # The field was persisted so a restart would not silently revert to the
        # default — and then the launcher never read it, so it reverted anyway.
        # A card that names a model and an agent that ignores it is worse than no
        # field: it reads as configured. Now resolved card -> role -> fleet
        # (resolve_model), so a deployment can set one model for a whole tier
        # without stamping it onto every card — and a card still beats both.
        model = resolve_model(card, root)
        if model:
            flags += f" --model {shlex.quote(model)}"
        model_env = f"SHANTY_MODEL={shlex.quote(model)} " if model else ""
        if profile is not None and not profile["claude_ai_connectors"]:
            model_env += "ENABLE_CLAUDEAI_MCP_SERVERS=false "
        # BOBBIN_ROLE is how yupana's policy guard resolves WHICH scope applies
        # (yupana#20: tenant is resolved --tenant, then BOBBIN_ROLE; scopes live
        # in .bobbin/config.toml under [yupana.policy.scopes.<role>] — the
        # section was [hank.policy.*] before the v0.6.0 rename, and a config
        # under the old section name projects NO scopes rather than erroring).
        # Exporting it per
        # agent is what lets ONE hook registration serve every role — without it
        # the guard has no scope to enforce and every agent is ungoverned.
        # SHANTY_ROOT is the BELT to --settings' braces, and it exists because of a
        # measured incident (aegis-nipg, sattler 2026-07-19). --settings is read ONCE,
        # at launch: when the Stop hook was later corrected on disk to carry an
        # absolute --root (c3fb472), every ALREADY-RUNNING agent kept the old unrooted
        # command forever. kelly's own pane showed it —
        #     stop_event send: no such agent: kelly (looked in
        #     <workspace>/crew/<agent>/.shanty/crew/<agent>.json)
        # — the cwd/.shanty default, resolved against the agent's OWN workspace, which
        # has no .shanty. The agent still looked "up" in `st crew`, still worked, still
        # committed; only its stop events vanished, so the administrator at the root of
        # the tier was silently deaf to it. Reproduced by mechanism from another
        # worker's cwd (rooted -> "persisted ev-2 to sattler", exit 0; unrooted ->
        # the same LookupError, exit 1).
        #
        # stop_event resolves root as `--root`, else $SHANTY_ROOT, else cwd/.shanty. A
        # hook that has lost its --root therefore lands in the RIGHT store anyway once
        # the env carries it, because the env is read at hook-run time, not baked into
        # a settings snapshot. That is the whole point: this makes the NEXT settings
        # change survivable for agents launched before it. It does not make a stale
        # settings file DETECTABLE, and must not be mistaken for the parts that do:
        # nipg items 1-2 are the launch stamp (launched.py, surfaced as the `settings`
        # column in `st crew`) and `role set` naming the live agents its rewrite did
        # NOT reach (_report_who_the_rewrite_did_not_reach). Both have since landed —
        # all three legs of that bead are closed. This one is the belt, not the detector.
        from .runtime import _settings_env
        credential_options, credential_env = _crew_launch_identity(card, root)
        from .task_attribution import shell as attribution_shell
        attribution_env = attribution_shell(card, root)
        carried_env = "".join(
            f"{key}={shlex.quote(value)} "
            for key, value in _settings_env(card.role, root).items()
            if key != "BOBBIN_ROLE" and (not credential_env or key != "QUIPU_AUTH_TOKEN"))
        from .grants import environment as grant_environment
        carried_env += "".join(f"{key}={shlex.quote(value)} "
                               for key, value in grant_environment(root, card.name).items())
        root_env = f"SHANTY_ROOT={Path(root).resolve()} " if root else ""
        # A job's uv cache leaves with its worktree (ephemeral.job_uv_cache_env).
        if job:
            root_env += "".join(f"{key}={shlex.quote(value)} "
                                for key, value in ephemeral.job_uv_cache_env(root, job).items())
            from .job_tmp import claude_env as scratch_env
            root_env += "".join(f"{key}={shlex.quote(value)} "
                                for key, value in scratch_env(job).items())
        # Carry the same declared actor for Seeds and the legacy tracker.
        # This is attribution, not an authenticated signing identity.
        # BEADS_ACTOR is WHO the tracker records for a create/close/reassign
        # (GitHub #24). Without it every agent's bd events are written as $USER —
        # `ubuntu` for the whole fleet — so an assignment that flipped between two
        # agents could not say who did it. The card already knows the name; the
        # audit trail just never got told.
        # THE ROLE SET, CARRIED (GitHub #37). st passes it through OPAQUELY: no
        # trait logic here, and none anywhere on the launch path. That is the
        # architectural line the whole trait model rests on — quipu DESCRIBES a
        # role, st CARRIES the set, the admin INTERPRETS it. The moment st starts
        # deciding what a role set MEANS in order to launch it, the closed enum
        # grows back one layer down, in the place hardest to see.
        #
        # ST_ROLES is emitted even when the set is just the tree position, so an
        # agent's own view of itself does not depend on whether its card has been
        # migrated yet. ST_REPORTS_TO/ST_ROLE_DOMAIN are omitted when absent rather
        # than emitted empty: an empty env var reads as a declared empty answer.
        st_roles = f"ST_ROLES={','.join(card.effective_roles())} "
        st_domain = f"ST_ROLE_DOMAIN={card.domain} " if card.domain else ""
        st_reports = f"ST_REPORTS_TO={card.reports_to} " if card.reports_to else ""
        from .job_ssh import claude_env
        # Isolation introduces a noninteractive shell: replace it after setup so
        # tmux observes the agent as the foreground process-group leader.
        launch = (
            f"exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS {credential_options}{claude_env(root, card.name)}{carried_env}{credential_env}{attribution_env}{root_env}SHANTY_AGENT={card.name} BOBBIN_ROLE={card.role} "
            f"BEADS_ACTOR={card.name} SEEDS_ACTOR={card.name} {st_roles}{st_domain}{st_reports}{model_env}"
            f"CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude {flags} --settings {shlex.quote(str(settings_path))}"
        )
        if overridden:
            # A long-lived tmux server can have a different environment
            # from the dispatcher that admitted the job.
            launch = ('{ test -z "${CLAUDE_CODE_AUTO_COMPACT_WINDOW+x}" || '
                      '{ echo "CLAUDE_CODE_AUTO_COMPACT_WINDOW conflicts with job budget" >&2; false; }; '
                      '} && ' + launch)
        # Launch IN the agent's workspace so Claude Code auto-loads its .mcp.json +
        # CLAUDE.md from there — the launcher wires the agent's servers + charter
        # WITHOUT ever reading their (secret-bearing) contents. cd prefix, so the
        # single send-keys still delivers one line.
        if card.workspace:
            launch = f"cd {card.workspace} && {launch}"
        return launch

    def settings(self, role: str, root=None, agent: str | None = None) -> dict:
        # The Claude-Code-specific half, imported at call time to keep the import
        # graph one-directional (runtime imports harness, never the reverse).
        from .runtime import claude_settings_for_role
        from .hook_bundles import apply as apply_bundles
        # Registered hook bundles (aegis-68j0ys) are appended HERE, the one seam
        # every emit passes through, so a regeneration cannot drop them.
        settings = (claude_settings_for_role(role, root=root) if agent is None else
                    claude_settings_for_role(role, root=root, agent=agent))
        return apply_bundles(settings, role, "claude", root)

    def settings_name(self, role: str) -> str:
        return f"{role}.settings.json"

    def agent_settings_name(self, agent: str) -> str:
        # PER-AGENT FIRST (GitHub #17). All workers sharing one file meant nothing
        # could differ per agent — so a card's own model, permissions or hooks had
        # nowhere to land.
        return f"agent-{agent}.settings.json"

    def render(self, settings: dict, existing: str = "", root=None) -> str:
        # indent=2, sort_keys=True and NO trailing newline: the bytes nine live
        # agents' hook files are already written in. This moved here from
        # cli._emit_role_settings unchanged, and changing it would rewrite every
        # settings file in every store on the next `role set` for no reason.
        #
        # apply_carried_env runs AFTER the merge, the same shape and for the same
        # reason as codex.render's _apply_mcp_approval: `env` is a MERGED
        # container, so a carried key st has stopped emitting has nothing to
        # replace it and would latch at its old value (aegis-936dop).
        from .runtime import apply_carried_env, check_dp_metrics_migration
        previous = _load_json(existing)
        previous_env = previous.get("env")
        requested_env = settings.get("env")
        check_dp_metrics_migration(
            previous_env if isinstance(previous_env, dict) else {},
            requested_env if isinstance(requested_env, dict) else {})
        return json.dumps(
            apply_carried_env(merge_one_level(previous, settings),
                              settings),
            indent=2, sort_keys=True)

    def read_stop_directions(self, text: str) -> "set[str] | None":
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None
        found: set[str] = set()
        try:
            for block in data["hooks"]["Stop"]:
                for hook in block["hooks"]:
                    cmd = hook.get("command", "")
                    # The unified entry PROVIDES the drain direction (rank 4
                    # delivers through the same stop_event drain). Without this
                    # line every administrator on the new chain reads as DEAF to
                    # `roles --check` and `st fleet tend` — a checker that cannot see
                    # the thing it is checking for is the exact defect those
                    # surfaces exist to catch.
                    if "shantytown.stop_policy" in cmd:
                        found.add("drain")
                        continue
                    if "shantytown.stop_event" not in cmd:
                        continue
                    for mode in ("send", "drain"):
                        # Match the token, not a substring: "send" must be the
                        # stop_event subcommand, not a stray word in a path.
                        if mode in cmd.split():
                            found.add(mode)
        except (KeyError, TypeError, AttributeError):
            # The file exists but is not shaped like settings we emitted. That is
            # a cannot-tell, not "no hooks" — see the protocol's contract.
            return None
        return found

    def read_usage(self, session_path: str | Path) -> Usage | None:
        """Sum one usage per API message: see ``claude_message_usages``."""
        try:
            messages = claude_message_usages(session_path)
        except OSError:
            return None
        return usage_from_messages(messages.values())

    def read_bash_guard(self, text: str) -> "str | None":
        from .runtime import BASH_MATCHER
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return None
        groups = hooks.get("PreToolUse")
        if not isinstance(groups, list):
            # Readable settings of ours, carrying no PreToolUse at all: an
            # observation ("" = no guard), not a failure to look (None).
            return "" if ("Stop" in hooks or "SessionStart" in hooks) else None
        from .runtime import is_trace_command
        try:
            for group in groups:
                if group.get("matcher") != BASH_MATCHER:
                    continue
                for hook in group["hooks"]:
                    cmd = hook.get("command", "")
                    # yupana's action trace shares this matcher and is NOT a
                    # guard: it never denies. Returning it here would report
                    # coverage to `roles --check` for a deployment that
                    # configured none — a false clear of exactly the kind the
                    # three-state contract above exists to prevent.
                    if cmd and not is_trace_command(cmd):
                        return cmd
        except (KeyError, TypeError, AttributeError):
            return None
        return ""

    def read_pre_edit_guard(self, text: str) -> "str | None":
        from .runtime import EDIT_MATCHER
        try:
            data = json.loads(text)
            hooks = data.get("hooks")
            if not isinstance(hooks, dict):
                return None
            groups = hooks.get("PreToolUse")
            if not isinstance(groups, list):
                return "" if ("Stop" in hooks or "SessionStart" in hooks) else None
            for group in groups:
                if group.get("matcher") != EDIT_MATCHER:
                    continue
                for hook in group["hooks"]:
                    command = hook.get("command", "")
                    if command:
                        return command
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        return ""

    def settings_in_cmdline(self, cmdline: str) -> "str | None":
        from .agy import is_agy_command
        if is_agy_command(cmdline):
            return None
        toks = cmdline.split()
        for i, t in enumerate(toks):
            if t == "--settings" and i + 1 < len(toks):
                return toks[i + 1]
            if t.startswith("--settings="):
                return t.split("=", 1)[1]
        return None

    def carries_settings(self, launch: str, settings_path: str) -> bool:
        return "--settings" in launch

    def provision(self, settings_path: str, root=None,
                  workspaces=()) -> list[str]:
        # Nothing. Claude Code reads the file the flag names and needs no second
        # artifact beside it — the workspace-level wiring (.mcp.json, the consent
        # settings) is provision.py's job and predates the harness split.
        # `workspaces` is ignored: Claude Code's folder-trust dialog is answered
        # at LAUNCH by the launcher (TRUST_MARKERS), not recorded in the settings
        # file, so there is nothing to write here.
        return []

    def hooks(self, card: Agent) -> "HookSpec":
        # Claude Code delivers blocking stop hooks — measured, load-bearing: a
        # lead/administrator's reports' stop events reach the MODEL via a blocking
        # Stop hook's `reason` (a non-blocking hook's stdout is discarded). This is
        # the SINGLE literal declaration of the capability now; ClaudeRuntime.hooks
        # forwards here rather than restating it, so the two cannot drift apart
        # (which is how the gate came to rubber-stamp a non-claude card, aegis-85ox).
        # Call-time import, same one-directional reason as settings() above.
        from .runtime import HookSpec
        return HookSpec(blocking_stop=True)


def codex_sessions_setup(daemon_home: Path, durable: Path) -> str:
    """Shell that points a card's codex `sessions/` at durable storage.

    aegis-tx4fiy. A card's CODEX_HOME lives under XDG_RUNTIME_DIR, which is
    tmpfs -- RAM. That is CORRECT for the app-server socket, the caches and the
    locks it holds, and wrong for `sessions/`, the one thing in there that is a
    record rather than a working file. An uncaptured rollout is destroyed by the
    next reboot, which is the unrecoverable session aegis-xfmon3 exists for.

    The whole home cannot simply be moved: the control socket lives in it and is
    already near the 108-byte sun_path ceiling. So only `sessions` is
    redirected. Codex writes rollouts THROUGH the symlink and leaves it intact
    -- measured against codex-cli 0.152.1, not assumed.

    TWO THINGS HERE ARE LOAD-BEARING AND BOTH LOOK OPTIONAL:

    1. The MIGRATION. `ln -sfn` onto an existing real directory does not replace
       it -- it creates the link INSIDE it, as `sessions/sessions`. Rollouts
       would keep going to tmpfs and nothing would look wrong. Every card that
       has already run codex has exactly that real directory.
    2. The trailing `|| true`. A durability improvement must never be the reason
       an agent fails to launch. If this fails, capture is still the safety net,
       which is why aegis-tx4fiy keeps the Stop hook and the kill-path captures
       rather than retiring them once this lands.

    Returned as shell rather than done in Python because compose() must stay
    free of side effects -- `st agent new --dry-run` renders this string and must not
    touch the filesystem.
    """
    dh = shlex.quote(str(daemon_home / "sessions"))
    dur = shlex.quote(str(durable))
    return (f"{{ mkdir -p {dur} && "
            f"if [ -d {dh} ] && [ ! -L {dh} ]; then "
            f"cp -an {dh}/. {dur}/ && rm -rf {dh}; fi && "
            f"ln -sfn {dur} {dh}; }} || true")


def codex_current_link_setup(target: str, current: Path) -> str:
    """Leave an identical updater pointer untouched; replace others atomically."""
    code = (
        "import os, sys, tempfile\n"
        "from pathlib import Path\n"
        "target, current = sys.argv[1], Path(sys.argv[2])\n"
        "try:\n"
        "    same = os.readlink(current) == target\n"
        "except OSError:\n"
        "    same = False\n"
        "if not same:\n"
        "    with tempfile.TemporaryDirectory(prefix='.current.shantytown-', dir=current.parent) as directory:\n"
        "        temporary = Path(directory) / 'current'\n"
        "        temporary.symlink_to(target)\n"
        "        os.replace(temporary, current)\n"
    )
    return shlex.join((sys.executable, "-c", code, target, str(current)))


def codex_standalone_binary(home: Path) -> Path:
    """Return the managed Codex binary, repairing a stale ``current`` link.

    Codex's updater can reach the role-owned packages directory through a
    per-card CODEX_HOME symlink and rewrite ``current`` to the absolute path it
    saw there.  That pointer dies with the runtime directory and takes every
    card sharing the role home with it.  A relative pointer is valid through
    both views, so normalize it before the launch prerequisite is checked.

    Only directories containing a ``codex`` payload are candidates.  The
    replace is atomic because multiple cards can repair the shared pointer at
    the same time.
    """
    standalone = home / "packages" / "standalone"
    current = standalone / "current"
    managed = current / "codex"
    releases = standalone / "releases"

    def version_key(path: Path) -> tuple[int, ...]:
        version = path.name.split("-", 1)[0]
        try:
            return tuple(int(part) for part in version.split("."))
        except ValueError:
            return ()

    candidates = sorted(
        (path for path in releases.iterdir()
         if path.is_dir() and (path / "codex").is_file()),
        key=version_key,
    ) if releases.is_dir() else []
    if not candidates:
        return managed

    target = Path("releases") / candidates[-1].name
    # Even a currently-valid absolute link is unsafe: the next cleanup can
    # remove the per-card path it names.  A real directory at `current` is not
    # updater pointer state and must never be removed here.
    if current.is_symlink():
        if os.readlink(current) == str(target) and managed.is_file():
            return managed
    elif current.exists():
        return managed

    temporary = current.with_name(f".current.shantytown-{os.getpid()}")
    try:
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(target)
        os.replace(temporary, current)
    finally:
        temporary.unlink(missing_ok=True)
    return managed


def _codex_job_binary(root: Path) -> Path:
    """Pin the worker release even if a standing launch rewrites the PATH shim."""
    worker = Path(root).resolve() / "settings" / "codex" / "worker"
    standalone = worker / "packages" / "standalone"
    selected = standalone / "current" / "codex"
    try:
        binary = selected.resolve(strict=True)
        if (binary.is_relative_to(standalone) and binary.is_file()
                and os.access(binary, os.X_OK)):
            return binary
    except (OSError, RuntimeError):
        pass
    raise Unsupported(
        f"Job requires an executable worker Codex at {selected} inside {standalone}. "
        "Refusing to fall back to PATH."
    )


def require_codex_model_version(model: str | None, binary: Path | None,
                                home: Path, *, bound_job: bool = False) -> None:
    """Reject known incompatible model/package pairs before creating a pane.

    Role-local updaters can leave an infrequently used role behind the model
    policy. Probe the selected payload, not the role's directory name or an
    unrelated PATH install. This is a known compatibility floor, not a claim
    that every model is available to the authenticated account.
    """
    minimum = {"gpt-6.1-sol": (0, 160, 0)}.get(model)
    if bound_job and model == "gpt-6.3-astra":
        minimum = (0, 177, 3)
    if minimum is None:
        return
    floor = ".".join(map(str, minimum))
    version = "unknown"
    if binary is not None:
        try:
            result = subprocess.run(
                [str(binary), "--version"], capture_output=True, text=True,
                timeout=5, env={**os.environ, "CODEX_HOME": str(home)},
            )
            match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)\s*", result.stdout)
            if result.returncode == 0 and match:
                actual = tuple(map(int, match.groups()))
                if actual >= minimum:
                    return
                version = ".".join(map(str, actual))
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            pass
    raise Unsupported(
        f"Codex {version} at {binary or 'PATH (codex not found)'} cannot satisfy "
        f"the launch requirement for model {model!r}: Codex >= {floor}. "
        f"Update the selected Codex installation for CODEX_HOME={home} and retry. "
        "Refusing to launch; the selected model has not been changed."
    )


def codex_path_shim_setup(managed: Path, bin_dir: Path | None = None) -> str:
    """Shell that keeps the operator's ``codex`` command on durable storage.

    app-server-updater rewrites ``~/.local/bin/codex`` to the executable path it
    sees through the per-card CODEX_HOME.  That path lives under
    XDG_RUNTIME_DIR and disappears when the card stops, taking Codex off PATH
    for every shell and for the governor's app-server reader.  Reassert the
    role-owned standalone path both before and after updater runs, but leave
    an already-correct link untouched so concurrent readers keep its identity
    and timestamps.

    Returned as shell for the same reason as :func:`codex_sessions_setup`:
    rendering a dry-run must have no filesystem side effects.
    """
    destination = (bin_dir or (Path.home() / ".local" / "bin")) / "codex"
    target = shlex.quote(str(managed))
    link = shlex.quote(str(destination))
    return (f"mkdir -p {shlex.quote(str(destination.parent))} && "
            f'if [ "$(readlink {link} 2>/dev/null)" != {target} ]; then '
            f"ln -sfn {target} {link}; fi")


class CodexHarness:
    """OpenAI's Codex CLI. The second implementation — and, per docs/adapters.md,
    the thing that proves the first did not leak.

    EVERY FACT ABOUT CODEX IS IN codex.py, WITH ITS SOURCE FILE NAMED. Read that
    docstring before changing anything here; the four numbered facts are what
    this class is made of, and each one was read out of openai/codex `main` on
    2026-08-06 because there is no codex on the host that wrote it.

    The shape of the difference, which is the whole reason the seam widened:
    codex has no `--settings`. It reads config.toml from its home directory, so
    the launch points at the artifact by exporting CODEX_HOME to the directory
    holding it. Everything else — the stop routing, the roles, the capability
    gate — is unchanged, because none of it was ever Claude Code's.
    """

    name = "codex"

    @staticmethod
    def _remote_control(root=None) -> bool:
        """Whether this deployment explicitly exposes Codex off-host.

        Claude's absent-value default stays on for compatibility with its 2026-07-19
        decision. Codex Remote Control arrived later and needs a managed standalone
        app-server, so absence cannot safely opt every Codex deployment into a new
        binary prerequisite. An explicit SHANTY_REMOTE_CONTROL=true covers both
        harnesses; false covers both; absence remains Claude-only.
        """
        from .deployment import deployment_default
        raw = deployment_default(root, "SHANTY_REMOTE_CONTROL")
        if raw is None:
            return False
        value = raw.strip().lower()
        if value in ("true", "1", "yes", "on"):
            return True
        if value in ("false", "0", "no", "off"):
            return False
        raise Unsupported(
            f"SHANTY_REMOTE_CONTROL={raw!r} is not true or false; refusing to "
            "guess an external-relay posture. Fix [env] in shantytown.toml."
        )

    # MEASURED off a live codex pane on this host, 2026-08-06, with
    # `tmux capture-pane -p` — not read from source and not guessed. This is the
    # gap the module docstring above names ("there is no codex on this host to
    # watch, so none are written"); there is one now, and it was watched.
    #
    #   /model picker, verbatim:
    #       Select Model and Effort
    #       Access legacy models by running codex -m <model_name> or in your …
    #     › 1. gpt-5.6-sol (current)  Latest frontier agentic coding model.
    #       …
    #       Press enter to confirm or esc to go back
    #
    #   directory-trust dialog, verbatim:
    #       Do you trust the contents of this directory? …
    #     › 1. Yes, continue
    #       2. No, quit
    #       Press enter to continue
    #
    # Note the picker marks its SELECTED OPTION with `›` — codex's analogue of the
    # `❯` that made an answered picker read as TYPED input on a claude pane. Same
    # trap, different glyph.
    #
    # WHY THE FOOTER AND NOT THE TITLE: "Select Model and Effort" is one picker;
    # the footer is the widget's, so it covers pickers nobody has enumerated. The
    # attribute capture shows the footer dimmed as ONE run (`ESC[2m` at the start
    # of the line) rather than coloured per word, so unlike Claude Code's footers
    # it survives stripping intact — checked, because a per-word-coloured marker
    # silently stops matching and that trap is documented on READY_MARKERS.
    #
    # ⚠ THE RATE-LIMIT / MODEL-SWITCH PROMPT IS **NOT** IN THIS LIST AS A MEASURED
    # FACT. It could not be reproduced without exhausting the account's quota. It
    # is very likely the same picker widget and therefore already covered by the
    # footer above — but that is INFERRED, and this file's whole rule is that an
    # unobserved marker is not a marker. To settle it, capture a pane the moment
    # one appears and add what is actually on it.
    #   Codex 0.161.0 reworded the directory-trust dialog (measured on a crew host
    #   2026-11-21, aegis-e579); the old markers miss it and the dialog read as a
    #   READY pane, so a job prompt was typed into it:
    #       Trust this folder? Codex can read, edit, and run files here, …
    #     › 1. Trust and continue
    #       2. Quit
    #       enter continue · esc quit
    picker_markers = ("Press enter to confirm or esc to go back",
                      "Do you trust the contents of this directory",
                      "1. Yes, continue",
                      "Trust this folder?",
                      "1. Trust and continue")

    # MEASURED on live idle AND busy Codex 0.146.1 panes. The model/status/cwd
    # line persists in both states and is absent from the directory-trust picker.
    # The prompt glyph alone is deliberately not used: the picker draws it too.
    ready_patterns = (
        r"(?m)^\s*gpt-\S+\s+\S+\s+[·.]\s+(?:~|/).+\s*$",
    )

    # MEASURED on this host: a single `send-keys -l` of >1000 chars is absorbed
    # as a paste and rendered in the input box as `[Pasted Content N chars]`,
    # which the trailing Enter does NOT commit. The count varies with the body,
    # so the marker is the stable prefix.
    stranded_markers = ("[Pasted Content",)
    # NO MEASURED CLEAR COMMAND. codex has its own session verbs, but which of
    # them empties a context in place — and whether it keeps the approvals mode
    # the launcher set — has not been probed on this fleet, and the cost of
    # guessing wrong is an agent left in a mode it cannot dispatch from. None
    # means codex cards cycle by having their process replaced, which is what
    # they did before this existed and is not a regression for them. A probe
    # under scripts/, like probe-codex-pretooluse.sh, is what would change it.
    clear_command = None
    bypass_markers = ()

    @property
    def settings_env_var(self) -> str:
        # codex offers no --settings flag (codex.py fact 1), so the pointer is an
        # export, and this is the ONLY place a process reader can recover it from.
        # A property, not a class attribute, so the NAME has one definition:
        # codex.HOME_VAR. A second copy here would be a constant that can drift
        # from the launcher that writes it, and the drift would present as an
        # agent silently reported hookless — the defect this exists to fix.
        return codex_mod().HOME_VAR

    def launch(self, card: Agent, settings_path: str, root=None) -> str:
        from .harness_options import warn_unsupported
        warn_unsupported(card, self.name)
        # ABSOLUTE, always. The launch `cd`s into the workspace before the env
        # takes effect, so a relative CODEX_HOME (what `st --root .shanty …`
        # resolves to) would name a directory relative to the AGENT's cwd — and
        # codex does not fail on a home that is not there, it quietly uses an
        # empty one: no hooks, no auth, an agent that starts and is governed by
        # nothing. Claude Code's `--settings` has the same exposure and errors
        # loudly instead; this one had to be closed here.
        home = Path(settings_path).resolve().parent
        # Hooks and remote shells inherit the daemon, so carry the same narrow
        # non-secret settings allowlist into both daemon and local launches.
        # CLI command_environment's temporary exports end before tmux executes.
        from .runtime import _settings_env
        credential_options, credential_env = _crew_launch_identity(card, root)
        from .task_attribution import shell as attribution_shell
        attribution_env = attribution_shell(card, root)
        carried_env = "".join(
            f"{key}={shlex.quote(value)} "
            for key, value in _settings_env(card.role, root).items()
            if key != "BOBBIN_ROLE" and (not credential_env or key != "QUIPU_AUTH_TOKEN"))
        from .grants import environment as grant_environment
        carried_env += "".join(f"{key}={shlex.quote(value)} "
                               for key, value in grant_environment(root, card.name).items())
        root_env = f"SHANTY_ROOT={Path(root).resolve()} " if root else ""
        st_roles = f"ST_ROLES={','.join(card.effective_roles())} "
        st_domain = f"ST_ROLE_DOMAIN={card.domain} " if card.domain else ""
        st_reports = f"ST_REPORTS_TO={card.reports_to} " if card.reports_to else ""
        # Remote tool shells inherit the daemon's environment, not the TUI's.
        # Resolve once before either process starts so provenance and --model
        # name the same declared selection, even if configuration later changes.
        model = resolve_model(card, root)
        model_env = f"SHANTY_MODEL={shlex.quote(model)} " if model else ""
        # Capture the physical hostname before a private UTS boundary. Keep an
        # inherited pin when a launch is composed from an existing tool shell;
        # recapturing there would turn a display label into lifecycle identity.
        from .host_identity import ENV as physical_host_env, physical_hostname
        physical_host = physical_hostname()
        # Other stack CLIs inherit standard Quipu attribution, not this
        # Python module. Pin its existing fallback before UTS as well, while
        # retaining an explicit declaration (including invalid/UNKNOWN).
        quipu_host = os.environ.get("QUIPU_HOST", physical_host)
        physical_env = (f"{physical_host_env}={shlex.quote(physical_host)} "
                        f"QUIPU_HOST={shlex.quote(quipu_host)} ")
        identity_env = (
            f"{carried_env}{credential_env}{attribution_env}{root_env}{physical_env}SHANTY_AGENT={card.name} BOBBIN_ROLE={card.role} "
            f"BEADS_ACTOR={card.name} SEEDS_ACTOR={card.name} {st_roles}{st_domain}{st_reports}{model_env}"
        )
        # --dangerously-bypass-hook-trust IS A DEFAULT HERE, and it is the one
        # `dangerously-` flag in this repo that is not opt-in per card. The
        # reason it is different in kind: it does not widen what the MODEL may
        # do (that is --dangerously-bypass-approvals-and-sandbox, below, still
        # per-card). It says "run the hooks in the home directory I wrote
        # myself" — and without it codex declines to run any hook it has no
        # persisted trust record for (codex.py fact 4). The trust record is a
        # hash we cannot compute from outside, so the alternative is emitting a
        # role's whole stop routing into a program that will not run it: hooks
        # present, wired, and inert, which is the failure this repo keeps
        # naming. An agent whose stop events vanish is the aegis-nipg incident.
        flags = "--dangerously-bypass-hook-trust"
        from .config import load as load_launch_config
        from .ephemeral import is_ephemeral_name
        credential_target = 'jobs' if is_ephemeral_name(card.name) else 'crew'
        has_delivered_credentials = bool(root and any(
            credential_target in row['to'] for row in load_launch_config(root).credentials))
        shared_flags = ""
        if has_delivered_credentials:
            shared_flags += " -c features.shell_snapshot=false -c features.shell_snapshot_v2=false"
        flags += shared_flags
        client_args = []
        # A bound job has no human to answer approval (aegis-8et). Tighten
        # approval only; keep its sandbox and exact command rules unchanged.
        # Use the controller ledger, not a name prefix as job authority.
        from . import ephemeral as eph
        try:
            job_record = eph.read(root, card.name) if root and eph.is_ephemeral_name(card.name) else None
        except (OSError, ValueError, TypeError) as error:
            raise Unsupported("job launch identity unreadable") from error
        bound_job = _bound_job(job_record, card.name, self.name)
        if bound_job:
            flags += ' -c approval_policy="never"'
        daemon_start = ""
        from .session_storage import configured, Storage
        try:
            session_storage = configured(root)
        except ValueError as error:
            raise Unsupported(str(error)) from error
        # Hooks spawned by a detached app-server lose the pane ancestry
        # that proves they belong to the recorded job session.
        remote_control = not bound_job and self._remote_control(root)
        if session_storage is not None and not remote_control:
            raise Unsupported("mount-required session storage needs an installed managed remote-control daemon; refusing local fallback")
        if remote_control:
            managed = codex_standalone_binary(home)
            if not managed.is_file():
                if session_storage is not None:
                    raise Unsupported("mount-required session storage needs an installed managed remote-control daemon; refusing local fallback")
                # A copied relay preference is not a standalone installation.
                # A fresh host must still be able to start its first worker;
                # leave its config intact so installing the payload enables
                # Remote Control on the next launch.
                remote_control = False
                print(
                    f"  warning: Codex Remote Control is unavailable: managed "
                    f"standalone install is missing at {managed}; launching local "
                    f"Codex without Remote Control. To enable it, install OpenAI's "
                    f"standalone package under CODEX_HOME={shlex.quote(str(home))}. "
                    'To keep it off, set SHANTY_REMOTE_CONTROL = "false" in '
                    '[env] in shantytown.toml.',
                    file=sys.stderr,
                )
        executable = "codex"
        if bound_job:
            binary = _codex_job_binary(root)
            executable = shlex.quote(str(binary))
        elif remote_control:
            binary = managed
        else:
            local = shutil.which("codex")
            binary = Path(local) if local else None
        require_codex_model_version(model, binary, home, bound_job=bound_job)
        if remote_control:
            current = managed.parent
            path_shim_setup = codex_path_shim_setup(managed)
            repair_after_start = ""
            daemon_current_target = str(current)
            if current.is_symlink():
                target = os.readlink(current)
                daemon_current_target = target
                if not os.path.isabs(target):
                    # `remote-control start` launches app-server-updater through
                    # the per-card packages view.  Codex rewrites the shared
                    # pointer to that absolute /run path even without a version
                    # change, so restore the role-relative pointer after start.
                    repair_after_start = " && " + codex_current_link_setup(target, current)
            standalone = current.parent
            # A role-shared daemon cannot carry a truthful card identity: tool
            # shells and hooks inherit the app-server's environment, not the
            # attached TUI's. Give each card its own daemon state/socket while
            # linking the role-owned config, credentials and managed payload.
            # The links keep one governed config and one login; only mutable
            # app-server state is per card.
            from .codex_daemon import runtime_home
            daemon_home = runtime_home(card.name)
            socket = daemon_home / "app-server-control" / "app-server-control.sock"
            # Unix-domain sockets have a small platform path ceiling (108 bytes
            # on Linux, 104 on macOS, including the terminator). Codex otherwise
            # spawns a daemon that can never become ready and reports only SUN_LEN.
            ceiling = 104 if sys.platform == "darwin" else 108
            if len(os.fsencode(socket)) >= ceiling:
                raise Unsupported(
                    f"Codex Remote Control socket path is too long ({len(os.fsencode(socket))} "
                    f"bytes, maximum {ceiling - 1}): {socket}. Set XDG_RUNTIME_DIR to a "
                    "short private directory."
                )
            # DURABILITY: rollouts must not live on tmpfs (aegis-tx4fiy).
            # XDG_RUNTIME_DIR is RAM, which is CORRECT for the socket, the caches
            # and the locks in this home -- and wrong for `sessions/`, the one
            # thing in it that is a record rather than a working file. Codex
            # writes rollouts THROUGH a symlink (measured against codex-cli
            # 0.152.1: the rollout landed in the link target and the link
            # survived the run), so `sessions` is redirected to durable state
            # while everything else stays where it belongs. The whole home
            # cannot simply be moved: the app-server control socket lives here
            # and is already at the edge of the 108-byte sun_path ceiling
            # enforced a few lines above.
            state_base = Path(os.environ.get(
                "XDG_STATE_HOME", Path.home() / ".local" / "state"))
            durable_sessions = (state_base / "shantytown" / "codex"
                                / card.name / "sessions")
            session_preflight = ""
            if session_storage is not None:
                if not card.name or Path(card.name).name != card.name or card.name in {".", ".."}:
                    raise Unsupported("session storage requires a single-component agent name")
                session_storage = Storage(
                    session_storage.root / card.name / "sessions", session_storage.mount,
                    session_storage.device, session_storage.minimum_free)
                durable_sessions = session_storage.root
                # A missing/wrong mount must refuse BEFORE stopping the old daemon.
                # This opt-in is a capacity boundary, unlike best-effort durability.
                session_preflight = session_storage.command() + " && "
            # Share the daemon package INCLUDING its native installer lock.
            # Only daemon control/socket/session state remains card-specific.
            from .codex_release import daemon_root
            durable_packages = daemon_root()
            package_setup = (
                f"{shlex.quote(sys.executable)} -m shantytown.codex_packages "
                f"--home {shlex.quote(str(daemon_home))} "
                f"--durable {shlex.quote(str(durable_packages))}"
                f" --standalone {shlex.quote(str(standalone))}"
            )
            bootstrap = " && ".join((
                path_shim_setup,
                f"mkdir -p {shlex.quote(str(daemon_home))}",
                f"ln -sfn {shlex.quote(str(home / codex_mod().CONFIG_FILE))} "
                f"{shlex.quote(str(daemon_home / codex_mod().CONFIG_FILE))}",
                f"ln -sfn {shlex.quote(str(home / 'auth.json'))} "
                f"{shlex.quote(str(daemon_home / 'auth.json'))}",
                # Do not expose the role-shared `standalone/current` pointer to
                # app-server-updater.  Releases remain shared (one ~330 MiB
                # payload per role), while updater-owned current/install.lock
                # live in this card's disposable daemon home.  Remove only the
                # legacy packages symlink emitted by older Shantytown builds.
                f"if [ -L {shlex.quote(str(daemon_home / 'packages'))} ]; then "
                f"unlink {shlex.quote(str(daemon_home / 'packages'))}; fi",
                f"mkdir -p {shlex.quote(str(daemon_home / 'packages' / 'standalone'))}",
                f"ln -sfn {shlex.quote(str(standalone / 'releases'))} "
                f"{shlex.quote(str(daemon_home / 'packages' / 'standalone' / 'releases'))}",
                codex_current_link_setup(
                    daemon_current_target,
                    daemon_home / 'packages' / 'standalone' / 'current'),
            ))
            # THE CARD'S PERMISSION OPT-IN HAS TO REACH THE DAEMON, NOT ONLY THE
            # TUI (aegis-7okaae). Under Remote Control the model's shell commands
            # execute in the app-server, and `codex app-server` accepts NEITHER
            # --dangerously-bypass-approvals-and-sandbox NOR -s/--sandbox (it has
            # only -c). So the client flag added below governs a process that is
            # not the one running the tools, and the daemon silently kept codex's
            # default `workspace-write`.
            #
            # MEASURED 2026-09-11 with `codex sandbox`, both arms, from a crew
            # workspace:
            #     workspace-write     touch <live br store>  -> Read-only file system
            #                         getent hosts github.com -> DNS-FAIL
            #     danger-full-access  touch <live br store>  -> WROTE-OK
            #                         getent hosts github.com -> DNS-OK
            # The live store sits OUTSIDE every crew workspace, so `br close`,
            # `br comments add` and `st inbox -d` (which persists through the
            # store) all failed from every codex session: the propulsion loop was
            # dark for that whole lane while three dispatches reported "done but
            # could not land". `-c` is per-card here because the daemon home is
            # per-card, while config.toml is shared by ROLE and so cannot carry a
            # per-card decision.
            #
            # Same contract as the TUI flag: opt-in on ONE card, never a default.
            # A card without `dangerous` keeps codex's sandbox exactly as before.
            daemon_sandbox = ""
            daemon_args = []
            if card.dangerous:
                daemon_sandbox = ("-c sandbox_mode=\"danger-full-access\" "
                                  "-c approval_policy=\"never\" ")
            else:
                # An attended ephemeral TASK job's narrow profile (aegis-za4f
                # D1/D2): workspace-write plus network and exact writable
                # roots, written by the spawner into this card's own daemon
                # home. Every other card reads nothing here.
                from .ephemeral import codex_daemon_sandbox_args
                daemon_args = codex_daemon_sandbox_args(card.name, daemon_home, job_record) or []

            # Start is idempotent for THIS card, then attach its TUI to its Unix
            # socket. The per-card identity prefix is load-bearing: it is the
            # environment inherited by tool shells and hooks. The explicit --cd
            # remains load-bearing: a remote TUI otherwise inherits the daemon's
            # cwd even when the surrounding shell already changed dir.
            start = (
                # TMUX_PANE is inherited from the shell that starts the daemon,
                # then outlives that pane across Remote Control tool shells.  It
                # is the same environment rail as SHANTY_AGENT, not independent
                # corroboration.  Remove it from the daemon only; the attached
                # TUI below still inherits its real pane marker from tmux.
                f"env -u TMUX_PANE -u SHANTY_MODEL -u QUIPU_AGENT_CLASS {credential_options}{identity_env}"
                f"{codex_mod().HOME_VAR}={daemon_home} "
                "codex remote-control start "
                f"{daemon_sandbox}{shlex.join(codex_mod().memory_args(daemon_args))}{shared_flags} "
                "--json"
            )
            stop = (
                f"{codex_mod().HOME_VAR}={daemon_home} "
                "codex remote-control stop --json >/dev/null"
            )
            # Live JSON readiness, not a successful spawn or two immediate
            # retries: a fresh daemon can remain errored/connecting for seconds.
            # The helper bounds every attempt and the whole wait, preserving
            # this exact per-card identity and permission policy on each call.
            ready = (f"{shlex.quote(sys.executable)} -m shantytown.codex_ready "
                     f"--agent {shlex.quote(card.name)} -- {start}")
            if sys.platform.startswith("linux"):
                ready = f"{package_setup} --run -- {ready}"
            # Bootstrap BEFORE stop.  A card that has never run Codex has no
            # per-card home yet; asking Codex to resolve that empty CODEX_HOME
            # makes stop refuse, and the shell's && then prevents start (and
            # the old start-owned bootstrap) from ever running.
            # Runs AFTER stop and BEFORE start: the first launch under this
            # change migrates an existing tmpfs `sessions/` directory, and doing
            # that while the old daemon still holds it open is asking for a
            # half-copied record.
            #
            # NON-FATAL BY CONSTRUCTION -- note the trailing `|| true`. A
            # durability improvement must never be the reason an agent cannot
            # launch; the same doctrine the startup inbox follows. If this
            # fails, capture is still the safety net (the Stop hook and the
            # kill paths), which is exactly why aegis-tx4fiy says keep them
            # rather than retire them once this lands.
            #
            # `ln -sfn` alone is NOT enough and would be a silent no-op: with a
            # real directory at the destination it creates the link INSIDE it
            # (sessions/sessions), and rollouts would keep going to tmpfs with
            # nothing to show anything was wrong. Hence the explicit migrate.
            sessions_setup = codex_sessions_setup(daemon_home, durable_sessions)
            if session_storage is not None:
                # Never run the legacy copy/remove helper against fleet histories.
                # Existing directories/other links require a separate cold cutover.
                sessions_setup = session_storage.command(home=daemon_home)
            # Only a sanctioned normal launch reaches this stop/start path.
            # Existing package custody is verified after stop; no live cleanup.
            # The measured runtime-tmpfs failure and /proc custody proof are
            # Linux-specific. Preserve other platforms' existing launch path.
            packages_after_stop = (
                f"{package_setup} --migrate-stopped && "
                if sys.platform.startswith("linux") else ""
            )
            daemon_start = (f"{session_preflight}{bootstrap} && {stop} && "
                            f"{packages_after_stop}{sessions_setup} && "
                            f"{ready}{repair_after_start} && "
                            f"{path_shim_setup} && ")
            flags += f" --remote unix://{socket}"
            if card.workspace:
                flags += f" --cd {shlex.quote(str(card.workspace))}"
        # The codex spelling of the per-card permission opt-in. Same rule as
        # Claude Code's --dangerously-skip-permissions: one agent's decision on
        # one card, never a default anybody inherits (the pilot, aegis-qdal.5).
        if card.dangerous:
            flags += " --dangerously-bypass-approvals-and-sandbox"
        elif not remote_control:
            # A LOCAL launch runs the tools in THIS process, so an ephemeral
            # task job's narrow sandbox profile must go on the TUI, not only on
            # a daemon that is not started (aegis-za4f). MEASURED 2026-11-25:
            # eph-task-450024 fell back to local Codex (its settings home has no
            # Remote Control package) and `st work item show` failed
            # StoreUnproven, the same no-network failure the profile fixes.
            from .ephemeral import codex_daemon_sandbox_args
            from .codex_daemon import runtime_home
            client_args = codex_daemon_sandbox_args(card.name, runtime_home(card.name), job_record) or []
        flags += " " + shlex.join(codex_mod().memory_args(client_args))
        # HONOUR THE CARD'S MODEL AT LAUNCH (GitHub #17/#9), same as claude.
        # `--model` is codex's long form of -m (shared_options.rs). Same
        # card -> role -> fleet ladder as ClaudeHarness: resolving in ONE helper
        # is what keeps the two programs from drifting into different answers for
        # the same card, which is the aegis-85ox mismatch class.
        if model:
            flags += f" --model {shlex.quote(model)}"
        # Identical env contract to ClaudeHarness — SHANTY_ROOT the belt for a
        # stale settings snapshot (aegis-nipg), BOBBIN_ROLE for yupana's scope,
        # BEADS_ACTOR so the tracker records WHO (GitHub #24), ST_ROLES carrying
        # the role set OPAQUELY (GitHub #37). None of that is Claude Code's; it
        # is how a shantytown agent knows who it is, whatever program it runs.
        launch = (
            f"{daemon_start}exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS {credential_options}{identity_env}{codex_mod().HOME_VAR}={shlex.quote(str(home))} {executable} {flags}"
        )
        # NO SECRET REACHES THE SESSION ENVIRONMENT (aegis-6qau3t). This used to
        # read `set -a; . <root>/provision/secrets.env; set +a;` so that codex
        # could resolve `bearer_token_env_var`. Keeping the value out of the
        # LAUNCH LINE was the goal and it was achieved; the environment was the
        # part nobody costed. codex writes a shell snapshot of its environment at
        # session start, so an exported bearer is captured into
        # $CODEX_HOME/shell_snapshots/*.sh on EVERY launch, BY CONSTRUCTION —
        # 6 of 6 snapshots across 5 agents carried both values when measured
        # (2026-09-11). Redaction cannot get ahead of a mechanism that
        # re-captures on every start, which is why rotation (aegis-lg8kxj)
        # depends on this rather than the other way round.
        #
        # provision._codex_servers now writes the literal header into the role's
        # 0600 gitignored config.toml as `http_headers`, which codex reads from
        # the FILE. Nothing here needs to export anything.
        # Launch IN the agent's workspace, same as claude and for the same
        # reason: codex reads AGENTS.md and project config relative to its cwd.
        # A cd prefix, so the single send-keys still delivers one line. (codex
        # also has --cd; the prefix is used so both harnesses put the agent in
        # the same place by the same mechanism, and one shell quoting story
        # covers both.)
        if card.workspace:
            launch = f"cd {card.workspace} && {launch}"
        return launch

    def settings(self, role: str, root=None, agent: str | None = None) -> dict:
        from .hook_bundles import apply as apply_bundles
        # Same seam as ClaudeHarness.settings (aegis-68j0ys): parity by construction.
        settings = (codex_mod().settings_for_role(role, root=root) if agent is None else
                    codex_mod().settings_for_role(role, root=root, agent=agent))
        return apply_bundles(settings, role, "codex", root)

    def settings_name(self, role: str) -> str:
        # A DIRECTORY PER ROLE, because CODEX_HOME names a directory and codex
        # reads a fixed filename inside it. Nested under codex/ so a store that
        # runs both programs has two artifacts that cannot collide, and so
        # `ls <root>/settings` still says which harness each one is for.
        return f"codex/{role}/{codex_mod().CONFIG_FILE}"

    def agent_settings_name(self, agent: str) -> str:
        return f"codex/agent-{agent}/{codex_mod().CONFIG_FILE}"

    def render(self, settings: dict, existing: str = "", root=None) -> str:
        return codex_mod().render(settings, existing, root)

    def read_stop_directions(self, text: str) -> "set[str] | None":
        return codex_mod().stop_directions(text)

    def read_usage(self, session_path: str | Path) -> Usage | None:
        """Codex stores cumulative snapshots; take the greatest total once."""
        best: Usage | None = None
        try:
            with Path(session_path).open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        usage = (((json.loads(line).get("payload") or {}).get("info") or {})
                                 .get("total_token_usage") or {})
                    except (ValueError, AttributeError):
                        continue
                    if not isinstance(usage, dict) or "total_tokens" not in usage:
                        continue
                    candidate = Usage(
                        _count(usage.get("input_tokens")),
                        _count(usage.get("cached_input_tokens")),
                        _count(usage.get("cache_write_input_tokens")),
                        _count(usage.get("output_tokens")),
                        _count(usage.get("reasoning_output_tokens")),
                        _count(usage.get("total_tokens")),
                    )
                    if best is None or candidate.total_tokens > best.total_tokens:
                        best = candidate
        except OSError:
            return None
        return best
    def read_bash_guard(self, text: str) -> "str | None":
        return codex_mod().bash_guard(text)

    def read_pre_edit_guard(self, text: str) -> "str | None":
        # Codex does not currently expose an edit-shaped matcher. Absence is a
        # measured capability gap, not an unreadable artifact; the roles check
        # leaves this leg unverified for Codex rather than calling it healthy.
        return ""

    def settings_in_cmdline(self, cmdline: str) -> "str | None":
        # The env export IS the pointer, so this reads an assignment rather than
        # a flag — and returns the config file, not the directory, so a caller
        # comparing it against an emitted path is comparing like with like.
        var = codex_mod().HOME_VAR
        found = None
        for tok in cmdline.split():
            if tok.startswith(f"{var}="):
                home = tok.split("=", 1)[1]
                if home:
                    found = str(Path(home) / codex_mod().CONFIG_FILE)
        # A Remote Control launch contains a daemon CODEX_HOME followed by the
        # attached TUI's CODEX_HOME. The latter is the settings artifact whose
        # wiring a live-process reader is answering about.
        return found

    def carries_settings(self, launch: str, settings_path: str) -> bool:
        # Resolved on both sides: launch() absolutises the home (see there), so a
        # caller that passed a relative path is still pointing at the same file
        # and the invariant must not read that as a settings-less launch.
        return self.settings_in_cmdline(launch) == str(Path(settings_path).resolve())

    def provision(self, settings_path: str, root=None,
                  workspaces=()) -> list[str]:
        """Link the operator's credentials, and record the workspaces as TRUSTED.

        TWO THINGS THE FILE ALONE CANNOT DO, and both fail silently-but-fatally.

        THE TRAP THIS ANSWERS, and it would be silent: CODEX_HOME is not only
        where config.toml lives, it is where codex keeps auth.json. Pointing an
        agent at a home the store owns therefore points it at a home with no
        login, and the failure surfaces as an agent that starts, looks live, and
        cannot call a model.

        A SYMLINK, NEVER A COPY. The token stays in the one place the operator
        already manages, a `codex login` refreshes every agent at once, and the
        store never holds a credential — which matters because this store is a
        git repo in every deployment we know of.

        TRUST is the second, and it is the more dangerous of the two. codex gates
        a directory it has not seen behind a blocking two-option dialog whose
        option 2 is `No, quit`. An agent launched into it is NOT running, while
        every check that reads the pane's PROCESS says it is. A dispatch then
        types into that picker, Enter resolves it, codex exits, and the pane
        falls back to a login shell that executes all subsequent fleet traffic.
        Recording the workspace here — where the home is being written anyway —
        means the dialog never appears. See codex.trust_projects for the
        measurement and for why this looked nondeterministic for so long.

        Best-effort and never fatal: it reports rather than raises, because the
        artifact it is finishing has already been written, and an emitter that
        turned a successful `role set` into a traceback over a symlink would be
        a worse bug than the one it warns about.
        """
        notes: list[str] = []
        home = Path(settings_path).parent

        # TRUST FIRST: an unauthenticated agent is visible and recoverable, an
        # agent that quits on its dialog leaves an executing shell behind. Done
        # before the early `return` the credentials branch can take, so a store
        # with no codex login still gets its trust records written.
        if workspaces:
            try:
                cfg = Path(settings_path)
                before = cfg.read_text() if cfg.exists() else ""
                after = codex_mod().trust_projects(before, workspaces)
                if after != before:
                    cfg.write_text(after)
            except OSError as e:
                notes.append(
                    f"could not record trusted workspaces in {settings_path} "
                    f"({e}); an agent launched there may stop on codex's "
                    f"'Do you trust the contents of this directory?' dialog, "
                    f"which a dispatch can answer as 'No, quit'.")

        link = home / "auth.json"
        # A role emission may itself run inside a Codex agent.  Its ambient
        # CODEX_HOME is this managed role home, not the operator's login home.
        # Treating that launch state as the source makes source == destination:
        # unlink(), then symlink_to() produces auth.json -> auth.json and locks
        # the whole role out on its next launch (aegis-c360e).
        try:
            source = _codex_credentials(exclude=link)
        except (OSError, RuntimeError) as e:
            # resolve() reports symlink loops differently across Python versions.
            # Preserve the existing topology rather than unlinking its only copy.
            return notes + [
                f"could not resolve codex auth.json ({e}); credential links "
                "were not changed. Check for a symlink cycle or inaccessible login."]
        if source is None:
            if link.is_file() and not link.is_symlink():
                return notes + [
                    f"no independent codex auth.json found — preserved the "
                    f"existing credential file at {link} instead of replacing "
                    f"it with a self-link. Log in under an operator CODEX_HOME "
                    f"and re-run `st fleet roles set` to restore shared refreshes."]
            return notes + [
                f"no codex auth.json found — agents using {home} will launch "
                f"UNAUTHENTICATED. Run `codex login` (or set CODEX_HOME to a "
                f"logged-in home before emitting) and re-run `st fleet roles set`."]
        try:
            if link.is_symlink() and link.readlink() == source:
                return notes
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(source)
        except OSError as e:
            notes.append(
                f"could not link {link} -> {source} ({e}); agents using {home} "
                f"will launch UNAUTHENTICATED.")
        return notes

    def hooks(self, card: Agent) -> "HookSpec":
        """codex DELIVERS BLOCKING STOP HOOKS, and this reverses a claim this
        repo shipped.

        docs/adapters.md and the old CodexRuntime both said codex could not —
        that a codex card was worker-only and the capability gate's negative
        control. That was true of the codex those were written against, and it
        is not true now: codex's Stop hook parses `{"decision":"block",
        "reason":"…"}` (or exit 2 with the reason on stderr) and turns the reason
        into a continuation prompt for the MODEL, which is the whole of the
        capability (codex.py fact 3, codex-rs/hooks/src/events/stop.rs).

        SO THE COST OF BEING WRONG MOVED, and it is worth being plain about it.
        While this said False, the failure mode was a refusal — a lead you could
        not create. Saying True means a lead on a codex OLDER than the hooks
        system would be accepted and would absorb nothing: stop events routed
        into a program that never runs the hook, silently. That is the failure
        the gate exists to prevent, so it is not hidden here — it is a version
        floor we cannot check from inside st (`codex --version` at role-set time
        would be measuring a binary the agent may not even launch with), and it
        belongs in `st ops doctor` as a tool row, not in a guess made here.
        """
        from .runtime import HookSpec
        return HookSpec(blocking_stop=True)


def _codex_credentials(*, exclude: Path | None = None) -> Path | None:
    """The auth.json of the operator's own codex home: $CODEX_HOME if set, else
    ~/.codex (codex.py fact 1).  A managed role home passed as ``exclude`` is
    launch state, never an independent credential source; fall back to the
    operator's default home instead.  None when there is no login to link."""
    import os
    # Resolve the parent, not the destination leaf: the leaf may already link
    # to a valid login. Comparing resolved leaves would reject that login too.
    excluded = (exclude.parent.resolve() / exclude.name
                if exclude is not None else None)

    def independent(candidate: Path) -> Path | None:
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            return None
        # Link the terminal file, never a daemon alias that traverses the role
        # auth we are about to unlink. Otherwise daemon -> role becomes a cycle.
        return resolved if resolved != excluded and resolved.is_file() else None

    if configured := os.environ.get(codex_mod().HOME_VAR):
        candidate = (Path(configured).expanduser() / "auth.json").absolute()
        source = independent(candidate)
        if source is not None:
            return source
        if candidate.resolve() != excluded:
            # An explicit independent home remains authoritative, including
            # when it is missing; only the managed-home collision falls back.
            return None
    candidate = (Path.home() / ".codex" / "auth.json").absolute()
    return independent(candidate)


def codex_mod():
    """The codex module, imported at CALL TIME — the same one-directional import
    rule the settings()/hooks() halves follow. harness must stay importable
    without dragging in every program it can host."""
    from . import codex
    return codex


def merge_one_level(existing: dict, emitted: dict) -> dict:
    """Emitted keys win; everything else the operator wrote survives.

    ONE LEVEL DEEP for dict values, and that depth is the whole rule. The keys st
    emits are dicts the operator also has a legitimate claim on:

      hooks   st replaces the EVENTS it emits — a stale stop direction surviving a
              rewrite is exactly the drift `roles set` exists to remove — but an
              event st does not emit (a Notification hook, a SessionStart prime,
              codex's own `[hooks.state]` trust ledger) is left as found.
      env     st sets BOBBIN_ROLE; an operator's own variables beside it are theirs.

    Deeper than one level would start merging st's hook LISTS with an operator's,
    which is how a removed hook comes back. Shallower is the wholesale clobber this
    fixes. So: one level, emitted wins per sub-key.

    Lives here, shared by both harnesses, because it is not a fact about either
    format — it is st's rule about whose file this is. (It was cli's until codex
    needed the identical rule for TOML; two copies of a merge rule is how two
    formats come to disagree about what an operator is allowed to keep.)
    """
    out = dict(existing)
    for key, value in emitted.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            merged = dict(out[key])
            merged.update(value)
            out[key] = merged
        else:
            out[key] = value
    return out


def _load_json(text: str) -> dict:
    try:
        data = json.loads(text) if text.strip() else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


from .opencode import make_harness as _opencode_harness
from .agy import make_harness as _agy_harness

_HARNESSES = {h.name: h for h in
              (ClaudeHarness(), CodexHarness(), _opencode_harness(ClaudeHarness),
               _agy_harness(ClaudeHarness))}


def all_harnesses() -> tuple[Harness, ...]:
    """Every harness this build implements, DEFAULT FIRST.

    Order is load-bearing for the sniffing readers (runtime.settings_path_in_
    cmdline, stop_directions_in): they ask each harness in turn and take the
    first that recognises what it is looking at. Claude Code first keeps the
    common case first, and every implementation is format-anchored — it answers
    None rather than guessing — so first-match is a decision, not a coin toss.
    """
    return (_HARNESSES[DEFAULT],) + tuple(
        h for n, h in _HARNESSES.items() if n != DEFAULT)


def settings_env_vars() -> tuple[str, ...]:
    """Every environment variable some harness carries its settings pointer in.

    Exists so a PROCESS READER can reconstruct a launch line without knowing
    which program it is looking at. tmux.cmdline reads argv out of `ps`, and argv
    is not the launch line for a program whose pointer is a shell assignment —
    `CODEX_HOME=<dir> codex …` reaches the process as ENVIRONMENT, never as an
    argument. Without this the reader sees a codex agent's argv, finds no
    pointer, and reports a fully-wired agent as a hookless zombie (aegis-506x9).

    Derived from the registry rather than listed, so a third harness with an
    env-borne pointer is covered by declaring `settings_env_var` on itself — the
    reader does not get a third special case, which is how the second one got
    missed.
    """
    return tuple(dict.fromkeys(
        v for h in all_harnesses()
        if (v := getattr(h, "settings_env_var", None))))


def picker_markers() -> tuple[str, ...]:
    """Blocking-picker chrome across EVERY harness this build implements.

    A union rather than a per-card lookup, and that is a fact about the current
    deployment rather than a preference: ClaudeRuntime is instantiated for every
    card regardless of its harness (four call sites, none of them conditional),
    so the pane predicates run Claude Code's markers against codex panes. A codex
    agent stopped on a picker therefore matched nothing and reported `?` — honest,
    unactionable, and precisely the state aegis-qxc2 forbids an agent to sit in.

    The union is safe for the same reason the existing markers are: matching is
    TAIL-ONLY, so the cost of carrying another program's footer strings is that an
    agent which prints one at the very bottom of its pane is called `waiting`. The
    asymmetry is worth stating plainly — a false `waiting` costs a coordinator one
    glance, while the false negative it replaces cost an agent an entire session.
    """
    return tuple(dict.fromkeys(
        m for h in all_harnesses() for m in getattr(h, "picker_markers", ())))


def task_list_evidence(screen: str) -> str:
    """Observed Codex new-task composer, never a running task's input.

    The footer strings were captured in aegis-4f0zje. Ignore attributes and
    trailing padding, and only inspect current chrome, not old conversation.
    No task count is inferred: the composer does not prove how many run.
    """
    from .triage import strip_attrs
    tail = "\n".join(strip_attrs(screen or "").rstrip().splitlines()[-10:])
    if "Describe a new task" in tail or (
            "New task" in tail and "esc tasks" in tail):
        return tail
    return ""


def ready_patterns() -> tuple[str, ...]:
    """Measured ready-UI patterns across registered harnesses.

    The runtime currently receives a pane but not its card, so this is a union
    for the same reason as picker_markers. Matching is tail-only at the caller.
    """
    return tuple(dict.fromkeys(
        p for h in all_harnesses() for p in getattr(h, "ready_patterns", ())))


def stranded_markers() -> tuple[str, ...]:
    """Chrome meaning "the body I just sent is still in the input box".

    Union across the registry, same reason as picker_markers(): the pane readers
    are handed no harness, so a per-program check would only cover the program
    that happens to be the default. Tail-only matching keeps the cost of carrying
    another program's chrome to a false "not delivered" — which is the safe
    direction here, because the failure it replaces is a false "delivered".
    """
    return tuple(dict.fromkeys(
        m for h in all_harnesses() for m in getattr(h, "stranded_markers", ())))


def get(name: str | None) -> Harness:
    """The harness by name. None -> the default, which is every card today.

    RAISES UnknownHarness for a name we do not implement. It does NOT fall back to
    the default: a card that asks for `opencode` and silently gets `claude` is a
    launch that succeeded at being the wrong thing.
    """
    key = name or DEFAULT
    if key not in _HARNESSES:
        raise UnknownHarness(
            f"card names harness {key!r}; this build implements "
            f"{sorted(_HARNESSES)}. Refusing to launch a different program than "
            f"the card asked for."
        )
    return _HARNESSES[key]


def for_card(card: Agent, root=None) -> Harness:
    return get(name_for(card, root=root))


def name_for(card: Agent, root=None) -> str:
    """What harness IS this card's, as a string — including for a card that never
    said. This is what `st anchor --harness` prints, and it answers with the
    DEFAULT rather than blank: "claude" is the true answer for an unset field, and
    an empty status-bar segment would read as "no harness".

    MOST SPECIFIC WINS: the card, then the deployment's rule for its ROLE, then
    the deployment's fleet-wide default, then "claude"
    (config._harness). Same shape as the trait model's precedence, because it is
    the same question — who decided this, and how narrowly?

    `root` is where the deployment's answer lives, so a caller that has no root
    gets the card's own answer and the built-in default. That is a degradation to
    the previous behaviour, never to a wider one — but it does mean the root has
    to be THREADED to every surface that asks, not just the launcher: a gate that
    resolves `claude` while the launcher resolves `codex` is the aegis-85ox
    mismatch with a config file in the middle. The call sites are cli's resolver
    and emitter, ClaudeRuntime (which holds its own root), and tier.role_set's
    capability gate.
    """
    if getattr(card, 'account', None):
        if root is None:
            raise UnknownHarness('named accounts require a deployment root')
        from . import accounts
        from .config import load
        return accounts.selected(card, load(root)).harness
    if card.harness:
        return card.harness
    return _deployment_harness(card.role, root) or DEFAULT


def running_name(cmdline: str | None) -> str | None:
    """Which harness the process on this command line IS, or `None` — cannot tell.

    The counterpart to [`name_for`], and the distinction is the point.
    `name_for` reads the CARD and answers what an agent WILL launch as; this
    reads a live launch line and answers what one IS. They are the same for a
    settled fleet and differ for exactly as long as a conversion is un-relaunched
    (aegis-93fajy) — a window `st agent harness` made routine.

    Asked of each harness in turn via its own `settings_in_cmdline`, the same
    format-anchored, first-match discipline `runtime.settings_path_in_cmdline`
    uses. Each implementation answers `None` rather than guessing, so a line that
    matches nothing yields `None` and NOT the default: "I could not tell which
    program this is" must never render as "claude", which is the reading that
    would quietly reintroduce the card's answer under a new name.
    """
    if not cmdline:
        return None
    for program in all_harnesses():
        if program.settings_in_cmdline(cmdline) is not None:
            return program.name
    return None


def resolve_model(card, root=None) -> str | None:
    """Which MODEL this card runs, or None to let the harness choose its own.

    MOST SPECIFIC WINS: the card, then the deployment's rule for its ROLE, then
    the deployment's fleet-wide default, then None — the same ladder as
    resolve_harness, because it is the same question one axis over.

    None is a REAL answer here and not a failure, which is where this differs
    from harness: `claude` is a sane fallback program, but there is no sane
    fallback MODEL — shantytown does not know which slugs a given harness can
    reach, and inventing one would pin every card in the fleet to a guess that
    goes stale on the provider's schedule. None means "say nothing", the flag is
    omitted, and the harness applies its own default. That is the behaviour every
    deployment predating this table already has, so adding the table changes
    nothing for anyone who does not write it.
    """
    if getattr(card, "model", None):
        return card.model
    if getattr(card, 'harness_options', None) and not getattr(card, 'account', None):
        from .harness_options import model as selected_model
        selected = selected_model(card, name_for(card, root))
        if selected is not None:
            return selected
    if root is not None:
        from . import accounts
        from .config import load
        account = accounts.selected(card, load(root))
        if account is not None:
            return account.model
    return _deployment_model(getattr(card, "role", None), root)


def _deployment_model(role: str | None, root) -> str | None:
    """The deployment's [model] answer for a role, or None if it never said.

    load_or_default for the same reason _deployment_harness uses it: this runs on
    the LAUNCH path, and a typo elsewhere in the config must not silently move a
    card onto a different model — it surfaces as the config error at the top of
    the command, while an unreadable file means "the deployment did not say".
    """
    if root is None:
        return None
    from .config import load_or_default
    cfg, _err = load_or_default(root)
    if role and cfg.model_by_role.get(role):
        return cfg.model_by_role[role]
    return cfg.model_default


def _deployment_harness(role: str | None, root) -> str | None:
    """The deployment's [harness] answer for a role, or None if it never said.

    load_or_default, never load: this resolves on the LAUNCH path and inside
    hooks, and a config typo must surface as the config error at the top of a
    command — not as a fleet that mysteriously reverted to Claude Code. An
    unreadable file therefore means "the deployment did not say", which is what a
    deployment with no file gets.
    """
    if root is None:
        return None
    from .config import load_or_default
    cfg, _err = load_or_default(root)
    if role and cfg.harness_by_role.get(role):
        return cfg.harness_by_role[role]
    return cfg.harness_default


def clear_command_for(card: Agent, root=None) -> "str | None":
    """The clear command of the program THIS CARD runs, or None.

    Asked of `for_card`, never of whatever runtime the CLI happened to build —
    that mismatch is aegis-85ox, where a gate interrogated a hardcoded
    ClaudeRuntime while the launched program came from the card. A capability
    read off an object the card cannot select is a capability nobody is gating.
    """
    return getattr(for_card(card, root), "clear_command", None)


def bypass_verifiable(card: Agent, root=None) -> bool:
    """Whether this card's program can PROVE bypass survived a clear.

    False while unmeasured, and false is the answer that costs nothing: it only
    routes a bypassed card to the mechanism it already used.
    """
    return bool(getattr(for_card(card, root), "bypass_markers", ()))


def bypass_intact(card: Agent, screen: str, root=None) -> "bool | None":
    """Did bypass survive? True / False / None = COULD NOT ASK.

    Three-valued on purpose. Collapsing "I could not look" into "it is gone"
    would make every unmeasured harness escalate a healthy soft clear into a
    process restart; collapsing it into "it is fine" would reinstate exactly the
    aegis-3laza failure. Neither is available, so the caller gets the honest
    third answer and decides — and the caller that matters (cycle) never even
    reaches here for an unmeasured harness, because plan() kept it off the soft
    path in the first place.
    """
    markers = getattr(for_card(card, root), "bypass_markers", ())
    if not markers:
        return None
    return any(m in (screen or "") for m in markers)


def resolve_fallback_model(card, root=None) -> str | None:
    """Where this card goes when its MODEL is out of budget, or None.

    The operator, 2026-09-21: "we hit fable limits. we need to support this in st".

    A USAGE LIMIT IS NOT AN OUTAGE, and the whole feature turns on that. An
    expired login (aegis-arma) means nothing can run until a human logs in. A
    dead remote means the network is gone. A usage limit means the account is
    healthy, the agent is healthy, the work is still there, and exactly one model
    is unavailable for a bounded while. It is the only fault in this system that
    a supervisor can clear on its own without a person and without waiting — by
    running the same agent on a different model.

    SAME LADDER as resolve_model, deliberately: the card, then the deployment's
    rule for its ROLE, then the deployment's fleet-wide fallback, then None. A
    reader who has learned one has learned the other.

    None means DO NOT SWITCH, and it is the correct default rather than a gap.
    shantytown does not know which slugs a harness can reach, and a guessed
    fallback would move a limited agent onto a model the deployment never chose —
    quietly, unattended, and at the moment nobody is watching. A deployment that
    wants the switch says so; one that does not gets the honest report and waits
    out the reset, which is what it already did.

    NEVER RETURNS THE MODEL THE CARD IS ALREADY ON. A fallback equal to the
    current model is a relaunch onto the same limit — it reads as a fix, costs a
    session, and comes straight back, which is the crash-loop shape tend already
    refuses to feed.
    """
    current = resolve_model(card, root)
    declared = getattr(card, "fallback_model", None) or _deployment_fallback(
        getattr(card, "role", None), root)
    if declared and declared == current:
        return None
    return declared


def _deployment_fallback(role: str | None, root) -> str | None:
    """The deployment's [model] fallback answer for a role, or None.

    load_or_default, for the reason _deployment_model gives: this resolves on a
    recovery path, and a config typo elsewhere must surface as the config error
    at the top of a command rather than as a fleet that silently declines to
    fail over.
    """
    if root is None:
        return None
    from .config import load_or_default
    cfg, _err = load_or_default(root)
    if role and cfg.model_fallback_by_role.get(role):
        return cfg.model_fallback_by_role[role]
    return cfg.model_fallback
