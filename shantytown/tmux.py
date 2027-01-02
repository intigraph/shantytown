"""tmux — the pane adapter. Bare tmux only.

Do not couple the harness to a multiplexer before the harness exists
(docs/adapters.md). shanty/herdr are adapters LATER.

SOCKETS: tmux has more than one server. `tmux -L <name>` is a separate server
with its own sessions, and a bare `tmux` cannot see them — it does not error, it
reports an empty list. So on a host whose agents live on a named socket, bare
tmux reports EVERY LIVE AGENT AS DOWN, confidently and with exit 0.

That is not hypothetical: standing shantytown up on its own host, `st crew`
printed `down` for all 8 crew while every one of them was running on a named
socket. A false negative about liveness is the worst answer this adapter can
give — `crew` says everyone is dead, and `go` would refuse to dispatch to a pane
that is right there.

So the socket is configurable, and it is the ONLY tmux coupling here:
    SHANTY_TMUX_SOCKET=my-socket        # or Tmux(socket="my-socket")
Unset = bare tmux = the default server. Nothing else about the multiplexer leaks
into the harness.
"""
from __future__ import annotations
import os
import hashlib
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

from . import job_names
from .protocols import SubmissionObserved


# The ONLY keys Tmux.control will send (aegis-c6hli). Cursor moves, deletions
# and Escape — nothing here can commit a buffer or accept a suggestion.
#
# Enter/C-m and Tab/C-i are ABSENT BY CONSTRUCTION and must stay absent. Enter
# is the submit; Tab ACCEPTS the ghost-text suggestion, which would put text the
# agent never wrote into its turn — the aegis-apz9 injection, self-inflicted by
# the tool built to prevent it. Adding either to this set is not a tweak, it is
# the reintroduction of that hole; test_input_box.py asserts they are missing.
CONTROL_KEYS = frozenset({
    "C-u",     # kill to line start — the clear
    "C-k",     # kill to line end
    "C-a",     # cursor to start; also a pure no-op nudge to force a repaint
    "C-e",     # cursor to end
    "BSpace",  # single delete
    "Escape",  # dismiss the suggestion
})

# The ONLY keys Panes.option will send (aegis-w30p2): the digits that address an
# option on a blocking picker. A SEPARATE allowlist from CONTROL_KEYS on purpose
# — see Tmux.option. Enter and Tab are absent here for the same reason and with
# the same force, and they are not needed: a bare digit selects AND confirms.
OPTION_KEYS = frozenset("123456789")

# How much literal text goes into ONE `send-keys -l`, and the gap between
# chunks. A single large write is read by a TUI as a PASTE — measured on codex
# 0.146.1: 1000 chars in one write types normally, 1004 becomes a
# `[Pasted Content N chars]` placeholder that the trailing Enter does NOT commit,
# and 2000 chars sent as two writes of 1000 types normally. So the trigger is the
# SIZE OF ONE WRITE and the total message length is irrelevant.
#
# 512 is deliberately half the measured boundary. That boundary belongs to
# somebody else's terminal handling and can move; the price of being conservative
# is a few more subprocess calls on a long message, and the price of being wrong
# is a message that is never delivered while the sender is told it was.
_SEND_CHUNK = 512
_SEND_CHUNK_GAP_S = 0.05
# Codex folds a paste above this length into a label (measured below at send()).
# A label hides the text, so the line would be typed and could never be submitted.
JOB_LINE_MAX = 1000
_CODEX_SETTLE_S = 0.5
# ~25 s for a job's transcript to show the line: a busy Claude job takes a queued
# message only at its next tool call.
_JOB_PROOF_LOOKS = 50
_JOB_PROOF_LOOK_S = 0.5


def _chunk_argvs(chunk: str) -> list[list[str]]:
    """The send-keys argument lists that type `chunk` byte-identically.

    tmux parses an argument ENDING in `;` as a command separator and drops the
    `;`, `-l` and `--` notwithstanding (and `\\;` at the end becomes `;`, so
    escaping eats a real backslash). Measured on tmux 3.6, `send-keys -l --`:

        "A;"   -> "A"        "x;y"  -> "x;y"    (only a TRAILING ; is eaten)
        ";"    -> ""         "B\\;"  -> "B;"

    Chunking splits at a fixed width, so whether a body survives depended on
    where the boundary landed: bobbin#259's merge prompt lost the `;` of
    "request-changes;" at a 512 boundary and both launches failed the composer
    check; inbox and nudge paths have no such check and delivered altered text
    silently (aegis-hni). The trailing `;` run goes as hex keys (`-H 3b`), which
    tmux never parses as a separator, and the rest stays one literal write.
    """
    body = chunk.rstrip(";")
    tail = len(chunk) - len(body)
    if not tail:
        return [["-l", "--", chunk]]
    argvs = [["-l", "--", body]] if body else []
    argvs.append(["-H", *(["3b"] * tail)])
    return argvs


# A busy Codex composer is repainted between streamed output, so the first
# frame after typing can predate the typed body (aegis-4kdx). Poll for it,
# bounded, rather than judge the whole delivery on one 0.5s sample: a single
# early frame left the body typed in the composer with no key sent, and the
# stranded text then blocked every later send to that pane.
_CODEX_TYPED_POLL_S = 0.25
_CODEX_TYPED_POLLS = 20
_CODEX_LAUNCH_STABLE_POLLS = 6
_CODEX_POLL_S = 0.15
_CODEX_POLLS = 8
_CODEX_ATTEMPTS = 2
_CODEX_DEADLINE_S = 25
#: Extra polls (~12 s at _CODEX_POLL_S) once the composer no longer holds our
#: body: Codex took it, so only observation, never a key, can settle delivery.
_CODEX_OBSERVE_POLLS = 80


_STARTUP_MARKER = re.compile(r'ST-STARTUP-(?:INBOX|ANCHOR)-COMPLETE:\S+')


def _codex_launch_body(pane: str, text: str) -> bool:
    """Whether this send is a launch body that needs framing and a settled paste.

    Ephemeral panes were the only launches framed, so a relaunched crew Codex
    on 0.177.x took its multi-kilobyte startup body as an unframed burst: the
    Enter that followed joined Codex's paste heuristic and the prompt sat
    typed and unsubmitted in the composer. Crew startup bodies are recognised
    by the attributed sender and the completion marker launch delivery ends
    them with; an ordinary message never carries both.
    """
    # Every job-name shape: a narrower pattern gave eph-task-dilo-3 an unframed
    # launch body.
    if re.fullmatch('st-' + job_names.ANY, pane):
        return True
    last = text.rstrip('\n').rsplit('\n', 1)[-1]
    return (text.startswith('[from st startup] ')
            and bool(_STARTUP_MARKER.fullmatch(last)))


def _codex_framed_body(pane: str, text: str) -> bool:
    """Whether a Codex send must be one framed paste submitted only once settled.

    Launch bodies always are. So is ANY body longer than one chunk: unframed
    chunks arrive inside Codex's paste-burst heuristic, which folds them into
    `[Pasted Content N chars]` placeholders that keep repainting after the
    composer first looks nonempty. An Enter sent on that first frame was lost,
    and a 3.2k-character tend notice sat unsubmitted in a planner's composer
    while every later send was refused as occupied. A single framed paste
    followed by the settled-composer wait is the path launch bodies already use.
    """
    return _codex_launch_body(pane, text) or len(text) > _SEND_CHUNK


def _codex_submission_busy(screen: str) -> bool:
    from . import triage
    return triage.mid_flight(screen) or triage.codex_queue_footer(screen)


def _codex_owned_input(screen: str, text: str) -> bool:
    """Retry Enter only while the rendered composer still contains our body.

    Wrapped rows change whitespace, so compare visible words. A clipped
    composer, a paste placeholder, or someone else's text cannot authorize a
    retry. Never accept the dim suggestion as typed input.
    """
    from . import triage
    if not text or triage.input_state(screen, for_submission=True) != triage.INPUT_QUEUED:
        return False
    rows = _codex_body_rows(screen)
    return rows is not None and ' '.join('\n'.join(rows).split()) == ' '.join(text.split())


def _codex_body_rows(screen: str) -> list[str] | None:
    """The composer's plain rows after its prompt glyph; None without a frame."""
    from . import triage
    framed = triage.codex_composer(screen)
    if framed is not None:
        return triage.strip_attrs(framed).lstrip()[1:].split('\n')
    lines = triage.strip_attrs(screen).rstrip().splitlines()
    prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith("›")]
    if not prompts:
        return None
    start = prompts[-1]
    rows = [lines[start].lstrip()[1:]]
    tail = lines[start + 1:]
    footers = [i for i, line in enumerate(tail) if
               re.match(r"\s*(?:GPT|gpt|codex)[\w.-]*(?:\s+\S+){0,3}\s+[·.]\s+(?:~|/)", line)
               or ("tab to queue message" in line and "context left" in line)]
    if not footers:
        return None
    # Use the final footer. Footer-looking words inside an input body must
    # not hide an appended foreign suffix and authorize its submission.
    rows.extend(tail[:footers[-1]])
    return rows


def _codex_queue(screen: str) -> str:
    """Visible queue chrome only; a preview never authorizes a keystroke.

    Nov8 Codex renamed the queue and can keep it visible after a turn ends.
    Bound it to the current composer so quoted queue labels in scrollback do
    not count. Clipped previews still prove a queue exists, not body identity.
    """
    from .triage import strip_attrs
    lines = strip_attrs(screen).rstrip().splitlines()
    prompts = [i for i, row in enumerate(lines) if row.lstrip().startswith('›')]
    if not prompts:
        return ''
    end = prompts[-1]
    headings = ('Messages to be submitted after next tool call',
                'Queued follow-up inputs', '• Queued follow-up inputs')
    for start in range(end - 1, max(-1, end - 81), -1):
        if lines[start].lstrip().startswith('›'):
            break
        if lines[start].strip() not in headings:
            continue
        queue = '\n'.join(lines[start + 1:end])
        if '↳' in queue:
            return queue
    return ''


def _codex_queued(screen: str, text: str) -> bool:
    """Queue preview matching is pending evidence, never submission proof."""
    if not text.strip():
        return False
    prefix = ' '.join(text.split())[:64]
    return any(' '.join(preview.split()).startswith(prefix)
               for preview in _codex_queue(screen).split('↳')[1:])


def _journal_send(pane: str, text: str) -> None:
    """Append one line per pane send to the send journal: who put what into
    whose pane, when. The forensic record the fleet did not have when three
    fabricated recovery instructions arrived from "an unattached process" —
    the routine send channel was the one path that left nothing behind.

    SENDER is best-effort attribution, honestly labelled: SHANTY_AGENT when the
    sender is a crew session, else '-'; the pid is always recorded so even an
    unnamed sender is correlatable against the process table. Text is capped —
    this is a journal, not a transcript — and newlines are flattened so one
    send is always one greppable line.

    NEVER raises, never blocks a delivery: an audit failure prints a warning
    and the message still goes. The inverse (refusing delivery on a full disk)
    would turn the audit trail into a fleet-messaging outage.

    THE SKIP MUST BE LOUD, NOT SILENT (aegis-tdesp). When SHANTY_ROOT is unset
    there is no store to journal into — but returning quietly is the exact bug
    that a `*/3` cron feeder hit: it exported only PATH, so every dispatch it
    wrote into a pane delivered but never journaled, and an unjournaled send is
    indistinguishable from a raw tmux injection. That matters because the apz9
    forensic test is "text NOT in sends.log => it traversed no st channel =>
    injector": a silently-unjournaled st send both MANUFACTURES that signature
    and, worse, could MASK a real injection under the same noise. So a rootless
    send is announced with the same identifying fields a journal line carries —
    it cannot land in sends.log without a root, but it is no longer silent, and
    the breadcrumb is greppable off stderr. The durable fix is caller-side: any
    env/cron/systemd-driven st send must export SHANTY_ROOT (default
    `$SHANTY/.shanty`). We deliberately do NOT fall back to `cwd/.shanty` here —
    that guess resolves against whatever directory cron happens to run in and
    would fragment the journal to random locations (the nipg failure mode).
    """
    sender = os.environ.get("SHANTY_AGENT") or "-"
    body = text.replace("\n", "\\n")[:500]
    root = os.environ.get("SHANTY_ROOT")
    if not root:
        # No store elected — cannot journal, but MUST NOT be silent (see above).
        print(f"  ⚠ send UNJOURNALED (SHANTY_ROOT unset — export it for "
              f"cron/env-driven st sends): sender={sender} pid={os.getpid()} "
              f"pane={pane} text={body}", file=sys.stderr)
        return
    try:
        logdir = os.path.join(root, "logs")
        os.makedirs(logdir, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(os.path.join(logdir, "sends.log"), "a", encoding="utf-8") as f:
            f.write(f"{stamp} sender={sender} pid={os.getpid()} "
                    f"pane={pane} text={body}\n")
    except OSError as e:
        print(f"  ⚠ send journal write failed ({e}) — message still delivered",
              file=sys.stderr)


# The journal as a PUBLIC seam (aegis-w30p2). picker.answer records who answered
# what before it acts, and it needs the fleet's one forensic log rather than a
# second one: "text NOT in sends.log => it traversed no st channel => injector"
# is the apz9 test, and an audit trail that answers live somewhere else would
# both weaken that test and hide from the person grepping for it.
journal = _journal_send


# Provenance marker for the ownership guard. st agent new sets it in the
# session environment; st agent stop refuses to reap any session that does not carry
# it. It is a tmux SESSION variable, so it is bound to that session's lifetime:
# if the session dies and something else (a real gt crew launch) recreates a
# session with the same name, the new session does not carry the marker and st
# correctly refuses to kill it. A file-based marker could not make that
# distinction — it would go stale and name-match a session st never launched.
# The whole footgun is that the registry pane names can COLLIDE with sessions
# somebody else already started under the same name, so a name match must never
# be sufficient permission to kill.
_OWNED_ENV = "SHANTY_OWNED"

# The socket the FLEET lives on, declared by the store rather than inferred from
# whatever pane happens to be running st. RULED 2026-07-20 (the shanty cutover):
# agents STAY on the fleet's existing socket and shanty is a VIEWER; they do not
# migrate onto shanty's own socket. Three reasons, in order of weight:
#   1. The crew is MIXED — some agents were launched by the other launcher onto
#      the fleet socket, and st cannot move those. Migrating only the st agents
#      SPLITS the fleet across two sockets, and a split fleet makes `st crew`
#      structurally incapable of reporting everyone. That is the same false
#      negative as the bug we are fixing, made permanent.
#   2. Moving a session between sockets is not a move: it is a kill and a
#      relaunch, and it costs every agent its in-flight context.
#   3. This repo deliberately owns the pane layer least (design.md: "the part
#      most likely to be replaced"). Binding fleet identity to one multiplexer's
#      socket is coupling in the direction we avoid.
# So the socket is DECLARED, in the store, and read from there — never inferred
# from the ambient $TMUX, which is exactly what made every agent report DOWN from
# inside a shanty pane.
def declared_socket(root) -> str | None:
    """The fleet's socket, per the store. None = the default server.

    Precedence: `[tmux] socket` in shantytown.toml, then
    $SHANTY_TMUX_SOCKET, then None. A DECLARATION wins over the env on purpose —
    an ambient env var is what an operator's shell happens to hold, and this must
    not change meaning depending on which pane you ran it from. That ambiguity IS
    the bug.
    """
    from .config import load_or_default
    cfg, _err = load_or_default(root)          # never raises: this runs in hooks
    if cfg.tmux_socket:
        return cfg.tmux_socket
    return os.environ.get("SHANTY_TMUX_SOCKET") or None


def _carries_settings_pointer(line: str) -> bool:
    """Does this reconstructed launch line point at ANY harness's settings?

    Asked of the harnesses rather than pattern-matched here, because "carries
    settings" is a claim about a program's own syntax — a flag for one, an export
    for another. The previous version tested for the literal string `--settings`,
    which is Claude Code's spelling, so every correctly-wired codex agent failed
    it (aegis-506x9). A reader that hardcodes one program's mechanism does not
    check the fleet, it checks the half of the fleet that runs that program.
    """
    from . import harness as harness_mod
    return any(h.settings_in_cmdline(line) is not None
               for h in harness_mod.all_harnesses())


class OwnershipError(RuntimeError):
    """st refused to reap a session it did not launch (no _OWNED_ENV marker)."""


class PaneNotAgent(RuntimeError):
    """st refused to type a message into a pane that is a SHELL, not an agent.

    THE HAZARD (aegis-ikj4t). When a runtime exits, its tmux pane falls back to
    the login shell. st keeps routing to the pane, so every inbound message is
    EXECUTED BY BASH. Observed live: another agent's escalation text and an ack
    recipe ran as shell commands. Nothing destructive ran by luck of the wording,
    not by design.

    This is the aegis-0214 hazard (message bodies execute) through a different
    door. 0214 is an AUTHOR quoting badly; here the sender is correct, the body
    is correct, and the RECIPIENT silently stopped being an agent — so no amount
    of care at the writing end prevents it.

    A REFUSAL, not a warning, and raised rather than returned: a caller that
    ignores a return value delivers into bash and reports success, which is the
    behaviour being fixed. Callers that message agents catch this and say the
    message was not delivered.
    """

    pending_custody: str | None = None


class PaneTaskList(PaneNotAgent):
    """No existing task is selected, so message input would create a task."""


class PaneSubmissionUnverified(PaneNotAgent):
    """Keystrokes may have arrived; submission is not confirmed. Do not resend."""


class PaneCodexSignedOut(PaneSubmissionUnverified):
    """Codex shows its sign-in menu, not a composer; no Enter was sent.

    A subclass of PaneSubmissionUnverified so every caller keeps its rule
    against resending. Retrying is pointless anyway: only a person's
    `codex login` brings the composer back (see codex_auth).
    """


class PaneBusyDeferred(PaneSubmissionUnverified):
    """A working recipient was observed before typing anything."""


class PaneInMode(PaneNotAgent):
    """The pane is in a tmux mode (copy-mode scrollback): nothing was typed.

    THE HAZARD (aegis-6jx). While someone scrolls back in a pane (copy-mode,
    mode-keys vi), every key st sends is a COPY-MODE COMMAND, not text: `/` and
    `?` open search prompts, `:` a command prompt, digits set repeat counts, `v`
    starts a selection, and the trailing Enter copies and exits the mode. The
    person is thrown out of their scrollback with stray prompts and selections,
    the message never reaches the agent, and the send used to report success.
    Measured on tmux 3.6: pane_in_mode 1 -> 0 after one send, body absent.

    A REFUSAL raised BEFORE any keystroke, and never a cancel of the mode: the
    mode belongs to the person in it. It subclasses PaneNotAgent so every caller
    that already reports "not delivered" does so here as well. A durable
    `st inbox -d` keeps its pointer, so that message is deferred, not lost.
    """


def _guard_job_line(pane, screen):
    from . import ephemeral, picker, triage
    from .runtime import ClaudeRuntime
    plain = triage.strip_attrs(screen)
    if not plain.strip():
        raise PaneNotAgent(f"not delivered: cannot inspect {pane}")
    question = picker.parse(plain)
    if (ClaudeRuntime.awaiting_answer(plain) or ephemeral.awaiting_approval(plain)
            or any(marker in plain for marker in ClaudeRuntime.CONSENT_MARKERS)
            or (question and any(option.selected for option in question.options))):
        raise PaneNotAgent(f"not delivered: a question is open in {pane}")


# A border of the input box starts at the left edge. Every row that somebody typed is
# drawn two columns in, so an indented row of lines is text, not a border.
_JOB_BORDER = re.compile(r"[─━]{20,}")
_JOB_FOOTER = re.compile(r"\s*(?:GPT|gpt|codex)[\w.-]*(?:\s+\S+){0,3}\s+[·.]\s+(?:~|/)")
_JOB_FOOTER_HINT = re.compile(r"\? for shortcuts|tab to queue message|\d+ warnings?\s+·\s+f2 to view")
_JOB_WRAP_SLACK = 8


def _cells(text: str) -> int:
    import unicodedata
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1
               for ch in text)


def _job_box(screen, *, codex):
    """(raw prompt row, text rows, width) of the input box a job line goes into, or None.

    The general readers look for the first row that could end the box. A person can
    type such a row: everything below it was then invisible here, and one Enter sent
    it to the agent together with the line. So the end must be the only candidate,
    and anything this reader cannot explain means that the box is not readable.
    """
    from . import ephemeral, triage
    raw = screen.splitlines()
    lines = [triage.strip_attrs(line).rstrip() for line in raw]
    starts = [n for n, line in enumerate(lines) if line.startswith("›" if codex else ephemeral._PROMPT)]
    if not starts:
        return None
    start = starts[-1]
    above, below = lines[start - 1] if start else "", lines[start + 1:]
    borders = [n for n, line in enumerate(below) if _JOB_BORDER.fullmatch(line)]
    width = max(map(_cells, lines))
    if above[:1] in ("─", "━"):             # the upper border can carry a title
        width = _cells(above)
        if len(borders) != 1 or _cells(below[borders[0]]) != width:
            return None
        rows = below[:borders[0]]
    elif codex and not borders:             # older Codex draws a footer and no borders
        ends = [n for n, line in enumerate(below) if _JOB_FOOTER.match(line)]
        if len(ends) != 1 or any(line and not _JOB_FOOTER_HINT.search(line) for line in below[ends[0] + 1:]):
            return None
        rows = below[:ends[0]]
        while rows and not rows[-1]:
            rows.pop()                      # it pads the space above its footer
    else:
        return None
    if any(row and row[:2].strip(" \xa0") for row in rows):
        return None
    # A box that fills much of the screen can be scrolled, with text above its first row.
    if not codex and rows and len(rows) >= len(lines) // 4:
        return None
    first = lines[start][1:]
    return raw[start], [first[1:] if first[:1] in (" ", "\xa0") else first, *(row[2:] for row in rows)], width


def _rows_hold(rows, text: str, width: int) -> bool:
    """Are these drawn rows exactly `text`, apart from where the box wrapped it?

    A wrap hides the spaces at the break and can split a word, so only there is
    the text's own spacing taken on trust. Everything else must be identical, and a
    row that ends where the next word still had room ends in a typed line break.
    """
    rest = text.rstrip(" ")
    for n, row in enumerate(rows):
        gap = len(rest) - len(rest.lstrip(" "))
        if n and rest[gap:gap + 1] == "\n":
            rest = rest[gap + 1:]
        elif n:
            body = row.lstrip(" ")
            if not body or len(row) - len(body) > gap:
                return False
            word = re.match(r"\S*", rest[gap:]).group()
            if not gap and rows[n - 1][-1:].isalnum() and word[:1].isalnum():
                word = word[:1]             # cut inside a word: the row must be full
            if width - 2 - _cells(rows[n - 1]) - gap - _cells(word) >= _JOB_WRAP_SLACK:
                return False
            row, rest = body, rest[gap:]
        elif not row and rest[:1] != "\n":
            return False
        if not rest.startswith(row):
            return False
        rest = rest[len(row):]
    return not rest


def _holds_exactly(screen, text: str, *, codex) -> bool:
    """Does the input box hold this text and nothing else?

    A paste label, a clipped box or a suggestion drawn after the text is not
    proof, so it answers no.
    """
    from . import triage
    box = _job_box(screen, codex=codex)
    if not text or box is None:
        return False
    prompt, rows, width = box
    return (triage.input_state(screen if codex else prompt, for_submission=True) == triage.INPUT_QUEUED
            and _rows_hold(rows, text, width))


def _refuse_occupied_input(pane, screen, *, codex):
    """Type a job line only into an input line that this screen proves empty.

    A line that was typed and then refused stays in the box. The next line was
    appended to it, and one Enter submitted both while st reported the second as
    delivered. The draft is left alone: st cannot tell who typed it.
    """
    from . import triage
    box = _job_box(screen, codex=codex)
    nothing = (triage.INPUT_EMPTY, triage.INPUT_PLACEHOLDER)
    states = [triage.input_state(part) for part in ([screen, box[0]] if box else [])]
    readable = bool(states) and all(state in (*nothing, triage.INPUT_QUEUED) for state in states)
    if not (readable and all(state in nothing for state in states) and len(box[1]) == 1):
        raise PaneNotAgent(f"not delivered: the input line is not {'empty' if readable else 'readable'} in {pane}")


class _JobLine:
    """Authorizes every key of one line typed into a job's pane.

    The screen used to be read once, before the slower runtime checks. A
    permission prompt drawn after that read took the text or the Enter as its
    answer. So the process and then the screen are read again before each key.
    """

    def __init__(self, panes, pane, process, custody=None):
        self.panes, self.pane, self.process, self.custody = panes, pane, process, custody
        self.codex = False
        self.runtime = panes.runtime_identity(pane)
        self.session, self.since = panes.session_created(pane), None
        self.typed = self.submitted = False

    def same_process(self) -> bool:
        return bool(self.panes.runs_process(self.pane, self.process) and self.runtime
                    and self.panes.runtime_identity(self.pane) == self.runtime)

    def check(self, *, typing: bool = False) -> str:
        """Raise unless a key may go in now; returns the screen that allowed it."""
        pane = self.pane
        try:
            self.panes._refuse_in_mode(pane, sent=int(self.typed))
            if not self.same_process():
                raise PaneNotAgent(f"not delivered: cannot verify that {pane} still runs the recorded job")
            foreground = self.panes.foreground(pane)
            if foreground is None or foreground in SHELL_COMMANDS:
                raise PaneNotAgent(f"not delivered: no agent runtime in the foreground of {pane}")
            try:
                screen = self.panes.capture(pane, attrs=True, timeout=2, check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                raise PaneNotAgent(f"not delivered: cannot inspect {pane}") from exc
            _refuse_task_list(pane, screen)
            _guard_job_line(pane, screen)
            if typing and not self.typed:
                _refuse_occupied_input(pane, screen, codex=self.codex)
            return screen
        except PaneNotAgent as exc:
            if self.submitted:
                # The first submit key may have landed: not proof of a refusal.
                raise PaneSubmissionUnverified(f"submission not observed, no further key sent ({exc})") from exc
            if self.typed:
                raise PaneNotAgent(f"{exc}; the line was typed but not submitted") from exc
            raise

    def check_submit(self, text: str) -> str:
        """Wait until the box holds exactly `text`; the caller then submits at once.

        The box was proven empty before typing, but a person can type into it
        while the line goes in. That draft joined the line, one Enter submitted
        both, and the answer was "delivered". The box is left as it is: clearing
        it would delete the person's text.
        """
        for poll in range(_CODEX_TYPED_POLLS):
            if poll:
                time.sleep(_CODEX_TYPED_POLL_S)
            screen = self.check()
            if _holds_exactly(screen, text, codex=self.codex):
                self.submitting()
                return screen
        why = ("is not readable" if _job_box(screen, codex=self.codex) is None
               else "does not hold exactly this line")
        raise PaneNotAgent(f"not delivered: the input line {why} in {self.pane}; "
                           "the line was typed but not submitted")

    def submitting(self):
        """A submit key goes in next: from here on the line may have been taken."""
        self.submitted = True
        self.since = self.since or time.time()
        if self.custody is not None and self.custody.record:
            self.custody.record["unconfirmed"] = True
            self.custody.save(self.custody.record)

    def observed(self, text: str) -> SubmissionObserved | None:
        """Did the job's own transcript record exactly this text as one message?

        The screen is no proof. A message is drawn with its blank rows, so a draft
        that joined the line below one looked like the end of it, and st said
        "delivered" for a turn that held more than the line.
        """
        if self.since is None or self.session is None or not self.same_process():
            return None
        try:
            return self.panes._native_submission(self.pane, text, self.session, self.since,
                                                 self.runtime, self.pane.removeprefix("st-"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def proof(self, text: str) -> SubmissionObserved:
        """A replacement session's activity says nothing about this line."""
        if not self.same_process():
            raise PaneSubmissionUnverified(f"{self.pane} changed before the submission was proven")
        return SubmissionObserved(self.pane, hashlib.sha256(text.encode()).hexdigest())


def _refuse_task_list(pane: str, screen: str) -> None:
    from .triage import strip_attrs
    from .safeguard import current
    if current(strip_attrs(screen)):
        raise PaneNotAgent(
            f"pane {pane} is safeguard-blocked: administrator review required. NOT DELIVERED.")
    from .harness import task_list_evidence
    if task_list_evidence(screen):
        raise PaneTaskList(
            f"pane {pane} is on the task list; running task count unknown. "
            "NOT DELIVERED: typing here starts a new parallel task. "
            "Open the intended task, or use st inbox -d.")


# Foreground commands that mean "this pane is a shell, not a runtime".
#
# A POSITIVE LIST, never "anything that is not a known runtime": st does not own
# every program a pane may legitimately run, and refusing everything unrecognised
# would break messaging for a harness nobody has told this file about. Unknown
# stays DELIVERABLE — the check can only ever refuse what it positively
# identifies as a shell.
#
# MEASURED, and this is the false positive that would have made the guard
# unshippable: an agent RUNNING A SHELL COMMAND does not look like this. While
# executing a bash tool call, `shanty-franklin` reported `claude` — the runtime
# stays the pane's foreground process because the tool's subprocess never takes
# the terminal. Live crew panes read `claude` and `node`; a pane whose runtime
# had exited read `bash`.
SHELL_COMMANDS = frozenset({"bash", "sh", "zsh", "fish", "dash", "ksh", "csh",
                            "tcsh", "-bash", "-sh", "-zsh"})


def shell_foreground(panes, pane: str) -> str | None:
    """Return a positively observed login shell; unreadable is not DOWN.

    Reuse the send guard's measured foreground evidence (aegis-kc1f0i).
    Runtime tool subprocesses do not own the terminal, and old UI text can
    remain on screen after the runtime exits. Existence and scrollback alone
    therefore cannot distinguish a living agent from its surviving shell.
    Adapters without this optional reader retain their existing semantics.
    """
    reader = getattr(panes, "foreground", None)
    if not callable(reader):
        return None
    try:
        command = reader(pane)
    except Exception:
        return None
    return command if isinstance(command, str) and command in SHELL_COMMANDS else None


class Tmux:
    def __init__(self, socket: str | None = None, *, root=None) -> None:
        # Explicit arg wins; else the env; else bare tmux (default server).
        self.socket = socket if socket is not None else os.environ.get("SHANTY_TMUX_SOCKET") or None
        self.delivery_root = root or os.environ.get('SHANTY_ROOT')

    def _cmd(self, *args: str) -> list[str]:
        # -L must precede the subcommand.
        return ["tmux", *(("-L", self.socket) if self.socket else ()), *args]

    def exists(self, pane: str) -> bool:
        # Match sessions as well as pane ids: our panes are addressed by session
        # name (`crew-ian`), and #{pane_id} only ever yields %N — so a
        # pane_id-only check reports "down" for every session-addressed agent.
        r = subprocess.run(
            self._cmd("list-panes", "-a", "-F", "#{pane_id} #{session_name}"),
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return False
        return any(pane in line.split() for line in r.stdout.splitlines())

    def live_agent_panes(self) -> dict[str, str]:
        """Resolve unique live targets so session aliases cannot page the same pane."""
        result = subprocess.run(self._cmd('list-panes', '-a', '-F',
            '#{pane_id}\t#{session_name}\t#{pane_dead}\t#{pane_current_command}'),
            capture_output=True, text=True, timeout=3)
        if result.returncode:
            return {}
        targets = {}
        for line in result.stdout.splitlines():
            pane, session, dead, command = line.split('\t')
            live = dead == '0' and command in {'claude', 'codex', 'node'}
            for target in (pane, session):
                targets[target] = pane if live and target not in targets else None
        return {name: pane for name, pane in targets.items() if pane}

    def owner_state(self, pane: str) -> str:
        """Checked process census for release policy; exists() hides read errors."""
        if not pane:
            return 'unknown'
        result = subprocess.run(self._cmd('list-panes', '-a', '-F',
            '#{pane_id}\t#{session_name}\t#{pane_current_command}'),
            capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return 'unknown'
        rows = [line.split('\t') for line in result.stdout.splitlines()]
        if any(len(row) != 3 or not all(row) for row in rows):
            return 'unknown'
        matches = [row for row in rows if pane in row[:2]]
        if not matches:
            return 'down'
        commands = {row[2] for row in matches}
        if commands <= SHELL_COMMANDS:
            return 'down'
        if commands & {'claude', 'codex', 'node'}:
            return 'live'
        return 'unknown'

    def session_name(self, pane: str) -> str | None:
        """Resolve a tmux pane id (for example ``$TMUX_PANE``) to its session.

        Session names are the pane identifiers stored on crew cards.  Keeping
        this lookup on the tmux adapter lets callers compare process location
        with registry ownership without parsing tmux output themselves.
        """
        r = subprocess.run(
            self._cmd("display-message", "-t", pane, "-p", "#{session_name}"),
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return None
        name = r.stdout.strip()
        return name or None

    def cmdline(self, pane: str) -> str | None:
        found = self._runtime_process(pane)
        return found[1] if found else None

    def runtime_identity(self, pane: str) -> str | None:
        """Process generation, independent of the enclosing tmux session."""
        found = self._runtime_process(pane)
        if not found:
            return None
        pid, line = found
        try:
            if sys.platform == 'darwin':
                result = subprocess.run(['ps', '-o', 'lstart=', '-p', pid],
                    capture_output=True, text=True, timeout=2)
                started = result.stdout.strip() if result.returncode == 0 else ''
            else:
                # Parenthesized process names can contain spaces or ')'.
                raw = Path(f'/proc/{pid}/stat').read_text()
                boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                if not re.fullmatch(r'[0-9a-f-]{36}', boot):
                    return None
                started = boot + ':' + raw.rsplit(')', 1)[1].split()[19]
            if not started:
                return None
        except (OSError, IndexError, subprocess.SubprocessError):
            return None
        return hashlib.sha256(f'{pid}:{started}:{line}'.encode()).hexdigest()

    def _runtime_pane_pid(self, pane, *, require_unique=False):
        try:
            r = subprocess.run(
                self._cmd("list-panes", "-a", "-F", "#{pane_pid} #{session_name} #{pane_id}"),
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0:
            return None
        if require_unique:
            # Discovery cannot attribute a flag to a session's first pane.
            # Only the outer fields have fixed syntax. Keep session spaces intact.
            explicit = re.fullmatch(r"%[0-9]+", pane)
            match = None
            for line in r.stdout.splitlines():
                row = re.fullmatch(r"([0-9]+) (.+) (%[0-9]+)", line)
                if not row:
                    return None
                pid, session, pane_id = row.groups()
                if pane == (pane_id if explicit else session):
                    if match is not None:
                        return None
                    match = pid
            return match
        pids = [ln.split()[0] for ln in r.stdout.splitlines()
                if len(ln.split()) > 1 and pane in ln.split()[1:3]]
        if not pids:
            return None
        root = pids[0]
        if not root.isdecimal():
            return None
        return root

    def _runtime_process(self, pane):
        """The launch command line of the AGENT PROCESS running in `pane`.

        Used to ask what a live agent is ACTUALLY wired with, rather than what
        its role's artifact says it should be (runtime.live_stop_directions).
        None if the pane is gone or nothing can be read.

        TWO TREE SHAPES, both live on this host, and a reader that handles only
        one silently mis-answers for the other:
            gt-launched   pane_pid IS the runtime  (`claude --settings ...`)
            st-launched   pane_pid is `-bash`, the runtime is a CHILD
        So look at the pane process AND its descendants.

        Among candidates carrying a SETTINGS POINTER, take the EARLIEST-STARTED.
        A transient `bash -c` from a tool call can mention --settings in an eval
        string; the real runtime has been there since the session began, so
        oldest-wins keeps a passing shell command from impersonating the
        agent's wiring.

        ⚠️ ARGV IS NOT THE LAUNCH LINE, and reading it as though it were is what
        made this check harness-blind (aegis-506x9). Claude Code's pointer is a
        FLAG, so it lands in argv. codex has no such flag — its pointer is an
        EXPORT, `CODEX_HOME=<dir> codex …`, which the shell consumes into the
        child's environment. Measured on the live store, 2026-08-06:

            argv        node …/codex --dangerously-bypass-hook-trust --model …
            environ     CODEX_HOME=…/settings/codex/lead
            that file   carries BOTH the send and the drain Stop hooks

        So `ps` alone showed no pointer and a fully-wired codex lead was reported
        as the hookless zombie — the alarm whose text is "the stops of its 7
        reports land in a store nothing reads". The launch line is therefore
        RECONSTRUCTED here: argv, with the harnesses' settings_env_var
        assignments read back out of /proc and prepended, which is exactly the
        string the launcher typed. Callers keep taking a plain string and the
        interpretation stays in the harnesses, where the syntax lives.

        The env is read from the CANDIDATE PROCESS, not from this one. st runs
        with its own environment and inheriting it here would let the checker's
        own CODEX_HOME answer a question about somebody else's agent.
        """
        root = self._runtime_pane_pid(pane)
        if root is None:
            return None
        # Darwin has neither GNU etimes nor --ppid. Enumerate only this
        # pane's immediate children, then ask ps for those explicit PIDs; never
        # collect the fleet's argv (which can contain private tool arguments).
        darwin = sys.platform == "darwin"
        try:
            if darwin:
                # BSD pgrep excludes its caller's ancestors by default. The
                # agent being inspected is our ancestor during its tool call.
                children = subprocess.run(
                    ["pgrep", "-a", "-P", root], capture_output=True, text=True, timeout=2,
                )
                if children.returncode not in (0, 1):
                    return None
                child_pids = children.stdout.split()
                if len(child_pids) > 256 or any(not p.isdecimal() for p in child_pids):
                    return None
                command = ["ps", "-ww", "-o", "etime=,pid=,args=", "-p",
                           ",".join([root, *child_pids])]
            else:
                # Keep Linux's scoped query and untruncated argv contract.
                command = ["ps", "-ww", "-o", "etimes=,pid=,args=",
                           "-p", root, "--ppid", root]
            ps = subprocess.run(command, capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if ps.returncode != 0:
            return None
        best, best_age, fallback = None, -1, None
        unknown_environment = False
        for ln in ps.stdout.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            parts = ln.split(None, 2)
            if len(parts) < 3:
                continue
            age_s, pid, args = parts
            try:
                if darwin:
                    days, sep, clock = age_s.partition("-")
                    fields = (clock if sep else days).split(":")
                    if len(fields) not in (2, 3) or any(not f.isdecimal() for f in fields):
                        continue
                    age = 0
                    for field in fields:
                        age = age * 60 + int(field)
                    if sep:
                        age += int(days) * 86400
                else:
                    age = int(age_s)
            except ValueError:
                continue
            args = args.strip()
            if args in ("-bash", "-zsh", "bash", "zsh"):
                continue
            line = self._launch_line(pid, args)
            if line is None:
                unknown_environment = True
                continue
            if fallback is None:
                fallback = (pid, line)
            if _carries_settings_pointer(line):
                if age > best_age:
                    best, best_age = (pid, line), age
        # No pointer anywhere is a REAL answer (the hookless zombie), so return
        # the process we found rather than None, which means "could not look".
        # That distinction is the whole contract of the callers.
        return best or (None if unknown_environment else fallback)

    @staticmethod
    def _launch_line(pid: str, args: str) -> str | None:
        """argv with the settings-pointer exports folded back in.

        Only the harnesses' declared vars are recovered — not the whole
        environment. A process environment holds credentials (codex's home sits
        beside its auth.json), and this string is printed in operator-facing
        findings, so pulling everything would leak secrets into `st crew` output
        to fix a display bug.
        """
        from . import harness as harness_mod
        wanted = harness_mod.settings_env_vars()
        if not wanted:
            return args
        if not pid.isdecimal():
            return None
        try:
            if sys.platform == "darwin":
                # BSD ps flattens environment entries without lossless value
                # boundaries: NOTE='hello CODEX_HOME=/other' is indistinguishable
                # from a real CODEX_HOME entry. Neither a pointer nor its absence
                # can be established here. Do not collect private environment
                # text that cannot answer this question. A lossless native reader
                # needs separate implementation/qualification; argv evidence is
                # still independently usable through the existing fallback.
                raise OSError("lossless Darwin environment evidence unavailable")
            else:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    raw = fh.read(1_048_577)
                if len(raw) > 1_048_576:
                    raise OSError("process environment exceeds bound")
        except (OSError, subprocess.TimeoutExpired):
            # An argv-carried pointer is independently visible. Otherwise an
            # unreadable environment cannot prove that a pointer is absent.
            return args if _carries_settings_pointer(args) else None
        env = {}
        for item in raw.split(b"\0"):
            if not item:
                continue
            key, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and key in wanted:
                env[key] = value
        prefix = " ".join(f"{k}={env[k]}" for k in wanted if k in env)
        return f"{prefix} {args}" if prefix else args

    def capture(self, pane: str, history: int = 0, attrs: bool = False,
                *, timeout: float | None = None, check: bool = False,
                join: bool = False) -> str:
        # -S -N extends the capture back N lines into scrollback. Default 0 keeps
        # the VISIBLE-only behaviour triage depends on (see the Panes protocol).
        # -e keeps the SGR sequences. Off by default because every plain-text
        # consumer (verify's substring match, the `st agent log` dump) would otherwise
        # have to strip them; on for triage, which needs dim to tell a
        # placeholder from queued input (aegis-x6xh).
        args = ["capture-pane", "-t", pane, "-p"]
        if attrs:
            args.append("-e")
        if join:
            args.append("-J")       # undo terminal wraps, so a masker sees whole tokens
        if history > 0:
            args += ["-S", f"-{int(history)}"]
        bounded = {"timeout": timeout} if timeout is not None else {}
        r = subprocess.run(self._cmd(*args), capture_output=True, text=True, **bounded)
        # Observation provenance must distinguish a failed read from a real
        # empty frame. Existing delivery/lifecycle callers retain their default.
        if check:
            r.check_returncode()
        return r.stdout if r.returncode == 0 else ""

    def exit_observation(self, pane: str) -> dict | None:
        """Native pane exit facts only; never infer a signal from 128+status."""
        result = subprocess.run(self._cmd('display-message', '-t', pane, '-p',
            '#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}|#{pane_dead_time}'),
            capture_output=True, text=True, timeout=2)
        fields = result.stdout.strip().split('|')
        if result.returncode:
            raise RuntimeError('pane exit observation unavailable')
        if len(fields) != 4 or fields[0] not in ('0', '1'):
            raise ValueError('pane exit observation malformed')
        if fields[0] != '1':
            return None
        def number(raw, maximum):
            return (int(raw) if len(raw) <= 16 and raw.isascii() and raw.isdigit()
                    and int(raw) <= maximum else None)
        code, sig = number(fields[1], 255), number(fields[2], 128)
        return {'exit_code': code, 'signal': sig,
                'exited_at': number(fields[3], 2**53),
                'exit_state': 'OBSERVED' if code is not None or sig is not None else 'UNKNOWN'}

    def job_alive(self, pane: str) -> bool:
        # exists() must see dead panes so kill_session still removes them.
        # A failed census is UNKNOWN, not permission to reap a running job.
        try:
            result = subprocess.run(self._cmd('list-panes', '-a', '-F',
                '#{pane_id}\t#{session_name}\t#{pane_dead}'),
                capture_output=True, text=True, timeout=2)
            if result.returncode:
                return True
            rows = [line.split('\t') for line in result.stdout.splitlines()]
            if any(len(row) != 3 or row[2] not in ('0', '1') for row in rows):
                return True
            return any(pane in row[:2] and row[2] == '0' for row in rows)
        except (OSError, subprocess.SubprocessError):
            return True

    def foreground(self, pane: str) -> str | None:
        """The pane's foreground command, or None if it cannot be read.

        None is CANNOT TELL and never "it is a shell" — the guard below may only
        refuse on a POSITIVE identification, so a tmux we could not ask leaves
        messaging exactly as it was.
        """
        r = subprocess.run(
            self._cmd("list-panes", "-a", "-F",
                      "#{session_name} #{pane_current_command}"),
            capture_output=True, text=True)
        if r.returncode != 0:
            return None
        for ln in r.stdout.splitlines():
            parts = ln.split(None, 1)
            if len(parts) == 2 and parts[0] == pane:
                return parts[1].strip()
        return None

    def _refuse_in_mode(self, pane: str, sent: int = 0) -> None:
        """Raise PaneInMode when the pane is in a tmux mode (aegis-6jx).

        Read before EVERY keystroke rather than once per message: a person can
        enter copy-mode between two chunks of one body. Only an exact `1` refuses.
        An unreadable answer proceeds, because the send itself then fails loudly
        on a missing pane, and a guard that blocked every send whenever tmux was
        slow to answer would take messaging down with it.
        """
        try:
            r = subprocess.run(self._cmd("display-message", "-p", "-t", pane,
                                         "#{pane_in_mode}"),
                               capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return
        if (getattr(r, "stdout", "") or "").strip() != "1":
            return
        _journal_send(pane, f"<deferred:pane-in-mode after {sent} chunk(s)>")
        if sent:
            # Some keys already went in, so this is the existing "may have
            # arrived, do not resend" outcome rather than a clean refusal.
            raise PaneSubmissionUnverified(
                f"pane {pane} entered a tmux mode (copy-mode) during the send: "
                f"{sent} chunk(s) were typed before it, nothing after and no "
                f"Enter. NOT SUBMITTED; check delivery before retrying.")
        raise PaneInMode(
            f"pane {pane} is in a tmux mode (copy-mode scrollback): NOT DELIVERED, "
            f"nothing typed. Its mode was left alone; retry once it exits, or use "
            f"st inbox -d so the message waits.")

    def send(self, pane: str, text: str, *, allow_shell: bool = False, job_line: dict | None = None) -> SubmissionObserved | None:
        """`job_line` is the recorded session process of the job the line is for.
        It selects the guarded path that proves submission or raises."""
        if allow_shell or not self.delivery_root:
            return self._send(pane, text, allow_shell=allow_shell, job_line=job_line)
        from .delivery import Custody
        try:
            with Custody(self.delivery_root, pane, self.socket) as custody:
                try:
                    runtime = self.runtime_identity(pane)
                    # An earlier copy that nobody saw arrive can still be in the job's
                    # queue. The transcript would show it in place of this one.
                    twin = job_line is not None and any(
                        r['text'] == text and r.get('unconfirmed') and r['state'] != 'delivered'
                        and r['session'] == self.session_created(pane) for r in custody.records())
                    observed = self._send(pane, text, custody=custody, job_line=job_line)
                    if twin:
                        raise PaneSubmissionUnverified(
                            'an earlier copy of this line is unconfirmed too: cannot tell which one arrived')
                    if (isinstance(observed, SubmissionObserved)
                            and observed.matches(pane, text)
                            and runtime and self.runtime_identity(pane) == runtime):
                        custody.submitted(observed, runtime)
                except Exception as exc:
                    if job_line is not None:
                        # A job line is live only. Any other state lets the tend
                        # pass edit this composer or submit the line after its
                        # sender was told that it was not delivered. 'superseded'
                        # still lets it clear a box that only resembles the line.
                        if custody.record:
                            custody.finish('dequeued')
                        raise
                    # A failed observation must not discard the original failure
                    # or its durable ownership record.
                    try:
                        custody.failed(self, multiline=True)
                        # Only expose a durable handoff, never infer one from
                        # the exception (a busy refusal can have no custody).
                        if (isinstance(exc, PaneNotAgent) and custody.record
                                and custody.record['state'] in ('queued', 'deferred')):
                            exc.pending_custody = custody.record['id']
                    except Exception:
                        pass
                    raise
                custody.finish('delivered')
                return observed
        except OSError as exc:
            raise PaneSubmissionUnverified(
                f'UNVERIFIED: local delivery custody unavailable ({exc}); check delivery and custody before retrying') from exc

    def type_text(self, pane: str, text: str) -> None:
        """Type `text` into an agent pane WITHOUT submitting it (aegis-g9w).

        Every guard send() has (copy-mode, shell foreground, safeguard, task
        list, chunking, journal) and NO Enter. The caller owns the submit, and
        submits with submit() only after it has SEEN the text in the box: a
        Claude Code composer that absorbs a long write as `[Pasted text #1 +N
        lines]` swallows an Enter sent in the same burst, so a send() there
        types the job and never starts it. Not wrapped in delivery custody:
        nothing was delivered yet, and custody is the Codex rail's record.
        """
        self._send(pane, text, submit=False)

    def submit(self, pane: str) -> None:
        """Press Enter ONCE in an agent pane, as its own keystroke (aegis-g9w).

        Only for a caller that has just verified the box holds text it typed
        itself (ephemeral.deliver); st never presses Enter on text it did not
        put there. Refuses copy-mode and a shell foreground exactly like
        send(): an Enter at a bare shell runs whatever sits on its line.
        Journaled, because every keystroke st puts into a pane is an action.
        """
        self._refuse_in_mode(pane)
        fg = self.foreground(pane)
        if fg is not None and fg in SHELL_COMMANDS:
            raise PaneNotAgent(
                f"pane {pane} is running {fg!r}, not an agent runtime: Enter withheld.")
        _journal_send(pane, "<submit>")
        subprocess.run(self._cmd("send-keys", "-t", pane, "Enter"), check=True)

    def _send(self, pane: str, text: str, *, allow_shell: bool = False,
              custody=None, submit: bool = True, job_line: dict | None = None) -> SubmissionObserved | None:
        # REFUSE A PANE IN COPY-MODE (aegis-6jx) before anything else reads or
        # types. See PaneInMode for what each key does to a person scrolling back.
        self._refuse_in_mode(pane)
        # REFUSE A SHELL (aegis-ikj4t). A dead agent's pane is a login shell, and
        # st keeps routing to it — so every inbound message is executed by bash.
        # The check is here, at the one place st types into a pane, because the
        # hazard belongs to typing and not to any one caller.
        #
        # `allow_shell` is for the LAUNCHER, which types `cd … && claude …` into
        # a fresh bash pane on purpose. That is the whole reason this is a
        # parameter rather than an unconditional guard: a blanket refusal here
        # would make st unable to start an agent at all. Opting in is explicit
        # and greppable, so the exception stays visible instead of becoming the
        # rule.
        codex = False
        claude_before = None
        claude_birth = None
        guard = None
        if not allow_shell:
            from .stop_failure import pane_state
            if pane_state(self.delivery_root, pane) == "safeguard-blocked":
                raise PaneNotAgent(f"pane {pane} is safeguard-blocked: administrator review required. NOT DELIVERED.")
        if not allow_shell:
            fg = self.foreground(pane)
            if fg is not None and fg in SHELL_COMMANDS:
                raise PaneNotAgent(
                    f"pane {pane} is running {fg!r}, not an agent runtime — its "
                    f"agent has exited. NOT DELIVERED: typing here would execute "
                    f"the message as a shell command.")
            before = self.capture(pane, attrs=True)
            _refuse_task_list(pane, before)
            if job_line is not None:
                _guard_job_line(pane, before)
                guard = _JobLine(self, pane, job_line, custody)
            codex = self._confirmed_codex(pane, fg)
            if not codex and self._confirmed_claude(pane, fg):
                claude_before = self._claude_history(pane)
                if claude_before is not None or custody is not None:
                    claude_birth = self.session_created(pane)
            if guard and not codex and (claude_before is None or claude_birth is None):
                raise PaneNotAgent(f"not delivered: cannot verify the job runtime in {pane}")
            if guard:
                guard.codex = codex
            if codex:
                from .triage import input_state, INPUT_EMPTY, INPUT_PLACEHOLDER
                from .codex_auth import signed_out
                if signed_out(before):
                    # Keys typed into the sign-in menu move its selection, and
                    # Enter would start a login that needs a person.
                    _journal_send(pane, "<refused:codex-signed-out>")
                    raise PaneCodexSignedOut(
                        f"Codex is signed out in {pane} (sign-in screen, no composer); "
                        f"nothing typed")
                # Jobs can disappear before idle recovery. Use the verified
                # mid-turn submit below for an explicit live line.
                if (submit and custody is not None and guard is None
                        and _codex_submission_busy(before)
                        and input_state(before) in (INPUT_EMPTY, INPUT_PLACEHOLDER)):
                    # Native follow-up queues can survive turn completion or
                    # reconnect without draining. Retain our untouched body for
                    # tend's idle recovery instead of adding another Tab queue.
                    custody.begin(text, self.session_created(pane),
                                  runtime=self.runtime_identity(pane))
                    custody.finish('queued' if _codex_queued(before, text) else 'deferred')
                    _journal_send(pane, '<deferred:busy-codex:' + text + '>')
                    raise PaneBusyDeferred(
                        f'UNVERIFIED: busy Codex delivery to {pane} deferred; nothing typed')
                if (_holds_exactly(before, text, codex=True) if guard
                        else _codex_owned_input(before, text)):
                    # An explicit resend can find the previous attempt stranded
                    # after a slow Stop hook. Submit only this exact body; never
                    # append it again or commit unrelated operator input.
                    _journal_send(pane, "<retry-pending:" + text + ">")
                    if guard:
                        guard.typed = True
                        if custody is not None:
                            custody.begin(text, guard.session, runtime=guard.runtime)
                        guard.submitting()      # an earlier key may still land
                        self._verify_codex_submission(pane, text, before, guard=guard)
                        return guard.proof(text)
                    self._verify_codex_submission(pane, text, before)
                    return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())
                if input_state(before) not in (INPUT_EMPTY, INPUT_PLACEHOLDER):
                    if guard:
                        guard.check()
                    # Never for a job line: a person can type between the look and the key.
                    if guard is None and custody is not None and custody.clear_previous(self, before):
                        before = self.capture(pane, attrs=True, timeout=2)
                    if input_state(before) not in (INPUT_EMPTY, INPUT_PLACEHOLDER):
                        # Journal the refusal (aegis-9t4). One stranded body makes
                        # every later send refuse here; unjournaled, a 64-minute
                        # outage on tim read as an empty send log, not a deaf pane.
                        _journal_send(pane, "<refused:occupied-composer:" + text + ">")
                        if guard:
                            _refuse_occupied_input(pane, before, codex=True)
                        raise PaneSubmissionUnverified(
                            f"UNVERIFIED: empty composer in {pane} not confirmed; nothing added")
        # -l sends the text literally; the separate Enter is the submit.
        # This is the entire dispatch mechanism. gt nudge's own help says so:
        # "Send directly via tmux send-keys."
        #
        # JOURNALED FIRST. During a live incident, three fabricated "recovered
        # — proceed" instructions were injected into recovery-staged agents'
        # panes by a sender no log could name: the routine send path was
        # ephemeral BY DESIGN, so the forensics dead-ended at "an unattached
        # process". Every keystroke st puts into a pane is an ACTION on the
        # fleet, and actions leave records. Logged before the send so an
        # interrupted delivery still leaves its attempt; never blocks or fails
        # a delivery (a broken audit trail must not take messaging down with
        # it) but says so on stderr rather than going quietly dark. Launch
        # strings are safe to journal by existing invariant: provisioning
        # forbids secrets in them (they live in 0600 files instead).
        # CHUNKED, and that is a correctness fix rather than a politeness
        # (aegis-wcjuz). A single large literal write is seen by a TUI as a
        # PASTE: codex absorbs it into a `[Pasted Content N chars]` placeholder
        # and the trailing Enter does NOT commit it, so the body sits in the
        # input box, unread, while st prints success. Measured on this host:
        #
        #     one write of 1000 chars   -> literal text, submits normally
        #     one write of 1004 chars   -> PASTE placeholder, stranded
        #     2000 chars as 2x1000      -> literal text. TOTAL SIZE IS IRRELEVANT
        #
        # The trigger is the size of a SINGLE WRITE, not the length of the
        # message, which is why chunking fixes it outright rather than merely
        # raising the ceiling. The chunk below is well under the measured
        # boundary because that boundary is somebody else's implementation
        # detail and may move; the cost of being conservative is a few extra
        # send-keys calls, and the cost of being wrong is a silently undelivered
        # message. The small gap between chunks keeps them separate writes.
        #
        # This lives in send() rather than in `st inbox` so EVERY caller gets it
        # — dispatch, escalations, tend prompts. The defect was found on inbox
        # and was never inbox's: it belongs to the one place st types into a pane.
        _journal_send(pane, text)
        if (codex or claude_birth is not None) and custody is not None:
            custody.begin(text, self.session_created(pane),
                          runtime=self.runtime_identity(pane))
        # `or [""]` keeps the empty-body case sending exactly one `-l ""`, which
        # is what this always did — the split of an empty string is no chunks.
        chunks = [text[i:i + _SEND_CHUNK]
                  for i in range(0, len(text), _SEND_CHUNK)] or [""]
        # `--` BEFORE THE LITERAL, or a chunk beginning with `-` is parsed as a
        # FLAG (aegis-5993y). `-l` says the ARGUMENT is literal; it does not stop
        # tmux's own option parser from reaching it first. Measured on tmux 3.6:
        #
        #     send-keys -t <p> -l    "-node ingest has the data."
        #         -> "command send-keys: unknown flag -n", exit 1
        #     send-keys -t <p> -l -- "-node ingest has the data."
        #         -> exit 0
        #
        # And the failure mode is the one this file already exists to prevent:
        # chunking splits a body at a fixed width, so WHETHER a message survives
        # depends on where the boundary lands — a body whose 1000th character is
        # followed by a hyphen dies mid-delivery. The recipient keeps everything
        # up to the break and is told nothing; the sender gets a traceback
        # instead of a delivery line. Partial delivery reported as neither
        # success nor failure is the worst of the three outcomes.
        from .codex_submission_trace import for_launch
        trace = for_launch(self.delivery_root, pane, text) if codex and submit and guard is None else None
        bracketed = codex and submit and _codex_framed_body(pane, text)
        if bracketed and guard:
            # One tmux command for the whole frame. A prompt that opened between
            # separate writes would leave a paste nobody may close.
            frame = [["-H", "1b", "5b", "32", "30", "30", "7e"],
                     *(argv for chunk in chunks for argv in _chunk_argvs(chunk)),
                     ["-H", "1b", "5b", "32", "30", "31", "7e"]]
            command = [part for argv in frame for part in (";", "send-keys", "-t", pane, *argv)]
            guard.check(typing=True)
            subprocess.run(self._cmd(*command[1:]), check=True)
            guard.typed = True
            chunks, bracketed = [], False
        if bracketed:
            # Unframed startup writes can still be draining after the composer
            # looks stable: Enter then joins Codex's heuristic paste burst and
            # becomes a newline. Explicit framing makes the complete body one
            # paste event, with the submission key outside that event.
            subprocess.run(self._cmd("send-keys", "-t", pane, "-H",
                                     "1b", "5b", "32", "30", "30", "7e"), check=True)
        for n, chunk in enumerate(chunks):
            if n:
                self._refuse_in_mode(pane, sent=n)
            for argv in _chunk_argvs(chunk):
                if guard:
                    guard.check(typing=True)
                subprocess.run(self._cmd("send-keys", "-t", pane, *argv),
                               check=True)
                if guard:
                    guard.typed = True
            if n + 1 < len(chunks):
                time.sleep(_SEND_CHUNK_GAP_S)
        if bracketed:
            self._refuse_in_mode(pane, sent=len(chunks))
            subprocess.run(self._cmd("send-keys", "-t", pane, "-H",
                                     "1b", "5b", "32", "30", "31", "7e"), check=True)
        if trace is not None:
            trace.capture('paste-end', self.capture)
        # Refuse copy-mode before settling or returning an unsubmitted body.
        self._refuse_in_mode(pane, sent=len(chunks) or 1)
        if not submit:
            return None
        submit_key = "Enter"
        if codex:
            # A key inside the terminal's paste burst can become text instead
            # of a submit. Read the settled chrome before choosing its key.
            time.sleep(_CODEX_SETTLE_S)
            from . import triage
            launch = _codex_framed_body(pane, text)
            # Only startup bodies require the settled paste or nothing. A long
            # ordinary body whose typed text Codex then takes out of the
            # composer (into its queued follow-ups) ends the wait instead, and
            # the checks after the key report what actually happened.
            strict = _codex_launch_body(pane, text)
            previous_composer = None
            stable_polls = 0
            for poll in range(_CODEX_TYPED_POLLS):
                if poll:
                    time.sleep(_CODEX_TYPED_POLL_S)
                try:
                    current = self.capture(pane, attrs=True, timeout=2)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise PaneSubmissionUnverified(
                        "UNVERIFIED: cannot observe Codex before initial submission") from exc
                # Identity is rechecked on every frame: a pane that stops being
                # Codex mid-wait gets no key at all.
                if not self._confirmed_codex(pane, self.foreground(pane)):
                    raise PaneSubmissionUnverified(
                        "UNVERIFIED: typed Codex input not observed before initial submission")
                # Codex drew its composer, then swapped to the sign-in menu
                # when its token refresh failed mid-paste. Stop at once, Enter
                # unsent, instead of polling out the whole wait.
                from .codex_auth import signed_out
                if signed_out(current):
                    raise PaneCodexSignedOut(
                        f"Codex signed out in {pane} while its input was typed "
                        f"(sign-in screen replaced the composer); Enter not sent")
                state = triage.input_state(current, for_submission=True)
                if state == triage.INPUT_QUEUED:
                    if not launch:
                        break
                    # Large pastes can keep repainting after the composer
                    # first becomes nonempty; Enter during ingestion is lost.
                    # Compare only the composer, so unrelated chrome cannot
                    # keep a settled paste waiting forever. This authorizes
                    # the first key only, never a retry of clipped input.
                    composer = triage.codex_composer(current) or current
                    stable_polls = stable_polls + 1 if composer == previous_composer else 0
                    previous_composer = composer
                    if stable_polls >= _CODEX_LAUNCH_STABLE_POLLS:
                        break
                else:
                    # Losing sight of the composer cannot prove it emptied.
                    if (previous_composer is not None and not strict
                            and state in (triage.INPUT_EMPTY, triage.INPUT_PLACEHOLDER)):
                        break
                    previous_composer = None
                    stable_polls = 0
            else:
                raise PaneSubmissionUnverified(
                    "UNVERIFIED: typed Codex input not observed before initial submission")
            # The first key submits the body just typed into the empty composer.
            # Enter leaves busy Codex text stranded; a later ownership retry can
            # correctly refuse when the UI wraps inside a word (aegis-8mcb).
            # Keep that strict retry matcher; select Tab on the initial send.
            submit_key = "Tab" if _codex_submission_busy(current) else "Enter"
            before = current
            self._refuse_in_mode(pane, sent=len(chunks) or 1)
        native_probe = self._codex_native_probe(pane, text) if codex and guard is None else None
        if guard:
            before = guard.check_submit(text)
            submit_key = "Tab" if codex and _codex_submission_busy(before) else "Enter"
        subprocess.run(self._cmd("send-keys", "-t", pane, submit_key), check=True)
        if codex:
            if trace is not None:
                trace.capture('enter-sent', self.capture, key=submit_key)
            outcome = 'unverified'
            try:
                self._verify_codex_submission(pane, text, before, native_probe=native_probe, trace=trace, guard=guard)
                outcome = 'observed'
            finally:
                if trace is not None:
                    trace.capture('verify', self.capture, outcome=outcome)
            if guard:
                return guard.proof(text)
            return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())
        if guard:
            for look in range(_JOB_PROOF_LOOKS):
                if look:
                    time.sleep(_JOB_PROOF_LOOK_S)
                if guard.observed(text):
                    return guard.proof(text)
            raise PaneSubmissionUnverified(f"the transcript of {pane} does not show exactly this line as one message")
        if claude_before is not None and claude_birth is not None:
            from .triage import input_state, strip_attrs, INPUT_EMPTY, INPUT_PLACEHOLDER
            for attempt in range(3):
                after = self._claude_history(pane)
                if (after is not None
                        and text not in strip_attrs(claude_before) and text in strip_attrs(after)
                        and input_state(after) in (INPUT_EMPTY, INPUT_PLACEHOLDER)
                        and self.session_created(pane) == claude_birth):
                    return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())
                if attempt < 2:
                    time.sleep(0.1)

    def _confirmed_claude(self, pane, foreground):
        if foreground == 'claude':
            return True
        if foreground == 'node':
            from .harness import running_name
            return running_name(self.cmdline(pane)) == 'claude'
        if isinstance(foreground, str) and re.fullmatch(r'\d+\.\d+\.\d+', foreground):
            import shlex
            try:
                argv = shlex.split(self.cmdline(pane) or '')
            except ValueError:
                return False
            if not argv:
                return False
            executable = Path(argv[0])
            # Native builds expose their version as the process command. The
            # version alone, or another program carrying --settings, is no proof.
            return (executable.name == 'claude' or
                    (executable.name == foreground
                     and executable.parent.name == 'versions'
                     and executable.parent.parent.name == 'claude'))
        return False

    def observed_submission(self, pane, text, session, created, runtime, worker):
        """Read retained proof for this exact process; never type or claim."""
        if (not self.delivery_root or not runtime or self.runtime_identity(pane) != runtime
                or self.session_created(pane) != session):
            return None
        from .delivery import observed_submission
        observed = observed_submission(self.delivery_root, pane, self.socket,
                                       text, session, created, runtime)
        if observed is None:
            observed = self._native_submission(pane, text, session, created, runtime, worker)
        if (self.runtime_identity(pane) != runtime
                or self.session_created(pane) != session):
            return None
        return observed

    def _native_submission(self, pane, text, session, created, runtime, worker):
        """Exact consumption in the harness's own transcript of this process, or None."""
        if self.runtime_identity(pane) != runtime or self.session_created(pane) != session:
            return None
        observed = None
        if self._confirmed_claude(pane, self.foreground(pane)):
            from .claude_submission import observe
            proof = observe(self.delivery_root, worker, text, created)
            if proof:
                observed = SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest(), proof)
        if observed is None and self._confirmed_codex(pane, self.foreground(pane)):
            from .codex_submission import observe
            from .harness import get
            settings = get('codex').settings_in_cmdline(self.cmdline(pane) or '')
            proof = observe(self.delivery_root, worker, text, created, settings)
            if proof:
                observed = SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest(), proof)
        if (self.runtime_identity(pane) != runtime
                or self.session_created(pane) != session):
            return None
        return observed

    def _claude_history(self, pane):
        # -J joins only terminal soft wraps. Never normalize body whitespace:
        # a similar quote or an unsubmitted composer is not exact-body proof.
        try:
            result = subprocess.run(self._cmd('capture-pane', '-p', '-J', '-e',
                '-t', pane, '-S', '-200'), capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if getattr(result, 'returncode', None) == 0 else None

    def submit_owned(self, pane: str, text: str, *, deadline=None) -> None:
        """Recover an existing body without ever appending or replacing input."""
        if not self._confirmed_codex(pane, self.foreground(pane)):
            raise PaneSubmissionUnverified('UNVERIFIED: runtime is not Codex')
        before = self.capture(pane, attrs=True, timeout=2)
        if not _codex_owned_input(before, text):
            raise PaneSubmissionUnverified('UNVERIFIED: composer ownership changed')
        _journal_send(pane, '<recover-pending:' + text + '>')
        self._verify_codex_submission(pane, text, before, deadline=deadline)

    def _confirmed_codex(self, pane: str, foreground: str | None) -> bool:
        if foreground == "codex":
            return True
        if foreground == "node":
            from .harness import running_name
            try:
                return running_name(self.cmdline(pane)) == "codex"
            except (OSError, subprocess.SubprocessError):
                return False
        return False

    def _codex_native_probe(self, pane, text):
        """Bind read-only exact-body evidence before the submission key."""
        if not self.delivery_root:
            return None
        from .harness import get
        settings = get('codex').settings_in_cmdline(self.cmdline(pane) or '')
        if not settings or not Path(settings).parent.name.startswith('agent-'):
            return None
        worker = Path(settings).parent.name.removeprefix('agent-')
        session, created, runtime = self.session_created(pane), time.time(), self.runtime_identity(pane)

        def probe():
            if (not runtime or self.runtime_identity(pane) != runtime
                    or self.session_created(pane) != session):
                return None
            from .codex_submission import observe
            proof = observe(self.delivery_root, worker, text, created, settings)
            if (self.runtime_identity(pane) != runtime
                    or self.session_created(pane) != session):
                return None
            if proof:
                return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest(), proof)

        return probe

    def _verify_codex_submission(self, pane: str, text: str, before: str, *, deadline=None, native_probe=None, trace=None, guard=None) -> None:
        from . import triage
        was_busy = _codex_submission_busy(before)
        def owned(screen):
            return (_holds_exactly(screen, text, codex=True) if guard
                    else _codex_owned_input(screen, text))
        # The experiment adds a retained-frame gate; flag OFF preserves
        # the existing owned-composer retry for launches and crew alike.
        launch = bool(re.fullmatch('st-' + job_names.ANY, pane))
        guarded_retry = launch and os.environ.get('SHANTY_CODEX_ENTER_RETRY') == '1'
        local_deadline = time.monotonic() + _CODEX_DEADLINE_S
        deadline = local_deadline if deadline is None else min(deadline, local_deadline)
        if guard:
            native_probe = lambda: guard.observed(text)  # noqa: E731
        def observed(screen):
            # A turn that started says nothing about what it was given.
            return (guard is None and triage.input_state(screen) in
                    (triage.INPUT_EMPTY, triage.INPUT_PLACEHOLDER) and
                    not _codex_queue(screen) and
                    not was_busy and triage.mid_flight(screen))
        def watch(polls, screen):
            """(True, screen) once the turn is seen; (False, last screen) otherwise."""
            for _ in range(polls):
                if time.monotonic() >= deadline:
                    break
                time.sleep(_CODEX_POLL_S)
                try:
                    screen = self.capture(pane, attrs=True, timeout=2)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise PaneSubmissionUnverified(
                        f"UNVERIFIED: cannot observe Codex submission in {pane}") from exc
                # Existing crew activity alone proves nothing about our body.
                if observed(screen):
                    return True, screen
                if native_probe is not None:
                    proof = native_probe()
                    if isinstance(proof, SubmissionObserved) and proof.matches(pane, text):
                        return True, screen
                # A fresh session can queue startup input before its first
                # turn begins. A queue is pending evidence: keep watching,
                # without a key or body resend, until it drains or we time out.
            return False, screen
        for attempt in range(_CODEX_ATTEMPTS):
            seen, screen = watch(_CODEX_POLLS, "")
            if seen:
                return
            if screen and not owned(screen):
                # aegis-cxy: 4 of ~14 codex job launches on 2026-11-28 raised
                # "submission not observed; body was not resent" with NO stranded
                # input: Codex had taken the body, but a fresh session (MCP
                # servers still booting) showed no Working row inside the 1.2 s
                # poll window, and an emptied composer broke straight out. Our
                # body is gone from the composer, so no key is authorized; keep
                # WATCHING, bounded by the deadline, before calling it unverified.
                seen, screen = watch(_CODEX_OBSERVE_POLLS, screen)
                if seen:
                    return
                break
            if ((not guarded_retry or attempt == 0)
                    and attempt + 1 < _CODEX_ATTEMPTS and time.monotonic() < deadline
                    and owned(screen)):
                # Submit only the exact body we own. Busy Codex queues with
                # Tab; waiting for the old turn to end can strand this body.
                try:
                    screen = self.capture(pane, attrs=True, timeout=2)
                except (OSError, subprocess.SubprocessError):
                    screen = ""
                if observed(screen):
                    return
                if not owned(screen):
                    break
                # Initial identification cannot authorize a later keystroke:
                # the runtime may have exited or become unreadable meanwhile.
                if not self._confirmed_codex(pane, self.foreground(pane)):
                    break
                busy = _codex_submission_busy(screen)
                if guarded_retry:
                    # A retained fresh frame, not an old placeholder or suffix,
                    # must prove whole-body custody before the one extra Enter.
                    row = trace.capture('retry-check', self.capture) if trace else None
                    if (not row or row.get('truncated') or 'screen' not in row
                            or not _codex_owned_input(row['screen'], text)
                            or _codex_submission_busy(row['screen'])
                            or _codex_queue(row['screen'])
                            or time.monotonic() >= deadline):
                        break
                    if not self._confirmed_codex(pane, self.foreground(pane)):
                        break
                    busy = False
                self._refuse_in_mode(pane, sent=1)
                if guard:
                    screen = guard.check()
                    if not owned(screen):
                        break
                    busy = _codex_submission_busy(screen)
                    guard.submitting()
                retry_outcome = 'key-error'
                try:
                    subprocess.run(self._cmd("send-keys", "-t", pane,
                                             "Tab" if busy else "Enter"), check=True)
                    retry_outcome = 'sent'
                finally:
                    if trace:
                        trace.capture('retry-enter-sent', self.capture,
                                      key='Tab' if busy else 'Enter',
                                      outcome=retry_outcome)
                was_busy = busy
            else:
                break
        if _codex_queued(screen, text):
            raise PaneSubmissionUnverified(
                f'UNVERIFIED: Codex queued input in {pane}; not delivered')
        raise PaneSubmissionUnverified(
            f"UNVERIFIED: Codex submission in {pane} not observed; "
            f"{'stranded input remains; ' if owned(screen) else ''}"
            "body was not resent, check delivery before retrying")

    def control(self, pane: str, key: str) -> None:
        """Send ONE editing key from a fixed allowlist. Cannot submit. Ever.

        `st agent input --clear` has to reach a pane's input buffer, and send() is the
        wrong tool: it appends Enter, which is the submit. So this exists — and
        it is an ALLOWLIST rather than a general key sender on purpose.

        The keys below can only move the cursor, delete, or dismiss. None of
        them can commit the buffer or accept a suggestion, so no caller of this
        method — however wrong — can perform the injection this whole area is
        about. That is a property of the mechanism, not of the caller's care,
        which is the only kind of guarantee worth having here: the aegis-apz9
        incident was an injected line laundered into execution by a coordinator
        pressing Enter, and TAB would be the same act with an extra step (TAB
        ACCEPTS the suggestion, so a "cleanup" command that typed TAB would
        inject the suggestion into the agent's turn — self-inflicted, by the
        very tool built to prevent it).
        It also takes NO text argument, so it cannot type anything at all.

        Journaled exactly like send(), for the reason recorded there: every
        keystroke st puts into a pane is an ACTION on the fleet.
        """
        if key not in CONTROL_KEYS:
            # No citation in the MESSAGE: a raised string is a value the program
            # can emit, and this repo is public. The rationale lives in the
            # comment on CONTROL_KEYS, where it stays findable and leaks nothing.
            raise ValueError(
                f"{key!r} is not an allowed control key. Allowed: "
                f"{', '.join(sorted(CONTROL_KEYS))}. Enter and Tab are refused "
                f"BY CONSTRUCTION and must stay that way.")
        self._refuse_in_mode(pane)
        _journal_send(pane, f"<control:{key}>")
        subprocess.run(self._cmd("send-keys", "-t", pane, key), check=True)

    def select_next(self, pane: str) -> None:
        """Move a blocking picker's cursor DOWN one row. One key, no text, no Enter.

        Its own verb, like option(), and for the same reason: control()'s
        allowlist means "edit a line, never commit it", and a picker move is a
        different act. Claude Code 2.1.32x renders the folder-trust dialog as an
        UNNUMBERED menu whose default row is "No, exit": a digit does nothing
        there, and a bare Enter EXITS the agent. The only accepting sequence is
        Down, SEE the cursor on the trust row, then submit() on its own.

        The safety is at the caller, exactly as for option(): it moves only
        while the runtime says the trust dialog is up, and it presses Enter only
        after it has SEEN the cursor on the accepting row.
        """
        self._refuse_in_mode(pane)
        _journal_send(pane, "<select:Down>")
        subprocess.run(self._cmd("send-keys", "-t", pane, "Down"), check=True)

    def dismiss_feedback(self, pane: str) -> bool:
        """Dismiss only the observed feedback draft, with its dedicated key."""
        from .idle_work import feedback_panel
        self._refuse_in_mode(pane)
        if not feedback_panel(self.capture(pane, attrs=True)):
            return False
        _journal_send(pane, "<feedback-dismiss:0>")
        subprocess.run(self._cmd("send-keys", "-t", pane, "0"), check=True)
        return True

    def option(self, pane: str, n: int) -> None:
        """Send ONE DIGIT, 1-9, to pick an option from a blocking picker.

        DELIBERATELY NOT PART OF control() (aegis-w30p2). control()'s allowlist
        means one thing — "keys that edit a line and cannot commit it" — and a
        digit is not that: at an input box a digit TYPES. Widening that set to
        carry this would make the c6hli invariant read "no Enter, no Tab, but
        also some characters that insert text", which is not an invariant anyone
        can check at a glance. Two verbs, two allowlists, each with one meaning.

        The safety here is not in this method, it is at the gate: picker.answer
        refuses unless the runtime says a picker is actually up, precisely
        because THIS call typed at an idle pane is a stray character in its
        input box.

        STILL NO ENTER, STILL NO TAB, and not by restraint — none is needed. A
        bare digit SELECTS AND CONFIRMS: measured 2026-08-01 on a live Claude
        Code pane, `1` at the folder-trust dialog and `3` at a Bash permission
        prompt, each acted on with no second keystroke.

        `-l` sends the digit LITERALLY. Without it tmux resolves the argument as
        a key NAME, and key-name space is not something to be standing in when
        the target is another agent's live session.
        """
        key = str(n)
        if key not in OPTION_KEYS:
            raise ValueError(
                f"{n!r} is not a selectable option key. Allowed: "
                f"{', '.join(sorted(OPTION_KEYS))}. One keystroke cannot address "
                f"a two-digit option.")
        self._refuse_in_mode(pane)
        _journal_send(pane, f"<option:{key}>")
        # `--` for the same reason as in send() (aegis-5993y). The allowlist
        # holds no hyphen today, so this is belt-and-braces — and the allowlist
        # is the kind of thing that grows.
        subprocess.run(self._cmd("send-keys", "-t", pane, "-l", "--", key),
                       check=True)

    def _job_size(self) -> tuple[int, int]:
        width, height = 160, 88
        override = os.environ.get("SHANTY_JOB_TMUX_SIZE", "")
        if re.fullmatch(r"[0-9]{1,3}x[0-9]{1,3}", override):
            cols, rows = map(int, override.split("x"))
            if 80 <= cols <= 500 and 24 <= rows <= 300:
                width, height = cols, rows

        # A cold server has no options to query yet. On a running server
        # preserve each larger dimension without changing its other sessions.
        try:
            result = subprocess.run(self._cmd("show-options", "-gv", "default-size"),
                                    capture_output=True, text=True, timeout=2)
        except subprocess.TimeoutExpired:
            return width, height
        if result.returncode == 0 and re.fullmatch(r"[0-9]+x[0-9]+", result.stdout.strip()):
            cols, rows = map(int, result.stdout.split("x"))
            return max(width, cols), max(height, rows)
        return width, height

    def new_session(self, name: str, cwd: str | None = None) -> str:
        """Create a DETACHED, EMPTY session; return its address (the name).

        `cwd` is the session's START DIRECTORY (tmux -c). Without it a session
        inherits the LAUNCHER's cwd (GitHub #18), so every agent st started from
        the checkout began life rooted in the checkout rather than in its own
        workspace — and the launch string's own `cd` is the only thing that had
        ever hidden it. A shell opened later in that pane, or any tool reading
        the pane's cwd, saw the wrong project.

        RAISES if a session by that name already exists — never silently replace
        a live agent (arnold's #5 ruling: the clobber hazard, same family as
        RESTART-never-handoff). The caller checks exists() and decides.

        It makes an EMPTY shell only. It does NOT launch an agent — that is a
        runtime send(), outside this adapter, so a handoff (which drops
        --settings) cannot leak in through the pane layer.
        """
        if self.exists(name):
            raise RuntimeError(f"session {name!r} already exists — stop it first")
        from .ephemeral import is_ephemeral_name
        job = name.startswith("st-") and is_ephemeral_name(name[3:])
        argv = ["new-session", "-d", "-s", name]
        if job:
            width, height = self._job_size()
            argv += ["-x", str(width), "-y", str(height)]
        if cwd and Path(cwd).is_dir():
            # Only when it EXISTS: tmux fails the whole new-session on a missing
            # -c, and a launch refused because a directory is not there yet is a
            # worse outcome than a session in the wrong cwd (ensure_workspace
            # runs before this and reports the real problem).
            argv += ["-c", str(Path(cwd).expanduser().resolve())]
        # env: a stale D-Bus guid in the inherited address makes tmux fail to
        # create the pane's scope, SILENTLY, which switches per-pane containment
        # off without a single error anywhere (aegis-ihl7ie). Strip it here, at
        # the one call that starts a tmux server.
        from . import panemem, tmux_scope
        from .roster_events import mutation
        with mutation(self.delivery_root, replaced_pane=name):
            subprocess.run(tmux_scope.launch_argv(self._cmd(*argv)),
                           check=True, env=panemem.launch_env())
            # Provenance marker: st launched this session, so st may stop
            # it. Set immediately; if it fails, tear the session down rather than
            # leave an un-owned session st created (which its own guard could never
            # reap — a leak). All-or-nothing: a killable session, or nothing.
            try:
                subprocess.run(
                    self._cmd("set-environment", "-t", name, _OWNED_ENV, name), check=True)
                if job:
                    # Preserve native exit facts until ordinary job teardown.
                    subprocess.run(self._cmd('set-option', '-w', '-t', name,
                        'remain-on-exit', 'on'), check=True)
            except Exception:
                subprocess.run(self._cmd("kill-session", "-t", name),
                               capture_output=True, text=True)
                raise
        self._title_job(name)
        self._bound_memory(name)
        return name

    def _title_job(self, name: str) -> None:
        """Show the kind of a plain-named job in its window's name.

        Display only. Every command addresses the session, whose name stays
        `st-<name>`; the title does not start with it, so tmux cannot take the
        window for the target. The harness owns the pane's own title and
        overwrites it, hence the window. A title that fails never stops a launch.
        """
        from .job_names import is_plain
        if not name.startswith("st-") or not is_plain(name[3:]):
            return
        from .ephemeral import display_title
        title = display_title(self.delivery_root, name[3:])
        for argv in (("rename-window", "-t", f"={name}:", title),
                     ("set-option", "-w", "-t", f"={name}:", "allow-rename", "off")):
            subprocess.run(self._cmd(*argv), capture_output=True, text=True)

    def _bound_memory(self, name: str) -> None:
        """Put a MemoryMax around the new pane (aegis-0j0n1n). Never fatal.

        Deliberately AFTER the ownership marker and outside its all-or-nothing
        block: an unbounded pane is a hazard, an un-owned pane is a leak, and
        only the second is worth tearing a launch down for. A pane we could not
        bound still gets to run — but it says so, because the failure this
        module exists to prevent is precisely a limit everyone believes is
        there and is not.
        """
        from . import panemem
        if sys.platform == "darwin":
            # MemoryMax requires Linux systemd/cgroups. A Mac cannot acquire
            # the .scope this path waits for, regardless of tmux configuration.
            note = "memory ceiling NOT applied — systemd/cgroup limits are unavailable on macOS"
            self._panemem_note(name, "-", note)
            print(f"  note: {name}: {note} (expected on this platform)", file=sys.stderr)
            return
        pid = self.pane_pid(name)
        if pid is None:
            self._panemem_note(name, "-", "no pane pid — memory ceiling NOT applied")
            print(f"  ⚠ {name}: no pane pid — memory ceiling NOT applied",
                  file=sys.stderr)
            return
        applied = panemem.bound_pane(pid)
        # EVERY OUTCOME IS RECORDED, applied as well as refused. The stderr line
        # below is the operator's; this is the one that survives them.
        self._panemem_note(name, applied.scope or "-",
                           ("applied " if applied else "REFUSED ") + (applied.reason or ""))
        if not applied:
            if applied.reason.startswith("disabled"):
                return          # switched off on purpose; not a warning
            print(f"  ⚠ {name}: memory ceiling NOT applied — {applied.reason}",
                  file=sys.stderr)

    @staticmethod
    def _panemem_note(name: str, scope: str, verdict: str) -> None:
        """Append one line about this pane's memory ceiling. Never raises.

        WHY A FILE AND NOT JUST stderr (aegis-0j0n1n). The refusal above goes to
        the stream of whoever ran the launch. When that is `st fleet tend` under
        systemd it reaches the journal and can be read later; when an operator
        types `st agent new <agent>` in a pane — which is how a codex agent with a
        stale startup lock gets repaired — it lands in that pane's scrollback and
        is gone with it.

        MEASURED: of six live crew panes, one carries a ceiling. Two of the five
        unbound have a journalled reason; the other three, including one launched
        at 01:22 today, have none at all, because they were relaunched by hand.
        So the question "why is this pane unbound" has been unanswerable for the
        majority of cases, and I have twice reasoned from the two visible ones to
        a conclusion about all five — wrongly both times.

        The pane this warns into is also the one most likely to die, which is the
        argument for writing it somewhere that outlives the pane.
        """
        try:
            path = Path(os.environ.get("SHANTY_PANEMEM_LOG")
                        or Path.home() / ".local/log/panemem.log")
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with path.open("a") as fh:
                fh.write(f"{stamp} pane={name} scope={scope} {verdict}\n")
        except Exception:
            pass                # a launch must never fail because a log could not be written

    def pane_identity(self, name: str) -> tuple[str, str, str, str]:
        """Read pane and server together because pane numbers are local to a server."""
        result = subprocess.run(
            self._cmd("list-panes", "-t", name, "-F",
                      "#{pane_pid} #{pane_id} #{pid} #{socket_path}"),
            capture_output=True, text=True,
        )
        match = re.fullmatch(r"([1-9][0-9]*) (%[0-9]+) ([1-9][0-9]*) (/[^\r\n]+)\n?", result.stdout)
        if result.returncode or not match:
            raise ValueError("missing or ambiguous launch pane")
        return match[1], match[2], match[3], match[4]

    def pane_pid(self, name: str) -> str | None:
        """The pid of the pane's shell, or None when it cannot be read."""
        r = subprocess.run(
            self._cmd("list-panes", "-t", name, "-F", "#{pane_pid}"),
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return None
        first = r.stdout.split()
        return first[0] if first else None

    def runs_process(self, pane: str, process) -> bool:
        """Is the pane that keys and captures reach still this exact process?

        `process` is the value the launcher recorded (session_process). A session
        name proves nothing: another session can carry it after a replacement.
        """
        from . import session_process
        if not isinstance(process, dict):
            return False
        try:
            # The active pane, as send-keys and capture-pane resolve this target.
            r = subprocess.run(self._cmd("display-message", "-t", pane, "-p", "#{pane_pid}"),
                               capture_output=True, text=True, timeout=5)
            return r.returncode == 0 and session_process.read(r.stdout.strip()) == process
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return False

    def roster_sessions(self) -> dict[str, tuple[int, bool]]:
        """A single local observation. Never capture a screen or export commands."""
        result = subprocess.run(
            self._cmd("list-panes", "-a", "-F",
                      "#{session_name} #{session_created} #{pane_dead} #{pane_current_command}"),
            capture_output=True, text=True, timeout=3)
        if result.returncode:
            if "no server running" in result.stderr.lower():
                return {}
            raise OSError("unknown tmux sessions")
        sessions = {}
        for line in result.stdout.splitlines():
            name, created, dead, command = line.split(maxsplit=3)
            if dead not in ("0", "1") or not created.isdigit():
                raise ValueError("unknown pane state")
            sessions.setdefault(name, (int(created), dead == "0" and command not in SHELL_COMMANDS))
        return sessions

    def sessions(self) -> list[str] | None:
        """EVERY session on this socket — ours and not. None if we cannot ask.

        The rest of this adapter answers questions about panes we already know the
        name of, which is precisely why nothing here could see the aegis-np4x1
        collision: six agents ran for hours under a retired naming scheme on this
        very socket, and every name-addressed check we own looked straight past
        them. You cannot notice a session you never enumerate.

        None, not [], when tmux cannot be reached. An empty list is the claim
        "nothing else is running", and a detector that makes that claim because
        its probe failed is worse than no detector — it is the reassuring silence
        this function exists to end.
        """
        r = subprocess.run(
            self._cmd("list-sessions", "-F", "#{session_name}"),
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            # rc 1 with "no server running" is a genuine, answerable zero: there
            # is no server, so there are no sessions. Any other failure is a
            # question we did not get to ask.
            if "no server running" in (r.stderr or "").lower():
                return []
            return None
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]

    def owns(self, name: str) -> bool:
        """True iff this session carries st's provenance marker — i.e. st launched
        it and it is still the same session. A missing session, or a live session
        st did not create (a real crew session behind a colliding name), is not
        owned. tmux prints `SHANTY_OWNED=<v>` (rc 0) when set and `unknown
        variable` (rc 1) for an unset var or a missing session."""
        r = subprocess.run(
            self._cmd("show-environment", "-t", name, _OWNED_ENV),
            capture_output=True, text=True,
        )
        return r.returncode == 0 and r.stdout.startswith(f"{_OWNED_ENV}=")

    def session_created(self, name: str) -> float | None:
        """Tmux session birth as a Unix epoch; None when it cannot be read."""
        r = subprocess.run(
            self._cmd("display-message", "-t", name, "-p", "#{session_created}"),
            capture_output=True, text=True,
        )
        raw = r.stdout.strip()
        try:
            return float(raw) if r.returncode == 0 and raw else None
        except ValueError:
            return None

    def respawn(self, name: str, cwd: str | None = None) -> None:
        """Replace the PROCESS in the session's pane, KEEPING the session.

        This is the difference between cycling an agent and evicting its
        operator, and it is the whole of the operator's 2026-09-21 complaint: "it
        kicked me out of claude code and i had to reattach". `kill_session`
        destroys the session, and destroying a session DETACHES every client
        attached to it — so the human watching an agent get cycled was dropped
        to a shell, had to find the new session, and had to attach again. The
        agent was fine. The person was ejected.

        `respawn-window -k` kills the window's process and starts a new one in
        the SAME window of the SAME session. The session object, its name, its
        `SHANTY_OWNED` environment, its creation time and — the point — its
        attached clients all survive. An attached operator sees the pane restart
        in front of them and stays exactly where they were.

        KEEPS THE OWNERSHIP GUARD HONEST. It does not create a session, so it
        cannot become a second way to start an agent st does not own: the caller
        has already had to find a LIVE session, and `owns()` still gates whether
        st may touch it. That is why this is a separate verb from new_session
        rather than a flag on it.

        NOT IDEMPOTENT ABOUT ABSENCE, on purpose: respawning a session that is
        not there would have to create one, and a "restart" that silently
        becomes a "start" is how an agent ends up running in a session whose
        ownership nobody checked. The caller checks exists() and falls back to
        the stop+new path, which pays the full pre-flight.

        The respawned pane runs the SHELL, not the agent — same as a pane fresh
        out of new_session. The launch is a runtime send() afterwards, so a
        handoff cannot leak in through the pane layer (invariant #5) and the
        cycle reuses the one shared launcher instead of acquiring a cheaper one.
        """
        if not self.exists(name):
            raise RuntimeError(
                f"session {name!r} is not there — respawn replaces a process, "
                f"it does not create a session")
        argv = ["respawn-window", "-k", "-t", name]
        if cwd and Path(cwd).is_dir():
            # Only when it EXISTS, for the reason new_session gives: tmux fails
            # the whole command on a missing -c, and a refusal here would strand
            # the agent down rather than merely in the wrong directory.
            argv += ["-c", str(Path(cwd).expanduser().resolve())]
        pane_pid = self._pane_pid(name)
        from . import panemem
        from .roster_events import mutation
        with mutation(self.delivery_root, replaced_pane=name):
            subprocess.run(self._cmd(*argv), check=True, env=panemem.launch_env())
        # THE SAME BELT kill_session wears, for the same measured reason: a child
        # that ignores SIGHUP can ORPHAN and keep running — burning tokens,
        # invisible to every check st has — while a NEW agent runs in the pane it
        # used to own. Two of the same agent is the outcome the cycle's own
        # refusal path exists to prevent, and respawn-window alone does not
        # guarantee the old tree is gone.
        if pane_pid:
            self._kill_tree(pane_pid)

    def kill_session(self, name: str) -> None:
        """Destroy the session AND the process tree in its pane. IDEMPOTENT.

        kill-session alone is NOT enough for a real agent: killing the session
        SIGHUPs the pane's shell, but a child that ignores SIGHUP (measured: a
        real claude survived a session kill during teardown validation and had
        to be SIGKILLed by hand) can ORPHAN and keep running — burning tokens,
        invisible to `exists()`. So: capture the pane's process group BEFORE the
        kill, kill the session, then TERM the group and escalate to KILL. Best-
        effort on the tree (no such pid == already gone == success); the caller
        (`st agent stop`) still VERIFIES via exists()."""
        if not self.exists(name):
            return
        # A retained dead pane's PID may already have been reused. Removing its
        # tmux session must never signal that unrelated process.
        from .ephemeral import is_ephemeral_name
        dead_job = (name.startswith('st-') and is_ephemeral_name(name[3:])
                    and self.exit_observation(name) is not None)
        pane_pid = None if dead_job else self._pane_pid(name)
        from .roster_events import mutation
        with mutation(self.delivery_root):
            subprocess.run(self._cmd("kill-session", "-t", name), check=True)
        if pane_pid:
            self._kill_tree(pane_pid)

    def _pane_pid(self, name: str) -> int | None:
        """The pid of the pane's shell — the head of the process tree we must
        ensure dies. The real agent is its child."""
        r = subprocess.run(
            self._cmd("display-message", "-t", name, "-p", "#{pane_pid}"),
            capture_output=True, text=True,
        )
        s = r.stdout.strip()
        return int(s) if r.returncode == 0 and s.isdigit() else None

    def _kill_tree(self, pane_pid: int) -> None:
        """TERM then (if needed) KILL the pane's process group, so a SIGHUP-
        ignoring child cannot outlive the session. Signals the GROUP (negative
        pid) because the agent is a child of the pane shell; ESRCH (already gone)
        is the success case, swallowed."""
        import os
        import signal
        import time
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pane_pid, sig)      # pane shell leads its own group
            except (ProcessLookupError, PermissionError):
                return                        # gone (or not ours) — done
            time.sleep(0.2)
            try:
                os.killpg(pane_pid, 0)        # still alive? probe with signal 0
            except ProcessLookupError:
                return                        # confirmed dead after this signal


class NullPanes:
    """Second implementation. Proves dispatch doesn't import tmux.

    Two modes for exists(), because two callers want opposite defaults:
      - dispatch/triage: `NullPanes()` — every pane exists (ambient _exists=True),
        so go()/triage() have a pane to work with without seeding one.
      - session lifecycle (#5): `NullPanes(live=set())` — nothing exists until
        new_session() creates it. This is arnold's "in-memory session set". A set
        (even empty) switches exists() to membership; None keeps the ambient
        default. Same object, so the swap leak-detector still sees one Panes.
    """

    _exists = True

    def __init__(self, screen: str = "", drops: bool = False,
                 live: set | None = None, owned: set | None = None,
                 cmdlines: dict | None = None,
                 created: dict[str, float] | None = None,
                 foreground_cmd: str = "claude", in_mode: bool = False) -> None:
        # A pane in copy-mode (aegis-6jx). The real adapter refuses every
        # keystroke into one; the double refuses identically so a test cannot
        # prove a delivery into scrollback that production would refuse.
        self.in_mode = in_mode
        # What the pane's foreground process is, so a test can model the DEAD
        # pane the send guard exists for (aegis-ikj4t). Defaults to a runtime
        # rather than a shell: the overwhelming majority of tests model a live
        # agent, and a double that refused every send by default would make the
        # guard look correct by breaking everything that uses it.
        self.foreground_cmd = foreground_cmd
        self.sent = []
        # Control keys are recorded SEPARATELY from sent text: a test asserting
        # "no Enter, no Tab" must be able to see every key that reached the pane,
        # and folding them into `sent` would hide them among message bodies.
        self.controls = []
        # Picked options, kept apart from `controls` and `sent` for the same
        # reason those two are apart (aegis-w30p2): three different kinds of
        # keystroke reach a pane, and a test that folds them together cannot
        # assert what any one of them did.
        self.picked = []
        # Sessions whose PROCESS was replaced in place. Apart from
        # everything else because the assertion a cycle test needs is
        # exactly "respawned AND still live" — a respawn folded into
        # the kill record could not distinguish the fix from the bug.
        self.respawned = []
        self.screen = screen
        # pane -> launch command line. Lets a test model the green-and-dead
        # shape: a pane that EXISTS while the process in it carries someone
        # else's wiring. Default None = "cannot read", which fails toward
        # RISING — the safe direction, and the one a null adapter must take.
        self._cmdlines = dict(cmdlines) if cmdlines is not None else None
        # Ownership provenance. new_session marks a session owned;
        # `owned=` seeds sessions as if st had launched them (for the owned-kill
        # path). A session that is `live` but NOT `owned` models the footgun: a
        # real crew session behind a colliding name that st must refuse to reap.
        self._owned: set = set(owned) if owned is not None else set()
        self._created = dict(created or {})
        # pane -> recorded session process; unseeded means "cannot verify".
        self.processes: dict[str, dict] = {}
        # drops=True models a send that does NOT land — send-keys "succeeds" but
        # the pane never shows the text. This is what #2's verify must catch, and
        # it is the ONLY way to prove verify can fail (a verifier never seen
        # failing is not evidence).
        self._drops = drops
        # None -> ambient mode (everything exists); a set -> session-lifecycle
        # mode (only named sessions exist). new/kill_session require a set.
        self._live = live

    def exists(self, pane: str) -> bool:
        if self._live is not None:
            return pane in self._live
        return self._exists

    def capture(self, pane: str, history: int = 0, attrs: bool = False,
                *, timeout: float | None = None, check: bool = False,
                join: bool = False) -> str:
        # The double has no scrollback/visible split — one screen answers both.
        # attrs is accepted and ignored: whatever the caller seeded IS the
        # screen, escapes and all. Seed a screen with \x1b[2m in it to model a
        # placeholder, with none to model a stripped capture (which triage must
        # answer UNKNOWN for, not idle).
        return self.screen

    def send(self, pane: str, text: str, *, allow_shell: bool = False, job_line: dict | None = None) -> SubmissionObserved | None:
        # SAME REFUSAL AS THE REAL ADAPTER, and duplicated for the same reason
        # control()'s allowlist is: a double that delivered where the shipped
        # path refuses would let a test prove messages reach a dead pane safely
        # while production refuses them — the double has to be as strict as the
        # thing it stands in for, or the assertion is theatre.
        if self.in_mode:
            raise PaneInMode(f"pane {pane} is in a tmux mode: NOT DELIVERED.")
        if not allow_shell and self.foreground_cmd in SHELL_COMMANDS:
            raise PaneNotAgent(
                f"pane {pane} is running {self.foreground_cmd!r}, not an agent "
                f"runtime — NOT DELIVERED.")
        if not allow_shell:
            _refuse_task_list(pane, self.screen)
            if job_line is not None:
                if not self.runs_process(pane, job_line):
                    raise PaneNotAgent(f"not delivered: cannot verify that {pane} still runs the recorded job")
                _guard_job_line(pane, self.screen)
                _refuse_occupied_input(pane, self.screen, codex=self.foreground_cmd == "codex")
        self.sent.append((pane, text))
        # A real pane shows what was just typed into it, so capture() must
        # reflect the send — otherwise this double models a pane that silently
        # eats every message, which is not a pane. Unless drops=True.
        if not self._drops:
            self.screen += ("\n" if self.screen else "") + text
        if job_line is not None:
            if self._drops:
                raise PaneSubmissionUnverified(f"submission to {pane} not observed")
            return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())
        return None

    def type_text(self, pane: str, text: str) -> None:
        """Tmux.type_text's double: the text lands, no Enter is recorded."""
        self.send(pane, text)

    def submit(self, pane: str) -> None:
        """Tmux.submit's double: one Enter, recorded apart from text and keys."""
        if self.in_mode:
            raise PaneInMode(f"pane {pane} is in a tmux mode: NOT DELIVERED.")
        if self.foreground_cmd in SHELL_COMMANDS:
            raise PaneNotAgent(f"pane {pane} is a shell: Enter withheld.")
        self.submits = getattr(self, "submits", []) + [pane]

    def select_next(self, pane: str) -> None:
        """Tmux.select_next's double: records the move apart from text and keys."""
        if self.in_mode:
            raise PaneInMode(f"pane {pane} is in a tmux mode: NOT DELIVERED.")
        self.selects = getattr(self, "selects", []) + [pane]

    def control(self, pane: str, key: str) -> None:
        """Records the key; enforces the SAME allowlist as Tmux.control.

        The check is duplicated deliberately. A double that accepted keys the
        real adapter refuses would let a test prove `st agent input` never sends Enter
        while the shipped path happily could — the double has to be as strict as
        the thing it stands in for, or the assertion is theatre.
        """
        if key not in CONTROL_KEYS:
            raise ValueError(f"{key!r} is not an allowed control key")
        if self.in_mode:
            raise PaneInMode(f"pane {pane} is in a tmux mode: NOT DELIVERED.")
        self.controls.append((pane, key))

    def option(self, pane: str, n: int) -> None:
        """Records the digit; enforces the SAME allowlist as Tmux.option.

        Duplicated for the reason control() records above: a double that accepted
        keys the real adapter refuses lets a test prove a refusal the shipped
        path does not make. Recorded in its OWN list — a test asking "what keys
        reached this pane" must be able to see a picked option as distinct from
        an editing key and from message text, or `no Enter, no Tab` is an
        assertion about a bucket nobody can enumerate.
        """
        key = str(n)
        if key not in OPTION_KEYS:
            raise ValueError(f"{n!r} is not a selectable option key")
        if self.in_mode:
            raise PaneInMode(f"pane {pane} is in a tmux mode: NOT DELIVERED.")
        self.picked.append((pane, key))

    def cmdline(self, pane: str) -> str | None:
        """The launch line of the "process" in `pane`: the SEED if one was given,
        else what was last sent to it.

        THERE WERE TWO OF THESE (found 2026-07-20). Two crew members landed the
        same seam a day apart — one seeding a pane->cmdline dict, one deriving it
        from the last send — and Python kept the second, silently. So
        `NullPanes(cmdlines=...)` set an attribute nothing read, and every test
        that seeded a foreign launch line was measuring "could not read" while
        its name said it was measuring "alive but deaf". Both are honest verdicts,
        which is exactly why nobody noticed: the suite stayed green. One method
        now, and the seed wins because a test that states a launch line means it.

        The second impl of Tmux.cmdline, and faithful for the reason that matters
        to aegis-8p0j: a real pane's process cmdline IS the string the launcher
        typed into it. Modelling it as the last send keeps the launch-time hook
        check honest in tests — a double that always returned a well-formed
        cmdline would make `st agent new`'s verification unfalsifiable, which is the
        one thing this check must not be.

        None when unseeded AND nothing was ever sent: an empty pane has no
        process, so there is nothing to read. That is a cannot-tell, and the
        caller must not render it as a pass — never a fabricated launch line,
        which would let a test prove a lead drains when nothing was measured.
        """
        if self._cmdlines is not None and pane in self._cmdlines:
            return self._cmdlines[pane]
        for p, text in reversed(self.sent):
            if p == pane:
                return text
        return None

    def new_session(self, name: str, cwd: str | None = None) -> str:
        """RAISES if the name is live; else creates an empty session. Requires
        session-lifecycle mode (live set) — new_session on the ambient default
        would always raise, since everything ambiently exists."""
        if self._live is None:
            self._live = set()      # first session call opts into lifecycle mode
        if name in self._live:
            raise RuntimeError(f"session {name!r} already exists — stop it first")
        self._live.add(name)
        self._owned.add(name)       # st launched it -> st owns it
        self._created[name] = time.time()
        return name

    def owns(self, name: str) -> bool:
        return name in self._owned

    def session_created(self, name: str) -> float | None:
        return self._created.get(name)

    def runs_process(self, pane: str, process) -> bool:
        return process is not None and self.processes.get(pane) == process

    def runtime_identity(self, pane: str) -> str | None:
        # A fixture must explicitly model a running process. A visible empty
        # pane or a session birthday alone cannot manufacture that proof.
        return None

    def sessions(self) -> list[str] | None:
        """The seeded `live` set, or None in ambient mode.

        Ambient mode says "every pane exists", which is a useful lie for the
        name-addressed calls and a useless one here — an enumerator cannot return
        the set of all possible names. None is the honest answer, and it is the
        same None the real adapter returns when it cannot ask, so callers get
        exercised on the cannot-tell branch rather than only the happy one.
        """
        return None if self._live is None else sorted(self._live)

    def respawn(self, name: str, cwd: str | None = None) -> None:
        """Same contract as Tmux.respawn: replaces the process, KEEPS the
        session. In memory that is simply "the session stays live", recorded so
        a test can assert the session was not destroyed — which is the property
        the real one exists to provide."""
        if not self.exists(name):
            raise RuntimeError(f"session {name!r} is not there — respawn "
                               f"replaces a process, it does not create a "
                               f"session")
        self.respawned.append((name, cwd))

    def kill_session(self, name: str) -> None:
        """Idempotent: discard removes if present, no-op if absent."""
        if self._live is None:
            self._live = set()
        self._live.discard(name)
        self._owned.discard(name)
        self._created.pop(name, None)
