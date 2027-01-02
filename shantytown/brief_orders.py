"""Does a task brief order a command that a read-only job is refused?

A read-only job was told to run `git merge`. Its harness refused, as it must, and
the job could only report that it was blocked. The brief and the mode contradicted
each other before the launch, so the launch is where to say it.

A brief may also forbid such a command or only mention it ("find out why git push
failed"), and both must start. So a command counts only where the sentence tells
the job to do it. Prose has no grammar to rely on: a sentence this does not
understand starts the job, and the harness still refuses the command there.
"""
from __future__ import annotations

import re

from .read_only_job import CODEX_FORBID


def _literal() -> str:
    """The refused commands as one pattern, from the list the harness enforces."""
    commands = []
    for program, *rest in CODEX_FORBID:
        # `git -C DIR merge` is the same command.
        words = [program + (r"(?:\s+-\S+(?:\s+[^-\s]\S*)?)*?" if program == "git" else "")]
        words += ["(?:" + "|".join(map(re.escape, [w] if isinstance(w, str) else w)) + ")" for w in rest]
        commands.append(r"\s+".join(words))
    return r"(?<![\w./-])(?:" + "|".join(commands) + r")(?![\w-])"


_COMMAND = re.compile(_literal())
#: The same git commands as plain words. The object is part of the match, because
#: "merge the findings" and "commit to a date" are not git. Nor are "one merge of main"
#: and "merge with #7?", which real briefs write for a merge somebody else made.
_PLAIN = re.compile(
    r"(?<![\w./-])(?:"
    r"(?P<merge>merge)\s+(?!of\b|with\b|conflicts?\b|queue|commits?\b|base\b|requests?\b)(?:[^\s:]+\s+){0,4}?"
    r"(?:main|master|upstream|branch(?:es)?|origin/\S+|pull request|PRs?|#\d+|[0-9a-f]{7,40})"
    r"|(?P<push>push)\s+(?!of\b)(?:[^\s:]+\s+){0,3}?(?:it|them|to|main|branch(?:es)?|commits?|changes?|fix|work|results?|tags?)"
    r"|(?P<commit>commit)\s+(?:it|them|everything|(?:the|your|all|any)\s+(?:\S+\s+){0,2}?"
    r"(?:changes?|fix(?:es)?|results?|files?|work|tests?|edits?|report|patch))"
    r"|(?P<cherry_pick>cherry-pick)\s+\S+"
    r"|(?P<tag>tag)\s+(?:the|this|a)\s+(?:\S+\s+)?(?:release|commit|head|version)"
    r")(?![\w-])", re.IGNORECASE)

_NO = re.compile(
    r"\b(?:no|not|never|none|nothing|neither|nor|without|avoid|cannot|forbid\w*|forbidden|prohibit\w*"
    r"|refus\w+|denied|instead of|rather than)\b|n't\b|^\W*out\b\W*:", re.IGNORECASE)
_NOT_A_NO = re.compile(r"\b(?:do not|don't|never) (?:forget|hesitate) to\b", re.IGNORECASE)
#: Ends the reach of a "not": "do not push, but merge main".
_TURN = re.compile(r"(?P<new>\bbut\b|\binstead\b(?! of)|\bhowever\b|,\s*so\b(?! on| that))"
                   r"|,\s*(?:and\s+)?then\b", re.IGNORECASE)
_STATE = re.compile(   # "git merge failed", "git push and git tag are refused"
    r"^[^,;]{0,40}?\b(?:is|are|was|were|has|had|does|did|fail(?:s|ed)?|cannot|(?:must|may|should) not)\b"
    r"|^.{0,120}?\b(?:is|are|was|were|stays?|remains?)\s+(?:\w+\s+)?"
    r"(?:not|forbidden|refused|denied|prohibited|blocked)\b"
    r"|^\W*(?:not allowed|forbidden|refused|denied|prohibited)\b", re.IGNORECASE)

_FILL = (r"(?:(?:\b(?:please|then|and|first|next|finally|lastly|also|now|afterwards|again|just|only"
         r"|always)\b|[^\w\s])\s*)*$")
_START = re.compile(r"^(?:\s*\(?\w{1,2}[.)]\s+)?(?:[\w /()-]{1,30}:\s+)?\s*" + _FILL, re.IGNORECASE)
_YOU = re.compile(r"\byou\s+(?:must|should|shall|will|can|may|need to|have to|are to)\s+" + _FILL, re.IGNORECASE)
_JOINED = re.compile(r"(?:,|&&|\b(?:and|then|or)\b)\s*" + _FILL, re.IGNORECASE)
_DO = re.compile(r"\b(?:run|execute|use|do|perform|issue|call|invoke|try)\s+$", re.IGNORECASE)
_BY = re.compile(r"\b(?:by running|by|with|via|using)\s+$", re.IGNORECASE)
_SMALL = re.compile(r"(?:\b(?:the|a|an|one|exactly|only|plain|local|commands?|following|both)\s+)+$", re.IGNORECASE)
#: Commands standing before this one: "run git fetch and git merge".
_CHAIN = re.compile(r"(?<![\w./-])(?:git|gh|st|sd)\s[^;]{0,200}?(?:,|&&|\b(?:and|or|then)\b)[\s,]*(?:(?:and|or|then)\s+)?$")
#: "Fetch main and merge it" is an order, "the lead will review and merge it" is not.
_IMPERATIVE = re.compile(
    r"^\W*(?:\w{1,2}[.)]\s+)?(?:(?:please|then|first|next|finally|also|now|afterwards)\W+)*"
    r"(?:apply|assess|bring|build|change|check|checkout|cherry-pick|clone|combine|commit|compare|create"
    r"|do|edit|execute|fetch|fix|get|gh|git|go|integrate|make|measure|merge|open|perform|prepare|pull"
    r"|push|read|rebase|reproduce|resolve|review|run|sd|st|start|switch|tag|take|test|update|use"
    r"|verify|write)\b", re.IGNORECASE)
_IF = re.compile(r"^\W*(?:if|when|once|unless|after|as soon as)\b[^,]*,", re.IGNORECASE)

_THESE = re.compile(r"\b(?:these|the following|below)\b", re.IGNORECASE)
_BULLET = re.compile(r"(?:[-*+•]|\(?\w{1,2}[.)])\s+(?:\[[ xX]\]\s+)?")
_SHELL_LINE = re.compile(r"[`$\s]*(?:git|gh|st|sd)\s")


def _forbids(text: str) -> bool:
    return bool(_NO.search(text))


def _sentences(brief: str):
    """(sentence, does the line introducing its list forbid it). Hard-wrapped lines
    are joined first: "Do not run" may end one line and the command open the next."""
    blocks, fence, shell = [], False, False
    for line in brief.replace("’", "'").splitlines():
        text = line.strip()
        if text.startswith("```"):
            fence, shell = not fence, False
            blocks.append(["", False])
            continue
        bullet = None if fence else _BULLET.match(text)
        command = bool(_SHELL_LINE.match(text))
        last = blocks[-1][0] if blocks else ""
        listed = bool(fence or bullet or command and (shell or not last or last.endswith(":")))
        if not text or not last or listed or last.endswith(":") or text[0].isupper():
            blocks.append([text[bullet.end():] if bullet else text, listed])
        else:
            blocks[-1][0] += " " + text
        shell = command and listed
    forbidden = False
    for block, listed in blocks:
        if not block:
            continue
        block = re.sub(r"\b(e\.g|i\.e)\.", "such as", block, flags=re.IGNORECASE)
        block = _NOT_A_NO.sub("", re.sub(r"[`\"*]|(?<!\w)'|'(?!\w)", "", block))
        parts = [p for p in re.split(r"[.!?;](?:\s+|$)", block) if p.strip()]
        for part in parts:
            yield part, listed and forbidden
        if parts and (not listed or block.endswith(":")):
            # "Push nothing." is a rule of its own. It does not forbid the numbered
            # steps below it, and the brief that caused this check was written so.
            introduces = not re.search(r"[.!?]$", block) or _THESE.search(parts[-1])
            forbidden = bool(introduces) and _forbids(parts[-1]) or listed and forbidden


def _told(sentence: str, before: str) -> bool:
    """Is what follows `before` something the sentence tells its reader to do?"""
    return bool(_START.match(before) or _YOU.search(before)
                or _JOINED.search(before) and _IMPERATIVE.match(sentence))


def _ordered(sentence: str, start: int, end: int, listed_as_forbidden: bool, plain: bool) -> bool:
    before = sentence[:start]
    turns = list(_TURN.finditer(before))
    if _forbids(before[turns[-1].end():] if turns else before) or listed_as_forbidden and not turns:
        return False
    if turns and turns[-1]["new"]:      # what follows "but" reads as its own sentence
        sentence, before = sentence[turns[-1].end():], before[turns[-1].end():]
        end -= turns[-1].end()
    if not plain:       # "the merge" is a noun, "the git merge" is still the command
        before = _SMALL.sub("", _CHAIN.sub("", before))
    if not plain and (verb := _DO.search(before)):
        return _told(sentence, before[:verb.start()])
    if _STATE.match(sentence[end:]):
        return False
    return _told(sentence, before) or not plain and bool(_BY.search(before) and _IMPERATIVE.match(sentence))


def find(brief: str) -> list[tuple[str, str]]:
    """(command, the sentence that orders it), each command once."""
    found = {}
    for sentence, forbidden in _sentences(brief):
        if condition := _IF.match(sentence):    # "if it is not current, merge main"
            sentence = sentence[condition.end():].strip()
        for match in sorted([*_COMMAND.finditer(sentence), *_PLAIN.finditer(sentence)], key=lambda m: m.start()):
            plain = match.lastgroup
            if _ordered(sentence, *match.span(), forbidden, bool(plain)):
                name = "git " + plain.replace("_", "-") if plain else " ".join(match.group().split())
                found.setdefault(name, sentence.strip())
    return list(found.items())


def refusal(brief: str, *, retry_of: dict | None = None) -> str:
    """Why a read-only job cannot be started with this brief, or ''.

    A retry keeps its job's brief and may not drop its read-only mode, so advice to
    do either would only lead to the next refusal."""
    orders = find(brief)
    if not orders:
        return ""
    sentence = orders[0][1]
    if retry_of is None:
        way = ("Take the step out of the brief, or pass --no-read-only for an ordinary task "
               "that may write")
    else:
        way = "A retry keeps the brief of its job. Spawn a fresh job with a brief without the step"
        if not retry_of.get("read_only"):
            way += ", or retry without --read-only"
    return (f"the task brief orders {', '.join(f'`{name}`' for name, _ in orders)} "
            f"({sentence if len(sentence) <= 120 else sentence[:117] + '...'!r}), and a --read-only job "
            f"is refused that, so it could only end blocked; nothing launched. {way}")
