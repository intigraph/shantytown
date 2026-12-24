"""`st agent cycle` — the guard that decides whether clearing an agent is safe (aegis-3laza).

SIBLING FILE, NOT A REPLACEMENT. tests/test_cycle.py pins the automatic driver
(notify.CycleDriver) that prompts a saturated agent on its own pane. This file
pins the VERB: the policy behind `st agent cycle <agent>`, which stops and relaunches
instead of asking the agent to `/clear`.

The verb exists because `/clear` is the wrong primitive three ways over, each
measured in one session: an agent cannot invoke it on itself, it drops the session
out of bypass into MANUAL, and the depth signal that should trigger it read `ok`
for an agent that was self-reporting saturation.

These tests pin the POLICY, not the tmux — the policy is the half whose failure
destroys work, and the half that must be checkable without a live fleet.

The refusal directions are asymmetric on purpose: refusing a safe cycle costs a
sentence, allowing an unsafe one costs the only copy of somebody's work. But a
guard that cries wolf gets routed around and then protects nothing, which is why
the stale-ref case below is a test and not a footnote.
"""
from __future__ import annotations
import json
from dataclasses import dataclass

from shantytown.cycle import CYCLE_REASON, Requests, assess, requires_checkpoint_bead
from shantytown.protocols import WorkItem


@dataclass
class _Stale:
    """Stands in for workspace.Staleness — the fields the guard reads.

    `dirty` is TRACKED modifications only. Untracked paths are their own field
    because they are their own risk — which is to say, none (aegis-4hwpdb).
    """
    dirty: bool = False
    unpushed: int = 0
    error: str | None = None
    untracked: tuple = ()
    untracked_count: int = 0
    #: Set when the FETCH failed but the tree itself read fine — the behind-count
    #: is unmeasured, the loss-risk fields are not (aegis-5ewwhl).
    unverified: str | None = None


def _clean(_tree):
    return _Stale()


CHECKPOINT = "mid-way through the read-back fix; budget test still to update"


def test_cycle_checkpoint_defaults_to_the_single_plate_item(monkeypatch):
    """plate() returns one WorkItem, not an iterable backlog.

    The checkpoint fallback must preserve that one-item contract: iterating the
    dataclass crashed ``st agent cycle --self --checkpoint-file`` before it could save
    the request.
    """
    import shantytown.cli as cli

    monkeypatch.setattr(cli, "_tracker", lambda _a: object())
    monkeypatch.setattr(
        cli, "_tracker_plate", lambda _tracker, _agent: WorkItem("aegis-y062io")
    )

    assert cli._cycle_anchor_bead(object(), "gennaro") == "aegis-y062io"


def test_cycle_checkpoint_without_a_plate_has_no_default(monkeypatch):
    import shantytown.cli as cli

    monkeypatch.setattr(cli, "_tracker", lambda _a: object())
    monkeypatch.setattr(cli, "_tracker_plate", lambda _tracker, _agent: None)

    assert cli._cycle_anchor_bead(object(), "gennaro") == ""


# --- the checkpoint gate ------------------------------------------------------

def test_a_cycle_without_a_checkpoint_is_refused():
    """THE ONE THING A CYCLE DESTROYS is context nobody wrote down. Everything else
    the relaunch restores, so this is the only precondition worth enforcing."""
    v = assess("malcolm", ["/tmp/x"], "", _clean)
    assert not v.ok
    assert "no checkpoint" in v.reason
    # The refusal must say what a good checkpoint CONTAINS. "Provide a reason"
    # produces "cycling", which is not a handoff.
    assert "next step" in v.reason


def test_whitespace_is_not_a_checkpoint():
    """The cheapest way past a required field is the space bar."""
    assert not assess("malcolm", ["/tmp/x"], "   \n\t ", _clean).ok


def test_the_checkpoint_rides_the_verdict():
    """It becomes the stop reason — the only durable record that this shutdown was
    deliberate. A cycle indistinguishable from a crash is how a deliberate stop
    silently became permanent (aegis-k9068)."""
    v = assess("malcolm", [], CHECKPOINT, _clean)
    assert v.ok and v.checkpoint == CHECKPOINT


# --- the loss gate ------------------------------------------------------------

def test_uncommitted_work_refuses_the_cycle():
    """Dirty is the strong case: it dies with the session and exists nowhere else."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT, lambda t: _Stale(dirty=True))
    assert not v.ok
    assert "would be lost" in v.reason
    assert "/w/ellie" in v.render() and "uncommitted" in v.render()


def test_unpushed_commits_refuse_the_cycle_and_are_counted():
    """Weaker than dirty — it survives on disk — but a cycle is exactly when a tree
    stops being looked at."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT, lambda t: _Stale(unpushed=3))
    assert not v.ok
    assert "3 commit(s) on no remote ref" in v.render()


def test_every_tree_is_checked_not_just_the_first():
    """An agent holds work in its crew clone AND every per-agent worktree. A guard
    that stops at the first clean tree misses the one with the work in it."""
    trees = ["/w/a", "/w/b", "/w/c"]
    seen = []

    def look(t):
        seen.append(t)
        return _Stale(dirty=(t == "/w/c"))

    v = assess("ellie", trees, CHECKPOINT, look)
    assert seen == trees, "the guard stopped early"
    assert not v.ok and len(v.risks) == 1 and v.risks[0].path == "/w/c"


def test_an_unreadable_tree_is_a_risk_not_a_pass():
    """CANNOT TELL IS NOT CLEAN — the same rule tree_staleness keeps for a failed
    `git status`. A tree we could not read might hold the only copy of something,
    which is the case this guard exists for."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT,
               lambda t: _Stale(error="not a git repository"))
    assert not v.ok
    assert "could not read" in v.render()


def test_a_clean_agent_with_a_checkpoint_may_cycle():
    """The common case has to actually pass, or the verb gets routed around."""
    v = assess("ellie", ["/w/ellie", "/w/ellie-wt"], CHECKPOINT, _clean)
    assert v.ok and v.risks == []
    assert "safe to cycle" in v.render()


def test_the_guard_does_not_manufacture_a_risk_the_measurement_did_not_find():
    """THE TRAP THE BEAD NAMES. A tree read against a STALE remote-tracking ref
    reports commits as stranded when they are already on origin — one agent showed
    '1 unpushed' for a commit that was already on origin/main.

    The fix is NOT a second heuristic here. workspace.tree_staleness(fetch=True)
    already fetches with --prune, which also closes the opposite and worse error: a
    DELETED upstream ref laundering an orphaned commit into 'safe'. So the guard
    takes the reading it is given and the CLI passes fetch=True. A guard that
    invented its own answer would disagree with `st crew` and `st ops doctor`, and
    three instruments giving three numbers is how a fleet learns to ignore all
    three."""
    v = assess("grant", ["/w/grant"], CHECKPOINT, _clean)
    assert v.ok


def test_allow_loss_is_a_separate_named_override():
    """NOT folded into a general --force, following arnold's ruling on the roles
    guard (aegis-ftmfn): when --force is the only gate, the flag someone reaches
    for to get past an unrelated nuisance also disarms the guard protecting their
    work.

    The risks are still REPORTED when overridden — proceeding is a decision, and a
    decision made without seeing its cost is not one."""
    def look(_t):
        return _Stale(dirty=True)

    assert not assess("ellie", ["/w/e"], CHECKPOINT, look).ok
    v = assess("ellie", ["/w/e"], CHECKPOINT, look, allow_loss=True)
    assert v.ok
    assert v.risks and v.risks[0].dirty, "an override must not hide what it overrode"


def test_the_refusal_names_the_override_without_teaching_force():
    """The message must not teach the habit it exists to prevent."""
    r = assess("ellie", ["/w/e"], CHECKPOINT, lambda t: _Stale(dirty=True)).reason
    assert "--allow-loss" in r
    assert "NOT a general --force" in r


def test_the_checkpoint_gate_runs_before_the_loss_gate():
    """Order matters for the message, not just the outcome: an agent with BOTH
    problems should be told to write its checkpoint first, because that is the
    thing only it can do. The tree can be pushed by anyone."""
    seen = []

    def look(t):
        seen.append(t)
        return _Stale(dirty=True)

    v = assess("ellie", ["/w/e"], "", look)
    assert not v.ok and "no checkpoint" in v.reason
    assert seen == [], "the loss gate ran before the cheaper checkpoint gate"


def _sans_stamp(data: dict) -> dict:
    """Every record carries WHEN it was requested (aegis-az0a40.1), so a request
    nothing consumes can age out of reading as a cycle in flight. Assert it is
    there and numeric, then compare the rest of the record exactly as before."""
    out = {}
    for who, rec in data.items():
        assert isinstance(rec.get("requested_at"), float), rec
        out[who] = {k: v for k, v in rec.items() if k != "requested_at"}
    return out


# --- the --self request path --------------------------------------------------

def test_a_self_request_is_durable(tmp_path):
    """An agent CANNOT cycle itself in-process: the stop kills the session, which
    kills the `st` doing the stopping. So --self can only be a request that
    something outside the session honours."""
    r = Requests(tmp_path)
    assert r.pending() == {}
    r.request("gennaro", CHECKPOINT)
    assert _sans_stamp(Requests(tmp_path).pending()) == {
        "gennaro": {"checkpoint": CHECKPOINT, "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None}}


def test_a_second_request_replaces_the_first(tmp_path):
    """Not a queue. The newer checkpoint is the better one, and a backlog of stale
    self-reports is worse than none."""
    r = Requests(tmp_path)
    r.request("gennaro", "old")
    r.request("gennaro", "newer and more accurate")
    assert _sans_stamp(r.pending()) == {"gennaro": {
        "checkpoint": "newer and more accurate", "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None}}


def test_a_request_is_cleared_only_after_the_cycle(tmp_path):
    """Cleared on COMPLETION, never on intent. A request dropped when the cycle is
    merely attempted vanishes if the relaunch refuses, and the agent waits forever
    for a cycle nobody is going to perform."""
    r = Requests(tmp_path)
    r.request("gennaro", CHECKPOINT)
    r.clear("malcolm")                       # someone else's — must not touch it
    assert _sans_stamp(r.pending()) == {
        "gennaro": {"checkpoint": CHECKPOINT, "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None}}
    r.clear("gennaro")
    assert r.pending() == {}


def test_a_malformed_ledger_reads_as_no_requests_not_as_a_crash(tmp_path):
    """A broken ledger must degrade to 'nothing pending', not wedge the supervisor
    for the whole fleet — the conservative direction beads.parse_extra_repos takes,
    for the same reason: one stray byte must not take down every agent."""
    r = Requests(tmp_path)
    r.path.parent.mkdir(parents=True, exist_ok=True)
    r.path.write_text("{not json at all")
    assert r.pending() == {}
    r.request("gennaro", CHECKPOINT)         # and it recovers on the next write
    assert _sans_stamp(r.pending()) == {
        "gennaro": {"checkpoint": CHECKPOINT, "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None}}


def test_a_json_non_object_also_reads_as_empty(tmp_path):
    """`[1,2,3]` parses fine and is not a map. Valid JSON of the wrong SHAPE is the
    variant a bare try/except around json.loads does not catch."""
    r = Requests(tmp_path)
    r.path.parent.mkdir(parents=True, exist_ok=True)
    r.path.write_text("[1, 2, 3]")
    assert r.pending() == {}


def test_the_cycle_reason_is_a_stable_marker():
    """`st fleet tend` and any drain match on this to tell a deliberate cycle from a
    crash or a retirement. A constant precisely so two spellings cannot drift
    apart in two files."""
    assert CYCLE_REASON == "cycle-requested"


def test_only_administrators_require_a_durable_checkpoint_bead():
    assert requires_checkpoint_bead("administrator", "")
    assert not requires_checkpoint_bead("administrator", "aegis-k0dko")
    assert not requires_checkpoint_bead("lead", "")
    assert not requires_checkpoint_bead("worker", "")


def test_requests_are_written_atomically(tmp_path):
    """The supervisor reads this on a timer while agents write it. A torn write
    reads as a malformed ledger — recoverable, but it would silently drop every
    pending request in the file."""
    r = Requests(tmp_path)
    r.request("a", "one")
    r.request("b", "two")
    assert _sans_stamp(json.loads(r.path.read_text())) == {
        "a": {"checkpoint": "one", "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None},
        "b": {"checkpoint": "two", "checkpoint_bead": "", "quipu_nodes": [], "no_in_place": False, "auto": False, "refused": None},
    }


# --- untracked files are NOT a gate (aegis-4hwpdb) ----------------------------
#
# The three acceptance cases from the bead, plus the one that is the whole reason
# it was filed: the guard's own exit path used to be a leak mechanism.

def _untracked(*files, dirty: bool = False):
    return lambda _t: _Stale(dirty=dirty, untracked=tuple(files),
                             untracked_count=len(files))


def test_a_clone_with_only_untracked_files_cycles():
    """Acceptance (a). A cycle relaunches the SAME clone; untracked files survive
    it untouched, so they are at risk from nothing the cycle does. Three cycles
    were refused in one night on strays this shape — a .playwright-mcp/, a png, a
    server.pid."""
    v = assess("kelly", ["/w/kelly"], CHECKPOINT,
               _untracked(".playwright-mcp/x.json", "shot.png", "server.pid"))
    assert v.ok, "untracked strays refused a cycle"
    assert v.risks == []


def test_a_modified_tracked_file_is_still_refused_with_the_same_message():
    """Acceptance (c). The loss gate is not being weakened — a tracked
    modification dies with the session and still stops the cycle, with the
    wording (and the named override) unchanged."""
    v = assess("ian", ["/w/ian"], CHECKPOINT, _untracked("stray.txt", dirty=True))
    assert not v.ok
    assert "would be lost" in v.reason and "--allow-loss" in v.reason
    assert "uncommitted changes" in v.render()


def test_an_untracked_mcp_backup_cycles_and_is_named_as_not_to_commit():
    """Acceptance (b), and THE case. wu's `.mcp.json.bak-mcpfix` greps positive
    for a live bearer token (aegis-3v10dt). The old guard refused the cycle and
    told him to commit the tree; `git add .` on that instruction publishes the
    token."""
    v = assess("wu", ["/w/wu"], CHECKPOINT, _untracked(".mcp.json.bak-mcpfix"))
    assert v.ok
    report = v.render()
    assert ".mcp.json.bak-mcpfix" in report
    assert "do NOT `git add` this" in report
    assert "may hold a live credential" in report


def test_the_untracked_report_never_says_to_commit_anything():
    """The defect was not the refusal, it was the REMEDY. This asserts the
    property directly rather than the wording of one message: no line of the
    untracked notice may propose committing, adding, or pushing."""
    v = assess("wu", ["/w/wu"], CHECKPOINT,
               _untracked(".mcp.json.bak", "notes.md", "shot.png"))
    for line in v.notice_lines():
        low = line.lower()
        assert "commit" not in low, line
        assert "st repo push" not in low, line
        assert "git add ." not in low, line


def test_a_secret_inside_an_untracked_directory_is_still_named():
    """Why the cycle path asks git for --untracked-files=all: the collapsed form
    reports `.playwright-mcp/` and the credential inside it goes unnamed."""
    v = assess("kelly", ["/w/kelly"], CHECKPOINT,
               _untracked(".playwright-mcp/mcp.json.bak"))
    assert v.ok
    assert "do NOT `git add` this" in v.render()


def test_every_secret_is_named_even_past_the_sample_cap():
    """An untracked build directory must not bury the one line that matters."""
    files = [f"build/f{i}.o" for i in range(40)] + [".env.local"]
    v = assess("kelly", ["/w/kelly"], CHECKPOINT, _untracked(*files))
    report = v.render()
    assert ".env.local" in report and "do NOT `git add`" in report
    assert "41 untracked file(s)" in report
    assert "more)" in report, "the sample cap did not summarise the remainder"


def test_untracked_files_are_reported_on_a_refusal_too():
    """A refusal for tracked dirt is exactly when an agent is about to reach for
    `git add .`, so that is the moment the do-not-commit line must be visible."""
    v = assess("ian", ["/w/ian"], CHECKPOINT,
               _untracked(".mcp.json.bak", dirty=True))
    assert not v.ok
    assert "do NOT `git add` this" in v.render()


def test_a_staleness_reading_without_the_untracked_fields_still_judges():
    """`staleness` is injected. A stand-in predating these fields must not raise
    inside the LOSS gate — a reporting nicety may not break the guard."""
    @dataclass
    class _Old:
        dirty: bool = False
        unpushed: int = 0
        error: str | None = None

    v = assess("ellie", ["/w/e"], CHECKPOINT, lambda _t: _Old(dirty=True))
    assert not v.ok and v.untracked == []


# --- unpushed + an unreachable remote is a NOTICE, not a refusal (aegis-tig80i)
#
# The asymmetry TreeRisk's own docstring already states: `dirty` dies with the
# session; `unpushed` SURVIVES THE CYCLE ON DISK. So refusing to cycle a
# saturated agent over unpushed commits trades a weaker risk (they get forgotten)
# for a stronger one (the agent hits the hard context wall, cannot compact, and
# therefore cannot write a checkpoint — losing the unwritten context for good).
#
# During a forge outage that trade is also UNWINNABLE: the refusal advises
# `st repo push`, which cannot succeed, so `st fleet tend` re-requests the cycle forever.
#
# Every test below is about keeping this narrow. Relaxing a loss gate is only
# defensible if it cannot be reached by accident.

def _unpushed(n=2):
    return lambda _tree: _Stale(unpushed=n)


def test_unpushed_with_an_UNREACHABLE_remote_does_not_refuse():
    """The bug. Measured-unreachable means the advised remedy is impossible."""
    v = assess("dearing", ["/w/infra-wt"], CHECKPOINT, _unpushed(),
               reachable=lambda _t: False)
    assert v.ok is True
    assert v.risks == []
    assert len(v.stranded) == 1 and v.stranded[0].unpushed == 2


def test_the_stranded_notice_still_says_to_push_them():
    """Not refusing must not mean going quiet. Untracked strays are reported with
    no instruction to commit them; these are the opposite — real commits that
    MUST be pushed later — so the notice carries the instruction."""
    v = assess("dearing", ["/w/infra-wt"], CHECKPOINT, _unpushed(),
               reachable=lambda _t: False)
    text = "\n".join(v.notice_lines())
    assert "/w/infra-wt" in text
    assert "PUSH THESE" in text and "st repo push" in text


def test_unpushed_with_a_REACHABLE_remote_STILL_REFUSES():
    """Unchanged behaviour when pushing is possible — which is the normal case.
    The remedy works, so the gate should insist on it."""
    v = assess("dearing", ["/w/tree"], CHECKPOINT, _unpushed(),
               reachable=lambda _t: True)
    assert v.ok is False and len(v.risks) == 1 and v.stranded == []


def test_COULD_NOT_TELL_keeps_gating():
    """THE DIRECTION THAT MATTERS. `remote_reachable` is three-state and None
    means we did not establish anything. An unproven probe must never be able to
    stand down a loss gate — uncertainty resolves toward keeping work safe."""
    v = assess("dearing", ["/w/tree"], CHECKPOINT, _unpushed(),
               reachable=lambda _t: None)
    assert v.ok is False and v.stranded == []


def test_a_probe_that_RAISES_keeps_gating():
    """Same rule for a broken probe: an exception is not evidence of an outage."""
    def boom(_t):
        raise OSError("probe blew up")
    v = assess("dearing", ["/w/tree"], CHECKPOINT, _unpushed(), reachable=boom)
    assert v.ok is False and v.stranded == []


def test_DIRTY_is_never_downgraded_even_when_the_remote_is_unreachable():
    """THE ARM THIS MUST NOT BREAK. Uncommitted work dies with the session
    whatever the remote is doing, so an outage is not a reason to wave it
    through. A tree that is both dirty and unpushed refuses on the dirt."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT,
               lambda _t: _Stale(dirty=True, unpushed=3),
               reachable=lambda _t: False)
    assert v.ok is False
    assert v.risks and v.risks[0].dirty is True
    assert v.stranded == []


def test_an_unreadable_tree_is_still_a_risk_when_the_remote_is_down():
    """`error` means the tree could not be read at all — it might hold the only
    copy of something. The outage exemption is about a MEASURED unpushed count,
    not about any refusal that happens during an outage."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT,
               lambda _t: _Stale(error="could not read"),
               reachable=lambda _t: False)
    assert v.ok is False and v.stranded == []


def test_a_clean_tree_probes_nothing():
    """The probe is a network call on the cycle path. It must not fire for a tree
    with nothing at stake, or the gate becomes slower than the wall it prevents."""
    calls = []

    def probe(tree):
        calls.append(tree)
        return False

    v = assess("ellie", ["/w/a", "/w/b"], CHECKPOINT, _clean, reachable=probe)
    assert v.ok is True and calls == []


# --------------------------------------------------------------------------
# aegis-5ewwhl: a dead remote must not refuse a cycle it cannot help
# --------------------------------------------------------------------------

DEAD = ("fetch failed against origin/main — the remote-tracking ref is frozen, "
        "so a behind-count here would compare the tree against itself. "
        "Loss risk below IS measured")


def test_a_dead_remote_does_NOT_refuse_a_clean_tree_with_nothing_unpushed():
    """The fleet-wide stall, in one assertion.

    During the forge sshd outage a failed fetch set `Staleness.error`; `assess`
    reads an error as a tree it could not READ and refuses, correctly, because
    such a tree might hold the only copy of something. But a failed FETCH is not
    an unreadable tree — `unpushed`, `dirty` and `untracked` were all measured
    from local refs. So every agent was refused on clean trees with nothing
    unpushed, and the refusal was permanent: its stated remedy is "commit and
    `st repo push` first", which cannot succeed against a remote that is down.

    The cost is the part that makes this P1 rather than a nuisance: a cycle is
    how a saturated session is recovered, so the wall that stops the cycle is
    the wall the cycle exists to get past. Two agents measured blocked in one
    night, both codex — the lane the governor most wants trimmed.
    """
    v = assess("ellie", ["/w/ellie"], CHECKPOINT, lambda t: _Stale(unverified=DEAD))

    assert v.ok, f"a clean tree with 0 unpushed must cycle: {v.render()}"
    assert not v.risks
    # Reported, never silent: an agent that cycled without a currency reading
    # has to know to re-check once the remote is back.
    line = "\n".join(v.notice_lines())
    assert "currency NOT measured" in line
    assert "/w/ellie" in line
    assert "REFUSED" not in v.render()


def test_an_UNREADABLE_tree_still_refuses_even_though_a_dead_remote_does_not():
    """The distinction the fix rests on, asserted so it cannot be collapsed
    back. `error` (could not read the tree) keeps refusing; `unverified` (could
    not reach the remote) does not. Same outage, opposite verdicts, and the
    difference is whether the loss-risk fields were measurable at all."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT,
               lambda t: _Stale(error="could not count commits"))
    assert not v.ok
    assert v.risks


def test_a_dead_remote_does_NOT_disarm_the_gate_for_a_DIRTY_tree():
    """The loss gate must survive the fix. Uncommitted tracked work is never
    downgraded by an unreachable remote — unlike unpushed-only, which
    aegis-tig80i already reports rather than refuses, because `st repo push` cannot
    succeed during an outage and a permanent refusal protects nothing."""
    v = assess("ellie", ["/w/ellie"], CHECKPOINT,
               lambda t: _Stale(dirty=True, unpushed=2, unverified=DEAD))
    assert not v.ok, "dirty work is still loss risk when the remote is down"
    assert v.risks


def test_one_unpushed_commit_refuses_or_strands_BY_REACHABILITY_not_by_outage():
    """Acceptance arm 2 of aegis-5ewwhl, pinned where it actually lands.

    sattler's acceptance reads "with 1 unpushed commit it still refuses". That
    holds wherever the remote can be reached — but it CONFLICTS with the landed
    ruling of aegis-tig80i (0d2bdd8, 2026-09-09), which downgrades unpushed-only
    behind a MEASURED-unreachable remote to a notice, on the ground that
    `st repo push` cannot succeed and a permanent refusal protects nothing.

    Both are pinned here rather than one being quietly chosen, because this fix
    is what makes the difference observable: before it, the failed-fetch `error`
    short-circuited `assess` and tig80i's path was never reached during an
    outage. The three arms, measured:
    """
    def judge(reach):
        return assess("ellie", ["/w/ellie"], CHECKPOINT,
                      lambda t: _Stale(unpushed=1, unverified=DEAD),
                      reachable=reach)

    # Remote reachable (e.g. a GitHub worktree while only the LAN forge is down):
    # sattler's arm 2, exactly.
    assert not judge(lambda t: True).ok

    # COULD NOT TELL keeps gating — uncertainty resolves toward keeping work.
    assert not judge(lambda t: None).ok

    # Remote MEASURED unreachable: tig80i governs. Not a refusal, but never
    # silent — the work is named and the instruction to push it later is kept.
    v = judge(lambda t: False)
    assert v.ok and v.stranded and not v.risks
    assert "no remote ref" in "\n".join(v.notice_lines())
