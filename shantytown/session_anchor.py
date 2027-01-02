"""session_anchor — every session starts holding its work (aegis-7edci3).

`st anchor` answers the three questions a fresh session needs first: who am I,
what is on my plate, who hears my stops. Until this hook, nothing ASKED it. A
session got identity and plate only if the dispatch note typed into its pane
happened to carry them, or if the agent thought to run `st anchor` by itself —
at exactly the moment it had just been emptied of the knowledge that it should.

Measured before this hook (2026-09-30): `st anchor` appeared in the SessionStart
group of 0 of 3 emitted role settings files, on both a Linux fleet and a Mac.

So SessionStart runs the anchor and injects it. Claude Code fires SessionStart
for `startup`, `resume`, `clear` and `compact` (and injects the hook's stdout as
context for each), so one matcher-free registration covers a fresh launch, a
cycle and the far side of a compaction. That is the post-compact re-anchor, with
no second hook to keep in step.

THE SAME RENDER AS `st anchor`, in-process, so the two cannot disagree: this is
`cli.main(["anchor", <agent>])` with its stdout captured. Anything anchor learns
to say later, the session start says too.

FAIL-OPEN, ALWAYS, like resume_brief: every path returns 0, because a hook that
can refuse a session start can take an agent off the fleet. But an anchor that
could not LOOK says so in one line instead of going quiet — silence here would
read as "nothing on your plate", which is the one wrong answer a plate surface
must never give (anchor's own exit 2: "I could not look" is not "fine").
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys

from . import job_first
from .ephemeral import is_ephemeral_name

# Recognisable in the transcript, to the agent, to a human reading the pane,
# and to a test. One spelling, named once.
BANNER = "[st anchor — session start]"
DIRECTIVES = ("Check governing Directives in Quipu before acting; record new "
              "operator directives verbatim as Directive entities.")

# anchor's first line: "  You are <name> — <role>[, reports to <lead>]."
_ROLE_RE = re.compile(r"You are \S+ — ([A-Za-z0-9_-]+)")

_ALL = (
    "  STARTUP",
    "    Execute the plate item now; there is no one downstream to hand it to.",
    "    Measure the current state on the item before you change anything.",
    "    " + DIRECTIVES,
    "    When done: close it with a falsifiable reason (before -> after), report",
    "    to your lead (`st inbox -d <lead> ...`), then consult Top of your plate and Coming due.",
    "    Never block your pane on a question: record it on the item, recommend.",
)
# No `st ready`: st has no such verb, and the tracker's ready command is
# deployment-specific. test_every_injected_st_verb_is_real pins this.
_EMPTY = "    Plate empty: consult Top of your plate and Coming due, then your lead."
_BY_ROLE = {
    "lead": ("    As a lead, sweep YOUR OWN plate before feeding reports from the pool.",),
    "administrator": ("    As the administrator, drain stop events and feed idle agents first.",),
}
# The same two duties where a pool exists: the work goes to jobs, not to crew.
_BY_ROLE_POOL = {
    "lead": ("    As a lead, start jobs for YOUR OWN plate first, then for your reports' plates.",),
    "administrator": ("    As the administrator, drain stop events first, then start jobs for the "
                      "ready work.",),
}


def rules_line(query: str | None, role: str) -> str | None:
    """Where this deployment keeps its process rules, if it declared one.

    Process rules live in the graph, not in instruction files (aegis-94s). The
    stored-query name is deployment data (SHANTY_RULES_QUERY), so this public
    package names no deployment. A read that fails or returns nothing is
    UNKNOWN: an agent must not fall back to a remembered rulebook.
    """
    if not query:
        return None
    who = f" for role `{role}`" if role else ""
    return (f"    Process rules: run stored query `{query}`{who} now; "
            "a failed or empty read means the rules are UNKNOWN.")


def startup_lines(role: str, plate_empty: bool, plate_stale: bool = False, *,
                  pool: bool = False, ephemeral: bool = False,
                  apply: bool = False) -> list[str]:
    """The role's startup instructions. Generic by design: no deployment names,
    because this ships in a public package and every deployment reads it.

    `pool`: the deployment declares an ephemeral pool, so standing crew are told
    to turn the plate into jobs. `ephemeral`: this session IS a job. It carries a
    crew role on its card, and that role's text would send it looking for more
    work or for jobs it may not start. `apply`: apply jobs are switched on here."""
    lines = list(_ALL)
    if ephemeral:
        lines[1] = "    " + job_first.OWN_ITEM
        return lines
    if pool:
        lines[1:2] = [
            "    Turn your plate into ephemeral jobs, independent ones at the same time.",
            "    " + job_first.BY_HAND,
            f"    To start one: {job_first.start(role, apply=apply)}.",
        ]
    if plate_stale:
        if pool:
            lines.insert(2, "    Verify the stale plate item's current status before "
                            "you start a job for it.")
        else:
            lines[1] = "    Verify the stale plate item's current status before executing it."
    if plate_empty:
        lines.append(_EMPTY)
    lines += (_BY_ROLE_POOL if pool else _BY_ROLE).get(role, ())
    return lines


def _run_anchor(root: str, agent: str) -> tuple[int, str]:
    from . import cli
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            rc = cli.main(["--root", root, "anchor", agent])
        except SystemExit as e:  # argparse and friends
            rc = e.code if isinstance(e.code, int) else 1
    return int(rc or 0), out.getvalue()


def settle_cycle_request(root: str, agent: str, payload, now=None) -> bool:
    """A newly STARTED process serves its predecessor's cycle request (aegis-zxor).

    Only `source == "startup"`: a clear is settled by the cycle that typed it,
    which still has to verify the fresh session, and resume/compact keep the
    same process and context lineage.
    """
    import time
    if not isinstance(payload, dict) or payload.get("source") != "startup":
        return False
    from .cycle import Requests
    return Requests(root).settle_fresh_session(agent, time.time() if now is None else now)


def main(argv=None) -> int:
    """The SessionStart hook. `<interpreter> -m shantytown.session_anchor [--root R]`."""
    args = list(sys.argv[1:] if argv is None else argv)
    root = ""
    if "--root" in args:
        try:
            root = args[args.index("--root") + 1]
        except IndexError:
            root = ""
    root = root or os.environ.get("SHANTY_ROOT", "")
    agent = os.environ.get("SHANTY_AGENT", "")
    if not root or not agent:
        # A session started outside st: not an error, and not reported — a hook
        # that complains on every non-fleet session start gets removed.
        return 0
    payload = None
    try:
        payload = {} if sys.stdin.isatty() else json.load(sys.stdin)
        from .context_hint import session_start
        from .files import FilesRegistry
        session_start(root, FilesRegistry(os.path.join(root, "crew")).get(agent), payload)
    except Exception:  # noqa: BLE001 — malformed hook input must not hide the anchor
        pass
    try:
        settle_cycle_request(root, agent, payload)
    except Exception:  # noqa: BLE001 — never hide the anchor
        pass
    text = render(root, agent, payload.get("source") if isinstance(payload, dict) else None)
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": text,
        },
    }, ensure_ascii=False))
    return 0


def render(root: str, agent: str, source: str | None = None) -> str:
    """The same context for hook output and verified launch-time delivery.

    `source` is what the hook was told. Only at "startup" does st type the job
    prompt, with the job's rule set, after this anchor. After a compact or clear
    that prompt is shortened or gone, so every other source, a missing one too,
    gets the recorded set itself.
    """
    from . import job_rules
    rule_set = job_rules.anchor_block(root, agent)
    from .prime import primer, select
    try:
        orientation = select(primer(), "Stack orientation").rstrip()
    except Exception:  # damaged resources must not prevent a session starting
        orientation = "Stack primer UNKNOWN: run `st prime` and `st ops doctor`.\n" + DIRECTIVES
    suffix = "\n\n[st stack primer — stack-prime/1]\n" + orientation
    try:
        rc, text = _run_anchor(root, agent)
    except Exception:  # noqa: BLE001 -- a failed lookup must not hide the launch
        rc, text = 2, ""
    if rc != 0 or not text.strip():
        # The set comes from the job record, which an unreadable board does not touch.
        kept = "\n\n" + rule_set if rule_set and source != "startup" else ""
        return (f"{BANNER} {agent}: could not read your plate at session start "
                f"(anchor exit {rc}). Run `st anchor` before you pick up work." + kept + suffix)
    # `st anchor` shows the set in place of the role duties. What it did show decides
    # below, not a second look at the record: a job must never end up with neither.
    shown = bool(rule_set) and rule_set in text
    if shown:
        text = text.replace(rule_set + "\n\n", "", 1)
    m = _ROLE_RE.search(text)
    role = m.group(1) if m else ""
    empty = "ON YOUR PLATE\n    nothing." in text or "Current work: nothing." in text
    stale = "\n      STALE PLATE:" in text
    lines = startup_lines(role, empty, stale, pool=job_first.pool(root),
                          ephemeral=is_ephemeral_name(agent),
                          apply=job_first.apply_ready(root))
    from .deployment import deployment_default
    if shown:
        rules = job_rules.ANCHOR_LINE if source == "startup" else "\n" + rule_set
    else:
        rules = rules_line(deployment_default(root, "SHANTY_RULES_QUERY"), role)
    if rules:
        lines.append(rules)
    return "\n".join((BANNER, text.rstrip(), "", "\n".join(lines))) + suffix


if __name__ == "__main__":
    raise SystemExit(main())
