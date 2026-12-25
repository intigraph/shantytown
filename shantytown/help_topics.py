"""`st ops help <topic>` — where the rationale went when the pane texts were cut.

aegis-x6yoq. The recurring pane messages were essays because the WHY had nowhere
else to live: every reason anyone might need was pushed into every pane, every few
minutes, forever. That is the wrong trade. A rationale is read ONCE, by an agent
who wants it, at a moment of its choosing; an instruction is read every time.

So the instructions got short and the rationale came here. This is the other half
of that change and it is not optional: a one-line message pointing at `st ops help
handoff` is strictly worse than the essay if that command does not exist.
"""

from . import handoff_text

_HANDOFF = f"""\
HANDOFF / CYCLE — what to do when st fleet tend says your context is high

  THE COMMAND
    Write your notes to a file, then ONE command:

      st agent cycle --self --checkpoint-file <notes> --checkpoint-bead <id> --quipu-node <existing-node>

    It posts the file as a comment on your checkpoint item (or your active anchor),
    uses its first line as the reason, and records the request. Do not separately
    post the same file. Stop or await your own background tasks before requesting.
    After acceptance, END YOUR TURN; do not poll or reissue the accepted request.
    The detached waiter (or tend) performs it only once your pane is idle with no
    running background tasks. Remaining busy prevents the cycle from starting.

  CHECKPOINT TEMPLATE
{handoff_text.CHECKPOINT_TEMPLATE}

    Carrying graph context across the cycle:

      st agent cycle --self --checkpoint-file <notes> --quipu-node <name> --quipu-node <name>

    The nodes are named in your resume dispatch, so the fresh session starts by
    querying the graph instead of re-deriving what you just shed.

  DO NOT RUN /clear
    `/clear` drops the session out of bypass into MANUAL. You come back needing a
    human keystroke for every bash call — i.e. undispatchable — so the remedy needs
    its own remedy. Measured on a live agent: clearing a saturated
    agent fixed the context and created a second blocker, and a driver was handing
    that instruction out on a timer, fleet-wide, twelve times in one session.

    `st agent cycle` stops and relaunches instead, which RESTORES what /clear destroys:
    bypass, the MCP kit, skills, journaling, hooks, and your plate re-dispatch.

  IF IT IS REFUSED
    {handoff_text.refusal_note()}
    A refusal is not a failure and not a reason to reach for /clear. Your tree has
    uncommitted or unpushed work; commit or push it and the pending request is
    honoured on a later pass.

  BEFORE COMPACTION, NOT AFTER (the operator, 2026-09-03)
    "you should be handing off before compaction same with all st agents".
    Compaction keeps a SUMMARY and drops the reasoning, so a handoff written
    after it is a handoff written from the summary. Three surfaces now fire in
    this order, and only the last is automatic:

      ~320k  st fleet tend nudges you to WRITE your handoff. You keep working. This is
             the one that matters on codex, which has no compaction hook at all.
      ~400k  the cycle prompt (idle) — checkpoint, then `st agent cycle --self`.
      ~600k  the haul handoff (mid-haul). Do not start the next item.
      at the harness boundary, on CLAUDE ONLY: a PreCompact hook writes a
             checkpoint onto your held item from the transcript tail, and tells
             the summariser to keep landed-vs-local, next step and rollback.

    THE HOOK IS A BACKSTOP, NOT YOUR HANDOFF. It scrapes what you last said; it
    cannot know which of your changes are pushed or what you had decided to do
    next. If you already wrote one, it stays out of the way. Write yours.

    ON CODEX there is no such event, which is why `st agent cycle` REFUSES a relaunch
    when your held item carries no comment from you since this session launched.
    That refusal is not a bug and not a reason to reach for /clear — write the
    comment and it clears. (`--allow-loss` overrides and spends the reasoning.)

  WHY THIS PAGE EXISTS
    Until 2026-08-29 the fleet shipped six different answers to "your context is
    high", and half prescribed /clear. Which one you got depended on which surface
    flagged you: the cycle driver (400k, idle agents) taught the right thing, while
    the haul handoff (600k, mid-haul) taught /clear — and the haul path is the only
    one a BUSY agent can ever see. Agents following the fleet's own instructions
    did the wrong thing. All of them now come from one module, handoff_text.
"""

_HAUL = """\
HAUL — the self-feeding queue

  A haul is the set of READY items already assigned to you. It advances itself:
  close one and the next is served at your stop. Nobody dispatches per item.

  WITH AN EPHEMERAL POOL
    Turn each item into a job, independent items at the same time. A lead or the
    administrator starts it: st agent spawn --ephemeral --job task --item <id>
    --repo OWNER/NAME. Others ask their lead. Do by hand only what improves your
    lane or what no job can do.

  RELEASING AN ITEM — a bare status change does NOT stop the re-serve
    done            {close}
    CI/review wait  stay in_progress; record the exact wake on the item
    external gate   record a real dependency edge or blocked:external + named event
    capacity hold   retain the hold; ask the lead for ready work, no date defer
    not yours       {unassign}

  CI/review/merge waits are active work: a backstop does not authorize hiding
  them as deferred. Record real technical prerequisites as dependency edges.
  Other admitted deferrals record the KIND of block. Clearing the
  assignee only RE-POOLS it — a still-ready item is grabbed by the next idle agent,
  which is how one agent's "not mine" becomes another's surprise.

  BEING SERVED THE SAME ITEM AGAIN
    That is the re-serve rule, not a verdict on your work. An assigned, open, ready
    item comes back until you release it. If you already judged it done, blocked or
    not yours, act on that judgement rather than re-reading the item.

  CONTEXT HIGH MID-HAUL
    See `st ops help handoff`. Your haul resumes itself after a cycle.
"""

_INBOX = """\
INBOX — a pointer channel, not a document store

  Durable sends map to a tracker item titled 'inbox:' and are capped (~493 bytes of
  your text, after the '[from <you>] ' signature st adds). The cap is on BYTES, so
  non-ASCII (em dashes, arrows, checkmarks) costs more than it looks.

  OVER THE CAP — use the configured tracker, then send the pointer.
  Deployment configuration selects the tracker; preserve refusals and
  indeterminate writes rather than switching stores:

    st work item comment <id> --file <notes>
    st inbox <who> -d 'see <id>: <one-line gist>'

  WHY IT IS CAPPED
    A message that must survive a session death belongs in an item, which is
    readable, greppable and permanent. The inbox exists to say WHERE to look. A
    long inbox message is an item nobody can find later.

  Relays preserve the source and claim strength. An estimate stays INFERRED;
  measured values cite the command, time and version in the referenced item.
  Do not turn "different methods" into "independent evidence" without verifying
  their instruments. A pointer elsewhere in a message does not source every claim.

  BODIES THAT CONTAIN COMMANDS
    Write them to a file and use --file/--stdin. Prose in double quotes is expanded
    by the shell before st ever sees it: backticks and $(...) RUN, or are silently
    deleted while the tool reports success.
"""

TOPICS = {
    "handoff": _HANDOFF,
    "cycle": _HANDOFF,     # the two names people reach for, one page
    "haul": _HAUL,
    "inbox": _INBOX,
}


def render(topic: str, *, examples=None) -> str | None:
    """The page, or None if there is no such topic."""
    topic = (topic or "").strip().lower()
    if topic == "haul":
        from .tracker_examples import TrackerExamples
        examples = examples or TrackerExamples()
        if not examples.argv:
            return "HAUL — the self-feeding queue\n\n  " + examples.diagnostic
        return _HAUL.format(close=examples.close("<id>"),
                            unassign=examples.unassign("<id>"))
    return TOPICS.get(topic)


def index() -> str:
    names = sorted(set(TOPICS))
    return ("st ops help <topic>\n  topics: " + ", ".join(names) +
            "\n\n  handoff/cycle — what to do when your context is high\n"
            "  haul          — the self-feeding queue, and how to release an item\n"
            "  inbox         — the pointer channel and its cap\n")
