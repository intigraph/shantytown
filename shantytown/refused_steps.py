"""What the start text of every job says about a refused step.

Three jobs in one day had a shell call refused and then did the same with the file
tool or from a script file. Each said so in its report, but by then the step the
check had stopped was done, and a lead had to find it in the prose.
"""
from __future__ import annotations

import re

from .entities_used import markdown_fence_after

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

ENTRY_CHARS = 100
LISTED, UNREADABLE = "listed", "unreadable"

_BULLET = re.compile(r"(?:[-*+•]|\(?\d{1,2}[.)])(?:\s+|$)")
#: The heading as jobs write it: `## REFUSED`, `**REFUSED**`, `REFUSED (2):`,
#: `REFUSED, not bypassed: ...`. REFUSED=1 and REFUSED_X are names, not headings.
_HEADING = re.compile(r"(?P<mark>(?:[#*_>+•\s-]|\(?\d{1,2}[.)])*)(?P<word>refused(?: steps?)?)"
                      r"(?![A-Za-z0-9=/-]|_+[A-Za-z0-9])(?P<rest>.*)", re.IGNORECASE)
_AFTER = re.compile(r"[*_#\s]*(?:\([^)\n]{0,60}\)|,[^:\n]{0,60}(?=:))?[*_\s]*(?:(?::|—|–|-\s)[*_\s]*|$)")
#: A report written as one paragraph: "Tests pass. REFUSED: git push".
_IN_TEXT = re.compile(r"[.;!?|][)`\"'*]?\s+[#*_]*REFUSED(?: STEPS?)?[*_]*\s*:[*_]*\s*(?P<rest>.*)")
_NEXT = re.compile(r"#|[*_]{2}[^*_]+[*_]{2}:?$|[A-Z][A-Z -]{2,}(?:\([^)]*\))?\s*(?::|$)")
_LABEL = re.compile(r"[*_]{2}|[A-Z][\w ]{0,30}:|.*:$")
_NONE = re.compile(r"[*_`]*(?:none|nothing|n/?a|no(?: refused)? steps?)(?: (?:was|were))?(?: refused)?[*_`]*"
                   r"\s*(?:$|[.!|](?:\s|$))", re.IGNORECASE)


def _heading(line: str):
    """None, or (text behind the heading, is the heading itself a list entry).
    The text is None where a line begins with REFUSED and may or may not be one."""
    if match := _HEADING.match(line):
        rest, marked = match["rest"], "#" in match["mark"] or "**" in match["mark"] or "__" in match["mark"]
        listed = bool(_BULLET.match(line.strip())) and not marked
        sure = marked or match["word"].startswith("REFUSED")
        if (after := _AFTER.match(rest)) and (sure or rest.startswith(":")):
            return rest[after.end():].strip(), listed
        if match["word"].startswith("REFUSED"):
            return ("none" if _NONE.match(rest.strip()) else None), listed
    if match := _IN_TEXT.search(line):
        return match["rest"].strip(), True
    return None


def _entries(inline: str, listed: bool, indent: int, lines: list[str]) -> list[str]:
    """What stands under one heading, one text for each step."""
    if _NONE.match(inline):
        return []
    found = [inline] if inline and not inline.endswith(":") else []
    bullets, gap = None, False
    for line in lines:
        text, depth = line.strip(), len(line) - len(line.lstrip())
        if not text:
            gap = True
            continue
        bullet = _BULLET.match(text)
        if listed and depth <= indent or _NEXT.match(text) or _heading(line) or gap and found and not bullet:
            break
        if text.startswith(("```", "~~~")):
            # Its lines may be one command or several.
            return found or [""]
        if bullet:
            if gap and found and bullets is None:
                break       # the list of something else
            bullets = depth if bullets is None else bullets
            if depth <= bullets:
                found.append(text[bullet.end():])
        elif bullets is not None:
            if depth <= bullets and _LABEL.match(text):
                break       # "Tests:" with a list of its own; else a wrapped entry
        else:
            if inline or _NONE.match(text) or found and text.startswith(("**", "__")):
                break
            found.append(text)
    return [text for text in found if not _NONE.match(text)]


def _parse(summary: str) -> dict | None:
    lines, entries, certain, unsure = summary.splitlines(), [], False, False
    fence, quoted = None, False
    for index, line in enumerate(lines):
        before, fence = fence, markdown_fence_after(line, fence)
        if before or fence:         # quoted output, not the job's own heading
            quoted = bool(fence) and (quoted or _heading(line) is not None)
            continue
        if (heading := _heading(line)) is None:
            continue
        if heading[0] is None:
            unsure = True
            continue
        certain = True
        entries += _entries(*heading, len(line) - len(line.lstrip()), lines[index + 1:])
    clean = [" ".join("".join(c if c.isprintable() else " " for c in text).split()) for text in entries]
    named = [text for text in clean if any(c.isalnum() for c in text)]
    # Next to a clear heading, "REFUSED with 400 by the proxy" is only a sentence.
    if (unsure or quoted) and not certain or len(named) < len(clean):
        return {"state": UNREADABLE}
    if not named:
        return None
    first = named[0]
    return {"state": LISTED, "count": len(named),
            "first": first if len(first) <= ENTRY_CHARS else first[:ENTRY_CHARS - 3] + "..."}


def parse(summary) -> dict | None:
    """The REFUSED section of a report: None when it is missing, empty or "none"."""
    try:
        return _parse(summary)
    except Exception:  # noqa: BLE001 - a notice must go out, and must not say "none"
        return {"state": UNREADABLE}


def of(rec: dict) -> dict | None:
    """The section of this job's own report; no other ending has the job's words."""
    result = rec["result"]
    if result.get("cause") != "report":
        return None
    # st adds its own lines to the stored summary, and they would count as steps.
    return rec.get("refused_steps") or parse(result.get("summary"))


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
