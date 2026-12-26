#!/usr/bin/env bash
# st-history-scrub.sh — produce the INDEXABLE derivative of the transcript
# archive, per sattler's ruling on aegis-ra6hvt.
#
# THE RULING: the raw archive stays on-host, 0700, UN-INDEXED. Only a scrubbed
# derivative is indexed. Credentials are replaced by a placeholder that keeps a
# 6-char hash prefix, so two occurrences of the same secret remain correlatable
# for provenance without the value ever appearing.
#
#     ghp_REALTOKENVALUE...  ->  [REDACTED:ghp:9f2a4c]
#
# WHY THE HASH PREFIX MATTERS: without it every secret scrubs to the same
# string, and an investigator can no longer tell "this one token leaked into
# eight sessions" from "eight different tokens leaked once". The prefix is 6 hex
# chars of sha256 — enough to correlate, far too little to reverse.
#
# WHAT IS DELIBERATELY *NOT* SCRUBBED, and why: internal hostnames, .lan/.svc
# names, private IPs and home paths. This index is on-host and internal, and
# those strings are the SEARCHABLE CONTENT — "which agent reasoned about a
# given host or service" is the query the epic exists to answer. Scrubbing them would produce a corpus
# that cannot answer the question it was built for. If the corpus ever leaves
# this host that decision must be revisited; it is recorded here so the next
# reader sees it was a decision, not an oversight.
# Supported harness tool-result records are omitted wholesale from the derivative.
# Raw transcripts retain the evidence. Pattern matching cannot recognize arbitrary
# live secrets printed by tools, so matching more token prefixes is not this boundary.
# Remaining dialogue/invocations receive pattern redaction only; this is not a
# guarantee that arbitrary credentials are absent from all retained text.
set -uo pipefail

RAW="${ST_HISTORY_DIR:-$HOME/gt/shantytown/.shanty/history}"
OUT="${ST_HISTORY_SCRUBBED_DIR:-$HOME/gt/shantytown/.shanty/history-scrubbed}"

# --agent scopes the scrub to ONE agent's sessions. INCREMENTAL skips a file
# whose derivative is already current and cleans only the records added to a file
# that grew. All exist for the Stop hook: a full re-scrub is 21.1s over 966 MB /
# 332 files MEASURED 2026-09-02, and it grows with the archive. Skipping alone was
# not enough: a live session grows before every stop, so its whole transcript was
# cleaned again each time.
#
# An EMPTY --agent is REFUSED for the same reason as in st-history-capture.sh:
# the hook passes "$SHANTY_AGENT", and an unset identity must not silently
# become a fleet-wide 21s re-scrub.
ONLY_AGENT=""
FULL=0
REPAIR=0
while [ $# -gt 0 ]; do
  case "$1" in
    --agent) shift
             if [ -z "${1:-}" ]; then
               echo "REFUSED: --agent needs a name (got empty). Scrubbed nothing."
               echo "  In the Stop hook this means \$SHANTY_AGENT is unset."
               exit 1
             fi
             ONLY_AGENT="$1" ;;
    # Re-scrub every file even if its derivative looks current. For use after a
    # PATTERN CHANGE: adding a credential class must revisit files the
    # incremental check would skip, and a derivative that silently kept an
    # old-pattern scrub would be the one thing this script must never produce.
    --full) FULL=1 ;;
    # Remove group/other access from relocated derivatives that are refused only
    # for their modes, then rebuild them. Explicit, never passed by the Stop hook:
    # a scrub that changed modes behind a symlink on its own would make the
    # private-mode check unable to refuse.
    --repair-relocations) REPAIR=1 ;;
    *) ;;
  esac
  shift
done

[ -d "$RAW" ] || { echo "no archive at $RAW"; exit 1; }
if [ -n "$ONLY_AGENT" ] && [ ! -d "$RAW/$ONLY_AGENT" ]; then
  echo "no captured sessions for '$ONLY_AGENT' under $RAW — scrubbed nothing"
  exit 0
fi
mkdir -p "$OUT"; chmod 700 "$OUT"

python3 - "$RAW" "$OUT" "$ONLY_AGENT" "$FULL" "$0" "$REPAIR" <<'PY'
import fcntl, hashlib, json, os, pathlib, re, sys
from contextlib import contextmanager
raw, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
only_agent, full = sys.argv[3], sys.argv[4] == "1"
# Each derivative records the exact policy that produced it. A new exclusion or
# pattern must revisit old files even when the source mtime has not changed.
policy = hashlib.sha256(pathlib.Path(sys.argv[5]).read_bytes()).hexdigest()
repair = sys.argv[6] == "1"
RESULT_TYPES = {"tool_result", "function_call_output", "custom_tool_call_output"}
OMITTED = {"type": "omitted_tool_result"}
PRIVATE_KEY = re.compile(
    r'-----BEGIN (?P<label>(?:[A-Z0-9]+ )*PRIVATE KEY)-----'
    r'[\s\S]*?(?:-----END (?P=label)-----|$)'
)


def redact_private_keys(value):
    """Redact envelopes inside decoded strings, including their body bytes.

    Matching a serialized JSON header alone leaves the key behind. A missing
    footer consumes the remainder of that string, never neighboring records.
    """
    if isinstance(value, str):
        if "PRIVATE KEY" not in value:
            return value, 0
        return PRIVATE_KEY.subn(
            lambda m: "[REDACTED:privkey:"
            + hashlib.sha256(m.group().encode()).hexdigest()[:6] + "]", value
        )
    if isinstance(value, dict):
        clean, count = {}, 0
        for key, child in value.items():
            clean[key], n = redact_private_keys(child)
            count += n
        return clean, count
    if isinstance(value, list):
        clean, count = [], 0
        for child in value:
            item, n = redact_private_keys(child)
            clean.append(item)
            count += n
        return clean, count
    return value, 0


def omit_results(value):
    if isinstance(value, dict):
        if (isinstance(value.get("type"), str) and value["type"] in RESULT_TYPES
                or value.get("role") == "tool"):
            return OMITTED, 1
        result, count = {}, 0
        for key, child in value.items():
            # Claude mirrors output beside message.content, in dict/string/list
            # form. Removing only the typed content block leaves that copy live.
            if key in ("toolUseResult", "tool_use_result"):
                count += 1
                continue
            result[key], n = omit_results(child)
            count += n
        return result, count
    if isinstance(value, list):
        result, count = [], 0
        for child in value:
            clean, n = omit_results(child)
            result.append(clean)
            count += n
        return result, count
    return value, 0


def strip_results(data):
    lines, omitted, malformed, private_keys = [], 0, 0, 0
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            # A partial/invalid record has no trustworthy schema. Preserve it in
            # the raw archive, never copy unknown bytes into the derivative.
            lines.append(b'{"type":"omitted_unparseable_record"}')
            malformed += 1
            continue
        value, n = omit_results(value)
        value, keys = redact_private_keys(value)
        private_keys += keys
        lines.append(json.dumps(value, ensure_ascii=True).encode())
        omitted += n
    return b"\n".join(lines) + (b"\n" if lines else b""), omitted, malformed, private_keys


# Share the publication guard with raw capture: a full/policy re-scrub must
# update the relocated derivative rather than replacing its citation symlink.
sys.path.insert(0, str(pathlib.Path(sys.argv[5]).resolve().parent))
from history_archive import (atomic_write as publish_derivative, destination, extend,
                             make_private, read_prefix)


def outside_raw(path):
    if path.resolve().is_relative_to(raw.resolve()):
        raise ValueError(f"refused derivative destination inside raw archive: {path}")


def atomic_write(path, data, durable=False):
    destination(path)
    outside_raw(path)
    publish_derivative(path, data, durable)


# gitleaks-shaped credential classes. Add here, never weaken: a smaller number
# from a looser pattern is not progress.
PATS = [
    ("ghp",     re.compile(rb'ghp_[A-Za-z0-9]{20,}')),
    ("gho",     re.compile(rb'gho_[A-Za-z0-9]{20,}')),
    ("ghs",     re.compile(rb'ghs_[A-Za-z0-9]{20,}')),
    ("sk",      re.compile(rb'sk-[A-Za-z0-9]{20,}')),
    ("aws",     re.compile(rb'AKIA[0-9A-Z]{16}')),
    ("bearer",  re.compile(rb'(?<=Bearer )[A-Za-z0-9._-]{24,}')),
]
# SCOPE. Unscoped is the whole archive; scoped is one agent's directory. The
# scoped walk is the hook's cost model: it must be a function of the stopping
# agent's own sessions, never of the fleet's.
srcs = sorted((raw / only_agent).rglob("*.jsonl")) if only_agent \
    else sorted(raw.rglob("*.jsonl"))



def redact(data):
    count = 0
    for name, p in PATS:
        def sub(m, _n=name):
            h = hashlib.sha256(m.group(0)).hexdigest()[:6]
            return b"[REDACTED:" + _n.encode() + b":" + h.encode() + b"]"
        data, n = p.subn(sub, data)
        count += n
    return data, count


def residual(data):
    _, results, invalid, private_keys = strip_results(data)
    return results + invalid + private_keys + sum(len(p.findall(data)) for _, p in PATS)


def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


STATE = {"source": list, "raw_bytes": int, "raw_sha256": str,
         "clean_bytes": int, "clean_sha256": str, "derivative": list}


def marker_of(dst):
    return dst.with_suffix(".jsonl.scrub-policy")


def read_state(dst):
    """The record of the last scrub, or None: anything unusable means full."""
    try:
        state = json.loads(marker_of(dst).read_bytes())
    except (OSError, ValueError):
        return None
    if (not isinstance(state, dict) or state.get("policy") != policy
            or any(type(state.get(k)) is not t for k, t in STATE.items())):
        return None
    return state


def proven(dst, state):
    """True when dst is still the very file that passed the check of `state`."""
    try:
        return bool(state) and identity(dst.stat()) == state["derivative"]
    except OSError:
        return False


@contextmanager
def exclusive(directory):
    # The derivative and its record are two files. Two scrubs that interleave
    # their writes could leave a record that calls an older derivative current.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def scrub(f, dst, full):
    """Bring one derivative up to date; None when it already is.

    The result is always byte-identical to a full scrub. That holds because both
    passes work on whole lines: records are cleaned one by one, and no PATS entry
    can match across a newline. Keep new patterns that way. A private key spans
    lines only INSIDE one record's string, so it is never cut at a boundary.
    """
    state, resized = None if full else read_state(dst), False
    try:
        if state and state["source"] == identity(f.stat()) and (size := dst.stat().st_size) > 0:
            # Only the source decides, except for a derivative of another size
            # than recorded: a crash can keep the record and lose the append.
            if state["derivative"][2:3] == [size]:
                return None
            resized = True
    except OSError:
        state = None
    # Refuse BEFORE the work. A relocation with public modes was cleaned in full
    # and refused only at the write, again at every stop, for every relocated
    # session: that was most of a minute of CPU time per turn.
    for leaf in (dst, marker_of(dst)):
        destination(leaf)
        outside_raw(leaf)
    if resized:
        # Something else may have changed it. Contaminated output is left for the
        # residual check: repairing it here would hide the finding.
        if residual_entry(dst, read_verdicts(dst.parent))[1]:
            return None
        state = None
    with f.open("rb") as stream:
        source = identity(os.fstat(stream.fileno()))
        digest, done = hashlib.sha256(), 0
        if state:
            # Capture publishes a grown transcript as a new file, so size and time
            # cannot tell an append from a rewrite. Hashing costs little beside
            # parsing, and only a transcript that changed gets here.
            done = state["raw_bytes"]
            if not read_prefix(stream, done, digest) or digest.hexdigest() != state["raw_sha256"]:
                return scrub(f, dst, True)
        data = stream.read()
    # The writer may be in the middle of the last line. It is rendered as a full
    # scrub renders it (a placeholder if it does not parse), but never recorded as
    # done, so the next run cleans it again from its first byte.
    end = data.rfind(b"\n") + 1
    parts, counts = [], [0, 0, 0, 0]
    for part in (data[:end], data[end:]):
        clean, dropped, invalid, keys = strip_results(part)
        clean, n = redact(clean)
        parts.append(clean)
        counts = [a + b for a, b in zip(
            counts, (n + keys, dropped, invalid, clean.count(b"\n")))]
    digest.update(memoryview(data)[:end])
    added, kept = b"".join(parts), 0
    if state:
        kept = state["clean_bytes"]
        try:
            clean_digest = extend(dst, kept, state["clean_sha256"], added)
        except FileNotFoundError:
            clean_digest = None
        if clean_digest is None:
            return scrub(f, dst, True)
    else:
        clean_digest = hashlib.sha256()
        atomic_write(dst, added, durable=True)
    clean_digest.update(parts[0])
    # Only bytes that passed the residual check may be vouched for below.
    record = {"policy": policy} if residual(added) else {
        "policy": policy, "source": source,
        "raw_bytes": done + end, "raw_sha256": digest.hexdigest(),
        "clean_bytes": kept + len(parts[0]), "clean_sha256": clean_digest.hexdigest(),
        "derivative": identity(dst.stat())}
    # The derivative is on the disk by now. The record must never get there first.
    atomic_write(marker_of(dst), json.dumps(record).encode())
    return counts


VERDICTS = ".scrub-residual.json"


def read_verdicts(directory):
    """Residual counts of files without a usable record, by name and identity."""
    try:
        saved = json.loads((directory / VERDICTS).read_bytes())
        if saved["policy"] == policy and isinstance(saved["files"], dict):
            return saved["files"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def residual_entry(path, known):
    """[identity, residual count] of one file, parsed only when it is not known."""
    entry = known.get(path.name)
    if (isinstance(entry, list) and len(entry) == 2
            and entry[0] == identity(path.stat()) and type(entry[1]) is int):
        return entry
    with path.open("rb") as stream:
        return [identity(os.fstat(stream.fileno())), residual(stream.read())]


def check_residual(directory, names):
    """Count what survived in these derivatives; return (hits, unreadable files).

    A file that its record proves unchanged passed this check when it was written.
    Any other file, such as a refused relocation, is parsed once and its count
    kept: parsing them all at every stop cost as much as cleaning them.
    """
    known, seen, hits, unread = read_verdicts(directory), {}, 0, 0
    for name in names:
        path = directory / name
        if proven(path, read_state(path)):
            continue
        try:
            entry = residual_entry(path, known)
        except (OSError, RecursionError) as error:
            unread += 1  # unread is unknown, not clean
            print(f"FAILED residual check: {error}", file=sys.stderr)
            continue
        seen[name] = entry
        hits += entry[1]
    if seen != known:
        try:
            atomic_write(directory / VERDICTS,
                         json.dumps({"policy": policy, "files": seen}).encode())
        except (OSError, ValueError) as error:
            # The run fails, but the hits it found must still be reported: they
            # were lost here once, and the run said 0 with exit 1 instead of 2.
            unread += 1
            print(f"FAILED to keep residual counts: {error}", file=sys.stderr)
    return hits, unread


files = redacted = skipped = omitted = malformed = records = failed = repaired = 0
for f in srcs:
    dst = out / f.relative_to(raw)
    # One refused file used to end the run, so every other session of that agent
    # also stayed uncleaned. Report it, keep the run failed, and continue.
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.parent.chmod(0o700)
        with exclusive(dst.parent):
            rebuild = full
            if repair:
                for leaf in (dst, marker_of(dst)):
                    if leaf.is_symlink():
                        outside_raw(leaf)
                        if make_private(leaf):
                            repaired += 1
                            rebuild = True  # others could have written it
            counts = scrub(f, dst, rebuild)
    except (OSError, ValueError, RecursionError) as error:
        failed += 1
        print(f"FAILED scrub: {error}", file=sys.stderr)
        continue
    if counts is None:
        skipped += 1
        continue
    files += 1
    redacted += counts[0]
    omitted += counts[1]
    malformed += counts[2]
    records += counts[3]
scope = f" for {only_agent!r}" if only_agent else ""
print(f"scrubbed {files} file(s){scope}, {redacted} credential-shaped "
      f"value(s) replaced, {skipped} already current; "
      f"{omitted} tool result(s) omitted, {malformed} unparseable record(s) omitted; "
      f"{records} record(s) cleaned, {failed} file(s) failed"
      + (f", {repaired} relocation(s) made private" if repair else ""))

# THE FALSIFIABLE CHECK: no pattern may survive into the derivative.
#
# It covers EXACTLY what this run is answerable for. Unscoped, that is the whole
# derivative — unchanged from before. Scoped, it is that agent's subtree, and it
# judges the SKIPPED files too, so an incremental run still proves the state it
# leaves behind rather than only the bytes it happened to write. The printed
# verdict names its scope: a scoped CLEAN says nothing about anyone else's
# sessions, and a check that let itself be read as fleet-wide would be worse than
# no check at all.
checked = out / only_agent if only_agent else out
left = 0
names = {}
for f in checked.rglob("*.jsonl"):
    names.setdefault(f.parent, []).append(f.name)
for directory in sorted(names):
    try:
        # The same lock as the writer: an append in progress is not a finding.
        with exclusive(directory):
            hits, unread = check_residual(directory, names[directory])
    except (OSError, ValueError) as error:
        failed += 1
        print(f"FAILED residual check: {error}", file=sys.stderr)
        continue
    left += hits
    failed += unread
print(f"residual credential-shaped hits or tool/unparseable records in {checked}: {left}")
sys.exit(2 if left else 1 if failed else 0)
PY
rc=$?
echo "derivative: $OUT${ONLY_AGENT:+/$ONLY_AGENT}"
if [ $rc -eq 0 ]; then
  echo "CLEAN — supported tool results omitted; credential patterns absent (not a credential-free guarantee)${ONLY_AGENT:+ (scope: $ONLY_AGENT only)}"
else
  echo "NOT CLEAN — do NOT index${ONLY_AGENT:+ $ONLY_AGENT} (rc=$rc)"
fi
exit $rc
