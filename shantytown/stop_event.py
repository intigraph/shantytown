"""stop_event — the hook entry. `python -m shantytown.stop_event send|drain`.

NOT an `st` subcommand (arnold's #6 ruling): `st agent stop` is taken and the twelve-
command surface is pinned + tested. This is PLUMBING the emitted Stop hook calls,
so the command-count test never sees it. Identity comes from $SHANTY_AGENT, which
the launcher (Runtime.start) already exports — the same identity `st prime` reads.

TWO MODES, the two halves of arnold's frame:

  send  — a non-root role, at ITS OWN stop, routes and PERSISTS its stop-event.
          route_stop(me) -> Routing(to, rose, reason); persist it. SURVIVAL: on
          the store before anyone reads it. Non-blocking, silent, exit 0. A worker
          is send-only; a lead also sends its own stop up to the admin.

  drain — a DESTINATION (lead/admin), at its own stop, DELIVERS: drain MY events
          and inject them into MY model via Claude Code's Stop-hook block protocol
          ({"decision":"block","reason":...}). reason reaches the MODEL;
          systemMessage would reach only the user's terminal, so it is never used
          here (arnold's rail 2). drain is BLOCK-ONCE (the store marks delivered),
          so a later stop with nothing new prints nothing and the destination
          idles instead of wedging.

A STOP EVENT IS A TURN BOUNDARY, NOT AN IDLE AGENT (aegis-w9z1). Claude Code's
Stop hook fires at the end of every TURN. So `send` cannot know whether the agent
it names is finished or merely between thoughts, and it must not pretend: the
only pane it could inspect is its own, from inside its own blocking hook, and any
verdict it stamped would be stale before anyone read it. So the two halves split
the question by WHO CAN ANSWER IT:

  send  records only what is true at emit — ts, and the item it held (with its
        status), so the destination need not go re-read the tracker per agent.
  drain answers "is this agent free RIGHT NOW" itself, against a live pane, at the
        moment the decision is made. An agent still mid-flight is DEFERRED (not
        delivered, not marked) — so a turn boundary no longer wakes the root of
        the tier, and the event is still waiting when that agent really does stop.

The measurement that forced this: sattler was handed "tim stopped / kelly stopped
/ kelly stopped", opened the panes, and found both agents working (kelly's two
events were one continuous stretch of work). Trusting the event name would have
re-dispatched over live agents; distrusting it made the event worthless, since
the safe read was to scrape every pane by hand. drain now does that scrape.
"""
from __future__ import annotations

from .query_identity import declared_command
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from functools import cache
from pathlib import Path

from .tmux import SHELL_COMMANDS, shell_foreground
from . import triage
from . import workflow
from .answer import CouldNotLook, PartialAnswer
from .deployment import deployment_default, resolve_root
from .events import FilesEvents, StopEvent, warn_delivery
from .inbox import is_deploy_operation, is_anchor, is_decision, is_board_message, is_receipt, is_unfeedable, item_type
from .ask_visibility import is_ask
from .files import FilesRegistry, FilesTracker, plate as files_plate
from .policy import NullRanker, PolicyRanker
from .protocols import RankUnavailable
from .runtime import ClaudeRuntime, live_wiring
from .stopped import FilesStops
from . import handoff_text
from . import job_first
from .tier import STARTUP_REASONS, LeadStatus, Reason, deployment_catalog, is_governance, route_stop
from .triage import running_shells, context_tokens_k, CYCLE_THRESHOLD_K
from .tmux import Tmux, declared_socket


# An active Codex anchor needs a continuation prompt, but that same prompt is
# emitted from every Stop hook.  Without a rate limit a standing drain anchor
# turns ordinary turn boundaries into coordinator churn (six stops in 70s,
# aegis-nvz3s).  The first prompt is always immediate; subsequent prompts for
# the same (anchor, item revision) back off exponentially. A changed item
# may carry a new ruling or evidence and must resume immediately. The existing
# owner projection supplies the revision; no exact item read is added.
HAUL_RESUME_INITIAL_BACKOFF_S = 60.0
HAUL_RESUME_MAX_BACKOFF_S = 15 * 60.0


def _haul_resume_marker(root: Path, agent: str) -> Path:
    return Path(root) / "haul_resume" / f"{agent}.json"


def _allow_haul_resume(root: Path | None, agent: str, nid: str,
                       now: float | None = None, *, revision: int | None = None) -> bool:
    """Whether this active anchor may emit a continuation prompt now.

    The marker is advisory only: unreadable state, a failed write, or a test
    with no root all allow the prompt.  A limiter must never strand a Codex
    worker merely because its small local state file is unavailable.
    """
    if root is None or type(revision) is not int or revision < 1:
        return True
    try:
        d = json.loads(_haul_resume_marker(root, agent).read_text(encoding="utf-8"))
        if (d.get("anchor") != nid or type(d.get("revision")) is not int
                or d["revision"] != revision):
            return True
        last = float(d["at"])
        prompts = max(1, int(d.get("prompts", 1)))
        delay = min(HAUL_RESUME_INITIAL_BACKOFF_S * (2 ** (prompts - 1)),
                    HAUL_RESUME_MAX_BACKOFF_S)
        current = time.time() if now is None else now
        # A backwards or malformed clock is not evidence to suppress work.
        return current < last or current - last >= delay
    except FileNotFoundError:
        return True
    except Exception:                    # noqa: BLE001
        return True


def _mark_haul_resume(root: Path | None, agent: str, nid: str,
                      now: float | None = None, *, revision: int | None = None) -> None:
    """Best-effort record of an emitted resume prompt; never blocks the hook."""
    if root is None or type(revision) is not int or revision < 1:
        return
    try:
        p = _haul_resume_marker(root, agent)
        prompts = 1
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
            if (old.get("anchor") == nid and type(old.get("revision")) is int
                    and old["revision"] == revision):
                prompts = max(1, int(old.get("prompts", 1))) + 1
        except Exception:                # noqa: BLE001
            pass
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"anchor": nid, "revision": revision,
                                 "at": time.time() if now is None else now,
                                 "prompts": prompts}), encoding="utf-8")
    except Exception:                    # noqa: BLE001
        pass


def _haul_resume_waiting(root, agent, tracker):
    """Skip full active-item hydration only with a fresh matching revision."""
    reader = getattr(tracker, "haul_resume_revision", None)
    if root is None or not callable(reader):
        return False
    try:
        marker = json.loads(_haul_resume_marker(root, agent).read_text(encoding="utf-8"))
        anchor, revision = marker["anchor"], marker["revision"]
        if not isinstance(anchor, str) or type(revision) is not int or revision < 0:
            return False
        # A due prompt already needs the full readiness read. Do not pay for a
        # revision probe when it cannot save that read.
        if _allow_haul_resume(root, agent, anchor, revision=revision):
            return False
        current = reader(anchor)
        if type(current) is not int or current != revision:
            return False
        _ceiling_took_the_stop(root, agent, anchor)
        return True
    except Exception:  # Unreadable advisory state must not suppress continuation.
        return False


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


# A cannot-read of the lead's wiring is RE-PROBED before it is believed
# (aegis-jms5s8 item 2, approved by sattler). `live_wiring` returns None for two
# genuinely transient reasons — the tmux cmdline read came back empty, or the
# settings file could not be read at that instant — and a single sample of either
# raised a `lead-unreachable` rise on a healthy lead. Measured 2026-09-06: five
# such rises in one evening, malcolm -> wu, wu up and drain-carrying throughout.
#
# THIS DOES NOT WEAKEN THE FAIL-TOWARD-RISING RULE, and must not be read as doing
# so. A wiring read that is STILL unreadable after these attempts is a genuine
# cannot-tell and rises exactly as before (aegis-0v97: a live-but-deaf lead
# swallowing events silently is worse than a noisy rise). All this removes is the
# single-sample artefact — the case where one read failed and the next succeeds.
#
# Cost is paid ONLY on the failing path: a healthy lead reads once and returns.
_WIRING_ATTEMPTS = 3
_WIRING_RETRY_S = 0.15

def _lead_is_up(reg: FilesRegistry, panes) -> "callable":
    """route_stop asks 'is this lead reachable?' — and REACHABLE MEANS IT WILL
    DRAIN, not that something answers to its name (dearing, aegis-0v97).

    This used to be `pane exists`, and that is the same defect one layer over
    from the checker's: a pane is a name, and a name is not a capability. It was
    measured — dearing's pane was resurrected by a foreign launcher (gt-crew-up)
    with settings carrying no `stop_event` hook, so:

        lead_is_up(dearing) -> True     (the pane is right there)
        7 workers  -> to=dearing, rose=False, no rise to the administrator
        dearing    -> cannot drain. Every one of those events was write-only.

    Being restarted made routing WORSE, because it made the lead look AVAILABLE.
    A down lead at least rises (Q3); a live-but-deaf lead swallows silently, and
    that is the failure mode this whole file exists to prevent.

    So `up` now means: the pane exists AND the process in it actually carries the
    `drain` direction. A lead that cannot drain is treated exactly like a lead
    that is down — the event RISES to the administrator, loudly, with a reason.
    That is strictly safer: the worst case is an event rising to the admin that a
    lead could have taken, which is noisy. The old worst case was silence.

    CANNOT-TELL FAILS TOWARD RISING on purpose. If we cannot read the process we
    do not know it will drain, and "assume it drains" is the assumption that lost
    the events.
    """
    def up(name: str) -> "LeadStatus":
        if getattr(reg, "remote_lead", None) == name:
            return LeadStatus(False, "off-host lead: live drain state is unverified here; "
                                     "administrator stops use the durable relay")
        # RETURNS A REASON, NOT JUST A BOOL. Four distinct states collapsed into
        # False here, and two of them want opposite actions from the coordinator
        # — restart vs relaunch. The bool was right and unactionable.
        try:
            lead = reg.get(name)
        except LookupError:
            return LeadStatus(False, f"{name} is not on the roster at all")
        if not lead.pane:
            return LeadStatus(False, f"{name}'s card names no pane")
        if not panes.exists(lead.pane):
            return LeadStatus(False, f"{name} is DOWN (no pane {lead.pane!r}) "
                                     f"— restart it")
        # Re-probe rather than believe one failed read (see _WIRING_ATTEMPTS).
        wiring = live_wiring(lead.pane, panes.cmdline)
        attempts = 1
        while wiring is None and attempts < _WIRING_ATTEMPTS:
            time.sleep(_WIRING_RETRY_S)
            wiring = live_wiring(lead.pane, panes.cmdline)
            attempts += 1
        if wiring is None:
            # Cannot-tell still rises (see docstring), but it must not be
            # reported as "cannot drain" — that would be a claim we did not
            # measure, on the same alert that already cost credibility once.
            # Say how many times we looked. With detail now persisted (item 1),
            # "UNVERIFIED after 3 attempts" is a DIFFERENT and actionable fact
            # from a first-sample miss, which is what this rise used to be.
            return LeadStatus(False, f"{name} is UP but its stop wiring could "
                                     f"NOT be read from the running process "
                                     f"after {attempts} attempts — UNVERIFIED, "
                                     f"not confirmed broken")
        if "drain" not in wiring.directions:
            carries = (f"carries {sorted(wiring.directions)}"
                       if wiring.directions else "carries no `stop_event` hook")
            whence = (f" from {wiring.settings_path}" if wiring.settings_path
                      else " and its launch line has NO --settings")
            return LeadStatus(False, f"{name} is UP but CANNOT DRAIN: it "
                                     f"{carries}{whence}. Its card says lead; "
                                     f"the process was launched before that. "
                                     f"RELAUNCH it (`st agent stop {name} && st agent new "
                                     f"{name}`) — restarting is not the fix")
        return LeadStatus(True)
    return up


def _my_shells(reg: FilesRegistry, panes, me: str) -> int | None:
    """Background shells I still own AT MY OWN STOP (aegis-q73g).

    Read off MY pane, whose address comes from MY card — the same route
    _lead_is_up uses, so the hook needs no new coupling and no new env var. Any
    failure to look returns None, which the event records as NOT REPORTED. It
    must never fall back to 0: a fabricated "no shells running" is precisely the
    claim this bead exists to stop the tier from making, and it would be made at
    the one moment the destination is deciding whether the work is done.
    """
    try:
        pane = reg.get(me).pane
        return running_shells(panes.capture(pane)) if pane else None
    except Exception:
        return None


def _my_context_k(reg: FilesRegistry, panes, me: str) -> float | None:
    """My context depth AT MY OWN STOP, in k tokens (aegis-h562).

    Read off my own pane, the same route as _my_shells — the "/clear to save N
    tokens" footer the runtime prints. A destination told only "gennaro stopped"
    hands gennaro the next item; told "gennaro stopped past the 400k cycle
    threshold at 687k" it does not. None on any failure, and — like shells — never
    a fabricated 0: a stop taken mid-turn has no footer to read, and "not reported"
    is the truth there, not "context is fine".
    """
    try:
        pane = reg.get(me).pane
        return context_tokens_k(panes.capture(pane)) if pane else None
    except Exception:
        return None


def _plate_reader(root: Path, *, require_complete: bool = False, owners=None):
    """A plate reader for the DEPLOYMENT'S declared backend (SHANTY_BACKEND in
    shantytown.toml/env), not a hardcoded one.

    THE BUG THIS FIXES (aegis-tisp, here in the drain). A files-only reader on a
    beads-backed fleet reads EVERY agent's plate empty — the files tracker
    (root/items) has nothing, because the work lives in beads. `st anchor` hit
    exactly this (blank status bar) and was fixed by resolving the backend; the
    drain was not, so `classify()` saw every agent as IDLE-empty-plate and the
    coordinator was told to "assign work" to agents already holding deep hauls,
    every single stop. beads.plate() already puts OPEN-ASSIGNED (haul) items on
    the plate, so reading the right backend makes a hauled agent read WORKING and
    drop out of the PRIORITIZE list on its own — the same haul-awareness the
    feed_check gate already has.

    Unknown/unset backend falls back to files (the built-in default), matching
    _backend()'s baseline; a beads repo comes from SHANTY_BEADS_REPO.
    """
    if deployment_default(root, "SHANTY_BACKEND") == "seeds":
        from .br import plate as br_plate
        from .sd import br_like_tracker
        sd_tracker = br_like_tracker(lambda k: deployment_default(root, k), "seeds")
        if require_complete:
            from .br import plate_reader
            owners = None if owners is None else tuple(owners)
            roster = None if owners is None else frozenset(owners)
            read = plate_reader(sd_tracker, require_complete=True, owners=owners)

            def scoped(who):
                # Events and the registry may grow after roster preparation.
                # SdTracker otherwise falls back to a per-agent remote read.
                if roster is not None and who not in roster:
                    raise RuntimeError("owner absent from prepared stop roster")
                return read(who)

            return scoped
        return lambda who, warn=None: br_plate(sd_tracker, who, warn=warn)
    if (deployment_default(root, "SHANTY_BACKEND") or "files") in ("beads", "br"):
        from .beads import EXTRA_REPOS_KEY, parse_extra_repos
        from .br import BrTracker, plate as br_plate
        tracker = BrTracker(repo=(deployment_default(root, "SHANTY_BR_REPO")
                                  or deployment_default(root, "SHANTY_BEADS_REPO")),
                            extra_repos=parse_extra_repos(
                                deployment_default(root, EXTRA_REPOS_KEY)))
        if require_complete:
            from .br import plate_reader
            return plate_reader(tracker, require_complete=True)
        return lambda who, warn=None: br_plate(tracker, who, warn=warn)
    return lambda who, warn=None: files_plate(FilesTracker(root / "items"), who)


def _plate_of(root: Path, me: str) -> "tuple[str | None, str | None, list[str]]":
    """What `me` held when it stopped: (item_id, status).

    Three distinct answers, and the third is why this returns a pair instead of an
    id: (None, None) = the plate was empty; (id, status) = it held that; and
    (None, "?") = THE TRACKER DID NOT ANSWER. A lookup that failed must not render
    as finished work — that is the whole aegis-mt0r lesson, and it is one `except`
    away from happening here.

    Reads the DEPLOYMENT'S backend (via _plate_reader), not files unconditionally:
    on a beads fleet a files-only read named no item for any stopped worker, so
    every stop event said "empty plate" regardless of what the worker held.
    """
    notes: list[str] = []
    try:
        item = _plate_reader(root, require_complete=True, owners=[me])(me)
    except Exception as e:
        # A tracker that fails OUTRIGHT still degrades to "?" - but it now says
        # what happened. An unreadable EXTRA store no longer reaches here at all
        # (br.plate degrades loudly instead), which is the whole point: every
        # stop event on this fleet carried a bare "?" for hours after the clbx2
        # cutover and it read as pane noise rather than as the anchor outage it
        # was (aegis-r2isg seam, sattler 2026-08-30).
        return None, "?", [f"tracker unreadable: {type(e).__name__}: {e}"[:200]]
    return ((item.id, item.status) if item else (None, None)) + (notes,)


def _send(reg: FilesRegistry, events: FilesEvents, panes, me: str,
          root: Path | None = None, *, payload: dict | None = None) -> int:
    from .ephemeral import is_ephemeral_name
    if is_ephemeral_name(me):
        # AN EPHEMERAL AGENT'S TURN BOUNDARY IS NOT A CREW STOP (aegis-c01c.2).
        # Its one report to the administrator is the job RESULT; a per-turn
        # stop event rendered as "STOPPED — re-dispatch". Keep reminders local to the job.
        if root is not None:
            status = _ephemeral_bounds(root, me, _my_context_k(reg, panes, me))
            if status == 'unproved':
                return 1
            if status is None:
                _remind_unreported(root, me, reg, panes)
        return 0
    recovered = ""
    if root is not None:
        from .stop_failure import clear_recovered, state as failure_state
        if failure_state(root, me) == "safeguard-blocked" and payload is None:
            # The session_id tells a /cleared conversation from the blocked one.
            from . import stop_outcome
            payload = stop_outcome.read_payload()
        recovered = clear_recovered(root, me, payload)
        if recovered:
            print(f"stop_event: {recovered}", file=sys.stderr)
    try:
        from .routing_identity import with_remote_lead
        reg = with_remote_lead(reg, me, root)
        routing = route_stop(reg, me, lead_is_up=_lead_is_up(reg, panes),
                             catalog=deployment_catalog(root))
    except LookupError as e:
        # nowhere for the stop to go (no lead AND no administrator). This is a
        # real misconfiguration, surfaced — not swallowed. Non-zero so it shows.
        print(f"stop_event send: {e}", file=sys.stderr)
        return 1
    except (CouldNotLook, PartialAnswer) as e:
        print(f"stop_event send: could not resolve lead: {e}", file=sys.stderr)
        return 2
    reason = routing.reason.value if routing.reason else None
    shells = _my_shells(reg, panes, me)
    context_k = _my_context_k(reg, panes, me)
    item, item_status, plate_notes = (
        _plate_of(root, me) if root is not None else (None, "?", []))
    outcome = {"label": "unavailable"}
    detail = routing.detail or None
    if recovered:
        detail = f"{detail}; {recovered}" if detail else recovered
    if root is not None and item:
        from . import stop_outcome
        command = deployment_default(root, "SHANTY_STOP_JEV_COMMAND")
        if command:
            payload = stop_outcome.read_payload() if payload is None else payload
            outcome = stop_outcome.advise(root, me, item, item_status, payload, command)
            label = outcome["label"]
            if label in stop_outcome.CHOICES:
                action = {"finished-unclosed": "prompt the author to close after verifying acceptance",
                          "blocked": "lead: resolve the named blocker",
                          "gave-up": "escalate: work was abandoned or is looping",
                          "mid-work": "a turn boundary; the author intends to continue"}[label]
                note = f"Stop intent (Jev inferred, as of stop): {label}; {action}"
                if label == "blocked":
                    note += "; assistant evidence (data): " + json.dumps(outcome.get("evidence", ""))
                detail = " · ".join(s for s in (detail, note) if s)
                if label == "gave-up" and not routing.rose:
                    # Existing authority routing, never a service/page side effect.
                    from .tier import find_administrator, Reason
                    try:
                        admin = find_administrator(reg)
                    except Exception:
                        admin = None  # A failed advisory lookup cannot lose the event.
                    if admin and admin != me:
                        routing.to, routing.rose = admin, True
                        reason = Reason.NEEDS_DECISION.value
    # Carry WHY the rise happened, not just that it did (aegis-jms5s8). route_stop
    # already computed it from tier.LeadStatus; dropping it here is what made five
    # rises in one evening indistinguishable from each other and from a real one.
    bundled = False
    if root is not None and not reason and not detail and not routing.rose:
        from . import notice_bundle
        bundled = notice_bundle.lead_stop(root, reg, panes, me, routing.to, item)
    ev = events.persist(to=routing.to, frm=me, reason=reason, rose=routing.rose,
                        **({"kind": "bundled-stop"} if bundled else {}),
                        shells=shells, item=item, item_status=item_status,
                        context_k=context_k, detail=detail)
    if root is not None:
        try:
            from .lead_dream import produce
            created = produce(root, reg, me, ev.id)
            if created:
                print(f"lead-stop dream queued: {created}", file=sys.stderr)
        except Exception as error:
            # Losing a proposal opportunity must not lose the durable stop.
            print(f"lead-stop dream UNKNOWN: {type(error).__name__}", file=sys.stderr)
        try:
            from .sprint_boundary import run as sprint_boundary
            produced = sprint_boundary(root, reg)
            if produced:
                print(f"sprint-boundary reports queued: {produced}", file=sys.stderr)
        except Exception as error:
            # The sprint report is an opportunity; the durable stop must not depend on it.
            print(f"sprint-boundary UNKNOWN: {type(error).__name__}", file=sys.stderr)
    if outcome["label"] == "finished-unclosed":
        try:
            if stop_outcome.close_prompt(root, me, item, payload):
                print(json.dumps({"decision": "block", "reason":
                    f"Jev inferred that {item} is finished but still {item_status}. "
                    "Verify acceptance and close it with evidence, or record what remains. "
                    "This is one reminder, not an automatic close."}))
        except Exception:
            pass  # A log/marker failure cannot trap a stopping agent.
    samples_path = deployment_default(root, "SHANTY_STOP_SAMPLES") if root is not None else None
    if samples_path:
        from .stop_samples import collect
        try:
            from dataclasses import asdict
            sample_root = Path(samples_path)
            if not sample_root.is_absolute():
                raise ValueError("sample root must be absolute")
            card = reg.get(me)
            stopped = FilesStops(root / "stopped").get(me)
            result = collect(sample_root, {"event_id": ev.id, "event_at": ev.ts,
                                   "agent": me, "item": item, "item_status": item_status,
                                   "routing_reason": reason,
                                   "explicit_stop": asdict(stopped) if stopped else None},
                             lambda: panes.capture(card.pane, timeout=2.0))
            print(f"stop samples: {result}", file=sys.stderr)
        except Exception as exc:
            # The normal event is already durable. Evidence failure must neither
            # block delivery nor echo the pane text in an exception message.
            print(f"stop samples unavailable: {type(exc).__name__}", file=sys.stderr)
    if not bundled:
        _offhost_durable(reg, root, routing.to, me, item, ev.id)
    over = context_k is not None and context_k >= CYCLE_THRESHOLD_K
    # Silent on stdout (a non-blocking Stop hook's stdout is discarded anyway);
    # a terse stderr line is useful when a human runs it by hand.
    print(f"stop_event: {me} stopped -> persisted {ev.id} to {routing.to}"
          + (f" (ROSE: {reason})" if routing.rose else "")
          + (f" [{shells} shell(s) still running]" if shells else "")
          + (f" [SATURATED {int(context_k)}k]" if over else "")
          + "".join(f" [PLATE INCOMPLETE: {n}]" for n in plate_notes),
          file=sys.stderr)
    return 0


def _remind_unreported(root, me, reg, panes):
    from . import claude_shells, codex_shells, ephemeral as eph, notify

    def eligible(rec):
        return (rec and rec.get("state") == eph.LIVE and not rec.get("result")
                and not rec.get("report_reminded") and not rec.get("bound_warned")
                and rec.get("harness") in ("claude", "codex"))

    try:
        rec = eph.read(root, me)
        if not eligible(rec):
            return
        pane = reg.get(me).pane
        if not pane:
            raise codex_shells.InspectionError("missing pane")
        plain = panes.capture(pane)
        if rec["harness"] == "codex" and codex_shells.local_job(me):
            if notify._visible_shell_block(plain):
                return
            if codex_shells.local_job_count(rec.get("session_process")) != 0:
                return
            if not codex_shells.local_job(me):
                raise codex_shells.InspectionError("daemon appeared")
        elif notify.unattended_shell_block(
                plain, rec["harness"], agent=me, root=root,
                process_shells=claude_shells.counter(panes, pane)):
            return
        # Pane inspection can take seconds. Recheck under the result writer's
        # lock so concurrent stops cannot both claim the reminder.
        with eph.lock(root):
            current = eph.read(root, me)
            if not eligible(current):
                return
            if current.get("session_process") != rec.get("session_process"):
                raise codex_shells.InspectionError("session changed")
            current["report_reminded"] = True
            eph.write(root, current)
    except Exception as error:  # An advisory prompt must never keep a job alive on error.
        why = str(error) if isinstance(error, codex_shells.InspectionError) else type(error).__name__
        print(f"stop_event: report reminder skipped, session inspection failed ({why})", file=sys.stderr)
        return
    print(json.dumps({"decision": "block", "reason":
        "You have not reported. Run the st agent spawn --report command from your "
        "job instructions now. If a previous submission may have been saved, do not resend it."}))


def _ephemeral_bounds(root: Path, me: str, context_k, now: float | None = None,
                      end=None) -> str | None:
    """Enforce an ephemeral agent's bounds at its own turn boundary (aegis-c01c.2).

    EVENT-DRIVEN, not polled: every Stop counts a turn and checks the deadline,
    turn and context budgets. The FIRST time a bound is hit the agent is told,
    once, to report now (so the administrator gets a real summary, not just
    "timeout"). The NEXT stop past a bound ends the job here, from the hook:
    result, administrator event, item comment, detached teardown. `st fleet tend`
    is the backstop for an agent that never stops again.
    """
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(me):
        return None
    try:
        now = time.time() if now is None else now
        from . import job_launch
        bound = job_launch.local_job()
        if bound:
            spec, digest = bound
            if spec['principal'] != me or spec['root'] != str(Path(root).resolve()):
                raise eph.Refused('turn differs from protected job binding')
            import hashlib
            import secrets
            token = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            job_launch.mailbox_call(spec, digest, 'submit',
                {'kind': 'turn', 'token': token, 'context_k': context_k})
            return 'queued'
        cause = eph.on_stop(root, me, context_k, now)
        if not cause:
            return None
        rec = eph.read(root, me)
        if not rec.get("bound_warned"):
            rec["bound_warned"] = cause
            eph.write(root, rec)
            summary = eph.report_args(rec, "findings") if rec.get("harness") == "codex" else "--summary-file -"
            reason = (f"EPHEMERAL BOUND REACHED ({cause}). Stop working now and report "
                      f"one accepted result: `st agent spawn --report --verdict <blocked|done|...> "
                      f"{summary}` with what you found. Your next stop ends this "
                      f"job either way.")
            print(json.dumps({"decision": "block", "reason": reason}))
            return "warned"
        if end is None:
            from . import cli
            a = cli._parse_args(["--root", str(root), "agent", "spawn", "--list"])
            a.root, a.registry = Path(root), None
            end = lambda name, verdict, summary, why: cli._spawn_end(
                a, name, verdict, summary, why, detached=True)
        end(me, "failed", f"ended by its own bounds ({cause}) without reporting", cause)
        return "ended"
    except Exception as exc:  # noqa: BLE001 — unknown bounds must stop further work
        print(f"stop_event: ephemeral bounds UNKNOWN for {me}: {type(exc).__name__}",
              file=sys.stderr)
        print(json.dumps({'decision': 'block', 'reason':
              'Ephemeral turn accounting is unproved. Stop work; retain this job for controller recovery.'}))
        return 'unproved'


# --- the HAUL advance (the sequenced-worker self-feed) -----------------------

# The mid-haul HANDOFF line, in k tokens: 60% OF THE ~1M WINDOW (the operator's call,
# on the design bead). Deliberately NOT derived from triage's 400k
# CYCLE_THRESHOLD_K — the two lines answer different questions. 400k is the
# NEW-work dispatch wall: past it, an agent must cycle before TAKING work. A
# hauling worker is different: between beads its context is disposable BY
# CONSTRUCTION (the anchor just closed, the work is durable in the bead trail),
# so the haul may grind past 400k — and at 600k the advance stops feeding and
# instructs the handoff instead.
def _offhost_durable(reg: FilesRegistry, root, to: str, me: str, item, ev_id) -> None:
    """A stop event addressed to an administrator on ANOTHER HOST goes durable
    too (aegis-5du1bz). The files queue it was just persisted to lives on THIS
    host's disk, and nothing on the other host will ever drain it — so without
    this, a worker whose lead sits across the fleet stops in silence, which is
    the one thing a stop event exists to prevent.

    Delivered through the CLI's own durable inbox (`st inbox -d`), so the backend
    selection, the size cap and the delivery line are the ones every other
    durable message gets; the sender identity rides $SHANTY_AGENT the way the
    launcher exports it. FAIL-OPEN ABSOLUTELY: a relay that cannot be made must
    never block the stop or lose the local event, so every failure is printed and
    swallowed.
    """
    try:
        if root is None:
            return
        from .deployment import local_host
        local = local_host(root)
        card = reg.get(to)
        if not local or not card.host or card.host == local:
            return
        msg = (f"stop_event relay: {me} stopped on {item or '?'} on host {local}; "
               f"event {ev_id} sits in {local}'s files queue, not drainable from "
               f"{card.host}")
        res = subprocess.run(
            [sys.executable, "-m", "shantytown.cli", "--root", str(root),
             "inbox", "-d", to, msg],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "SHANTY_AGENT": me})
        tail = ((res.stdout or "").strip().splitlines() or
                (res.stderr or "").strip().splitlines() or ["(no output)"])[-1]
        print(f"stop_event: {to} is on host {card.host} — durable relay rc={res.returncode}: "
              f"{tail}", file=sys.stderr)
    except Exception as e:                       # noqa: BLE001 — see docstring
        print(f"stop_event: off-host durable relay skipped ({type(e).__name__}: "
              f"{str(e)[:120]}); the local event stands", file=sys.stderr)


HAUL_HANDOFF_K = 600.0


def _bd_json(args: list[str], cwd: str | None, root=None, reg=None) -> list[dict]:
    """One tracker read, JSON out, or raise — the caller's fail-open catches it.

    THE FIFTH LEG (aegis-mxgzh). feed_check's five were migrated to br and this
    one was not, which mattered more than any of them: this is the AGENT'S OWN
    STOP path — the thing that hands a worker its next haul item. While it
    spawned retired `bd` it raised into a fail-open, so agents stopped idle
    holding ready, assigned work and read as indecisive. arnold did it three
    times tonight and I messaged him about the beads rather than the mechanism.

    Line 483's write is the sharper half: a claim through retired bd resolves UP
    into the town store (aegis-qx43o) instead of failing, so the board and the
    tracker disagree silently about who holds what.
    """
    import subprocess
    if root is not None:
        from .feed_check import _br_tracker
        tracker = _br_tracker(root, reg)
        if tracker is not None:
            r = tracker._bd(*args, "--json")
            if r.returncode != 0:
                raise RuntimeError(f"br {' '.join(args)} failed: {r.stderr.strip()[:120]}")
            payload = json.loads(r.stdout) if r.stdout.strip() else []
            return payload.get("issues", []) if isinstance(payload, dict) else payload
    r = subprocess.run(["bd", *args, "--json"], capture_output=True, text=True,
                       timeout=20, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"compatibility tracker command {' '.join(args)} failed: {r.stderr.strip()}")
    return json.loads(r.stdout)


def _haul_active(me: str, cwd: str | None, root=None, reg=None, *, held_asks=None,
                 tracker=None, resume=False) -> list[dict]:
    if root is not None:
        from .feed_check import _br_tracker
        tracker = tracker if tracker is not None else _br_tracker(root, reg)
        project = getattr(tracker, "haul_active_rows", None)
        if project is not None:
            rows = project(me)
            if rows is not None:
                values = rows.exact()
                if held_asks is not None:
                    held_asks.extend(_owned_asks(me, values))
                active = _assigned_to(me, values)
                if resume and active and callable(getattr(tracker, "plate_rows", None)):
                    # Read the complete owner plate outside the display cache.
                    # Dependency filtering can remove the true anchor, and haul
                    # order alone must never promote a sibling in its place.
                    from .br import plate_reader
                    anchor = plate_reader(tracker, require_complete=True, owners=[me])(me)
                    if anchor is None or anchor.status != "in_progress":
                        return []
                    active = [row for row in active if row["id"] == anchor.id]
                    if active and active[0].get("revision") != anchor.revision:
                        raise RuntimeError("anchor revision changed during haul")
                return active
    # Only a backend without the native projection keeps the old CLI path.
    args = ["list", "--status", "in_progress", "--limit", "0"]
    values = _bd_json(args, cwd, root=root, reg=reg)
    if held_asks is not None:
        held_asks.extend(_owned_asks(me, values))
    return _assigned_to(me, values)


def _assigned_to(me: str, beads: list[dict], *, log=None) -> list[dict]:
    """The WORK assigned to `me` — trailing-segment match, the same parse
    feed_check.hauls uses (bd stores crew paths or bare names).

    A MESSAGE IS NOT WORK, and this filter is the reason the haul agrees with
    the plate instead of contradicting it. Both plate readers already exclude
    `inbox:`/`mail:` items by this exact predicate (files.plate, beads.plate) —
    the whole argument of inbox.py is that a message is a third type that must
    never occupy an agent's plate. The haul advance did NOT, so it handed the
    agent precisely the items the plate had refused.

    MEASURED 2026-07-24: the advance fed weaver aegis-atc0, titled
    `inbox: tim: ...`, with "read it and execute; close it when done". The work
    it described was billy's and already closed; there was nothing for the
    recipient to execute. The two readers disagreeing is the drift the
    _PLATE_RANK note in beads.py exists to prevent between the two BACKENDS —
    nobody had checked the haul against either of them.

    Applied to the in_progress check as well as the ready check, deliberately:
    an unread message is not an active anchor, and counting one as work-in-hand
    would silently suppress the advance for a worker that is genuinely free.

    `log` gets one line with the number of receipts left out (inbox.is_receipt).
    Lists still show them, so a count that is silently lower than the list
    would read as lost work.
    """
    out = []
    receipts = 0
    for b in beads:
        assignee = b.get("assignee") or ""
        if (assignee.split("/")[-1] == me
                and not is_board_message(b.get("title", ""))
                and not is_ask(b)
                and not is_decision(b.get("labels"))
                and not is_anchor(b.get("labels"))
                and not is_deploy_operation(b)):
            if not is_unfeedable(b.get("title", ""), b.get("labels"), item_type(b)):
                out.append(b)
            elif is_receipt(item_type(b), b.get("labels")):
                receipts += 1
    if receipts and log is not None:
        log(f"{me}: {receipts} automatic receipt(s) left out of ready work")
    return out


def held_ready_line(ids) -> str:
    """The one sentence a stop-time wake leads with: what this agent holds."""
    return f"you hold {len(ids)} ready item(s): {', '.join(ids)}"


def _owned_asks(me, rows):
    return [row for row in rows
            if (row.get("assignee") or "").split("/")[-1] == me and is_ask(row)]


def _human_plate_notice(root, reg, panes, me, asks):
    """Report to the existing durable lead stream, never wake the worker."""
    ids = sorted({row["id"] for row in asks})
    detail = "plate blocked on human: " + ", ".join(ids) + "; ownership and visibility retained"
    print(f"haul: {me} {detail}", file=sys.stderr)
    if root is None:
        return
    try:
        routing = route_stop(reg, me, lead_is_up=_lead_is_up(reg, panes),
                             catalog=deployment_catalog(root))
        FilesEvents(root / "events").persist(
            to=routing.to, frm=me, reason=routing.reason.value if routing.reason else None,
            rose=routing.rose, detail=detail,
            key="haul-human:" + me + ":" + ",".join(ids))
    except Exception as error:
        print(f"haul human-plate notice UNKNOWN: {type(error).__name__}", file=sys.stderr)


def _ceiling_took_the_stop(root: Path, me: str, next_bead: str | None = None):
    """Ask the session ceiling once, for EVERY branch of the advance that would
    otherwise tell a worker to keep going.

    Returns ``(took, limits, spend)``. ``took`` means this call has disposed of
    the stop — either it printed the ceiling's block, or the ceiling is over and
    the worker has already been told once, so the stop is allowed through in
    silence. ``False`` means carry on with the branch's own decision.

    ONE PREDICATE, NOT TWO COPIES (the aegis-d1qko rule). Two call sites ask this
    now — the ready-work feed and the Codex resume prompt — and a second copy is
    precisely how stop_policy rank 4 and stop_event._drain drifted apart.

    IT BLOCKS ONCE PER SESSION, THEN ALLOWS: see the block-once note in
    session_budget. A Stop hook that blocks for as long as the ceiling is over
    can never let the agent stop at all, which is worse than the bug.

    IT DOES NOT CLAIM A BEAD and names the next one only when the caller passes
    one that is ALREADY claimed. Naming an unclaimed next item would hand over
    the exact thing the ceiling is withholding; naming the anchor the worker is
    already holding withholds nothing and tells whoever reads the plate why it
    is still claimed."""
    from . import session_budget as sb
    limits, spend, ceiling = sb.gate(root, me)
    if ceiling is None:
        # A CEILING THAT IS SILENTLY NOT IN FORCE MUST STILL SAY SO (aegis-jrax3,
        # measured again as aegis-yeu49c). stdout is the block protocol, so this
        # goes to stderr exactly as the signal-lost alarm does.
        note = sb.unholdable_note(root, me, spend)
        if note:
            print(note, file=sys.stderr)
        return False, limits, spend
    # A ceiling prevents further work even while the pane stays visible. This
    # records work custody only; it never kills/restarts or transfers an agent.
    try:
        from . import cli
        from types import SimpleNamespace
        cli._owned_work_tick(SimpleNamespace(root=root, reason="session ceiling"),
                             card=FilesRegistry(root / "crew").get(me), ceiling=True)
    except Exception:
        print("stopped-owner ceiling evidence UNKNOWN", file=sys.stderr)
    if sb.already_reported(root, me, spend):
        return True, limits, spend       # told once — let the session end
    sb.mark_reported(root, me, spend, ceiling)
    print(json.dumps({"decision": "block",
                      "reason": sb.stop_message(ceiling, next_bead)}))
    return True, limits, spend


def _lost_starts_took_the_stop(root: Path, me: str, reg: FilesRegistry) -> bool:
    """Tell a requester which of its job starts nothing replaced. True: the stop is decided.

    Before the haul, whose own block would hide this for as long as there is work. After
    the hold and the session ceiling, like the haul: both mean this agent is to take no
    more turns, and a block would give it one. The administrator is told by stop_policy,
    which owns that one decision."""
    try:
        from . import lost_starts
        from .feed_check import haul_hold_reason
        if reg.get(me).role == "administrator" or haul_hold_reason(root, me):
            return False                    # _haul says why it is held
        text, unread = lost_starts.at_stop(root, me, administrator=False)
        if unread:
            print(unread, file=sys.stderr)
        if not text:
            return False
        if _ceiling_took_the_stop(root, me)[0]:
            return True
        lost_starts.told(root, me)
        print(json.dumps({"decision": "block", "reason": text}))
        return True
    except Exception as error:  # noqa: BLE001 — a report must never trap a stop
        print(f"lost starts UNKNOWN: {type(error).__name__}", file=sys.stderr)
        return False


def _haul(reg: FilesRegistry, panes, me: str, root: Path, *, payload=None) -> int:
    """The worker's own advance: anchor closed + assigned ready work -> BLOCK
    the stop with the next bead as the reason — the same model-reaching
    protocol drain and the Rule Zero gate already use. The coordinator is not
    involved at any point; that is the feature.

    A STOP IS A TURN BOUNDARY, NOT AN IDLE AGENT (aegis-w9z1). Claude continues
    its own turn loop, so its mid-work boundaries remain silent. Codex does not:
    an allowed stop ends the run, while the active anchor excludes it from tend's
    Rule Zero idle feed. For Codex only, an active anchor therefore blocks with a
    resume instruction. A closed anchor advances to assigned ready work as before.

    SELF-TERMINATING like feed_check: each feed claims the bead in_progress,
    so the next stop sees an active anchor and allows. The handoff branch
    blocks until the agent /clears — it terminates on the RIGHT condition
    (compliance), never a counter.

    FAIL-OPEN ABSOLUTELY: any error allows the stop, and the worker degrades
    to the tend self-feed nudge (the belt) and normal idle flow. A broken
    advance must never trap a worker at its own stop."""
    try:
        card = reg.get(me)
        from .stop_policy import stop_advice
        if stop_advice(root, card, payload):
            return 0
        from . import harness as harness_mod
        harness_name = harness_mod.name_for(card, root=root)
        # LEADS SELF-FEED TOO, on every harness (aegis-rvxcf1).
        #
        # This gate used to admit workers and CODEX leads only, on the reasoning
        # that "Claude leads keep their autonomous turn loop". Measured three
        # times in one afternoon: they do not. Once the Stop hook allows the
        # stop there is no turn loop left to keep — the pane goes idle with an
        # empty buffer, and the next haul item sits in the lead's own queue
        # until a coordinator types `st go`. That is one coordinator turn per
        # bead, which is the exact per-bead dispatch a haul exists to remove,
        # and it makes a fully-fed lead look like an idle loop on `st crew`.
        #
        # A claude WORKER is fed for precisely the reason a claude lead needs
        # to be: nothing else continues it. The harness distinction that IS
        # real lives below, on the ACTIVE-anchor branch — a mid-work turn
        # boundary stays silent for claude and resumes explicitly for codex —
        # and that is untouched.
        #
        # ADMINISTRATORS ARE STILL EXCLUDED, deliberately: the coordinator's
        # assigned beads are not a haul, and feeding them would put the person
        # who dispatches work head-down in a bead.
        if card.role not in ("worker", "lead", "keeper"):
            return 0
        from .feed_check import bd_cwd, haul_hold_reason
        if reason := haul_hold_reason(root, me):
            print(f"haul: {me} held — {reason}", file=sys.stderr)
            return 0
        cwd = bd_cwd(reg)
        # Resume only this owner's anchors: global SDK hydration made every
        # stop pay for other workers' active work (aegis-dnw).
        held_asks = []
        from .feed_check import _br_tracker
        tracker = _br_tracker(root, reg) if root is not None else None
        if harness_name == "codex" and _haul_resume_waiting(root, me, tracker):
            return 0
        active = _haul_active(me, cwd, root=root, reg=reg, held_asks=held_asks,
                              tracker=tracker, resume=harness_name == "codex")
        from .frozen import eligible
        active = eligible(active, root=root)
        from .feed_check import haul_filter
        available = haul_filter(root, lambda msg: print(msg, file=sys.stderr))

        active = available(active)
        resume = active[0] if (active and
                               harness_name == "codex") else None
        if active and resume is None:
            return 0
        # The pane HANDOFF does not apply here: this is continuation of work
        # already admitted, not a new haul item, so there is nothing to recycle
        # context for. THE CEILING IS DIFFERENT AND IT DOES APPLY (aegis-yeu49c).
        #
        # This branch used to be exempt on the same "already admitted" reasoning,
        # and the exemption does not hold, because the ceiling bounds the SESSION
        # rather than admission of a bead. The resume prompt's own words are
        # "Do not stop merely because the previous model turn ended" — delivered,
        # on the unfixed path, to a worker whose ceiling had already tripped and
        # which was trying to comply with it. Worse, the gate below is
        # unreachable while an anchor is active, so an over-ceiling Codex worker
        # mid-bead was never told about its ceiling AT ALL: it got "do not stop",
        # on a backoff, for the rest of the session. That is the bead's title
        # exactly — an over-ceiling agent cannot stop.
        #
        # Asked BEFORE _allow_haul_resume so a ceiling report does not spend the
        # resume backoff, and the anchor is named because it is already claimed:
        # stop_message says it stays claimed for whoever picks it up next, which
        # is what the plate should read after this session ends.
        if resume is not None:
            from .feed_check import haul_resume_message
            rid = resume.get("id", "?")
            if _ceiling_took_the_stop(root, me, rid)[0]:
                return 0
            if not _allow_haul_resume(root, me, rid, revision=resume.get("revision")):
                return 0
            _mark_haul_resume(root, me, rid, revision=resume.get("revision"))
            title = resume.get("title") or ""
            from .tracker_examples import for_deployment
            examples = for_deployment(root, reg)
            print(json.dumps({"decision": "block",
                              "reason": haul_resume_message(
                                  rid, title, examples=examples,
                                  jobs=job_first.hint(root, card, rid))}))
            return 0
        mine = []
        if resume is None:
            all_ready = _bd_json(["ready", "--limit", "0"], cwd, root=root, reg=reg)
            # A native blocker on a ready row overrides queue membership
            # for both assigned work and unowned ranked alternatives.
            all_ready = [row for row in eligible(all_ready, root=root)
                         if not row.get("open_blockers")]
            mine = available(_assigned_to(
                me, all_ready, log=lambda msg: print(f"haul: {msg}", file=sys.stderr)))
            if not mine:
                asks = held_asks + _owned_asks(me, all_ready)
                if asks:
                    _human_plate_notice(root, reg, panes, me, asks)
                return 0
            # A ready assignment is not governor admission (aegis-4kd6ux).
            # Filter before claiming, spending a session item, or requesting a
            # context cycle. In-flight anchors above retain continuation semantics.
            from .feed_check import admitted_haul, haul_governor_verdict
            rank_pickup = (card.role == "worker"
                           and deployment_default(root, "SHANTY_BACKLOG_PICKUP") == "1")
            if not rank_pickup:
                mine = admitted_haul(
                    mine, card, haul_governor_verdict(root, card),
                    lambda msg: print(msg, file=sys.stderr), root=root)
                if not mine:
                    return 0

        # THE SESSION CEILING, ASKED BEFORE THE CONTEXT HANDOFF (aegis-xxae9).
        # Order matters and this is the deliberate one: the handoff is a RECYCLE
        # — it sheds context and the haul resumes — so asking it first would send
        # an over-ceiling session through /clear and straight back into the
        # queue. The ceiling is a STOP, and a stop outranks a recycle.
        took, limits, spend = _ceiling_took_the_stop(root, me)
        if took:
            return 0
        from . import session_budget as sb
        if limits.active and spend.signal_lost:
            # Armed but blind. Allowed — a probe bug must never stop the crew —
            # but never silently: stderr, because stdout is the block protocol.
            print(sb.signal_lost_note(limits, spend, me), file=sys.stderr)

        # THE HANDOFF LINE: past 60% of the window, the advance stops feeding
        # and instructs the reset — between beads is the uniquely safe moment
        # to shed context, and feeding another bead here would spend the
        # remaining headroom on work that deserves a fresh session. None
        # (footer unreadable) is NOT over the line — unknown never blocks.
        from .feed_check import haul_feed_message, haul_handoff_message
        from . import handoff_text
        ck = _my_context_k(reg, panes, me)
        if ck is not None and ck >= HAUL_HANDOFF_K:
            print(json.dumps({"decision": "block",
                              "reason": haul_handoff_message(ck, HAUL_HANDOFF_K)}))
            return 0

        nxt = mine[0]
        claimed_by_rank = False
        # aegis-n1z9: the first automatic slice runs only AFTER the old anchor
        # ended and all session/context gates passed. It never preempts an
        # active anchor or keeper scope. Background shells do not hold the turn.
        # Deployment enables it only after publishing the versioned stored query.
        if (card.role == "worker"
                and deployment_default(root, "SHANTY_BACKLOG_PICKUP") == "1"):
            from .backlog_rank import next_after_anchor
            from .feed_check import _br_tracker, startable_here
            from .sd import SdTracker
            tracker = _br_tracker(root, reg)
            if not isinstance(tracker, SdTracker):
                raise RuntimeError("ranked pickup requires a proven Seeds adapter")
            verdict = haul_governor_verdict(root, card)
            def admit_ranked(rows):
                return admitted_haul(startable_here(root, reg, available(rows)), card, verdict,
                    lambda msg: print(msg, file=sys.stderr), root=root)
            choice, claimed_by_rank = next_after_anchor(
                root, all_ready, mine, owner=me, board=tracker.prove_store().graph,
                read_current=tracker.stranded_read, claim=tracker.claim_ranked_pickup,
                admit=admit_ranked)
            if choice is None:
                return 0
            nxt = choice
        from . import priority_advisory as pa
        try:
            advisory = pa.advice(all_ready, nxt, pa.down_agents(reg, panes))
        except Exception:
            advisory = "governor: higher-priority advisory unavailable; haul continues."
        nid = nxt.get("id", "?")
        title = (nxt.get("title") or "")[:80]
        rest = len(mine) - 1
        repeats = sb.times_served(root, me, nid, spend.started)
        # The item is recorded BEFORE it is served, so a feed that is interrupted
        # still counts. Under-counting is what let four items go by unremarked.
        sb.record_item(root, me, spend.session, nid)
        headroom = sb.headroom(limits, spend)
        # Claim it the way a dispatch would, so the tracker shows the truth and
        # the next stop sees an active anchor. Best-effort: a failed claim
        # still feeds — the agent claims by hand per the instruction. The
        # message is feed_check's — ONE voice for both advance triggers.
        if not claimed_by_rank:
            try:
                _bd_json(["update", nid, "--status", "in_progress"], cwd, root=root, reg=reg)
            except Exception:
                pass
        from .tracker_examples import for_deployment
        examples = for_deployment(root, reg)
        # NAME EVERYTHING HELD, not just the next item (aegis-0dh5). A lead that
        # stops idle holding ready work must be told what it holds at that stop.
        # Workers get the same line, and the count INCLUDES the item claimed
        # just now: it is everything held at this stop, not what remains after.
        # "(N more)" alone left the rest to a plate read nobody was prompted to
        # make, and ellie sat 56 minutes with ready work she did not know about.
        held_ids = [b.get("id", "?") for b in mine]
        if nid not in held_ids:
            held_ids.insert(0, nid)
        print(json.dumps({"decision": "block",
                          "reason": held_ready_line(held_ids) + "\n"
                          + "anchor closed ✓ — "
                          + haul_feed_message(nid, title, rest,
                                              headroom=headroom, repeats=repeats,
                                              advisory=advisory, examples=examples,
                                              jobs=job_first.hint(root, card, nid))}))
        return 0
    except Exception:
        return 0                     # fail-open: never trap a worker's stop


DOWN = "down"        # a fifth verdict triage cannot produce: there is no pane.


def _liveness(reg: FilesRegistry, panes, shows_ready_ui, name: str,
              awaiting_answer=None) -> str:
    """Is `name` working RIGHT NOW? The scrape sattler had to do by hand.

    Answered here, at read time, and never stored — a liveness verdict is only
    true at the instant it is taken, and this is that instant.

    `down` is separate from triage's four on purpose: a missing card or a dead
    pane is not `?` ("I looked and could not tell"), it is "there is nothing to
    look at", and it is a fact the coordinator must ACT on rather than wait out.
    Anything that is not BUSY gets delivered — an agent that is wedged, gone, or
    unreadable is exactly who a coordinator needs waking for.
    """
    try:
        card = reg.get(name)
    except Exception:
        return DOWN
    if (not card.pane or not panes.exists(card.pane)
            or shell_foreground(panes, card.pane)):
        return DOWN
    # attrs=True IS LOad-BEARING (aegis-c6hli). work_state asks input_state what
    # is in the box, and input_state can only tell a dim suggestion from typed
    # text if the capture still carries the attribute. This call did not pass it,
    # so on THIS path — the one the coordinator is woken by — every pane with
    # anything in its box returned `?`, suggestion and stranded input alike.
    #
    # Measured 2026-08-01, same bytes both ways: with attrs a live ghost line
    # reads `idle` and a stranded one reads `queued`; without, both read `?`.
    # That is the whole incident this bead was filed for. billy showed `?`
    # holding an in_progress bead, its box held a SUGGESTION, and the
    # stranded-input SOP was run on it — a coordinator turn and an interrupt
    # into a working agent, spent on a phantom. `st crew` had passed attrs since
    # aegis-x6xh; this path had not, so the fleet had two classifiers' worth of
    # answers from one classifier. One capture mode, one verdict.
    from .stop_failure import pane_state
    if pane_state(getattr(panes, "delivery_root", None), card.pane) == "safeguard-blocked":
        return "safeguard-blocked"
    screen = panes.capture(card.pane, attrs=True)
    # awaiting_answer is optional so a caller with no runtime still gets a verdict
    # — one degraded to `?`, exactly as before, rather than a crash.
    #
    # shows_ready_ui and awaiting_answer are PLAIN-TEXT matchers and the runtime
    # emits a colour run per word under -e, so a substring match silently stops
    # matching. Strip for them; keep the raw screen for work_state, which needs
    # the attribute. One capture, two views of the same instant — a second
    # capture-pane would be a different moment.
    plain = triage.strip_attrs(screen)
    awaiting = bool(awaiting_answer(plain)) if awaiting_answer else False
    return triage.work_state(screen, shows_ready_ui(plain), awaiting=awaiting)


def _age(ts: float, now: float) -> str:
    """How stale is this event? 'age unknown' for an unstamped one — the one
    answer that is never wrong. Rendering it as 'just now' would put a lie in
    the exact field the coordinator reads to decide whether to trust the rest."""
    if not ts:
        return "age unknown"
    d = max(0, int(now - ts))
    if d < 60:
        return f"{d}s ago"
    if d < 3600:
        return f"{d // 60}m ago"
    return f"{d // 3600}h{(d % 3600) // 60:02d}m ago"


def _item_snapshot(e: StopEvent) -> tuple[str | None, str | None]:
    """The tracker answer persisted at stop time, in comparison form."""
    return e.item, e.item_status


def _item_note(e: StopEvent, age: str,
               current: tuple[str | None, str | None] | None = None) -> str:
    """Render tracker state now, with the immutable stop snapshot as history.

    The pane verdict and current tracker read happen at drain time.  The event's
    item fields happened at stop time.  Keeping that boundary in the text avoids
    presenting two different moments as one coherent fleet snapshot (aegis-35tdl).
    """
    if e.item:
        snapshot = (f"held {e.item} ({e.item_status or 'status ?'}) "
                    f"(as of stop {age})")
    elif e.item_status == "?":
        snapshot = f"item: could not read the tracker at stop ({age})"
    else:
        snapshot = f"no open item (as of stop {age})"

    if current is None:
        return snapshot
    item, status = current
    if status == "?":
        return "tracker now: unreadable · " + snapshot
    if item:
        live = f"tracker now: held {item} ({status or 'status ?'})"
    else:
        live = "tracker now: no open item"
    if current == _item_snapshot(e):
        return live
    return live + " · at stop: " + snapshot


def _compose_governance(events: list[StopEvent], now: float) -> str:
    """The ALERTS-ABOUT-an-agent section. Separate from the stop lines because
    these events are NOT stops (tier.is_governance), and rendering them under
    "N agent(s) stopped" would be a plain falsehood about the one fact the
    coordinator is being woken for — an agent that is very much NOT stopped.

    Latest-per-sender, same collapse as the stop lines: an agent warned three
    times about the same unhooked stretch is ONE thing to handle, not three.
    """
    if not events:
        return ""
    starts = [e for e in events if e.reason in STARTUP_REASONS]
    events = [e for e in events if e.reason not in STARTUP_REASONS]
    startup_lines = ["Ephemeral startup incidents"] if starts else []
    startup_lines += [f"  - {_age(e.ts, now)}: {e.detail}"
                      for e in sorted(starts, key=lambda e: (e.ts, e.id))]
    stalled = [e for e in events if e.reason == 'delivery-stalled']
    events = [e for e in events if e.reason != 'delivery-stalled']
    delivery_lines = ['⚠ Unconfirmed message delivery — inspect retained inbox/input:'] if stalled else []
    delivery_lines += [f'  - {e.frm} ({_age(e.ts, now)}): {e.detail}' for e in stalled]
    results = [e for e in events if e.reason == "ephemeral-result"]
    events = [e for e in events if e.reason != "ephemeral-result"]
    result_lines = (["Ephemeral job results — FINISHED jobs (verdict + item), not crew "
                     "to re-dispatch; the agents are already torn down:"]
                    if results else [])
    result_lines += [f"  - {e.item or '?'} ({_age(e.ts, now)}): {e.detail}"
                     for e in sorted(results, key=lambda e: (e.ts, e.id))]
    failures = [e for e in events if e.reason == "job-failed"]
    events = [e for e in events if e.reason != "job-failed"]
    failure_lines = ["⚠ Scheduled job failures — inspect the named history; "
                     "these are alerts, not agent stops:"] if failures else []
    failure_lines += [f"  - {e.frm} ({_age(e.ts, now)}): {e.detail}"
                      for e in sorted(failures, key=lambda e: (e.ts, e.id))]
    # As a stop, the text was not shown at all and a ticket ID stood there as an agent.
    queue_lines = [f"Spawn queue ({_age(e.ts, now)}): {e.detail}"
                   for e in sorted(events, key=lambda e: (e.ts, e.id))
                   if e.reason == Reason.QUEUE_WAIT.value]
    events = [e for e in events if e.reason != Reason.QUEUE_WAIT.value]
    failure_lines = startup_lines + result_lines + delivery_lines + failure_lines + queue_lines
    if not events:
        return "\n".join(failure_lines)
    latest: dict[str, StopEvent] = {}
    for e in sorted(events, key=lambda x: (x.ts, x.id)):
        latest[e.frm] = e
    lines = [f"⚠ {len(latest)} agent(s) WORKING UNTRACKED — they have NOT stopped. "
             f"Each has been acting with an EMPTY HOOK (no open item assigned) and "
             f"was warned in its own context first. Untracked work is invisible to "
             f"you and does not survive their session: give each one an item "
             f"(`st go <id> <agent>`), or confirm the work is legitimately "
             f"untracked and say so:"]
    for name in sorted(latest):
        e = latest[name]
        rose = " (ROSE: its lead was unreachable)" if e.rose else ""
        # _age already carries its own "ago" (and "age unknown" for an unstamped
        # event, which must NOT get one appended) — do not add a second.
        lines.append(f"  - {name} — empty hook as of {_age(e.ts, now)}{rose}")
    return "\n".join(failure_lines + lines)


def _compose_reason(events: list[StopEvent], verdicts: dict, now: float,
                    deferred: int = 0,
                    current_items: dict[
                        str, tuple[str | None, str | None]
                    ] | None = None, *, pool: bool = False) -> str:
    """One line per AGENT, not per event — and every line carries the three facts
    the old payload lacked: when, what it held, and whether it is free now.

    Collapsing by agent is not cosmetic. kelly emitted TWO events for one
    continuous stretch of work (turn boundaries), and two lines saying "kelly
    stopped" invite two decisions about one agent. The latest event wins; the
    count is still printed, because "this agent turned over 3 times" is itself a
    signal and hiding it would trade one wrong impression for another.

    GOVERNANCE alerts (untracked work) are split OUT to their own section first —
    they are not stops, and the header below would misdescribe them.
    """
    gov = [e for e in events if is_governance(e.reason)]
    events = [e for e in events if not is_governance(e.reason)]
    head = _compose_governance(gov, now)
    if not events:
        # Nothing but alerts. Return the section alone rather than an empty
        # "0 agent(s) stopped" header over it.
        return head
    latest: dict[str, StopEvent] = {}
    counts: dict[str, int] = {}
    for e in sorted(events, key=lambda x: (x.ts, x.id)):
        counts[e.frm] = counts.get(e.frm, 0) + 1
        latest[e.frm] = e                          # sorted -> last one wins
    handle = (f"start an ephemeral job for eligible work, {job_first.command()} / "
              "leave it on its lane / escalate" if pool else "absorb / delegate / escalate")
    lines = ([head, ""] if head else []) + [
             f"{len(latest)} agent(s) stopped — handle each ({handle}); "
             f"they will NOT be redelivered. A stop is a TURN boundary, "
             f"so `now:` is the pane verdict taken just now, and it is the one to "
             f"act on:"]
    for name in sorted(latest):
        e = latest[name]
        tag = f" (ROSE: {e.reason})" if e.rose else (f" [{e.reason}]" if e.reason else "")
        # Shell custody is informational, never a reason to leave a prompt idle.
        if e.shells:
            tag += f" — {e.shells} background shell(s) running"
        # PAST THE CYCLE THRESHOLD (aegis-h562), from the latest event's own
        # reading. The difference between "gennaro stopped" and "gennaro stopped as
        # a wall": a destination that hands the next item to a past-threshold agent
        # is piling onto one that must cycle first. context_k is None when the stop
        # was mid-turn (no footer) — not reported, so not asserted. Raw depth, no
        # "% of limit" — 400k is a cycle point, not the ceiling.
        if e.context_k is not None and e.context_k >= CYCLE_THRESHOLD_K:
            # Coordinator-facing, and it must name the SAME verb as the
            # agent-facing texts. A coordinator who reads "/clears" here tells an
            # agent to /clear — which is how the wrong primitive survived every
            # previous fix to the agent half (aegis-x6yoq).
            tag += (f" — PAST THE 400k CYCLE THRESHOLD at {int(e.context_k)}k: do "
                    f"NOT hand it the next item until it "
                    f"{handoff_text.coordinator_tag()}")
        more = f" ({counts[name]} events)" if counts[name] > 1 else ""
        # BLOCKED ON A QUESTION (aegis-qxc2). The bare verdict `waiting` is already
        # better than the `?` it replaces, but a coordinator reading this line is
        # deciding what to DO, and "waiting" alone does not say that the thing it is
        # waiting for is THEM. Spelled out here rather than left to be inferred,
        # because the whole failure was 7 stalled workers looking like 7 busy ones
        # and two of them sitting an hour on questions that were already answered.
        if verdicts.get(name) == triage.WAITING:
            tag += (" — BLOCKED ON A QUESTION in its pane: it is stopped until "
                    "someone answers. Answer it, or tell it to put the decision on "
                    "the item and carry on")
        age = _age(e.ts, now)
        current = (current_items or {}).get(name)
        lines.append(f"  - {name} stopped {age} — now: "
                     f"{verdicts.get(name, '?')} · "
                     f"{_item_note(e, age, current)}{tag}{more}")
        if e.detail and "Stop intent (Jev inferred, as of stop):" in e.detail:
            # A new anchor supersedes the action; keep this explicitly historical.
            stale = current is not None and current != _item_snapshot(e)
            lines.append("    " + ("Historical, recheck before acting: " if stale else "")
                         + e.detail)
    return "\n".join(lines)


def pending_for_stop(root, events, me, role):
    """Retire recorded lifecycle results before they can force a block.

    A queued event can outlive the writer that routed it to the lead. Use
    the job ledger, never the truncated message, and keep ambiguous events.
    """
    batch = list(events.pending(me))
    if role != "lead" or not batch:
        return batch
    from . import ephemeral as eph

    retired = set()
    for event in batch:
        if event.reason != eph.RESULT_REASON or not event.item:
            continue
        try:
            rec = eph.read(root, event.frm)
            if (rec and rec["name"] == event.frm and rec["item"] == event.item
                    and rec["administrator"] != me
                    and rec["result"]["verdict"] in eph.VERDICTS
                    and rec["report_evidence"]["state"] == "posted"
                    and rec["report_evidence"]["item"]
                    and eph.lifecycle_route(rec) == eph.LIFECYCLE):
                retired.add(event.id)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, eph.Refused):
            continue
    if retired:
        events.drain(me, lambda e: e.id in retired)
    return [event for event in batch if event.id not in retired]


def discard_busy(events, me: str, busy: set, candidates=None) -> list:
    """Consume obsolete turn-boundary notices, preserving urgent events.

    A busy pane supersedes an ordinary stop regardless of its age. Leaving it
    pending (or delivering it after a timer) manufactures administrator work.
    FilesEvents retains the consumed record for audit; nothing is deleted.
    """
    if not busy:
        return []
    candidates = list(events.pending(me)) if candidates is None else candidates
    ids = {e.id for e in candidates if e.frm in busy
           and not is_governance(e.reason) and not e.rose}
    dropped = events.drain(me, lambda e: e.id in ids)
    if dropped:
        print(f"stop_event: discarded {len(dropped)} obsolete busy stop(s): "
              + ", ".join(sorted({e.frm for e in dropped})), file=sys.stderr)
    return dropped


def _stop_pool(root):
    """Return declaration and a launchable pool snapshot, without remote probes."""
    from . import config, ephemeral, harness, job_profiles
    if not root:
        return False, None
    cfg, error = config.load_or_default(root)
    if error or not cfg.ephemeral.declared:
        return False, None
    state = ephemeral.pool_state(root)
    policy = ephemeral.pooled(cfg.ephemeral, state)
    default = policy.harness_by_job.get("task", job_profiles.HARNESS["task"])
    balanced = ephemeral.BALANCE_HARNESSES
    lanes = balanced if default in balanced else (default,)
    known = {h.name for h in harness.all_harnesses()}
    caps = {h: ephemeral.harness_cap(policy, h) for h in lanes if h in known}
    if (ephemeral.pool_refusal(state) or policy.max_agents <= 0
            or ephemeral.job_cap(policy, "task") == 0 or not any(caps.values())):
        return True, None
    return True, (state, policy.max_agents, default, caps, policy.priority_slots)


def _lane_decision(root, holder, item):
    # Pool availability controls advice independently of the holder's decision.
    snapshot = json.dumps([holder, item.id, item.status, sorted(item.labels),
                           item.assignee, item.priority, item.blocker_kind,
                           sorted(item.open_blockers), item.unreadable_deps])
    key = hashlib.sha256(json.dumps([holder, item.id]).encode()).hexdigest()
    path = root / "stop-lanes" / (key + ".json")
    return path, hashlib.sha256(snapshot.encode()).hexdigest()


def _lane_silenced(root, holder, item, now):
    path, stamp = _lane_decision(root, holder, item)
    try:
        saved = json.loads(path.read_text())
        if isinstance(saved, dict):
            at = saved.get("at")
            if (saved.get("stamp") == stamp and type(at) in (int, float)
                    and now - 86400 < at <= now):
                return True
    except (OSError, ValueError):
        pass
    return False


def _leave_on_lane(root, reg, me, holder, ident):
    from .files import write_json_atomic
    try:
        if reg.get(me).role != "administrator":
            raise ValueError("only the administrator can decide stop advice")
        item = _plate_reader(root, require_complete=True, owners=[holder])(holder)
        if not item or item.id != ident or not workflow.job_item(item):
            raise ValueError("current plate does not match eligible work")
        path, stamp = _lane_decision(root, holder, item)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"stamp": stamp, "at": time.time()})
    except (OSError, LookupError, ValueError, RuntimeError, CouldNotLook) as exc:
        print(f"leave-on-lane: {exc}", file=sys.stderr)
        return 1
    return 0


def _drain(events: FilesEvents, me: str, reg=None, panes=None,
           shows_ready_ui=None, awaiting_answer=None, *, plate=None, rank=None,
           stood_down: bool = False, stopped=None, event_ids=None, root=None,
           told: list | None = None) -> int:
    """Deliver MY events — minus the ones whose sender is still working. For an
    administrator, also append a prioritized workflow over fleet state.

    reg/panes/shows_ready_ui are optional so a caller with no pane backend still
    gets delivery (verdicts read `?`). Without them nothing is discarded: refusing
    to deliver on the strength of a check we did not run would be worse than the
    bug being fixed. plate/rank feed the admin's prioritized workflow.

    HIBERNATE IS NOT HERE. It was, briefly, and that was the bug: a gate inside
    the drain cannot see the second Stop hook that blocks the same stop. The
    decision moved to stop_policy, which weighs every rank at once.

    `stood_down` IS here, and that is not the same mistake: it never decides
    whether to block, it only stops the enrichment demanding dispatch the operator
    has already declined (#29). The events themselves are delivered either way.
    `stopped` is the same shape, per agent — a `st agent stop` record reader (stopped.py).
    `told` collects the stops this block reports as an idle agent with no open item.
    """
    now = time.time()
    verdicts: dict[str, str] = {}
    candidates = None
    if reg is not None and panes is not None and shows_ready_ui is not None:
        candidates = [e for e in events.pending(me)
                      if event_ids is None or e.id in event_ids]
        for ev in candidates:
            if ev.frm not in verdicts:
                try:
                    verdicts[ev.frm] = _liveness(reg, panes, shows_ready_ui, ev.frm,
                                                awaiting_answer)
                except Exception as exc:
                    verdicts[ev.frm] = "?"
                    print(f"stop_event: liveness unreadable for {ev.frm}: {exc!r}",
                          file=sys.stderr)
        discard_busy(events, me, {name for name, state in verdicts.items()
                                  if state == triage.BUSY}, candidates)
    ids = {e.id for e in candidates} if candidates is not None else event_ids
    # Tracker/workflow enrichment can outlive the hook deadline during an
    # outage. Preview first: marking delivery before those reads loses the
    # report when the hook is killed without ever emitting its block payload.
    got = [e for e in events.pending(me) if ids is None or e.id in ids]
    if not got:
        return 0
    # The event's item fields are a stop-time snapshot, while the pane verdict
    # above is read at drain time.  Re-read the tracker at that same drain seam
    # so disagreements are visible instead of rendering stale and live facts as
    # one current line (aegis-35tdl).  A failed read is explicit, never "empty".
    declared, snapshot = _stop_pool(root)
    leave = set()
    suggest = set()
    observed = {}
    current_items: dict[str, tuple[str | None, str | None]] = {}
    if plate is not None:
        for name in {e.frm for e in got if not is_governance(e.reason)}:
            try:
                item = plate(name)
                current_items[name] = ((item.id, item.status)
                                       if item else (None, None))
                observed[name] = item
            except Exception:                    # noqa: BLE001
                current_items[name] = (None, "?")
                continue
            if item and root and _lane_silenced(root, name, item, now):
                leave.add((name, item.id))
                continue
            if not snapshot or (item and not workflow.job_item(item)):
                continue
            suggest.add(name)

    def header_pool(batch):
        return bool(snapshot and (plate is None or any(e.frm in suggest for e in batch)))

    def workflow_plate(name):
        # Advice and the stop header must describe the same item revision.
        return observed[name] if name in observed else plate(name)

    reason = _compose_reason(got, verdicts, now,
                             current_items=current_items, pool=header_pool(got))
    # ADMIN ENRICHMENT: only when a stop event actually fired (rides BLOCK-ONCE),
    # so a persistently-idle fleet can never re-block the admin every stop. A bare
    # _drain(events, me) is unaffected — the gate is inside _compose_workflow.
    if reg is not None and panes is not None:
        # Only STOPS feed the workflow. fold_events reads an event as "this agent
        # stopped" (it will even mint a STOPPED candidate for a sender with no
        # card), and an untracked-work alert means the opposite — folding one in
        # would put a working agent in the admin's free-to-dispatch column.
        extra = _compose_workflow(reg, panes, workflow_plate if plate else None, rank,
                                  [e for e in got if not is_governance(e.reason)], me,
                                  stood_down=stood_down, stopped=stopped, now=now,
                                  verdicts=verdicts, pool=declared,
                                  jobs_available=bool(snapshot), leave_on_lane=leave,
                                  root=root)
        if extra:
            reason = reason + "\n\n" + extra
    payload = json.dumps({"decision": "block", "reason": reason})
    # Claim only this prepared batch. A report arriving during enrichment must
    # wait for its own liveness check; another reader may have claimed an old
    # report while we were preparing it. Never repeat that reader's delivery or
    # include workflow advice derived from the superseded batch.
    prepared_ids = {e.id for e in got}
    claimed = events.drain(me, lambda e: e.id in prepared_ids)
    if not claimed:
        return 0
    idle = _reported_idle(claimed, verdicts, current_items)
    if {e.id for e in claimed} != prepared_ids:
        try:
            reason = _compose_reason(claimed, verdicts, now,
                                     current_items=current_items, pool=header_pool(claimed))
        except Exception as exc:  # noqa: BLE001
            # These receipts are already committed. Preserve the claimed
            # results without replaying another reader's share of the batch.
            warn_delivery(f"stop_event: partial batch render failed ({type(exc).__name__})")
            reason = "\n".join(
                f"{e.id} {e.frm} {e.reason or 'stop'} {e.item or '?'} {e.detail or ''}"
                for e in claimed)
            idle = []                            # this text names no pane verdict
        payload = json.dumps({"decision": "block", "reason": reason})
    # Deliver to the MODEL via the block protocol. reason, never systemMessage.
    print(payload, flush=True)
    if told is not None:
        told.extend(idle)
    return 0


# Any of these on the visible screen means the program's model calls fail or are
# being retried. The runtime's own banner checks read the last rows only and know
# fewer wordings. A healed banner or a quoted one costs a line the administrator
# also got before, never a lost worker. This list is a second look, NOT the proof:
# it once was, and a codex lead with an expired login or no credits passed it.
_CALLS_FAIL = re.compile(
    r"login expired|/login\b|limit reached|hit your .{0,40}limit|api error"
    r"|reconnecting(?:\.\.\.|…)", re.I)
# Codex starts EVERY error cell with this mark in the first column, whatever the
# sentence says (codex-rs/tui/src/history_cell/notices.rs, new_error_event). What
# the model writes is indented, so a quoted mark is not one.
_CODEX_ERROR = re.compile(r"^■", re.M)
# First column of what the program itself wrote: a claude or codex message or tool
# call, and the line each of them draws when a turn is over.
_ANSWER_MARKS = ("●", "⏺", "•", "✻", "▸")


def _ends_on_an_answer(plain: str) -> bool:
    """Is the last thing above the input box something the program answered? A
    prompt nobody answered, a warning, the tail of a long error, a fresh or cleared
    session and every shape not known here are not: they prove nothing."""
    rows = plain.splitlines()
    box = max((i for i, row in enumerate(rows)
               if row.lstrip()[:1] in triage._PROMPT_GLYPHS and row.strip()), default=0)
    for row in reversed(rows[:box]):
        if row.strip() and not row[0].isspace() and row[0] != "─":
            return row[0] in _ANSWER_MARKS
    return False


def _failures_are_seen(root, panes, card) -> bool:
    """Would a failed model call of this program show? "No failure on record" is
    evidence only where the hook that writes the record runs. Codex has no such
    hook and marks each error on its screen; any other program is not understood."""
    from . import harness, stop_failure
    program = harness.running_name(panes.cmdline(card.pane))
    return program == "codex" or (program == "claude" and stop_failure.verify_wiring(
        root, card.name, card.pane, panes.cmdline) == "verified")


def _proven_able(root, panes, card, states) -> bool:
    """Does the PROGRAM in this card's pane answer as able to work, in one of
    `states`? A pane that exists proves nothing: a worker was once hidden from
    the administrator while its lead's pane held a bare shell, a login that had
    expired or a spent usage budget. Everything unread or unclear is False."""
    from . import feed_check, stop_failure
    try:
        if root is None or card.retired or not card.pane or not panes.exists(card.pane):
            return False
        # shell_foreground reads "could not ask" as "no shell"; a proof cannot.
        foreground = panes.foreground(card.pane)
        if not foreground or foreground in SHELL_COMMANDS:
            return False
        if (stop_failure.state(root, card.name) not in ("", stop_failure.RECOVERED)
                or feed_check.haul_hold_reason(root, card.name)
                or not _failures_are_seen(root, panes, card)):
            return False
        screen = panes.capture(card.pane, attrs=True)
        plain = triage.strip_attrs(screen)
        if _CALLS_FAIL.search(" ".join(plain.split())) or _CODEX_ERROR.search(plain):
            return False
        # work_state reads "no input box on screen" as idle, so a startup banner or
        # the last footer row alone passed for a lead that could take work.
        if triage.input_state(screen) not in (triage.INPUT_EMPTY, triage.INPUT_PLACEHOLDER):
            return False
        runtime = ClaudeRuntime(panes, lambda _card: None, root=root)
        state = triage.work_state(
            screen, runtime.shows_ready_ui(plain),
            awaiting=runtime.awaiting_answer(plain), auth_dead=runtime.auth_dead(plain),
            limited=runtime.limit_reached(plain))
        return state in states and (state == triage.BUSY or _ends_on_an_answer(plain))
    except Exception as exc:  # noqa: BLE001 — an unread pane is no proof
        print(f"stop_event: {card.name} not proven able to work ({type(exc).__name__})",
              file=sys.stderr)
        return False


#: How long a told lead keeps its idle worker off the administrator's list. A lead
#: that did nothing with it, or lost the text to a cleared context, must not hide
#: the worker for good.
TOLD_FOR = 30 * 60


def _reported_idle(events, verdicts, items) -> list[tuple[str, float]]:
    """(agent, stop time) of each plain stop that the block renders as `now: idle`
    with no open item. Only the newest stop of an agent is rendered."""
    latest = {e.frm: e for e in sorted(events, key=lambda e: (e.ts, e.id))
              if not is_governance(e.reason)}
    return [(e.frm, e.ts) for e in latest.values()
            if e.ts and not e.reason and not e.rose
            and verdicts.get(e.frm) == triage.IDLE and items.get(e.frm) == (None, None)]


def _told_path(root, worker) -> Path:
    return Path(root) / "idle-told" / (hashlib.sha256(worker.encode()).hexdigest() + ".json")


def _record_told(root, me, told) -> None:
    """Keep that `me` was told of these idle agents. Called only after the block
    left this process: the delivered mark of an event is set BEFORE its text is
    printed, so a hook killed in between looks delivered and told nobody."""
    from .files import write_json_atomic
    from .stop_failure import _launch
    try:
        for worker, stop in told:
            path = _told_path(root, worker)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(path, {"lead": me, "stop": stop, "at": time.time(),
                                     "launch": _launch(root, me)})
    except OSError as exc:                       # the administrator keeps the worker
        print(f"stop_event: told record not written ({type(exc).__name__})", file=sys.stderr)


def _record_answered(root, me) -> None:
    """`me` ended a turn: its model calls worked after all it was told before. Both
    programs skip the Stop hooks of a turn that an API error ended. Called before
    this stop is delivered, so a block cannot count as the answer to itself. The
    reader compares the launch: the answer of a later launch is none."""
    from .files import write_json_atomic
    for path in (Path(root) / "idle-told").glob("*.json"):
        try:
            saved = json.loads(path.read_text())
            if saved["lead"] == me:
                write_json_atomic(path, {**saved, "answered": True})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"stop_event: told record not read ({type(exc).__name__})", file=sys.stderr)


def _was_told(root, lead: str, worker: str, newest_stops, last_tool) -> bool:
    """Was THIS session of `lead` told of the worker's newest stop, recently, and
    did its model answer since: a turn that ended, or a tool call in a turn that
    still runs? A lead whose login or credits ran out shows a healthy input box,
    so a screen without a known error was never proof that it heard. A later stop
    of the worker is a new idle time that nobody has reported yet."""
    from .stop_failure import _launch
    try:
        saved = json.loads(_told_path(root, worker).read_text())
        return (saved["lead"] == lead and 0 <= time.time() - saved["at"] < TOLD_FOR
                and saved["launch"] == _launch(root, lead) != "UNKNOWN"
                and saved["stop"] == newest_stops()[worker]
                and (saved.get("answered") is True
                     or last_tool().get(lead, 0) > saved["at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _held_by_told_lead(root, reg, panes, agents, candidates, events) -> dict[str, str]:
    """Idle worker -> its lead, only where that lead WAS told of it, answered since
    and is PROVEN alive: its program is able to work and its running hooks will
    drain. A stop that was routed here is never taken off the list, whoever leads
    its sender: it can be older than the one the lead was told of."""
    if root is None:
        return {}
    from . import stats
    cards, senders = {a.name: a for a in agents}, {e.frm for e in events}
    newest_stops = cache(FilesEvents(Path(root) / "events").latest_by_sender)
    last_tool = cache(lambda: stats.last_activity(root, kind="tool") or {})
    drains = _lead_is_up(reg, panes)
    alive = cache(lambda name: _proven_able(root, panes, cards[name], (triage.IDLE, triage.BUSY))
                  and bool(drains(name)))
    held = {}
    for c in candidates:
        lead = getattr(cards.get(c.agent), "reports_to", None)
        if (lead not in cards or c.state != workflow.AgentState.IDLE or c.rose
                or c.agent in senders):
            continue
        try:
            if (_was_told(root, lead, c.agent, newest_stops, last_tool) and alive(lead)
                    and _proven_able(root, panes, cards[c.agent], (triage.IDLE,))):
                held[c.agent] = lead
        except Exception as exc:  # noqa: BLE001 — must never cost the stops
            print(f"stop_event: lead {lead} UNKNOWN ({type(exc).__name__})", file=sys.stderr)
    return held


def _compose_workflow(reg, panes, plate, rank, events, me: str, *,
                      stood_down: bool = False, stopped=None,
                      now: float | None = None, verdicts: dict | None = None,
                      pool: bool = False, jobs_available=True,
                      leave_on_lane=frozenset(), root=None) -> str:
    """Admin-only: a prioritized workflow over fleet state, appended to the drained
    stop events. Returns '' for a non-admin, or when nothing is actionable. NEVER
    raises — a down ranker degrades to the rule-based order; the hook must idle or
    deliver, never wedge on a backend."""
    try:
        if reg.get(me).role != "administrator":
            return ""
    except LookupError:
        return ""                                 # unknown identity -> no enrichment
    # A short roster is still worth prioritizing, but it must SAY it is short: the
    # workflow below has no other way to show that crew members are missing from it.
    try:
        roster = reg.all()
        try:
            cards = roster.exact()
        except PartialAnswer:
            cards = roster.at_least()
            print(f"  note: crew roster is PARTIAL ({roster.note() or 'capped read'}); "
                  "this workflow covers only the cards that were read", file=sys.stderr)
        agents = [a for a in cards if a.name != me]   # never prioritize itself
    except OSError as exc:
        agents = []                               # no crew dir -> events-only workflow
        print(f"  note: crew registry UNREADABLE ({type(exc).__name__}); "
              "this workflow covers events only", file=sys.stderr)
    candidates = workflow.classify(agents, panes, plate,
                                   stopped=stopped, now=now)
    candidates = workflow.fold_events(
        candidates, events, ready={name for name, state in (verdicts or {}).items()
                                   if state == triage.IDLE})
    # A stood-down fleet is fed by nobody, so there is nothing to leave to a lead.
    held = {} if stood_down else _held_by_told_lead(root, reg, panes, agents,
                                                    candidates, events)
    if held:
        candidates = [c for c in candidates if c.agent not in held]
        print("  note: idle worker(s) their own lead was told of: " + ", ".join(
            f"{name} ({lead})" for name, lead in sorted(held.items())), file=sys.stderr)
    try:
        # `at_least()`, not `exact()`: a partial weighting is USABLE here — the
        # rule-based order still stands underneath it and an unweighed candidate
        # simply keeps its rule position. `exact()` would raise on the ordinary
        # case (any candidate without a mod::sym title) and degrade a haul that
        # was working. The caveat is what we surface instead (aegis-q0bzh).
        weighed = (rank or NullRanker()).weigh(candidates)
        candidates = weighed.at_least()
        note = weighed.note()
        if note:
            print(f"  note: {note}", file=sys.stderr)
    except RankUnavailable:
        pass                                      # degrade to the rule-based order
    return workflow.prioritize(candidates, stood_down=stood_down, pool=pool,
                               jobs_available=jobs_available, leave_on_lane=leave_on_lane).render()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    from .inbox_snapshot import observation
    from .job_ssh import use_peer_path
    use_peer_path()
    with observation(), declared_command("haul" if args and args[0] == "haul" else "stop_event"):
        return _main(args)


def _main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = argv[0] if argv else ""
    if mode == "leave-on-lane" and (len(argv) != 3 or "--root" in argv):
        print("usage: python -m shantytown.stop_event leave-on-lane HOLDER ITEM", file=sys.stderr)
        return 2
    if mode not in ("send", "drain", "haul", "leave-on-lane"):
        print("usage: python -m shantytown.stop_event send|drain|haul [--root DIR]",
              file=sys.stderr)
        return 2
    # A protected job has no controller tmux socket or shared hold ledger.
    # Resolve the kernel-bound principal before any environment/card fallback.
    from . import job_launch
    from .actor_identity import IdentityError
    try:
        bound = job_launch.local_job()
        if bound:
            spec, _digest = bound
            root = Path(spec['root'])
            if '--root' in argv and _root(argv).resolve() != root:
                raise IdentityError('stop root differs from protected job binding')
            if mode == 'leave-on-lane':
                return 1
            if mode != 'send':
                return 0  # jobs neither drain crew messages nor advance a haul
            return 1 if _ephemeral_bounds(root, spec['principal'], None) == 'unproved' else 0
    except (IdentityError, OSError, ValueError) as error:
        print(f'stop_event: protected job identity UNKNOWN: {type(error).__name__}', file=sys.stderr)
        print(json.dumps({'decision': 'block', 'reason':
              'Protected job turn identity is unproved. Stop work for controller recovery.'}))
        return 1
    me_env = os.environ.get("SHANTY_AGENT")
    if not me_env:
        print("stop_event: $SHANTY_AGENT is unset — cannot resolve identity",
              file=sys.stderr)
        return 1
    root = _root(argv)
    # A HALTED FLEET IS NOT WOKEN (aegis-c3wr). `send` still records the stop so
    # nothing is lost; `drain` and `haul` are the paths that re-woke a stopped
    # administrator and fed a halted lead. They resume when the halt lifts.
    if mode in ("drain", "haul"):
        from . import halt
        if halt.active(root) is not None:
            return 0
    reg = FilesRegistry(root / "crew")
    events = FilesEvents(root / "events")
    panes = Tmux(socket=declared_socket(root))
    me = _stop_identity(reg, panes, me_env)
    if me is None:
        return 1
    if mode == "leave-on-lane":
        return _leave_on_lane(root, reg, me, argv[1], argv[2])
    # n0wc: every Stop runs send, haul and (leads) drain as separate processes,
    # and each read the owner plate with exact projections: about 10 /query per
    # stop, about 20 s each when Quipu read dispatch is saturated. Inside the
    # hook scope, complete owner projections are shared for at most the stale
    # TTL (own writes invalidate) and each read gets one attempt: an
    # unreadable plate is UNKNOWN, never a retry loop. Claims stay exact.
    from .owner_display_cache import hook_reads
    with hook_reads():
        from . import notice_bundle
        told = []
        if mode == "drain":
            _record_answered(root, me)
        if mode in ("drain", "haul") and notice_bundle.database(root).exists():
            status = notice_bundle.stop_turn(
                root, me, lambda: _dispatch(mode, reg, events, panes, me, root, told))
        else:
            status = _dispatch(mode, reg, events, panes, me, root, told)
        if told:
            # Here, not in _drain: stop_turn holds the block back until it returns.
            _record_told(root, me, told)
        return status


def _dispatch(mode, reg, events, panes, me, root, told=None) -> int:
    if mode == "send":
        result = _send(reg, events, panes, me, root)
        from . import agent_hold
        agent_hold.finish_turn(root, me)
        return result
    if mode == "haul":
        # ONE read of the hook payload, shared by the spec boundary and the
        # Stop advice. Reading it twice left the second reader an empty stream
        # and wrote a NULL session identity on every such Stop (aegis-zxor).
        from .stop_policy import read_hook_payload
        payload = read_hook_payload()
        if _lost_starts_took_the_stop(root, me, reg):
            return 0
        try:
            from . import config
            cfg, _error = config.load_or_default(root)
            # A failed reminder must not skip the independent spec boundary.
            if cfg.overdue_enabled and getattr(cfg, "overdue_external_unlocks", False):
                try:
                    from .lapsed_blocks import digest
                    if not _ceiling_took_the_stop(root, me)[0]:
                        owner = None if reg.get(me).role == "administrator" else me
                        reminder, _ = digest(root, owner=owner, stop=True)
                        if reminder:
                            print(json.dumps({"decision": "block", "reason": reminder}))
                            return 0
                except Exception as error:
                    print(f"lapsed blocks UNKNOWN: {type(error).__name__}", file=sys.stderr)
            if cfg.overdue_enabled and cfg.overdue_spec_changes:
                if _ceiling_took_the_stop(root,me)[0]:
                    return 0
                from .spec_boundary import at_boundary
                notice = at_boundary(root,me,reg,hook=payload or None)
                if notice:
                    print(json.dumps({"decision":"block","reason":notice}))
                    return 0
        except Exception as error:
            print(f"spec boundary UNKNOWN: {type(error).__name__}; no repeated wake", file=sys.stderr)
        return _haul(reg, panes, me, root, payload=payload)
    # shows_ready_ui is the RUNTIME's marker check (triage stays runtime-blind).
    # It reads only the screen, so the settings resolver it never calls is None.
    runtime = ClaudeRuntime(panes, lambda card: None, root=root)
    # Wire the fleet-state readers + ranker so an administrator's drain is enriched
    # with a prioritized workflow (a lead's/worker's is unaffected — the gate is
    # inside _compose_workflow). Ranker is opt-in: NullRanker (no backend, the
    # default) unless SHANTY_RANKER=policy asks for Yupana/Quipu weighting.
    # Share one exact roster across event display and admin workflow. A failed
    # roster discovery stays UNKNOWN; it must not fan out into per-owner reads.
    event_ids = None
    try:
        role = reg.get(me).role
        batch = pending_for_stop(root, events, me, role)
        event_ids = frozenset(event.id for event in batch)
        owners = {me, *(event.frm for event in batch)}
        if role == "administrator":
            owners.update(agent.name for agent in reg.all().exact())
        plate = _plate_reader(root, require_complete=True, owners=sorted(owners))
    except (LookupError, OSError, PartialAnswer) as error:
        if event_ids is None:
            event_ids = frozenset(e.id for e in events.pending(me))
        failure = f"stop roster unreadable: {type(error).__name__}"
        print(failure, file=sys.stderr)

        def plate(_who):
            raise RuntimeError(failure)
    rank = PolicyRanker() if os.environ.get("SHANTY_RANKER") == "policy" else NullRanker()
    return _drain(events, me, reg, panes, runtime.shows_ready_ui,
                  runtime.awaiting_answer, plate=plate, rank=rank,
                  stood_down=_stood_down(root),
                  stopped=FilesStops(root / "stopped").at, event_ids=event_ids, root=root,
                  told=told)


def _stop_identity(reg, panes, me_env: str) -> str | None:
    """Refuse when the launch environment disagrees with physical pane ownership.

    Stop hooks select hauls and claim what they select.  ``SHANTY_AGENT`` alone
    is therefore not attribution metadata: a leaked value can hand one card
    another card's work and stamp the resulting tracker write with the wrong
    actor.  In tmux, the registry's pane owner is an independent identity rail.
    Outside tmux, preserve the existing environment fallback.  A present but
    unresolvable pane marker is different: Remote Control daemons can retain a
    stale ``TMUX_PANE``, so trusting the environment there recreates the leak.
    """
    pane_id = os.environ.get("TMUX_PANE")
    if not pane_id:
        return me_env
    try:
        session = panes.session_name(pane_id)
        owners = [card.name for card in reg.all().exact()
                  if card.pane == session]
    except Exception as exc:
        print(f"stop_event: REFUSED: could not resolve pane identity ({exc}); "
              "served and claimed nothing", file=sys.stderr)
        return None
    if not session or len(owners) != 1:
        print("stop_event: REFUSED: current tmux pane has no unique registry "
              "owner; served and claimed nothing", file=sys.stderr)
        return None
    me_pane = owners[0]
    if me_pane != me_env:
        print(f"stop_event: REFUSED identity disagreement: "
              f"$SHANTY_AGENT={me_env}, pane owner={me_pane}; "
              "served and claimed nothing", file=sys.stderr)
        return None
    return me_env


def _stood_down(root) -> bool:
    """`[fleet] stood_down`, or False if the file is missing/unreadable.

    FAILS TOWARD THE FULL LIST deliberately: a config we could not read must not
    silence the admin's workflow. The stand-down suppresses instructions, so an
    unreadable file suppressing them would be a config typo quietly turning the
    enrichment off — the failure mode #29 is about, one layer down.
    """
    from . import config
    from . import window
    try:
        if window.active(root) is not None:
            return True
        cfg, _err = config.load_or_default(root)
        return bool(cfg.fleet.stood_down)
    except window.WindowUnreadable:
        # An unreadable maintenance lease fails CLOSED. Resuming feed because the
        # ledger is malformed can relaunch into the exact window it was guarding.
        return True
    except Exception:      # noqa: BLE001 — config stand-down remains fail-open
        return False



if __name__ == "__main__":
    raise SystemExit(main())
