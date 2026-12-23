"""The HAUL advance: a worker's assigned queue feeds ITSELF at its own stop.

The design bead's core contract, each clause a test: advance only on evidence
the anchor finished (a stop is a turn boundary, not an idle agent); the next
bead arrives as the Stop-hook block reason (the same model-reaching protocol
drain and the Rule Zero gate use); the 600k handoff line (60% of the window)
stops the feed and instructs the reset instead; everything fails OPEN — a
broken advance must never trap a worker at its own stop.
"""
from __future__ import annotations

from shantytown.answer import Answer
import json

import pytest

from shantytown import stop_event
from shantytown.protocols import Agent


class _Reg:
    def __init__(self, cards):
        self._c = {a.name: a for a in cards}
    def get(self, name):
        return self._c[name]
    def all(self):
        return Answer.complete_read(list(self._c.values()), how="test registry")


class _Panes:
    def __init__(self, screens=None):
        self._screens = screens or {}
    def exists(self, pane):
        return pane in self._screens
    def capture(self, pane, history=0, attrs=False):
        return self._screens.get(pane, "")


WORKER = Agent(name="billy", role="worker", pane="p-b")
SATURATED_PANE = ("❯ \n"
                  "                  new task? /clear to save 650.0k tokens\n"
                  "  ⏵⏵ bypass permissions on (shift+tab to cycle)")


def _bd(monkeypatch, ready=None, in_progress=None, fail=False, claims=None):
    """Stub the two bd reads + the claim write the advance makes."""
    # **kw, not fixed arity: _bd_json gained root/reg when the stop-hook haul
    # path was routed to br (aegis-mxgzh). A fixed-arity double raises
    # TypeError into the caller's fail-open, so the haul silently produces
    # no block and the assertion fails on None rather than on the behaviour.
    def fake(args, cwd, **kw):
        if fail:
            raise RuntimeError("bd unreachable")
        if args[0] == "ready":
            return ready or []
        if args[0] == "list":
            return in_progress or []
        if args[0] == "update":
            (claims if claims is not None else []).append(args[1])
            return []
        raise AssertionError(args)
    monkeypatch.setattr(stop_event, "_bd_json", fake)


def _run(monkeypatch, capsys, reg=None, panes=None, **bd):
    _bd(monkeypatch, **bd)
    rc = stop_event._haul(reg or _Reg([WORKER]), panes or _Panes({"p-b": "❯ "}),
                          "billy", None)
    out = capsys.readouterr().out.strip()
    return rc, (json.loads(out) if out else None)


def test_anchor_closed_and_queue_ready_feeds_the_next_bead(monkeypatch, capsys):
    claims = []
    rc, block = _run(monkeypatch, capsys, claims=claims,
                     ready=[{"id": "aegis-2", "title": "next up",
                             "assignee": "beads_aegis/crew/billy"}])
    assert rc == 0
    assert block["decision"] == "block"
    assert "aegis-2" in block["reason"] and "HAUL" in block["reason"]
    assert "Yours to work" in block["reason"]
    assert claims == ["aegis-2"], "the fed bead is claimed in_progress"


def test_stop_skips_ready_assignment_with_open_native_blockers(monkeypatch, capsys):
    claims = []
    ready = [
        dict(id="waiting", assignee="billy", open_blockers=["parent.20", "other"]),
        dict(id="available", assignee="billy", open_blockers=[]),
    ]
    rc, block = _run(monkeypatch, capsys, ready=ready, claims=claims)
    assert rc == 0
    assert claims == ["available"]
    assert "available" in block["reason"]
    assert "waiting" not in block["reason"]


def test_an_active_anchor_is_a_turn_boundary_allow_silently(monkeypatch, capsys):
    """Claude owns its turn loop, so its mid-work stops remain silent."""
    rc, block = _run(monkeypatch, capsys,
                     ready=[{"id": "aegis-2", "assignee": "billy"}],
                     in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    assert rc == 0 and block is None


def test_a_codex_active_anchor_blocks_with_resume_not_new_work(monkeypatch, capsys):
    """Codex otherwise exits after the turn and its active bead hides it from tend."""
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    rc, block = _run(
        monkeypatch, capsys, reg=_Reg([codex]),
        in_progress=[{"id": "aegis-1", "title": "finish me", "assignee": "billy"}],
    )
    assert rc == 0
    assert block["decision"] == "block"
    assert "HAUL RESUME" in block["reason"] and "aegis-1" in block["reason"]


def test_codex_resume_backs_off_identical_standing_anchor(tmp_path, monkeypatch,
                                                           capsys):
    """First continuation is immediate; a stop storm cannot re-serve it."""
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    clock = [1_000.0]
    monkeypatch.setattr(stop_event.time, "time", lambda: clock[0])
    kwargs = {"reg": _Reg([codex]),
              "in_progress": [{"id": "aegis-1", "title": "drain", "revision": 1,
                               "assignee": "billy"}]}
    _rc, first = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    _rc, repeated = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert first and "HAUL RESUME" in first["reason"]
    assert repeated is None

    clock[0] += 60
    _rc, second = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert second and "HAUL RESUME" in second["reason"]
    clock[0] += 119
    _rc, early = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert early is None, "the second identical prompt doubles the cooldown"


def test_codex_resume_new_anchor_bypasses_old_anchor_backoff(tmp_path, monkeypatch,
                                                             capsys):
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    clock = [1_000.0]
    monkeypatch.setattr(stop_event.time, "time", lambda: clock[0])
    common = {"reg": _Reg([codex])}
    _rc, first = _haul_at(monkeypatch, capsys, tmp_path, **common,
                          in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    _rc, changed = _haul_at(monkeypatch, capsys, tmp_path, **common,
                            in_progress=[{"id": "aegis-2", "assignee": "billy"}])
    assert first and changed
    assert "aegis-2" in changed["reason"]


@pytest.mark.parametrize("role", ["lead", "keeper"])
def test_a_codex_lead_active_anchor_resumes_too(monkeypatch, capsys, role):
    """Leads own beads; drain must not strand their own active anchor."""
    lead = Agent(name="billy", role=role, pane="p-b", harness="codex")
    rc, block = _run(
        monkeypatch, capsys, reg=_Reg([lead]),
        in_progress=[{"id": "aegis-1", "title": "lead work", "assignee": "billy"}],
    )
    assert rc == 0
    assert "HAUL RESUME" in block["reason"] and "aegis-1" in block["reason"]


def test_a_claude_lead_remains_silent(monkeypatch, capsys):
    lead = Agent(name="billy", role="lead", pane="p-b", harness="claude")
    rc, block = _run(
        monkeypatch, capsys, reg=_Reg([lead]),
        in_progress=[{"id": "aegis-1", "assignee": "billy"}],
    )
    assert rc == 0 and block is None


def test_codex_is_resolved_from_deployment_default_for_resume(tmp_path, monkeypatch,
                                                              capsys):
    """Live cards leave harness unset; the deployment default is authoritative."""
    (tmp_path / "shantytown.toml").write_text(
        '[harness]\ndefault = "codex"\n', encoding="utf-8")
    rc, block = _haul_at(
        monkeypatch, capsys, tmp_path,
        in_progress=[{"id": "aegis-1", "title": "finish me", "assignee": "billy"}],
    )
    assert rc == 0
    assert "HAUL RESUME" in block["reason"] and "aegis-1" in block["reason"]


def test_an_empty_queue_is_normal_idle_flow(monkeypatch, capsys):
    rc, block = _run(monkeypatch, capsys, ready=[])
    assert rc == 0 and block is None


def test_someone_elses_beads_are_not_my_haul(monkeypatch, capsys):
    rc, block = _run(monkeypatch, capsys,
                     ready=[{"id": "aegis-9", "assignee": "crew/kelly"}])
    assert rc == 0 and block is None


def test_past_the_600k_line_the_advance_instructs_handoff_not_food(monkeypatch, capsys):
    """The operator's line: 60% of the 1M window. Between beads the context is
    disposable by construction — so past the line the block instructs
    checkpoint + /clear and feeds NOTHING; the haul resumes on fresh context."""
    claims = []
    rc, block = _run(monkeypatch, capsys, claims=claims,
                     panes=_Panes({"p-b": SATURATED_PANE}),
                     ready=[{"id": "aegis-2", "assignee": "billy"}])
    assert rc == 0
    assert "HANDOFF" in block["reason"] and "650" in block["reason"]
    assert "aegis-2" not in block["reason"], "past the line, nothing is fed"
    assert claims == [], "nothing is claimed either"


def test_unknown_context_depth_never_triggers_the_handoff(monkeypatch, capsys):
    """None is not over-the-line — unknown never blocks the feed (the
    None-is-not-zero house rule, handoff edition)."""
    rc, block = _run(monkeypatch, capsys,
                     ready=[{"id": "aegis-2", "assignee": "billy"}])
    assert "HAUL:" in block["reason"] and "HANDOFF" not in block["reason"]


def test_a_non_hauling_role_never_hauls(monkeypatch, capsys):
    """Was `test_a_non_worker_never_hauls`, with a LEAD as its fixture. aegis-rvxcf1
    changed that contract deliberately — leads self-feed now, because measuring
    the old behaviour showed a lead's haul advancing in the tracker while the
    pane sat idle awaiting a manual `st go`. The rule this test protects is
    still real, so it is re-pointed at the role that genuinely does not haul
    rather than deleted: an administrator's assigned beads are not a haul, and
    feeding them would put the person who dispatches work head-down in a bead."""
    rc, block = _run(monkeypatch, capsys,
                     reg=_Reg([Agent(name="billy", role="administrator",
                                     pane="p-b")]),
                     ready=[{"id": "aegis-2", "assignee": "billy"}])
    assert rc == 0 and block is None


def test_bd_failure_fails_open_never_traps_the_stop(monkeypatch, capsys):
    rc, block = _run(monkeypatch, capsys, fail=True)
    assert rc == 0 and block is None


def test_a_failed_claim_still_feeds(monkeypatch, capsys):
    """The claim is best-effort: the instruction tells the agent to read the
    bead either way, and a feed that dies on a tracker hiccup would stall the
    haul over bookkeeping."""
    # **kw, not fixed arity: _bd_json gained root/reg when the stop-hook haul
    # path was routed to br (aegis-mxgzh). A fixed-arity double raises
    # TypeError into the caller's fail-open, so the haul silently produces
    # no block and the assertion fails on None rather than on the behaviour.
    def fake(args, cwd, **kw):
        if args[0] == "ready":
            return [{"id": "aegis-2", "assignee": "billy"}]
        if args[0] == "list":
            return []
        raise RuntimeError("update refused")
    monkeypatch.setattr(stop_event, "_bd_json", fake)
    stop_event._haul(_Reg([WORKER]), _Panes({"p-b": "❯ "}), "billy", None)
    out = capsys.readouterr().out
    assert "aegis-2" in out, "feed survives a failed claim"


# --- the session ceiling, WIRED (aegis-xxae9) -------------------------------
#
# The module's own tests live in test_session_budget.py. These drive the real
# `_haul` because the usage governor taught this exact lesson the expensive way:
# every tier passed in isolation while the COMPOSITION was wrong, and it took
# running the real thing to see it. A ceiling that computes correctly and is
# never consulted is the same as no ceiling, and it looks identical from here.

import sqlite3
import time

from shantytown import session_budget as sb
from shantytown import stats


def _armed_root(tmp_path, hours=3.0, items=4, risk=2, spend_hours=None,
                spend_items=0, spend_risk=0, agent="billy"):
    """A shanty root with the budget armed and a stats store showing a spend."""
    lines = ["[session_budget]"]
    if hours is not None:
        lines.append(f"max_hours = {hours}")
    if items is not None:
        lines.append(f"max_items = {items}")
    if risk is not None:
        lines.append(f"max_risk = {risk}")
    (tmp_path / "shantytown.toml").write_text("\n".join(lines) + "\n",
                                              encoding="utf-8")
    now = time.time()
    conn = sqlite3.connect(tmp_path / "stats.sqlite")
    conn.executescript(stats._SCHEMA)
    rows = []
    if spend_hours:
        # working density, so it reads as ONE stretch
        n = max(2, int(spend_hours * 3600 / 300))
        rows += [(now - spend_hours * 3600 + i * 300, agent, "tool", None)
                 for i in range(n)]
    rows.append((now - 30, agent, "tool", None))
    rows += [(now - 60 - i, agent, "haul", None) for i in range(spend_items)]
    rows += [(now - 120 - i, agent, "tool", "deploy") for i in range(spend_risk)]
    conn.executemany("INSERT INTO events(ts, agent, kind, session, risk)"
                     " VALUES (?,?,?,?,?)",
                     [(t, a, k, "s1", r) for t, a, k, r in rows])
    conn.commit()
    conn.close()
    return tmp_path


def _haul_at(monkeypatch, capsys, root, panes=None, reg=None, **bd):
    _bd(monkeypatch, **bd)
    rc = stop_event._haul(reg or _Reg([WORKER]), panes or _Panes({"p-b": "❯ "}),
                          "billy", root)
    out = capsys.readouterr().out.strip()
    return rc, (json.loads(out) if out else None)


READY = [{"id": "aegis-2", "title": "next up", "assignee": "billy"}]


def test_over_the_ceiling_the_haul_STOPS_instead_of_serving(tmp_path, monkeypatch,
                                                            capsys):
    root = _armed_root(tmp_path, spend_hours=7.0)
    claims = []
    rc, block = _haul_at(monkeypatch, capsys, root, ready=READY, claims=claims)
    assert rc == 0
    assert block["decision"] == "block"
    assert "SESSION CEILING" in block["reason"]
    assert "aegis-2" not in block["reason"], "must not hand over the withheld bead"
    assert claims == [], "an unserved bead must not be claimed in_progress"


def test_the_ceiling_blocks_once_then_lets_the_session_END(tmp_path, monkeypatch,
                                                           capsys):
    """The failure mode that would be WORSE than the bug: a Stop hook that blocks
    while the ceiling is over can never let the agent stop at all."""
    root = _armed_root(tmp_path, spend_hours=7.0)
    _rc, first = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert first and "SESSION CEILING" in first["reason"]
    _rc, second = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert second is None, "the second stop must be ALLOWED through"


def test_the_ceiling_outranks_the_context_handoff(tmp_path, monkeypatch, capsys):
    """Order matters: the handoff is a RECYCLE (shed context, haul resumes), so
    asking it first would send an over-ceiling session through /clear and
    straight back into the queue."""
    root = _armed_root(tmp_path, spend_hours=7.0)
    _rc, block = _haul_at(monkeypatch, capsys, root, ready=READY,
                          panes=_Panes({"p-b": SATURATED_PANE}))
    assert "SESSION CEILING" in block["reason"]
    assert "HAUL HANDOFF" not in block["reason"]


def test_under_the_ceiling_it_feeds_normally_WITH_the_headroom(tmp_path,
                                                               monkeypatch, capsys):
    root = _armed_root(tmp_path, spend_hours=1.0, spend_items=1)
    claims = []
    _rc, block = _haul_at(monkeypatch, capsys, root, ready=READY, claims=claims)
    assert "aegis-2" in block["reason"] and "HAUL" in block["reason"]
    assert "session budget" in block["reason"]
    assert "before you stop and report" in block["reason"]
    assert claims == ["aegis-2"]


def test_serving_an_item_COUNTS_it(tmp_path, monkeypatch, capsys):
    """Otherwise max_items can never trip — the counter the ceiling reads is
    written by the advance itself."""
    root = _armed_root(tmp_path, spend_hours=0.5)
    before = sb.read_spend(root, "billy").items
    _haul_at(monkeypatch, capsys, root, ready=READY)
    assert sb.read_spend(root, "billy").items == before + 1


def test_the_fourth_item_trips_a_four_item_ceiling(tmp_path, monkeypatch, capsys):
    """The incident's own number: four haul items back to back, unremarked."""
    root = _armed_root(tmp_path, hours=None, risk=None, items=4,
                       spend_hours=1.0, spend_items=4)
    _rc, block = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert "SESSION CEILING" in block["reason"] and "haul items" in block["reason"]


def test_production_actions_trip_it_sooner_than_ordinary_work(tmp_path,
                                                              monkeypatch, capsys):
    """Bead item 2. Two deploys is over; the same session's clock and item count
    are nowhere near their ceilings."""
    root = _armed_root(tmp_path, spend_hours=0.5, spend_items=1, spend_risk=2)
    _rc, block = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert "SESSION CEILING" in block["reason"]
    assert "production actions" in block["reason"]


def test_a_repeat_of_the_same_bead_is_FLAGGED_when_it_is_re_served(tmp_path,
                                                                   monkeypatch,
                                                                   capsys):
    """Bead item 4: the signal that was over-read twice."""
    root = _armed_root(tmp_path, spend_hours=0.5)
    _rc, first = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert "SAME item" not in first["reason"]
    _rc, again = _haul_at(monkeypatch, capsys, root, ready=READY)
    assert "SAME item" in again["reason"]


def test_an_UNARMED_deployment_behaves_exactly_as_before(tmp_path, monkeypatch,
                                                         capsys):
    """Default-off by omission: a deployment that has never heard of this is
    untouched, including its message text."""
    claims = []
    _rc, block = _haul_at(monkeypatch, capsys, tmp_path, ready=READY, claims=claims)
    assert "aegis-2" in block["reason"] and "Yours to work." in block["reason"]
    assert "session budget" not in block["reason"]
    assert claims == ["aegis-2"]


def test_an_armed_budget_with_NO_signal_feeds_and_says_it_is_blind(tmp_path,
                                                                   monkeypatch,
                                                                   capsys):
    """A probe bug must never stop the crew — but it must never be silent either
    (the aegis-jrax3 rule). Armed + blind = fed, with an alarm on stderr."""
    (tmp_path / "shantytown.toml").write_text(
        "[session_budget]\nmax_hours = 3.0\n", encoding="utf-8")
    _bd(monkeypatch, ready=READY)
    stop_event._haul(_Reg([WORKER]), _Panes({"p-b": "❯ "}), "billy", tmp_path)
    cap = capsys.readouterr()
    assert "aegis-2" in cap.out, "blind must not block the haul"
    assert "SIGNAL LOST" in cap.err and "UNMEASURED" in cap.err


# --- a LEAD's haul must self-feed too (aegis-rvxcf1) -------------------------
#
# MEASURED three times in one afternoon: dearing (a CLAUDE lead) closed a bead,
# the next ready item sat in her own queue, and the pane went idle with an empty
# buffer until a coordinator ran `st go` by hand. Every haul advance cost one
# coordinator turn — exactly the per-bead dispatch a haul exists to remove.
#
# The cause was this function's role gate, which admitted only workers and codex
# leads. Its comment read "Claude leads keep their autonomous turn loop", and
# that premise is what the measurement falsifies: once the Stop hook allows the
# stop, there is no turn loop left to keep. A claude WORKER is fed precisely
# because nothing else would continue it, and a claude lead is no different.

@pytest.mark.parametrize("role", ["lead", "keeper"])
def test_a_claude_lead_with_a_closed_anchor_IS_FED(monkeypatch, capsys, role):
    lead = Agent(name="billy", role=role, pane="p-b", harness="claude")
    claims = []
    rc, block = _run(
        monkeypatch, capsys, reg=_Reg([lead]), claims=claims,
        ready=[{"id": "aegis-2", "title": "next up", "assignee": "billy"}],
    )
    assert rc == 0
    assert block is not None, "a lead with ready assigned work was left idle"
    assert "aegis-2" in block["reason"] and "HAUL" in block["reason"]
    assert claims == ["aegis-2"], "the fed bead is claimed in_progress"


def test_a_claude_lead_mid_work_is_still_silent(monkeypatch, capsys):
    """NEGATIVE CONTROL, and the reason the fix is a role gate change and not a
    harness one: an ACTIVE anchor is a turn boundary, not an idle agent. Claude
    owns its own loop mid-work, so that case must stay silent for leads exactly
    as it does for workers."""
    lead = Agent(name="billy", role="lead", pane="p-b", harness="claude")
    rc, block = _run(
        monkeypatch, capsys, reg=_Reg([lead]),
        ready=[{"id": "aegis-2", "assignee": "billy"}],
        in_progress=[{"id": "aegis-1", "assignee": "billy"}],
    )
    assert rc == 0 and block is None


# --- the CEILING vs the HAUL, composed (aegis-yeu49c) ------------------------
#
# MEASURED on malcolm, live, 2026-09-10. Its 4.0h ceiling tripped at 4.6h and
# said, correctly, "stop cleanly; do NOT pick up more work". It complied —
# committed, pushed, wrote the bead trail — and THE COMPLIANCE IS AN IDLE GAP,
# so the stretch rolled and `verdict` went quiet. The marker that should have
# carried the trip across that roll (aegis-hqbwci) had been written by a build
# that predated its `ceiling` key, so `held_ceiling` could not name what tripped
# and returned None, fail-open, as designed. The haul then served the next plate
# item on EVERY subsequent stop attempt, 32 beads deep, 7 of them P1. The only
# way to satisfy the haul was to do more work and the only way to satisfy the
# ceiling was to stop: the agent was required to violate one.
#
# WHY THESE LIVE AT THE _haul LEVEL AND NOT IN test_session_budget. Both halves
# pass their own tests today and did the night this happened. The nearest
# existing test — test_the_ceiling_blocks_once_then_lets_the_session_END — keeps
# the spend OVER the limit between stops, so it exercises `already_reported` and
# never reaches `held_ceiling` at all. A regression in `held_ceiling` is
# therefore invisible to it, and the second test below is what that regression
# actually looks like from here.

def _roll_the_stretch(root, agent="billy"):
    """The agent OBEYED: it stopped taking actions for long enough that the
    stretch rolled. Same store, same session id — only the old events fall out,
    which is what compliance with the stop instruction looks like in the stats
    store."""
    import sqlite3
    now = time.time()
    conn = sqlite3.connect(root / "stats.sqlite")
    conn.execute("DELETE FROM events WHERE ts < ?", (now - 120,))
    conn.execute("INSERT INTO events(ts, agent, kind, session, risk)"
                 " VALUES (?,?,?,?,?)", (now - 20, agent, "tool", "s1", None))
    conn.commit()
    conn.close()


def _drop_the_ceiling_key(root, agent="billy"):
    """Rewrite the marker into the shape malcolm's was ON DISK: session named,
    cause not recorded. This is what every marker written before the aegis-hqbwci
    fix looks like, and a marker is written once per session — so a session
    already running when a marker FORMAT changes carries the old shape for its
    whole life, and the new code never gets to read a marker it wrote itself."""
    m = root / "session_budget" / f"{agent}.json"
    d = json.loads(m.read_text(encoding="utf-8"))
    d.pop("ceiling", None)
    d.pop("spend", None)
    m.write_text(json.dumps(d), encoding="utf-8")


PLATE = [{"id": f"aegis-p{i}", "title": f"plate item {i}", "assignee": "billy"}
         for i in range(8)]                    # malcolm's condition is >5


def test_a_ROLLED_stretch_does_not_re_open_the_haul(tmp_path, monkeypatch,
                                                    capsys):
    """malcolm's falsifiable re-run: over the ceiling, a plate of 8, and the
    stretch rolls between stops because the agent did as it was told. It must
    terminate without the agent working past the ceiling AND without anything
    being falsely parked."""
    root = _armed_root(tmp_path, hours=4.0, items=None, risk=None,
                       spend_hours=4.6)
    claims = []
    _rc, first = _haul_at(monkeypatch, capsys, root, ready=PLATE, claims=claims)
    assert first and "SESSION CEILING" in first["reason"]

    _roll_the_stretch(root)
    assert sb.verdict(sb.limits_for(root), sb.read_spend(root, "billy")) is None, \
        "fixture check: the roll must silence the LIVE verdict, or this is vacuous"

    _rc, second = _haul_at(monkeypatch, capsys, root, ready=PLATE, claims=claims)
    _rc, third = _haul_at(monkeypatch, capsys, root, ready=PLATE, claims=claims)
    assert second is None and third is None, \
        "the haul re-served a plate item to an agent that was told to stop"
    assert claims == [], "nothing on the plate may be claimed after the ceiling"


def test_a_marker_that_cannot_name_its_cause_releases_but_SAYS_SO(tmp_path,
                                                                  monkeypatch,
                                                                  capsys):
    """NEGATIVE CONTROL for the test above — malcolm's exact on-disk artifact —
    and the one place the composed failure is still reachable.

    The release is deliberate and stays: inventing a measure for a marker that
    does not record one is worse than releasing one agent once. What changes is
    that it is no longer SILENT. A ceiling that has evaporated used to be
    indistinguishable from a session with room to spare, which is the aegis-jrax3
    rule one layer in, and it cost a whole night to find by reading two block
    reasons side by side."""
    root = _armed_root(tmp_path, hours=4.0, items=None, risk=None,
                       spend_hours=4.6)
    _rc, first = _haul_at(monkeypatch, capsys, root, ready=PLATE)
    assert first and "SESSION CEILING" in first["reason"]

    _drop_the_ceiling_key(root)
    _roll_the_stretch(root)
    claims = []
    _bd(monkeypatch, ready=PLATE, claims=claims)
    stop_event._haul(_Reg([WORKER]), _Panes({"p-b": "❯ "}), "billy", root)
    cap = capsys.readouterr()
    assert "HAUL" in cap.out, "fixture check: this arm is the one that DOES feed"
    assert claims == ["aegis-p0"]
    assert "ALREADY told to stop" in cap.err and "NOT in force" in cap.err, \
        "an evaporated ceiling must never be silent"


# --- the CODEX resume prompt is not exempt from the ceiling (aegis-yeu49c) ---
#
# The resume branch was exempt on the reasoning that it continues work already
# admitted rather than admitting a new item. That holds for the pane HANDOFF and
# does not hold for the ceiling, which bounds the SESSION rather than admission
# of a bead. The gate lives below the active-anchor branch, so an over-ceiling
# Codex worker mid-bead never reached it: it was told "Do not stop merely
# because the previous model turn ended", on a backoff, for the rest of the
# session, and was never told about its ceiling at all.

CODEX = Agent(name="billy", role="worker", pane="p-b", harness="codex")
ANCHOR = [{"id": "aegis-anchor", "title": "the bead in hand", "assignee": "billy"}]


def test_an_over_ceiling_codex_worker_is_told_to_STOP_not_to_resume(tmp_path,
                                                                    monkeypatch,
                                                                    capsys):
    root = _armed_root(tmp_path, hours=4.0, items=None, risk=None,
                       spend_hours=4.6)
    claims = []
    _rc, block = _haul_at(monkeypatch, capsys, root, reg=_Reg([CODEX]),
                          in_progress=ANCHOR, claims=claims)
    assert block and "SESSION CEILING" in block["reason"]
    assert "HAUL RESUME" not in block["reason"]
    assert "aegis-anchor stays claimed" in block["reason"], \
        "the anchor is already claimed — say so, or the plate reads as abandoned"
    assert claims == []

    _rc, second = _haul_at(monkeypatch, capsys, root, reg=_Reg([CODEX]),
                           in_progress=ANCHOR)
    assert second is None, "block-once: the session must be able to END"


def test_an_under_ceiling_codex_worker_still_gets_its_resume(tmp_path,
                                                             monkeypatch,
                                                             capsys):
    """NEGATIVE CONTROL: without this the test above passes on a resume prompt
    that was simply deleted."""
    root = _armed_root(tmp_path, hours=4.0, items=None, risk=None,
                       spend_hours=1.0)
    _rc, block = _haul_at(monkeypatch, capsys, root, reg=_Reg([CODEX]),
                          in_progress=ANCHOR)
    assert block and "HAUL RESUME" in block["reason"]
    assert "aegis-anchor" in block["reason"]


def test_the_ceiling_does_not_spend_the_resume_BACKOFF(tmp_path, monkeypatch,
                                                       capsys):
    """Asked before _allow_haul_resume, so a session that is later released
    (the operator raises the limit) still has its full resume allowance."""
    root = _armed_root(tmp_path, hours=4.0, items=None, risk=None,
                       spend_hours=4.6)
    _haul_at(monkeypatch, capsys, root, reg=_Reg([CODEX]), in_progress=ANCHOR)
    assert not (root / "haul_resume" / "billy.json").exists()


@pytest.mark.parametrize("kind", ["stopped", "gaming"])
@pytest.mark.parametrize("active", [False, True])
def test_stop_hook_honours_deliberate_hold_before_claim_or_resume(
        tmp_path, monkeypatch, capsys, kind, active, full_gaming_hold):
    from shantytown.stopped import FilesStops
    if kind == "stopped":
        FilesStops(tmp_path / "stopped").record("billy", 1, reason="deliberate pause")
    else:
        full_gaming_hold(tmp_path)
    claims = []
    card = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    kwargs = dict(reg=_Reg([card]), claims=claims,
                  ready=[{"id": "work-2", "assignee": "billy"}],
                  in_progress=[{"id": "work-1", "assignee": "billy"}] if active else [])
    _, block = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert block is None and not claims
    assert not stop_event._haul_resume_marker(tmp_path, "billy").exists()
    if kind == "stopped":
        FilesStops(tmp_path / "stopped").forget("billy")
    else:
        (tmp_path / "gaming" / "manual").unlink()
    _, block = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert block is not None, "released hold must not have spent the resume backoff"


def test_codex_stop_reads_work_assigned_after_the_previous_boundary(tmp_path, monkeypatch, capsys):
    ready = []
    active = [{"id": "work-1", "assignee": "billy"}]
    claims = []
    card = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    kwargs = dict(reg=_Reg([card]), claims=claims, ready=ready, in_progress=active)
    _, first = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert "HAUL RESUME" in first["reason"]
    ready.append({"id": "work-2", "assignee": "billy"})
    active.clear()
    _, second = _haul_at(monkeypatch, capsys, tmp_path, **kwargs)
    assert "work-2" in second["reason"] and claims == ["work-2"]


def test_ready_referent_is_never_claimed_but_unlabelled_control_is(monkeypatch, capsys):
    bead = {"id": "st-referent", "title": "Permanent exception record",
            "assignee": "billy", "status": "open", "labels": ["anchor"]}
    claims = []
    rc, block = _run(monkeypatch, capsys, ready=[bead], claims=claims)
    assert rc == 0 and block is None
    assert claims == [], "a referent must never be marked in_progress by the haul"
    bead["labels"] = []
    rc, block = _run(monkeypatch, capsys, ready=[bead], claims=claims)
    assert rc == 0 and block["decision"] == "block"
    assert "st-referent" in block["reason"]
    assert claims == ["st-referent"]


# Governor admission must apply to the actual card, before any haul side effect.
def _haul_policy(root, base=60, codex=5):
    (root / 'shantytown.toml').write_text(f'''
[governor]
source = "stub"
stub_pct = {base}.0
[[governor.tier]]
at = 50
min_priority = 1
[governor.by_harness.codex]
source = "stub"
stub_pct = {codex}.0
[[governor.by_harness.codex.tier]]
at = 50
min_priority = 1
''')


@pytest.mark.parametrize('screen', ['❯ ', SATURATED_PANE])
def test_governed_p3_only_haul_stays_ready_without_spending(tmp_path, monkeypatch, capsys, screen):
    from shantytown import session_budget
    _haul_policy(tmp_path)
    claims, spent = [], []
    monkeypatch.setattr(session_budget, 'record_item', lambda *a: spent.append(a))
    _bd(monkeypatch, ready=[{'id': 'low', 'priority': 3, 'assignee': 'billy'}], claims=claims)
    assert stop_event._haul(_Reg([WORKER]), _Panes({'p-b': screen}), 'billy', tmp_path) == 0
    captured = capsys.readouterr()
    assert captured.out == ''  # no feed OR unnecessary context-cycle instruction
    assert 'low parked by governor' in captured.err
    assert claims == spent == []
    assert not (tmp_path / 'governor').exists(), 'read must not advance hysteresis'


@pytest.mark.parametrize('priority', [None, 'unknown', 2, 3])
def test_governor_skips_held_head_and_serves_p1(tmp_path, monkeypatch, capsys, priority):
    _haul_policy(tmp_path)
    claims = []
    rc, block = _haul_at(monkeypatch, capsys, tmp_path, claims=claims, ready=[
        {'id': 'held', 'priority': priority, 'assignee': 'billy'},
        {'id': 'urgent', 'priority': 1, 'assignee': 'billy'},
    ])
    assert rc == 0 and 'urgent' in block['reason']
    assert claims == ['urgent']


@pytest.mark.parametrize('base,codex,harness,allowed', [
    (60, 5, 'codex', True), (5, 60, 'codex', False),
    (60, 5, 'claude', False), (5, 60, 'claude', True),
])
def test_haul_uses_target_harness_not_base_or_sender(tmp_path, monkeypatch, capsys,
                                                     base, codex, harness, allowed):
    _haul_policy(tmp_path, base, codex)
    monkeypatch.setenv('SHANTY_HARNESS', 'claude' if harness == 'codex' else 'codex')
    card = Agent(name='billy', role='worker', pane='p-b', harness=harness)
    claims = []
    rc, block = _haul_at(monkeypatch, capsys, tmp_path, reg=_Reg([card]), claims=claims,
                         ready=[{'id': 'low', 'priority': 3, 'assignee': 'billy'}])
    assert rc == 0
    assert bool(block) == allowed
    assert claims == (['low'] if allowed else [])


def test_governor_hold_does_not_interrupt_active_codex_anchor(tmp_path, monkeypatch, capsys):
    _haul_policy(tmp_path, 60, 60)
    card = Agent(name='billy', role='worker', pane='p-b', harness='codex')
    _, block = _haul_at(monkeypatch, capsys, tmp_path, reg=_Reg([card]),
                        in_progress=[{'id': 'existing', 'priority': 3, 'assignee': 'billy'}])
    assert 'HAUL RESUME' in block['reason']


@pytest.mark.parametrize('mode,allowed', [('exempt', True), ('drain', False), ('freeze', False)])
def test_haul_respects_verdict_exemptions_drain_and_freeze(tmp_path, monkeypatch, capsys, mode, allowed):
    from shantytown import feed_check
    from shantytown.governor import Reading, Tier, Verdict
    tier = Tier(at=50, min_priority=1, action='drain' if mode == 'drain' else 'hold')
    verdict = Verdict(reading=Reading(), tier=tier, engaged=(tier,),
                      exempt=('billy',), frozen=mode == 'freeze')
    monkeypatch.setattr(feed_check, 'haul_governor_verdict', lambda *a: verdict)
    claims = []
    _bd(monkeypatch, ready=[{'id': 'low', 'priority': 3, 'assignee': 'billy'}], claims=claims)
    stop_event._haul(_Reg([WORKER]), _Panes({'p-b': '❯ '}), 'billy', tmp_path)
    captured = capsys.readouterr()
    assert bool(captured.out) == allowed
    assert claims == (['low'] if allowed else [])
    assert ('FLOOR-EXEMPT' if allowed else 'parked by governor') in captured.err


def test_haul_advance_names_untaken_higher_priority_work(monkeypatch, capsys):
    claims = []
    rc, block = _run(monkeypatch, capsys, claims=claims, ready=[
        {'id': 'low', 'priority': 2, 'assignee': 'billy'},
        {'id': 'high', 'priority': 1},
        {'id': 'desk', 'priority': 0, 'labels': ['decision-needed']},
    ])
    assert rc == 0 and claims == ['low']
    assert '1 higher-priority' in block['reason']
    assert 'high (P1)' in block['reason'] and 'desk (P0)' not in block['reason']


@pytest.mark.parametrize('active', [False, True])
def test_stop_haul_passes_resolved_examples_to_both_messages(monkeypatch, capsys, active):
    from shantytown.tracker_examples import TrackerExamples
    examples = TrackerExamples(('sd', '--quipu', 'https://board.example',
                                '--graph', 'https://seeds.example/project/sample'))
    monkeypatch.setattr('shantytown.tracker_examples.for_deployment', lambda *a: examples)
    codex = Agent(name='billy', role='worker', pane='p-b', harness='codex')
    item = dict(id='sample-1', title='work', assignee='billy')
    _, block = _run(monkeypatch, capsys, reg=_Reg([codex]),
                    ready=[] if active else [item],
                    in_progress=[item] if active else [])
    assert 'sd --quipu https://board.example --graph https://seeds.example/project/sample show sample-1' in block['reason']
    assert 'br ' not in block['reason']


def test_pending_self_cycle_at_ceiling_never_reclaims_three_queued_items(
        tmp_path, monkeypatch, capsys):
    from shantytown.cycle import Requests
    from shantytown import session_budget
    queued = [{'id': f'work-{i}', 'assignee': 'billy'} for i in range(3)]
    claims = []
    _bd(monkeypatch, ready=queued, claims=claims)
    Requests(tmp_path).request('billy', 'one durable handoff', 'handoff')
    # A pending request must hold both new work and continuation before budget admission.
    monkeypatch.setattr(session_budget, 'at_ceiling', lambda *a: 'items')
    assert stop_event._haul(_Reg([WORKER]), _Panes({'p-b': '❯ '}),
                            'billy', tmp_path) == 0
    assert claims == []
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'cycle pending' in captured.err


@pytest.mark.parametrize("terminal", [False, True])
def test_codex_recorded_ci_wait_quiets_and_wakes_actual_stop(monkeypatch, capsys, terminal):
    from shantytown import quiet_waits, deferrals
    from test_resume_forge_events import fake_ci
    reader = fake_ci(run_status="completed" if terminal else "queued",
                     conclusion="success" if terminal else None)
    monkeypatch.setattr(quiet_waits, "evaluate", lambda rows, now, root:
        deferrals.evaluate(rows, now, root=root, forge_reader=reader))
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    item = {"id": "aegis-quiet", "title": "CI wait", "assignee": "billy",
            "status": "in_progress", "notes": "resume_when: ci-terminal:github/example/project@" + "a" * 40}
    rc, block = _run(monkeypatch, capsys, reg=_Reg([codex]), in_progress=[item])
    assert rc == 0
    assert (block is not None) is terminal
    if terminal:
        assert "HAUL RESUME" in block["reason"]
    assert item["status"] == "in_progress" and "defer_until" not in item


def test_codex_resume_revision_change_resets_backoff(tmp_path, monkeypatch, capsys):
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    monkeypatch.setattr(stop_event.time, "time", lambda: 1000.0)
    row = {"id": "aegis-1", "assignee": "billy", "revision": 4}
    common = {"reg": _Reg([codex]), "in_progress": [row]}
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1]
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None
    row["revision"] = 5
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1]
    marker = json.loads(stop_event._haul_resume_marker(tmp_path, "billy").read_text())
    assert marker["revision"] == 5 and marker["prompts"] == 1
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None


@pytest.mark.parametrize("revision", [None, True, 0, -1, "4", 1.5])
def test_unknown_revision_never_suppresses_resume(tmp_path, monkeypatch, capsys, revision):
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    monkeypatch.setattr(stop_event.time, "time", lambda: 1000.0)
    row = {"id": "aegis-1", "assignee": "billy", "revision": 4}
    common = {"reg": _Reg([codex]), "in_progress": [row]}
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1]
    row["revision"] = revision
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1]


@pytest.mark.parametrize("old_revision", [None, True, "1"])
def test_legacy_or_unreadable_marker_revision_allows_resume(tmp_path, old_revision):
    marker = stop_event._haul_resume_marker(tmp_path, "billy")
    marker.parent.mkdir()
    marker.write_text(json.dumps(dict(anchor="test-1", revision=old_revision,
                                      at=1000, prompts=10)))
    assert stop_event._allow_haul_resume(tmp_path, "billy", "test-1", now=1001, revision=1)


def test_live_job_holds_stop_until_teardown(tmp_path, monkeypatch, capsys):
    from shantytown import ephemeral, feed_check
    item = dict(id="work", assignee="billy", status="in_progress")
    job = dict(name="eph-task-123456", item="work", job="task", state="live")
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    common = dict(reg=_Reg([codex]), in_progress=[item])
    ephemeral.write(tmp_path, job)
    assert ephemeral.task_holders(tmp_path, "work")
    messages = []
    assert feed_check.hauls([], [item], root=tmp_path, log=messages.append) == {}
    assert any("work" in m and "live job" in m for m in messages)
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None
    ephemeral.write(tmp_path, dict(job, state="done"))
    assert "work" in _haul_at(monkeypatch, capsys, tmp_path, **common)[1]["reason"]


def test_unreadable_job_record_without_item_is_counted_and_others_proceed(tmp_path, capsys):
    from shantytown import ephemeral, feed_check
    ephemeral.ledger_dir(tmp_path).mkdir()
    (ephemeral.ledger_dir(tmp_path) / "eph-task-123456.json").write_text("{")
    assert feed_check.hauls(READY, root=tmp_path) == {"billy": [READY[0]["id"]]}
    assert "eph-task-123456.json unreadable" in capsys.readouterr().err
    assert "st_haul_ledger_unreadable_total 1" in feed_check.haul_metrics(tmp_path)
    feed_check.hauls(READY, root=tmp_path)
    assert "st_haul_ledger_unreadable_total 2" in feed_check.haul_metrics(tmp_path)


def test_unknown_state_job_holds_only_the_item_it_names(tmp_path, capsys):
    from shantytown import ephemeral, feed_check
    ephemeral.write(tmp_path, dict(name="eph-task-123456", item="work", job="task",
                                   state="exploded"))
    rows = [dict(id="work", assignee="billy"), dict(id="other", assignee="billy")]
    assert feed_check.hauls(rows, root=tmp_path) == {"billy": ["other"]}
    assert "haul: work live job UNKNOWN" in capsys.readouterr().err
    assert "st_haul_ledger_unreadable_total 0" in feed_check.haul_metrics(tmp_path)


def test_unlistable_ledger_holds_every_item(tmp_path, monkeypatch, capsys):
    from shantytown import ephemeral, feed_check
    def denied(root):
        raise PermissionError
    monkeypatch.setattr(ephemeral, "haul_holds", denied)
    assert feed_check.hauls(READY, root=tmp_path) == {}
    assert f"{READY[0]['id']} live job UNKNOWN (PermissionError)" in capsys.readouterr().err


@pytest.mark.parametrize("job", ["review", "merge", "triage"])
def test_live_job_of_any_kind_holds_the_item(tmp_path, job):
    from shantytown import ephemeral, feed_check
    ephemeral.write(tmp_path, dict(name=f"eph-{job}-123456", item="work", job=job,
                                   state="live"))
    messages = []
    assert feed_check.hauls([dict(id="work", assignee="billy")], root=tmp_path,
                            log=messages.append) == {}
    assert any(f"live job eph-{job}-123456" in m for m in messages)


@pytest.mark.parametrize("state", ["queued", "claimed"])
def test_task_ticket_holds_the_item_like_the_spawn_guard(tmp_path, state):
    from shantytown import ephemeral, feed_check
    ticket = ephemeral.ticket_for(ephemeral.Request(job="task", item="work"),
                                  harness="codex", priority=None, requester=None,
                                  now=1.0, token=lambda: "a" * 12)
    ticket["state"] = state
    ephemeral.enqueue(tmp_path, ticket)
    assert ephemeral.task_holders(tmp_path, "work")
    messages = []
    rows = [dict(id="work", assignee="billy"), dict(id="other", assignee="billy")]
    assert feed_check.hauls(rows, root=tmp_path, log=messages.append) == {"billy": ["other"]}
    assert any("queued task ticket q-" + "a" * 12 in m for m in messages)


@pytest.mark.parametrize("state", ["queued", "claimed", "launching", "live", "ending"])
def test_bound_haul_holds_its_members_until_done(tmp_path, monkeypatch, capsys, state):
    from shantytown import ephemeral, feed_check
    req = ephemeral.Request(job="task", item="it-h", bound_members=("it-a", "it-b"))
    if state in ("queued", "claimed"):
        ticket = ephemeral.ticket_for(req, harness="codex", priority=None, requester=None,
                                      now=1.0, token=lambda: "a" * 12)
        ephemeral.enqueue(tmp_path, dict(ticket, state=state))
    else:
        job = dict(name="eph-task-123456", item="it-h", job="task",
                   bound_members=["it-a", "it-b"], state=state)
        ephemeral.write(tmp_path, job)
    rows = [dict(id=i, assignee="billy") for i in ("it-h", "it-a", "it-b", "other")]
    messages = []
    assert feed_check.hauls(rows, root=tmp_path, log=messages.append) == {"billy": ["other"]}
    assert any("it-b held by" in m for m in messages)
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    claims = []
    _haul_at(monkeypatch, capsys, tmp_path, reg=_Reg([codex]), ready=[rows[2]], claims=claims)
    assert not claims
    if state == "live":
        ephemeral.write(tmp_path, dict(job, state="done"))
        assert feed_check.hauls(rows, root=tmp_path) == {"billy": ["it-h", "it-a", "it-b", "other"]}


def test_unjudgeable_bound_haul_record_holds_the_members_it_names(tmp_path, capsys):
    from shantytown import ephemeral, feed_check
    rows = [dict(id=i, assignee="billy") for i in ("it-a", "it-b", "other")]
    job = dict(name="eph-task-123456", item="it-h", job="task",
               bound_members=["it-a", "it-b"], state="exploded")
    ephemeral.write(tmp_path, job)
    assert feed_check.hauls(rows, root=tmp_path) == {"billy": ["other"]}
    assert "haul: it-b live job UNKNOWN" in capsys.readouterr().err
    ephemeral.write(tmp_path, dict(job, state="live", bound_members=["it-a", None]))
    assert feed_check.hauls(rows, root=tmp_path) == {"billy": ["it-b", "other"]}
    assert "eph-task-123456.json unreadable" in capsys.readouterr().err


@pytest.mark.parametrize("state", ["queued", "live"])
def test_missing_haul_id_keeps_named_members_out_of_delivery(tmp_path, state):
    from shantytown import ephemeral, feed_check
    record = dict(job="task", state=state, bound_members=["it-a", "it-b"])
    if state == "queued":
        ephemeral.enqueue(tmp_path, dict(record, id="q-" + "a" * 12))
    else:
        ephemeral.write(tmp_path, dict(record, name="eph-task-123456"))
    rows = [dict(id=i, assignee="billy") for i in ("it-a", "it-b", "other")]
    messages = []
    assert feed_check.hauls(rows, root=tmp_path, log=messages.append) == {"billy": ["other"]}
    assert any("unreadable" in message for message in messages)
    assert any("it-b live job UNKNOWN" in message for message in messages)


def test_one_stop_reads_the_ledger_and_judges_each_item_once(tmp_path, monkeypatch):
    from shantytown import ephemeral, feed_check, quiet_waits
    reads, judged = [], []
    real_holds, real_ready = ephemeral.haul_holds, quiet_waits.ready
    monkeypatch.setattr(ephemeral, "haul_holds",
                        lambda root: reads.append(root) or real_holds(root))
    def ready(rows, **kwargs):
        judged.extend(row["id"] for row in rows)
        return real_ready(rows, **kwargs)
    monkeypatch.setattr(quiet_waits, "ready", ready)
    ephemeral.write(tmp_path, dict(name="eph-task-123456", item="held", job="task",
                                   state="live"))
    messages = []
    available = feed_check.haul_filter(tmp_path, messages.append)
    a, b, held = (dict(id=i, assignee="billy") for i in ("a", "b", "held"))
    assert available([held, a]) == [a]
    assert available([a, b, held]) == [a, b]
    assert available([b]) == [b]
    assert reads == [tmp_path] and judged == ["a", "b"]
    assert len([m for m in messages if "held" in m]) == 1


@pytest.mark.parametrize("prior_green", [False, True])
def test_ci_event_resumes_once_then_backs_off(tmp_path, monkeypatch, capsys, prior_green):
    from shantytown import quiet_waits, deferrals, pr_events
    from test_resume_forge_events import fake_ci
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    item = dict(id="work", assignee="billy", status="in_progress", revision=1,
                notes="resume_when: ci-terminal:github/example/project@" + "a" * 40)
    common = dict(reg=_Reg([codex]), in_progress=[item])
    if prior_green:
        # Without updated_at, the ledger cannot distinguish a rerun on this head.
        event = dict(item="work", repo="example/project", pr=7, forge="github",
                     head="a" * 40, job="merge", reason="green-and-approved",
                     observed_at="2024-01-02T00:00:00Z")
        event["event_id"] = pr_events.event_id(event["repo"], 7, event["head"], event["job"])
        pr_events.settle(tmp_path, pr_events.parse(json.dumps(event)), "admitted", 1)
    reader = fake_ci(run_status="queued", conclusion=None)
    monkeypatch.setattr(quiet_waits, "evaluate", lambda rows, now, root:
        deferrals.evaluate(rows, now, root=root, forge_reader=reader))
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None
    reader = fake_ci(run_status="completed", conclusion="failure")
    assert "HAUL RESUME" in _haul_at(monkeypatch, capsys, tmp_path, **common)[1]["reason"]
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None


def test_ready_ci_wait_skips_to_sibling_and_expires(tmp_path, monkeypatch, capsys):
    from shantytown import quiet_waits, feed_check
    item = dict(id="waiting", assignee="billy", status="open",
                notes="resume_when: ci-terminal:github/example/project@" + "a" * 40,
                defer_until="2099-01-01T00:00:00Z")
    monkeypatch.setattr(quiet_waits, "evaluate", lambda *a, **kw: [])
    claims = []
    _haul_at(monkeypatch, capsys, tmp_path, ready=[item, *READY], claims=claims)
    assert claims == [READY[0]["id"]]
    def failed(*args, **kwargs):
        raise OSError
    monkeypatch.setattr(quiet_waits, "evaluate", failed)
    assert feed_check.hauls([item], root=tmp_path) == {}
    message = capsys.readouterr().err
    assert "waiting" in message and "UNKNOWN" in message
    item["defer_until"] = "2000-01-01T00:00:00Z"
    assert feed_check.hauls([item], root=tmp_path) == {"billy": ["waiting"]}


def test_chaski_wakes_only_matching_wait_once(tmp_path, monkeypatch, capsys):
    from shantytown import pr_events, quiet_waits
    codex = Agent(name="billy", role="worker", pane="p-b", harness="codex")
    item = dict(id="work", assignee="billy", status="in_progress", revision=1,
                updated_at="2024-01-01T00:00:00Z",
                notes="resume_when: ci-terminal:forgejo/example/project@" + "a" * 40)
    common = dict(reg=_Reg([codex]), in_progress=[item])
    monkeypatch.setattr(quiet_waits, "evaluate", lambda *a, **kw: [])
    def send(**changes):
        event = dict(item="work", repo="example/project", pr=7, forge="forgejo",
                     head="a" * 40, job="merge", reason="ci-green",
                     observed_at="2024-01-02T00:00:00Z")
        event.update(changes)
        identity = f"forgejo:{event['repo']}"
        event["event_id"] = pr_events.event_id(identity, event["pr"], event["head"], event["job"])
        pr_events.settle(tmp_path, pr_events.parse(json.dumps(event)), "admitted", 1)

    send(head="b" * 40)
    send(item="other")
    send(observed_at="2023-12-31T00:00:00Z")
    send(observed_at=item["updated_at"])  # A prior run can finish in the same second.
    send(job="task", reason="changes-requested")
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None
    send()
    assert "HAUL RESUME" in _haul_at(monkeypatch, capsys, tmp_path, **common)[1]["reason"]
    assert _haul_at(monkeypatch, capsys, tmp_path, **common)[1] is None


def test_corrupt_ci_ledger_retains_wait(tmp_path, capsys):
    from shantytown import feed_check, pr_events
    ledger = pr_events.ledger_path(tmp_path)
    ledger.parent.mkdir()
    ledger.write_text("{")
    item = dict(id="work", assignee="billy", status="open",
                notes="resume_when: ci-terminal:forgejo/example/project@" + "a" * 40)
    assert feed_check.hauls([item], root=tmp_path) == {}
    assert "work: CI event ledger UNKNOWN" in capsys.readouterr().err
