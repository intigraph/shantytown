"""The ONE vocabulary for context-high handoff, and the only place it is worded.

Why this module exists (aegis-x6yoq, the operator 2026-08-29 direct):

    "the crew is still having trouble understanding how to switchover and handoff
     when st fleet tend mentions the context is high, lets make that more obvious, maybe
     provide an st command that does the needful."

The command already existed. The problem was that the fleet shipped SIX different
answers to "your context is high", and half of them prescribed `/clear` — the
primitive aegis-3laza measured as actively harmful (it drops the session out of
bypass, so the agent returns undispatchable and the remedy needs its own remedy).
Which instruction an agent got depended on which surface flagged it: the
CycleDriver taught `st agent cycle --self` correctly, while the haul path — the only one
a BUSY agent can ever see — taught `/clear`. An agent obeying the fleet's own
instructions therefore did the wrong thing, and doing it right required ignoring
what it had just been told.

So the fix is not better wording in six places. It is ONE wording in one place:

  * every context-high remedy names `st agent cycle --self`, and no message anywhere
    instructs `/clear`;
  * the texts are POINTERS, not essays. These fire on a timer, into every pane,
    for the life of the fleet. The operator's second ask was to cut them: "can we shorten
    this ticket in file warning text its hilariously long and fires all the time."
    A message re-pushed every few minutes is read once and skipped forever after,
    which means a long one does not merely waste space — it trains agents to skip
    the line where the safety-critical sentence lives.

WHERE THE RATIONALE WENT. It is not deleted, it is relocated to `st ops help handoff`
and docs/handoff.md, written once and READ ON DEMAND. The rule for anything in
this module: if a sentence explains WHY, it belongs in the help topic; if it names
WHAT TO DO NEXT, it belongs here. The one exception is the `/clear` prohibition,
which stays inline everywhere because it is the mistake being prevented and an
agent that skips the pointer must still not reach for it.
"""

# The verb. Named once so a rename is a one-line change and cannot half-land.
CYCLE_CMD = "st agent cycle --self"

# The safety-critical clause. Kept SHORT enough to survive a skim, and repeated
# inline rather than pointed at, because it is the error being prevented.
# Keeps the WHY, in five words. The existing cycle tests assert "Do NOT run
# /clear", "bypass" AND "MANUAL", and they are right to: an instruction an agent
# cannot check is one it overrides under pressure, and "drops bypass" alone does
# not say what that costs. Shortening must not cost the reason — that is the
# difference between a pointer and a truncation.
NO_CLEAR = "Do NOT run /clear — it drops bypass into MANUAL."

HELP_POINTER = "Template/details: `st ops help handoff`."

CHECKPOINT_TEMPLATE = """    <item>: <current state and exact next action>
    Landed: <commit/PR; distinguish installed/running>
    Local: <worktree, branch, dirty/unpublished work and evidence>
    Decisions: <constraints and holds; or none>
    Next: <one exact action and its success check>
    Rollback: <recovery; owned background tasks; pending outcomes>"""


def background_tasks() -> str:
    """Name the agent-owned work that otherwise prevents an idle cycle."""
    return ("Before ending your turn for a cycle, stop or await only your own running "
            "background tasks. Claude: TaskStop each running task you own. "
            "Codex: /ps to inspect, then stop or await your running processes. "
            "The cycle waits for an idle turn with no running background tasks.")


def cycle_now(depth_k: float | int | None = None,
              threshold_k: float | int | None = None) -> str:
    """The context-high remedy. Two lines, naming the action and the command.

    Replaces a ~110-word essay that fired once per saturation episode per agent.
    """
    where = (f"{int(depth_k)}k, past the {int(threshold_k)}k cycle line"
             if depth_k and threshold_k else "past the cycle line")
    return (f"⚠ CONTEXT HIGH ({where}). CHECKPOINT, then cycle:\n"
            f"  {CYCLE_CMD} "
            f"--checkpoint-file <notes> --checkpoint-bead <id> --quipu-node <existing-node>\n"
            f"{NO_CLEAR} Cycle keeps bypass/MCP/skills/hooks and re-dispatches "
            f"your plate. {background_tasks()} {HELP_POINTER}")


def haul_handoff(context_k: float | int, line_k: float | int) -> str:
    """Past the handoff line, mid-haul. The haul resumes itself after the cycle.

    This is the message a BUSY agent sees, and until now it was the one that said
    `/clear`. It is therefore the single most important string in this module.
    """
    return (f"⚠ HANDOFF: {int(context_k)}k, past the {int(line_k)}k line. Do not "
            f"start the next item. CHECKPOINT, then cycle:\n"
            f"  {CYCLE_CMD} "
            f"--checkpoint-file <notes> --checkpoint-bead <id> --quipu-node <existing-node>\n"
            f"{NO_CLEAR} Your haul resumes itself afterwards. {background_tasks()} {HELP_POINTER}")


def deep_context_hint() -> str:
    """One clause for the haul feed message — the nudge, not the procedure."""
    return (f"Context deep? Checkpoint, stop or await your own background tasks, then `{CYCLE_CMD}` — not /clear; "
            f"the haul survives it.")


def coordinator_tag() -> str:
    """What a coordinator digest says a saturated agent is expected to do.

    Coordinator-facing, but it must name the SAME verb: a coordinator reading
    `/clear` here will tell an agent to /clear, which is how the wrong primitive
    survived a fix to the agent-facing half.
    """
    return f"checkpoints to its item, then `{CYCLE_CMD}`"


def refusal_note() -> str:
    """What happens when the cycle is REFUSED, which agents currently panic about.

    A dirty or unpushed tree leaves the request PENDING — tend retries it every
    pass. Nothing is lost and nothing needs re-running; the fix is to commit or
    push. Without this line the agent sees a refusal, assumes the cycle is broken,
    and reaches for `/clear` — the exact outcome this module exists to prevent.
    """
    return ("If the cycle is REFUSED (dirty/unpushed tree): the request stays "
            "PENDING and tend retries it. Commit or push. Do not /clear.")


def coordinator_self_handoff(depth_k: float | int, threshold_k: float | int) -> str:
    """The ROOT's own context-high line (aegis-902vnu item 3).

    Every surface above tells a WORKER what to do. Nothing told the coordinator,
    and the coordinator is the one agent whose stop hook is a block payload it
    reads every turn — so it enforced the handoff rule on the fleet while having
    no channel that applied it to itself. The operator's directive is explicit that it
    covers "all st agents"; a root exempted by omission is the loudest possible
    counter-example to the rule it is delivering.

    ADMINISTRATORS NEED `--checkpoint-bead`, which workers do not (cycle
    .requires_checkpoint_bead). Naming it here is the difference between a
    pointer and a pointer that works: a root that follows the worker recipe is
    refused, at the moment it is least able to debug a refusal.
    """
    return (f"⚠ YOUR OWN CONTEXT: {int(depth_k)}k, past the {int(threshold_k)}k "
            f"line. You enforce this on the crew — same rule. CHECKPOINT, then "
            f"cycle:\n"
            f"  {CYCLE_CMD} "
            f"--checkpoint-bead <id> --checkpoint-file <notes> --quipu-node <existing-node>\n"
            f"{NO_CLEAR} {HELP_POINTER}")


def write_your_handoff_now(depth_k: float | int, cycle_k: float | int) -> str:
    """ONE STEP BEFORE the cycle prompt (aegis-902vnu item 3, codex arm).

    Not a cycle instruction — deliberately. The agent is not being asked to stop;
    it is being asked to write down, while it still has room to think, the thing
    a cycle or a compaction would otherwise destroy. Telling it to cycle here
    would be the fleet's older mistake in a new place: the remedy arriving at the
    same moment as the problem.

    Codex has no PreCompact hook, so on that harness this sweep is the ONLY
    warning that precedes the boundary. On Claude the hook writes a checkpoint
    regardless — but a machine's tail-scrape is evidence, not a handoff, and this
    line is the ask for the real one.
    """
    return (f"⚠ HANDOFF SOON ({int(depth_k)}k; the cycle line is {int(cycle_k)}k). "
            f"Keep working — but write your handoff NOW, while you still have the "
            f"reasoning:\n"
            f"  st work item comment <id> --file <notes>   "
            f"(state · landed-vs-local · exact next step · rollback)\n"
            f"Do it before the cycle prompt, not after. {HELP_POINTER}")
