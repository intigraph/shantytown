"""What the start text of every job says about a refused step.

Three jobs in one day had a shell call refused and then did the same with the file
tool or from a script file. Each said so in its report, but by then the step the
check had stopped was done, and a lead had to find it in the prose.
"""
from __future__ import annotations

REFUSED_STEP = (
    "REFUSED STEPS: when a permission check, a hook or a gate refuses a step, do not do that step "
    "another way: not with another tool, not in smaller pieces, not from a file. Go on with the "
    "work that does not need it, name the step in your result under its own heading REFUSED, and "
    "leave the decision to your lead.")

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
