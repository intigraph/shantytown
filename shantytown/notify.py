"""notify — PUSH a blocked worker to the coordinator, without waiting for the
coordinator to stop.

The gap this closes (aegis-w0kk). The tier can already CLASSIFY a blocked worker —
triage.work_state returns `waiting` when a picker is up and blocking (aegis-qxc2),
and the drain spells it out. But DELIVERY of that verdict runs in the
ADMINISTRATOR's Stop hook, so the coordinator only learns a worker is blocked on
the coordinator's OWN next turn boundary. For a heads-down admin that is many
minutes; for one in a long task, effectively never. Measured: kelly sat `waiting`
unseen, and weaver parked for HOURS with no notification, because a parked agent
never emits a stop for the drain to ride on.

Detection without delivery is the whole failure — so this is the delivery half. It
does NOT wait to be pulled: it SCRAPES worker panes and, for a newly-blocked one,
PUSHES a line into the coordinator's pane. That push reaches the coordinator's
model as its next input, so a heads-down admin is interrupted with the fact rather
than discovering it on a sweep it has to remember to run.

WHY A SWEEP AND NOT WAKE-ON-STOP. The headline case — a worker frozen on a picker —
emits NO stop event: the turn never ends, so there is nothing to hang a
wake-on-persist off. Only something OUTSIDE the frozen worker can notice it, and
that is a periodic scrape. wake-on-stop would cover the lesser "stopped holding
work" case and miss the exact one the bead is named for.

TWO INVARIANTS, both learned expensively in this repo:

  DEDUP OR IT IS A SPAM CHANNEL. A sweep that re-sends "X is blocked" every
  interval trains the coordinator to ignore it — vigilance-fatigue is the same
  class of failure as the invisibility it replaces. So a worker is notified ONCE
  per block episode; the record is cleared when it un-blocks, so a LATER block
  notifies again. The state is durable (a file), so the dedup survives the sweep
  process restarting — otherwise every restart re-spams.

  PUSH ONLY WHAT WAS MEASURED. `waiting` is a live pane verdict; a worker read as
  blocked was blocked at scrape time, and the message says so plainly with the
  route to look (`st agent log <worker>`). It never asserts a state it did not see.
"""
from __future__ import annotations
import json
import os
import re
import time
from pathlib import Path
from typing import NamedTuple

from . import governor_balance as balance_mod
from . import harness as harness_mod
from . import job_first
from . import triage as triage_mod
from .ask_visibility import is_ask
from .attribution import ST_TEND, attribute
from .tmux import PaneNotAgent
from .protocols import Agent
from .runtime import asks_a_question, auth_expired, limit_reached
from .tier import route_stop


# The states a worker can be in that the COORDINATOR must act on and the worker
# cannot resolve alone. `waiting` is the bead's headline: a blocking picker, which
# never times out and never emits a stop. Kept as a set so the escalation of what
# counts as "needs the coordinator" is one edit, in one place.
ACTIONABLE = frozenset({triage_mod.WAITING})


def blocked_workers(agents, panes, runtime):
    """Every up worker whose live pane reads as an ACTIONABLE block, by name.

    A scrape, not a stored verdict — the same reading `st crew` shows, taken now.
    Only workers: a lead or administrator blocking is a different problem (there
    is nobody above them to wake), and this function's whole job is "who does the
    coordinator need to hear about".
    """
    out = []
    for ag in sorted(agents, key=lambda a: a.name):
        if ag.role != "worker" or not ag.pane or not panes.exists(ag.pane):
            continue
        screen = panes.capture(ag.pane, attrs=True)
        plain = triage_mod.strip_attrs(screen)
        state = triage_mod.work_state(
            screen, runtime.shows_ready_ui(plain),
            awaiting=asks_a_question(runtime, plain),
            auth_dead=auth_expired(runtime, plain))
        if state in ACTIONABLE:
            out.append((ag.name, state))
    return out


def wake_recipient(reg, panes, worker: str, message: str, *, catalog=None) -> str | None:
    """Deliver `message` into the pane of whoever `worker`'s stops route to.

    route_stop ALREADY resolves that recipient (the lead, or the administrator
    when there is no lead / the lead is down) — the same destination the worker's
    own stop events go to. Reusing it means the notification and the stop stream
    agree about who is watching this worker, so a re-parented worker's alerts
    follow it without a second rule to keep in sync.

    Returns the recipient's name on a delivered push, or None when there was
    nowhere reachable to send it — never a silent success. A push into a pane that
    does not exist is not a notification.
    """
    try:
        routing = route_stop(reg, worker, catalog=catalog)
    except LookupError:
        return None
    try:
        recipient = reg.get(routing.to)
    except LookupError:
        return None
    if not recipient.pane or not panes.exists(recipient.pane):
        return None
    # ATTRIBUTED (aegis-5vxmz). This lands in a coordinator's pane in the
    # imperative — "⚠ <worker> is BLOCKED and needs you" — at the same prompt
    # the operator types at. Unsigned, it reads as the operator telling them to go look.
    try:
        panes.send(recipient.pane, attribute(message, ST_TEND))
    except PaneNotAgent:
        # Its runtime has exited: the pane is a shell and typing here would
        # EXECUTE this notification (aegis-ikj4t). Not notified — which is
        # exactly what None already means to every caller.
        return None
    return recipient.name


def _message(worker: str, state: str) -> str:
    return (f"⚠ {worker} is BLOCKED ({state}) and needs you — it will NOT time out "
            f"or self-resolve. Look: `st agent log {worker}`. Answer the prompt, or tell "
            f"it to put the decision on its item with a recommendation and carry "
            f"on. (auto-notice from st fleet tend; you were not asked to sweep.)")


def saturated_agents(agents, panes, runtime):
    """Up agents whose live pane reads SATURATED — idle AND past the cycle
    threshold (aegis-bik9).

    Only SATURATED, which work_state derives in the IDLE branch, so it is already
    "idle and over the threshold": a busy agent past the threshold reads `busy`
    (its "/clear to save Nk" footer is replaced by the spinner mid-turn, so the
    number is unreadable), and we never interrupt a working agent. The cycle
    prompt lands exactly on the agent that is idle-and-refused — the one that most
    needs it and can act on it now. Every role, not just workers: a saturated
    coordinator must cycle too.
    """
    out = []
    for ag in sorted(agents, key=lambda a: a.name):
        if not ag.pane or not panes.exists(ag.pane):
            continue
        screen = panes.capture(ag.pane, attrs=True)
        plain = triage_mod.strip_attrs(screen)
        # auth_dead (aegis-arma): a saturated pane whose login expired must NOT
        # be prompted to cycle — measured: tend's cycle driver prompted one over
        # and over, and every prompt died against the very banner it could not
        # see, filling the dead pane's scrollback with instructions. AUTH_DEAD
        # outranks SATURATED in work_state, so it falls out here.
        state = triage_mod.work_state(
            screen, runtime.shows_ready_ui(plain),
            awaiting=asks_a_question(runtime, plain),
            auth_dead=auth_expired(runtime, plain))
        if state == triage_mod.SATURATED:
            out.append(ag.name)
    return out


class PaneRead(NamedTuple):
    """One pane's live reading: what state it is in, and what its context depth
    MEASURED as — `depth_k = None` meaning the depth could not be read, which is
    a different thing from a low depth and must never collapse into one."""
    state: str
    depth_k: float | None
    # Background shells the agent still owns (aegis-zl7jwm review). None = no
    # indicator on screen, which on an idle ready UI is the no-shells case: the
    # runtime prints a count only when there is one.
    shells: int | None = None


def agent_states(agents, panes, runtime) -> dict:
    """name -> PaneRead, for every agent with a readable pane.

    `saturated_agents` computes exactly this and then throws the state away,
    keeping only the SATURATED names. That discard is what broke the cycle
    ledger's dedup (internal-ref): "not in the saturated set" was read as
    "recovered", and it is not — a BUSY agent past the threshold also leaves
    that set, and while it is busy its context depth is UNREADABLE (the
    "/clear to save Nk" footer is replaced by the spinner, as saturated_agents'
    own docstring says).

    So the state is returned rather than discarded, and the caller decides what
    counts as recovery. An agent with no pane, or an unreadable one, is simply
    absent from the map — cannot-tell is not a state, and inventing one here is
    what the caller must not be allowed to do.

    THE DEPTH RIDES ALONGSIDE THE STATE, and that is the whole point of PaneRead
    (aegis-rfz1b). `IDLE` is NOT evidence that an agent is under the cycle
    threshold: work_state returns IDLE both when the depth was READ and found
    low, and when the depth could not be read at all — `context_tokens_k` returns
    None whenever the "/clear to save Nk" footer is replaced by the spinner. A
    caller that re-armed on IDLE was therefore treating cannot-tell as recovered,
    which is the exact error the paragraph above describes, one field over. So
    `depth_k` is None for "not measured" and a number for "measured", and a
    caller deciding recovery must look at THAT, never at the state alone.
    """
    out = {}
    for ag in agents:
        if not ag.pane or not panes.exists(ag.pane):
            continue
        screen = panes.capture(ag.pane, attrs=True)
        plain = triage_mod.strip_attrs(screen)
        out[ag.name] = PaneRead(
            state=triage_mod.work_state(
                screen, runtime.shows_ready_ui(plain),
                awaiting=asks_a_question(runtime, plain),
                auth_dead=auth_expired(runtime, plain),
                # A usage-limited pane is not SATURATED: cycling it starts a
                # session that cannot run (aegis-zl7jwm review).
                limited=limit_reached(runtime, plain)),
            depth_k=triage_mod.context_tokens_k(screen),
            shells=triage_mod.running_shells(plain))
    return out


def _cycle_message(*, restart=False) -> str:
    # An INSTRUCTION the agent executes, NOT a bare `/clear` keystroke. The agent
    # checkpoints FIRST — a raw /clear drops unsaved work (h562's rule). Pushed as
    # a user turn to the agent's own Claude.
    #
    # IT NO LONGER PRESCRIBES `/clear`, AND THAT IS THE POINT (aegis-3laza).
    #
    # This message used to end "run /clear to reset context", and that instruction
    # is measurably harmful: `/clear` DROPS THE SESSION OUT OF BYPASS INTO MANUAL.
    # Measured on malcolm — clearing a saturated agent fixed the context and
    # created a second blocker, after which `st crew` correctly reported it
    # not-reliably-dispatchable. So the automatic remedy needed its own remedy, and
    # this driver was handing it out on a timer, fleet-wide, twelve times in one
    # session.
    #
    # `st agent cycle --self` records a request that `st fleet tend` honours by STOP + RELAUNCH
    # instead, which restores what /clear destroys: bypass, the MCP kit, skills,
    # journaling, and a verification that the stop hooks are live on the new
    # process. The agent keeps working until tend picks the request up — nothing is
    # lost if it never fires.
    #
    # SHORTENED and moved to handoff_text (aegis-x6yoq). This was ~110 words and
    # fires on a timer; the operator's ask was to cut the recurring pane essays. The
    # rationale above is preserved HERE, in the code, and for agents it now lives
    # in `st ops help handoff` — written once and read on demand, rather than
    # re-pushed into every pane every few minutes. A message that long is skimmed,
    # which is how the one safety-critical sentence in it gets skipped.
    from . import handoff_text
    from .triage import CYCLE_THRESHOLD_K
    text = handoff_text.cycle_now(None, None).replace(
        "past the cycle line", f"past the {int(CYCLE_THRESHOLD_K)}k cycle line")
    if restart:
        return ("Checkpoint, then request `st agent cycle --self --no-in-place "
                "--checkpoint-file <notes> --checkpoint-bead <id> "
                "--quipu-node <existing-node>`. " + handoff_text.NO_CLEAR + " "
                + handoff_text.background_tasks() + " " + handoff_text.HELP_POINTER)
    return text


def _pre_handoff_message(depth_k) -> str:
    """The nudge one step before the cycle prompt. handoff_text owns the wording
    — the whole point of that module is that this fleet once shipped six
    different answers to "your context is high"."""
    from . import handoff_text
    from .triage import CYCLE_THRESHOLD_K
    return handoff_text.write_your_handoff_now(depth_k, CYCLE_THRESHOLD_K)


def deferral_reason(exc: PaneNotAgent) -> str:
    """A bounded label for why a pane refused a send, for ledgers and metrics."""
    from .tmux import PaneInMode, PaneSubmissionUnverified, PaneTaskList
    if isinstance(exc, PaneSubmissionUnverified):
        # A busy Codex pane retains the body for idle recovery; every other
        # unverified submission may have typed keys. Operators act differently.
        if 'busy Codex' in str(exc):
            return 'busy-codex'
        if str(exc).endswith(('nothing typed', 'nothing added')):
            return 'not-typed'
        return 'submission-unverified'
    if isinstance(exc, PaneInMode):
        return 'pane-in-mode'
    if isinstance(exc, PaneTaskList):
        return 'task-list'
    return 'pane-not-agent'


def push_to_own_pane(reg, panes, agent: str, message: str, *,
                     deferred: list | None = None) -> str | None:
    """Deliver `message` into the AGENT'S OWN pane (aegis-bik9) — the cycle remedy
    goes to the saturated agent itself, not to a coordinator. Returns the agent
    name on a delivered push, None when its pane is unreachable (a failed push
    stays pending, never a silent success). A caller that passes `deferred`
    receives the reason for a None, so a retried delivery is not a silent one."""
    note = deferred.append if deferred is not None else (lambda reason: None)
    try:
        card = reg.get(agent)
    except LookupError:
        note('no-card')
        return None
    if not card.pane or not panes.exists(card.pane):
        note('pane-gone')
        return None
    # ATTRIBUTED (aegis-5vxmz) — and this is the one that most needed it. The
    # cycle prompt orders an agent to CHECKPOINT AND /clear, and the haul
    # messages that also ride this helper hand out work. Both are exactly the
    # kind of instruction an agent would obey without question BECAUSE it looked
    # like it came from the operator.
    try:
        panes.send(card.pane, attribute(message, ST_TEND))
    except PaneNotAgent as exc:
        note(deferral_reason(exc))
        return None
    return agent


class CycleDriver:
    """DRIVE the cycle, not just flag it (aegis-bik9). h562 detects + refuses a
    saturated agent, but the remedy — checkpoint-to-bead then /clear — had no
    delivery path, so a coordinator raw-tmux'd it by hand to three agents. This
    pushes the checkpoint-then-clear INSTRUCTION to a saturated idle agent's own
    pane automatically, so the agent cycles itself. It never sends a bare /clear.

    Same dedup discipline as the blocked-worker push: ONCE per saturation episode
    (a durable ledger, so a heartbeat does not re-prompt every interval and a
    sweeper restart does not re-spam), re-armed when the agent drops back below the
    threshold — so a later saturation prompts again. Fail-open: an unreachable pane
    is retried next sweep, never swallowed.
    """

    def __init__(self, root, reg, panes, *, push=push_to_own_pane, wiring=None,
                 refresh=None, log=None, advise=None):
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self.path = Path(root) / "notify" / "cycling.json"
        self._reg = reg
        self._panes = panes
        self._push = push
        # agent -> LiveWiring | None. Injected so a test models wired/dark
        # without composing launch lines; the default reads the LIVE process.
        self._wiring_fn = wiring or self._wiring
        # workspace-path -> error | None. Keep-current at the cycle (aegis-4zld):
        # the agent is about to /clear, and the fresh context must read a CURRENT
        # tree — a cycle onto a stale one re-derives against code that already
        # changed. None = no pulling (tests, dry contexts).
        self._refresh = refresh
        self._log = log or (lambda msg: None)
        # (agent, depth_k) -> cycle_advice.Advice | None (aegis cycle-advice). Only
        # escalates at a safe boundary. Known CLI updates can also advise shallow
        # idle sessions; they require process replacement rather than a clear.
        self._advise = advise

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, ledger: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, ledger)

    def sweep(self, agents, runtime) -> list[str]:
        """One pass. PROMPT each newly-saturated agent to cycle, re-arm any that
        recovered, and return the names actually prompted (empty when none are
        newly saturated — the quiet, common case)."""
        agents = list(agents)
        cards = {card.name: card for card in agents}
        states = agent_states(agents, self._panes, runtime)
        saturated = {n for n, r in states.items()
                     if r.state == triage_mod.SATURATED}
        # THE PRE-HANDOFF SET (aegis-902vnu): idle, MEASURED between the
        # pre-handoff line and the cycle line. Disjoint from `saturated` by
        # construction — an agent past the cycle line gets the cycle prompt, not
        # a warning about one. Depth must be a NUMBER: None is unreadable, and
        # this file has now been burned twice by promoting cannot-tell to a
        # verdict (see the two re-arm notes below).
        nearing = {n for n, r in states.items()
                   if n not in saturated and r.depth_k is not None
                   and triage_mod.PRE_CYCLE_THRESHOLD_K <= r.depth_k
                   < triage_mod.CYCLE_THRESHOLD_K}
        ledger = self._load()
        prompted = []

        # RE-ARM ONLY ON A POSITIVE READING OF RECOVERY (internal-ref).
        #
        # This used to be "not in the saturated set -> forget it", and that is
        # DEFEATED BY THE AGENT WORKING. SATURATED is derived in the IDLE
        # branch; a busy agent past the threshold reads `busy`, and while it is
        # busy its context depth is unreadable. So the moment a prompted agent
        # started doing anything — including the cycling it was just told to do
        # — it left the set, its entry was deleted, and its next idle moment
        # prompted it again.
        #
        # MEASURED on the live fleet: 12 cycle prompts sent, with arnold at
        # 07:56 and 09:14, malcolm at 07:26 and 08:44, dearing at 07:50 and
        # 09:08 — a ~78-minute re-prompt cadence on a mechanism whose own
        # message says "once per saturation episode".
        #
        # The shape is cannot-tell read as a pass: unreadable depth was treated
        # as recovered. So recovery must now be OBSERVED — the agent is idle and
        # no longer over the threshold. Busy, queued, waiting, auth-dead and
        # pane-unreadable all KEEP the entry, because none of them is evidence
        # the context was cleared.
        # RE-ARM ONLY ON A MEASURED DEPTH BELOW THE THRESHOLD (aegis-rfz1b).
        #
        # This used to re-arm on `state == IDLE`, and IDLE is not evidence of
        # recovery: work_state returns it BOTH when the depth was read and found
        # low AND when the depth could not be read at all, because
        # context_tokens_k returns None while the "/clear to save Nk" footer is
        # replaced by the spinner. So a pane caught mid-transition read IDLE, the
        # entry was deleted, the very next sweep saw SATURATED again, and the
        # agent was re-prompted — once per turn boundary, forever. Measured: the
        # coordinator received the cycle instruction four times in one session
        # having checkpointed after the first.
        #
        # That is the SAME defect the paragraph above describes and claims to have
        # fixed. It stopped trusting "absent from the saturated set" precisely
        # because absence could mean unreadable, then trusted IDLE — which is the
        # bucket unreadable falls into. Cannot-tell was promoted to a verdict
        # twice, in two different fields.
        #
        # `depth_k is None` therefore means CANNOT TELL and must leave the ledger
        # exactly as it is. Only a number we actually read, and read below the
        # threshold, retires an episode.
        #
        # RE-ARM AT THE LINE THAT PROMPTED, NOT AT ONE FIXED LINE (aegis-902vnu).
        # There are now two prompts at two depths, and a single re-arm threshold
        # would recreate the exact bug the paragraphs above are about: a
        # `prehandoff` entry is BY CONSTRUCTION below the cycle line, so
        # retiring every entry under CYCLE_THRESHOLD_K would delete it on the
        # very next sweep and re-nudge that agent every 30s forever.
        for agent in list(ledger):
            read = states.get(agent)
            if read is None or read.depth_k is None:
                continue                       # no pane, or depth unreadable
            line = (triage_mod.PRE_CYCLE_THRESHOLD_K
                    if ledger.get(agent) in ("prehandoff", "advised")
                    else triage_mod.CYCLE_THRESHOLD_K)
            if read.depth_k < line:
                del ledger[agent]

        # A known CLI update prefers a process replacement even at shallow
        # depth. Only positively idle, shell-free, st-wired panes are prompted;
        # no cycle is performed here. Version/session keys have their own ledger
        # so a low depth cannot re-arm this reminder every sweep.
        from .runtime_update import pending_cycles
        pending = pending_cycles(self._root)
        if pending is None:
            self._log("cycle: pending requests UNKNOWN; no competing prompts this pass")
            pending = dict.fromkeys(states)
        update_candidates, advice_by_agent = set(), {}
        from .runtime_roll import ledger as runtime_ledger
        owned_updates = runtime_ledger(self._root)
        for agent, read in sorted(states.items()):
            if read.state not in (triage_mod.IDLE, triage_mod.SATURATED) or read.shells != 0:
                continue
            advice = self._advice(agent, read.depth_k)
            advice_by_agent[agent] = advice
            if (advice is None or advice.decision != "cycle"
                    or not getattr(advice, "restart_required", False)):
                continue
            update_candidates.add(agent)
            if owned_updates.get(agent, {}).get("phase") not in (None, "unknown", "current"):
                continue  # tend owns this update; do not ask for a competing command
            if agent in pending:
                continue
            key = getattr(advice, "runtime_version_key", "")
            mark = "runtime-update:" + agent
            if not key or ledger.get(mark) == key:
                continue
            wiring = self._wiring_fn(agent)
            if wiring is None or not wiring.directions:
                continue
            # Version lookup may take time. Re-observe immediately before
            # sending; the initial idle snapshot is not authority to type now.
            fresh = agent_states([cards[agent]], self._panes, runtime).get(agent)
            if (fresh is None or fresh.state not in (triage_mod.IDLE, triage_mod.SATURATED)
                    or fresh.shells != 0):
                continue
            message = "RUNTIME UPDATE: " + advice.why + ". " + _cycle_message(restart=True)
            if self._push(self._reg, self._panes, agent, message) is None:
                continue
            ledger[mark] = key
            prompted.append(agent)
            self._log(f"cycle: prompted {agent} for process replacement — {advice.why}")

        # THE PRE-HANDOFF NUDGE, before the saturated loop so an agent that
        # crosses both lines between two sweeps still gets the ask to write
        # first. Ledgered under its own key: reaching the cycle line later must
        # still deliver the cycle prompt, so this state cannot be allowed to
        # look like "already handled".
        for agent in sorted(nearing):
            if agent in update_candidates or agent in pending:
                continue
            if ledger.get(agent) in ("saturated", "advised"):
                continue
            wiring = self._wiring_fn(agent)
            if wiring is None or not wiring.directions:
                continue                       # dark — not st's to drive
            # CYCLE EARLY ON ADVICE: a signal posted through `st agent advise`
            # says the next task is not worth this context. Checked even after
            # the pre-handoff nudge, because the signal may land after it.
            advice = (advice_by_agent[agent] if agent in advice_by_agent else
                      self._advice(agent, states[agent].depth_k))
            if advice is not None and advice.decision == "cycle":
                if self._push(self._reg, self._panes, agent, _cycle_message()) is None:
                    continue                   # unreachable pane: retry next sweep
                ledger[agent] = "advised"
                prompted.append(agent)
                self._log(f"cycle: prompted {agent} to cycle early at "
                          f"{int(states[agent].depth_k)}k on advice — {advice.why}")
                continue
            if ledger.get(agent) == "prehandoff":
                continue
            if self._push(self._reg, self._panes, agent,
                          _pre_handoff_message(states[agent].depth_k)) is None:
                continue                       # unreachable pane: retry next sweep
            ledger[agent] = "prehandoff"
            self._log(f"cycle: nudged {agent} to write its handoff at "
                      f"{int(states[agent].depth_k)}k (pre-handoff line)")

        for agent in sorted(saturated):
            if agent in update_candidates or agent in pending:
                continue
            if ledger.get(agent) == "saturated":
                continue                       # already prompted this episode
            # DARK AGENTS ARE NOT ST'S TO DRIVE (aegis-arma follow-up, measured:
            # the live loop typed cycle prompts into foreign gastown-launched
            # panes — sessions st did not launch, whose processes carry no
            # stop_event wiring — over and over; one of them was also auth-dead,
            # so the prompts piled onto a login banner). Same definition of dark
            # as feed_check's free list: no readable shantytown wiring on the
            # LIVE process. Unreadable counts as dark — the safe direction is
            # not typing into a pane whose process you cannot read. Ledgered as
            # "dark" so the skip is SAID once per episode, not every 30s — but
            # re-CHECKED every sweep, so an agent relaunched into wiring while
            # still saturated is prompted, not stuck behind an old verdict.
            wiring = self._wiring_fn(agent)
            if wiring is None or not wiring.directions:
                if ledger.get(agent) != "dark":
                    self._log(f"cycle: {agent} is saturated but DARK (no stop "
                              f"wiring on its live process — a foreign "
                              f"launcher's agent) — not st's to drive, skipping")
                ledger[agent] = "dark"
                continue
            # KEEP CURRENT AT THE CYCLE (aegis-4zld): the agent is idle-saturated
            # — a safe moment — and about to /clear. Pull ff-only BEFORE the
            # prompt lands so the post-clear context starts on a current tree.
            # A refused pull never blocks the cycle (the /clear matters more),
            # but it is LOUD: cycling onto known-stale code is worth a line.
            if self._refresh is not None:
                try:
                    card = self._reg.get(agent)
                    if card.workspace:
                        if err := self._refresh(card.workspace):
                            self._log(f"cycle: {agent}'s workspace was NOT "
                                      f"brought current (ff-only refused: "
                                      f"{err.splitlines()[0]}) — cycling on the "
                                      f"existing tree")
                except Exception as e:  # noqa: BLE001 — pull is best-effort
                    self._log(f"cycle: keep-current for {agent} errored ({e!r}) "
                              f"— cycling on the existing tree")
            target = self._push(self._reg, self._panes, agent, _cycle_message())
            if target is None:
                self._log(f"cycle: {agent} is saturated but its pane was "
                          f"unreachable — NOT prompted, will retry")
                continue
            ledger[agent] = "saturated"
            prompted.append(agent)
            self._log(f"cycle: prompted {agent} to checkpoint + st agent cycle --self")

        self._save(ledger)
        return prompted

    def _advice(self, agent: str, depth_k):
        """Advice, or None. An advisor fault must never stop the sweep: the
        pre-handoff nudge below is the behaviour without one."""
        if self._advise is None:
            return None
        try:
            return self._advise(agent, depth_k)
        except Exception as e:  # noqa: BLE001
            self._log(f"cycle: advice for {agent} failed ({e!r}); depth lines decide")
            return None

    def _wiring(self, agent: str):
        """The live wiring of `agent`'s pane process, or None (= unreadable,
        which the caller treats as dark — never as fine)."""
        from .runtime import live_wiring
        try:
            card = self._reg.get(agent)
        except LookupError:
            return None
        if not card.pane:
            return None
        reader = getattr(self._panes, "cmdline", None)
        if reader is None:
            return None
        return live_wiring(card.pane, reader)


class CycleBlockedNotifier:
    """TELL THE AGENT its requested cycle was REFUSED (aegis-7xptd5).

    `st agent cycle --self` records a request and tells the agent "you stay up until
    tend does it; nothing is lost if it never fires." That sentence is true and it
    is also why a refusal is silent: the agent has been told not to expect
    anything, so it keeps working on a context it already judged full, and the
    refusal goes only to tend's stderr. Measured 2026-09-01: six agents in that
    state at once, for over an hour, none of them told.

    ONE line per refusal REASON per thirty minutes, not per pass. tend runs every five minutes and a
    dirty tree stays dirty, so an un-deduped push would be twelve interruptions an
    hour telling an agent the same thing — which is how a channel stops being
    read. The ledger key is the refusal signature (reason + the blocking paths),
    so a CHANGED blockage speaks again: fixing one tree and stalling on the next
    is new information, and an agent that fixed the named path deserves to hear
    that it was not enough.

    Fail-open: an unreachable pane is not ledgered, so it is retried next sweep
    rather than being recorded as told.
    """

    def __init__(self, root, reg, panes, *, push=push_to_own_pane):
        self.path = Path(root) / "notify" / "cycle-blocked.json"
        self._reg = reg
        self._panes = panes
        self._push = push

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, ledger: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, ledger)

    @staticmethod
    def signature(reason: str, paths) -> str:
        return "|".join([str(reason)] + sorted(str(p) for p in (paths or [])))

    @staticmethod
    def remedy(agent, paths):
        import shlex
        if paths:
            tree = shlex.quote(str(paths[0]))
            return (f"Inspect `git -C {tree} status`, commit your changes, then "
                    f"run `st repo push {tree}`. ")
        return f"Inspect `st agent cycle {shlex.quote(agent)} --dry-run -r 'inspect refusal'`. "

    @staticmethod
    def _restart_cause(request) -> str:
        """Why st filed this request itself, or "" when the agent asked."""
        if request.get("auto") is not True:
            return ""
        if request.get("settings_stale"):
            return "it runs on older settings than its settings file now has"
        update = request.get("runtime_update")
        if isinstance(update, dict):
            return (f"its program is to be updated from {update.get('running')} "
                    f"to {update.get('installed')}")
        return "its context is past the limit"

    def _withdrawn_message(self, agent, request, reason, paths):
        cause = self._restart_cause(request)
        wanted = f"st wanted to restart this session because {cause}" if cause else ""
        # Only specialize the known DurableGate refusal for the same item.
        # A reason-only retry cannot create the missing tracker comment.
        item = request.get("checkpoint_bead")
        if (not paths and isinstance(item, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", item)
                and reason.startswith(f"no durable handoff on {item} since this session launched ")):
            from .handoff_text import CHECKPOINT_TEMPLATE, CYCLE_CMD
            replace = " --no-in-place" if request.get("no_in_place") else ""
            return (f"Cycle REFUSED and withdrawn. There is no durable handoff on {item} "
                    f"since launch. {wanted + '. ' if wanted else ''}"
                    "Fill in one notes file using this template.\n"
                    f"{CHECKPOINT_TEMPLATE}\n"
                    "Submit one NEW request. It posts the file for you.\n"
                    f"`{CYCLE_CMD} --checkpoint-file <notes> --checkpoint-bead {item} "
                    f"--quipu-node <existing-node>{replace}`\n"
                    "Once accepted, end your turn so the idle waiter can run. "
                    "Do not poll or reissue an accepted request.")

        if wanted:
            msg = f"{wanted}. That restart was REFUSED and withdrawn: {reason}. "
        else:
            msg = f"your requested context cycle was REFUSED and withdrawn: {reason}. "
        if paths:
            msg += (f"Blocking trees: {', '.join(str(p) for p in paths)}. "
                    "Commit + `st repo push` in those trees. ")
        msg += self.remedy(agent, paths)
        if wanted:
            # No promise of a retry: a runtime update is not filed again by itself.
            return msg + "Keep working; you need not submit a new request."
        msg += ("Keep working; after fixing the refusal, submit a NEW request with "
                "`st agent cycle --self -r '<updated checkpoint>'`. "
                "The withdrawn request will not be retried.")
        return msg

    def deliver_withdrawn(self, requests, log=None) -> list[str]:
        """Retry terminal refusal delivery until the pane accepts it.

        The outbox is separate from pending cycles: failed input delivery may
        delay this message, but must never keep a worker cycle-blocked.

        A refusal from before the agent's launch is dropped: it describes a
        process that is gone, and the new session was sent to look for that
        process's background shells. Equal refusals become one message, because
        the throttle below released them one per thirty minutes for hours.
        """
        from .launched import FilesLaunches
        launches = FilesLaunches(self.path.parent.parent / "launched")
        told = []
        ledger = self._load()
        groups = {}
        for key, event in sorted(requests.refusal_notifications().items()):
            agent = event["agent"]
            refused = event["request"]["refused"]
            reason = str(refused.get("reason") or "no reason recorded")
            at = refused.get("at")
            if not isinstance(at, (int, float)) or isinstance(at, bool):
                at = None
            launched = launches.launched_at(agent)
            # Either time unreadable: cannot order them, so deliver.
            if at is not None and launched is not None and at < launched:
                requests.acknowledge_refusal(key)
                if log:
                    log(f"cycle: dropped a refusal notice for {agent} from before "
                        f"its current launch: {reason}")
                continue
            sig = self.signature(reason, refused.get("paths"))
            groups.setdefault((agent, sig), []).append((at or 0, key, event["request"]))
        for (agent, sig), events in groups.items():
            _, _, request = max(events, key=lambda e: e[:2])
            reason = str(request["refused"].get("reason") or "no reason recorded")
            paths = request["refused"].get("paths") or []
            previous = ledger.get(agent)
            sent_at = previous.get('sent_at') if isinstance(previous, dict) else None
            if (isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool)
                    and previous.get('signature') == sig
                    and 0 <= time.time() - sent_at < 1800):
                # Keep these events: suppressed is not delivered.
                continue
            msg = self._withdrawn_message(agent, request, reason, paths)
            if self._push(self._reg, self._panes, agent, msg) is None:
                continue
            ledger[agent] = {'signature': sig, 'sent_at': time.time()}
            self._save(ledger)
            requests.acknowledge_refusal(*(key for _, key, _ in events))
            told.append(agent)
        return told

    def sweep(self, pending: dict) -> list[str]:
        """`pending` is Requests.pending(). Push to each agent whose refusal is
        new or has CHANGED; drop ledger entries for agents no longer refused, so a
        later refusal speaks again. Returns the names actually told."""
        ledger = self._load()
        told = []
        live = set()
        for agent, record in sorted((pending or {}).items()):
            refused = (record or {}).get("refused") or {}
            if not refused:
                continue
            live.add(agent)
            sig = self.signature(refused.get("reason", ""),
                                 refused.get("paths"))
            previous = ledger.get(agent)
            sent_at = previous.get('sent_at') if isinstance(previous, dict) else None
            if (isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool)
                    and previous.get('signature') == sig
                    and 0 <= time.time() - sent_at < 1800):
                continue
            paths = refused.get("paths") or []
            if paths:
                more = (f" (+{len(paths) - 1} more)" if len(paths) > 1 else "")
                msg = (f"your requested context cycle is BLOCKED on {paths[0]}{more}: "
                       f"commit + `st repo push` there, or the request stays pending and "
                       f"you keep running on the context you asked to shed. "
                       f"`st agent cycle {agent}` shows every blocking tree.")
            else:
                # aegis-zxor / aegis-ba55qp: with no paths the refusal is not a
                # tree at all (a pane state, a baseline, a gate). Say what WAS
                # recorded; "an unreadable tree" sent agents hunting for one.
                reason = str(refused.get("reason") or "no reason recorded").strip()
                msg = (f"your requested context cycle is not served yet: {reason[:200]}. "
                       f"No tree blocks it; the request stays pending and is retried. "
                       f"`st agent cycle {agent} --cancel` withdraws it if a relaunch "
                       f"already served it or it cannot complete.")
            msg += ' ' + self.remedy(agent, paths)
            if self._push(self._reg, self._panes, agent, msg) is None:
                continue        # unreachable pane: retried next sweep, not swallowed
            ledger[agent] = {'signature': sig, 'sent_at': time.time()}
            told.append(agent)
        # RE-ARM on anything no longer refused — the request was served, cleared,
        # or re-made. Keeping the entry would silence the NEXT refusal.
        for gone in [k for k in ledger if k not in live]:
            ledger.pop(gone)
        self._save(ledger)
        return told


class Notifier:
    """The dedup ledger + the push. A worker is woken-about ONCE per block episode.

    The ledger is a single json map {worker: state} of who has an OUTSTANDING,
    already-delivered notification. A sweep notifies a blocked worker only if it
    is NOT in the ledger; it drops a worker from the ledger the moment it is no
    longer blocked, which re-arms it for a future block.
    """

    def __init__(self, root, reg, panes, *, wake=wake_recipient, log=None):
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self.path = Path(root) / "notify" / "blocked.json"
        self._reg = reg
        self._panes = panes
        # The real waker judges recipients by the SAME catalog as the stop
        # stream (tier.deployment_catalog), so a wake goes where the worker's
        # stops go. An injected waker is the caller's business, called as before.
        if wake is wake_recipient:
            from functools import partial
            from .tier import deployment_catalog
            wake = partial(wake_recipient, catalog=deployment_catalog(root))
        self._wake = wake
        self._log = log or (lambda msg: None)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, ledger: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, ledger)

    def sweep(self, agents, runtime) -> list[str]:
        """One pass. PUSH each newly-blocked worker to its coordinator, clear the
        ledger of any that recovered, and return the names actually notified this
        pass (empty when nothing was newly blocked — the quiet, common case)."""
        blocked = dict(blocked_workers(agents, self._panes, runtime))
        ledger = self._load()
        notified = []

        # Re-arm: anyone in the ledger who is no longer blocked gets forgotten, so
        # their NEXT block notifies. Done first, so a worker that unblocked and
        # re-blocked within one interval is still treated as a fresh episode.
        for worker in list(ledger):
            if worker not in blocked:
                del ledger[worker]

        for worker, state in sorted(blocked.items()):
            if ledger.get(worker) == state:
                continue                       # already delivered this episode
            recipient = self._wake(self._reg, self._panes, worker,
                                   _message(worker, state))
            if recipient is None:
                # Nowhere to send it. Do NOT record it as notified — a failed push
                # must stay pending so a later sweep retries, not be swallowed as
                # done. Loud, because a coordinator with no reachable pane is its
                # own problem the operator must see.
                self._log(f"notify: {worker} is {state} but its coordinator pane "
                          f"was unreachable — NOT delivered, will retry")
                continue
            ledger[worker] = state
            notified.append(worker)
            self._log(f"notify: woke {recipient} — {worker} is {state}")

        self._save(ledger)
        return notified


def push_to_admin(reg, panes, message: str) -> str | None:
    """Deliver `message` into the ADMINISTRATOR's pane (aegis-nk0e). The idle-fleet
    alert goes to the coordinator whose job is dispatch — the one person who is
    part of the failure mode and would otherwise have to remember to sweep.
    Returns the admin name on a delivered push, None when there is no admin or its
    pane is unreachable (a failed push stays pending, never a silent success)."""
    return push_to_role(reg, panes, message, role="administrator")


def push_to_role(reg, panes, message: str, *, role: str, log=None,
                 pending: list[str] | None = None) -> str | None:
    """A failed delivery stays pending for the selected role alone."""
    from .tier import find_role_recipient
    def failed(reason):
        if log:
            log(f"triage delivery role={role} failed: {reason}")

    recipient = find_role_recipient(reg, role)
    if not recipient:
        return failed("no matching recipient")
    try:
        card = reg.get(recipient)
    except LookupError:
        return failed("recipient lookup failed")
    if not card.pane or not panes.exists(card.pane):
        return failed("recipient pane unavailable")
    try:
        panes.send(card.pane, attribute(message, ST_TEND))   # aegis-5vxmz
    except PaneNotAgent as exc:
        if pending is not None and exc.pending_custody:
            pending.append(exc.pending_custody)
        return failed(type(exc).__name__)
    return recipient


class IdleFleetAlerter:
    """PUSH the coordinator when FREE feedable workers and DISPATCHABLE beads
    coexist — the NEGLECTED state (aegis-nk0e), the soft sibling of hfta's hard
    gate. The coordinator stalling — handling one question and stopping while nine
    agents sat idle with a full ready queue — is the same class of bug as a blocked
    worker being invisible, and the fix is the same: PUSH, do not rely on the
    coordinator remembering to read a free-count nobody is obliged to look at.

    It REUSES feed_check's free-feedable + dispatchable computation exactly, so the
    soft push and the hard gate agree on who is free and what is ready — no second
    opinion. Unassigned-work alerts deduplicate per idle episode. Owned ready
    work retries every observed idle tick until the pane starts a turn.

    FAIL OPEN: any error (tmux, bd, registry) pushes nothing and returns []. A
    broken detector must never block a stop or a dispatch — it just goes quiet.
    """

    def __init__(self, root, reg, panes, runtime, *, push=push_to_admin,
                 bd_ready=None, bd_in_progress=None, context_k=None,
                 handoff_k=None, log=None, audit=None, input_preflight=None,
                 turn_receipts=None, balance=None, verdict_for=None,
                 unacked_threshold=2):
        self._unacked_threshold = unacked_threshold
        self._verdict_for = verdict_for
        # WHICH LANE to feed first (aegis-03cstj). A CALLABLE, so the cost is paid
        # only when there is something to feed, and OPTIONAL so every existing
        # caller — including every test that constructs this class — keeps today's
        # behaviour exactly. None means "no preference", which is also what a
        # failed lookup returns.
        self._balance = balance
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self.path = Path(root) / "notify" / "idle_fleet.json"
        # Kept for the launch-stamp ownership gate (aegis-2j2r): tend must
        # only feed agents st launched, same signal as the hard gate's.
        self._shanty_root = Path(root)
        self._reg = reg
        self._panes = panes
        self._runtime = runtime
        self._push = push
        # Injected so a test drives it without bd; the default resolves bd's
        # store from the ADMIN's workspace, never the ambient cwd — the live
        # tend loop ran from a directory with no beads store, `bd ready` raised
        # on every sweep, and this alerter's fail-open ate it: nk0e never fired
        # once in two days (aegis-arma follow-up, measured).
        from . import feed_check
        self._ready_scope = None
        self._bd_ready = bd_ready or (
            lambda: feed_check.tend_ready(root, reg, self._ready_scope))
        self._bd_in_progress = bd_in_progress or (
            lambda cwd: feed_check.tend_active(root, reg))
        # The worker's context depth off its live pane (the same footer read
        # saturation uses); injected for tests. None = unreadable = never over.
        self._context_k = context_k or self._pane_context_k
        from .stop_event import HAUL_HANDOFF_K
        self._handoff_k = handoff_k if handoff_k is not None else HAUL_HANDOFF_K
        self._log = log or (lambda msg: None)
        from .feed_audit import FeedAudit
        self._audit = audit or FeedAudit(Path(root))
        self._turn_receipts = turn_receipts
        self._input_preflight = input_preflight or self._pane_input_preflight

    def _balance_line(self) -> str:
        """The balance one-liner for the coordinator alert, or '' if unavailable."""
        if self._balance is None:
            return ''
        try:
            v = self._balance()
        except Exception:                 # noqa: BLE001
            return ''
        return v.line() if v is not None else ''

    def _lane_of(self, worker: str) -> str:
        """The governor LANE this agent spends against, or '' if it cannot be told.

        `''` is deliberately a lane no verdict ever prefers, so an agent whose card
        or harness cannot be resolved simply sorts after the preferred ones rather
        than being dropped or guessed at. `prefer_first` never filters, so an
        unresolvable agent is still fed — just not first.

        The claude -> 'base' mapping is FleetGovernor.lane's, restated here because
        this class deliberately does not hold a FleetGovernor (building one does
        remote collection, and this runs on the tend timer). Named accounts use
        their launch identity, including while the card queues a future change.
        """
        try:
            card = self._reg.get(worker)
            from . import config, accounts, account_state
            cfg = config.load(self._shanty_root) if self._shanty_root is not None else config.Config()
            if cfg.accounts:
                card = account_state.process_card(self._shanty_root, card, cfg, self._panes)
                account = accounts.selected(card, cfg)
                if account is not None:
                    return account.name
            harness = harness_mod.name_for(card, root=self._shanty_root)
        except Exception:                 # noqa: BLE001
            return ''
        return 'base' if harness == 'claude' else (harness or '')

    def _pane_input_preflight(self, worker: str):
        """Return the evidence-bearing input verdict immediately before a feed."""
        from . import input_box
        from .runtime import asks_a_question
        card = self._reg.get(worker)
        screen = self._panes.capture(card.pane, attrs=True)
        plain = triage_mod.strip_attrs(screen)
        awaiting = (False if self._runtime is None
                    else bool(asks_a_question(self._runtime, plain)))
        return input_box.show(self._panes, card.pane, awaiting=awaiting)

    def _load(self) -> list:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []

    def _load_work(self) -> dict:
        try:
            value = json.loads(self.path.with_name("idle_fleet_work.json").read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, alerted: list, *, heads: dict | None = None) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if heads is not None:
            # Write work first: interruption may repeat a feed, never hide new work.
            write_json_atomic(self.path.with_name("idle_fleet_work.json"),
                              heads)
        write_json_atomic(self.path, sorted(alerted))

    def _pane_context_k(self, worker: str) -> float | None:
        """The worker's context depth off its live pane — the same footer read
        saturation uses. None on any failure: unknown is never over the line."""
        try:
            card = self._reg.get(worker)
            if not card.pane:
                return None
            return triage_mod.context_tokens_k(
                triage_mod.strip_attrs(self._panes.capture(card.pane, attrs=True)))
        except Exception:
            return None

    def _prepare_delivery(self):
        from . import feed_check
        from .stop_event import _stood_down
        window_id = self._audit.begin()
        backend = feed_check.backend_kind(self._root, self._reg)
        # Only Codex supplies matching turn receipts. Other harnesses must not
        # accumulate false failures or pages from their legitimate deliveries.
        receipt_workers = set()

        def reconcile(workers):
            from .feed_audit import card_turn_starts
            def read(names):
                if self._turn_receipts is not None:
                    return self._turn_receipts()
                return card_turn_starts(self._shanty_root, (self._reg.get(n) for n in names))
            try:
                for serve_id in self._audit.reconcile_turn_starts(read, receipt_workers=workers):
                    self._log(f"haul: serve {serve_id} is START_UNACKNOWLEDGED — "
                              "no matching Codex turn observed")
            except Exception as exc:
                self._log(f"haul: turn receipt reconciliation unavailable ({exc!r})")

        try:
            receipt_workers = {card.name for card in self._reg.all().exact()
                               if harness_mod.name_for(card, root=self._shanty_root) == 'codex'}
            reconcile(receipt_workers)
        except Exception as exc:
            self._log(f"haul: turn receipt roster unavailable ({exc!r})")
        if _stood_down(self._shanty_root):
            self._log("idle-fleet: fleet stood down — correctly not alerting")
            return None
        current_items = {}

        def item_current(worker, item):
            """Check ownership once per distinct item per tick; None means unreadable."""
            if item not in current_items:
                try:
                    current_items[item] = feed_check.bd_show(
                        feed_check.bd_cwd(self._reg), item,
                        root=self._shanty_root, reg=self._reg)
                except Exception as exc:
                    self._log(f"haul: recovery item {item} unavailable ({exc!r})")
                    current_items[item] = None
            row = current_items[item]
            if row is None:
                return None
            return (row.get("status") in ("open", "in_progress")
                    and (row.get("assignee") or "").split("/")[-1] == worker)
        try:
            recoveries = self._audit.recoveries(
                window_id, threshold=self._unacked_threshold,
                receipt_workers=receipt_workers, item_current=item_current,
                page=lambda message: self._push(self._reg, self._panes, message))
        except Exception as exc:
            self._log(f"haul: recovery evidence unavailable ({exc!r})")
            recoveries = {}
        from .idle_work import clear_panels
        clear_panels(self._root, self._reg, self._panes, self._log)
        return window_id, backend, recoveries, receipt_workers, reconcile

    def sweep(self, agents, *, census_only=False) -> list[str]:
        """Wake idle owners and alert the coordinator about unassigned work.

        A census-only pass records eligible heads without delivery or audit
        changes. A failed read raises CensusIncomplete with a bounded stage and
        reason, so the publisher retains the last sample and can say why.
        """
        from . import feed_check
        from .idle_work import CensusIncomplete, PaneLooks, incomplete, record_failure
        looks = PaneLooks(self._root)

        def unknown(stage, exc):
            # Normal delivery continues on partial inputs; only the census is
            # UNKNOWN, and it must say where it stopped without raw text.
            failure = incomplete(stage, exc)
            # One note per run: a later failure must not drop the names.
            failure = CensusIncomplete(failure.stage, failure.reason, looks.unknown)
            self._log(f"idle census UNKNOWN ({failure})")
            try:
                record_failure(self._root, failure.stage, failure.reason,
                               workers=failure.workers)
            except OSError:
                self._log("idle census failure note UNKNOWN (unwritable)")
        if census_only:
            from .stop_event import _stood_down
            if _stood_down(self._shanty_root):
                return []
            recoveries = {}
            strict = {"strict": True}
        else:
            delivery = self._prepare_delivery()
            if delivery is None:
                return []
            window_id, backend, recoveries, receipt_workers, reconcile = delivery
            strict = {}
        try:
            free = feed_check.free_feedable_workers(self._reg, self._panes, self._runtime,
                                                    root=self._shanty_root, looks=looks,
                                                    **strict)
        except Exception as exc:
            if census_only:
                raise incomplete('workers', exc) from exc
            unknown('workers', exc)
            return []                              # detector broke -> stay quiet
        # Delivery can continue on partial inputs, but replacing the census
        # with a smaller observed subset would manufacture an idle count.
        census_complete = True
        pane_stage, named = None, 0

        def check_panes(stage):
            """The normal pass once published a count that silently left out a
            worker it could not read, while the held pass refused the same
            fleet. Delivery to the others continues; the count does not."""
            nonlocal census_complete, pane_stage, named
            if len(looks.unknown) == named:
                return
            pane_stage, named = pane_stage or stage, len(looks.unknown)
            census_complete = False
            unknown(pane_stage, feed_check.PaneUnknown("pane UNKNOWN", looks.unknown))

        check_panes('workers')
        # One reading of the job ledger for the whole pass, by the filter the
        # stop-time advance uses. A census only reads, and it runs while a
        # launch may hold the ledger lock that counting a bad record takes.
        available = feed_check.haul_filter(self._shanty_root, self._log,
                                           count=not census_only)
        try:
            available.require_jobs()
        except OSError as exc:
            # Any item may be a job's, and no owner can be called free. Serving
            # nothing but going on would page those owners as spare capacity and
            # publish a count without them.
            if census_only:
                raise incomplete('jobs', exc) from exc
            unknown('jobs', exc)
            return []
        # Read anchors before the idle ledger: an idle Codex continuation is
        # deliberately absent from free_feedable_workers (it already owns
        # work), but is exactly the state this fallback must recover.
        try:
            cwd = feed_check.bd_cwd(self._reg)
            active = self._bd_in_progress(cwd)
            if not census_only:
                self._audit.record(window_id, leg="anchor", backend=backend,
                                   attempted=True, acted_on=True,
                                   reason=f"read {len(active)} active item(s)")
            from .frozen import eligible
            active = eligible(active, root=self._shanty_root, log=self._log)
            active = [row for row in active if not is_ask(row)]
            # Before the resumable read and the head choice below: both take a
            # started item from this list without asking hauls(), so an item
            # that a job or a queued ticket holds must be out of it already.
            started = active
            active = available(started)
            unread = available.unread(started)
        except Exception as exc:      # noqa: BLE001
            if census_only:
                raise incomplete('anchors', exc) from exc
            self._audit.record(window_id, leg="anchor", backend=backend,
                               attempted=True, refused=True,
                               reason=f"{type(exc).__name__}: {exc}")
            unknown('anchors', exc)
            census_complete = False
            active, unread = [], []
        try:
            resumable = feed_check.idle_resumable_codex(
                self._reg, self._panes, self._runtime, active,
                root=self._shanty_root, looks=looks, **strict)
        except Exception as exc:
            if census_only:
                raise incomplete('continuations', exc) from exc
            raise
        check_panes('continuations')
        # IDLE LEADS ARE HAUL-FEEDABLE, ON EVERY HARNESS (aegis-n9f2pc).
        #
        # A THIRD input, not a widening of `free`, and the distinction is the
        # whole design. `free` feeds the Rule Zero coordinator alert and the hard
        # dispatch gate — putting leads there would start telling the coordinator
        # to hand a lead somebody else's unassigned bead. This set reaches only
        # `hauling_newly` below, i.e. a lead's OWN assigned ready work.
        #
        # Without it a CLAUDE LEAD is in neither existing input (free is
        # workers-only; idle_resumable_codex is leads but codex-only) and can
        # never be fed by tend at all. That is the case this backup exists for:
        # the stop advance runs only AT a stop, and an already-idle agent never
        # stops again. Measured 2026-09-02 — dearing idle with aegis-2b2tti ready
        # and assigned, tend "acted on 0", bead OPEN until a hand-typed `st go`.
        try:
            lead_haulers = feed_check.idle_haulable_leads(
                self._reg, self._panes, self._runtime, root=self._shanty_root, looks=looks,
                **strict)
        except Exception as exc:          # noqa: BLE001 — fail-open like `free`
            if census_only:
                raise incomplete('leads', exc) from exc
            unknown('leads', exc)
            census_complete = False
            lead_haulers = []
        check_panes('leads')
        from .ephemeral import is_ephemeral_name
        observed_idle = sorted(w for w in set(free) | set(resumable) | set(lead_haulers)
                               if not is_ephemeral_name(w))
        held = {w: reason for w in observed_idle
                if (reason := feed_check.haul_hold_reason(self._shanty_root, w))}
        for worker, reason in held.items():
            self._log(f"haul: {worker} held — {reason}")
        free = [w for w in free if w not in held]
        resumable = [w for w in resumable if w not in held]
        observed_idle = [w for w in observed_idle if w not in held]
        already = set(self._load())

        # Re-arm: a worker no longer free is forgotten, so a LATER idle episode
        # alerts again. Done first, so a fleet that emptied and re-filled is fresh.
        already &= set(observed_idle)

        if not observed_idle:
            from .idle_work import observe
            if census_complete:
                try:
                    observe(self._root, {}, self._reg, self._panes,
                            push=None if census_only else self._push, log=self._log)
                except Exception as exc:
                    raise incomplete('publish', exc) from exc
            if not census_only:
                self._save([], heads={})
            return []

        # bd is the one external call; a hiccup FAILS OPEN (no push, no record —
        # so it retries next pass), never a block.
        try:
            self._ready_scope = observed_idle
            from .frozen import eligible
            ready_beads = eligible(self._bd_ready(), root=self._shanty_root, log=self._log)
            if not census_only:
                self._audit.record(window_id, leg="feed", backend=backend,
                                   attempted=True, acted_on=True,
                                   reason=f"read {len(ready_beads)} ready item(s)")
        except Exception as exc:
            if census_only:
                raise incomplete('ready', exc) from exc
            self._audit.record(window_id, leg="feed", backend=backend,
                               attempted=True, refused=True,
                               reason=f"{type(exc).__name__}: {exc}")
            unknown('ready', exc)
            self._log(f"haul: feed backend read FAILED ({exc!r}) — fail-open; "
                      "no worker fed this pass")
            return []
        # in_progress counts as a haul (aegis-ap4gm) — same reason as the
        # feed_check gate: an item the worker already started is its next work,
        # and `bd ready` structurally cannot report it. Fails open.
        queues = feed_check.hauls(ready_beads, active, available=available)
        # Who is busy is the other question: an item whose job record is
        # unreadable is not served, and its owner is not free either.
        occupied = feed_check.hauls(ready_beads, [*active, *unread],
                                    available=available.occupying)
        # Gate before choosing/deduplicating the next head: a governor-held
        # first item must neither hide an admitted sibling nor consume delivery
        # state. Active anchors are continuations, not new admissions.
        active_ids = {b.get("id") for b in active}
        for worker, queue in queues.items():
            if worker not in observed_idle:
                continue
            candidates = [b for b in ready_beads
                          if b.get("id") in queue and b.get("id") not in active_ids]
            if not candidates:
                continue
            try:
                card = self._reg.get(worker)
                verdict = (self._verdict_for(card) if self._verdict_for else
                           feed_check.haul_governor_verdict(self._shanty_root, card))
                admitted = feed_check.admitted_haul(
                    candidates, card, verdict, self._log, root=self._shanty_root)
            except Exception as exc:
                if census_only:
                    raise incomplete('admission', exc) from exc
                raise
            allowed_ids = active_ids | {b.get("id") for b in admitted}
            queues[worker] = [bid for bid in queue if bid in allowed_ids]
        # A whole turn can fit between idle scrapes, and assignments can arrive
        # after an idle alert. Dedup the next item, not just the worker's name.
        # Reading the queue BEFORE dedup is essential: otherwise new work is
        # invisible precisely when the fallback is needed.
        previous = self._load_work()
        heads = {}
        retry_active = {}
        for worker in observed_idle:
            own_active = [b.get("id") for b in active
                          if (b.get("assignee") or "").split("/")[-1] == worker]
            if previous.get(worker) in own_active:
                retry_active[worker] = previous[worker]
            candidates = ([retry_active[worker]] if worker in retry_active else
                          own_active if worker in resumable and own_active else
                          [bid for bid in queues.get(worker, ()) if bid not in own_active])
            recovery = recoveries.get(worker)
            if recovery and recovery['item'] in queues.get(worker, ()):
                # Preserve the failed serve's item when normal ordering changes;
                # live admission and pane guards still apply to its retry.
                if recovery['item'] in own_active:
                    retry_active[worker] = recovery['item']
                else:
                    retry_active.pop(worker, None)
                candidates = [recovery['item']]
            if candidates:
                heads[worker] = candidates[0]
        if census_only:
            from .idle_work import observe
            try:
                observe(self._root, heads, self._reg, self._panes, push=None, log=self._log)
            except Exception as exc:
                raise incomplete('publish', exc) from exc
            return []
        already -= {w for w, item in heads.items() if previous.get(w) != item}
        # Delivery is not proof a turn started. Retry owned work on every
        # observed idle tick; the per-window audit still fences replay.
        already -= set(heads)
        # Persist before claiming: a claim changes ready to active even when
        # delivery fails or the process stops before recording the send.
        self._save(sorted(already), heads=heads)
        from .idle_work import observe
        if census_complete:
            observe(self._root, heads, self._reg, self._panes, push=self._push,
                    log=self._log)
        newly = [w for w in observed_idle if w not in already]
        if not newly:
            self._save(already, heads=heads)
            return []
        hauling_newly = [w for w in newly if queues.get(w)]
        unhauled_free = [w for w in free if w not in occupied]
        newly = [w for w in newly if w not in occupied]

        # PREFER THE LANE WITH BUDGET (aegis-03cstj). A REORDER, never a filter:
        # every agent that would have been fed is still fed, and admission is still
        # decided entirely by the per-lane governor. So the worst a wrong preference
        # can do is change the ORDER tend works through an idle set, which is why
        # this is safe to run on a 5-minute timer.
        #
        # BALANCED, REFRESH and UNRATED all leave the order untouched — in
        # particular a STALE probe cannot reorder anything, which is the failure the
        # directive was issued over.
        verdict = None
        if self._balance is not None and hauling_newly:
            try:
                verdict = self._balance()
            except Exception:             # noqa: BLE001 — fail-open like `free`
                verdict = None
        if verdict is not None and verdict.actionable:
            before = list(hauling_newly)
            hauling_newly = balance_mod.prefer_first(
                hauling_newly, self._lane_of, verdict)
            if hauling_newly != before:
                self._log(f"haul: {verdict.line()} — feeding "
                          f"{hauling_newly[0]} first (was {before[0]})")

        # TEND IS THE SECOND ADVANCE TRIGGER (the already-idle gap): the stop
        # hook advances a worker AT a stop, but an ALREADY-IDLE worker never
        # stops again on its own — a queue loaded after it idled sat until a
        # human bootstrapped it (measured at first fleet queue-load). So tend
        # FEEDS the idle hauler its actual next bead — same message, same
        # claim, same handoff line as the stop-hook advance (one voice,
        # feed_check's) — never a generic "go look" nudge, and never a
        # coordinator ping. Guards, in order:
        #   - an UNREADABLE in_progress set feeds NOBODY (cannot tell -> do
        #     not guess);
        #   - an OPEN ANCHOR does NOT block the feed (aegis-u13t): the pane is
        #     IDLE, so the anchor is not being worked NOW — it is a design
        #     pending human review, parked on a HITL blocker, or a forgotten
        #     close, and every one of those wedged the queue while tend logged
        #     "not fed" forever and the coordinator got pinged (the exact toil
        #     gez6 removes). The worker's open anchors are only excluded from
        #     what gets FED — never re-feed a bead the worker already holds.
        #     Drain safety is the newly-idle dedup below (`already`), which
        #     bounds tend to ONE feed per idle episode with or without an
        #     anchor guard;
        #   - past the HANDOFF LINE the feed becomes the checkpoint+/clear
        #     instruction (the same 60%-of-window line the stop hook applies).
        nudged = []
        if hauling_newly:
            try:
                cwd = feed_check.bd_cwd(self._reg)
                open_anchors: dict[str, set[str]] | None = {}
                for b in self._bd_in_progress(cwd):
                    if is_ask(b):
                        continue
                    w = (b.get("assignee") or "").split("/")[-1]
                    if w:
                        open_anchors.setdefault(w, set()).add(b.get("id"))
            except Exception:
                open_anchors = None            # could not tell -> feed nobody
        for worker in hauling_newly:
            beads = ([heads[worker]] if worker in heads else queues[worker])
            if open_anchors is None:
                self._log(f"haul: {worker} idle with {len(beads)} queued but "
                          f"anchor state unreadable — not fed this pass")
                continue
            own_active = [b for b in active
                          if (b.get("assignee") or "").split("/")[-1] == worker]
            if worker in resumable and own_active and worker not in recoveries:
                from .tracker_examples import for_deployment
                examples = for_deployment(self._root, self._reg)
                bead = next((b for b in own_active
                             if b.get("id") == retry_active.get(worker)), own_active[0])
                target = push_to_own_pane(
                    self._reg, self._panes, worker,
                    feed_check.haul_resume_message(
                        bead.get("id", "?"), bead.get("title") or "", examples=examples,
                        jobs=self._jobs(worker, bead.get("id", "?"))))
                if target is not None:
                    nudged.append(worker)
                    self._log(f"haul: resumed idle Codex {worker} on active "
                              f"anchor {bead.get('id', '?')}")
                continue
            feedable = [b for b in beads
                        if b not in open_anchors.get(worker, ())
                        or b == retry_active.get(worker)]
            if not feedable:
                self._log(f"haul: {worker} idle but every queued item is its "
                          f"own open anchor — not fed this pass")
                continue
            # THE SESSION CEILING, ON THIS TRIGGER TOO (aegis-xxae9). ONE
            # advance, TWO triggers — the same reason haul_feed_message itself
            # is shared. A ceiling enforced only at the worker's own stop would
            # be bypassed here every time: tend feeds workers that are ALREADY
            # idle, which is exactly the state a worker is in after the ceiling
            # told it to stop. The gate has to sit on both or it sits on
            # neither.
            from . import session_budget as sb
            limits, spend, ceiling = sb.gate(self._shanty_root, worker)
            if ceiling is not None:
                # HELD names the aegis-hqbwci case explicitly, because the two
                # are indistinguishable in a log otherwise and they mean
                # different things: one worker is over budget now, the other is
                # a worker that already complied and whose stop is being kept.
                self._log(f"haul: {worker} is over its "
                          f"{'HELD ' if ceiling.held else ''}session ceiling "
                          f"({ceiling.label()}) — NOT fed; it has been asked to "
                          f"report and stop")
                if not sb.already_reported(self._shanty_root, worker, spend):
                    sb.mark_reported(self._shanty_root, worker, spend, ceiling)
                    push_to_own_pane(self._reg, self._panes, worker,
                                     sb.stop_message(ceiling))
                continue
            # THE SAME NOTE THE WORKER'S OWN STOP EMITS. A ceiling that
            # tripped and can no longer be held releases this worker back into
            # the feed, and the two surfaces must not disagree about that: the
            # stop hook says it on stderr, tend says it in the log, and neither
            # is silent. Same rule as the HELD label above.
            if (note := sb.unholdable_note(self._shanty_root, worker, spend)):
                self._log(note)
            if limits.active and spend.signal_lost:
                self._log(sb.signal_lost_note(limits, spend, worker))

            delivery_item = ""
            if (ck := self._context_k(worker)) is not None and ck >= self._handoff_k:
                message = feed_check.haul_handoff_message(ck, self._handoff_k)
            else:
                nid = feedable[0]
                delivery_item = nid
                serve_id = self._audit.new_serve()
                self._audit.record(window_id, leg="candidate", backend=backend,
                                   worker=worker, item=nid, eligible=True,
                                   reason="idle worker owns ready non-anchor item")
                if self._audit.acted_on(window_id, worker, nid):
                    self._audit.record(window_id, leg="replay", backend=backend,
                                       worker=worker, item=nid, eligible=True,
                                       refused=True,
                                       reason="delivery already acted_on in this window")
                    continue
                try:
                    preflight = self._input_preflight(worker)
                    verdict = preflight.verdict
                except Exception as exc:  # noqa: BLE001 — unknown fails closed
                    verdict = "UNKNOWN"
                    preflight = None
                    detail = f"{type(exc).__name__}: {exc}"
                else:
                    detail = preflight.detail
                from . import input_box
                if verdict not in (input_box.EMPTY, input_box.GHOST):
                    self._audit.record(window_id, leg="input", backend=backend,
                                       worker=worker, item=nid, eligible=True,
                                       attempted=True, refused=True,
                                       reason=f"{verdict}: {detail}".rstrip())
                    self._log(f"haul: {worker} input preflight is {verdict} — "
                              "NOT fed; inspect with `st agent input " + worker +
                              " --show` and act explicitly")
                    continue
                self._audit.record(window_id, leg="input", backend=backend,
                                   worker=worker, item=nid, eligible=True,
                                   attempted=True, acted_on=True,
                                   reason=f"{verdict} is an empty buffer")
                if nid != retry_active.get(worker):
                    self._audit.record(window_id, leg="claim", backend=backend,
                                       worker=worker, item=nid, eligible=True,
                                       attempted=True, reason="claim attempted")
                    try:
                        feed_check.bd_claim(cwd, nid, root=self._root, reg=self._reg)
                        self._audit.record(window_id, leg="claim", backend=backend,
                                           worker=worker, item=nid, eligible=True,
                                           attempted=True, acted_on=True,
                                           serve_id=serve_id, state="claim_committed",
                                           reason="claim command completed")
                    except feed_check.OperationClaimRefused as exc:
                        self._audit.record(window_id, leg="claim", backend=backend,
                                           worker=worker, item=nid, eligible=False,
                                           attempted=True, refused=True,
                                           reason=f"operation claim refused: {exc}")
                        continue
                    except Exception as exc:
                        self._audit.record(window_id, leg="claim", backend=backend,
                                           worker=worker, item=nid, eligible=True,
                                           attempted=True, refused=True,
                                           reason=f"best-effort claim failed: {type(exc).__name__}: {exc}")
                repeats = sb.times_served(self._shanty_root, worker, nid,
                                          spend.started)
                sb.record_item(self._shanty_root, worker, spend.session, nid)
                from . import priority_advisory as pa
                selected = next((b for b in ready_beads if b.get("id") == nid), {})
                try:
                    advisory = pa.advice(ready_beads, selected,
                                         pa.down_agents(self._reg, self._panes))
                except Exception:
                    advisory = "governor: higher-priority advisory unavailable; haul continues."
                if advisory:
                    self._log(advisory)
                from .tracker_examples import for_deployment
                examples = for_deployment(self._root, self._reg)
                message = feed_check.haul_feed_message(
                    nid, "", len(feedable) - 1,
                    headroom=sb.headroom(limits, spend), repeats=repeats,
                    advisory=advisory, examples=examples,
                    jobs=self._jobs(worker, nid))
                message += f" — [st serve:{serve_id} worker:{worker}]"
            target = push_to_own_pane(self._reg, self._panes, worker, message)
            if target is None:
                self._audit.record(window_id, leg="delivery", backend=backend,
                                   worker=worker, item=delivery_item,
                                   eligible=True, attempted=True, refused=True,
                                   reason="pane unreachable")
                self._log(f"haul: {worker} is idle with {len(beads)} assigned "
                          f"ready item(s) but its pane was unreachable — NOT "
                          f"fed, will retry")
                continue
            nudged.append(worker)
            self._audit.record(
                window_id, leg="delivery", backend=backend, worker=worker,
                item=delivery_item, eligible=bool(delivery_item), attempted=True,
                acted_on=True,
                serve_id=(serve_id if delivery_item else ""),
                state=("input_sent" if delivery_item else ""),
                retry_of=(recoveries.get(worker, {}).get("serve_id", "")
                          if delivery_item == recoveries.get(worker, {}).get("item") else ""),
                reason=("natural tend feed delivered" if delivery_item
                        else "handoff instruction delivered; no item fed"))
            self._log(f"haul: fed {worker} its next item ({feedable[0]}; "
                      f"{len(feedable) - 1} more queued) — coordinator "
                      f"deliberately not pinged")

        # One read after the batch catches immediate starts without waiting or
        # entering delivery again. Later evidence belongs to the next pass.
        if sent := receipt_workers.intersection(nudged):
            reconcile(sent)

        # THE GOVERNOR MUST BE ASKED HERE TOO (aegis-yc864, second consumer).
        # `dispatchable()` means open-and-unassigned; it does NOT mean "clears
        # the priority floor". `gate_inputs` wraps this exact call in
        # `throttle()`, and this alerter called the inner half directly — so the
        # docstring above is accurate and is the bug: it reuses feed_check's
        # dispatchable computation EXACTLY, which is the ungoverned half.
        #
        # The cost is not a wrong number. Under a P0-only floor with zero P0
        # beads on the board, this pushed "72 dispatchable — DISPATCH" at the
        # coordinator on a five-minute timer while `st go` refused every one of
        # them, and the refusal text offers "raise its priority" as the way out.
        # That is aegis-diasw's contradiction restored by a second consumer, and
        # a TIMER asking for the priority bump is worse than a hook asking once.
        ready = feed_check.dispatchable(set(unhauled_free), ready_beads)
        ready, held = feed_check.throttle(
            ready, ready_beads, feed_check.governor_admits(self._shanty_root))
        if held and not ready:
            # SILENT IS WRONG, but so is alerting. An idle fleet under an
            # engaged tier is the CORRECT state; the coordinator only needs to
            # be able to tell it from a broken feeder, which is what the log
            # line is for. No push: there is nothing for them to do.
            self._log(f"idle-fleet: {len(held)} item(s) ready and NONE clear the "
                      f"priority floor — {held[0][2]}. Correctly not alerting.")
        if not newly or not ready:
            # Keep coordinator episode state; owned work is re-armed above.
            self._save(sorted(already | set(nudged)), heads=heads)
            return nudged

        admin = self._push(self._reg, self._panes,
                           _idle_fleet_message(unhauled_free, newly, ready,
                                               self._balance_line(),
                                               pool=job_first.pool(self._shanty_root)))
        if admin is None:
            self._log("idle-fleet: free workers + ready work, but no reachable "
                      "coordinator pane — NOT alerted, will retry")
            self._save(sorted(already | set(nudged)), heads=heads)
            return nudged
        self._save(sorted(already | set(nudged) | set(unhauled_free)), heads=heads)
        self._log(f"idle-fleet: alerted {admin} — {len(unhauled_free)} idle, "
                  f"{len(ready)} ready")
        return newly + nudged

    def _jobs(self, worker, item) -> str:
        """The job advice for a fed worker; an unreadable card keeps the old text."""
        try:
            card = self._reg.get(worker)
        except Exception:             # noqa: BLE001 — wording may not cost the feed
            return ""
        return job_first.hint(self._shanty_root, card, item)


def _idle_fleet_message(free: list[str], newly: list[str], ready,
                        balance_line: str = "", *, pool: bool = False) -> str:
    top = "; ".join(f"{bid} {title}"[:60] for bid, title in ready[:3])
    fresh = f" (newly idle: {', '.join(newly)})" if newly != free else ""
    # The lane hint rides the alert that already interrupts the coordinator
    # (aegis-03cstj, item 4). Carried even when it says REFRESH or UNRATED: this
    # alert exists to prompt a dispatch, and "which lane" is exactly the decision
    # being prompted -- so "we cannot tell you which lane" is information the
    # coordinator needs at that moment, not noise to suppress.
    lane = f" {balance_line}." if balance_line else ""
    do = (f"START EPHEMERAL JOBS, independent items at the same time "
          f"({job_first.command()}); give a worker (`st go <item> <worker>`) only lane "
          f"work or what no job can do." if pool else
          "DISPATCH — a free worker while work is ready is the coordinator's stall. "
          "`st go <item> <worker>`.")
    return (
        f"⚠ st fleet tend — RULE ZERO: {len(free)} feedable worker(s) IDLE "
        f"({', '.join(free)}){fresh} with {len(ready)} dispatchable item(s) ready. "
        f"{do} Top ready: {top}.{lane} "
        f"(auto-alert from st fleet tend; you were not asked to sweep.)")


def _stall_blocked(row: dict) -> bool | None:
    """True for a proven blocker, False for clear, None for unreadable."""
    from .beads import _is_placeholder_dep, is_open_blocker
    from .item_status import KNOWN_STATUSES

    blockers = row.get("open_blockers", ())
    unknown = bool(row.get("unreadable_deps"))
    if isinstance(blockers, (tuple, list)):
        if any(isinstance(item, str) and item.strip() for item in blockers):
            return True
        unknown |= bool(blockers)
    else:
        unknown = True
    edges = row.get("dependencies", ())
    if not isinstance(edges, (list, tuple)):
        return None
    for dep in edges:
        if not isinstance(dep, dict):
            unknown = True
        elif dep.get("dependency_type") == "blocks":
            if (not dep.get("id") or dep.get("status") not in KNOWN_STATUSES
                    or _is_placeholder_dep(dep)):
                unknown = True
            elif is_open_blocker(dep):
                return True
    return None if unknown else False


def _stall_due(ids, rows, root, reg, log):
    """Only hydrate thin list rows when a notice would actually go out."""
    from .feed_check import bd_show
    from .work_item import opaque_id

    by_id = {row.get("id"): row for row in rows}
    result = []
    for item in ids:
        row = by_id.get(item, {})
        try:
            if ("open_blockers" not in row and "dependencies" not in row
                    and not row.get("unreadable_deps") and row.get("dependency_count") != 0):
                row = bd_show(None, opaque_id(item), root=root, reg=reg)
                if row.get("id") != item:
                    raise ValueError("wrong item")
            blocked = _stall_blocked(row)
        except Exception:
            blocked = None
        if blocked is None:
            log(f"stalled: {item} dependencies unreadable, keeping item in notice")
        if not blocked:
            result.append(item)
    return result


class StalledAlerter:
    """STALLED (aegis-e01l): an agent parked idle while HOLDING an in_progress
    item, with no pane change or item change for the
    whole threshold window — the weaver case: hours at a prompt holding
    aegis-u140 whose blocker had been resolved in a comment it never re-read.
    Every liveness check read fine because nothing measured PROGRESS.

    This is a PROGRESS-OVER-TIME reading, unlike NEGLECTED's point-in-time one:
    each pass snapshots (pane-text hash + sorted held-item ids) per worker and
    compares against the stored episode. ANY change — pane text, held set,
    or the pane simply not being idle — resets the
    episode. Only a snapshot UNCHANGED at every observation for >= threshold
    minutes alerts, once per episode (re-armed by any progress).

    Background shells do not reset the idle clock (aegis-gib7): shell custody
    survives a turn, but the agent at its prompt still needs to continue work.
    Chrome that ticks can change the hash and delay detection.

    THRESHOLD, and why the number: default 15 minutes = ~30 consecutive
    unchanged 30s-pass observations. A working agent's pane changes on every
    streamed token, so legitimate silence while idle-and-holding is bounded by
    prompt-render lag (seconds); the measured failure ran HOURS. 15m is two
    orders above the false-positive regime and an order below the harm one.
    Override: SHANTY_STALL_MIN.

    FAIL OPEN, same as every alerter here: any error pushes nothing.
    """

    def __init__(self, root, reg, panes, runtime, *, push=push_to_admin,
                 bd_in_progress=None, threshold_min=None,
                 escalate_after_min=None, now=None, log=None, verdict_for=None):
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self._verdict_for = verdict_for
        self.path = Path(root) / "notify" / "stalled.json"
        self._reg = reg
        self._panes = panes
        self._runtime = runtime
        self._push = push
        from . import feed_check
        self._bd_in_progress = bd_in_progress or (
            lambda: feed_check.tend_active(root, reg, roles=("worker",)))
        env = os.environ.get("SHANTY_STALL_MIN")
        self._threshold_s = (threshold_min if threshold_min is not None
                             else float(env) if env else 15.0) * 60.0
        # After the self-heal nudge (aegis-es1tt), wait this long STILL-frozen
        # before escalating to the coordinator. Default = one more threshold
        # window: the agent gets the same grace to act on the nudge that it got
        # to be noticed at all. SHANTY_STALL_ESCALATE_MIN overrides.
        eenv = os.environ.get("SHANTY_STALL_ESCALATE_MIN")
        self._escalate_after_s = (
            escalate_after_min * 60.0 if escalate_after_min is not None
            else float(eenv) * 60.0 if eenv else self._threshold_s)
        self._now = now or time.time
        self._log = log or (lambda msg: None)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, store: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, store)

    # aegis-es1tt: an anchor waiting on an owner/human DECISION is not a neglected
    # one — it is correctly parked, and telling its holder to "close it" is the
    # wrong action (the weaver/0lq5 care note). These label prefixes mark that
    # class (decision-<operator>, blocked, blocked-on-human, awaiting-…). Matched on
    # the labels bd already returns with each in_progress item, so it costs nothing.
    _BLOCKED_LABEL_PREFIXES = ("decision", "blocked", "awaiting", "needs-decision")

    @classmethod
    def _blocked_on_decision(cls, item: dict) -> bool:
        # The prefixes alone missed asks marked by type, title or a configured
        # label. Their holders were told to run `st work defer`, which refuses
        # every ask, so the nudge repeated with no remedy they could perform.
        # Ask the classifier defer itself refuses on, so the two cannot differ.
        return is_ask(item) or any(
            any(str(l).lower().startswith(p) for p in cls._BLOCKED_LABEL_PREFIXES)
            for l in (item.get("labels") or []))

    def sweep(self, agents) -> dict:
        """REMEDIATE a neglected anchor, do not just report it (aegis-es1tt).

        e01l detected the stall and told the coordinator to go nudge it. This
        drives the remediation itself, in two stages per unchanged episode:

          1. threshold reached, still frozen -> NUDGE THE AGENT holding the
             anchor to close-or-release it (self-heal). The nudge names the exit
             both ways: `bd close <id>` if done, or note-why + `bd update <id>
             -a ""` to release if blocked/staged (the aegis-tgvtg affordance).
          2. escalate_after later, STILL frozen (the nudge did not land) -> push
             the COORDINATOR, the original e01l alert.

        Any progress — pane text, held set, a live shell, a non-idle pane —
        resets the episode, so an agent that acts on the nudge is never
        escalated. Each stage fires ONCE per episode.

        CARE (aegis-es1tt): an anchor carrying a decision/blocked label (e.g.
        decision-<operator>), or any item `st work defer` refuses as an ask, is
        EXCLUDED — it is waiting on an owner answer already requested, and
        'close it' or 'defer it' is the wrong instruction. A worker holding
        ONLY such anchors is left entirely alone.

        The nudge rides `panes.send` — the SAME journaled tmux path the
        coordinator pushes use, NOT a raw cron write (aegis-tdesp: the retired
        cron's unjournaled sends manufactured the apz9 injection signature).

        Returns {"nudged": [names], "escalated": [names]}. FAIL OPEN: any error
        touches nothing.
        """
        import hashlib
        from .runtime import asks_a_question, auth_expired

        agents = [ag for ag in agents if ag.role == "worker" and ag.pane]
        if not agents:
            return {"nudged": [], "escalated": []}
        try:
            held: dict[str, list[dict]] = {}
            for b in self._bd_in_progress():
                w = (b.get("assignee") or "").split("/")[-1]
                if w and not self._blocked_on_decision(b) and not _stall_blocked(b):
                    held.setdefault(w, []).append(b)
        except Exception:
            return {"nudged": [], "escalated": []}   # bd hiccup -> fail open
        store = self._load()
        now = self._now()
        nudged, escalated = [], []
        try:
            for ag in agents:
                beads = held.get(ag.name, [])
                items = sorted(b.get("id", "?") for b in beads)
                if not items or not self._panes.exists(ag.pane):
                    store.pop(ag.name, None)   # nothing NEGLECTED held -> not ours
                    continue
                screen = self._panes.capture(ag.pane, attrs=True)
                plain = triage_mod.strip_attrs(screen)
                state = triage_mod.work_state(
                    screen, self._runtime.shows_ready_ui(plain),
                    awaiting=asks_a_question(self._runtime, plain),
                    auth_dead=auth_expired(self._runtime, plain))
                if state != triage_mod.IDLE:
                    store.pop(ag.name, None)
                    continue
                # Use this pass's per-card verdict, including floor exemptions;
                # a base-lane reread could misclassify a mixed-provider fleet.
                verdict = self._verdict_for(ag) if self._verdict_for else None
                if verdict is not None:
                    from .feed_check import _Item
                    admitted = []
                    for bead in beads:
                        reason = verdict.admits(_Item(bead), agent=ag.name)
                        if reason:
                            self._log(f"stalled: {ag.name} {bead.get('id', '?')} "
                                      f"parked by governor: {reason}")
                        else:
                            admitted.append(bead.get("id", "?"))
                    items = sorted(admitted)
                    if not items:
                        store.pop(ag.name, None)
                        continue
                key = hashlib.sha256(
                    (plain + "\n" + "|".join(items)).encode()).hexdigest()
                ep = store.get(ag.name)
                if not ep or ep.get("key") != key:
                    store[ag.name] = {"key": key, "since": now, "stage": None}
                    continue
                stage = ep.get("stage")
                mins = (now - ep["since"]) / 60
                nudge = stage is None and now - ep["since"] >= self._threshold_s
                escalate = (stage == "nudged" and now - ep.get("nudged_at", ep["since"])
                            >= self._escalate_after_s)
                if not (nudge or escalate):
                    continue
                items = _stall_due(items, beads, self._root, self._reg, self._log)
                if not items:
                    store.pop(ag.name, None)
                    continue
                if escalate:
                    # A thin row may have been blocked at nudge time and since
                    # cleared. Never reclaim work the worker wasn't asked about.
                    warned = ep.get("warned", items)
                    items = [item for item in items if item in warned]
                    if not items:
                        store.pop(ag.name, None)
                        continue
                if nudge:
                    # STAGE 1: self-heal nudge to the agent's OWN pane.
                    if self._deliver_agent(ag, self._nudge_message(
                            items, mins, job_first.hint(self._root, ag, items[0]))):
                        ep["stage"] = "nudged"
                        ep["nudged_at"] = now
                        ep["warned"] = items
                        nudged.append(ag.name)
                    else:
                        self._log(f"stalled: {ag.name} pane unreachable for the "
                                  f"self-heal nudge — not advanced, will retry")
                else:
                    # STAGE 2: the nudge did not land -> escalate to coordinator.
                    admin = self._push(
                        self._reg, self._panes,
                        self._escalation_message(ag.name, items, mins))
                    if admin is not None:
                        ep["stage"] = "escalated"
                        escalated.append(ag.name)
                    else:
                        self._log(f"stalled: coordinator unreachable to escalate "
                                  f"{ag.name} — not advanced, will retry")
        except Exception:
            return {"nudged": [], "escalated": []}   # tmux/registry -> fail open
        self._save(store)
        return {"nudged": nudged, "escalated": escalated}

    def _deliver_agent(self, ag, message) -> bool:
        """Send the self-heal nudge to the agent's own pane over the journaled
        tmux path (aegis-tdesp). Returns False if the pane is gone, so an
        undelivered nudge does not burn the episode's one attempt."""
        try:
            if not ag.pane or not self._panes.exists(ag.pane):
                return False
            self._panes.send(ag.pane, attribute(message, ST_TEND))  # aegis-5vxmz
            return True
        except Exception:
            return False

    @staticmethod
    def _nudge_message(items, mins, jobs="") -> str:
        one = items[0]
        return (f"⚠ st fleet tend (self-heal) — you are idle holding {', '.join(items)} "
                f"with no progress for {mins:.0f}m. An in_progress item DAMS your "
                f"haul until you resolve it. {jobs + ' ' if jobs else ''}If it is DONE: "
                f"`st work item close {one} --reason-file <reason>`. For a CI, review or merge "
                f"wait, stay in_progress, record the exact wake on the item and add a "
                f"dependency edge for any prerequisite. For other deferrable blockers, put why on "
                f"the item, then `st work defer {one} "
                f"<kind> --reason-file <file>` — "
                f"that records the blocker kind and takes it OUT of the ready "
                f"pool (clearing the assignee alone only re-pools it for the next "
                f"idle agent). If you are mid-something this loop cannot see, "
                f"ignore this — any activity clears it.")

    @staticmethod
    def _escalation_message(name, items, mins) -> str:
        return (f"⚠ st fleet tend — NEGLECTED anchor unresolved: {name} has held "
                f"{', '.join(items)} idle with no progress for {mins:.0f}m and "
                f"did NOT act on a self-heal nudge. The haul is dammed. Reclaim "
                f"the item or close it on the agent's behalf — a held item nobody "
                f"is working is invisible starvation.")


def _read_failure_category(exc: BaseException) -> str:
    """A fixed word for a failed read, safe to log where the message is not."""
    import subprocess

    from .answer import PartialAnswer
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(exc, PartialAnswer):
        return "partial"
    if isinstance(exc, (ConnectionError, OSError, subprocess.SubprocessError)):
        return "unreachable"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "malformed"
    return "other"


class LeadStallAlerter:
    """A LEAD rendered `stalled` with READY work held raises ONE notice upward.

    MEASURED 2026-11-27 (aegis-0dh5): `st crew` showed lead ellie "stalled" for
    about 56 minutes. She was idle on an in_progress anchor and held ready work.
    Nothing acted on the flag. StalledAlerter above sweeps WORKERS only, the
    generic idle renudge was retired (aegis-4j6.1), and her report had been
    absorbed by an administrator whose context then cycled. A state that is
    displayed and never acted on is not a safeguard.

    So the flag becomes an event. The condition is the `st crew` stalled
    predicate (pane idle, no live shell, an in_progress item held) plus at least
    one READY item the lead holds, by the haul predicate (stop_event._assigned_to)
    narrowed by the SAME governor admission the haul applies
    (feed_check.admitted_haul with this pass's per-card verdict). Without that
    narrowing a governor hold that parks every held item would page the
    administrator about work the lead cannot start. Anchors carrying a
    decision/blocked label are StalledAlerter's exclusion too: they are parked
    on an owner answer, not neglected. Once that condition
    has held unchanged for the threshold (default 15 min, SHANTY_STALL_MIN), ONE
    notice goes to the lead's own lead, which for a lead is the administrator.
    It stays one notice per episode: any progress, a changed held set, or a
    live ephemeral job the lead spawned (it is waiting on that, not stalled)
    ends the episode.

    A STALL WITH NO READY WORK RAISES NOTHING. Parked on one anchor with nothing
    else queued is StalledAlerter's question for workers and the lead's own
    call; this is about ready work that is not being picked up.

    FAIL OPEN like every alerter here: any read error pushes nothing.
    """

    def __init__(self, root, reg, panes, runtime, *, push=push_to_admin,
                 in_progress=None, ready=None, live_jobs=None,
                 threshold_min=None, now=None, log=None, verdict_for=None,
                 catalog=None):
        self._root = root
        self._catalog = catalog
        self.path = Path(root) / "notify" / "lead_stalled.json"
        self._verdict_for = verdict_for
        self._reg = reg
        self._panes = panes
        self._runtime = runtime
        self._push = push
        from . import feed_check
        leads = lambda: [c.name for c in reg.all().exact() if c.role == "lead"]
        self._in_progress = in_progress or (
            lambda: feed_check.tend_active(root, reg, roles=("lead",)))
        self._ready = ready or (lambda: feed_check.tend_ready(root, reg, leads()))
        if live_jobs is None:
            from . import ephemeral
            live_jobs = lambda: ephemeral.live(root)
        self._live_jobs = live_jobs
        env = os.environ.get("SHANTY_STALL_MIN")
        self._threshold_s = (threshold_min if threshold_min is not None
                             else float(env) if env else 15.0) * 60.0
        self._now = now or time.time
        self._log = log or (lambda msg: None)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, store: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, store)

    def sweep(self, agents) -> list[str]:
        """Returns the leads a notice was raised for on this pass."""
        leads = [ag for ag in agents if ag.role == "lead"]
        candidates = [ag for ag in leads if ag.pane]
        try:
            # Even an empty owner filter can fetch every unassigned ready
            # item. Only roster pruning is needed without a lead pane.
            if candidates:
                active = list(self._in_progress())
                # Ready work that a job or a queued ticket holds is being done,
                # whoever started the job; "wake the lead" would be wrong.
                from .feed_check import occupancy_filter
                jobs = occupancy_filter(self._root, self._log)
                jobs.require_jobs()
                ready = jobs(row for row in self._ready() if row.get("assignee"))
                waiting_on_job = {(r.get("spawned_by") or "") for r in self._live_jobs()}
        except Exception as exc:
            # Nothing is raised on a failed read, and nothing is recorded either, so
            # the next good pass resumes every episode. Say so: a silent [] reads
            # exactly like "no lead is stalled".
            # Class and a fixed category only, never the message: an exception's
            # text can carry a URL with credentials, a token or a private path.
            self._log(f"lead-stall: work read FAILED ({type(exc).__name__}, {_read_failure_category(exc)}); "
                      "stall state UNKNOWN this pass, no notice raised")
            return []
        store = self._load()
        now = self._now()
        raised = []
        # A lead that left the roster keeps no episode: unpruned entries
        # outlive the agent and a returning name would inherit a stale one.
        for name in set(store) - {ag.name for ag in leads}:
            store.pop(name, None)
        for ag in candidates:
            # ONE TRY PER LEAD, and the store is saved whatever happens. With a
            # single try around the loop, lead A noticed (push delivered) and
            # lead B then raising returned before _save, so A's `noticed` was
            # lost and a deterministic failure on B re-paged the administrator
            # about A on every pass: the repage aegis-4j6.1 exists to forbid. A
            # failed lead keeps its previous episode untouched and pushes nothing.
            try:
                if self._sweep_one(ag, active, ready, waiting_on_job, store, now):
                    raised.append(ag.name)
            except Exception as exc:
                self._log(f"lead-stalled: {ag.name} unreadable "
                          f"({type(exc).__name__}); nothing sent")
        try:
            self._save(store)
        except OSError as exc:
            self._log(f"lead-stalled: episode store not saved ({exc})")
        return raised

    def _sweep_one(self, ag, active, ready, waiting_on_job, store, now) -> bool:
        """True when a notice for this lead was delivered on this pass."""
        import hashlib
        from .runtime import asks_a_question, auth_expired
        from .stop_event import _assigned_to
        current = [b for b in _assigned_to(ag.name, active)
                   if not StalledAlerter._blocked_on_decision(b) and not _stall_blocked(b)]
        anchors = sorted(b.get("id", "?") for b in current)
        verdict = self._verdict_for(ag) if self._verdict_for is not None else None
        # A tier that excludes this lead by role (not only per item) means it
        # may not run at all; "Wake <lead>" would contradict the tier.
        if verdict is not None and verdict.excludes(ag, self._catalog):
            store.pop(ag.name, None)
            return False
        mine = _assigned_to(ag.name, ready,
                            log=lambda msg: self._log(f"lead-stalled: {msg}"))
        if mine and verdict is not None:
            from .feed_check import admitted_haul
            mine = admitted_haul(
                mine, ag, verdict,
                lambda msg: self._log(f"lead-stalled: {msg}"),
                root=self._root)
        held = sorted(b.get("id", "?") for b in mine if not _stall_blocked(b))
        if (not anchors or not held or ag.name in waiting_on_job
                or not self._panes.exists(ag.pane)):
            store.pop(ag.name, None)
            return False
        screen = self._panes.capture(ag.pane, attrs=True)
        plain = triage_mod.strip_attrs(screen)
        state = triage_mod.work_state(
            screen, self._runtime.shows_ready_ui(plain),
            awaiting=asks_a_question(self._runtime, plain),
            auth_dead=auth_expired(self._runtime, plain))
        if state != triage_mod.IDLE:
            store.pop(ag.name, None)
            return False
        key = hashlib.sha256((plain + "\n" + "|".join(anchors) + "\n"
                              + "|".join(held)).encode()).hexdigest()
        ep = store.get(ag.name)
        if not ep or ep.get("key") != key:
            store[ag.name] = {"key": key, "since": now, "noticed": False}
            return False
        if ep.get("noticed") or now - ep["since"] < self._threshold_s:
            return False
        anchors = _stall_due(anchors, current, self._root, self._reg, self._log)
        if anchors:
            held = _stall_due(held, mine, self._root, self._reg, self._log)
        if not anchors or not held:
            store.pop(ag.name, None)
            return False
        mins = (now - ep["since"]) / 60
        if self._push(self._reg, self._panes,
                      self._message(ag.name, anchors, held, mins,
                                    pool=job_first.pool(self._root))) is None:
            self._log(f"lead-stalled: administrator unreachable for "
                      f"{ag.name}; will retry")
            return False
        ep["noticed"] = True
        return True

    @staticmethod
    def _message(name, anchors, held, mins, *, pool=False) -> str:
        do = (f"Start ephemeral jobs for them, independent items at the same time "
              f"({job_first.command()}), or wake {name} to do so." if pool else
              f"Wake {name} with its next item, or take the work back.")
        return (f"⚠ st fleet tend: lead {name} has been stalled for {mins:.0f}m, "
                f"idle on {', '.join(anchors)} while holding {len(held)} ready "
                f"item(s): {', '.join(held)}. {do} "
                f"This is the one notice for this stall.")


# --- BLOCKED beads go silent forever (internal-ref) --------------------------

# Do not shout about a bead that was blocked this morning: a human may simply not
# have got to it. The alarm is for FORGOTTEN, not for pending.
BLOCKED_MIN_AGE_DAYS = 3
# ...and once it IS forgotten, re-surface on a cadence rather than every 5-minute
# pass. A daily nudge is a nudge; a nudge every pass is noise, and noise about
# forgotten work is how work stays forgotten.
BLOCKED_RENOTIFY_DAYS = 1
# Per-pass cap. The first run faces the whole accumulated backlog — 16 on the live
# store — and sixteen pushes into one pane is a wall, and a wall gets dismissed as
# noise. Capped, the backlog drains over passes instead of arriving as one blob.
# NEVER SILENTLY: the remainder is COUNTED in the last message of the pass, because
# a cap nobody is told about reads as "that was all of them", which is the same
# class of lie this whole feature exists to end.
BLOCKED_MAX_PER_PASS = 5


def _bead_age_days(row: dict, now: float | None = None) -> float | None:
    """Age from `created_at`, in days. None when unreadable.

    CREATED, NOT UPDATED, AND THE CHOICE IS MEASURED. bd exposes no
    status-transition timestamp — there is no `blocked_at` — so age must come
    from what exists, and `updated_at` is actively wrong:

        the 17-day P1 security bead read updated_at age = 0 DAYS,
        because a roster cut touched it that morning.

    Any comment, label or rehome resets `updated_at`. A re-surfacer built on it
    is silenced by its own fleet's housekeeping, which is exactly how that bead
    stayed quiet for seventeen days — every touch made it look fresh.

    `created_at` OVER-reports: a bead worked for weeks before it blocked looks
    older than its block. That is the correct direction for an alarm about
    forgotten work, and it is the same asymmetry argument the staleness metric
    already makes. Callers must render it as an upper bound — "created Nd ago",
    never "blocked for Nd".
    """
    raw = (row or {}).get("created_at")
    if not raw:
        return None
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        now = now if now is not None else datetime.now(timezone.utc).timestamp()
        return max(0.0, (now - t.timestamp()) / 86400.0)
    except (ValueError, TypeError):
        return None


def _blocked_snapshot(root, reg, cwd, listing, show):
    from .feed_check import backend_adapter, bd_show
    if listing is not None:
        return listing(), show or (lambda bid: bd_show(cwd, bid, root=root, reg=reg))
    adapter = backend_adapter(root, reg, cwd=cwd)
    snapshot = getattr(adapter.tracker, "blocked_alert_snapshot", None)
    if snapshot is not None and show is None:
        projected = snapshot()
        if projected is not None:
            return projected
    return adapter.blocked().exact(), show or (lambda bid: adapter.show(bid).exact())


def _blocked_kind(detail: dict) -> tuple[str, list[str]]:
    """Classify a blocked bead from the status of its issue blockers.

    The binary is operational, not ontological: an OPEN `blocks` dependency is
    work the tracker can watch; with no open issue blocker, only a human can
    clear/correct the blocked status. Closed dependencies deliberately count as
    no blocker — dependency_count was refuted because it includes them.

    An ACTIVE Seeds gate holds the item too ("gate"): four gated items were
    paged as having no blocker every day until their recheck date. A lapsed
    gate no longer holds. A gate ledger that is not exact makes the blocker
    set "unknown", which must never be reported as "no blocker".
    """
    from . import seeds_gates
    deps = [d for d in (detail.get("dependencies") or [])
            if d.get("dependency_type") == "blocks"]
    open_ids = [d.get("id", "?") for d in deps
                if (d.get("status") or "").lower() != "closed"]
    if open_ids:
        return "work", open_ids
    status, active = seeds_gates.classify(detail)
    if status == seeds_gates.UNKNOWN:
        return "unknown", []
    if active:
        return "gate", [seeds_gates.describe(g) for g in active]
    return "human", []




def backstop_administrator(root, reg):
    """The sole card holding the administrator role on this host. Two holders
    raise AmbiguousRole inside the sweep's guarded block, so nothing is
    delivered and the ledger is retained."""
    from .tier import local_administrator
    return local_administrator(reg, root)


def backstop_human_proxy(root, log):
    """The configured second hop. A config that does not load raises, so the
    guarded sweep delivers nothing and keeps its ledger. A config that loads
    without the key has NO second hop: stage 2 is skipped and every use says so.
    There is deliberately no built-in recipient name (aegis-oo2, aegis-srgm)."""
    from .config import ConfigError, load_or_default
    cfg, err = load_or_default(root)
    if err:
        raise ConfigError(f"gate-backstop human_proxy UNKNOWN: {err}")
    proxy = cfg.escalation_human_proxy
    if proxy is None:
        log("gate-backstop: [escalation] human_proxy is not configured; "
            "the second hop is skipped")
    return proxy


class DeferralAlerter:
    """Record lapsed/met deferrals; interrupt for urgent or unreadable findings.

    The sibling of BlockedStaleAlerter, for the population one step further out of
    sight. Blocked beads at least appear in `br list --status blocked`; a deferred
    bead is excluded from `br ready` BY DESIGN, so hauls, stop_event, feed_check
    and the stop policy are all structurally blind to it. Nothing on this fleet
    re-asks. Measured 2026-09-03: 115 deferred, 12 LAPSED, three of those P1 and
    lapsed 26 days — and aegis-o2w6v, the campaign bead to burn the queue down, is
    itself deferred.

    Mechanical conditions are re-read and released; prose and judgement gates
    still go to the administrator. Read/write errors stay in the scheduled retry
    path, and cannot change a verdict into MET.

    TRANSITIONS, NOT STATE (wu's constraint on the bead). 115 lapsed lines every
    tend cycle is a channel the admin mutes within a day — the failure grant fixed
    in dfllto. Each bead is reported once per state and stays silent until that
    state changes.

    FAIL OPEN, like every alerter here: any error returns [] and pushes nothing.
    """

    def __init__(self, root, reg, panes, *, push=push_to_admin,
                 read=None, is_closed=None, show=None, release=None, now=None, log=None):
        self._root = root
        self._reg = reg
        self._panes = panes
        self._push = push
        self._read = read
        self._is_closed = is_closed
        self._show = show
        self._release = release
        self._now = now
        self._log = log or (lambda msg: None)

    def sweep(self) -> list:
        """Serialize observation/delivery/recording so overlapping passes send once."""
        import fcntl
        lock = Path(self._root) / "notify" / "deferral-sweep.lock"
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open("a") as held:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self._log("deferral-sweep: already running; no duplicate wake")
                    return []
                return self._sweep()
        except OSError as error:
            self._log(f"deferral-sweep: lock unavailable ({error!r}); no push")
            return []

    def _sweep(self) -> list:
        """One serialized pass. Returns the bead ids actually reported."""
        from datetime import datetime, timezone
        from . import deferrals as pol
        from .feed_check import backend_adapter

        adapter = None
        def backend():
            nonlocal adapter
            if adapter is None:
                adapter = backend_adapter(self._root, self._reg)
            return adapter

        store_error = False
        try:
            measured = ""
            if self._read is not None:
                rows = self._read()
            else:
                reader = getattr(backend(), "backstop_rows", None)
                answer = reader() if callable(reader) else backend().deferred()
                rows = answer.exact()
                # The phase timings that clear tracker-store belong next to the
                # ones that raised it; a failed read already carries them.
                measured = f" ({str(answer.how)[:240]})"
            self._log(f"deferral-sweep: store read complete candidates={len(rows)}{measured}")
            from .frozen import eligible
            rows = eligible(rows, root=self._root, log=self._log)
        except Exception as e:                       # FAIL OPEN
            self._log(f"deferral-sweep: could not read the store ({e!r})")
            rows, store_error = [], True

        now = self._now() if callable(self._now) else self._now
        if now is None:
            now = datetime.now(timezone.utc)

        # Retain the retired weekly sweep's age band without a second board
        # read, a pane wake or any authority to release work (aegis-wqc).
        from .files import write_json_atomic
        reading = pol.reading_list(rows, now, snapshot_ok=not store_error)
        reading_path = Path(self._root) / "notify" / "deferred-reading-list.json"
        try:
            write_json_atomic(reading_path, reading)
            if reading["untouched_30d"] or store_error:
                self._log("deferred reading list: "
                          f"{len(reading['untouched_30d'])} untouched30d+, "
                          f"{len(reading['age_unknown'])} age UNKNOWN; "
                          f"{reading['confidence']}; {reading_path}")
        except OSError as error:
            self._log(f"deferred reading list: UNKNOWN publication ({error!r})")

        # CANNOT TELL, not False. A show() that raises must leave the condition
        # UNTESTABLE — reporting it unmet would be a silent wrong answer, and
        # reporting it met would send the admin to un-defer live work.
        cache: dict = {}
        def show(bead):
            detail = self._show(bead) if self._show else backend().show(bead).exact()
            if (not isinstance(detail, dict) or detail.get("id") != bead
                    or not detail.get("status")):
                raise ValueError(f"incomplete show for {bead}")
            return detail

        def is_closed(bead: str):
            if bead not in cache:
                try:
                    if self._is_closed is not None:
                        cache[bead] = self._is_closed(bead)
                    elif self._show is not None:
                        cache[bead] = show(bead).get("status") == "closed"
                    else:
                        cache[bead] = backend().closed(bead).exact()
                except Exception as e:
                    self._log(f"deferral-sweep: could not read {bead} ({e!r}); retry next pass")
                    cache[bead] = None
            return cache[bead]

        from .gate_backstop import Backstop
        delivery_errors = {}
        administrator = human_proxy = None
        def deliver_backstop(recipient, text):
            if recipient == administrator:
                return self._push(self._reg, self._panes, text)
            try:
                card = self._reg.get(recipient)
                if not card.pane or not self._panes.exists(card.pane):
                    return None
                self._panes.send(card.pane, attribute(text, ST_TEND))
                return recipient
            except (LookupError, PaneNotAgent) as error:
                delivery_errors[recipient] = type(error).__name__[:64]
                return None
        try:
            def resolve_administrator():
                nonlocal administrator
                administrator = backstop_administrator(self._root, self._reg)
                return administrator
            backstop_reported = ([] if store_error else Backstop(
                self._root, now, deliver_backstop, self._log,
                administrator=resolve_administrator,
                human_proxy=lambda: backstop_human_proxy(self._root, self._log)).run(
                    rows, show if self._show is not None else lambda identifier: backend().gate_detail(identifier),
                    lookup_many=None if self._show is not None else lambda identifiers: backend().gate_details(identifiers)))
        except Exception as exc:
            self._log(f"gate-backstop UNKNOWN ({exc}); retained ledger, no release")
            backstop_reported = []

        rows = [r for r in rows if isinstance(r, dict)
                and (r.get("status") == "deferred" or r.get("defer_until") is not None)]
        if rows and self._is_closed is None and self._show is None:
            targets = []
            for row in rows:
                condition = pol.parse_condition(str(row.get("notes") or ""))
                if condition is not None and condition.kind == "closed":
                    targets.append(condition.arg)
                # Prose gates ride the same batch (aegis-152): no per-item reads.
                if condition is None or condition.kind == "date":
                    targets.extend(pol.prose_gate_targets(str(row.get("notes") or "")))
            targets = list(dict.fromkeys(targets))
            if targets:
                try:
                    reader = getattr(backend(), "closed_many", None)
                    answer = reader(targets) if callable(reader) else None
                    if answer is not None:
                        answers = answer.exact()
                        if not isinstance(answers, dict) or any(
                                value is not None and type(value) is not bool
                                for value in answers.values()):
                            raise ValueError("invalid condition batch verdicts")
                        # Fill every requested key, including UNKNOWN. Never
                        # turn a failed native batch into individual retries.
                        cache.update({target: answers.get(target) for target in targets})
                except Exception as e:
                    self._log(f"deferral-sweep: condition batch unreadable ({e!r}); retry next pass")
                    cache.update(dict.fromkeys(targets))
        ruling_budget = 12
        def ruling_reader(condition, waiting):
            nonlocal ruling_budget
            from .resume_rulings import BUDGET_DEFERRED, evaluate
            if ruling_budget <= 0:
                return None, BUDGET_DEFERRED
            ruling_budget -= 1
            return evaluate(condition.kind, condition.arg, waiting, now,
                show=show, comments=backend().ruling_comments, registry=self._reg)
        from .resume_forge_events import Reader as ForgeEventReader
        findings = pol.evaluate(rows, now, is_closed=is_closed, ruling_reader=ruling_reader,
                                forge_reader=ForgeEventReader(), root=self._root)
        fresh_forge_reader = ForgeEventReader()
        # Reserve a distinct bounded budget for fresh pre-write checks; consuming
        # the candidate budget must not starve every admitted release forever.
        ruling_budget = 12
        by_id = {r["id"]: r for r in rows if isinstance(r, dict) and r.get("id")}
        reports, retry, persistent_failures, binding_failures = [], set(), set(), set()
        budget = pol.RetryBudget(self._root)
        def failed(finding):
            if finding.read_deferred:
                # No read was admitted (or the bounded inventory was unfinished).
                # Keep UNKNOWN and every existing failure count, without
                # pretending capacity exhaustion was a third transport failure.
                retry.add(finding.bead)
                if finding.bead in budget.previous:
                    budget.current[finding.bead] = budget.previous[finding.bead]
                self._log(f"deferral-sweep: {finding.bead} observation budget deferred; retains hold")
                return
            if budget.failed(finding.bead):
                persistent_failures.add(finding.bead)
                from dataclasses import replace
                reports.append(replace(finding, met=False, read_error=False,
                    untestable="read/release failed for 3 consecutive scheduled passes"
                        + (f" [{finding.condition.render()}]" if finding.condition else "")
                        + "; inspect deferral-sweep logs"))
            else:
                retry.add(finding.bead)
            if finding.condition and finding.condition.kind in ('ruling', 'activation'):
                # Only finite reader stage codes, never raw comments,
                # exception text, transport bodies or headers.
                reason = re.search(r'reason=(binding|target|registry|comments|markers)\)',
                                   finding.untestable or '')
                code = reason.group(1) if reason else 'unknown'
                if code == 'binding':
                    binding_failures.add(finding.bead)
                self._log(f"deferral-sweep: {finding.bead} typed evidence UNKNOWN reason={code}")
            self._log(f"deferral-sweep: {finding.bead} read/release retry pending")

        if store_error:
            # A blind whole-store pass proves no existing failure recovered.
            budget.current.update(budget.previous)
            retry.update(pol.Reported(self._root)._load())
            findings.append(pol.Finding(bead="tracker-store", read_error=True))
        from .deferral_pacing import OwnerPacing
        pacing = OwnerPacing(self._root)
        for finding in findings:
            if finding.read_error:
                failed(finding)
                continue
            row = by_id[finding.bead]
            if finding.prose_gate:
                reports.append(finding)  # report-only: never a release candidate
                continue
            if (finding.condition and finding.condition.testable()
                    and not finding.met and not finding.untestable):
                if not finding.lapsed_at:
                    continue
            stamp = pol.parse_stamp(row.get("defer_until"))
            if stamp is not None and stamp > now and not finding.untestable and not finding.met:
                continue  # neither the event nor its backstop is ready
            # A met event may notify its owner before the backstop. The separate
            # can_release check still retains future dates and judgement gates.
            if pacing.deliberately_stopped(row.get('assignee')):
                # Preserve custody until the administrator receives the batch.
                # Releasing first clears the owner and bypasses this route.
                reports.append(finding)
                continue
            if not pol.can_release(row, finding, now):
                reports.append(finding)
                continue
            try:
                # The list is only a candidate set. Re-read the complete bead
                # (including dependencies) and its condition before mutation.
                detail = show(finding.bead)
                if not eligible([detail], root=self._root, log=self._log):
                    continue
                if (detail.get("status") not in ("open", "deferred")
                        or (detail.get("status") == "open" and not detail.get("defer_until"))):
                    continue
                cache.clear()
                fresh = pol.evaluate([detail], now, is_closed=is_closed, ruling_reader=ruling_reader,
                                     forge_reader=fresh_forge_reader, root=self._root)
                if not fresh:
                    continue  # re-deferred, closed or already released
                current = fresh[0]
                if (current.condition and current.condition.testable()
                        and not current.met and not current.untestable):
                    continue  # the condition changed to a known unmet gate
                if current.read_error:
                    failed(current)
                    continue
                if not pol.can_release(detail, current, now):
                    # A complete fresh read found a judgement gate. Retrying
                    # that fact would strand it just as surely as an error.
                    stamp = pol.parse_stamp(detail.get("defer_until"))
                    if current.untestable or stamp is None or stamp <= now:
                        reports.append(current)
                    continue
                release = self._release or backend().undefer
                release(finding.bead)
                after = show(finding.bead)
                if (after.get("status") != "open" or after.get("defer_until")
                        or after.get("assignee")):
                    raise RuntimeError("release read-back still held")
                self._log(f"deferral-sweep: auto-undeferred {finding.bead}; verified open, unassigned, no defer_until")
            except Exception as e:
                # An indeterminate write is re-read next pass, never blindly
                # repeated. An already-open row is not a release candidate.
                failed(finding)
                self._log(f"deferral-sweep: {finding.bead} release/read failed ({e!r}); retry next pass")
        budget.save()
        if store_error:
            pacing.current.update(pacing.previous)

        recipient_snapshots = {}
        def live_owner(name):
            snapshot = {"live": False}
            recipient_snapshots[name] = snapshot
            try:
                card = self._reg.get(name)
                # A surviving shell is not a live runtime. Missing process
                # evidence retains the existing administrator route.
                snapshot.update(card_name=str(card.name)[:64], retired=bool(card.retired),
                                pane=str(card.pane or '')[:96])
                if card.name != name:
                    snapshot['reason'] = 'identity-mismatch'
                elif card.retired:
                    snapshot['reason'] = 'retired'
                elif not card.pane:
                    snapshot['reason'] = 'missing-pane'
                else:
                    snapshot['stopped'] = (Path(self._root) / "stopped" / f"{name}.json").exists()
                    if snapshot['stopped']:
                        snapshot['reason'] = 'stopped'
                    else:
                        snapshot['pane_exists'] = bool(self._panes.exists(card.pane))
                        if not snapshot['pane_exists']:
                            snapshot['reason'] = 'pane-absent'
                        else:
                            runtime = harness_mod.running_name(self._panes.cmdline(card.pane))
                            snapshot['runtime'] = str(runtime or '')[:32]
                            snapshot['live'] = bool(runtime)
                            snapshot['reason'] = 'live' if runtime else 'no-runtime'
                return snapshot['live']
            except Exception as error:
                snapshot.update(reason='probe-error', exception_type=type(error).__name__[:64])
                return False

        lead_snapshot = {}
        def lead_for(name):
            try:
                card = self._reg.get(name)
                lead_snapshot['reports_to'] = str(card.reports_to or '')[:64]
                lead = self._reg.get(card.reports_to)
                lead_snapshot.update(name=str(lead.name)[:64], role=str(lead.role)[:32],
                                     reason='ineligible')
                if card.name == name and lead.name == card.reports_to and lead.role == 'lead':
                    lead_snapshot['reason'] = 'eligible'
                    return lead.name
            except Exception as error:
                lead_snapshot.update(reason='lookup-error', exception_type=type(error).__name__[:64])
            return None

        # Fixed fields only: no raw notes, exception messages, or message bodies.
        # This is the observed source-file identity, not proof that a process
        # imported those same bytes before an on-disk update.
        import hashlib
        import json
        try:
            source_sha = hashlib.sha256(b''.join(
                (Path(__file__).with_name(name)).read_bytes()
                for name in ('notify.py', 'deferral_pacing.py', 'deferral_stopped.py'))).hexdigest()
        except OSError:
            source_sha = 'UNKNOWN'  # telemetry cannot prevent an urgent delivery
        routes = {}
        def log_route(finding, reason, recipient, outcome, digest=None):
            self._log('deferral-route: ' + json.dumps({
                'item': finding.bead[:96], 'state_key': finding.key(),
                'reason': reason, 'recipient': str(recipient or '')[:64],
                'outcome': outcome, 'digest': digest,
                'source_sha256': source_sha}, sort_keys=True))

        routed = []
        for finding in reports:
            row = by_id.get(finding.bead)
            kind = finding.condition.kind if finding.condition else None
            if finding.bead in binding_failures:
                reason = 'binding-failure'
            elif (finding.read_error or finding.bead == 'tracker-store'
                    or finding.bead in persistent_failures):
                reason = 'urgent-read-error'
            elif kind in ('ruling', 'activation'):
                reason = 'authority-' + kind
            elif row and (finding.lapsed_at or finding.met or finding.prose_gate):
                recipient_snapshots.clear()
                lead_snapshot.clear()
                delivery_errors.clear()
                def observe_recipient(event):
                    # Capture the decision now: mutable delivery custody cannot
                    # reconstruct why an earlier administrator fallback occurred.
                    recipient = event['recipient']
                    exception_type = event['exception_type'] or delivery_errors.get(recipient)
                    outcome = event['outcome']
                    if outcome == 'send-unconfirmed' and exception_type:
                        outcome = 'send-failure'
                    self._log('deferral-recipient: ' + json.dumps({
                        'item': finding.bead[:96], 'state_key': finding.key(),
                        'assignee': str(row.get('assignee') or '')[:64],
                        'recipient': str(recipient or '')[:64],
                        'role': event['role'], 'outcome': outcome,
                        'exception_type': exception_type,
                        'snapshot': recipient_snapshots.get(recipient, {}),
                        'lead_lookup': lead_snapshot,
                        'observed_at': datetime.now(timezone.utc).isoformat(),
                        'source_sha256': source_sha}, sort_keys=True))
                recipient, reason, outcome = pacing.route(
                    row, finding, live_owner, deliver_backstop, lead_for,
                    observe=observe_recipient)
                if recipient:
                    if outcome == 'delivered':
                        log_route(finding, reason, recipient, outcome)
                    self._log(f"deferral-sweep: OWNER-PACING {finding.bead}; no admin ruling")
                    continue
            else:
                # Existing unsupported/malformed findings remain errors, not
                # ordinary gate transitions that can earn a quiet owner route.
                reason = 'urgent-read-error'
            routes[finding.bead] = reason
            routed.append(finding)
        pacing.save(preserve=retry)
        reports = routed
        findings = reports
        seen = pol.Reported(self._root)
        fresh = seen.unreported(findings)
        from .notification_risk import deferred_risk, interrupts
        import hashlib
        import json
        from .files import write_json_atomic

        # Deliberate stops are one administrator interruption per owner, even
        # for routine P2+ waits. A stopped owner's backlog is not their lead's
        # new plate. Keep failed batches pending independently of other owners.
        from . import deferral_stopped
        stopped_groups = {}
        for finding in findings:
            owner = by_id.get(finding.bead, {}).get('assignee')
            if pacing.deliberately_stopped(owner):
                stopped_groups.setdefault(owner, []).append(finding)
        stopped_ids = {f.bead for group in stopped_groups.values() for f in group}
        stopped_pending, stopped_delivered = set(), []
        stopped_path = Path(self._root) / 'notify' / 'deferral-stopped-owners.json'
        details = {owner: deferral_stopped.inventory(group)
                   for owner, group in stopped_groups.items()}
        inventory_ready = True
        try:
            write_json_atomic(stopped_path, details)
        except OSError as error:
            inventory_ready = False
            self._log(f'deferral-sweep: stopped-owner inventory UNKNOWN ({type(error).__name__})')
        fresh_ids = {f.bead for f in fresh}
        for owner, group in sorted(stopped_groups.items()):
            changed = [f for f in group if f.bead in fresh_ids]
            if not changed:
                continue
            text = deferral_stopped.report(owner, details[owner], stopped_path)
            digest = hashlib.sha256(text.encode()).hexdigest()
            recipient = None
            if inventory_ready:
                try:
                    recipient = self._push(self._reg, self._panes, text)
                except Exception as error:
                    self._log(f'deferral-sweep: stopped-owner delivery UNKNOWN ({type(error).__name__})')
            if recipient is None:
                stopped_pending.update(f.bead for f in changed)
                for finding in changed:
                    log_route(finding, routes[finding.bead], None, 'pending', digest)
            else:
                stopped_delivered.extend(f.bead for f in changed)
                for finding in changed:
                    log_route(finding, routes[finding.bead], recipient, 'delivered', digest)
                self._log(f'deferral-sweep: ADMIN-DIGEST delivered owner={owner} '
                          f'count={len(group)} digest={digest}')

        def is_loud(finding):
            risk = (3 if finding.read_error or finding.bead == "tracker-store"
                    or finding.bead in persistent_failures
                    else deferred_risk(finding.priority))
            return interrupts(failure=True, risk=risk)

        loud = [finding for finding in fresh if finding.bead not in stopped_ids and is_loud(finding)]
        quiet = [finding for finding in fresh if finding.bead not in stopped_ids and not is_loud(finding)]
        if quiet:
            self._log("deferral log: " + "\n".join(pol.report(quiet)))
        summary_path = Path(self._root) / "notify" / "deferral-summary.json"
        try:
            summary = json.loads(summary_path.read_text())
            previous_summary = summary.get("digest") if isinstance(summary, dict) else None
        except (OSError, ValueError):
            previous_summary = None
        if loud:
            text = "\n".join(pol.report(loud))
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest == previous_summary:
                # A changed/reset finding ledger can still render the identical
                # delivered summary. Record its state, without another LLM turn.
                self._log("deferral-sweep: identical delivered summary suppressed")
                for finding in loud:
                    log_route(finding, routes[finding.bead], None, 'suppressed', digest)
                loud = []
            else:
                # Failed delivery consumes neither the summary nor finding state.
                recipient = self._push(self._reg, self._panes, text)
                if recipient is None:
                    for finding in loud:
                        log_route(finding, routes[finding.bead], None, 'pending', digest)
                    seen.record([f for f in findings if f not in loud and f.bead not in stopped_pending],
                                preserve=retry | {f.bead for f in loud} | stopped_pending)
                    self._log("deferral-sweep: no admin pane — failures remain pending; "
                              "routine findings recorded in the log")
                    return list(dict.fromkeys(backstop_reported + stopped_delivered))
                # Count actual administrator digests in the tend journal,
                # separately from quiet reports and owner-only reminders.
                self._log(f"deferral-sweep: ADMIN-DIGEST delivered count={len(loud)} digest={digest}")
                for finding in loud:
                    log_route(finding, routes[finding.bead], recipient, 'delivered', digest)
                write_json_atomic(summary_path, {"digest": digest})
        elif not any(is_loud(f) for f in findings) and not retry and not store_error:
            # Quiet findings do not prevent a positively read urgent resolution
            # from permitting a future genuine recurrence.
            write_json_atomic(summary_path, {})
        # Record the FULL current state, not just what was pushed: a bead that
        # stopped being lapsed must drop out of the ledger so it can report again
        # if it lapses anew.
        seen.record([f for f in findings if f.bead not in stopped_pending],
                    preserve=retry | stopped_pending)
        return list(dict.fromkeys(backstop_reported + stopped_delivered + [f.bead for f in loud]))


class BlockedStaleAlerter:
    """RE-SURFACE beads that have been BLOCKED long enough to be forgotten.

    It classifies from dependency STATUS, not the two refuted proxies:

      * a decision LABEL — 0 of 16 blocked beads carry one, INCLUDING the
        seventeen-day P1 security specimen. A label-gated alerter is inert.
      * `dependency_count` — it counts CLOSED dependencies. One blocked bead's
        only dependency had closed weeks earlier; nothing held it, and it would
        have been classified "blocked on work" and stayed silent.

    A bead with at least one open `blocks` dependency is BLOCKED-ON-WORK. With
    no open issue blocker it is BLOCKED-ON-HUMAN: only a person can clear or
    correct the status. This includes the sharp all-dependencies-closed case;
    dependency count must never silence it.

    The gap this closes: a bead blocked on a human is not waiting, it is
    STOPPED. Nothing in this system asked a person a second time, so
    "blocked on <human>" was operationally identical to "abandoned" — while the
    bead's own status made it look handled. Seventeen days on a P1 security bead
    is the specimen.

    Deliberately NOT tied to plates or agents. The previous fix took blocked
    beads OFF plates, which was right and which also removed the last thing that
    touched them at all. Visibility has to come from somewhere that looks at the
    STORE, not at who happens to hold the bead.

    FAIL OPEN, like every alerter here: any error (bd, registry, tmux) pushes
    nothing and returns []. A broken re-surfacer must never break a tend pass.
    """

    def __init__(self, root, reg, panes, *, push=push_to_admin,
                 bd_blocked=None, bd_show=None, now=None, log=None):
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self.path = Path(root) / "notify" / "blocked_stale.json"
        self._reg = reg
        self._panes = panes
        self._push = push
        self._bd_blocked = bd_blocked
        self._bd_show = bd_show
        self._now = now
        self._log = log or (lambda msg: None)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, ledger: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, ledger)

    def sweep(self) -> list[str]:
        """One pass. Returns the bead ids actually re-surfaced (usually none)."""
        from .inbox import is_blocked, is_decision
        from .feed_check import bd_cwd
        try:
            cwd = bd_cwd(self._reg) if self._bd_blocked is None else None
            rows, show = _blocked_snapshot(self._root, self._reg, cwd,
                                           self._bd_blocked, self._bd_show)
        except Exception as e:
            self._log(f"blocked-stale: could not read the store ({e!r})")
            return []

        now = self._now() if callable(self._now) else self._now
        if now is None:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).timestamp()

        ledger = self._load()
        live = set()
        due = []
        for r in rows or []:
            bid = r.get("id")
            if not bid or not is_blocked(r.get("status")):
                continue
            live.add(bid)
            age = _bead_age_days(r, now)
            if age is None or age < BLOCKED_MIN_AGE_DAYS:
                continue
            last = ledger.get(bid)
            decision_hold = is_decision(r.get("labels"))
            verified_at = r.get("updated_at") or r.get("created_at") or "unknown"
            if decision_hold:
                # A decision label is a standing acknowledgement, not another
                # forgotten block. Report it once per bead revision; repeating
                # the same escalation every day only forces the coordinator to
                # re-read the same decision history (aegis-y4so3).
                if (isinstance(last, dict)
                        and last.get("kind") == "decision-hold"
                        and last.get("verified_at") == verified_at):
                    continue
            elif (isinstance(last, (int, float))
                  and (now - last) < BLOCKED_RENOTIFY_DAYS * 86400):
                continue                            # already nudged this cadence
            try:
                detail = show(bid)
            except Exception as e:
                self._log(f"blocked-stale: could not inspect {bid} ({e!r})")
                continue
            kind, blockers = _blocked_kind(detail)
            if kind == "unknown":
                # Not "no blocker": the gate ledger could not be read exactly.
                self._log(f"blocked-stale: {bid} blocker set UNKNOWN (gate "
                          f"ledger not exact); not paged as unblocked")
                continue
            if kind == "gate":
                # An active gate names who holds it and when it is rechecked;
                # it lapses on its own and this alarm sees it again then.
                continue
            due.append((bid, r, age, kind, blockers))

        # Re-arm: a bead that is no longer blocked-on-human is forgotten, so if it
        # returns to that state it alerts again rather than staying suppressed by
        # a stale entry.
        for bid in [b for b in ledger if b not in live]:
            del ledger[bid]

        surfaced = []
        # PRIORITY FIRST, THEN AGE — and this was WRONG on the first deploy, caught
        # only by watching a real pass. Sorted on age alone, the live store put
        # four 36-40d P2s ahead of the 17-day P1 SECURITY bead this whole feature
        # exists for; it came SIXTH and was held back by the per-pass cap. An
        # alarm whose ordering buries its own headline case is not an alarm.
        # Missing/unparseable priority sorts LAST rather than first: an unknown
        # is not an emergency, and treating it as one would let a malformed row
        # displace a real P1.
        def _rank(item):
            _bid, row, age, _kind, _blockers = item
            try:
                prio = int(row.get("priority"))
            except (TypeError, ValueError):
                prio = 99
            return (prio, -age)
        due.sort(key=_rank)
        held_back = max(0, len(due) - BLOCKED_MAX_PER_PASS)
        for i, (bid, r, age, kind, blockers) in enumerate(due[:BLOCKED_MAX_PER_PASS]):
            who = (r.get("assignee") or "").split("/")[-1] or "nobody"
            decision_hold = is_decision(r.get("labels"))
            verified_at = r.get("updated_at") or r.get("created_at") or "unknown"
            if decision_hold:
                classification = ("DELIBERATE HOLD: decision label present; "
                                  f"verified at {verified_at}. This standing "
                                  "notice repeats only when the item changes.")
            elif kind == "work":
                classification = (f"BLOCKED-ON-WORK: open issue blocker(s) "
                                  f"{', '.join(blockers)}. Chase that work; do "
                                  f"not re-ask a human for the blocked item.")
            else:
                classification = ("BLOCKED-ON-HUMAN: no open issue blocker "
                                  "exists. A person must clear/correct the status "
                                  "or supply the external decision/action.")
            heading = ("BLOCKED deliberate hold" if decision_hold
                       else "⚠ BLOCKED and going stale")
            msg = (f"{heading}: {bid} "
                   f"(p{r.get('priority')}, assignee {who}) — created "
                   f"{age:.0f}d ago, still blocked. {(r.get('title') or '')[:90]}. "
                   f"{classification} "
                   f"BLOCKED is invisible everywhere else — off the ready pool, off the "
                   f"Rule Zero sweep, off every capacity report — so it is STOPPED, "
                   f"not waiting. "
                   f"(age is created_at, an UPPER bound — sd records no "
                   f"blocked-at timestamp.)")
            if held_back and i == min(BLOCKED_MAX_PER_PASS, len(due)) - 1:
                msg += (f" [+{held_back} more aged blocked item(s) held back this "
                        f"pass to avoid a wall; they surface on following passes.]")
            if self._push(self._reg, self._panes, msg):
                ledger[bid] = ({"kind": "decision-hold", "verified_at": verified_at}
                               if decision_hold else now)
                surfaced.append(bid)
            else:
                self._log(f"blocked-stale: {bid} is stale but the push to the "
                          f"administrator did not land — NOT ledgered, so it "
                          f"retries next pass")

        self._save(ledger)
        return surfaced


class BlockedMisstatusAlerter:
    """Report BLOCKED beads whose issue blockers are all CLOSED.

    This is intentionally separate from BlockedStaleAlerter. Age means "chase
    the still-real blocker"; this condition means "clear the stale status" and
    is actionable immediately. Combining their messages would erase that
    distinction and make a freshly mis-statused P1 wait three days for an age
    threshold even though no dependency holds it.

    A blocked bead with NO issue dependencies is not classified. Its reason may
    live in prose or in an external dependency the issue view cannot enumerate;
    treating absence as all-closed is the false-clear direction.
    """

    def __init__(self, root, reg, panes, *, push=None,
                 bd_blocked=None, bd_show=None, now=None, log=None, seen=None):
        self._root = root          # aegis-mxgzh: the sweeps need it to resolve the br backend
        self.path = Path(root) / "notify" / "blocked_misstatus.json"
        # aegis-sfpfwf: beads the unblocked-event consumer has a firing for. A
        # mis-statused bead NOT in it means chaski never emitted: say so.
        self._seen = seen
        self._reg = reg
        self._panes = panes
        self._push = push
        self._bd_blocked = bd_blocked
        self._bd_show = bd_show
        self._now = now
        self._log = log or (lambda msg: None)

    def _receipt_state(self, receipt):
        # Custody updates this one file atomically, including when idle
        # recovery finishes between sweeps. Never match by queue preview.
        if not isinstance(receipt, str) or not re.fullmatch(r"send-[0-9a-f]{32}", receipt):
            return "unknown"
        path = Path(self._root) / "delivery" / f"{receipt}.json"
        try:
            if (path.parent.is_symlink() or path.is_symlink()
                    or path.stat().st_uid != os.getuid()):
                return "unknown"
            row = json.loads(path.read_text())
        except (OSError, ValueError):
            return "unknown"
        if isinstance(row, dict) and row.get("id") == receipt:
            return row.get("state")
        return "unknown"

    def sweep(self) -> list[str]:
        from .feed_check import bd_cwd
        from .files import write_json_atomic
        from .inbox import is_blocked
        # A fully injected reader is hermetic and has no registry/cwd at all in
        # tests. Resolve the production cwd only when a production reader needs
        # it; otherwise a diagnostic dependency outside the data path can make
        # a complete fixture look unreadable.
        cwd = (bd_cwd(self._reg)
               if self._bd_blocked is None or self._bd_show is None else None)
        try:
            rows, show = _blocked_snapshot(self._root, self._reg, cwd,
                                           self._bd_blocked, self._bd_show)
        except Exception as e:
            self._log(f"blocked-misstatus: could not read blocked items ({e!r})")
            return []

        try:
            ledger = json.loads(self.path.read_text())
        except (OSError, ValueError):
            ledger = {}
        now = self._now() if callable(self._now) else self._now
        if now is None:
            import time
            now = time.time()

        live, due = set(), []
        for row in rows or []:
            bid = row.get("id")
            if not bid or not is_blocked(row.get("status")):
                continue
            try:
                detail = show(bid)
            except Exception as e:
                # UNKNOWN is not "no longer mis-statused": keep its ledger
                # entry so an unreadable dependency cannot re-arm a fresh alert.
                live.add(bid)
                self._log(f"blocked-misstatus: could not inspect {bid} ({e!r})")
                continue
            deps = [d for d in (detail.get("dependencies") or [])
                    if d.get("dependency_type") == "blocks"]
            # Non-empty is load-bearing: all([]) is True in Python and exactly
            # wrong operationally for prose/external blocks.
            if not deps or not all((d.get("status") or "") == "closed" for d in deps):
                continue
            live.add(bid)
            gate_kind, _ = _blocked_kind(detail)
            if gate_kind == "unknown":
                self._log(f"blocked-misstatus: {bid} blocker set UNKNOWN (gate "
                          f"ledger not exact); not reported as unblocked")
                continue
            if gate_kind == "gate":
                continue    # an active gate holds it; the status is correct
            ids = sorted(d.get("id", "?") for d in deps)
            due.append((bid, row, ids))

        # Eligibility controls the daily reminder, but a send can outlive
        # eligibility. Keep independent receipts even if the blockers change
        # and then change back before either send finishes.
        current = {bid: json.dumps(ids) for bid, _, ids in due}
        for bid, entries in list(ledger.items()):
            if isinstance(entries, (int, float)):
                # Honor existing daily timestamps through their first expiry.
                if bid not in live or now - entries >= 86400:
                    del ledger[bid]
                continue
            for key, value in list(entries.items()):
                if isinstance(value, (int, float)):
                    if bid not in live or now - value >= 86400:
                        del entries[key]
                elif key != current.get(bid):
                    state = self._receipt_state(value)
                    if state == "delivered" and bid in live:
                        # An unreadable inspection cannot verify a current alert,
                        # but delivery still starts the original facts' cooldown.
                        entries[key] = now
                    elif state not in ("queued", "deferred"):
                        del entries[key]
            if not entries:
                del ledger[bid]

        surfaced = []
        for bid, row, deps in due:
            entries = ledger.setdefault(bid, {})
            if isinstance(entries, (int, float)):
                continue
            key = current[bid]
            last = entries.get(key)
            if isinstance(last, (int, float)):
                continue
            if last is not None:
                state = self._receipt_state(last)
                if state in ("queued", "deferred"):
                    continue
                if state == "delivered":
                    entries[key] = now
                    surfaced.append(bid)
                    continue
                from .delivery import TERMINAL
                if state not in TERMINAL and state != "cleared":
                    self._log(f"blocked-misstatus: {bid} delivery UNKNOWN")
                del entries[key]
            msg = (f"⚠ MIS-STATUSED BLOCKED item: {bid} has dependencies and "
                   f"EVERY one is closed ({', '.join(deps)}). It is unblocked "
                   f"in fact but blocked on paper, so br ready and every feed "
                   f"path hide it. Clear/correct the status; do not chase a "
                   f"blocker that no longer exists. {(row.get('title') or '')[:90]}")
            if self._seen is not None:
                try:
                    missed = bid not in self._seen()
                except Exception:
                    missed = False
                if missed:
                    msg += (" EVENT MISSED: chaski emitted no workitem-unblocked for "
                            "it, so the event path did not correct it. Check the emitter.")
            pending = []
            sent = (push_to_role(self._reg, self._panes, msg, role="administrator",
                                 pending=pending) if self._push is None
                    else self._push(self._reg, self._panes, msg))
            if sent:
                entries[key] = now
                surfaced.append(bid)
            elif pending:
                entries[key] = pending[0]
                self._log(f"blocked-misstatus: {bid} delivery pending")
            else:
                if not entries:
                    del ledger[bid]
                self._log(f"blocked-misstatus: {bid} push did not land — not ledgered")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, ledger)
        return surfaced


AUTO_CYCLE_ENV = "SHANTY_AUTO_CYCLE"

# Harnesses whose ready UI prints a background-shell count WHENEVER one exists,
# so an absent count on an idle ready pane positively means zero. Measured on
# live Claude panes: agents with no shells show no count, agents with shells show
# "N shells". Codex is NOT here: a live background terminal there reads
# "Waiting for background terminal", which carries no count (aegis-zl7jwm review).
_SHELL_COUNT_COMPLETE = frozenset({"claude"})
_BACKGROUND_TERMINAL = re.compile(r"background terminal", re.IGNORECASE)


def _visible_shell_block(plain: str) -> str:
    n = triage_mod.running_shells(plain)
    if n:
        return f"{n} background shell(s) still running"
    if _BACKGROUND_TERMINAL.search(triage_mod._tail(plain)):
        return "a background terminal is still running"
    return ""


def unattended_shell_block(plain: str, harness_name: "str | None", *, agent="", root=None,
                           process_shells=None) -> str:
    """An unattended cycle needs fresh runtime-owned zero on Codex.

    `process_shells` (optional, zero-arg -> int | None) reads Claude's shell
    count from the process tree (claude_shells). It is consulted only when the
    footer is truncated, so a narrow pane no longer refuses forever; None from
    it still refuses."""
    if visible := _visible_shell_block(plain):
        return visible
    if harness_name == "codex":
        from . import codex_shells
        count = codex_shells.count(agent, root)
        if type(count) is int and count >= 0:
            return f"{count} background terminal(s) still running" if count else ""
        return "background shells cannot be read on the codex harness, so zero is not visible"
    n = triage_mod.running_shells(plain)
    if n is None and harness_name in _SHELL_COUNT_COMPLETE:
        footer = triage_mod._tail(plain).splitlines()
        if footer and footer[-1].rstrip().endswith(("…", "...")):
            counted = process_shells() if process_shells is not None else None
            if type(counted) is int and counted >= 0:
                return f"{counted} background shell(s) still running" if counted else ""
            return "background shells cannot be read from a truncated footer, so zero is not visible"
    if n is None and (harness_name or "") not in _SHELL_COUNT_COMPLETE:
        return (f"background shells cannot be read on the "
                f"{harness_name or 'unknown'} harness, so zero is not visible")
    return ""


def auto_cycle_enabled() -> bool:
    """On unless $SHANTY_AUTO_CYCLE says 0/off/false/no (aegis-zl7jwm)."""
    return os.environ.get(AUTO_CYCLE_ENV, "").strip().lower() not in (
        "0", "off", "false", "no")


def _checkpoint_nudge(bead: str, since: str) -> str:
    return (f"You are past the cycle line. tend will cycle you at your next idle "
            f"turn once a checkpoint is on {bead} (any comment you write there "
            f"after {since}): state, landed-vs-local, exact next step. Write it "
            f"now with `st work item comment {bead} --file <notes>`, then stop.")


class AutoCycler:
    """PERFORM the cycle the CycleDriver only asks for (aegis-zl7jwm).

    Operator 2026-10-07: "actually cycle agents when context is deep." The prompt
    alone left four agents past the 400k line with nothing acting on it, and a
    deep turn costs about 3x a fresh one. The deep agent is the one least able to
    notice it should cycle, so the prompt is not enough on its own.

    The old rule against auto-cycling existed because a cycle destroys whatever
    is not saved. This keeps that guarantee and makes it STRICTER than the manual
    gate. A cycle is requested only when ALL of these hold:

      * the pane reads SATURATED: idle, input box empty, MEASURED past the line.
        A busy pane never qualifies, so this only ever acts at a turn boundary;
      * the agent has been prompted, and the prompt was at least one sweep ago,
        so the agent has had a turn to answer it;
      * the agent wrote a comment on its plate bead AFTER that prompt. The manual
        gate accepts anything since launch, which a 640k session always has.

    No checkpoint means one nudge per episode naming the bead, never a silent
    skip. Cannot-tell (no plate, unreadable comments) never cycles; it is logged.
    The request this mints is served by tend's existing cycle-requests sweep, so
    the tree guard, durable gate, plan and verification all still apply.

    The episode re-arms only on a MEASURED depth below the line, the CycleDriver
    rule. A pending auto request is withdrawn at that point too, so an agent that
    cycled itself is not cycled a second time.
    """

    def __init__(self, root, panes, *, anchor, comments, requests, push,
                 reg=None, log=None, now=None, harness=None):
        self._root = root
        self.path = Path(root) / "notify" / "auto-cycle.json"
        self._prompted = Path(root) / "notify" / "cycling.json"   # CycleDriver's
        self._panes = panes
        self._anchor = anchor          # agent -> plate bead id, "" when none
        self._comments = comments      # bead -> list of comment dicts (raises on error)
        self._requests = requests      # cycle.Requests
        self._push = push              # (reg, panes, agent, msg) -> target | None
        self._reg = reg
        self._log = log or (lambda msg: None)
        self._now = now or time.time
        # card -> harness name; the default reads the card's declared harness.
        self._harness = harness or (lambda card: harness_mod.name_for(card, root))
        self._agents = []

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, data)

    def _shell_block(self, agent: str) -> str:
        """Re-read the pane and ask unattended_shell_block. Unreadable refuses."""
        try:
            card = next(c for c in self._agents if c.name == agent)
            plain = triage_mod.strip_attrs(self._panes.capture(card.pane, attrs=True))
            from . import claude_shells
            return unattended_shell_block(
                plain, self._harness(card), agent=card.name, root=self._root,
                process_shells=claude_shells.counter(self._panes, card.pane))
        except Exception as e:  # noqa: BLE001 — cannot tell is not clear
            return f"background shells unreadable ({e})"

    @staticmethod
    def _iso(t: float) -> str:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()

    def sweep(self, agents, runtime) -> list[str]:
        """One pass, AFTER the CycleDriver's. Returns the agents a cycle was
        REQUESTED for. Only an agent the CycleDriver ledger holds as "saturated"
        (prompted, and not dark) is eligible."""
        from . import cycle as cycle_mod
        try:
            prompted_ledger = json.loads(self._prompted.read_text())
        except (OSError, ValueError):
            prompted_ledger = {}
        self._agents = list(agents)
        states = agent_states(agents, self._panes, runtime)
        book = self._load()
        pending = self._requests.pending()
        requested = []
        now = self._now()

        for agent in list(book):
            read = states.get(agent)
            if read is None or read.depth_k is None:
                continue                       # cannot tell: keep the episode
            if read.depth_k < triage_mod.CYCLE_THRESHOLD_K:
                del book[agent]
                if (pending.get(agent, {}).get("auto")
                        and not pending[agent].get("runtime_update")
                        and not pending[agent].get("settings_stale")):
                    self._requests.clear(agent)
                    self._log(f"auto-cycle: {agent} is back under the line at "
                              f"{int(read.depth_k)}k; withdrew its auto request")

        for agent, read in sorted(states.items()):
            if read.state != triage_mod.SATURATED:
                continue
            block = self._shell_block(agent)
            if block:
                # A build or a watch still running in the background dies with
                # the session. Wait for it; the episode stays open.
                if book.get(agent, {}).get("noted") != block:
                    self._log(f"auto-cycle: {agent} is past the line but NOT "
                              f"cycled yet: {block}")
                    book.setdefault(agent, {"prompted_at": now, "nudged": False})
                    book[agent]["noted"] = block
                continue
            if prompted_ledger.get(agent) != "saturated":
                continue                       # not prompted yet, or dark
            entry = book.get(agent)
            if entry is None:
                # First sight after the prompt. Start the clock; act next sweep.
                book[agent] = {"prompted_at": now, "nudged": False}
                continue
            if agent in pending:
                continue                       # already requested; tend serves it
            try:
                bead = self._anchor(agent)
            except Exception as e:  # noqa: BLE001
                bead, why = "", f"plate unreadable ({e})"
            else:
                why = "no plate item to checkpoint onto"
            if not bead:
                if entry.get("noted") != why:
                    self._log(f"auto-cycle: {agent} is past the line but NOT "
                              f"cycled: {why}")
                    entry["noted"] = why
                continue
            since = self._iso(float(entry.get("prompted_at", now)))
            try:
                ok = cycle_mod.checkpoint_since(self._comments(bead), agent, since)
            except Exception as e:  # noqa: BLE001
                self._log(f"auto-cycle: {agent} NOT cycled: comments on {bead} "
                          f"unreadable ({e})")
                continue
            if ok:
                depth = int(read.depth_k)
                self._requests.request(
                    agent, f"auto-cycle at {depth}k, past the "
                           f"{int(triage_mod.CYCLE_THRESHOLD_K)}k line; checkpoint "
                           f"on {bead}", checkpoint_bead=bead, auto=True)
                requested.append(agent)
                self._log(f"auto-cycle: requested a cycle for {agent} at {depth}k "
                          f"(checkpoint on {bead} since {since})")
                continue
            if not entry.get("nudged"):
                if self._push(self._reg, self._panes, agent,
                              _checkpoint_nudge(bead, since)) is None:
                    continue                   # unreachable: retry next sweep
                entry["nudged"] = True
                self._log(f"auto-cycle: {agent} has no checkpoint on {bead} since "
                          f"the prompt; nudged it to write one")

        self._save(book)
        return requested
