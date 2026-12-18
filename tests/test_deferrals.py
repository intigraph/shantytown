"""The deferral sweeper: lapsed dates and met conditions reach the admin ONCE.

aegis-boj8a2. `deferred` is invisible to every feeder, so a resume condition
written as prose has no mechanism behind it but the author's memory — 115 deferred
beads on the live store, 12 lapsed, three of those P1 and lapsed 26 days.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from shantytown import deferrals


NOW = datetime(2026, 9, 3, 13, 0, tzinfo=timezone.utc)


def _row(bead="aegis-1", *, defer_until=None, notes="", status="deferred", **kw):
    row = {"id": bead, "title": "a title", "status": status,
           "assignee": "dearing", "priority": 1, "notes": notes}
    if defer_until is not None:
        row["defer_until"] = defer_until
    row.update(kw)
    return row


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat().replace("+00:00", "Z")


# --- the field, not the status ------------------------------------------------

def test_it_keys_off_defer_until_under_EITHER_status():
    """The cutover left two representations live and both still exist on the
    board: 115 rows with `status = deferred` and 2 `open` rows carrying a
    defer_until. A sweeper reading the status would miss one shape entirely."""
    rows = [_row("aegis-old", defer_until=_iso(timedelta(days=-3)), status="deferred"),
            _row("aegis-new", defer_until=_iso(timedelta(days=-3)), status="open")]
    found = {f.bead for f in deferrals.evaluate(rows, NOW)}
    assert found == {"aegis-old", "aegis-new"}


def test_a_future_deferral_is_silent():
    """The negative control the bead asks for. A deferral that is doing its job
    must produce no line at all, or the channel is noise."""
    rows = [_row(defer_until=_iso(timedelta(days=+5)))]
    assert deferrals.evaluate(rows, NOW) == []


@pytest.mark.parametrize("status", ["closed", "done"])
@pytest.mark.parametrize("gate", ["closed:other", "ci-terminal:github/example/repo@" + "a" * 40])
def test_terminal_rows_do_not_resolve_historical_gates(status, gate):
    def forbidden(*args, **kwargs):
        raise AssertionError("terminal item spent a gate read")
    item = _row(status=status, defer_until=_iso(timedelta(days=-3)),
                notes="resume_when: " + gate)
    assert deferrals.evaluate([item], NOW, is_closed=forbidden,
                              forge_reader=forbidden) == []


def test_same_day_recheck_lapses_at_the_full_timestamp_boundary():
    until = NOW + timedelta(hours=2)
    # Two spellings of the same instant, across both tracker status shapes.
    for stamp in (until.isoformat().replace("+00:00", "Z"),
                  until.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()):
        for status in ("open", "deferred"):
            rows = [_row(defer_until=stamp, status=status)]
            for clock in (NOW, until - timedelta(microseconds=1)):
                assert deferrals.evaluate(rows, clock) == []
            for clock in (until, until + timedelta(seconds=1)):
                findings = deferrals.evaluate(rows, clock)
                assert len(findings) == 1 and findings[0].lapsed_at
                assert "2026-09-03T15:00:00Z" in findings[0].render()


def test_bare_date_keeps_its_existing_midnight_utc_boundary():
    midnight = NOW.replace(hour=0)
    rows = [_row(defer_until=midnight.date().isoformat())]
    assert deferrals.evaluate(rows, midnight - timedelta(microseconds=1)) == []
    assert deferrals.evaluate(rows, midnight)[0].lapsed_at == midnight


def test_lapsed_reports_the_age_because_age_is_the_argument():
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    f = deferrals.evaluate(rows, NOW)[0]
    assert f.lapsed_days == 26 and "LAPSED 26d ago" in f.render()


def test_a_naive_stamp_is_read_as_UTC_and_never_crashes_the_sweep():
    """br writes Z-suffixed UTC; a hand-edited or pre-cutover row may be naive.
    Comparing naive to aware raises TypeError, which a caller sees as a crashed
    sweep rather than one bad row."""
    naive = (NOW - timedelta(days=2)).replace(tzinfo=None).isoformat()
    assert deferrals.evaluate([_row(defer_until=naive)], NOW)[0].lapsed_days == 2


def test_an_unparseable_or_absent_stamp_never_crashes_the_sweep():
    """SUPERSEDED IN PART by aegis-hm8994, deliberately, and this is why.

    This case used to assert SILENCE for all of these. Silence was the bug: a
    stamp that cannot be parsed can never lapse, so the bead was dropped on every
    pass forever while looking deferred-on-purpose. 101 of 112 live deferrals sat
    in the sibling `absent` state for exactly this reason.

    What survives unchanged is the property the test was really defending — none
    of these may raise. What changed is that being unreadable is now REPORTED
    rather than swallowed, and the two shapes are told apart: an ABSENT stamp
    needs a condition, a MALFORMED one needs its existing field corrected.
    """
    for bad in ("", "soon", "not-a-date", 0, [], {}):
        out = deferrals.evaluate([_row(defer_until=bad)], NOW)
        assert len(out) == 1, f"{bad!r} must be reported, not dropped"
        assert out[0].untestable, f"{bad!r} should read as untestable"
        assert "unparseable" in out[0].untestable
        assert out[0].conditionless is False, "it HAS a stamp; it is malformed"
        assert out[0].met is False, "unreadable must never read as met"
    # the absent case is the conditionless one, and says so differently
    absent = deferrals.evaluate([_row(defer_until=None)], NOW)
    assert len(absent) == 1 and absent[0].conditionless is True
    assert not absent[0].untestable


def test_a_row_that_is_not_a_dict_or_has_no_id_is_skipped():
    """The sweep runs over whatever the tracker returned. One malformed row must
    not cost the other 114."""
    rows = ["nonsense", None, {}, {"id": ""},
            _row("aegis-real", defer_until=_iso(timedelta(days=-1)))]
    assert [f.bead for f in deferrals.evaluate(rows, NOW)] == ["aegis-real"]


# --- structured resume conditions ---------------------------------------------

def test_a_met_closed_condition_is_reported_with_the_bead_it_waited_on():
    """The aegis-6noan specimen: deferred 'until franklin's converge lands', which
    landed the same day, and it sat nine days."""
    rows = [_row(notes="Resume when: closed:aegis-6noan.",
                 defer_until=_iso(timedelta(days=-9)))]
    f = deferrals.evaluate(rows, NOW, is_closed=lambda b: b == "aegis-6noan")[0]
    assert f.met and "CONDITION MET [closed:aegis-6noan]" in f.render()


def test_an_unmet_condition_on_an_unlapsed_deferral_says_nothing():
    rows = [_row(notes="resume_when: closed:aegis-other",
                 defer_until=_iso(timedelta(days=+5)))]
    assert deferrals.evaluate(rows, NOW, is_closed=lambda _b: False) == []


def test_CANNOT_TELL_is_reported_as_untestable_and_never_as_met():
    """The rule the cycle guard keeps for an unreadable tree, applied here. A
    lookup that failed must not send an admin to un-defer work whose blocker may
    still be open — 'we did not look' and 'we looked and it is unmet' are
    different claims and only one of them is safe to act on."""
    rows = [_row(notes="resume_when: closed:aegis-gone")]
    f = deferrals.evaluate(rows, NOW, is_closed=lambda _b: None)[0]
    assert not f.met
    assert "UNTESTABLE" in f.render() and "NOT unmet" in f.render()


def test_no_lookup_at_all_is_also_untestable_not_unmet():
    rows = [_row(notes="resume_when: closed:aegis-x")]
    assert deferrals.evaluate(rows, NOW)[0].untestable


def test_a_vocabulary_kind_this_module_cannot_test_says_so():
    """`sha-serving:` is in the bead's proposal and is not implemented. It must
    report as untested rather than silently read as absent."""
    rows = [_row(notes="resume_when: sha-serving:quipu=abc1234")]
    f = deferrals.evaluate(rows, NOW)[0]
    assert not f.met and "sha-serving:quipu=abc1234" in f.untestable


def test_prose_with_no_marker_never_guesses_a_condition():
    """'Un-defer when the operator acts' names no testable thing. A guess here reports
    work as ready that is not, which is worse than the silence it replaces."""
    rows = [_row(notes="Un-defer when the operator acts, or if a fifth copy is found.",
                 defer_until=_iso(timedelta(days=-4)))]
    f = deferrals.evaluate(rows, NOW)[0]
    assert f.condition is None and f.lapsed_days == 4      # lapsed only


def test_a_date_condition_is_decided_without_any_lookup():
    rows = [_row(notes=f"resume_when: date:{_iso(timedelta(days=-1))}")]
    assert deferrals.evaluate(rows, NOW)[0].met


def test_the_FIRST_marker_wins_because_notes_accumulate():
    """A bead's notes accumulate edits; the earliest declaration is the one whose
    author was deferring. Tested on the parser, because a row with an unmet,
    testable condition and no lapsed date is correctly SILENT — see the test
    below, which pins that silence."""
    cond = deferrals.parse_condition(
        "resume_when: closed:aegis-first\nlater edit — resume_when: closed:aegis-second")
    assert cond.kind == "closed" and cond.arg == "aegis-first"


def test_an_unmet_condition_with_no_lapsed_date_is_SILENT():
    """The quiet case that made the test above use the parser directly: a
    deferral still waiting on a thing that has not happened is working as
    intended and must produce no line."""
    rows = [_row(notes="resume_when: closed:aegis-other")]
    assert deferrals.evaluate(rows, NOW, is_closed=lambda _b: False) == []


# --- it REPORTS. it never un-defers. ------------------------------------------

def test_the_sweep_mutates_nothing_it_was_given():
    """Item 3 of the bead, asserted directly rather than by reading the code: a
    lapsed deferral may still be the right call."""
    import copy
    rows = [_row(defer_until=_iso(timedelta(days=-30)),
                 notes="resume_when: closed:aegis-6noan")]
    before = copy.deepcopy(rows)
    deferrals.evaluate(rows, NOW, is_closed=lambda _b: True)
    assert rows == before


# --- TRANSITIONS, not state (wu's constraint) ---------------------------------

def test_an_unchanged_deferral_is_reported_once_and_then_never(tmp_path):
    """115 lapsed deferrals printed every tend cycle is a channel the admin mutes
    within a day — the failure grant fixed in dfllto."""
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    seen = deferrals.Reported(tmp_path)
    first = deferrals.evaluate(rows, NOW)
    assert seen.unreported(first) == first
    seen.record(first)
    assert seen.unreported(deferrals.evaluate(rows, NOW)) == []


def test_a_CHANGED_state_re_reports(tmp_path):
    """Silence must mean 'nothing new', not 'nothing'. A deferral whose condition
    becomes met is new information about a bead already reported as lapsed."""
    rows = [_row(defer_until=_iso(timedelta(days=-9)),
                 notes="resume_when: closed:aegis-6noan")]
    seen = deferrals.Reported(tmp_path)
    seen.record(deferrals.evaluate(rows, NOW, is_closed=lambda _b: False))
    later = deferrals.evaluate(rows, NOW, is_closed=lambda _b: True)
    assert [f.bead for f in seen.unreported(later)] == ["aegis-1"]


def test_a_deferral_that_stops_lapsing_can_lapse_again_later(tmp_path):
    """Re-deferred to a new date, then that date passes too. Keeping the old key
    would silence exactly the re-lapse the sweeper exists for."""
    seen = deferrals.Reported(tmp_path)
    seen.record(deferrals.evaluate(
        [_row(defer_until=_iso(timedelta(days=-1)))], NOW))
    seen.record(deferrals.evaluate(
        [_row(defer_until=_iso(timedelta(days=+30)))], NOW))       # re-deferred
    again = deferrals.evaluate([_row(defer_until=_iso(timedelta(days=-1)))], NOW)
    assert seen.unreported(again) == again


def test_a_malformed_ledger_degrades_to_reporting_not_to_silence(tmp_path):
    """A ledger that cannot be read must not wedge the sweep, and must fail toward
    saying too much rather than too little."""
    seen = deferrals.Reported(tmp_path)
    seen.path.parent.mkdir(parents=True, exist_ok=True)
    seen.path.write_text("{ this is not json")
    findings = deferrals.evaluate([_row(defer_until=_iso(timedelta(days=-2)))], NOW)
    assert seen.unreported(findings) == findings


# --- the report ---------------------------------------------------------------

def test_the_report_counts_its_own_tail_rather_than_truncating_silently():
    """aegis-bro88: an instrument that reports its own blindness as a clean answer.
    'and 40 more' is information; a quietly short list is a wrong answer."""
    rows = [_row(f"aegis-{i:03}", defer_until=_iso(timedelta(days=-(i + 1))))
            for i in range(30)]
    lines = deferrals.report(deferrals.evaluate(rows, NOW), cap=5)
    assert "30 deferral(s)" in lines[0]
    assert len([ln for ln in lines if ln.startswith("    aegis-")]) == 5
    assert "and 25 more" in lines[-1]


def test_the_report_identifies_judgement():
    rows = [_row(defer_until=_iso(timedelta(days=-2)))]
    assert "judgement required" in deferrals.report(
        deferrals.evaluate(rows, NOW))[0].lower()


def test_no_findings_means_no_lines_at_all():
    assert deferrals.report([]) == []


def test_most_lapsed_first_so_the_cap_keeps_the_worst():
    rows = [_row("aegis-a", defer_until=_iso(timedelta(days=-2))),
            _row("aegis-b", defer_until=_iso(timedelta(days=-40)))]
    assert [f.bead for f in deferrals.evaluate(rows, NOW)] == ["aegis-b", "aegis-a"]


# --- the alerter: delivery, fail-open, and never un-deferring ------------------

class _Reg:
    pass


class _Panes:
    pass


def _alerter(tmp_path, rows, **kw):
    from shantytown.notify import DeferralAlerter
    kw.setdefault("push", lambda _r, _p, _m: "sattler")
    kw.setdefault("now", lambda: NOW)
    return DeferralAlerter(tmp_path, _Reg(), _Panes(), read=lambda: rows, **kw)


def test_the_alerter_pushes_a_lapsed_deferral_to_the_admin_once(tmp_path):
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    sent = []
    a = _alerter(tmp_path, rows, push=lambda _r, _p, m: sent.append(m) or "sattler")
    assert a.sweep() == ["aegis-1"]
    assert "LAPSED 26d ago" in sent[0]
    assert _alerter(tmp_path, rows).sweep() == [], "it repeated an unchanged state"


def test_an_UNREACHABLE_admin_records_nothing_so_the_finding_is_not_lost(tmp_path):
    """push_to_admin returns None when there is no admin or its pane is gone. If
    the sweep recorded these as said, they would never re-report — the state does
    not change again. A failed push must stay pending, never a silent success."""
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    assert _alerter(tmp_path, rows, push=lambda *_a: None).sweep() == []
    assert _alerter(tmp_path, rows).sweep() == ["aegis-1"], "the finding was lost"


def test_the_alerter_fails_open_when_the_store_cannot_be_read(tmp_path):
    """A broken sweep must never break a tend pass — every alerter here fails open."""
    from shantytown.notify import DeferralAlerter
    def boom():
        raise RuntimeError("br exploded")
    notes = []
    a = DeferralAlerter(tmp_path, _Reg(), _Panes(), read=boom,
                        push=lambda *_a: "sattler", log=notes.append)
    assert a.sweep() == []
    assert notes and "could not read the store" in notes[0]


def test_a_condition_lookup_that_raises_is_untestable_not_unmet(tmp_path):
    """The cannot-tell rule, end to end through the alerter."""
    rows = [_row(notes="resume_when: closed:aegis-x",
                 defer_until=_iso(timedelta(days=-3)))]
    sent = []
    def blow_up(_bead):
        raise RuntimeError("show failed")
    a = _alerter(tmp_path, rows, is_closed=blow_up,
                 push=lambda _r, _p, m: sent.append(m) or "sattler")
    # The raise must not escape: one unreadable bead may not cost the other 114.
    assert a.sweep() == []
    assert sent == [], "read errors belong to scheduled retries, not a ruling"


def test_a_future_deferral_produces_no_push_at_all(tmp_path):
    """The negative control at the integration level: a working deferral is
    silent, or the admin mutes the channel."""
    sent = []
    a = _alerter(tmp_path, [_row(defer_until=_iso(timedelta(days=+9)))],
                 push=lambda _r, _p, m: sent.append(m) or "sattler")
    assert a.sweep() == [] and sent == []


# --- condition-less deferrals: invisible to BOTH paths (aegis-hm8994) ----------

def test_a_deferral_with_NO_condition_at_all_is_reported_not_dropped():
    """101 of 112 live deferrals were in this state, silently, forever.

    No defer_until and no marker means nothing can ever make it lapse or be met,
    so the two `continue` guards could never fire for it — it fell through on
    every pass. Feeders skip status=deferred, so it was on no automated path at
    all. That is the aegis-ozqtz stall with a mechanism behind it.
    """
    out = deferrals.evaluate([_row("aegis-blind")], NOW)
    assert [f.bead for f in out] == ["aegis-blind"]
    assert out[0].conditionless is True
    assert out[0].lapsed_at is None and out[0].met is False


def test_the_conditionless_report_says_what_is_wrong_and_what_fixes_it():
    out = deferrals.evaluate([_row("aegis-blind")], NOW)
    text = "\n".join(deferrals.report(out))
    assert "NO RESUME CONDITION" in text
    assert "resume_when" in text          # names the remedy, not just the fault


def test_a_conditionless_deferral_reports_ONCE_like_every_other_finding(tmp_path):
    """The whole reason report-once exists: 101 of these would otherwise print
    every tend cycle and the admin would mute the channel inside a day."""
    seen = deferrals.Reported(tmp_path)
    first = deferrals.evaluate([_row("aegis-blind")], NOW)
    assert seen.unreported(first)
    seen.record(first)
    assert not seen.unreported(deferrals.evaluate([_row("aegis-blind")], NOW))


def test_attaching_a_condition_changes_the_state_so_it_reports_again(tmp_path):
    seen = deferrals.Reported(tmp_path)
    seen.record(deferrals.evaluate([_row("aegis-blind")], NOW))
    fixed = deferrals.evaluate(
        [_row("aegis-blind", defer_until=_iso(timedelta(days=-1)))], NOW)
    assert seen.unreported(fixed), "repairing it must not stay silent"
    assert fixed[0].conditionless is False and fixed[0].lapsed_at is not None


def test_a_FUTURE_defer_until_with_no_marker_is_NOT_conditionless():
    """The negative control that stops this becoming an always-firing channel.

    A bead deferred to next week has a perfectly good condition — the date. If
    the check keyed on the missing MARKER alone it would drag every ordinary
    future deferral into the blind set and the block would never be empty.
    """
    out = deferrals.evaluate(
        [_row("aegis-future", defer_until=_iso(timedelta(days=7)))], NOW)
    assert out == []


def test_the_blind_set_is_reported_SEPARATELY_and_never_buries_the_actionable():
    """aegis-1gy64 reproduced inside its own fix, if these were interleaved.

    With 101 blind against 1 lapsed, a merged most-lapsed-first list would push
    the one bead that needs a ruling below a wall of parked ones.
    """
    rows = [_row(f"aegis-blind{i}") for i in range(101)]
    rows.append(_row("aegis-lapsed", defer_until=_iso(timedelta(days=-3))))
    lines = deferrals.report(deferrals.evaluate(rows, NOW))
    text = "\n".join(lines)
    # the actionable one is named in full, above the blind block
    assert "aegis-lapsed" in text
    assert text.index("aegis-lapsed") < text.index("NO RESUME CONDITION")
    assert "1 deferral(s) need a ruling" in text
    assert "101 deferral(s) have NO RESUME CONDITION" in text
    # and the blind block is BOUNDED — the count is the information, not 101 lines
    assert len(lines) < 20
    assert "and 95 more" in text


def test_the_blind_block_leads_with_the_worst_priority():
    rows = [_row("aegis-p3", priority=3), _row("aegis-p1", priority=1)]
    text = "\n".join(deferrals.report(deferrals.evaluate(rows, NOW)))
    assert text.index("aegis-p1") < text.index("aegis-p3")


def test_parked_by_design_is_a_DECISION_and_is_not_reported_as_a_strand():
    """12 of 100 live blind deferrals carry this label. Their owners chose it.

    A blind-set block that can never be empty is one the admin stops reading —
    the exact aegis-1gy64 mechanism, arriving through the fix rather than the bug.
    """
    row = _row("aegis-parked", labels=["crash-stability", "parked:by-design"])
    assert deferrals.evaluate([row], NOW) == []


def test_blocked_on_a_HUMAN_is_still_reported_because_that_is_what_gets_forgotten():
    """The negative control for the label above, and the more important half.

    `blocked:human` is not a decision to stop looking — it is a bead waiting on a
    person, which is the state this whole mechanism exists to resurface. If the
    suppression were a `blocked:`/`parked:` prefix match it would swallow these.
    """
    for lab in ("blocked:human", "blocked:external", "parked", "parked:by-design-ish"):
        out = deferrals.evaluate([_row("aegis-b", labels=[lab])], NOW)
        assert len(out) == 1 and out[0].conditionless, f"{lab} must still report"


def test_a_marker_that_was_WRITTEN_but_does_not_parse_says_CORRECT_not_ADD():
    """Found on the live store: aegis-902vnu carries `resume_when: st`.

    No colon, so it yields no Condition at all and fell into the conditionless
    bucket — which tells its author to ADD a marker when one is already there and
    merely wrong. Same wrong-remedy trap as a malformed defer_until, one level
    down, and it is the reason a loose `resume_when:\\s*\\S+` census disagreed with
    the evaluator by exactly one bead.
    """
    out = deferrals.evaluate([_row("aegis-botched", notes="resume_when: st")], NOW)
    assert len(out) == 1
    assert out[0].conditionless is False, "a marker IS present; it is malformed"
    assert "does not parse" in out[0].untestable
    assert "correct the marker" in out[0].untestable


def test_a_WELL_FORMED_marker_is_still_parsed_normally():
    """Negative control: the botched-detector must not shadow the working path."""
    out = deferrals.evaluate(
        [_row("aegis-ok", notes="resume_when: date:2026-01-01T00:00:00Z")], NOW)
    assert len(out) == 1 and out[0].met is True
    assert not out[0].untestable and out[0].conditionless is False


def test_prose_containing_no_marker_at_all_is_conditionless_not_botched():
    """The other side of the same line: absent must not read as malformed."""
    out = deferrals.evaluate([_row("aegis-plain", notes="we will pick this up later")], NOW)
    assert len(out) == 1 and out[0].conditionless is True and not out[0].untestable


# --- false positives in the blind set (sattler, 2026-09-04) -------------------

def test_an_OPEN_bead_with_no_condition_is_NOT_a_strand():
    """`deferred()` feeds this deferred AND open rows, by design (boj8a2).

    That is right for the lapsed-date leg and wrong for this one: an open bead
    with no defer_until is not parked, it is in the ready pool where every feeder
    serves it. Flagging them claimed "nothing will ever surface this" about 42
    beads — 100% of the open rows on the board.
    """
    assert deferrals.evaluate([_row("aegis-open", status="open")], NOW) == []


def test_an_OPEN_bead_with_a_LAPSED_defer_until_STILL_reports():
    """THE REGRESSION THIS MUST NOT CAUSE, and the whole reason open rows are fed.

    aegis-f46wu was status=open carrying a defer_until and is invisible to any
    status-based sweep — it is the case boj8a2 exists to catch. The exclusion
    above keys on being condition-LESS, never on status alone.
    """
    out = deferrals.evaluate(
        [_row("aegis-f46wu", status="open",
              defer_until=_iso(timedelta(days=-2)))], NOW)
    assert len(out) == 1 and out[0].lapsed_at is not None
    assert out[0].conditionless is False


def test_an_OPEN_bead_with_a_MET_condition_still_reports():
    out = deferrals.evaluate(
        [_row("aegis-o", status="open", notes="resume_when: closed:aegis-x")],
        NOW, is_closed=lambda b: True)
    assert len(out) == 1 and out[0].met is True


def test_an_inbox_pointer_is_not_a_strand_because_startup_redelivers_it():
    """Its recipient being down is WHY it is sitting there, not proof it is lost.

    Excluded by reason rather than as a subset of the open-status rule: all 11
    live instances were open, so the status fix already removed them, but the two
    are independent and a deferred pointer would still not be blind.
    """
    row = _row("aegis-ptr", status="deferred",
               title="inbox: [from wu] some report")
    assert deferrals.evaluate([row], NOW) == []


def test_a_deferred_bead_merely_MENTIONING_inbox_is_still_a_strand():
    """Negative control: the exclusion is a title PREFIX, not a substring.

    Otherwise any bead whose title happens to contain the word would vanish from
    the report, which is the silent-exclusion failure this whole bead is about.
    """
    row = _row("aegis-real", title="fix the inbox: pointer lifecycle")
    out = deferrals.evaluate([row], NOW)
    assert len(out) == 1 and out[0].conditionless is True


class MechanicalHarness:
    def __init__(self, tmp_path, row, **kw):
        self.row = dict(row)
        self.releases, self.sent, self.logs = [], [], []
        def release(bead):
            self.releases.append(bead)
            self.row.update(status='open', defer_until=None, assignee='')
        kw.setdefault('release', release)
        kw.setdefault('show', lambda _: dict(self.row))
        self.alerter = _alerter(tmp_path, [self.row],
            push=lambda _r, _p, text: self.sent.append(text) or 'admin',
            log=self.logs.append, **kw)


def test_lapsed_timestamp_is_released_and_read_back_without_a_ruling(tmp_path):
    h = MechanicalHarness(tmp_path, _row(defer_until=_iso(timedelta(days=-1))))
    assert h.alerter.sweep() == []
    assert h.releases == ['aegis-1'] and h.sent == []
    assert 'verified open' in h.logs[-1]
    h.alerter.sweep()
    assert h.releases == ['aegis-1'] and h.sent == []


def test_release_retaining_owner_is_not_reported_as_verified(tmp_path):
    row = _row(defer_until=_iso(timedelta(days=-1)))
    h = MechanicalHarness(tmp_path, row)
    h.alerter._release = lambda _: h.row.update(status='open', defer_until=None)
    h.alerter.sweep()
    assert h.row['assignee'] == row['assignee']
    assert not any('verified open' in line for line in h.logs)
    assert any('release read-back still held' in line for line in h.logs)


def test_closed_condition_read_error_retries_next_pass_then_releases(tmp_path):
    answers = iter([None, True, True])
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:aegis-blocker'),
                          is_closed=lambda _: next(answers))
    assert h.alerter.sweep() == []
    assert h.releases == h.sent == []
    assert h.alerter.sweep() == []
    assert h.releases == ['aegis-1'] and h.sent == []
    h.alerter.sweep()
    assert h.releases == ['aegis-1'] and h.sent == []


def test_date_condition_releases_without_a_timestamp(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: date:2026-09-01'))
    h.alerter.sweep()
    assert h.releases == ['aegis-1'] and h.sent == []


def test_mechanical_release_cannot_override_other_gates(tmp_path):
    base = _row(notes='resume_when: closed:aegis-blocker')
    variants = [dict(labels=['needs-human']), dict(labels=['decision-operator']),
        dict(labels=['parked:by-design']),
        dict(defer_until=_iso(timedelta(days=1))),
        dict(dependencies=[{'id': 'aegis-other', 'dependency_type': 'blocks', 'status': 'open'}]),
        dict(notes='resume_when: closed:aegis-blocker and ask for approval'),
        dict(notes='resume_when: closed:aegis-blocker\nresume_when: date:2028-01-01'),
        dict(notes='resume_when: date:2026-09-01\nresume_when: approval from owner')]
    for n, change in enumerate(variants):
        h = MechanicalHarness(tmp_path / str(n), dict(base, **change), is_closed=lambda _: True)
        h.alerter.sweep()
        assert h.releases == [], change


def test_changed_row_at_write_boundary_is_not_released(tmp_path):
    row = _row(notes='resume_when: date:2026-09-01')
    h = MechanicalHarness(tmp_path, row, show=lambda _: dict(row, notes='resume_when: date:2028-01-01'))
    h.alerter.sweep()
    assert h.releases == h.sent == []


def test_indeterminate_release_is_read_next_pass_not_reposted(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: date:2026-09-01'))
    def release(bead):
        h.releases.append(bead)
        h.row.update(status='open', defer_until=None)
        raise RuntimeError('response lost after write')
    h.alerter._release = release
    h.alerter.sweep()
    h.alerter.sweep()
    assert h.releases == ['aegis-1'] and h.sent == []


def test_lapsed_unmet_condition_never_releases_and_unreachable_owner_is_reported(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:aegis-blocker',
        defer_until=_iso(timedelta(days=-2))), is_closed=lambda _: False)
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1
    assert 'LAPSED' in h.sent[0] and 'CONDITION MET' not in h.sent[0]


def test_met_condition_can_notify_but_never_clear_future_timestamp(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:aegis-blocker',
        defer_until=_iso(timedelta(days=2))), is_closed=lambda _: True)
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1
    assert 'CONDITION MET' in h.sent[0]


def test_incomplete_condition_read_is_retried_not_treated_as_open(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:aegis-blocker'),
        show=lambda bead: {'id': bead})
    h.alerter.sweep()
    assert h.releases == h.sent == []
    assert any('retry next pass' in msg for msg in h.logs)


def test_persistent_condition_read_failure_reports_once_after_three_passes(tmp_path):
    row = _row(priority=2, notes='resume_when: closed:missing')
    sent = []
    # Recreate the alerter each time: the budget must survive scheduled processes.
    for n in range(6):
        h = MechanicalHarness(tmp_path, row, is_closed=lambda _: None)
        h.alerter._push = lambda _r, _p, text: sent.append(text) or 'admin'
        h.alerter.sweep()
        assert len(sent) == (0 if n < 2 else 1)
    assert 'UNTESTABLE' in sent[0] and '3 consecutive' in sent[0]
    assert 'closed:missing' in sent[0]


def test_release_failures_are_bounded_and_deduplicated(tmp_path):
    def fail(*_):
        raise RuntimeError('unavailable')
    for arm in ('show', 'release', 'readback'):
        row = _row(priority=2, notes='resume_when: date:2026-09-01')
        options = {'show': fail} if arm == 'show' else {'release': fail}
        if arm == 'readback':
            options = {'release': lambda _: None}  # write returns, readback stays held
        h = MechanicalHarness(tmp_path / arm, row, **options)
        for n in range(6):
            h.alerter.sweep()
            assert len(h.sent) == (0 if n < 2 else 1), arm
        assert 'UNTESTABLE' in h.sent[0]


def test_fresh_dependency_gate_requests_judgment_without_releasing(tmp_path):
    row = _row(notes='resume_when: date:2026-09-01')
    h = MechanicalHarness(tmp_path, row, show=lambda _: dict(row, dependencies=[
        {'id': 'other', 'dependency_type': 'blocks', 'status': 'open'}]))
    h.alerter.sweep()
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1


def test_unsupported_condition_reports_even_before_future_timestamp(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: approval:owner',
        defer_until=_iso(timedelta(days=2))))
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1


def test_prose_before_condition_requires_judgment(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='Waiting for review. resume_when: date:2026-09-01'))
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1


def test_store_read_failure_reports_after_bounded_retries(tmp_path):
    h = MechanicalHarness(tmp_path, _row())
    def fail():
        raise RuntimeError('store unavailable')
    h.alerter._read = fail
    for _ in range(5):
        h.alerter.sweep()
    assert len(h.sent) == 1 and 'tracker-store' in h.sent[0]


def test_recovered_read_resets_retry_budget(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:other'),
                          is_closed=lambda _: None)
    h.alerter.sweep()
    h.alerter.sweep()
    h.alerter._is_closed = lambda _: False
    h.alerter.sweep()
    h.alerter._is_closed = lambda _: None
    h.alerter.sweep()
    h.alerter.sweep()
    assert not h.sent
    h.alerter.sweep()
    assert len(h.sent) == 1


def test_approval_prose_cannot_be_overridden_by_closed_condition(tmp_path):
    for n, notes in enumerate([
        'Needs the operator sign-off; resume_when: closed:X',
        'Needs the operator sign-off\nresume_when: closed:X',
        'resume_when: closed:X\nNeeds the operator sign-off',
    ]):
        h = MechanicalHarness(tmp_path / str(n), _row(notes=notes), is_closed=lambda _: True)
        h.alerter.sweep()
        assert not h.releases and len(h.sent) == 1


def test_lapsed_date_with_prose_still_requires_judgment(tmp_path):
    h = MechanicalHarness(tmp_path, _row(notes='Needs the operator sign-off',
        defer_until=_iso(timedelta(days=-1))))
    h.alerter.sweep()
    assert not h.releases and len(h.sent) == 1


def test_nonurgent_deferrals_log_once_without_losing_urgent_or_unknown_failures(tmp_path):
    rows = [_row('routine', priority=2, labels=['needs-human'], defer_until=_iso(timedelta(days=-1))),
            _row('urgent', priority=1, labels=['needs-human'], defer_until=_iso(timedelta(days=-1))),
            _row('unknown', priority=None, labels=['needs-human'], defer_until=_iso(timedelta(days=-1)))]
    sent, logs = [], []
    a = _alerter(tmp_path, rows, push=lambda _r, _p, msg: sent.append(msg) or 'admin',
                 log=logs.append)
    assert set(a.sweep()) == {'urgent', 'unknown'}
    assert 'routine' not in sent[0]
    assert 'urgent' in sent[0] and 'unknown' in sent[0]
    # Recipient observations are emitted for each attempted route, including
    # later probes. They must not weaken quiet-report or digest suppression.
    def report_logs():
        return [line for line in logs if not line.startswith((
            'deferral-recipient: ', 'deferral-sweep: store read complete '))]
    first_reports = report_logs()
    assert len(first_reports) == 4 and 'routine' in first_reports[0]
    assert first_reports[0].startswith('deferral log:')
    assert first_reports[1].startswith('deferral-sweep: ADMIN-DIGEST delivered count=2 digest=')
    assert any(line.startswith('deferral-recipient: ') for line in logs)
    assert a.sweep() == []
    assert len(sent) == 1 and report_logs() == first_reports
    assert logs.count('deferral-sweep: store read complete candidates=3') == 2


def test_routine_deferral_becoming_urgent_is_not_hidden_by_log_dedup(tmp_path):
    rows = [_row(priority=2, labels=['needs-human'], defer_until=_iso(timedelta(days=-1)))]
    sent = []
    a = _alerter(tmp_path, rows, push=lambda _r, _p, msg: sent.append(msg) or 'admin')
    assert a.sweep() == []
    rows[0]['priority'] = 1
    assert a.sweep() == ['aegis-1']
    assert len(sent) == 1

def test_overlapping_sweeps_deliver_one_identical_summary(tmp_path):
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    sent = []
    def push(_reg, _panes, text):
        sent.append(text)
        if len(sent) == 1:
            _alerter(tmp_path, rows, push=lambda _r, _p, m: sent.append(m) or "admin").sweep()
        return "admin"
    _alerter(tmp_path, rows, push=push).sweep()
    assert len(sent) == 1
    for _ in range(20):
        assert _alerter(tmp_path, rows, push=push).sweep() == []
    assert len(sent) == 1


def test_identical_delivered_summary_survives_finding_ledger_reset(tmp_path):
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    sent = []
    push = lambda _r, _p, m: sent.append(m) or "admin"
    assert _alerter(tmp_path, rows, push=push).sweep() == ["aegis-1"]
    (tmp_path / "notify/deferral-sweep.json").write_text("{}")
    assert _alerter(tmp_path, rows, push=push).sweep() == []
    assert len(sent) == 1
    rows.append(_row("aegis-new", defer_until=_iso(timedelta(days=-2)), labels=["needs-human"]))
    assert _alerter(tmp_path, rows, push=push).sweep() == ["aegis-new"]
    assert len(sent) == 2 and sent[0] != sent[1]


def test_failed_changed_summary_remains_retryable(tmp_path):
    rows = [_row(defer_until=_iso(timedelta(days=-26)), labels=["needs-human"])]
    sent = []
    push = lambda _r, _p, m: sent.append(m) or "admin"
    _alerter(tmp_path, rows, push=push).sweep()
    rows.append(_row("aegis-new", defer_until=_iso(timedelta(days=-2)), labels=["needs-human"]))
    assert _alerter(tmp_path, rows, push=lambda *_a: None).sweep() == []
    assert _alerter(tmp_path, rows, push=push).sweep() == ["aegis-new"]
    assert len(sent) == 2


def test_candidate_batch_cannot_replace_fresh_release_condition(tmp_path, monkeypatch):
    from shantytown import feed_check
    from shantytown.answer import Answer
    row = _row(notes='resume_when: closed:other')
    h = MechanicalHarness(tmp_path, row)
    calls = []
    class Backend:
        def closed_many(self, ids):
            calls.append(('batch', tuple(ids)))
            return Answer.complete_read({'other': True}, how='candidate fixture')
        def closed(self, bead):
            calls.append(('fresh', bead))
            return Answer.complete_read(False, how='condition changed after candidate read')
        def show(self, bead):
            calls.append(('show', bead))
            return Answer.complete_read(dict(row), how='fresh full detail')
    monkeypatch.setattr(feed_check, 'backend_adapter', lambda *args: Backend())
    h.alerter._show = None
    h.alerter._is_closed = None
    h.alerter.sweep()
    assert calls == [('batch', ('other',)), ('show', row['id']), ('fresh', 'other')]
    assert not h.releases


def test_unknown_candidate_batch_does_not_retry_individual_reads(tmp_path, monkeypatch):
    from shantytown import feed_check
    from shantytown.answer import Answer
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:other'))
    class Backend:
        def closed_many(self, ids):
            return Answer.complete_read({'other': None}, how='explicit unknown fixture')
        def closed(self, bead):
            raise AssertionError('UNKNOWN batch must not trigger individual fallback')
        def show(self, bead):
            raise AssertionError('UNKNOWN batch must not hydrate')
    monkeypatch.setattr(feed_check, 'backend_adapter', lambda *args: Backend())
    h.alerter._show = None
    h.alerter._is_closed = None
    h.alerter.sweep()
    assert not h.releases


def test_malformed_batch_verdict_is_unknown_not_truthy_release(tmp_path, monkeypatch):
    from shantytown import feed_check
    from shantytown.answer import Answer
    h = MechanicalHarness(tmp_path, _row(notes='resume_when: closed:other'))
    class Backend:
        def closed_many(self, ids):
            return Answer.complete_read({'other': 'closed'}, how='malformed fixture')
        def closed(self, bead):
            raise AssertionError('malformed batch must not retry')
    monkeypatch.setattr(feed_check, 'backend_adapter', lambda *args: Backend())
    h.alerter._show = None
    h.alerter._is_closed = None
    h.alerter.sweep()
    assert not h.releases
    assert any('invalid condition batch' in line for line in h.logs)


def test_urgent_recurrence_survives_remaining_quiet_finding(tmp_path):
    quiet = _row('routine', priority=2, labels=['needs-human'],
                 defer_until=_iso(timedelta(days=-1)))
    urgent = _row('urgent', priority=1, labels=['needs-human'],
                  defer_until=_iso(timedelta(days=-1)))
    rows = [quiet, urgent]
    sent = []
    a = _alerter(tmp_path, rows, push=lambda _r, _p, msg: sent.append(msg) or 'admin')
    assert a.sweep() == ['urgent']
    rows.remove(urgent)
    assert a.sweep() == []
    rows.append(urgent)
    assert a.sweep() == ['urgent']
    assert len(sent) == 2 and sent[0] == sent[1]
    assert 'routine' not in sent[0]
