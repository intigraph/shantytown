"""EVERY send site is CLASSIFIED, and a new one cannot appear unclassified.

aegis-5vxmz. The operator asked for the agent name on "all send keys". The obvious way
to guarantee "all" is to prefix at the transport, where every send necessarily
passes — and that is exactly what this repo must not do: two of the send sites
carry a shell command line and a prompt answer, not prose (see
shantytown/attribution.py for the full argument). So "all" is guaranteed the
other way: the exception list is made EXPLICIT, and this test is what stops it
from silently growing.

WHAT THIS TEST CAN AND CANNOT PROVE, stated plainly because a guard whose
strength is overestimated is worse than none:

  IT PROVES   the set of `*.send(...)` call sites in shantytown/ is EXACTLY the
              set enumerated below. A new one — or a moved/renamed one — fails
              until somebody writes down which kind it is. That is the property
              worth having: the next person to add a pane message cannot forget,
              because the test stops them and names the decision.
  IT PROVES   that every site marked `attributed-here` really does pass its text
              through attribute(). A classification that lies about the line it
              sits on is caught.
  IT DOES NOT prove `attributed-upstream` sites are truly attributed upstream —
              that is a data-flow claim across functions, and no static check
              here makes it. Those sites have their own behavioural tests
              (test_inbox.py's differential pair, test_attribution.py below), and
              the inventory entry names them so the link is followable.

Keyed by (file, enclosing function) rather than line number on purpose: line
numbers churn on every edit above them, and a guard that cries wolf gets
neutered. A function rename does fail this test — correctly, since the site has
moved and deserves a fresh look.
"""
from __future__ import annotations
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "shantytown"

ATTRIBUTED_HERE = "attributed-here"          # attribute() wraps the text argument
ATTRIBUTED_UPSTREAM = "attributed-upstream"  # the composer signed it already
BARE = "bare-by-design"                      # not prose; signing it would break it

INVENTORY: dict[tuple[str, str], tuple[str, str]] = {
    ("admin_inbox.py", "sweep"): (
        ATTRIBUTED_UPSTREAM,
        "Batch forwards exact persisted bodies signed by _cmd_inbox, hash-bound "
        "at enqueue; test_admin_inbox pins sender preservation through CLI+drain."),
    ("cli.py", "_kickoff_after_cycle"): (
        ATTRIBUTED_HERE,
        "anchor/resume kickoff after a completed cycle; sender is st agent cycle."),
    ("sling_cli.py", "command"): (
        ATTRIBUTED_UPSTREAM,
        "sling.prepare signs the pointer with attribute() after its receipt marker. "
        "test_sling_multihost verifies the source identity at the receiving inbox."),
    ("quiet_notice.py", "_settle_ephemeral"): (
        ATTRIBUTED_HERE,
        "quiet-time hold/lift notice to a live ephemeral job whose card is gone, "
        "typed into its launch pane; sender is `st fleet tend`."),
    ("notify.py", "wake_recipient"): (
        ATTRIBUTED_HERE,
        "blocked-worker push into a coordinator's pane; sender is `st fleet tend`."),
    ("notify.py", "push_to_own_pane"): (
        ATTRIBUTED_HERE,
        "cycle prompt + haul feed/handoff into an agent's own pane. The chokepoint "
        "for those message composers, so a NEW tend message is signed by default."),
    ("notify.py", "push_to_role"): (
        ATTRIBUTED_HERE,
        "idle-fleet, blocked-stale and stalled escalations into the admin's pane "
        "(push_to_admin delegates here), and new-seed/unranked notices into the "
        "[triage] recipient's pane."),
    ("notify.py", "deliver_backstop"): (
        ATTRIBUTED_HERE,
        "Operator-ask escalation to Hammond from the existing tend pass; "
        "attribute(text, ST_TEND) signs the verified recipient's pane message."),
    ("notify.py", "_deliver_agent"): (
        ATTRIBUTED_HERE,
        "StalledAlerter's self-heal nudge; the one tend push that does not route "
        "through the three helpers above."),
    ("cli.py", "_observe_live"): (
        BARE,
        "runtime.trust_answer() — an ANSWER consumed by the folder-trust chooser "
        "during the post-launch live check, "
        "not a message. Signing it would answer a different question."),
    ("cli.py", "_send_or_read_inbox"): (
        ATTRIBUTED_UPSTREAM,
        "msg = attribute(msg, sender) after sender verification in _send_or_read_inbox. Behaviour pinned by "
        "test_inbox.py::test_a_pane_message_names_its_sender and its control."),
    ("cli.py", "_job_pane"): (
        ATTRIBUTED_HERE,
        "one live line into a running job's pane; the sender is the verified "
        "identity that may queue that kind of job."),
    ("cli.py", "_inbox_durable"): (
        ATTRIBUTED_UPSTREAM,
        "the same `msg` _send_or_read_inbox attributed, handed in as a parameter."),
    ("delivery.py", "supervise"): (
        ATTRIBUTED_UPSTREAM,
        "replays the exact retained pre-type body, preserving its original sender. "
        "test_delivery_custody::test_recovery_preserves_original_sender checks "
        "that recovery neither drops nor replaces the signature."),
    ("cli.py", "_deliver_startup_inbox"): (
        ATTRIBUTED_HERE,
        "offline durable messages injected by the verified launcher; sender is "
        "`st startup`, not the operator who happened to start the session."),
    ("cli.py", "_dream_sweep"): (
        ATTRIBUTED_HERE,
        "scheduled dream assignment into the selected agent's pane; sender is "
        "the st work dream scheduler, not a person."),
    ("cli.py", "route"): (
        ATTRIBUTED_HERE,
        "governed-workflow assignment from the quipu event router; sender is the "
        "ROUTER (`st quipu-events`), because no person composed it."),
    ("cli.py", "route_run"): (
        ATTRIBUTED_HERE,
        "shuttle run state change from the windowed-graph poll; same router, "
        "same reason — the graph composed this line, not a person."),
    ("cli.py", "wake"): (
        ATTRIBUTED_HERE,
        "an ephemeral job's result woken into its spawner's live pane "
        "(_spawn_result_route, aegis-0dh5), signed ST_JOB_RESULT. The line is "
        "eph.wake_text: ledger fields only, never the job agent's summary, so "
        "st's name never vouches for PR-shaped text."),
    ("dispatch.py", "go"): (
        ATTRIBUTED_UPSTREAM,
        "p.text was signed in Dispatcher.plan(), so the prefix also reaches "
        "--dry-run and triage. test_attribution.py has the differential pair."),
    ("cli.py", "_cycle_soft"): (
        BARE,
        "the harness's own CLEAR COMMAND (`/clear`), typed into a live pane by "
        "`st agent cycle`. A slash command is parsed by the runtime, not read by "
        "the model: `[from hammond] /clear` is not an attributed instruction, it "
        "is a line of prose that clears nothing and lands in the transcript as a "
        "message the agent must then answer. Same class as the launch line "
        "below — signing it would break the only thing it does."),
    ("runtime.py", "start"): (
        BARE,
        "the LAUNCH COMMAND LINE. A prefix here is a shell syntax error and every "
        "launch on the host fails. Both ClaudeRuntime and StoplessRuntime."),
}


class _Sends(ast.NodeVisitor):
    """Collect (function, node) for every `<something ending in panes>.send(...)`."""

    def __init__(self) -> None:
        self.found: list[tuple[str, ast.Call]] = []
        self._fn: list[str] = []

    def _enter(self, node):
        self._fn.append(node.name)
        self.generic_visit(node)
        self._fn.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter

    def visit_Call(self, node: ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr == "send":
            # `panes.send`, `self.panes.send`, `self._panes.send` — the receiver's
            # last identifier is what names it. Matching on the NAME rather than a
            # type keeps this a text-level guard, which is the honest thing: it is
            # a checklist enforcer, not a type checker.
            recv = f.value
            name = (recv.id if isinstance(recv, ast.Name)
                    else recv.attr if isinstance(recv, ast.Attribute) else "")
            if name.lstrip("_").endswith("panes"):
                self.found.append((self._fn[-1] if self._fn else "<module>", node))
        self.generic_visit(node)


def _sites() -> dict[tuple[str, str], ast.Call]:
    out: dict[tuple[str, str], ast.Call] = {}
    for path in sorted(SRC.glob("*.py")):
        v = _Sends()
        v.visit(ast.parse(path.read_text()))
        for fn, node in v.found:
            out[(path.name, fn)] = node
    return out


def test_no_pane_send_site_is_unclassified():
    """The guard. A new send site fails here until someone says which kind it is."""
    found = set(_sites())
    listed = set(INVENTORY)
    new = found - listed
    gone = listed - found
    assert not new, (
        f"UNCLASSIFIED pane send site(s): {sorted(new)}. Every send-keys call types "
        f"at the same prompt the operator uses, so an unsigned one is "
        f"indistinguishable from the operator (aegis-5vxmz). Wrap the text in "
        f"attribution.attribute(text, sender) and add it here as "
        f"{ATTRIBUTED_HERE!r} — or, if it carries a command line or a prompt "
        f"answer rather than prose, add it as {BARE!r} with the reason.")
    assert not gone, (
        f"inventory names send site(s) that no longer exist: {sorted(gone)}. "
        f"Removed, or moved to a renamed function? Re-classify rather than "
        f"deleting the entry blind — a site that moved is a site to re-read.")


def test_every_attributed_here_site_really_calls_attribute():
    """The control for the classification itself. Without this, 'attributed-here'
    would be a comment, and this repo's own line is that a claim nobody enforces
    is a comment."""
    sites = _sites()
    for key, (kind, why) in INVENTORY.items():
        if kind != ATTRIBUTED_HERE or key not in sites:
            continue   # a missing site is the FIRST test's finding, not this one's
        node = sites[key]
        text = node.args[1] if len(node.args) > 1 else None
        assert (isinstance(text, ast.Call)
                and isinstance(text.func, ast.Name)
                and text.func.id == "attribute"), (
            f"{key} is classified {ATTRIBUTED_HERE!r} ({why}) but its text argument "
            f"is not an attribute(...) call. Either sign it or re-classify it.")


def test_the_bare_sites_are_the_ones_we_argued_for():
    """A positive control on the EXCEPTION LIST — the part of this design that can
    rot quietly. The whole scheme is 'the transport stays dumb and the exceptions
    are explicit'; if the exception list grows, the scheme has stopped paying for
    itself and the transport-level prefix deserves re-arguing. Failing here is a
    prompt to have that argument, not merely to bump a number.

    THE ARGUMENT, HAD (2026-09-21, third member added). All three exceptions are
    the same kind of thing, and it is a kind with a sharp edge: text the RUNTIME
    PARSES, rather than text the MODEL READS. A launch line is parsed by a shell,
    a trust answer by a chooser, a clear command by the TUI's slash-command
    dispatcher. None of them is ever seen by a model as a message, so there is
    nobody for a `[from X]` prefix to inform — and in all three cases the prefix
    does not merely fail to help, it BREAKS the thing: a signed launch line is a
    shell syntax error, a signed `/clear` is prose that clears nothing and lands
    in the transcript as a message the agent must answer.

    So the scheme still pays for itself and the transport-level prefix does not
    need re-arguing: the exception list has one rule, not three special cases,
    and a fourth member is admissible only if it is parsed rather than read. A
    send that a MODEL will read is signed — no matter who composed it."""
    bare = {k for k, (kind, _) in INVENTORY.items() if kind == BARE}
    assert bare == {("cli.py", "_observe_live"), ("cli.py", "_cycle_soft"),
                    ("runtime.py", "start")}, sorted(bare)
