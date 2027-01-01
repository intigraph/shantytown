"""The `entities-used` block of a job's end report.

A session's tool log shows what it READ from Quipu, never what it USED: the
Desire Path investigation found that dp drops the report command's input, so a
"used" label can only come from the job's own words. The job writes a short
fenced block in its report; st parses it here and stores the result on the job
record, where the entity-use exporter reads it as how = used rows and dp can
check each name against what the session read.

The parser never refuses. A missing or malformed block is recorded and warned
about, because the enforcement decision waits on two weeks of measured share
(docs/design/entities-used.md).
"""
from __future__ import annotations

import re

FENCE = "entities-used"
ROLES = ("decided-by", "constrained-by", "reused", "corrected")
LIMIT = 10

_OPEN = re.compile(r"^\s*```" + re.escape(FENCE) + r"\s*$")
_CLOSE = re.compile(r"^\s*```\s*$")
# A bare local name is matched by dp and the exporter by exact string, so it
# admits no spaces and no prose; anything else must be a full IRI.
_LOCAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#-]*")
_IRI = re.compile(r"https?://\S+")

BRIEF = """ENTITIES USED: end your report summary with this fenced block naming the Quipu entities
(exact IRI or exact local name) your work relied on, at most 10, one per line with ONE of
decided-by | constrained-by | reused | corrected:
```entities-used
<IRI or exact local name> <decided-by|constrained-by|reused|corrected>
```
If none were relied on, write the block with the single line `none`. Never leave it out.
Name only what changed or shaped the work, not everything you read.
The block counts toward the summary's 1500-character limit: keep the WHOLE summary,
block included, under 1500. Prefer exact local names or short IRIs, and shorten
the prose before you drop an entry; a longer report is refused and its ending lost.
"""


def _entity(token: str) -> tuple[str, str] | None:
    if token.startswith("<") and token.endswith(">"):
        token = token[1:-1]
    if _IRI.fullmatch(token):
        return token, "iri"
    if _LOCAL.fullmatch(token) and "://" not in token:
        return token, "name"
    return None


def parse(summary: str) -> dict:
    """The block as stored: {"state", "entities", "problems"}.

    state is "listed" (at least one valid entry), "none" (the explicit empty
    list), "missing" (no block) or "invalid" (a block with no valid entry).
    Malformed lines and entries past the tenth are dropped and named in
    problems, so a partly valid block still yields its valid rows."""
    lines = (summary or "").splitlines()
    starts = [i for i, line in enumerate(lines) if _OPEN.match(line)]
    if not starts:
        return {"state": "missing", "entities": [], "problems": []}
    problems: list[str] = []
    if len(starts) > 1:
        problems.append(f"{len(starts)} {FENCE} blocks; read the first")
    body, closed = [], False
    for line in lines[starts[0] + 1:]:
        if _CLOSE.match(line):
            closed = True
            break
        body.append(line.strip())
    if not closed:
        problems.append("block is not closed with ```")
    body = [line for line in body if line]
    if body == ["none"]:
        return {"state": "none", "entities": [], "problems": problems}
    entities, seen = [], set()
    for line in body:
        parts = line.split()
        if parts == ["none"]:
            problems.append("`none` must be the only line")
            continue
        if len(parts) != 2:
            problems.append(f"not '<entity> <role>': {line[:120]}")
            continue
        found, role = _entity(parts[0]), parts[1]
        if found is None:
            problems.append(f"not an IRI or exact local name: {parts[0][:120]}")
            continue
        if role not in ROLES:
            problems.append(f"role {role[:40]!r} is not one of {'|'.join(ROLES)}")
            continue
        if (found[0], role) in seen:
            continue
        seen.add((found[0], role))
        entities.append({"entity": found[0], "form": found[1], "role": role})
    if len(entities) > LIMIT:
        problems.append(f"{len(entities)} entries; kept the first {LIMIT}")
        entities = entities[:LIMIT]
    return {"state": "listed" if entities else "invalid", "entities": entities,
            "problems": problems}


def strip(summary: str) -> str:
    """The summary without its block(s), for parsers of the summary's own format.

    A review_scope report reads every line after its follow-ups heading as a
    finding, so a briefed block there turned a valid review into a refusal."""
    return "\n".join(_without_blocks((summary or "").splitlines()))


_MARKDOWN_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def markdown_fence_after(line: str, fence: str | None) -> str | None:
    """A shorter run or a different delimiter cannot end an example."""
    match = _MARKDOWN_FENCE.match(line)
    if not match:
        return fence
    delimiter = match.group(1)
    if fence is None:
        return None if delimiter[0] == "`" and "`" in line[match.end():] else delimiter
    if delimiter.startswith(fence) and not line[match.end():].strip():
        return None
    return fence


def _without_blocks(lines, *, public=False):
    fence = None
    inside = False
    for line in lines:
        if inside:
            inside = not _CLOSE.match(line)
        elif fence is None and _OPEN.match(line):
            inside = True
        else:
            if public:
                fence = markdown_fence_after(line, fence)
            yield line


# Match publication_receipt.merge and its optional delta, never prose about it.
_RECEIPT = re.compile(
    r"publication recorded(?:; tested head [0-9a-f]{40}, published head [0-9a-f]{40}: "
    r"[0-9]+ commit\(s\) after the tested head, (?:docs-only|UNTESTED code) delta: .+)?"
)


def public_text(text: str) -> str:
    """Keep report bookkeeping off the forge, including a final receipt."""
    lines = text.splitlines(keepends=True)
    if lines and _RECEIPT.fullmatch(lines[-1].rstrip("\r\n")):
        lines.pop()
    cleaned = "".join(_without_blocks(lines, public=True))
    return cleaned.rstrip() if cleaned != text else text


def briefed(rec: dict) -> bool:
    """Is this job asked to write the block? Task and review jobs only."""
    return rec.get("job") in ("task", "review")


def warning(parsed: dict, subject: str = "report") -> str:
    """One line for the reporting job or closer, or "" when the block is clean."""
    if parsed["state"] == "missing":
        return (f"warning: the {subject} has no ```{FENCE} block; it was accepted, and the "
                "missing block is recorded (write `none` when nothing was relied on)")
    if parsed["state"] == "invalid" or parsed["problems"]:
        return (f"warning: the {FENCE} block of the {subject} was recorded as {parsed['state']} with "
                f"{len(parsed['entities'])} entr{'y' if len(parsed['entities']) == 1 else 'ies'}: "
                + "; ".join(parsed["problems"][:5]))
    return ""
