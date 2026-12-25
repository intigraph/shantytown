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
from history_archive import atomic_write as publish_derivative, destination, make_private


def outside_raw(path):
    if path.resolve().is_relative_to(raw.resolve()):
        raise ValueError(f"refused derivative destination inside raw archive: {path}")


def atomic_write(path, data):
    destination(path)
    outside_raw(path)
    publish_derivative(path, data)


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


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


STATE = {"source": list, "raw_bytes": int, "raw_sha256": str,
         "clean_bytes": int, "clean_sha256": str, "derivative_sha256": str}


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
    state = None if full else read_state(dst)
    with f.open("rb") as stream:
        source = identity(os.fstat(stream.fileno()))
        try:
            if state and state["source"] == source and dst.stat().st_size > 0:
                return None
        except OSError:
            state = None
        data = stream.read()
    kept, done = b"", 0
    digest = hashlib.sha256()
    if state:
        # Reuse needs proof that both prefixes are unchanged. Size and time cannot
        # tell an append from a rewrite, and hashing costs little beside parsing.
        done = state["raw_bytes"]
        digest.update(memoryview(data)[:done])
        kept = dst.read_bytes()[:state["clean_bytes"]]
        if (len(data) < done or digest.hexdigest() != state["raw_sha256"]
                or sha(kept) != state["clean_sha256"]):
            kept, done = b"", 0
            digest = hashlib.sha256()
    # The writer may be in the middle of the last line. It is rendered as a full
    # scrub renders it (a placeholder if it does not parse), but never recorded as
    # done, so the next run cleans it again from its first byte.
    end = max(data.rfind(b"\n") + 1, done)
    parts, counts = [], [0, 0, 0, 0]
    for part in (data[done:end], data[end:]):
        clean, dropped, invalid, keys = strip_results(part)
        clean, n = redact(clean)
        parts.append(clean)
        counts = [a + b for a, b in zip(
            counts, (n + keys, dropped, invalid, clean.count(b"\n")))]
    digest.update(memoryview(data)[done:end])
    complete = kept + parts[0]
    derivative = complete + parts[1]
    atomic_write(dst, derivative)
    # Only bytes that passed the residual check may be vouched for below.
    dirty = residual(b"".join(parts))
    record = {"policy": policy} if dirty else {
        "policy": policy, "source": source,
        "raw_bytes": end, "raw_sha256": digest.hexdigest(),
        "clean_bytes": len(complete), "clean_sha256": sha(complete),
        "derivative_sha256": sha(derivative)}
    atomic_write(marker_of(dst), json.dumps(record).encode())
    return counts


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
# re-reads the SKIPPED files too, so an incremental run still proves the state it
# leaves behind rather than only the bytes it happened to write. Bytes whose sha256
# matches the record of an earlier passed check are not parsed again: parsing every
# session at every stop cost as much as the scrub. Any other byte is. The printed
# verdict names its scope: a scoped CLEAN says nothing about anyone else's
# sessions, and a check that let itself be read as fleet-wide would be worse than
# no check at all.
checked = out / only_agent if only_agent else out
left = 0
for f in checked.rglob("*.jsonl"):
    try:
        d = f.read_bytes()
    except OSError as error:
        failed += 1  # unread is unknown, not clean
        print(f"FAILED residual check: {error}", file=sys.stderr)
        continue
    state = read_state(f)
    if not state or state["derivative_sha256"] != sha(d):
        left += residual(d)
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
