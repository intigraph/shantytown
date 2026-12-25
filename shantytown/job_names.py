"""The shapes of a job name, in one place. Every reader uses these patterns.

A plain name is `<word>-<6 hex>`, for example `raptor-3f9a1c`: a word from the
fixed list below and a random token. Nothing counts and nothing reads older
names to find the next one, so hosts with separate records can launch at the
same time. The name does not say what kind of job it is: the kind is in the
job's record. A plain name alone therefore proves no kind and grants nothing.

The older shapes stay valid, because records, branches and running jobs carry
them: `eph-<kind>-<6 hex>`, `eph-<kind>-<word>` and `eph-<kind>-<word>-<N>`.

This module imports nothing from the package, so any module can use it.
"""
import re

#: Without a prefix, only this list tells a job from any other name that ends in
#: six hex digits (`team-facade`). So it is fixed: add words, never remove one,
#: or the jobs and records that carry it stop being recognised.
WORDS = ("rex", "raptor", "trike", "brachio", "dilo", "galli", "compy",
         "para", "stego", "ptera", "spino", "pachy", "ankylo", "cory",
         "cerato", "mamen", "edmo", "apato")

PREFIX = "eph-"
PLAIN = rf"(?:{'|'.join(WORDS)})-[0-9a-f]{{6}}"
PREFIXED = PREFIX + r"[a-z]+-(?:[0-9a-f]{6}|[a-z][a-z0-9]{1,15}(?:-[0-9]+)?)"
#: Every shape. For re.fullmatch, or inside a longer pattern: no capturing group.
ANY = rf"(?:{PLAIN}|{PREFIXED})"

_PLAIN = re.compile(PLAIN)


def is_plain(name) -> bool:
    return isinstance(name, str) and bool(_PLAIN.fullmatch(name))


def looks_like_job(name) -> bool:
    """Is this a job's name rather than a crew member's? Also true for a damaged
    or unknown `eph-` name, which no crew member may have either."""
    return isinstance(name, str) and (name.startswith(PREFIX) or is_plain(name))


def is_record_file(filename: str) -> bool:
    """A ledger file that belongs to a job, by file name. Other files stay out;
    a damaged `eph-` name stays in, so its reader can report it."""
    return filename.endswith(".json") and looks_like_job(filename.partition(".")[0])
