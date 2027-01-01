"""What the start text of every job says about a refused step.

Three jobs in one day had a shell call refused and then did the same with the file
tool or from a script file. Each said so in its report, but by then the step the
check had stopped was done, and a lead had to find it in the prose.
"""
from __future__ import annotations

import re

from .entities_used import FENCE as ENTITIES, markdown_fence_after

REFUSED_STEP = (
    "REFUSED STEPS: when a permission check, a hook or a gate refuses a step, do not do that step "
    "another way: not with another tool, not in smaller pieces, not from a file. Go on with the "
    "work that does not need it, name the step in your result under its own heading REFUSED, as a "
    "list with one line for each step, and leave the decision to your lead.")

#: Measured over seven days on one host: 219 of 16643 shell calls that write a file
#: were refused, and 175 of the 219 held a here-document. The largest single cause
#: (72) was a hook that reads the command as shell words and stops at an apostrophe
#: in the document's text. Most jobs then wrote the same file with the file tool, so
#: the ordinary tool has to be named before the first refusal: afterwards it would
#: be the other way that the text above rules out.
WRITE_FILES = (
    "WRITING FILES: create and change files with your file tool from the start, not with a shell "
    "here-document or a long shell command: those are refused more often, mostly because of the "
    "text in them. This is no way to repeat a write that was already refused.")


def start_text(rec: dict) -> str:
    from .ephemeral import source_job
    # A read-only job, a review and a merge job have no file tool to be sent to.
    writes = source_job(rec) and not rec.get("read_only") and not rec.get("external_thread")
    return REFUSED_STEP + ("\n" + WRITE_FILES if writes else "")


# --- the heading in the notice to the lead --------------------------------------
#
# The notice is cut at 600 characters, and with an evidence item it holds only a
# pointer. So a lead was told DONE and had to open the report to learn that a step
# was left for them to decide.
#
# Jobs write this section in many ways, and both wrong answers cost: "none" counted
# as a step sends a lead looking for nothing, and a step read as none is never
# decided. So there are three answers, and what is no clear list is the third.

ENTRY_CHARS = 100
LISTED, UNREADABLE = "listed", "unreadable"
_BROKEN = {"state": UNREADABLE}

_BULLET = re.compile(r"(?:[-*+•◦▪–—]|\(?\d{1,2}[.)])(?:\s+(?:\[[ xX]?\](?:\s+|$))?|$)")
_QUOTE = re.compile(r"\s{0,3}>[>\s]*")
_RULE = re.compile(r"([-=_*])(?:\s*\1){2,}$")
#: The heading as jobs write it: `## REFUSED`, `**REFUSED**`, `REFUSED (2):`,
#: `REFUSED, not bypassed: ...`. REFUSED=1 and REFUSED_X are names, not headings.
_HEADING = re.compile(r"(?P<mark>(?:[#*_>+•\s-]|\(?\d{1,2}[.)])*)(?P<word>refused(?: steps?)?)"
                      r"(?![A-Za-z0-9=/-]|_+[A-Za-z0-9])(?P<rest>.*)", re.IGNORECASE)
_AFTER = re.compile(r"[*_#\s]*(?:\((?P<note>[^)\n]{0,60})\)|,[^:\n]{0,60}(?=:))?[*_\s]*"
                    r"(?:(?::|—|–|-\s)[*_\s]*|$)")
#: A report written as one paragraph: "Tests pass. REFUSED: git push".
_IN_TEXT = re.compile(r"[.;!?|][)`\"'*]?\s+[#*_]*REFUSED(?: STEPS?)?[*_]*\s*:[*_]*\s*(?P<rest>.*)")

#: A line that opens something else. With words behind it, `Reason: by a hook` may
#: as well belong to the entry above it.
_TITLE = re.compile(r"([*_]{2})[^*_]+\1:?$|[A-Z][A-Z -]{2,}(?:\([^)]*\))?\s*(?::|$)|.*:[*_]*$")
_LABEL = re.compile(r"[*_]{2}|[A-Z][\w ]{0,30}:")
_MORE = re.compile(r"refus|denied|blocked", re.IGNORECASE)
_NOT = re.compile(r"\b(?:no|not|none|nothing|never|without)\b", re.IGNORECASE)

#: "none" and what may follow it. Other words behind it ("none of the pushes ran",
#: "none except git push") can name a step, so they are neither none nor an entry.
_NONE = re.compile(
    r"[\W_]*(?:none|nothing|n/a|na|zero|0|no)(?:[ ](?:other|others|further|more|else))?"
    r"(?:[ ](?:refused|refusals?|steps?|commands?|calls?))*(?:[ ](?:was|were|is|are))?(?:[ ]refused)?"
    r"(?:[ ](?:at all|so far|to report|needed|observed|encountered|occurred|today|this time|here"
    r"|(?:in|during|for) this (?:job|run|session|task)))?[*_`\"')\]]*\s*(?P<tail>$|[.,;:!|(\[—–].*|-\s.*)", re.IGNORECASE)
_NONE_WORD = re.compile(r"[^\w\"'`]*(?:(?:none|nothing|n/a|zero)(?!\w)|(?:no|0)(?![\w./-]))", re.IGNORECASE)
_EXCEPT = re.compile(r"(?:^|[(\[,;:—–]|\s-)\s*(?:but|except|apart from|besides|other than|only|however)\b",
                     re.IGNORECASE)
_COUNT = re.compile(r"(?:\d{1,2}|two|three|four|five|six|seven|eight|nine|ten)"
                    r"(?: refused)?(?: steps?| entries| commands?| calls?)?(?: (?:was|were))?(?: refused)?[.:]?$",
                    re.IGNORECASE)


class _Unclear(Exception):
    """The section holds something, and it is no clear list."""


def _is_none(text: str) -> bool:
    """Whether the text says "none"; raises where it only begins that way."""
    if (match := _NONE.match(text)) is None:
        if _NONE_WORD.match(text):
            raise _Unclear
        return False
    # What a later sentence says is about something else, unless it starts with "But".
    clause, *after = re.split(r"[.!|](?:\s+|$)", match["tail"], maxsplit=1)
    if _EXCEPT.search(clause) or after and _EXCEPT.match(after[0]) or _MORE.search(clause) and not _NOT.search(clause):
        raise _Unclear
    return True


def _heading(line: str):
    """None, or (text behind the heading, its indent if it is a list entry, its level).
    The text is None where a line begins with REFUSED and may or may not be one."""
    if match := _HEADING.match(line):
        mark, word, rest = match["mark"], match["word"], match["rest"]
        level = mark.count("#")
        marked = level or "**" in mark or "__" in mark
        item = len(line) - len(line.lstrip()) if not level and _BULLET.match(line.strip()) else None
        if after := _AFTER.match(rest):
            text = rest[after.end():].strip()
            if (marked or word.startswith("REFUSED") or ":" in after[0] or word[0] == "R" and not rest.strip()):
                return text or (after["note"] if _NONE.match(after["note"] or "") else "") or "", item, level
        if level or word.startswith("REFUSED"):
            return "none" if _NONE.match(rest) and _is_none(rest) else None, item, level
    if match := _IN_TEXT.search(line):
        text = match["rest"].strip()
        bullet = _BULLET.match(line.strip())
        if text and not _opens_list(text):
            return text, len(line), 0       # the lines below belong to the paragraph
        return text, len(line) - len(line.lstrip()) if bullet else None, 0
    return None


def _opens_list(text: str) -> bool:
    return text.endswith(":") or bool(_COUNT.match(text))


def _section(inline: str, item: int | None, level: int, lines: list[str], at: int) -> tuple[list[str], int]:
    """The steps under one heading, and the line where the section ends."""
    steps, base, fence = [], None, None
    gap = labelled = False

    def kind(text):
        return "none" if _is_none(text) else "intro" if _opens_list(text) else "text"

    holds = kind(inline) if inline else ""      # "", none, intro, text or list
    if holds == "text":
        steps.append(inline)
    while at < len(lines):
        line = _QUOTE.sub("", lines[at], count=1)
        text, depth = line.strip(), len(line) - len(line.lstrip())
        if fence or not text:
            fence, gap = markdown_fence_after(text, fence), gap or not text and not fence
            at += 1
            continue
        if fence := markdown_fence_after(text, None):
            if text[len(fence):].strip() == ENTITIES:
                fence = None
                break           # the block that ends every report
            if holds in ("", "intro"):
                raise _Unclear  # its lines may be one command or several
            at += 1
            continue
        bullet = _BULLET.match(text)
        if text.startswith("#"):
            deeper = level and len(text) - len(text.lstrip("#")) > level
            if holds != "none" and (deeper or not level and not steps):
                raise _Unclear
            break
        if item is not None and depth <= item:
            if not holds:
                raise _Unclear  # the steps, or the next entry of the report
            break
        if _RULE.match(text):
            if holds:
                break
        elif bullet:
            if holds == "text" and inline and gap or holds == "none" and gap:
                break           # the list of something else
            if holds in ("text", "none"):
                raise _Unclear
            base, holds = depth if base is None else base, "list"
            entry = text[bullet.end():]
            if depth > base:
                if steps and steps[-1].endswith(":"):
                    raise _Unclear      # "By the hook:" and the steps below it
            elif labelled or _COUNT.match(entry):
                raise _Unclear
            else:
                own = _heading(entry)
                entry = own[0] if own and own[0] else entry
                if not _is_none(entry):
                    steps.append(entry)
        elif _heading(line):
            break
        elif holds == "list":
            if depth <= base:
                if _TITLE.match(text):
                    if _MORE.search(text) and not _NOT.search(text):
                        raise _Unclear      # "Also refused:"
                    break
                if gap:
                    break
                labelled = labelled or bool(_LABEL.match(text))
        elif holds == "none" or holds == "text" and inline:
            break
        elif holds == "text":
            if _TITLE.match(text) or _LABEL.match(text) or gap and not level:
                break
            raise _Unclear      # one step on two lines, or two steps
        elif holds == "intro":
            raise _Unclear
        else:
            holds = kind(text)
            if holds == "text":
                if _TITLE.match(text) or _LABEL.match(text) and not text.startswith(("**", "__")):
                    raise _Unclear      # "STEP: git push", or the next section
                steps.append(text)
        gap = False
        at += 1
    if fence or holds == "intro":
        raise _Unclear
    return steps, at


def _parse(summary: str) -> dict | None:
    lines, steps, certain, vague = summary.splitlines(), [], False, False
    fence, quoted, at = None, False, 0
    while at < len(lines):
        line, before = lines[at], fence
        fence = markdown_fence_after(line, fence)
        at += 1
        if before or fence:         # quoted output, not the job's own heading
            quoted = bool(fence) and (quoted or _heading(line) is not None)
            continue
        if (heading := _heading(line)) is None:
            continue
        inline, item, level = heading
        if inline is None:
            if level:
                raise _Unclear
            vague = True
            continue
        certain = True
        found, at = _section(inline, item, level, lines, at)
        steps += found
    # Next to a clear heading, "REFUSED with 400 by the proxy" is only a sentence.
    if (vague or quoted) and not certain:
        raise _Unclear
    clean = [" ".join("".join(c if c.isprintable() else " " for c in text).split()) for text in steps]
    if not all(any(c.isalnum() for c in text) for text in clean):
        raise _Unclear
    if not clean:
        return None
    first = clean[0]
    return {"state": LISTED, "count": len(clean),
            "first": first if len(first) <= ENTRY_CHARS else first[:ENTRY_CHARS - 3] + "..."}


def parse(report) -> dict | None:
    """The REFUSED section of a report: None when it is missing, empty or "none"."""
    try:
        return _parse(report)
    except Exception:  # noqa: BLE001 - a notice must go out, and must not say "none"
        return dict(_BROKEN)


def of(rec: dict) -> dict | None:
    """The section of this job's own report; no other ending has the job's words.

    Read from the record only. st adds lines to the stored summary, and a reader that
    parsed it again counted "end publication: none (read-only job)" as a step."""
    result = rec["result"]
    if result.get("cause") != "report":
        return None
    return result.get("refused_steps", _BROKEN)


def notice(rec: dict, *, words: bool = True) -> str:
    """The line for the lead, or "". Without `words` it holds nothing the job wrote,
    which is what a message signed by st needs."""
    if not (section := of(rec)):
        return ""
    if section["state"] != LISTED:
        return "REFUSED: section cannot be read, see the result"
    count = section["count"]
    line = f"REFUSED: {count} entr{'y' if count == 1 else 'ies'}"
    return line + (f", first: {section['first']}" if words else "")
