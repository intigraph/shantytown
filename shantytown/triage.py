"""triage — the part worth packaging. Everything else is plumbing.

Every rule here is encoded knowledge that was paid for. The comments say who paid.

The design constraint that outranks accuracy: DO NOT SHIP A CONFIDENT HEURISTIC
YOU CANNOT INSPECT. Every decision carries its inputs, so an operator can see why
it chose. `context_high` and `unrelated` are honest unknowns — crude and visible
beats clever and opaque.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from enum import Enum


class Action(Enum):
    NUDGE = "nudge"       # healthy — send it
    REFUSE = "refuse"     # in-flight work. Sending would interrupt it.
    CLEAR = "clear"       # high context, unrelated — clear before sending
    RESTART = "restart"   # no session, or wedged. LAUNCHER-relaunch, never handoff.


@dataclass
class Decision:
    action: Action
    why: str
    inputs: dict = field(default_factory=dict)   # the whole point: inspectable

    def render(self) -> str:
        ins = " ".join(f"{k}={v!r}" for k, v in sorted(self.inputs.items()))
        return f"{self.action.value.upper():8} {self.why}\n         inputs: {ins}"


# --- the honest unknowns. Crude, visible, tunable. -------------------------

# A wedge is the SESSION being dead, not the agent printing something ugly.
# "Traceback (most recent call last)" was removed 2026-07-16: agents
# print tracebacks constantly — running a failing test prints one — and RESTART
# means LAUNCHER-RELAUNCH. MEASURED: a healthy, idle agent whose pane showed a
# ZeroDivisionError traceback and then "I'll fix that now" was classified
# RESTART/wedged. That kills a working agent for doing its job, which is far
# worse than missing a wedge. The remaining markers mean the process itself is
# gone, not that the agent had a bad day.
WEDGED_MARKERS = ("[Process completed]", "^C^C")
INFLIGHT_MARKERS = ("esc to interrupt", "Running…", "Running...", "tokens · esc")

# Chrome lives at the bottom. Only look there: scrollback mentioning a marker is
# an agent TALKING about a state, not being in it — and this repo's own source
# contains every one of these strings.
_TAIL_LINES = 8
_CODEX_COMPOSER_ROWS = 80
CODEX_CONFLICT_ROWS = _CODEX_COMPOSER_ROWS + _TAIL_LINES

# --- attributes: the one bit `capture-pane -p` throws away (aegis-x6xh) ------
#
# MEASURED across 18 live panes, 2026-07-20, `capture-pane -p -e`:
#
#   placeholder   \x1b[39m❯\xa0\x1b[2mbr ready — pick the next item\x1b[0m
#   real input    \x1b[38;5;246m❯\xa0\x1b[39mzzPROBEzz
#   empty         \x1b[38;5;246m❯\xa0\x1b[39m
#
# SGR 2 (dim) wraps a placeholder and NOTHING else; real typed input carries no
# SGR at all. Without -e all three collapse to `❯ …`, and the first two become
# the same bytes — which is how an administrator read a healthy idle agent as a
# stalled dispatch and typed into its buffer to "fix" it, and how a REAL stall
# (text delivered by send-keys that never submitted) reads as "just a
# suggestion". Ambiguous in both directions, on the tier's only liveness oracle.
#
# So: capture WITH attributes, judge the input box on the attribute, and strip
# for every other predicate. Stripping is not optional — with -e the runtime
# emits a colour run PER WORD, so "esc to interrupt" arrives as
# `\x1b[38;5;246mesc\x1b[39m \x1b[38;5;246mto\x1b[39m …` and a substring match
# for the marker silently stops matching. One capture, two views of the same
# instant: a second capture-pane would be a different moment.
_ANSI = re.compile(
    r"\x1b\[[0-9;:?]*[ -/]*[@-~]"         # CSI (colour, cursor, …)
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC (hyperlinks: \x1b]8;;URL\x1b\)
    r"|\x1b[@-Z\\-_]"                      # lone two-byte escapes
)
_DIM = "\x1b[2m"
# ASCII `>` as well as `❯`: the runtime renders ❯, the tests and older panes `>`.
# Claude Code uses U+276F; Codex uses U+203A.  The latter was measured on a
# live Codex pane in both ghost and typed states (aegis-7v54g).  Keep the ASCII
# fallback for older/plain renderers.  This is only a candidate-glyph gate: the
# attribute-aware logic below still decides empty/typed/ghost, and the caller's
# runtime-specific picker predicate prevents a selected option from becoming an
# input-box false positive.
_PROMPT_GLYPHS = ("❯", "›", ">")

# Only SGR (`CSI … m`) can turn dim on or off; every other CSI is cursor/erase
# chrome and must not disturb the state machine below.
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def _sgr_modes(parameters):
    """Yield modes, not the subparameters of indexed/RGB colour controls.

    XTerm SGR 38/48/58 consume their colour parameters; the 2 in 38;2;r;g;b
    is NOT faint. Colon-delimited colour subparameters stay in one field.
    """
    fields = (parameters or '0').split(';')
    i = 0
    while i < len(fields):
        value = fields[i]
        if ':' in value:
            i += 1
            continue
        if value in {'38', '48', '58'} and i + 1 < len(fields):
            count = {'2': 5, '5': 3}.get(fields[i + 1])
            if count is not None:
                i += count
                continue
        yield value
        i += 1


def _split_dim(segment: str) -> tuple[str, str]:
    """(undimmed, dimmed) text of an attribute-carrying run. Escapes removed.

    The dim attribute is a MODE, not a wrapper: `\x1b[2m` turns it on and it
    stays on until something turns it off. So this walks the segment rather than
    asking whether the dim code appears in it — the difference is the whole
    aegis-c6hli fix, because a substring test cannot tell "the line is dim" from
    "part of the line is dim".

    What turns it OFF, measured against the runtime's own output:
      0   reset-all      — what the runtime actually emits to close a suggestion
                           (`\x1b[2mhow's franklin…\x1b[0m`)
      22  normal-intensity — the standard partner of 2; not seen from this
                           runtime but honoured because it is what the code MEANS
    `\x1b[39m` (default foreground) does NOT end dim, which matters: it appears
    mid-line constantly and treating it as a reset would silently reclassify
    ghost text as typed — the false-positive direction that started this bead.
    """
    undimmed, dimmed, dim, pos = [], [], False, 0
    for m in _SGR.finditer(segment):
        (dimmed if dim else undimmed).append(segment[pos:m.start()])
        # An empty parameter list (`\x1b[m`) means 0. Compound forms like
        # `\x1b[0;2m` are applied left to right, exactly as a terminal would.
        for p in _sgr_modes(m.group(1)):
            if p in ("0", "", "22"):
                dim = False
            elif p == "2":
                dim = True
        pos = m.end()
    (dimmed if dim else undimmed).append(segment[pos:])
    # Any non-SGR escape (cursor moves, OSC hyperlinks) is chrome, not content.
    return _ANSI.sub("", "".join(undimmed)), _ANSI.sub("", "".join(dimmed))


def strip_attrs(screen: str) -> str:
    """The plain-text view of an attribute-carrying capture.

    Exported because callers OUTSIDE this module hand the same screen to
    runtime.shows_ready_ui, whose markers are plain substrings and break on a
    per-word colour run exactly like ours do.
    """
    return _ANSI.sub("", screen)


def _tail(screen: str, n: int = _TAIL_LINES) -> str:
    # Strips: every text predicate below judges CONTENT, and content is what is
    # left when the attributes come off. Doing it here means a screen captured
    # with -e and one captured without are the same input to all of them.
    #
    # TRAILING BLANK ROWS ARE DROPPED FIRST (aegis-ns56). tmux pads a capture to
    # the pane height, so a UI sitting N rows above the bottom arrives with N
    # blank lines under it — and a fixed window off the raw bottom then spends
    # itself on padding. kelly's answered picker hid behind five blank rows
    # (aegis-qxc2); twelve stranded-input panes hid behind seven and printed
    # `idle` (aegis-ns56). awaiting_answer and auth_dead already trimmed for
    # exactly this reason; the predicates on THIS window were still blind.
    # Padding is not content, so it does not get to spend the window.
    lines = strip_attrs(screen).splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines[-n:])


def looks_wedged(screen: str) -> bool:
    return any(m in _tail(screen) for m in WEDGED_MARKERS)


# How far ABOVE the input box the in-flight marker may sit and still be chrome.
# Claude puts its marker in the footer BELOW the prompt, so the plain tail window
# has always found it. Codex puts it ABOVE, with the whole tool-call block in
# between — and that block is not a fixed height (aegis-4j4ypk).
#
# MEASURED 2026-09-02 across every live pane, as headroom before the marker falls
# out of the 8-line tail: ian 1, gennaro 2, malcolm 2, dearing 6. Three of four
# codex panes sat one or two lines from being misread, and the thing that spends
# those lines is ordinary: a tool-call continuation (`  └ …`) that wraps instead
# of truncating. Reproduced exactly — same footer, 3 continuation lines instead
# of 1, and mid_flight goes False with the marker plainly on screen.
_CHROME_ABOVE_PROMPT = 8


def _without_codex_queue(screen: str) -> str:
    """Collapse current queue previews before measuring prompt chrome.

    Queue previews can push Working ten or twenty rows above the composer.
    They are input, not runtime status: a quoted spinner in a preview must
    never establish busy. Keep the existing eight-row chrome limit after
    removing only a queue fenced by the current and previous composers.
    """
    lines = strip_attrs(screen).splitlines()
    prompts = [i for i, row in enumerate(lines) if row.lstrip().startswith('›')]
    if not prompts:
        return screen
    end = prompts[-1]
    lower = max(0, end - 80, prompts[-2] + 1 if len(prompts) > 1 else 0)
    removed = set()
    for start in range(lower, end):
        heading = lines[start].strip().removeprefix('• ').strip()
        if (heading == 'Queued follow-up inputs'
                or heading == 'Messages to be submitted after next tool call'
                or heading.startswith('Messages to be submitted after next tool call (')):
            stop = start + 1
            arrow = False
            # Only indented preview rows belong to this queue. A later status
            # or output row can follow a quoted heading; preserve that suffix.
            while stop < end:
                row = lines[stop]
                if row.strip() and not row[:1].isspace():
                    break
                arrow |= row.lstrip().startswith('↳')
                stop += 1
            if arrow:
                removed.update(range(start, stop))
    if removed:
        return '\n'.join(row for i, row in enumerate(lines) if i not in removed)
    return screen


def _chrome(screen: str) -> str:
    """The runtime's chrome block: the tail window, EXTENDED UP past the input
    box when one is on screen.

    A fixed window off the bottom assumes the marker is a fixed distance from
    it. That holds for claude (marker below the prompt, in the footer) and does
    NOT hold for codex (marker above the prompt, with a variable-height tool-call
    block between the two). Anchoring on the input box instead of on the bottom
    makes the window mean the same thing on both: "the region the runtime paints
    around its prompt", not "the last N rows".

    Still bounded, and that bound is the point — `_tail`'s docstring is right
    that "esc to interrupt" appears in this very file, so an agent reading
    triage.py must not read as permanently busy. This widens the window by a
    measured amount; it does not remove it.
    """
    lines = strip_attrs(_without_codex_queue(screen)).splitlines()
    while lines and not lines[-1].strip():
        lines.pop()                       # padding is not content (see _tail)
    if not lines:
        return ""
    start = max(0, len(lines) - _TAIL_LINES)
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].lstrip()
        if stripped and stripped[0] in _PROMPT_GLYPHS:
            start = min(start, max(0, i - _CHROME_ABOVE_PROMPT))
            break
    return "\n".join(lines[start:])


def mid_flight(screen: str) -> bool:
    """An agent actively working. Sending now interrupts it.

    Gas Town's own nudge help says --mode immediate 'Send directly via tmux
    send-keys' and warns it interrupts. REFUSE is a real outcome.

    Chrome-scoped, same reason as looks_wedged is tail-scoped: "esc to interrupt"
    appears in this very file, so an agent reading triage.py must not read as
    permanently busy.

    WHY THE WINDOW IS ANCHORED ON THE PROMPT AND NOT ON THE BOTTOM. A false IDLE
    here is the expensive direction: it puts a working agent on the free list and
    a coordinator dispatches into a live turn (measured 3x on 2026-09-02, and it
    is the same disagreement `st go` correctly refused on the same evidence). A
    false BUSY costs one skipped dispatch that the next pass retries. So when the
    two errors are traded off, this errs toward BUSY — see _chrome.
    """
    return any(m in _chrome(screen) for m in INFLIGHT_MARKERS)


# --- background shells: work that outlives the turn -------------------------

# Claude Code reports background shells in TWO places, and both were read off
# live crew panes on 2026-07-20 (not quoted from a doc — swept with capture-pane
# across every session on the host):
#   turn-end summary:  "✻ Crunched for 7m 56s · 1 shell still running"  (three
#                      different agents, four occurrences)
#   in-turn status:    "⏵⏵ bypass permissions on · 1 shell · esc to interrupt"
#                      (one agent, mid-flight)
# The first is the one that matters: it is printed exactly when the turn has
# ENDED, which is the moment the whole tier currently books as "finished".
_SHELLS_DONE = re.compile(r"(\d+)\s+shells?\s+still running")
#
# When the background work is not only shells, the footer counts it as
# "12 background tasks" instead. It is the same custody and it dies with the
# process in the same way, so it is the same count: read as "no shells", an
# unattended cycle would have replaced the process under twelve running tasks.
_SHELLS_LIVE = re.compile(r"·\s*(\d+)\s+(?:shells?|background tasks?)\s*·")


def running_shells(screen: str) -> int | None:
    """How many background shells (or tasks) does this agent still own?
    None = NOT REPORTED.

    None IS NOT ZERO, and callers must not print it as "none running". A pane
    that is not showing the runtime's chrome (a bare shell, a scrolled view, a
    second runtime that has no such indicator) reports nothing, and "I could not
    see" is a different fact from "there are none". Collapsing those two is the
    defect this reader exists to close, one level up — turn-end silently booked
    as task-end — so it is not repeated inside the reader for it.

    Tail-only, for the reason every predicate in this file is: one agent's own
    pane contained the sentence "The pane shows 1 shell still running and a com…"
    while that agent ran no background shell at all. That is an agent TALKING
    about the state, and a whole-screen search would have read it as being in it.
    """
    tail = _tail(screen)
    for pat in (_SHELLS_DONE, _SHELLS_LIVE):
        m = pat.search(tail)
        if m:
            return int(m.group(1))
    return None


# --- what is in the input box? ----------------------------------------------

def codex_composer(screen: str) -> str | None:
    """Bounded, attribute-carrying Codex composer above its current footer.

    A wrapped body can put the prompt outside the old eight-row tail. Only
    widen for a bold Codex prompt AND model/shortcuts footer; arbitrary old
    prompts without that frame retain the narrow reader's UNKNOWN/ABSENT.
    """
    lines = screen.splitlines()
    while lines and not strip_attrs(lines[-1]).strip():
        lines.pop()
    tail_start = max(0, len(lines) - _TAIL_LINES)
    footers = [i for i in range(tail_start, len(lines))
               if re.search(r'\b(?:GPT-[\w.-]+|gpt-[\w.-]+|codex)\b', strip_attrs(lines[i]))]
    if not footers:
        return _codex_footerless_composer(lines)
    footer = footers[-1]
    # The model label can be several words ("GPT-6.1 Terra default"). An
    # 80-column job pane shows the warnings row instead of "? for shortcuts",
    # so a one-word limit here hid every typed job prompt (aegis-e579).
    warning_footer = re.match(
        r'\s*(?:GPT|gpt|codex)[\w.-]*(?:\s+\S+){0,3}\s+[·.]\s+(?:~|/)',
        strip_attrs(lines[footer]))
    if not any('shortcuts' in strip_attrs(row)
               or (warning_footer and (
                   re.search(r'⚠\s+\d+\s+warnings?\s+·\s+f2 to view', strip_attrs(row))
                   or strip_attrs(row).strip().lower() == 'tab to queue message'))
               for row in lines[footer + 1:]):
        # A composer body that merely mentions "codex" is not a footer; the
        # strict rule-framed reader still decides whether a composer is there.
        return _codex_footerless_composer(lines)
    for start in range(footer - 1, max(-1, len(lines) - _CODEX_COMPOSER_ROWS - 1), -1):
        if _bold_codex_prompt(lines[start]):
            return '\n'.join(lines[start:codex_body_end(lines, start, footer)]).rstrip()
    return None


# A row that is nothing but box-drawing rule: Codex frame chrome, not input.
_CODEX_RULE = re.compile(r'\s*─{20,}\s*')
_CODEX_WARNING_ROW = re.compile(r'\s*⚠\s+\d+\s+warnings?\s+·\s+f2 to view\s*')


def _bold_codex_prompt(raw: str) -> bool:
    """Is this row's `›` the bold glyph Codex paints on its live composer?"""
    plain = strip_attrs(raw)
    if not plain.lstrip().startswith('›'):
        return False
    bold = False
    for match in _SGR.finditer(raw[:raw.index('›')]):
        for mode in _sgr_modes(match.group(1)):
            if mode in {'0', '', '22'}:
                bold = False
            elif mode == '1':
                bold = True
    return bold


def _codex_footerless_composer(lines) -> str | None:
    """The rule-framed composer when Codex has dropped its footer.

    A held prompt taller than the pane leaves Codex 0.177 no room for the
    model/shortcuts footer: the screen ends on the composer's lower grey rule.
    A crew startup prompt sat unsubmitted that way for an hour while
    `st agent input --show` printed NO-BOX, because the reader anchored only on
    the footer. Without it, require the whole frame instead: the last row is a
    rule, and the nearest bold `›` above it sits directly under another rule.
    A bare rule, or a prompt glyph without the upper rule, stays NO-BOX.

    The same frame can end on the "⚠ 1 warning · f2 to view" row under the
    lower rule, still with no model footer. A tend notice sat unsubmitted in
    that composer for hours while --show printed NO-BOX and tend could neither
    clear nor redeliver. Only that exact warning row may follow the rule.
    """
    while lines and _CODEX_WARNING_ROW.fullmatch(strip_attrs(lines[-1])):
        lines = lines[:-1]
    if not lines or not _CODEX_RULE.fullmatch(strip_attrs(lines[-1])):
        return None
    bottom = len(lines) - 1
    for start in range(bottom - 1, max(0, bottom - _CODEX_COMPOSER_ROWS - 1), -1):
        if not strip_attrs(lines[start]).lstrip().startswith('›'):
            continue
        if not (_bold_codex_prompt(lines[start])
                and _CODEX_RULE.fullmatch(strip_attrs(lines[start - 1]))):
            return None
        return '\n'.join(lines[start:codex_body_end(lines, start, len(lines))]).rstrip()
    return None


def codex_body_end(lines, start: int, footer: int) -> int:
    """End of the composer body: drop the frame rows between it and the footer.

    Codex 0.177.1 frames the composer with a full-width grey `────` rule
    above AND below. The slice ran from the prompt to the footer, so the
    lower rule came along as undimmed text and the bare placeholder
    "› Ask Codex to do anything" read as QUEUED: every Codex crew pane was
    refused by st go and inbox. Only TRAILING rule/blank rows are dropped,
    never interior ones, so a typed body containing a rule line still shows
    whatever follows it.
    """
    end = footer
    while end > start + 1:
        plain = strip_attrs(lines[end - 1])
        if plain.strip() and not _CODEX_RULE.fullmatch(plain):
            break
        end -= 1
    return end


def _separate_codex_frames(rows: list[str], first: int, second: int) -> bool:
    """Recognize completed frames without trusting a footer quoted in prose."""
    if not (_bold_codex_prompt(rows[first]) and _bold_codex_prompt(rows[second])):
        return False

    def shortcuts(end: int) -> bool:
        return (end >= 2 and '\x1b[' in rows[end - 2] and '\x1b[' in rows[end - 1]
                and re.fullmatch(r'\s*(?:GPT|gpt)-[\w.-]+\s*', strip_attrs(rows[end - 2]))
                and strip_attrs(rows[end - 1]).strip() == '? for shortcuts')

    if (shortcuts(second) and shortcuts(len(rows))
            and rows[second - 2:second] == rows[-2:]):
        return True
    # A historical queue preview can leave two identical empty composers
    # with transcript output between them. Require both dim placeholders
    # and the same immediately adjacent model/path footer.
    if second != len(rows) - 2 or rows[first:first + 2] != rows[second:]:
        return False
    prior = '\n'.join(rows[:first + 1])
    if _without_codex_queue(prior) == prior:
        return False
    typed, ghost = _split_dim(rows[first].split('›', 1)[1])
    return (not typed.strip() and ghost.strip() == 'Ask Codex to do anything'
            and bool(re.fullmatch(r'\s*(?:GPT|gpt)-[\w.-]+(?:\s+[\w-]+){0,3}'
                                  r'\s+·\s+(?:~/|/)\S+\s*', strip_attrs(rows[-1]))))


class ComposerRefusal(Enum):
    UNSTYLED = "prompt-style-absent"
    CONFLICT = "conflicting-cues"
    CLIPPED = "clipped-view"
    QUEUED = "queued"
    UNKNOWN = "unknown"


def conflicting_codex_prompts(lines: list[str]) -> bool:
    """Veto ambiguous input before either reader can adopt a continuation."""
    return _codex_prompt_conflict(lines) is not None


def _codex_prompt_conflict(lines: list[str]) -> ComposerRefusal | None:
    # Recovery can look 80 rows above a footer anywhere in the tail.
    # Scan that entire range even if the footer is displaced or invalid.
    limit = CODEX_CONFLICT_ROWS
    rows = lines[-limit:]
    # tmux captures only visible rows. Even a short capture can start in
    # the middle of a draft. A model footer requires a real live prompt,
    # never a bare fallback glyph or a dim transcript row.
    model_footer = any(
        re.match(r'\s*(?:GPT-|gpt-|codex\b)', strip_attrs(line))
        for line in rows[-_TAIL_LINES:])
    clipped_codex = len(lines) > limit and (
        model_footer or any('›' in line and strip_attrs(line).lstrip().startswith('›')
                            for line in lines))
    if not model_footer and rows:
        bottom = len(rows) - 1
        while bottom >= 0 and _CODEX_WARNING_ROW.fullmatch(strip_attrs(rows[bottom])):
            bottom -= 1
        if (bottom >= 0 and _CODEX_RULE.fullmatch(strip_attrs(rows[bottom]))
                and any(strip_attrs(line).lstrip().startswith(_PROMPT_GLYPHS)
                        for line in rows[-_TAIL_LINES:])
                and _codex_footerless_composer(rows) is None):
            return ComposerRefusal.CONFLICT
    history = False
    first = None
    for i, raw in enumerate(rows):
        row = strip_attrs(raw).lstrip()
        if not row.startswith(_PROMPT_GLYPHS):
            continue
        if clipped_codex:
            return ComposerRefusal.CLIPPED
        # The version banner starts with >_ and can precede a live prompt.
        if first is None and re.match(r">_\s+OpenAI Codex\b", row):
            continue
        if model_footer and not _bold_codex_prompt(raw):
            # Legacy inspection also accepts a nonempty, plain Codex row
            # with separate shortcut chrome. Never infer an empty prompt
            # from a bare continuation, even on a stripped capture.
            if not (row.startswith('›') and row[1:].strip() and '\x1b' not in raw
                    and any(strip_attrs(line).strip() == '? for shortcuts'
                            for line in rows[-_TAIL_LINES:])):
                return ComposerRefusal.CONFLICT
        # Codex also draws earlier user turns with a bold *dim* chevron.
        # Only discard a prefix of those rows when a bold, non-dim live
        # glyph follows. Never skip a continuation inside an active draft.
        if first is None and _bold_codex_prompt(raw):
            glyph = raw[:raw.index('›') + 1]
            if '›' in _split_dim(glyph)[1]:
                history = True
                continue
            history = False
        if history:
            return ComposerRefusal.CONFLICT
        if first is not None and not _separate_codex_frames(rows, first, i):
            return ComposerRefusal.CONFLICT
        if row.startswith('›'):
            first = i
    return ComposerRefusal.CONFLICT if history else None


def _wrapped_codex_body(lines: list[str]) -> list[str] | None:
    if len(lines) < 9 or not strip_attrs(lines[-9]).lstrip().startswith('›'):
        return None
    if not re.fullmatch(r'\s*(?:GPT|gpt)-\d[\w.-]*(?:\s+[\w-]+){0,3}'
                        r'\s+·\s+(?:~/|/)\S+\s*', strip_attrs(lines[-1])):
        return None
    return [strip_attrs(row).strip() for row in lines[-8:-1]]


def _wrapped_codex_observation(lines: list[str], body: list[str]) -> str | None:
    """Recognize only the nine-row layout just beyond the ordinary tail.

    Without a second chrome row, a footer quoted in output could look like a
    composer. Require the observed spacing and typed prompt, and never use
    this weaker frame as evidence for submitting or recovering a paste.
    """
    if not _bold_codex_prompt(lines[-9]):
        return None
    footer = lines[-1]
    # A reset or an escape appended to plain prose is not a styled model.
    if not re.match(r'\s*(?:\x1b\[[0-9;:]*m\s*)*\x1b\[(?:0;)*'
                    r'(?:1|2|3[0-7]|9[0-7]|38;5;\d+|38;2;\d+;\d+;\d+)m\s*(?:GPT|gpt)-',
                    footer):
        return None
    # Dim may already be active on the glyph and carry into the first word.
    typed, _ = _split_dim(lines[-9])
    if not typed.lstrip().removeprefix('›').strip():
        return None
    if [i for i, row in enumerate(body) if row] != [1, 2, 3, 5]:
        return None
    if any(_CODEX_RULE.fullmatch(row)
           or ' · ' in row or 'shortcuts' in row for row in body):
        return None
    return '\n'.join(lines[-9:-2])


def _trimmed_input_lines(screen: str) -> list[str]:
    lines = screen.splitlines()
    while lines and not strip_attrs(lines[-1]).strip():
        lines.pop()
    return lines


def _input_lines(screen, *, for_submission=False):
    lines = _trimmed_input_lines(screen)
    if conflicting_codex_prompts(lines):
        return None
    framed = codex_composer(screen)
    if framed is not None:
        return [framed]
    body = _wrapped_codex_body(lines)
    if body is not None and not for_submission:
        wrapped = _wrapped_codex_observation(lines, body)
        if wrapped is not None:
            return [wrapped]
    return lines[-_TAIL_LINES:]

# ABSENT is not EMPTY and UNKNOWN is not EMPTY. Three different not-a-queue
# answers, kept apart on purpose — collapsing "I did not see an input box",
# "the box was empty" and "the box had text I could not classify" into one
# value is the shape of the bug this predicate exists to close.
INPUT_EMPTY = "empty"              # box on screen, nothing in it
INPUT_QUEUED = "queued"            # box on screen, REAL unsubmitted text in it
INPUT_PLACEHOLDER = "placeholder"  # box on screen, dimmed suggestion, buffer empty
INPUT_UNKNOWN = "?"                # box on screen with text, attributes stripped
INPUT_ABSENT = "no-box"            # no prompt line in the tail — does not apply


def input_state(screen: str, *, for_submission: bool = False) -> str:
    """Placeholder or queued? Requires an ATTRIBUTE-CARRYING capture (`-e`).

    Answers ONLY about the input box. It deliberately never says "the agent is
    idle": input state and run state are different questions, and the whole
    placeholder incident is one being read as the other.

    On a stripped capture with text in the box this returns UNKNOWN, never a
    guess. That is the point. The caller that dispatches on UNKNOWN would be
    typing into a buffer whose contents it cannot see — which is what happened.

    TRAILING BLANK ROWS ARE DROPPED FIRST (aegis-ns56), attribute-aware because
    this is the one predicate that must keep the RAW lines (it reads the dim
    attribute). tmux pads captures to pane height; on real stranded panes the
    prompt line sat above SEVEN rows of padding, fell outside the raw 8-line
    window, and this returned ABSENT — which work_state reads as
    box-does-not-apply and falls through to IDLE. Twelve deliberately-typed,
    never-submitted commands (bd ready, dispatch verdicts, a relayed the operator
    decision) printed `idle` that way in one coordination session, each needing
    a hand pane-capture to even find.
    """
    lines = _input_lines(screen, for_submission=for_submission)
    if lines is None:
        return INPUT_UNKNOWN
    for raw in reversed(lines):
        plain = strip_attrs(raw).strip()
        if not plain or plain[0] not in _PROMPT_GLYPHS:
            continue
        # \xa0 (NBSP) is what the runtime actually puts after ❯; ordinary space
        # is what the older panes and the tests use. Both are the gutter.
        if plain[1:].strip("\xa0 \t\r\n"):
            after = raw[raw.find(plain[0]) + 1:]
            # No escapes at all on this line = attributes were stripped before we
            # got here, so the ABSENCE of dim proves nothing. Measured: a live
            # runtime always colours its own prompt glyph.
            if "\x1b" not in raw:
                return INPUT_UNKNOWN
            # UNDIMMED TEXT WINS (aegis-c6hli). This used to be `if _DIM in after:
            # return INPUT_PLACEHOLDER` — ANY dim run anywhere after the glyph
            # made the whole line a suggestion. On a line carrying BOTH typed
            # text and a dim tail that answers "placeholder", which work_state
            # reads as IDLE: a stranded or INJECTED line would hide behind a
            # suggestion, re-opening the exact hole aegis-apz9 closed.
            #
            # I could not prove the runtime never renders that mixed line —
            # inducing a suggestion on demand did not reproduce (measured
            # 2026-08-01: seeded history + a completed turn in an isolated pane
            # produced typed-with-no-dim and empty-with-dim, never both). So the
            # classifier is written not to DEPEND on that negative. Judging the
            # undimmed runs is identical to the old behaviour on every specimen
            # that does occur, and safe on the one I could not rule out.
            typed, ghost = _split_dim(after)
            if typed.strip("\xa0 \t\r\n"):
                return INPUT_QUEUED
            if ghost.strip("\xa0 \t\r\n"):
                return INPUT_PLACEHOLDER
            # Escapes present, glyph followed by something `plain` counted as
            # text, but neither run holds any: chrome only.
            return INPUT_EMPTY
        return INPUT_EMPTY
    return INPUT_ABSENT


def composer_refusal(screen: str, state: str) -> ComposerRefusal:
    """Explain a veto without projecting screen text or future state names."""
    if state == INPUT_QUEUED:
        return ComposerRefusal.QUEUED
    if state != INPUT_UNKNOWN:
        return ComposerRefusal.UNKNOWN
    # Only two paths return INPUT_UNKNOWN. After the frame veto, the other
    # is an unstyled prompt, even when unrelated rows have attributes.
    return _codex_prompt_conflict(_trimmed_input_lines(screen)) or ComposerRefusal.UNSTYLED


def input_evidence(screen: str) -> str:
    """The SGR run the verdict was made on, for a human to check.

    `st agent input --show` prints this next to the verdict because a verdict without
    its evidence is what got us here: a coordinator read plain `capture-pane -p`
    output, saw text in a box, and ran the stranded-input SOP on a suggestion.
    Returns the RAW prompt line (escapes intact, safe-rendered by the caller).
    """
    for raw in reversed(_input_lines(screen) or []):
        plain = strip_attrs(raw).strip()
        if plain and plain[0] in _PROMPT_GLYPHS:
            return raw
    return ""


# --- the dispatcher's question: who is FREE? --------------------

# The five answers, as printed. `?` is a first-class value, not a rounding of
# idle: "I could not tell" and "nobody is working" are different facts, and the
# whole cost of collapsing them is on record in this file (context_high, which
# reported False for every real pane and looked fine doing it).
#
# QUEUED joined them for the same reason (aegis-x6xh): a pane whose UI is up,
# whose spinner is gone, and whose input box holds unsubmitted text is NOT idle.
# It is the aegis-16e stall shape — and it used to print `idle` and land on the
# free list, where the next send-keys would concatenate onto the stuck text.
#
# WAITING joined them for the aegis-qxc2 measurement: 7 of 10 workers were sitting
# on blocking option-pickers SIMULTANEOUSLY, and every one printed `?`. That was
# honest — the ready UI is displaced by the picker, so `ui_up` is False and UNSURE
# is the correct answer to the question being asked. It was also useless: "I could
# not tell" and "this agent is stopped dead waiting for a person to answer it" are
# different facts, and the coordinator can only act on the second. Folding the
# actionable one into the unknown is the same collapse this file already carries
# three scars from (context_high, placeholder-vs-queued, None-is-not-zero).
BUSY, IDLE, WEDGED, UNSURE, QUEUED = "busy", "idle", "wedged", "?", "queued"
WAITING = "waiting"           # a picker is up and BLOCKING — needs a person, not a nudge
SATURATED = "saturated"       # PAST THE 400k CYCLE THRESHOLD — looks free, is a
                              # wall (aegis-h562). 400k is a CYCLE point, not the
                              # ~1M context limit: past it, an agent must
                              # checkpoint its state to its bead and /clear before
                              # taking a new task. Naming it "% of limit" was a lie
                              # (the operator's correction) — 400k is not the ceiling.
AUTH_DEAD = "auth-dead"       # the runtime's LOGIN EXPIRED (aegis-arma). The UI is
                              # up, the box is empty, and every API call fails —
                              # measured 2026-07-22: an operator re-login left all
                              # 9 crew like this, and every one printed `idle`, so
                              # feed_check counted them feedable and tend prompted
                              # into the dead panes. Not idle: BROKEN. The remedy
                              # is a relaunch (`st fleet tend --reauth`) after the
                              # operator re-logs in — /login in the pane is an
                              # interactive browser OAuth flow nothing can drive.
LIMITED = "limited"           # the runtime's MODEL IS OUT OF USAGE BUDGET. The UI
                              # is up, the box is empty, and every call fails
                              # until the window resets. The same observable shape
                              # as auth-dead and a DIFFERENT fault, which is why
                              # it is a separate verdict: an expired login waits
                              # for a human, a usage limit waits for a clock — and
                              # unlike either, it can be cleared immediately by
                              # running the same agent on a different model. A
                              # roster that printed `idle` here would put a pane
                              # that cannot make a single call back on the free
                              # list, which is exactly what auth-dead cost the
                              # fleet before it had a name.


def codex_queue_footer(screen: str) -> bool:
    # A tall composer/queue can hide Working while Codex still advertises Tab
    # below its model footer. Body/transcript mentions do not count.
    rows = [row.strip() for row in strip_attrs(screen).splitlines()
            if row.strip()]
    return (len(rows) >= 3 and rows[-1] == "tab to queue message"
            and " · " in rows[-2]
            and any(row.startswith("›") for row in rows[:-2]))


def work_state(screen: str, ui_up: bool, awaiting: bool = False,
               limit_k: float = None, auth_dead: bool = False,
               limited: bool = False) -> str:
    """Is this agent WORKING right now? The verdict `st crew` never asked for.

    The predicates already existed — dispatch.py has refused sends into busy
    panes since #1 — but only the dispatcher ever consulted them, and only for
    one agent at a time. So an administrator planning a round had to run `st agent log`
    per agent and eyeball "Envisioning…" against an empty prompt (measured,
    sattler 2026-07-19, feeding five workers on a handoff's word). This is the
    same judgement, exposed as a value that can be printed for a whole roster.

    `ui_up` is the RUNTIME's answer to "is your UI on this screen" — passed in,
    not computed here, so triage stays runtime-blind (a second runtime has its own
    ready markers). It is what separates idle from unsure: a bare shell, a crashed
    runtime and a first-run consent prompt all show no in-flight marker, and NONE
    of them is an agent waiting for work. Without this check, "the pane is up and
    quiet" would print `idle` for a pane with nothing running in it at all —
    a dispatch target that would swallow the send into a shell.

    DELIBERATELY NOT is_live(): that also fails on DEAD_MARKERS, one of which is
    "Traceback". Agents print tracebacks constantly (running a failing test prints
    one), so keying free-ness on it would mark a genuinely free agent unsure right
    after it did its job — the wedged-marker mistake above, which cost a healthy agent a
    RESTART verdict, repeated one column over. Only the POSITIVE ready signal is
    consulted here.
    """
    from .runtime import safeguard_blocked
    if safeguard_blocked(None, strip_attrs(screen)):
        return "safeguard-blocked"
    if looks_wedged(screen):
        return WEDGED
    if mid_flight(screen) or codex_queue_footer(screen):
        return BUSY
    # AUTH-DEAD next (aegis-arma): `auth_dead` is the RUNTIME's answer, passed in
    # exactly like `ui_up` and `awaiting` — the login banner is runtime chrome and
    # this module knows no runtime's markers. After mid_flight on purpose (a pane
    # genuinely computing is busy; an auth-dead one cannot compute, so a spinner
    # means auth is fine), and BEFORE everything else: an auth-dead agent's picker,
    # empty box or saturation footer are all facts about a session that cannot make
    # an API call, and reporting any of them instead sends the coordinator to
    # answer a question or drive a cycle in a pane where nothing can run. Measured:
    # all 9 crew read `idle` through an entire login expiry, and tend's cycle
    # driver prompted a saturated auth-dead pane over and over — every prompt
    # failed with the same banner it could not see.
    if auth_dead:
        return AUTH_DEAD
    # OUT OF USAGE BUDGET, immediately after auth-dead and for the same reason it
    # sits where it does: a pane that cannot make an API call must not report any
    # of the things it would report if it could. Its empty box, its picker and
    # its saturation footer are all facts about a session that is not going to
    # run, and printing one of those instead sends a coordinator to drive a cycle
    # or answer a question in a pane where nothing can happen.
    #
    # AFTER mid_flight, deliberately, and this is the one place the argument is
    # weaker than auth-dead's. A limited session may legitimately sit on a
    # spinner waiting for its window to reset, so `busy` can mask `limited` for
    # as long as that spinner runs. That is the conservative direction and it was
    # chosen on purpose: the cost is a late verdict, while the other ordering
    # risks calling a genuinely computing agent limited on the strength of a
    # banner still on screen from before. The moment the spinner stops, the
    # banner in the tail answers.
    if limited:
        return LIMITED
    # AFTER mid_flight on purpose. A pane that is genuinely computing is BUSY even
    # if a picker's chrome is somewhere on it, and this ordering means the new
    # verdict can only ever convert a `?` — it cannot take an agent that used to
    # read busy and start calling it stalled. Additive by construction.
    #
    # `awaiting` is the RUNTIME's answer, passed in exactly like `ui_up`, because
    # picker chrome is runtime-specific and this module knows no runtime's markers.
    if awaiting:
        return WAITING
    if not ui_up:
        return UNSURE
    # The UI is up and nothing is in flight. That is NOT enough to say idle
    # (aegis-x6xh): ask the input box, and believe it when it says it does not
    # know. Pass this function a capture taken WITH attributes or UNKNOWN is
    # the honest answer for every pane whose box has text in it.
    ins = input_state(screen)
    if ins == INPUT_QUEUED:
        return QUEUED
    if ins == INPUT_UNKNOWN:
        return UNSURE
    # The pane is up, quiet, and its box is empty — which reads as IDLE, the free
    # list, the next dispatch target. But an agent PAST the 400k cycle threshold
    # is not free: it must checkpoint + /clear before more work, so it is a wall
    # (aegis-h562). Three agents sat here past the threshold (687k/562k/524k) for
    # fifteen hours, printed `idle`, and had work piled on that they could not
    # hold. The number was already on the pane ("/clear to save 687.8k tokens")
    # and already read by context_tokens_k; the tier just never asked whether it
    # was past the line. SATURATED converts what would be IDLE — it never takes an
    # agent that reads busy/queued/waiting, so like every state above it, additive.
    #
    # ONLY detectable here, and that is honest, not a gap: while a turn is in
    # flight the runtime replaces the "/clear to save" footer with the spinner, so
    # context_tokens_k returns None and a BUSY agent's depth is genuinely
    # unreadable from the pane. We do not guess it — a busy agent past the
    # threshold reads busy, and the number becomes available the moment it idles.
    threshold = CYCLE_THRESHOLD_K if limit_k is None else limit_k
    tokens = context_tokens_k(screen)
    if tokens is not None and tokens >= threshold:
        return SATURATED
    return IDLE


CTX_HINT = re.compile(r"/clear to save ([0-9.]+)k tokens")
CONTEXT_HIGH_TOKENS_K = 400.0
# The CYCLE THRESHOLD (the operator, aegis-h562): past this many k tokens, an agent must
# checkpoint state to its bead and /clear BEFORE taking a new task. It is NOT the
# context limit (~1M) — it is the point at which cycling is cheaper than carrying
# on, so displaying depth as "% of limit" against 400k was a lie and was removed.
CYCLE_THRESHOLD_K = 400.0
# THE PRE-HANDOFF LINE (aegis-902vnu, the operator 2026-09-03: "you should be handing
# off before compaction same with all st agents"). One step BELOW the cycle line,
# and it exists for the harness that has no PreCompact hook.
#
# Claude Code fires a PreCompact hook at the true boundary, so a Claude agent's
# checkpoint is written by shantytown.precompact whatever its depth. CODEX HAS NO
# SUCH EVENT. Its only warning is this sweep, and a nudge that arrives AT the
# cycle line arrives when the agent is already being told to stop — which is one
# step too late to write anything considered.
#
# 320k = 80% of the cycle line. The margin is a JUDGEMENT, not a measurement, and
# it is deliberately labelled as one: codex's own compaction threshold has never
# been measured on this fleet (that is why compaction.jsonl exists). What is
# measured is the Claude side — `window - min(maxOut, 20000) - 13000`, so ~967k
# on a 1M window and ~167k on a 200k one. Note the second number: it is BELOW
# both st lines, so on a small-window model the harness compacts before st says
# anything at all. Set this from the log once codex has produced points; do not
# harden the guess into a fact in the meantime.
PRE_CYCLE_THRESHOLD_K = 320.0


def context_tokens_k(screen: str) -> float | None:
    """Claude Code's OWN context accounting, read off the pane.

    It offers "/clear to save 737.6k tokens" when context is worth clearing, and
    it reports the number. Returns None = UNKNOWN, never "low": while a turn is
    in flight the spinner replaces that footer. Callers must not read None as a
    green light — which is fine here, because mid_flight is checked first.
    """
    m = CTX_HINT.search(strip_attrs(screen))
    return float(m.group(1)) if m else None


def saturated(screen: str, limit_k: float = CYCLE_THRESHOLD_K) -> bool:
    """Is this agent PAST THE CYCLE THRESHOLD? (aegis-h562)

    Named for the DECISION it drives: past 400k the agent must checkpoint state to
    its bead and /clear before taking a new task — unconditional on relatedness
    (the operator's rule). It is NOT a claim about the ~1M context limit. A deep agent
    does not just go slow: it loses earlier context, re-derives settled decisions,
    and misses constraints stated hundreds of thousands of tokens ago. Piling on
    produces worse output, not merely later output — so cycle first.

    None (footer not showing — a turn in flight) is NOT saturated: unknown is not
    over-limit, and mid_flight is judged first anyway.
    """
    tokens = context_tokens_k(screen)
    return tokens is not None and tokens >= limit_k


def context_high(screen: str, limit_k: float = CONTEXT_HIGH_TOKENS_K) -> bool:
    """Is this pane carrying enough context to be worth clearing?

    WAS: `len(screen.splitlines()) > 400` — screen length as a proxy. The proxy
    was honestly labelled, and it was still STRUCTURALLY INCAPABLE OF FIRING.
    Tmux.capture() runs `capture-pane -p` with no -S, so it returns the VISIBLE
    pane only: 24 lines on this fleet. 24 > 400 is never true. The CLEAR branch
    could only ever fire in a unit test that synthesised a 500-line screen — in
    production it was dead code, and `triage` was a nudge/refuse coin with a
    third face painted on.
    MEASURED on a live fleet: one agent carried 737.6k tokens — the textbook
    CLEAR case — and triage returned NUDGE. Every real pane returned
    context_high=False, always, for any input.
    This is the dead-branch class exactly ("a check incapable of one of its
    outcomes, and every one LOOKED FINE"), sitting in the file written to
    encode that lesson. The proxy was not too crude; it was measuring a
    different thing than the one it was named for.
    NOW: ask the runtime. Claude Code already counts the tokens and prints them.
    Verified to fire on real panes: 737.6k, 694.3k and 436.9k tokens.
    """
    tokens = context_tokens_k(screen)
    return tokens is not None and tokens >= limit_k


def unrelated(screen: str, new_work: str, threshold: float = 0.15) -> bool:
    """Keyword overlap. Crude and visible. Tune against real dispatches."""
    a = {w.lower() for w in new_work.split() if len(w) > 3}
    if not a:
        return False
    b = {w.lower() for w in screen.split() if len(w) > 3}
    return (len(a & b) / len(a)) < threshold


def triage(panes, target: str, new_work: str) -> Decision:
    """Order matters: cheapest and most certain checks first."""
    if not panes.exists(target):
        return Decision(Action.RESTART, "no session",
                        {"pane": target, "exists": False})

    # WITH attributes (aegis-x6xh): dim is the only thing separating a
    # placeholder suggestion from queued-unsubmitted text, and `-p` alone drops
    # it. Every other predicate here strips internally, so this one capture
    # serves both views of the SAME instant.
    screen = panes.capture(target, attrs=True)
    from .runtime import safeguard_blocked
    if safeguard_blocked(None, strip_attrs(screen)):
        return Decision(Action.REFUSE, "safeguard-blocked: administrator review required",
                        {"pane": target})
    lines = len(screen.splitlines())
    # Shell count is evidence of custody, not pane busyness (aegis-gib7).
    # The prompt/spinner/input checks decide whether dispatch is safe.
    shells = running_shells(screen)

    # Report each marker from the same window its predicate judged on.
    # Searching the whole screen here would let the Decision name a marker that
    # is not the one that fired, which is an inspectable decision that lies.
    if looks_wedged(screen):
        return Decision(Action.RESTART, "wedged",
                        {"pane": target, "shells": shells,
                         "marker": next(m for m in WEDGED_MARKERS if m in _tail(screen))})

    if mid_flight(screen):
        # Busy chrome can extend above the tail; using the shorter window here
        # raises StopIteration instead of returning the refusal it just proved.
        return Decision(Action.REFUSE, "in-flight work",
                        {"pane": target, "shells": shells,
                         "marker": next(m for m in INFLIGHT_MARKERS if m in _chrome(screen))})

    # The input box, BEFORE any nudge/clear decision (aegis-x6xh). send-keys
    # does not replace a pane's input buffer, it APPENDS to it — so sending into
    # a box that already holds text produces one concatenated line that is
    # neither message. REFUSE covers both the fact and the doubt:
    #   queued  — there is real unsubmitted text in there (a live aegis-16e
    #             stall, or a human mid-sentence). Either way, not ours to type
    #             over, and "un-stalling" it by hand is the defect, not the fix.
    #   unknown — the box has text and the capture carried no attributes, so
    #             placeholder and queued are the same bytes. Dispatching here is
    #             typing into a buffer we cannot see. REFUSE names the ambiguity
    #             instead of resolving it in whichever direction looks calmer.
    ins = input_state(screen)
    if ins in (INPUT_QUEUED, INPUT_UNKNOWN):
        return Decision(
            Action.REFUSE,
            "unsubmitted text in the input buffer" if ins == INPUT_QUEUED
            else "cannot tell a placeholder from queued input (no attributes)",
            {"pane": target, "input": ins,
             "attrs": "\x1b" in screen})

    # context_k is the number the operator needs to audit a CLEAR. Record it
    # even when it is None ("unknown" — the pane was not offering a hint), so a
    # NUDGE never silently means "I couldn't see".
    tokens = context_tokens_k(screen)
    hi = context_high(screen)
    # PAST THE CYCLE THRESHOLD -> CYCLE FIRST (the operator's rule, aegis-h562).
    # UNCONDITIONAL on relatedness: past 400k, more work degrades the agent whether
    # or not it overlaps what it was doing, so there is no relatedness gate — an
    # earlier build gated on `unrelated` and a 687k agent handed RELATED work
    # slipped through as `healthy NUDGE`, which is how three agents stayed past the
    # threshold for fifteen hours. The remedy is CHECKPOINT-BEFORE-CLEAR: write
    # state to the bead FIRST, THEN /clear, THEN take the task — an auto-clear
    # would lose whatever was not saved, so the tier refuses and NAMES the remedy,
    # it does not perform it. `context_k` is the raw depth; there is deliberately
    # NO "% of limit" — 400k is a cycle point, not the ceiling, and framing depth
    # as a fraction of it was a lie.
    if tokens is not None and tokens >= CYCLE_THRESHOLD_K:
        return Decision(
            Action.CLEAR,
            "past the 400k cycle threshold — checkpoint, then cycle",
            {"pane": target, "context_k": tokens, "shells": shells,
             "cycle_threshold_k": CYCLE_THRESHOLD_K,
             # aegis-x6yoq: names `st agent cycle --self`, never /clear. /clear drops
             # bypass and returns the agent undispatchable, so prescribing it here
             # made the remedy need its own remedy.
             "remedy": "checkpoint to the item, THEN `st agent cycle --self "
                       "--checkpoint-file <notes>`, THEN take the task. Do NOT "
                       "/clear. tend cycles it at an idle turn only once it has "
                       "checkpointed to its plate item — an unsaved "
                       "checkpoint is the one thing a cycle destroys. Unconditional "
                       "on relatedness: past 400k, cycle before more work."})

    return Decision(Action.NUDGE, "healthy",
                    {"pane": target, "context_k": tokens, "shells": shells,
                     "screen_lines": lines, "context_high": hi})
