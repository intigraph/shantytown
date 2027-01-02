"""feed_check — the administrator's Rule Zero HARD GATE (aegis-hfta).

`python -m shantytown.feed_check --root <root>`, a Stop hook that runs beside the
administrator's drain (settings_for_role administrator). It BLOCKS the
coordinator's own stop while FREE feedable workers AND DISPATCHABLE beads both
exist, so the coordinator physically cannot go idle with the fleet idle.

WHY A HOOK AND NOT A RULE. sattler stalled — handled one question, stopped, left
nine agents idle with a full ready queue. A rule in the operating file relies on
the coordinator remembering; a Stop hook does not. Claude Code Stop hooks may
return {"decision":"block","reason":...}, which prevents the stop and injects the
reason as the coordinator's next input — so the coordinator is forced back to work
instead of idling. This is the mechanism-over-memory version (aegis-mt0r) aimed at
the coordinator, and the hard-gate sibling of tend's soft idle-fleet push.

SELF-TERMINATING, NOT A LOOP. The block is gated on the REAL state (free>0 AND
dispatchable>0), which the coordinator resolves by DISPATCHING. Each dispatch drops
`free`; when free hits 0 (or no dispatchable work remains), the next stop is
ALLOWED. It terminates on the RIGHT condition — the fleet being fed — never on a
loop counter. Feed everyone and it lets you stop.

FAIL OPEN, non-negotiable. If the registry, tmux, or bd is unreachable, or ANYTHING
errors, the stop is ALLOWED (exit 0, no block). A hook that wedges the admin's stop
on a transient bd hiccup is worse than the stall it prevents. Every path here is
wrapped so the block is emitted ONLY when we are certain both conditions hold; all
else — including every exception — allows the stop.

Two definitions carry the "never false-trap" constraint:

  FREE = FEEDABLE. A free worker is one that is IDLE and whose LIVE PROCESS carries
  the stop-event `send` wiring (aegis-0v97). A gastown-dark worker carries none —
  it cannot report, so dispatching to it is into a black hole, and its idleness is
  NOT a reason to block. Unreadable wiring counts as NOT feedable (the safe
  direction: exclude, so a transient read never traps the coordinator).

  DISPATCHABLE = ACTUALLY FEEDABLE, not merely open. A ready bead assigned to a
  dark worker is stuck, not dispatchable. So a bead counts only if it is unassigned
  (claimable by any free worker) or assigned to a free-feedable one. A board of
  all-dark-assigned beads is not dispatchable -> allow the stop.
"""
from __future__ import annotations
import json
import os
import subprocess
import sys
from pathlib import Path

from .answer import Answer
from .inbox import (OperationClaimRefused, is_deploy_operation, is_anchor, is_decision, is_board_message,
                    is_ops_record, is_unfeedable, item_type)
from .ask_visibility import is_ask
from . import handoff_text
from . import job_first


def _root(argv: list[str]) -> Path:
    """--root <dir>, else the shared discovery chain (deployment.resolve_root).

    ONE resolver, four callers. This function was written out longhand in the CLI
    and in each of the three hook entry points, which is the drift deployment.py
    exists to prevent — and it meant extending discovery would have had to be done
    four times or be done inconsistently.
    """
    if "--root" in argv:
        return Path(argv[argv.index("--root") + 1])
    return resolve_root()[0]


_DEFAULT_DARK = ""


def dark_agents(root=None) -> set[str]:
    """The gastown-dark crew: agents that route NO stop event to this coordinator
    and strand any bead dispatched to them. Override via SHANTY_DARK_AGENTS (space-
    or comma-separated); deployments must explicitly declare exclusions.

    WHY A NAME DENYLIST AND NOT THE `send`-WIRING GATE (measured 2026-07-23, sattler).
    The wiring gate below excludes an agent that carries no `send` direction — but a
    respawned gastown agent DOES carry it: aegis-b686's masked-daemon cron / gt
    handoff-respawn brings these panes back within seconds of a kill, re-primed with
    the shantytown worker settings (hence the send hook). So the wiring gate cannot
    tell them apart, and killing them is whack-a-mole (st agent stop refuses them as
    not-st-owned; a raw tmux kill is undone by the respawner one interval later).
    They rendered `idle`, tripped Rule Zero on every coordinator stop, and a dispatch
    to one stranded the bead in_progress on a pane with no live consumer (8 beads
    stranded before this fix). A name denylist is the only respawn-proof exclusion."""
    from .deployment import deployment_default
    raw = deployment_default(root, "SHANTY_DARK_AGENTS") or _DEFAULT_DARK
    return {n for n in raw.replace(",", " ").split() if n}


def st_launched_agents(root) -> set[str] | None:
    """Agents with a launch stamp under <root>/launched — the ones `st agent new`
    itself started. None = the store is missing, unreadable, or EMPTY: we
    CANNOT TELL who is ours, so the caller must apply NO ownership gate (an
    empty store proves nothing about ownership; a fresh deployment with no
    stamps yet must not starve its whole fleet).

    THE STRUCTURAL FIX FOR THE DARK-CREW TRAP (aegis-2j2r, measured
    2026-07-23). The gastown crew-watchdog respawns its own fleet every 3
    minutes, re-primed with this deployment's worker settings — so those panes
    carry the `send` wiring the feedability gate keys on, while routing no
    stop event to this coordinator and stranding every bead dispatched to
    them. The name denylist (dark_agents above) shields the known eight; this
    gate is the general form: st only feeds agents st launched, and the launch
    stamp (launched.py, written by `st agent new` at launch) is precisely that
    signal — the same ownership fact behind `st agent stop`'s refusal to kill panes
    it does not own. Measured at introduction: all 10 live st workers
    stamped, all 8 gastown-respawned panes unstamped — perfect separation."""
    try:
        d = Path(root) / "launched"
        return {p.stem for p in d.glob("*.json")} or None
    except OSError:
        return None


def haul_hold_reason(root, agent: str) -> str:
    """A deliberate stop or gaming hold must precede claims and continuation."""
    if root is None:
        return ""
    from . import feed_hold
    if held := feed_hold.reason(root, agent):
        return held
    from .cycle import Requests
    if agent in Requests(Path(root)).pending():
        return "context cycle pending; keep the haul queued until the cycle completes"
    from . import agent_hold
    if held := agent_hold.reason(root, agent):
        return held
    from .stopped import FilesStops
    from . import quiet_time as gaming
    if FilesStops(Path(root) / "stopped").get(agent) is not None:
        return "deliberately stopped; relaunch clears the stop stamp"
    return gaming.read(Path(root)).refusal


class PaneUnknown(ValueError):
    """A strict census could not tell a pane's state; never read as not idle.

    `workers` maps each worker's name to a short reason code. Without the name
    a voided count could not be traced to the pane that voided it. Never put
    pane contents here: it reaches the failure note and the log."""

    def __init__(self, message, workers=None):
        super().__init__(message)
        self.workers = dict(workers or {})


def _pane_state(panes, pane, runtime, **bounded) -> str:
    """One read of one pane, as a verdict. The screen itself stays in here."""
    from . import triage as triage_mod
    from .runtime import asks_a_question, auth_expired, limit_reached
    screen = panes.capture(pane, attrs=True, **bounded)
    plain = triage_mod.strip_attrs(screen)
    # A login-expired pane, or one out of model budget, renders idle but cannot
    # run a single call. Counted as free, it once blocked the coordinator's stop
    # to go feed agents that could not work, so both have their own verdict.
    return triage_mod.work_state(
        screen, runtime.shows_ready_ui(plain),
        awaiting=asks_a_question(runtime, plain),
        auth_dead=auth_expired(runtime, plain),
        limited=limit_reached(runtime, plain))


def free_feedable_workers(reg, panes, runtime, root=None, roles=("worker",), *, strict=False,
                          looks=None) -> list[str]:
    """IDLE workers st can actually dispatch to — the same idle verdict `st crew`
    shows, gated on the `send` wiring so a dark worker is never counted as free.
    When `root` is given, additionally gated on the launch stamp: agents st did
    not launch are not st's to feed (st_launched_agents).

    RETIRED CARDS ARE NOT FEEDABLE (aegis-w4k8n). Retiring a card stops `st fleet tend`
    RESPAWNING that agent; it does not kill a pane that is already up. So a
    retired agent mid-turn stays live, stays idle, and — until this gate — read as
    dispatchable capacity. Measured after the roster cut: all SIX names this
    returned were retired, i.e. the true feedable count was zero and every name
    Rule Zero handed the coordinator was one `st go` would refuse.

    The gate lives HERE, in the one computation the soft alert (IdleFleetAlerter)
    and the hard stop gate share, precisely so they cannot disagree about who is
    free — a second opinion is the thing this function exists to prevent.

    `roles` EXISTS SO THE HAUL FEED CAN ASK ABOUT LEADS WITHOUT CHANGING WHO IS
    "FREE" (aegis-n9f2pc). It defaults to workers, so every existing caller —
    the Rule Zero coordinator alert and the hard dispatch gate — is byte-for-byte
    unchanged. `idle_haulable_leads` below is the only caller that widens it, and
    it feeds only the haul path: a lead's OWN assigned ready work, never the
    unassigned-dispatch list. Administrators are excluded from both.

    A SECOND COPY OF THESE GATES WAS THE ALTERNATIVE AND IT IS THE WRONG ONE.
    There are six here (role, retired, dark, launch stamp, idle verdict, send
    wiring) and each was added because it was measured missing. Re-deriving them
    for leads is exactly the drift the paragraph above forbids — the two would
    agree until the night they don't.

    `looks` (idle_work.PaneLooks) is passed by the idle census only. It reads an
    UNSURE pane once more and collects in `looks.unknown` every worker whose
    pane or wiring stayed unknown. `strict` raises for those once every pane has
    been read; any other caller that counts must check `looks.unknown` itself.
    """
    from . import session_budget as _sb
    from . import triage as triage_mod
    from .runtime import live_wiring
    # tend owns the retirement predicate; imported HERE rather than at module
    # level to match this function's other deferred imports and to keep
    # feed_check free of a top-level dependency on the supervisor.
    from .tend import is_retired
    from .ephemeral import is_ephemeral_name

    dark = dark_agents(root)
    stamped = st_launched_agents(root) if root is not None else None
    cards = []
    for ag in reg.all().exact():
        if ag.role not in roles or not ag.pane or not panes.exists(ag.pane):
            continue
        # Cheap, and FIRST among the card checks — the same ordering rule
        # tend._one states: a retirement test that runs after the logic it is
        # meant to veto is a test that can be reached too late. `retired` is
        # tri-state (None = not expressed), and every consumer tests truthiness.
        if is_retired(ag):
            continue                     # deliberately stopped -> not a target
        if is_ephemeral_name(ag.name):
            continue                     # one job, then torn down: never board
                                         # capacity (aegis-c01c.2)
        if haul_hold_reason(root, ag.name):
            continue
        if ag.name in dark:
            continue                     # gastown-dark: respawns + carries send
                                         # wiring, but routes no stop to us (dark_agents)
        if stamped is not None and ag.name not in stamped:
            continue                     # no launch stamp -> not launched by st
                                         # -> not ours to feed (st_launched_agents)
        cards.append(ag)
    seen = [(ag, _pane_state(panes, ag.pane, runtime)) for ag in cards]
    if looks is not None:
        seen = looks.settle(
            seen, lambda pane, **bounded: _pane_state(panes, pane, runtime, **bounded))
    unknown = looks.unknown if looks is not None else {}
    out = []
    for ag, state in seen:
        if state == triage_mod.UNSURE:
            unknown.setdefault(ag.name, "pane_unclear")
        if state != triage_mod.IDLE:
            continue
        # AT ITS SESSION CEILING IS NOT FREE (aegis-qviejh). `st crew` already
        # renders this agent `ceiling (items)` and the haul feed already refuses
        # to feed it — this function did neither, so Rule Zero kept handing the
        # coordinator names that no dispatch can serve. Asking the SAME gate the
        # other two ask is the point; a second opinion here is exactly what this
        # docstring forbids. Gated on `root` because that is where the budget
        # lives, and fails open, so an unreadable budget never withholds an
        # agent from work.
        if root is not None and _sb.at_ceiling(root, ag.name) is not None:
            continue
        wiring = live_wiring(ag.pane, panes.cmdline)
        if wiring is None:
            unknown.setdefault(ag.name, "wiring_unreadable")
        if wiring is None or "send" not in wiring.directions:
            continue                     # dark or unreadable -> not feedable
        out.append(ag.name)
    if strict and unknown:
        raise PaneUnknown("worker pane UNKNOWN", unknown)
    from . import busy_wait
    try:
        waiting = busy_wait.workers(root, reg, out, strict=strict)
    except Exception as exc:
        # UNKNOWN occupancy cannot prove spare capacity. Stop-policy callers
        # fail open by allowing the administrator's stop, not by feeding WIP.
        if strict:
            raise
        print(f"automatic-feed occupancy UNKNOWN ({type(exc).__name__}); "
              "no candidate is proven free", file=sys.stderr)
        return []
    return sorted(name for name in out if name not in waiting)


def idle_haulable_leads(reg, panes, runtime, root=None, *, strict=False, looks=None) -> list[str]:
    """IDLE LEADS, for the HAUL feed only — never for the Rule Zero alert.

    THE HOLE THIS CLOSES (aegis-n9f2pc). tend's haul advance considers exactly
    `free_feedable_workers() | idle_resumable_codex()`. The first is workers-only;
    the second admits leads but ONLY on the codex harness. So a **claude lead**
    is in neither set and can never be fed by tend, however ready its own queue
    is. Three facts then compose into an agent that cannot be reached at all:

      1. a non-empty haul EXCLUDES an agent from the coordinator's feedable list,
         deliberately — its next work is already determined;
      2. the primary advance (stop_event._haul) runs only AT a stop;
      3. an agent already idle at its prompt will not produce another stop.

    So when a haul becomes ready AFTER the last stop, the agent is excluded from
    dispatch (1), unreachable by the stop advance (2), and incapable of
    generating the event that would trigger it (3).

    MEASURED 2026-09-02: dearing idle at 19:31Z with aegis-2b2tti ready and
    assigned; the 19:33:45Z tend pass reported "13 agent(s) · acted on 0" and the
    bead stayed OPEN until a coordinator ran `st go` by hand. Confirmed by
    walking the gates per agent on the live fleet: `wu`, an idle lead, failed
    **only** the role gate — wired, stamped, not retired, not dark, verdict idle.

    THIS IS aegis-rvxcf1'S TWIN, ONE TRIGGER OVER. That bead widened
    stop_event._haul from "workers and CODEX leads" to worker+lead on every
    harness, on measurements showing a claude lead does NOT keep an autonomous
    turn loop past its Stop hook. The tend trigger carried the identical premise
    and was not widened with it, so the fix closed the stop path and left the
    BACKUP path — the one that exists for exactly the case the stop path cannot
    cover — with the same hole.

    SCOPED TO THE HAUL DELIBERATELY. This does not make leads "free": they are
    not added to `free`, so they never enter `dispatchable()` and the coordinator
    is never told to hand a lead somebody else's unassigned bead. It only lets
    tend hand a lead the work that is ALREADY ITS OWN — which is what the haul
    is, and what `st go` had to be typed by hand to do.

    ADMINISTRATORS STAY EXCLUDED, same reasoning as rvxcf1: the coordinator's
    assigned beads are not a haul, and feeding them would put the person who
    dispatches work head-down in a bead.
    """
    return free_feedable_workers(reg, panes, runtime, root=root, roles=("lead",), strict=strict,
                                 looks=looks)


def idle_resumable_codex(reg, panes, runtime, active_beads, root=None, *, strict=False,
                         looks=None) -> list[str]:
    """Idle Codex workers/leads that still own an active anchor.

    This is the belt under the Stop-hook fast path.  A blocked Codex Stop can
    begin a continuation and that continuation can still terminate without a
    second Stop verdict.  Such an agent is excluded from Rule Zero precisely
    because its bead is in progress, so tend must recognize this narrow state
    explicitly.  It is *not* general lead capacity: only an existing anchor is
    resumed and Claude remains untouched. `strict` and `looks` mean what they
    mean in free_feedable_workers.

    `active_beads` must have passed the caller's haul_filter. This function does
    not open its own: a second reading of the job ledger could disagree with the
    one the caller then serves from.
    """
    from . import harness as harness_mod
    from . import triage as triage_mod
    from .runtime import live_wiring
    from .tend import is_retired

    stamped = st_launched_agents(root) if root is not None else None
    names = sorted(hauls([], active_beads))
    unknown = looks.unknown if looks is not None else {}
    seen = []
    for name in names:
        try:
            card = reg.get(name)
        except Exception:
            continue
        if (card.role not in {"worker", "lead"} or is_retired(card)
                or not card.pane or not panes.exists(card.pane)):
            continue
        if stamped is not None and name not in stamped:
            continue
        if haul_hold_reason(root, name):
            continue
        try:
            if harness_mod.name_for(card, root=Path(root)) != "codex":
                continue
            seen.append((card, _pane_state(panes, card.pane, runtime)))
        except Exception:
            if strict:
                raise
            unknown.setdefault(name, "pane_unreadable")
    if looks is not None:
        seen = looks.settle(
            seen, lambda pane, **bounded: _pane_state(panes, pane, runtime, **bounded))
    out = []
    for card, state in seen:
        if state == triage_mod.UNSURE:
            unknown.setdefault(card.name, "pane_unclear")
        if state != triage_mod.IDLE:
            continue
        try:
            wiring = live_wiring(card.pane, panes.cmdline)
        except Exception:
            if strict:
                raise
            wiring = None
        if wiring is None:
            unknown.setdefault(card.name, "wiring_unreadable")
        elif "haul" in wiring.directions:
            out.append(card.name)
    if strict and unknown:
        raise PaneUnknown("continuation pane UNKNOWN", unknown)
    return out


def bd_cwd(reg) -> str | None:
    """The directory `bd` must resolve its store FROM: the ADMINISTRATOR's
    workspace, off its card. None = could not resolve (no admin, no workspace).

    WHY THIS EXISTS (aegis-arma follow-up, measured 2026-07-22). bd resolves its
    store from the ambient cwd, and 'the environment the crew runs in' is only
    the right environment for the STOP HOOK — it fires inside the admin's own
    workspace. The tend loop is a different caller: it runs wherever the
    operator happened to start it, and the live one ran from a checkout with no
    beads store at all. So `bd ready` raised 'no beads database found' on EVERY
    sweep, the alerter's fail-open swallowed it, and the nk0e idle-fleet push
    never fired once — for two days, silently, while the hard gate (same
    computation, right cwd) worked. The admin's workspace is where the
    coordinator itself runs bd, so it is the one directory that is correct for
    every caller.
    """
    for card in reg.all().exact():
        if card.role == "administrator":
            if not card.workspace:
                return None
            # WALK UP to the nearest .beads. The workspace itself does not
            # resolve (measured): each crew workspace is its own git clone and
            # bd stops resolving at the clone boundary, so `bd ready` fails
            # even from the admin's own directory — the store lives at the RIG
            # ROOT above it. We deliberately walk past the git boundary bd
            # respects, because the card's workspace is deployment truth about
            # WHERE THIS FLEET'S RIG IS in a way the ambient cwd never was.
            p = Path(card.workspace)
            for anc in (p, *p.parents):
                if (anc / ".beads").is_dir():
                    return str(anc)
            return None
    return None


def _bd_ready(cwd: str | None = None, root=None, reg=None) -> list[dict]:
    """`bd ready --json` -> the ready (unblocked, open) beads, or raise.

    `cwd` is where bd resolves its store from (see bd_cwd). None falls back to
    the ambient cwd — correct for the stop hook, a coin-flip for anything else;
    a failure propagates to the caller's fail-open."""
# --limit 0 = UNLIMITED (GitHub #28). bd truncates machine-readable output
# SILENTLY: `bd ready --json` returned 10 of 174 and `bd list --json` 50 of
# 190, with empty stderr and exit 0. Every consumer here reasons about the
# WHOLE queue — Rule Zero asks "is there dispatchable work", the plate asks
# "what do I hold" — so a silently short list is a wrong answer, not a small
# one. The upstream bug is bd's; this is the consumer refusing to inherit it.
    # POST-CUTOVER (aegis-mxgzh): on a br deployment this must NOT spawn `bd`.
    # `bd` is retired at the binary and exits 3, so this raised for every caller
    # that had not been migrated — and the ones that had not are the HAUL FEED
    # legs, because notify injects this function itself as a default argument.
    # Fixing queue_state alone therefore repaired the alert path and left the
    # feed dead: alerts fired, nothing was ever fed.
    if root is not None:
        return backend_adapter(root, reg, cwd=cwd).ready().exact()
    r = subprocess.run(["bd", "ready", "--json", "--limit", "0"], capture_output=True, text=True,
                       timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"configured tracker ready failed: {r.stderr.strip()}")
    return json.loads(r.stdout)


def dispatchable(free: set, ready_beads) -> list[tuple[str, str]]:
    """Of the ready beads, those the COORDINATOR has to hand out: the UNASSIGNED
    ones, only.

    THE THREAD REINTERPRETATION (aegis-wjgt groundwork, the operator's call): an
    assigned bead is its worker's OWN QUEUE, not coordinator-dispatch material.
    This used to also count beads assigned to a free worker — which made the
    coordinator the delivery mechanism for work the worker already owned (N
    pings + N manual go's, measured by sattler doing exactly that by hand all
    evening). Under haul semantics the worker's queue self-feeds; the
    coordinator's job is only the work NOBODY owns. `free` is still taken so
    the signature survives; unassigned beads are claimable by anyone free."""
    _ = free
    out = []
    for b in ready_beads:
        # A decision-gated bead is not implementer work — the coordinator must
        # not hand an unassigned one to a worker to "execute" either (aegis-2og7d).
        #
        # NOR one no agent can clear at all: human-blocked work, and RECORDS
        # (handoffs, ANCHOR beads) that have no completion state. Measured
        # 2026-09-12 (aegis-uejki1): 4 of the 12 beads this offered were in that
        # class, and the resulting "12 ready" was read as an idle agent having
        # work — a wrong answer to the question the feed count is asked.
        # A MESSAGE is not work either, and the assignee test above only hides
        # that by accident: messages are normally assigned to their recipient, so
        # they never reach the rest of this loop. Re-pooling CLEARS an assignee
        # while leaving the bead ready (see hauls' docstring), and an unassigned
        # message would then be offered to a worker as dispatchable work. This is
        # also the single-predicate discipline is_board_message exists for — the haul
        # advance, hauls() and this function are meant to agree about what a
        # worker may be handed, and this one was the odd path out.
        if (is_deploy_operation(b) or b.get("assignee")
                or b.get("issue_type") == "epic"
                or any(str(label).strip().lower().startswith("parked:")
                       or str(label).strip().lower() == "feed:manual"
                       for label in (b.get("labels") or []))
                or is_board_message(b.get("title", ""))
                or is_ask(b) or is_decision(b.get("labels"))
                or is_unfeedable(b.get("title", ""), b.get("labels"), item_type(b))
                # is_unfeedable reads labels only, so a row typed ops with no
                # producer label was offered as dispatchable work.
                or is_ops_record(b)):
            continue
        out.append((b.get("id", "?"), b.get("title", "")))
    return out


HAUL_METRICS = "haul.json"


def _count_unreadable(root, files, log) -> None:
    """st_haul_ledger_unreadable_total: a bad record no longer stops the fleet,
    so the only trace left of it must be visible somewhere other than stderr."""
    from . import ephemeral
    from .files import write_json_atomic
    path = ephemeral.ledger_dir(root) / HAUL_METRICS
    try:
        with ephemeral.lock(root):
            try:
                state = json.loads(path.read_text())
            except FileNotFoundError:
                state = {}
            state["unreadable_total"] = int(state.get("unreadable_total", 0)) + len(files)
            write_json_atomic(path, state)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log(f"haul: unreadable-ledger metric UNKNOWN ({type(exc).__name__})")


def haul_metrics(root) -> str:
    from . import ephemeral
    try:
        state = json.loads((ephemeral.ledger_dir(root) / HAUL_METRICS).read_text())
        total = int(state.get("unreadable_total", 0))
    except FileNotFoundError:
        total = 0
    except (OSError, ValueError, TypeError, AttributeError):
        return "# haul ledger metrics UNKNOWN\n"
    return ("# TYPE st_haul_ledger_unreadable_total counter\n"
            f"st_haul_ledger_unreadable_total {total}\n")


class HaulFilter:
    """One pass's haul exclusions: the ledger is read once and each item is
    judged once, however many candidate lists the pass asks about. A stop
    once repeated every ledger and forge read, and every log line, three times.

    TWO QUESTIONS, and one set of held items cannot answer both. Calling the
    filter says which items may be SERVED; occupying() says which items still
    keep their owner BUSY. They differ when the job records cannot be read: the
    item is not served, but its owner is not free either. One answer for both
    once turned an unreadable ledger into spare capacity, and owners of started
    work were given a second item.
    """

    def __init__(self, root, log, *, waits=True, count=True):
        self._root, self._log, self._waits, self._count = root, log, waits, count
        self._read = root is None
        self._error: OSError | None = None
        self._held: dict[str, str] = {}
        self._unknown: dict[str, str] = {}
        # item -> "free", "waiting" (on a recorded event), "unknown" (job
        # records unreadable) or "held" (by a job, a ticket or a gate).
        self._decided: dict[str, str] = {}

    def _jobs(self) -> None:
        if self._read:
            return
        self._read = True
        from . import ephemeral
        try:
            held, self._unknown, unreadable = ephemeral.haul_holds(self._root)
        except OSError as exc:
            self._error = exc
            return
        self._held = {item: "held by " + ", ".join(on) for item, on in held.items()}
        for name in unreadable:
            self._log(f"haul: job record {name} unreadable; it holds only the items it names, others proceed")
        if unreadable and self._count:
            _count_unreadable(self._root, unreadable, self._log)

    def require_jobs(self) -> None:
        """Raise the OSError of a ledger or queue that cannot be listed.

        Then any item may be in a job's hands, unowned ones too, so a caller
        that hands out work must end its pass as UNKNOWN."""
        self._jobs()
        if self._error is not None:
            raise self._error

    def _judge(self, rows) -> None:
        from . import quiet_waits
        from .plate_capacity import drop_gated
        self._jobs()
        fresh = []
        for row in rows:
            item = row.get("id")
            if item in self._decided:
                continue
            if why := self._held.get(item):
                self._log(f"haul: {item} {why}")
                self._decided[item] = "held"
                continue
            why = type(self._error).__name__ if self._error else self._unknown.get(item)
            if why:
                self._log(f"haul: {item} live job UNKNOWN ({why})")
            self._decided[item] = "unknown" if why else "free"
            fresh.append(row)
        if not fresh:
            return
        # A gate is in the row itself, so it is certain whatever the ledger says.
        open_rows = drop_gated(fresh, self._log)
        open_ids = {row.get("id") for row in open_rows}
        for row in fresh:
            if row.get("id") not in open_ids:
                self._decided[row.get("id")] = "held"
        free = self._only(open_rows, "free")
        if free and self._waits:
            ready = {row.get("id") for row in
                     quiet_waits.ready(free, root=self._root, log=self._log)}
            for row in free:
                if row.get("id") not in ready:
                    self._decided[row.get("id")] = "waiting"

    def _only(self, rows, *states):
        return [row for row in rows if self._decided[row.get("id")] in states]

    def __call__(self, rows) -> list:
        """The rows that may be served."""
        rows = list(rows)
        self._judge(rows)
        return self._only(rows, "free")

    def unread(self, rows) -> list:
        """The rows whose job records could not be read."""
        rows = list(rows)
        self._judge(rows)
        return self._only(rows, "unknown")

    def occupying(self, rows) -> list:
        """The rows that are still their owner's work: all but those that a
        job, a ticket or a gate is KNOWN to hold."""
        rows = list(rows)
        self._judge(rows)
        return self._only(rows, "free", "waiting", "unknown")


def haul_filter(root, log, *, waits=True, count=True) -> HaulFilter:
    """The filter of one pass. Both haul triggers, the stop and the periodic
    pass, ask this one. The periodic pass once read the gates only, and served
    an owner the same item again and again while a job was working on it.

    `waits=False` leaves recorded CI and install waits unread; that can need the
    forge. `count=False` leaves the unreadable-record counter alone; that takes
    the ledger lock, which a launch can hold for as long as it runs."""
    return HaulFilter(root, log, waits=waits, count=count)


def occupancy_filter(root, log=None) -> HaulFilter:
    """haul_filter for a caller that only asks who has work.

    Use occupying() for that question: a worker whose only items are held by
    jobs, tickets or gates reads as free, one whose job records are unreadable
    does not. A recorded CI or install wait is work here, as it always has been,
    so no event is read."""
    return haul_filter(root, log or (lambda msg: print(msg, file=sys.stderr)),
                       waits=False, count=False)


def hauls(ready_beads, in_progress_beads=(), *, root=None, log=None,
          available=None) -> dict[str, list[str]]:
    """worker name -> the READY beads already assigned to them: each worker's
    own queue (the HAUL, in tracker-native terms — aegis-wjgt).

    A worker with a non-empty queue is SELF-FEEDING: excluded from the feedable
    free list (its next work is already determined; dispatching into it or
    alerting the coordinator about it are both noise). bd's assignee is a crew
    path (beads_aegis/crew/<name>) or a bare name; the trailing segment is the
    worker name, same parse the old dispatchable used.

    MESSAGES ARE NOT A QUEUE, and here that mistake is worse than on the haul.
    This function decides who is SELF-FEEDING, and a self-feeding worker is
    EXCLUDED from the Rule Zero feedable list. So an idle worker holding three
    unread `inbox:` items read as "its next work is already determined" — it
    vanished from the coordinator's free list and got dispatched nothing, while
    the gate that exists to stop the fleet going idle counted it as busy. Same
    predicate as the plate readers and the haul advance (inbox.is_board_message).

    IN_PROGRESS ITEMS COME FIRST, and they were previously absent ENTIRELY
    (aegis-ap4gm). An item the worker ALREADY STARTED is the strongest possible
    next-item signal — stronger than anything merely ready — so it ranks ahead.

    Only ASSIGNED ones are taken. An in_progress bead with an EMPTY assignee is a
    different defect and must not be papered over here: re-pooling (`bd update
    -a ""`) clears the assignee and leaves the status at in_progress, so the bead
    is in no haul, on no plate and out of `bd ready` — it leaves the board
    entirely, and the agent that handed it back did everything right. Pretending
    someone owns it would hide that; the fix is resetting the status to `open`.

    `available` is the question this pass asks of the filter it already opened:
    the filter itself for what may be served, its occupying() for who is busy.
    So one pass judges every list by one reading of the job ledger. Without it,
    `root` opens a full filter and asks what may be served. With neither, only
    the gates are read: right for rows that were filtered before, and for
    nothing else.
    """
    out: dict[str, list[str]] = {}
    log = log or (lambda msg: print(msg, file=sys.stderr))
    rows = [b for b in [*in_progress_beads, *ready_beads] if b.get("assignee")]
    if available is None:
        available = haul_filter(root, log, waits=root is not None)
    for b in available(rows):
        assignee = b.get("assignee")
        # A message is not a queue; NEITHER is a decision-gated bead. A worker
        # whose only ready item is a decision-needed bead has NO real queue, so
        # it must stay on the coordinator's feedable free list rather than read
        # as self-feeding (aegis-2og7d) — the same reasoning as messages above.
        if (is_deploy_operation(b) or not assignee or is_board_message(b.get("title", ""))
                or is_ask(b) or is_decision(b.get("labels")) or is_anchor(b.get("labels"))
                or is_unfeedable(b.get("title", ""), b.get("labels"), item_type(b))
                # is_unfeedable reads labels only, so a row typed ops with no
                # producer label was offered as dispatchable work.
                or is_ops_record(b)):
            continue
        name = assignee.split("/")[-1]
        if not name:
            continue
        bid = b.get("id", "?")
        # De-dup defensively. The two sources are disjoint by bd's own status
        # semantics today; this must not yield a doubled queue entry if that
        # ever stops being true.
        if bid not in out.setdefault(name, []):
            out[name].append(bid)
    return out


class _Item:
    """The two attributes `governor.Verdict.admits` reads, off a bd JSON bead.

    A SHIM AND NOT A SECOND RULE. The alternative — re-implementing "does this
    priority clear the floor" here against the same dicts — is exactly the
    duplicated constant this bead forbids: two copies of a comparison whose sign
    is already documented as a foot-gun, in two files, drifting the first time a
    tier gains a field. So the ONE resolver `st go` uses is called with an object
    shaped the way it expects, and this class is the whole adaptation.
    """
    __slots__ = ("id", "priority")

    def __init__(self, bead: dict):
        self.id = bead.get("id", "?")
        p = bead.get("priority")
        # bd emits ints; anything unparseable becomes None, which `admits`
        # already refuses under a floor (it cannot be SHOWN to clear it).
        try:
            self.priority = None if p is None else int(p)
        except (TypeError, ValueError):
            self.priority = None


def throttle(ready: list[tuple[str, str]], beads, admits) -> tuple[list, list]:
    """Split the dispatchable list into (admitted, held) by the GOVERNOR's rule.

    WHY THIS EXISTS (aegis-diasw). Rule Zero and the governor contradicted each
    other in production: `st fleet tend` reported a 50% tier admitting only P1-and-above
    while feed_check ordered a dispatch and named three P2 beads as its top
    candidates — every one of which `st go` then refused. A blocking stop hook
    demanding an action a second mechanism forbids has exactly one easy way out,
    and it is the wrong one: bump the P2 to P1 and the alarm stops.

    So "dispatchable" now means PASSES THE FLOOR, not merely open-and-unassigned.
    `admits` is the callable off the governor's own Verdict — the same object
    `st go` gates on — never a floor re-derived here.

    `admits` of None means no governor is configured, which is the default and
    must behave exactly as before: everything admitted, nothing held.
    """
    if admits is None:
        return list(ready), []
    by_id = {b.get("id"): b for b in beads}
    ok, held = [], []
    for bid, title in ready:
        why = admits(_Item(by_id.get(bid) or {"id": bid}))
        (held if why else ok).append((bid, title, why) if why else (bid, title))
    return ok, held


def held_reason(free: list[str], held: list[tuple[str, str, str]]) -> str:
    """Why the stop is being ALLOWED with idle workers and a full queue.

    THE POINT IS THAT IT SPEAKS. Rule Zero going quiet is the correct behaviour
    under an engaged tier and it is also exactly what a broken feeder looks like;
    the coordinator cannot tell them apart from silence, and the one it will
    assume is the one that makes it act.

    IT DOES NOT FORBID THE PRIORITY BUMP (ruled by the operator on aegis-diasw, which
    withdrew the decision that would have removed the escape hatch from `st go`).
    The hatch is legitimate BECAUSE the bump is recorded — bd history carries
    priority per revision with timestamps, so an inflation is visible and
    diffable after the fact. What was wrong was never that the hatch existed; it
    was that a BLOCKING stop hook pushed the coordinator toward it while the
    governor forbade the dispatch. Removing the push is the fix, and this
    function is the removal. So it states that idle is correct and stops there:
    a deliberate re-grade by an actor that has read this line is a judgement
    someone can audit, which is a different thing entirely from one manufactured
    by two mechanisms disagreeing.
    """
    why = held[0][2] if held else ""
    return (f"RULE ZERO YIELDS to the usage governor: {len(free)} idle "
            f"worker(s) ({', '.join(sorted(free))}) and {len(held)} ready "
            f"item(s), 0 of which clear the priority floor. IDLE IS THE CORRECT "
            f"STATE — the throttle is holding, the feeder is not broken, and the "
            f"work is untouched. Nothing here needs doing. Governor says: {why}")


def _reason(free: list[str], ready: list[tuple[str, str]], *, pool: bool = False) -> str:
    top = "; ".join(f"{bid} {title}"[:70] for bid, title in ready[:3])
    if pool:
        return (
            f"RULE ZERO — do not stop with ready work unstarted. {len(ready)} dispatchable "
            f"item(s) ready and {len(free)} feedable worker(s) IDLE ({', '.join(free)}). "
            f"Start ephemeral jobs before you stop, independent items at the same time "
            f"({job_first.command()}). Give a worker (`st go <item> <worker>`) only what "
            f"improves its lane or what no job can do. Top ready: {top}.")
    return (
        f"RULE ZERO — do not stop with the fleet idle. {len(free)} feedable "
        f"worker(s) IDLE ({', '.join(free)}) and {len(ready)} dispatchable item(s) "
        f"ready. Dispatch before you stop (`st go <item> <worker>`), then this stop "
        f"is allowed. Top ready: {top}.")


def governor_admits(root):
    """The governor's `item -> "" | why` for this root, or None if none is
    configured. A PURE READ (`persist=False`): asking whether work is dispatchable
    must never ratchet fleet policy — `st fleet tend` is the one writer of the engaged
    tier, and a stop hook that advanced hysteresis would make the governor's state
    depend on how often agents happened to stop.

    Returns None on ANY failure, which is the fail-open direction this whole
    module is built on: an unreadable governor must degrade to the old behaviour
    (nag about everything), never to a silent refusal to nag about anything.
    """
    try:
        from . import config
        from . import quiet_time as gaming
        hold = gaming.read(Path(root))
        if hold.held:
            return lambda item: hold.refusal
        from . import governor as gov_mod
        cfg, _err = config.load_or_default(Path(root))
        if not cfg.governor.active:
            return None
        gov = gov_mod.Governor(cfg.governor, gov_mod.reader_for(cfg.governor),
                               gov_mod.FilesGovernorState(Path(root)))
        return gov.evaluate(persist=False).admits
    except Exception:      # noqa: BLE001 — no governor readable -> ungoverned
        return None


def haul_governor_verdict(root, card):
    """Read the dispatch governor for this card without advancing hysteresis."""
    if root is None:
        return None
    from types import SimpleNamespace
    from .cli import _governors, _governor_for
    cfg, governors = _governors(SimpleNamespace(root=Path(root)))
    from . import work_class, governor as gov_mod
    if not governors:
        if not cfg.governor.admit_class:
            return None
        return work_class.for_card(
            gov_mod.Verdict(reading=gov_mod.Reading(source="none")),
            cfg.governor, card, root)
    _harness, governor, unconfigured = _governor_for(cfg, governors, card, root)
    return work_class.for_card(
        unconfigured if unconfigured is not None else governor.evaluate(persist=False),
        cfg.governor, card, root)


def worker_governor_admissions(root, reg, workers):
    """Usage admission per candidate card; no base-lane opinion for the fleet."""
    from types import SimpleNamespace
    from .cli import _governor_verdicts_for
    from . import quiet_time
    hold = quiet_time.read(Path(root))
    cards = [card for card in reg.all().exact() if card.name in workers]
    if hold.held:
        return {card.name: lambda item, reason=hold.refusal: reason for card in cards}
    verdicts = _governor_verdicts_for(SimpleNamespace(root=Path(root)), cards)
    from . import work_class
    class_items = {}
    def admission(name, lane, verdict):
        def check(item):
            current = item
            effective = verdict
            if verdict is not None and verdict.admit_class:
                if item.id not in class_items:
                    class_items[item.id] = work_class.read_item(Path(root), item)
                current = class_items[item.id]
            why = effective.admits(current, name) if effective is not None else ''
            return f'{lane} ({name}): {why}' if why else ''
        return check
    return {name: admission(name, lane, verdict)
            for name, (lane, verdict) in verdicts.items()}


def admitted_haul(beads, card, verdict, log, *, root=None):
    """Keep refused work queued; both haul triggers use dispatch's own rule."""
    from .frozen import eligible
    from . import dream_drain
    maximum = dream_drain.limit(root, card)
    admitted = []
    for bead in eligible(beads, root=root, log=log):
        item = _Item(bead)
        if maximum is not None and (item.priority is None or item.priority > maximum):
            log(f"haul: {card.name} {item.id} parked by dream drain (P{maximum} or higher)")
            continue
        if verdict is not None and verdict.admit_class:
            from .work_class import read_item
            item = read_item(root, item)
        why = verdict.admits(item, card.name) if verdict is not None else ""
        if why:
            log(f"haul: {card.name} {item.id} parked by governor — {why}")
            continue
        if verdict is not None and verdict.waives(item, card.name):
            log(f"haul: {verdict.waiver_says(item, card.name)}")
        admitted.append(bead)
    return admitted


def startable_here(root, reg, rows):
    """Exclude peer-host work and items already held by supervised jobs.

    Host names are deployment identities, never inferred from the OS hostname.
    Ordinary labels do not constrain execution; only known peer names do.
    """
    from . import config, ephemeral
    cfg, err = config.load_or_default(root)
    if err:
        raise RuntimeError(err)
    held = {job["item"] for job in ephemeral.live(root) if job.get("item")}
    peers = set(cfg.host_peers)
    out = []
    from .frozen import eligible
    for row in eligible(rows, root=root):
        if row.get("id") in held or peers.intersection(row.get("labels") or []):
            continue
        owner = str(row.get("assignee") or "").rsplit("/", 1)[-1]
        if owner:
            try:
                card = reg.get(owner)
            except LookupError:
                card = None  # Unscoped board rows may belong to a non-local owner.
            if cfg.host_name and card and card.host and card.host != cfg.host_name:
                continue
        out.append(row)
    return out


def gate_inputs(root, reg, panes, runtime, me: str | None = None, admits=None,
                *, queue_reader=None):
    """(free feedable workers, dispatchable ready beads, HELD-BY-GOVERNOR beads).

    The third value is the aegis-diasw fix and it is not decoration: with a tier
    engaged, `ready` legitimately goes empty and the stop is correctly allowed —
    but "the throttle is holding" and "the feeder is broken" then look IDENTICAL
    to the coordinator, which is the failure mode this repo keeps paying for.
    Held is what lets the caller say WHICH.

    Lifted verbatim out of main() so the unified stop decision (stop_policy, rank
    2) and this hook compute them ONE way. The logic below is the part of
    feed_check that was always right; what it should not keep owning is the
    verdict, because a second independently-blocking Stop hook is what made a
    documented hibernate policy inert (docs/stop-policy-spec.md).

    Raises rather than fail-opening: the CALLER owns that policy, and both callers
    do it. Swallowing here would hide a broken gate from both of them.
    """
    free = free_feedable_workers(reg, panes, runtime, root=root)
    if not free:
        return [], [], []
    # bd_cwd, not the ambient cwd, even though the hook usually fires in the
    # admin's workspace: "usually" is how the tend caller silently never
    # fired (see bd_cwd). None still falls back to ambient — fail-open.
    ready_beads, active = (queue_reader(owners=free) if queue_reader is not None
                           else queue_state(root, reg, owners=free))
    ready_beads = startable_here(root, reg, ready_beads)
    # HAULING WORKERS ARE NOT THE COORDINATOR'S TO FEED (aegis-wjgt
    # groundwork): an idle worker whose queue is already assigned self-feeds
    # — holding the coordinator's stop hostage over one is the exact inverse
    # of Rule Zero's purpose. The gate blocks only for (idle unhauled
    # workers) x (unassigned ready work).
    # IN_PROGRESS COUNTS AS A HAUL (aegis-ap4gm). `bd ready` cannot see an item
    # someone already started, so a worker holding one read as unhauled AND idle
    # and the coordinator was asked to feed work it already owned. Fails open to
    # the old, narrower answer if the extra bd call fails.
    # IN_PROGRESS COUNTS AS A HAUL (aegis-ap4gm). `bd ready` cannot see an item
    # someone already started, so a worker holding one read as unhauled AND idle
    # and the coordinator was asked to feed work it already owned. Fail open to
    # the old, narrower answer: this widens a queue, so a bd hiccup must degrade
    # to today's behaviour, never wedge the gate the whole crew loop hangs on.
    # An item that a job or a ticket holds is nobody's next work, so it must not
    # hide its owner. Asked once: per worker, every log line came once per worker.
    # A ledger that cannot be listed raises: any of these items may be a job's.
    jobs = occupancy_filter(root)
    jobs.require_jobs()
    hauling = hauls(ready_beads, active, available=jobs.occupying)
    free = [w for w in free if w not in hauling]
    if not free:
        return [], [], []
    # THE GOVERNOR IS ASKED LAST, over the beads that survived every other
    # filter — so `held` names exactly the work that WOULD have been dispatched
    # and is not, which is the number the coordinator needs to tell a holding
    # throttle from a broken feeder.
    ready = dispatchable(set(free), ready_beads)
    if admits is not None:
        ok, held = throttle(ready, ready_beads, admits)
        return free, ok, held
    checks = worker_governor_admissions(root, reg, free)
    by_id = {bead.get('id'): bead for bead in ready_beads}
    ok, held, targets = [], [], set()
    for bid, title in ready:
        item = _Item(by_id[bid])
        reasons, eligible = [], []
        for worker in free:
            if worker not in checks:
                raise RuntimeError(f'usage lane unavailable for {worker}')
            why = checks[worker](item)
            (reasons if why else eligible).append(why if why else worker)
        if eligible:
            ok.append((bid, title))
            targets.update(eligible)
        else:
            held.append((bid, title, '; '.join(reasons)))
    return sorted(targets) if ok else free, ok, held


def pool_inputs(root, reg, ready_beads):
    """(ready items, HELD-BY-GOVERNOR items) for a job pool.

    gate_inputs' filters without a worker in them: a pool slot starts work
    whether or not a crew agent is free, so none is looked for and no pane read."""
    ready_beads = startable_here(root, reg, ready_beads)
    return throttle(dispatchable(set(), ready_beads), ready_beads, governor_admits(root))


def _br_tracker(root, reg):
    """The deployment's BrTracker, or None if this deployment is not on br.

    ONE resolver, used by queue_state AND by the two legacy read helpers. It is
    factored out because those helpers are INJECTED as callables elsewhere
    (notify's CycleDriver/feed constructors take `feed_check._bd_ready` as a
    default argument), so a backend fix that lived only in queue_state repaired
    the Rule Zero alert path and left the haul feed still spawning `bd`
    (aegis-mxgzh). Two readers of the same store must not resolve it two ways.
    """
    from .deployment import deployment_default
    if deployment_default(root, "SHANTY_BACKEND") == "seeds":
        from .sd import br_like_tracker
        return br_like_tracker(lambda k: deployment_default(root, k), "seeds")
    if deployment_default(root, "SHANTY_BACKEND") not in ("beads", "br"):
        return None
    from .beads import EXTRA_REPOS_KEY, parse_extra_repos
    from .br import BrTracker
    # The SAME store set the plate readers use (cli._tracker, stop_event): without
    # extra_repos the haul feed saw only the primary, so work in a repo store was on
    # a plate but never self-fed.
    return BrTracker(repo=(deployment_default(root, "SHANTY_BR_REPO")
                           or deployment_default(root, "SHANTY_BEADS_REPO")
                           or bd_cwd(reg)),
                     extra_repos=parse_extra_repos(
                         deployment_default(root, EXTRA_REPOS_KEY)))


class TrackerAdapter:
    """One backend surface for every feed-related tracker leg.

    The public ``bd_*`` helpers remain as compatibility seams for injected test
    doubles and older callers, but none of them decides the backend anymore.
    """
    def __init__(self, root, reg, cwd=None):
        self.root, self.reg = root, reg
        self.tracker = _br_tracker(root, reg) if root is not None else None
        self.kind = "br" if self.tracker is not None else "bd"
        self.cwd = (cwd if cwd is not None else
                    (bd_cwd(reg) if self.tracker is None and reg is not None else None))

    def _legacy(self, *args):
        r = subprocess.run(list(args), capture_output=True, text=True,
                           timeout=20, cwd=self.cwd)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(args[:2])} failed: {r.stderr.strip()}")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def ready(self) -> Answer[list[dict]]:
        if self.tracker is not None:
            from .br import ready
            value = ready(self.tracker)
        else:
            value = self._legacy("bd", "ready", "--json", "--limit", "0")
        return Answer.complete_read(value, how=f"{self.kind} ready --limit 0")

    def recruitment_ready(self) -> Answer[list[dict]]:
        """Complete ready snapshot with the plate reader's directive evidence."""
        rows = self.ready().exact()
        annotate = getattr(self.tracker, "directive_rows", None)
        if callable(annotate):
            rows = annotate(rows)
        else:
            from .directive_rank import annotate
            rows = annotate(rows, None)
        return Answer.complete_read(rows, how="directive-annotated ready snapshot")

    def active(self) -> Answer[list[dict]]:
        if self.tracker is not None:
            from .br import in_progress
            value = in_progress(self.tracker)
        else:
            from .inbox import drop_parked
            value = drop_parked(self._legacy("bd", "list", "--status", "in_progress",
                                             "--json", "--limit", "0") or [])
        return Answer.complete_read(value, how=f"{self.kind} list in_progress --limit 0")

    def blocked(self) -> Answer[list[dict]]:
        if self.tracker is not None:
            from .br import blocked
            value = blocked(self.tracker)
        else:
            value = self._legacy("bd", "list", "--status", "blocked",
                                 "--json", "--limit", "0")
        return Answer.complete_read(value, how=f"{self.kind} list blocked --limit 0")

    def due_rows(self):
        reader = getattr(self.tracker, "due_rows", None)
        if callable(reader):
            return reader()
        result = (self.tracker._bd("list", "--overdue", "--json", "--limit", "0")
                  if self.tracker is not None else None)
        if result is None:
            value = self._legacy("bd", "list", "--overdue", "--json", "--limit", "0")
        else:
            if result.returncode:
                raise RuntimeError("overdue read failed")
            value = json.loads(result.stdout)
        if isinstance(value, dict):
            if value.get("has_more") is not False:
                raise ValueError("overdue read completeness UNKNOWN")
            value = value.get("issues")
        if not isinstance(value, list):
            raise ValueError("overdue read completeness UNKNOWN")
        return Answer.complete_read(value, how=f"{self.kind} list overdue --limit0")

    def backstop_rows(self) -> Answer[list[dict]]:
        """Optional expanded candidate seam; old deferred() adapters stay valid."""
        scoped = getattr(self.tracker, "backstop_rows", None)
        return scoped() if callable(scoped) else self.deferred()

    def deferred(self) -> Answer[list[dict]]:
        """Deferred AND open rows — the deferral sweep keys off `defer_until`,
        which lives under both statuses since the cutover (aegis-boj8a2)."""
        if self.tracker is not None:
            scoped = getattr(self.tracker, "deferred_rows", None)
            if callable(scoped):
                return scoped()
            from .br import deferred
            value = deferred(self.tracker)
        else:
            value = []
            for status in ("deferred", "open"):
                got = self._legacy("bd", "list", "--status", status,
                                   "--json", "--limit", "0")
                value.extend(got or [])
        return Answer.complete_read(
            value, how=f"{self.kind} list deferred+open --limit 0")

    def show(self, item: str) -> Answer[dict]:
        if self.tracker is not None:
            from .br import show
            value = show(self.tracker, item)
        else:
            value = self._legacy("bd", "show", item, "--json")
            value = value[0] if isinstance(value, list) else value
        return Answer.complete_read(value, how=f"{self.kind} show {item}")

    def ruling_comments(self, item):
        """Complete selected-item comment metadata, or a raising UNKNOWN.

        Do not infer ruling timestamps from show()/dateModified: only the
        comment reader carries author and creation time.
        """
        if self.tracker is not None:
            result = self.tracker._bd_for(item, "comments", item, "--json")
            if result.returncode or not result.stdout.strip():
                raise ValueError('ruling comment read failed or was empty')
            value = json.loads(result.stdout)
        else:
            value = self._legacy("bd", "comments", item, "--json")
        if isinstance(value, dict):
            rows = value.get('comments')
            if (value.get('has_more') or value.get('truncated')
                    or not isinstance(rows, list)
                    or ('total' in value and value['total'] != len(rows))):
                raise ValueError('ruling comment inventory is capped or incomplete')
            value = rows
        if (not isinstance(value, list) or len(value) >= 1000
                or any(not isinstance(row, dict) for row in value)):
            raise ValueError('ruling comment inventory is unreadable or capped')
        return value

    def gate_details(self, items):
        reader = getattr(self.tracker, "gate_details", None)
        return reader(items) if callable(reader) else {item:self.show(item).exact() for item in items}

    def gate_detail(self, item):
        reader = getattr(self.tracker, "gate_detail", None)
        return reader(item) if callable(reader) else self.show(item).exact()

    def closed_many(self, items) -> Answer[dict[str, bool | None]] | None:
        """Optional native candidate batch; legacy readers retain single reads."""
        projected = getattr(self.tracker, "closed_statuses", None)
        return projected(items) if callable(projected) else None

    def closed(self, item: str) -> Answer[bool]:
        """Condition-only status; full detail remains required before release."""
        projected = getattr(self.tracker, "closed_status", None)
        if callable(projected):
            answer = projected(item)
            if answer is not None:
                return answer
        detail = self.show(item).exact()
        if not isinstance(detail, dict) or detail.get("id") != item or not detail.get("status"):
            raise ValueError(f"incomplete show for {item}")
        return Answer.complete_read(detail["status"] == "closed", how=f"{self.kind} show status")

    def undefer(self, item: str) -> None:
        """Return mechanically resumed work to the ranked pool (aegis-6vto.10).

        A satisfied gate is not a dispatch decision. Retaining the old owner
        would put this item straight into that worker's self-feeding haul,
        bypassing the ready pool's priority and milestone ordering.
        """
        if self.tracker is not None:
            return self.tracker.update(item, status="open", defer_until="", assignee="")
        self._legacy("bd", "update", item, "--status", "open", "--defer", "",
                     "--assignee", "", "--json")

    def claim(self, item: str) -> None:
        if self.tracker is not None:
            from .br import claim
            return claim(self.tracker, item)
        try:
            row = self.show(item).exact()
        except Exception as exc:
            raise OperationClaimRefused("claim refused: exact item unreadable") from exc
        if not isinstance(row, dict) or row.get("id") != item or is_deploy_operation(row):
            raise OperationClaimRefused(f"claim {item} refused: operation or unreadable exact item")
        self._legacy("bd", "update", item, "--status", "in_progress", "--json")


def backend_adapter(root, reg, cwd=None) -> TrackerAdapter:
    return TrackerAdapter(root, reg, cwd=cwd)


def backend_kind(root, reg) -> str:
    """The selected tracker backend, for audit rows produced by its consumers."""
    return backend_adapter(root, reg).kind


def queue_state(root, reg, tracker=None, *, owners=None) -> tuple[list[dict], list[dict]]:
    """Ready and active work from the deployment's selected tracker backend."""
    if tracker is None:
        tracker = _br_tracker(root, reg)
    if tracker is not None:
        from .sd import SdTracker
        if isinstance(tracker, SdTracker):
            projected = (tracker.feed_rows(owners) if owners is not None
                         else tracker.priority_rows(include_messages=True))
            if projected is not None and owners is None:
                # A haul consumes its first item: preserve SDK priority,
                # creation time and ID order rather than query result order.
                projected = tuple(tracker._tend_order(rows) for rows in projected)
            if projected is not None:
                return projected
        from .br import BrTracker, in_progress as br_in_progress, ready as br_ready
        if isinstance(tracker, BrTracker):
            ready_beads = br_ready(tracker)
            try:
                return ready_beads, br_in_progress(tracker)
            except Exception as exc:
                print(f"Rule Zero: active-work read FAILED ({exc!r}) — "
                      "continuing with ready work only; haul filtering is degraded",
                      file=sys.stderr)
                return ready_beads, []
    ready_beads = _bd_ready(bd_cwd(reg))
    try:
        return ready_beads, bd_in_progress(bd_cwd(reg))
    except Exception as exc:      # noqa: BLE001 — active work only narrows free workers
        print(f"Rule Zero: active-work read FAILED ({exc!r}) — continuing with "
              "ready work only; haul filtering is degraded", file=sys.stderr)
        return ready_beads, []



def tend_active(root, reg, *, roles=None, owners=None):
    """Fresh roster-scoped fields; never cache the final pre-feed anchor check."""
    from .sd import SdTracker
    tracker = _br_tracker(root, reg)
    if isinstance(tracker, SdTracker):
        owners = owners if owners is not None else [card.name for card in reg.all().exact()
                  if roles is None or card.role in roles]
        projected = tracker.active_rows(owners)
        if projected is not None:
            return projected.exact()
    return bd_in_progress(bd_cwd(reg), root=root, reg=reg)


def tend_ready(root, reg, owners):
    """Only unassigned and observed-idle owners can affect the haul sweep."""
    from .sd import SdTracker
    tracker = _br_tracker(root, reg)
    if owners is not None and isinstance(tracker, SdTracker):
        projected = tracker.tend_rows(owners)
        if projected is not None:
            return projected[0]
    return _bd_ready(bd_cwd(reg), root=root, reg=reg)

def main(argv: list[str] | None = None) -> int:
    """The standalone Rule Zero hook.

    SUPERSEDED as a hook by stop_policy, which folds this into one verdict — but
    kept invokable so a settings file still naming it keeps working. A
    half-deployed fleet is then degraded-but-correct rather than broken.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        from .files import FilesRegistry
        from .runtime import ClaudeRuntime
        from .tmux import Tmux, declared_socket

        root = _root(argv)
        reg = FilesRegistry(root / "crew")
        panes = Tmux(socket=declared_socket(root))
        runtime = ClaudeRuntime(panes, lambda _c: None, root=root)

        free, ready, held = gate_inputs(root, reg, panes, runtime)
        if not free or not ready:
            # ALLOWED — but not SILENTLY, when the governor is why (aegis-diasw).
            # An idle fleet under an engaged tier is the CORRECT state, and it
            # is indistinguishable from a broken feeder unless something says so.
            # stderr, because this path allows the stop and a JSON payload on
            # stdout is the block protocol.
            if free and held:
                print(held_reason(free, held), file=sys.stderr)
            return 0                     # nothing to feed -> allow the stop

        # Both conditions hold, and we are certain: BLOCK, with an actionable
        # reason. This is the only path that prints anything.
        print(json.dumps({"decision": "block",
                          "reason": _reason(free, ready, pool=job_first.pool(root))}))
        return 0
    except Exception as exc:
        # FAIL OPEN. Any error — registry, tmux, bd, parse — allows the stop.
        # Never trap the coordinator on a broken check, and never make a dead
        # feed indistinguishable from a healthy empty queue.
        print(f"Rule Zero: feed-path read FAILED ({exc!r}) — ALLOWING this stop "
              "because the gate cannot prove work is dispatchable", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())


# --- the haul advance's shared voice (stop-hook trigger + tend trigger) ------
#
# Two triggers, ONE advance: the worker's own Stop hook fires it at a stop
# (instant), and tend fires it for a worker that is ALREADY idle — an idle
# worker never stops again on its own, so a queue loaded after it idled would
# sit forever (measured: the one idle worker at fleet queue-load needed a
# manual bootstrap; every mid-turn worker advanced fine). Same message, same
# claim, same handoff line — built here so the two can never drift.

def haul_feed_message(nid: str, title: str, rest: int, headroom: str = "",
                      repeats: int = 0, advisory: str = "", *, examples=None,
                      jobs: str = "") -> str:
    """The advance instruction: the specific next bead, claimed and named.

    The last line is the RELEASE affordance (aegis-tgvtg). The haul re-serves any
    open, assigned, ready bead of yours — that is how it advances — so a bead you
    have finished with, or that is not yours to work, keeps coming back until its
    assignee is cleared. Setting status alone does NOT release it: an assigned
    bead reads as your ready work regardless of status, which is the whole reason
    a deliberate 'I'm done here' was silently re-claimed. Naming the exit at the
    exact moment of the re-serve is the fix; clearing the assignee is the exit.

    `headroom` AND `repeats` ARE THE TWO SENTENCES THIS MESSAGE WAS MISSING
    (aegis-xxae9, items 3 and 4).

    "The coordinator was not pinged: this queue is yours" is TRUE and it was read
    as standing authority to keep going, four items deep into an unattended run.
    It cannot simply be deleted — a self-feeding queue does have to say that
    nobody is coming — so it now carries the remaining budget beside it.
    Authority with a number attached is a different sentence.

    And a REPEAT is now visibly a repeat. Being handed the same bead back reads
    as an instruction to continue; it is actually just the re-serve rule, which
    means nothing at all. Saying so where it happens is the whole fix.

    `jobs` is job_first.hint for the agent being fed: "" keeps "execute", and
    otherwise the item goes to an ephemeral job, with the by-hand task boundary
    named only as the fallback.
    """
    from .task_order import instruction
    from .tracker_examples import TrackerExamples
    examples = examples or TrackerExamples()
    t = (title or "")[:80]
    # A repeat must READ as a repeat — being handed the same bead back looks like
    # an instruction to persist, when it only means you have not released it. One
    # line; the rule itself is in `st ops help haul`.
    again = (f"(SAME item, served {'twice' if repeats > 1 else 'once'} already — "
             f"that is the re-serve rule, not a verdict. Release it below.) "
             if repeats else "")
    # No budget declared -> say nothing about headroom. A caveat with no number
    # behind it is noise to learn to skip.
    authority = f"Yours to work — {headroom}. " if headroom else "Yours to work. "
    do = "hand it to a job, close" if jobs else "execute, close"
    begin = _by_hand(jobs, instruction(nid))
    if not examples.argv:
        return ((f"{advisory}\n" if advisory else "")
                + f"HAUL: {nid} ({t}), {do} to advance ({rest} more). "
                + again + authority + examples.diagnostic + " "
                + begin + handoff_text.deep_context_hint())
    return (
        (f"{advisory}\n" if advisory else "")
        + f"HAUL: {nid} ({t}) — `{examples.show(nid)}`, {do} to advance "
        f"({rest} more). {again}{authority}{begin}"
        f"{handoff_text.deep_context_hint()}\n"
        f"CI/review wait: stay in_progress; record the exact wake on the item. "
        f"External non-CI gate: record a real dependency edge or blocked:external "
        f"with the named event. Capacity hold: record the existing hold and ask "
        f"the lead for ready work; do not invent a date defer or re-pool it.\n"
        f"Not this one? done -> `{examples.close(nid)}` · not yours -> "
        f"`{examples.unassign(nid)}`. "
        f"(A bare status change does NOT stop the re-serve, and clearing the "
        f"assignee only re-pools it.) Options: `st ops help haul`.")


def _by_hand(jobs: str, boundary: str) -> str:
    """The job advice, then the task boundary for the case that stays by hand.

    "Before task work, run ..." straight after a served item reads as the order to
    begin, so with a pool it is stated as what it is: the by-hand case."""
    return f"{jobs} If you do it by hand: {boundary}" if jobs else boundary


def haul_resume_message(nid: str, title: str, *, examples=None, jobs: str = "") -> str:
    """Keep a Codex worker's active anchor moving across turn boundaries.

    Codex allows the stop after every completed model turn.  Without a new block
    reason there is no later event that asks it to continue, while an active
    anchor also keeps tend's Rule Zero feed from treating the worker as idle.
    Claude's autonomous turn loop does not need this prompt, so the caller gates
    it by the resolved harness.
    """
    from .task_order import instruction
    from .tracker_examples import TrackerExamples
    examples = examples or TrackerExamples()
    t = (title or "")[:80]
    begin = _by_hand(jobs, instruction(nid))
    if not examples.argv:
        go = "Move it on now." if jobs else "Continue it now."
        return (f"HAUL RESUME: {nid} ({t}) is still your active anchor. "
                f"{go} {examples.diagnostic} {begin}")
    go = (f"Move it on now (`{examples.show(nid)}`): give the remaining work to a job, "
          f"verify the result, and close it" if jobs else
          f"Continue it now (`{examples.show(nid)}`), execute the remaining work, "
          f"verify it, and close it")
    return (
        f"HAUL RESUME: {nid} ({t}) is still your active anchor. {go} "
        f"when done so the haul can advance. CI/review wait: stay in_progress; "
        f"record the exact wake on the item. External non-CI gate: record a real "
        f"dependency edge or blocked:external with the named event. Capacity hold: "
        f"record the existing hold and ask the lead for ready work; do not invent "
        f"a date defer or re-pool it. If it is not yours, clear the assignee. "
        + ("If a job is still working on it, say so on the item and stop. " if jobs else
           "Do not stop merely because the previous model turn ended. ") + begin)


def haul_handoff_message(context_k: float, line_k: float) -> str:
    """Past the handoff line: shed context first; the haul resumes itself.

    THIS IS THE STRING THAT TAUGHT THE WRONG PRIMITIVE (aegis-x6yoq). It used to
    end "(2) run /clear", and it is the only context-high remedy a BUSY agent can
    ever see: the CycleDriver fires at 400k on IDLE agents, while this one fires
    at 600k mid-haul. So a hauling agent got `/clear` — which drops bypass and
    returns it undispatchable — and never saw the correct instruction that
    notify._cycle_message had been giving idle agents all along.

    Wording now comes from handoff_text so the two paths cannot drift again.
    """
    return handoff_text.haul_handoff(context_k, line_k)


def bd_in_progress(cwd: str | None, root=None, reg=None) -> list[dict]:
    """`bd list --status in_progress --json` — the active-anchor set. Raises;
    callers fail open."""
    # See _bd_ready: same reason, same fix (aegis-mxgzh).
    if root is not None:
        return backend_adapter(root, reg, cwd=cwd).active().exact()
    r = subprocess.run(["bd", "list", "--status", "in_progress", "--json",
                        "--limit", "0"],
                       capture_output=True, text=True, timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"configured tracker list failed: {r.stderr.strip()}")
    from .inbox import drop_parked      # parked is not active (aegis-1d3fze)
    return drop_parked(json.loads(r.stdout))


def bd_blocked(cwd: str | None, root=None, reg=None) -> list[dict]:
    """`bd list --status blocked --json` — the population NOTHING else can see.

    A separate query on purpose: `bd ready` excludes blocked BY DEFINITION, so
    `_bd_ready()` cannot reach these. Measured on the live store: 126 ready, 0 of
    them blocked; 16 blocked overall, all 16 assigned to agents. Re-surfacing
    them therefore needs its own read, not a filter over an existing one.

    Raises; callers fail open.
    """
    # aegis-mxgzh remainder: route through the ONE resolver on a br deployment.
    if root is not None:
        return backend_adapter(root, reg, cwd=cwd).blocked().exact()
    r = subprocess.run(["bd", "list", "--status", "blocked", "--json",
                        "--limit", "0"],
                       capture_output=True, text=True, timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"configured tracker list failed: {r.stderr.strip()}")
    return json.loads(r.stdout)


def bd_show(cwd: str | None, bead_id: str, root=None, reg=None) -> dict:
    """One full bead, including dependency rows. Raises; callers fail open.

    `bd list` carries only dependency_count, which cannot distinguish an open
    blocker from a closed one. The detail read is therefore not optional for a
    status-correction check: count alone was the original false classifier.
    """
    # aegis-mxgzh remainder: route through the ONE resolver on a br deployment.
    if root is not None:
        return backend_adapter(root, reg, cwd=cwd).show(bead_id).exact()
    r = subprocess.run(["bd", "show", bead_id, "--json"],
                       capture_output=True, text=True, timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"configured tracker show {bead_id} failed: {r.stderr.strip()}")
    value = json.loads(r.stdout)
    return value[0] if isinstance(value, list) else value


def bd_claim(cwd: str | None, bead_id: str, root=None, reg=None) -> None:
    """Claim a bead in_progress — the dispatcher's write, shared by both
    advance triggers so the tracker shows the truth and the worker's next stop
    sees an active anchor. Raises; callers treat a failed claim as best-effort
    (the instruction tells the worker to read the bead either way)."""
    # THE WRITE, and post-cutover it matters more than the reads beside it: a
    # claim through retired `bd` resolves UP into the town store (aegis-qx43o)
    # instead of failing usefully, so the tracker would disagree with the board
    # about who holds what — silently.
    if root is not None:
        return backend_adapter(root, reg, cwd=cwd).claim(bead_id)
    observed = subprocess.run(["bd", "show", bead_id, "--json"],
                              capture_output=True, text=True, timeout=20, cwd=cwd)
    if observed.returncode:
        raise OperationClaimRefused("claim refused: exact item read failed")
    try:
        rows = json.loads(observed.stdout)
    except ValueError as exc:
        raise OperationClaimRefused("claim refused: exact item malformed") from exc
    row = rows[0] if isinstance(rows, list) and len(rows) == 1 else rows
    if not isinstance(row, dict) or row.get("id") != bead_id or is_deploy_operation(row):
        raise OperationClaimRefused(f"claim {bead_id} refused: operation or unreadable exact item")
    r = subprocess.run(["bd", "update", bead_id, "--status", "in_progress",
                        "--json"],
                       capture_output=True, text=True, timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"configured tracker update failed: {r.stderr.strip()}")
