"""Refuse private operational tokens before publishing forge metadata.

# arming: library -- called by PR creation and both guarded push paths.
"""
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tomllib
from urllib.parse import quote


class Refused(ValueError):
    pass


# Deployment names belong in configuration; only generic shapes are built in.
_PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "token": re.compile(r"(?i)\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|(?:secret|token|password|api_key)\s*[\"']?\s*[:=]\s*[\"']?[a-z0-9_+/=-]{16,})"),
    "digest": re.compile(r"(?<![a-z0-9])[a-f0-9]{64}(?![a-z0-9])", re.I),
}


def policy():
    from . import config
    from .cli import _default_root
    try:
        return config.load(_default_root())
    except (config.ConfigError, OSError):
        raise Refused("publication refused: configuration unreadable") from None


_BARE_ITEM = re.compile(r"(?<![\w-])(?=[a-z0-9]{4}\b)(?=[a-z0-9]*[a-z])(?=[a-z0-9]*[0-9])[a-z0-9]{4}(?![\w-]|\.[0-9])", re.I)


def item_checker():
    """One exact selected-tracker read per present candidate per publication
    attempt; `prefetch` settles every absent candidate with one batched read.

    Every four-character token of a public diff used to cost its own exact
    item query on a freshly proven tracker. A job's publication paid dozens
    of Seeds requests for tokens such as "utf8" that name no item.
    """
    known = {}
    trackers = []

    def tracker():
        if not trackers:
            from types import SimpleNamespace
            from .cli import _default_root, _raw_tracker
            # Resolve the store exactly as the CLI does. root=None made deployment
            # config unreadable, so every candidate token refused as unreadable.
            trackers.append(_raw_tracker(SimpleNamespace(root=_default_root())))
        return trackers[0]

    def exists(token):
        if token in known:
            return known[token]
        prefix = policy().publication_item_prefix
        if not prefix:
            return False
        from .tracker_result import ItemNotFound
        identifier = prefix + token
        try:
            # Native Seeds has a typed absence; legacy ambiguous misses refuse.
            reader = tracker()
            read = getattr(reader, "defer_read", reader.get)
            item = read(identifier)
        except ItemNotFound:
            known[token] = False
            return False
        if item.id != identifier:
            raise ValueError("tracker identity unproved")
        known[token] = True
        return True

    def prefetch(tokens):
        """Settle absent candidates in one read. Advisory: any failure leaves
        each token to its own exact read, which keeps its refusal."""
        tokens = sorted({token for token in tokens if token not in known})
        try:
            prefix = policy().publication_item_prefix if tokens else ""
            if not prefix:
                return
            present = getattr(tracker(), "present_ids", lambda ids: None)(
                [prefix + token for token in tokens])
        except Exception:  # noqa: BLE001 — the exact per-token read decides
            return
        if present is None:
            return
        for token in tokens:
            if prefix + token not in present:
                known[token] = False

    exists.prefetch = prefetch
    return exists


def _prefetch(item_exists, texts):
    prefetch = getattr(item_exists, "prefetch", None)
    if callable(prefetch):
        prefetch({match.group().lower() for text in texts if isinstance(text, str)
                  for match in _BARE_ITEM.finditer(text)})


def read_target(api, repo, *, forge):
    from .pr_preflight import GitHubError
    from .publication_providers import provider_for

    # A wrong client could send a private repository name to another forge.
    if not provider_for(forge).accepts_client(api):
        raise Refused("publication refused: target forge mismatch")
    try:
        return api(f"repos/{repo}")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        if isinstance(error, GitHubError) and error.status in (401, 403, 404):
            raise Refused("publication refused: target unreadable by publication credential "
                          f"({forge}, HTTP {error.status})") from None
        raise Refused(f"publication refused: target metadata read failed ({forge})") from None


def public_target(api, repo, *, forge, configuration=None):
    """GitHub: only a fresh explicit private/internal visibility exempts a target.

    Forgejo: internal unless the deployment declares the repository public.
    """
    info = read_target(api, repo, forge=forge)
    return target_visibility(info, repo, forge=forge, configuration=configuration)


def target_visibility(info, repo, *, forge, configuration=None):
    from .publication_providers import provider_for
    return provider_for(forge).target_visibility(info, repo, configuration)


# Workflow release pins are public integrity values, unlike opaque digests in
# metadata. Match the whole command and exempt only its checksum, not comments.
_CHECKSUM_ASSIGNMENT = re.compile(
    r"^\s*(?:-\s*)?[\w]*sha256[\w]*\s*[:=]\s*[\"']?"
    r"([a-f0-9]{64})[\"']?\s*(?:#.*)?$", re.I)
_CHECKSUM_VERIFY = re.compile(
    r"^\s*(?:-\s*run:\s*)?echo\s+[\"']([a-f0-9]{64})\s+[^\"']+"
    r"[\"']\s*\|\s*sha256sum\s+(?:-c|--check)(?:\s+-)?\s*$", re.I)
_CHECKSUM_FLAG = re.compile(r"^\s*--sha256\s+([a-f0-9]{64})(?:\s+\\)?\s*$", re.I)
_CHECKSUM_PRINTF = re.compile(
    r"^\s*printf '%s  %s\\n' ([a-f0-9]{64}) \"[^\"\n]+\""
    r"\s*\|\s*sha256sum --check(?: --status)?\s*$", re.I)


# Structured release pins are public integrity data. Require a named checksum
# field; generic checksum names also need nearby artifact evidence.
_ARTIFACT_FIELD = re.compile(
    r'(?:^\s*(?:-\s*)?|[{,]\s*)["\']?'
    r'(?:artifact|file|url|tag|ref|version)["\']?\s*[:=]\s*[^\s#},]+', re.I)
_RELEASE_URL = re.compile(r'^\s*https://[^\s/]+/[^\s]*releases/[^\s]+\s*$', re.I)
_ARTIFACT_CHECKSUM = re.compile(
    r'(?:^\s*(?:-\s*)?|[{,]\s*)["\']?'
    r'(?P<key>sha256|checksum|[a-z][a-z0-9_]*_(?:sha256|sha|digest))["\']?\s*[:=]\s*'
    r'["\']?(?P<digest>[a-f0-9]{64})["\']?(?=\s*(?:[,}#]|$))', re.I)


def _artifact_checksums(text):
    spans = set()
    lines = text.split('\n')
    offset = 0
    for index, line in enumerate(lines):
        nearby = lines[max(0, index - 1):index + 2]
        # Comments cannot supply the evidence for admitting an opaque value.
        artifact = any(_ARTIFACT_FIELD.search(part.split('#', 1)[0])
                       or _RELEASE_URL.fullmatch(part) for part in nearby)
        for pin in _ARTIFACT_CHECKSUM.finditer(line.split('#', 1)[0]):
            if re.search(r'token|secret|key|password|credential|auth', pin['key'], re.I):
                continue
            if artifact or pin['key'].lower().endswith(('_sha256', '_sha', '_digest')):
                spans.add((offset + pin.start('digest'), offset + pin.end('digest')))
        offset += len(line) + 1
    return spans


# Consume angle brackets as a unit so malformed IRIs cannot admit URL suffixes.
_CONTENT_IRI = re.compile(
    r"<[^<>]*>|(?<![\w:])(?:urn:|https?://)[^\s<>\"'\\]+", re.I)


def _iri_checksums(text):
    spans = set()
    for match in _CONTENT_IRI.finditer(text):
        iri = match.group()
        value = iri[1:-1] if iri.startswith('<') else iri
        if re.search(r'\s', value) or not re.match(r'[a-z][a-z0-9+.-]*:', value, re.I):
            continue
        for digest in _PATTERNS['digest'].finditer(iri):
            # '-' and ':' only: a hash after '/' is the shape of a secret path token
            # (for example a webhook URL), so path segments keep refusing.
            if digest.start() and iri[digest.start() - 1] in '-:':
                spans.add((match.start() + digest.start(), match.start() + digest.end()))
    return spans


def _call_arguments(text, name):
    """Parse one complete Rust call, preserving argument offsets in the input."""
    opening = re.match(r"\s*" + re.escape(name) + r"\s*\(", text)
    if not opening:
        return None
    stack = [')']
    start = pos = opening.end()
    arguments = []
    while pos < len(text):
        char = text[pos]
        if text.startswith(('//', '/*'), pos):
            return None
        if char == '"':
            string = re.match(r'"(?:[^"\\]|\\.)*"', text[pos:], re.S)
            if not string:
                return None
            pos += string.end()
            continue
        if char in '([{':
            stack.append({'(': ')', '[': ']', '{': '}'}[char])
        elif char in ')]}':
            if char != stack.pop():
                return None
            if not stack:
                if text[pos + 1:].strip():
                    return None
                if text[start:pos].strip():
                    arguments.append((start, pos))
                return arguments
        elif char == ',' and len(stack) == 1:
            arguments.append((start, pos))
            start = pos + 1
        pos += 1
    return None


def _asserted_checksums(text):
    """Only standalone, complete assertions prove an expected checksum literal.

    Balancing calls keeps a nearby digest operation from blessing an unrelated
    string, or a diagnostic message supplied as a third assertion argument.
    """
    spans = set()
    tokens = re.finditer(
        r'//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:[^"\\]|\\.)*(?:"|\Z)'
        r'|(?P<assertion>^[ \t]*assert_eq!\s*\([\s\S]*?\)\s*;)', text, re.M)
    for statement in tokens:
        if statement.group().startswith('/*') and '/*' in statement.group()[2:]:
            return set()
        if statement.lastgroup != 'assertion':
            continue
        call = statement.group().rstrip().removesuffix(';')
        args = _call_arguments(call, 'assert_eq!')
        if not args or len(args) != 2:
            continue
        actual = call[slice(*args[0])]
        formatted = _call_arguments(actual, 'format!')
        if not formatted or len(formatted) != 2:
            continue
        if actual[slice(*formatted[0])].strip() != '"{:x}"':
            continue
        digest = _call_arguments(actual[slice(*formatted[1])], 'Sha256::digest')
        if not digest or len(digest) != 1:
            continue
        expected = re.fullmatch(r'\s*"([a-f0-9]{64})"\s*', call[slice(*args[1])], re.I)
        if expected:
            offset = statement.start() + args[1][0]
            spans.add((offset + expected.start(1), offset + expected.end(1)))
    return spans


# Every Cargo.lock dependency entry carries a public registry sha256, so a
# dependency bump was refused as an opaque digest. Admit only the exact
# lockfile line shape, and only in a file named Cargo.lock.
_CARGO_LOCK_CHECKSUM = re.compile(r'checksum = "([a-f0-9]{64})"')


_LOCKFILES = {"Cargo.lock": "cargo", "uv.lock": "hash", "poetry.lock": "hash"}


def lockfile_kind(path):
    """'cargo' or 'hash' for a repository lockfile path in any directory, else False.

    aegis-n27d.8.2 G2 (sattler ruling): lockfile checksum fields are exempt
    from the digest class. Every dependency change adds them, and they are
    package hashes, not private digests."""
    name = PurePosixPath(path)
    if not path or path.startswith("/") or ".." in name.parts:
        return False
    return _LOCKFILES.get(name.name, False)


def cargo_lock_path(path):
    """A repository path whose file name is Cargo.lock, in any directory."""
    return lockfile_kind(path) == "cargo"


def test_path(path):
    """A repository path inside a directory named tests, at any depth."""
    parts = PurePosixPath(path).parts
    return (bool(path) and not path.startswith("/") and ".." not in parts
            and "tests" in parts[:-1])


def findings(fields, *, item_exists=None, workflow_checksums=False, public=True, content_digests=(), release_checksums=False, test_vectors=False, lockfile_checksums=False, spans=False):
    """Return token locations without retaining matched text.

    With spans=True each hit is (field, kind, start, end) so redact() can
    replace exactly what the guard would refuse."""
    item_exists = item_exists or item_checker()
    patterns = dict(_PATTERNS)
    # Every configured denylist class names estate-internal detail, so none of
    # them guards an internal target. A hardcoded allowlist of kinds let the
    # deployed host-name and fleet-path classes refuse internal Forgejo repos.
    # Built-in credential classes stay enforced on every target. The digest
    # class guards opaque operational digests from public view only: enforcing
    # it on a private Forgejo repository refused a finished job's tree, so the
    # job's work never published. Visibility comes from public_target(), which
    # reads the forge and treats an unreadable answer as a refusal.
    # The policy is still read on internal targets: unreadable configuration
    # refuses everywhere rather than passing silently.
    if not public:
        del patterns["digest"]
    denylist = policy().publication_denylist
    for kind, pattern in (denylist.items() if public else ()):
        # Reusing a class must not weaken the built-in digest check.
        patterns["configured-" + kind] = re.compile(pattern)
    hits = []
    fields = list(fields)
    if public:
        _prefetch(item_exists, [text for _, text in fields])
    for field, text in fields:
        if not isinstance(text, str):
            raise Refused("publication refused: text unreadable")
        asserted = (_asserted_checksums(text) | _artifact_checksums(text) | _iri_checksums(text)
                    if release_checksums else set())
        for match in (_BARE_ITEM.finditer(text) if public else ()):
            line = text.count("\n", 0, match.start()) + 1
            column = match.start() - text.rfind("\n", 0, match.start())
            try:
                exists = item_exists(match.group().lower())
                if not isinstance(exists, bool):
                    raise ValueError("tracker result unproved")
            except Exception:
                raise Refused(f"publication refused: item-id at {field} {line}:{column}: tracker unreadable") from None
            if exists:
                hits.append((field, "item-id", match.start(), match.end()) if spans
                            else (field, "item-id", line, column))
        for kind, pattern in patterns.items():
            # Shared cross-repo sha256 test vectors are public fixtures, not
            # opaque operational digests; refusing them blocked every repo
            # that pins the same vectors. Only the built-in digest class is
            # relaxed: credentials and configured classes still refuse.
            if kind == "digest" and test_vectors:
                continue
            for match in pattern.finditer(text):
                if kind == 'digest' and release_checksums:
                    if match.span() in asserted:
                        continue
                    start = text.rfind('\n', 0, match.start()) + 1
                    end = text.find('\n', match.end())
                    value = text[start:end if end >= 0 else len(text)]
                    pin = _CHECKSUM_FLAG.fullmatch(value) or _CHECKSUM_PRINTF.fullmatch(value)
                    if pin and pin.span(1) == (match.start() - start, match.end() - start):
                        continue
                if kind == "digest" and match.group() in content_digests:
                    start = text.rfind("\n", 0, match.start()) + 1
                    end = text.find("\n", match.end())
                    value = text[start:end if end >= 0 else len(text)]
                    if re.fullmatch(r'\s*"[a-f0-9]{64}": [1-9][0-9]*,?\s*', value):
                        continue
                if kind == "digest" and lockfile_checksums == "hash":
                    # uv.lock / poetry.lock: hash = "sha256:<hex>" fields only.
                    if (text[max(0, match.start() - 15):match.start()] == 'hash = "sha256:'
                            and text[match.end():match.end() + 1] == '"'):
                        continue
                elif kind == "digest" and lockfile_checksums:
                    start = text.rfind("\n", 0, match.start()) + 1
                    end = text.find("\n", match.end())
                    pin = _CARGO_LOCK_CHECKSUM.fullmatch(text[start:end if end >= 0 else len(text)])
                    if pin and pin.span(1) == (match.start() - start, match.end() - start):
                        continue
                if kind == "digest" and workflow_checksums:
                    start = text.rfind("\n", 0, match.start()) + 1
                    end = text.find("\n", match.end())
                    checksum_line = text[start:end if end >= 0 else len(text)]
                    checksum = (_CHECKSUM_ASSIGNMENT.fullmatch(checksum_line)
                                or _CHECKSUM_VERIFY.fullmatch(checksum_line))
                    if checksum and checksum.span(1) == (match.start() - start, match.end() - start):
                        continue
                if spans:
                    hits.append((field, kind, match.start(), match.end()))
                    continue
                line = text.count("\n", 0, match.start()) + 1
                column = match.start() - text.rfind("\n", 0, match.start())
                hits.append((field, kind, line, column))
    return hits


def scan(fields, *, item_exists=None, workflow_checksums=False, public=True, content_digests=(), release_checksums=False, test_vectors=False):
    hits = findings(fields, item_exists=item_exists, workflow_checksums=workflow_checksums,
                    public=public, content_digests=content_digests, release_checksums=release_checksums, test_vectors=test_vectors)
    if hits:
        raise Refused("public publication refused: " + "; ".join(
            f"{field}: {kind} at {line}:{column}" for field, kind, line, column in hits))


REDACTED = "[redacted]"


def redact(fields, *, item_exists=None, public=True):
    """Replace every guarded token with a marker instead of refusing the text.

    A DONE job's finished PR stayed a WIP placeholder because its summary named
    a tracker item and the guard refused the whole body; the PR title lint then
    failed every CI job. Metadata the job itself wrote is cheaper to sanitize
    than to strand. Returns (fields, [(field, kind), ...]) and proves the result
    with scan(), so a pattern redaction cannot remove still refuses."""
    item_exists = item_exists or item_checker()
    fields = list(fields)
    if public:
        _prefetch(item_exists, [text for _, text in fields])
    cleaned, removed = [], []
    for field, text in fields:
        hits = findings([(field, text)], item_exists=item_exists, public=public, spans=True)
        merged = []
        for _, kind, start, end in sorted(hits, key=lambda hit: hit[2]):
            removed.append((field, kind))
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in reversed(merged):
            text = text[:start] + REDACTED + text[end:]
        cleaned.append((field, text))
    scan(cleaned, item_exists=item_exists, public=public)
    return cleaned, removed


_INVENTORY = "docs/compatibility/legacy-name-contracts.json"


def inventory_digests(read, commit):
    """Prove line hashes from committed bytes, never from a filename alone."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate inventory key")
            result[key] = value
        return result
    try:
        document = json.loads(read("show", f"{commit}:{_INVENTORY}"), object_pairs_hook=unique)
        if set(document) != {"version", "files"} or type(document["version"]) is not int or document["version"] != 1:
            return ()
        if not isinstance(document["files"], dict):
            return ()
        allowed = set()
        for path, entry in document["files"].items():
            name = PurePosixPath(path)
            if name.is_absolute() or ".." in name.parts or str(name) != path or path == _INVENTORY:
                return ()
            if (not isinstance(entry, dict) or set(entry) != {"reason", "lines"}
                    or not isinstance(entry["reason"], str) or not entry["reason"].strip()
                    or not isinstance(entry["lines"], dict)):
                return ()
            counts = Counter(hashlib.sha256(line.encode()).hexdigest()
                             for line in read("show", f"{commit}:{path}").splitlines())
            for digest, count in entry["lines"].items():
                if (not re.fullmatch(r"[a-f0-9]{64}", digest) or type(count) is not int
                        or count < 1 or counts[digest] != count):
                    return ()
                allowed.add(digest)
        return allowed
    except Exception:
        return ()


def commits(read, base, head, *, item_exists=None, public=True, repo=None, forge="github"):
    """Scan branch-authored messages and additions, excluding imported history."""
    sha = r"[a-f0-9]{40}|[a-f0-9]{64}"
    if not re.fullmatch(sha, base or "") or not re.fullmatch(sha, head or ""):
        raise Refused("publication refused: commit range unproved")
    try:
        ancestor = read("merge-base", "--all", base, head).strip()
        if not re.fullmatch(sha, ancestor):
            raise ValueError("ambiguous or missing merge base")
        span = ancestor + ".." + head
        # Following all parents imports main's messages and additions through a
        # merge-forward. Only the branch's non-merge commits introduce work.
        options = ("--first-parent", "--no-merges")
        messages = read("log", *options, "--format=%B%x00", span)
        # Forcing text makes binary assets fail the caller's UTF-8 decode.
        patch = read("log", *options, "--format=%H", "--patch", "--unified=0",
                     "--no-ext-diff", "--no-textconv", "--no-renames", span)
    except Exception:
        raise Refused("publication refused: delta-unreadable") from None
    item_exists = item_exists or item_checker()
    if public:
        # One batch for the whole range; the per-hunk scans below then hit
        # the settled answers instead of a read per new token.
        _prefetch(item_exists, [messages, "\n".join(
            line[1:] for line in patch.splitlines() if line.startswith("+"))])
    scan(((f"commit {i}", msg) for i, msg in enumerate(messages.split("\0"), 1)),
         item_exists=item_exists, public=public)
    _scan_patch(read, patch, head, item_exists=item_exists, public=public,
                repo=repo, forge=forge)


def staged(read, message, *, public, repo=None, forge="github"):
    """Use Git's index (including an alternate index for a partial commit)."""
    item_exists = item_checker()
    scan([("commit message", message)], item_exists=item_exists, public=public)
    options = ("--unified=0", "--no-ext-diff", "--no-textconv", "--no-renames")
    patch = read("diff", "--cached", *options)
    merging = _merge_heads(read)
    if merging:
        # A merge's index differs from HEAD by everything the other side already
        # published, so merging main into a stale PR was refused for main's own
        # changelog lines. Only lines new to every parent are this commit's work.
        patch = _common_additions([patch] + [read("diff", "--cached", *options, parent)
                                             for parent in merging])
    # The empty revision makes post-image reads use :path from the same index.
    _scan_patch(read, patch, "", item_exists=item_exists, public=public,
                repo=repo, forge=forge)


def _merge_heads(read):
    """Return the other parents of a merge in progress, or none for a normal commit."""
    path = Path(read("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
    if not path.is_file():
        return []
    heads = path.read_text().split()
    if not heads or not all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head) for head in heads):
        raise ValueError("unreadable merge parents")
    return heads


def _added_lines(patch):
    """Map each file header to its added post-image lines in a --unified=0 patch."""
    added, header, number = {}, None, 0
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            header = None
        elif header is None and line.startswith("+++ "):
            header = line
            added.setdefault(header, {})
        elif line.startswith("@@ "):
            hunk = re.match(r"@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@", line)
            number = int(hunk[1]) if hunk else 0
        elif header is not None and line.startswith("+"):
            added[header][number] = line[1:]
            number += 1
    return added


def _common_additions(patches):
    """Rebuild a patch holding only the index lines that every parent lacks."""
    maps = [_added_lines(patch) for patch in patches]
    out = []
    for header, lines in maps[0].items():
        common = sorted(n for n in lines if all(n in other.get(header, {}) for other in maps[1:]))
        path = header[4:]
        out.append(f"diff --git {path} {path}")
        out.append(header)
        for index, number in enumerate(common):
            if not index or number != common[index - 1] + 1:
                out.append(f"@@ -0,0 +{number} @@")
            out.append("+" + lines[number])
    return "\n".join(out)


_SCRIPT_HASH = re.compile(r'\bhash[ \t]*=[ \t]*"sha256:([a-fA-F0-9]{64})"')


# Only grant the exception for canonical PEP 440 forms we can prove.
# Bound components below uv's integer limit and keep wildcards confined
# to equality comparisons. Compatible releases need at least two parts.
_NUMBER = r"[0-9]{1,18}"
_RELEASE = rf"{_NUMBER}(?:\.{_NUMBER})*"
_SCRIPT_VERSION = re.compile(
    rf"(?:({_NUMBER})!)?({_RELEASE})"
    rf"((?:(?:a|b|rc){_NUMBER})?(?:\.post{_NUMBER})?(?:\.dev{_NUMBER})?)"
)
_RELEASE_SPECIFIER = re.compile(
    rf"(?:(?:<=?|>=?){_RELEASE}|(?:==|!=){_RELEASE}(?:\.\*)?|~={_NUMBER}\.{_RELEASE})"
)


_SCRIPT_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SCRIPT_MARKER = re.compile(rf"python_(?:full_)?version (?:==|!=|<=?|>=?) '{_RELEASE}'")


def _script_specifiers(value):
    return isinstance(value, str) and all(
        _RELEASE_SPECIFIER.fullmatch(part.strip(" ")) for part in value.split(",")
    )


def _script_dependencies(entries, allowed):
    if not isinstance(entries, list):
        raise ValueError
    for dep in entries:
        if (not isinstance(dep, dict) or dep.keys() - allowed
                or not _SCRIPT_NAME.fullmatch(dep["name"])):
            raise ValueError
        if "specifier" in dep and not _script_specifiers(dep["specifier"]):
            raise ValueError
        if "marker" in dep and not _SCRIPT_MARKER.fullmatch(dep["marker"]):
            raise ValueError
        if "extra" in dep:
            extras = dep["extra"]
            if (not isinstance(extras, list) or not extras
                    or not all(_SCRIPT_NAME.fullmatch(name) for name in extras)):
                raise ValueError


def _script_targets(entries):
    _script_dependencies(entries, {"name", "extra", "marker"})
    names = {dep["name"] for dep in entries}
    # uv rejects duplicate edges within a group. Leave repeated targets
    # with different markers or extras outside this subset too.
    if len(names) != len(entries):
        raise ValueError
    return names


_SCRIPT_URL = re.compile(
    r"https://files\.pythonhosted\.org/packages/"
    r"(?:[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*/)*([^/]+)"
)
# Python 3.14 can normalize 24:00:00 to midnight on the following day.
_SCRIPT_UPLOAD = re.compile(
    r"\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d(?:\.\d{1,3})?Z", re.ASCII
)
_PLATFORM = (
    r"(?:win32|win_(?:amd64|arm64)|macosx_[0-9]{1,2}_[0-9]{1,2}_(?:x86_64|arm64)"
    r"|(?:manylinux(?:1|2010|2014)|(?:manylinux|musllinux)_[0-9]{1,2}_[0-9]{1,2})"
    r"_(?:x86_64|aarch64|i686))"
)
_SCRIPT_WHEEL = re.compile(
    rf"-(?:(?:py2\.)?py3-none-any|(?P<cp>cp3[0-9]{{1,2}})-(?:abi3|(?P=cp)t?)-"
    rf"{_PLATFORM}(?:\.{_PLATFORM})*)\.whl"
)


def _script_artifact(artifact, stem, urls, *, wheel):
    """Accept normalized tarballs and pure Python or CPython wheels without build tags."""
    if (artifact.keys() - {"url", "hash", "size", "upload-time"}
            or not re.fullmatch(r"sha256:[a-fA-F0-9]{64}", artifact["hash"])
            or type(artifact["size"]) is not int or not 0 <= artifact["size"] < 2**63):
        raise ValueError
    if "upload-time" in artifact:
        stamp = artifact["upload-time"]
        if not _SCRIPT_UPLOAD.fullmatch(stamp):
            raise ValueError
        datetime.fromisoformat(stamp)

    # Check raw path components before any URL normalization can hide empty
    # segments, traversal or encoded separators.
    match = _SCRIPT_URL.fullmatch(artifact["url"])
    if not match or not match[1].startswith(stem) or artifact["url"] in urls:
        raise ValueError
    urls.add(artifact["url"])
    suffix = match[1][len(stem):]
    if wheel:
        if not _SCRIPT_WHEEL.fullmatch(suffix):
            raise ValueError
    elif suffix != ".tar.gz":
        raise ValueError
    artifact["hash"] = False


def _script_version_key(version):
    """Compare the supported PEP 440 subset as uv does, excluding local versions."""
    match = _SCRIPT_VERSION.fullmatch(version)
    if not match:
        raise ValueError
    epoch, release, suffix = match.groups()
    parts = [int(part) for part in release.split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    suffix = re.sub(r"[0-9]+", lambda m: str(int(m[0])), suffix)
    return int(epoch or 0), tuple(parts), suffix


def _script_hash_spans(text):
    """Prove literal positions for the supported uv v1 revision 3 subset.

    Require a manifest, release constraints, registry packages and at least
    one artifact per package. Only allow signed TOML nonnegative sizes and
    optional UTC timestamps with second or millisecond precision.

    Require unique artifact URLs across the lock, even for identical records,
    so no metadata conflict can be hidden by choosing one occurrence. Like
    the uv 0.12.0 frozen reader, accept self references and requests for
    undeclared extras. We check structure without resolving the manifest,
    evaluating markers or verifying remote artifacts.
    """
    lock = tomllib.loads(text)
    # Only supported marker comparisons need apostrophes inside a TOML string.
    outside_markers = re.sub(rf'\bmarker[ \t]*=[ \t]*"{_SCRIPT_MARKER.pattern}"', "", text)
    if ("#" in text or "\\" in text or '"""' in text or "'" in outside_markers
            or lock.keys() - {"version", "revision", "requires-python", "manifest", "package"}
            or type(lock["version"]) is not int or lock["version"] != 1
            or type(lock["revision"]) is not int or lock["revision"] != 3
            or not _script_specifiers(lock["requires-python"])
            or lock["manifest"].keys() != {"requirements"}
            or not isinstance(lock["package"], list) or not lock["package"]):
        raise ValueError
    _script_dependencies(lock["manifest"]["requirements"], {"name", "specifier", "marker", "extra"})
    versions_by_name = {}
    targets = set()
    urls = set()
    for package in lock["package"]:
        if (package.keys() - {"name", "version", "source", "dependencies", "optional-dependencies",
                              "sdist", "wheels"}
                or not _SCRIPT_NAME.fullmatch(package["name"])
                or package["source"] != {"registry": "https://pypi.org/simple"}):
            raise ValueError
        # uv keys packages by normalized name, version and source. Names
        # are already canonical here and only one registry is admitted.
        versions = versions_by_name.setdefault(package["name"], set())
        version = _script_version_key(package["version"])
        if version in versions:
            raise ValueError
        versions.add(version)
        targets.update(_script_targets(package.get("dependencies", [])))
        for name, deps in package.get("optional-dependencies", {}).items():
            if not _SCRIPT_NAME.fullmatch(name):
                raise ValueError
            targets.update(_script_targets(deps))
        wheels = package.get("wheels", [])
        if not isinstance(wheels, list) or not (wheels or "sdist" in package):
            raise ValueError
        stem = package["name"].replace("-", "_") + "-" + package["version"]
        for artifact in wheels:
            _script_artifact(artifact, stem, urls, wheel=True)
        if "sdist" in package:
            _script_artifact(package["sdist"], stem, urls, wheel=False)

    # Manifest requirements describe resolver inputs. Package edges omit
    # version and source, so even a later record can make a target ambiguous.
    if any(len(versions_by_name.get(name, ())) != 1 for name in targets):
        raise ValueError

    # tomllib has no source locations. Replacing just the candidate assignments
    # must change exactly the validated leaves and nothing else in the tree.
    if tomllib.loads(_SCRIPT_HASH.sub("hash = false", text)) != lock:
        raise ValueError
    return {match.span(1) for match in _SCRIPT_HASH.finditer(text)}


def _scan_script_lock(read, commit, path, item_exists):
    try:
        script = path.removesuffix(".lock")
        if (PurePosixPath(script).suffix != ".py"
                or path.startswith("/") or ".." in PurePosixPath(path).parts):
            raise ValueError
        paths = ("--", ":(literal)" + script, ":(literal)" + path)
        # An intent-to-add entry looks like a staged empty file in ls-files,
        # but only a genuinely staged file survives in the commit tree.
        tree = commit or read("write-tree").strip()
        entries = read("ls-tree", "-z", tree, *paths)
        modes = {}
        for entry in entries.removesuffix("\0").split("\0"):
            meta, name = entry.split("\t", 1)
            mode, kind, oid = meta.split()
            if mode not in ("100644", "100755") or kind != "blob" or name in modes:
                raise ValueError
            modes[name] = oid
        if modes.keys() != {script, path}:
            raise ValueError
        if not commit and read("hash-object", "--no-filters", "--", path).strip() != modes[path]:
            raise ValueError
        text = read("show", f"{tree}:{path}")
        spans = _script_hash_spans(text)
    except Exception:
        raise Refused("public publication refused: unproved script lock digest") from None

    for field, kind, start, end in findings([("script lock", text)], item_exists=item_exists, spans=True):
        if kind != "digest" or (start, end) not in spans:
            line = text.count("\n", 0, start) + 1
            column = start - text.rfind("\n", 0, start)
            raise Refused(f"public publication refused: {field}: {kind} at {line}:{column}")
    return text.splitlines()


# Public archive pins from intigraph/desire-path releases/download/v0.19.2/checksums.txt.
# Keep the trust root outside the candidate tree. The offline test reconstructs
# the published manifest, including the two archives outside this policy.
DARWIN_AMD64_SHA256 = "9c95c94879a0b73b458bc18765488072217072f3221ca4cf23236943ab68c837"
DARWIN_ARM64_SHA256 = "ee10b38e942c16bd0a060718861798e76f5b7efe53765e22c92e5302cc6b191b"
LINUX_AMD64_SHA256 = "4177afb13736e722b6bd5022dea44d0dd798b11ffe4b51fab5d645eb36e3378f"
LINUX_ARM64_SHA256 = "e3f14db721124e3c0b144c8e29b7dfe398ab8ed893eff9067b9c959aa06f5b4f"
_DESIRE_PATH_SUMS = {
    "darwin_amd64": DARWIN_AMD64_SHA256,
    "darwin_arm64": DARWIN_ARM64_SHA256,
    "linux_amd64": LINUX_AMD64_SHA256,
    "linux_arm64": LINUX_ARM64_SHA256,
}
_TAMBO_PINS = "builtins/pins.toml"
_TAMBO_CREW = "src/crew.rs"

# Reviewed against the wheel and SHA256SUMS from the public v0.68.0 release.
SHANTYTOWN_WHEEL_SHA256 = "65afe6579c1c616307f3768503006d4f2a7cdb0f06d4b9dea3a2c7ad5f0226ee"
_WHEEL_PIN = (
    'const SHANTYTOWN_VERSION: &str = "0.68.0";',
    'const SHANTYTOWN_WHEEL_SHA256: &str =',
    f'    "{SHANTYTOWN_WHEEL_SHA256}";',
)
_WHEEL_DOWNLOAD = """    let wheel = download
        .path()
        .join(format!("shantytown-{SHANTYTOWN_VERSION}-py3-none-any.whl"));
    download_https(
        &format!(
            "https://github.com/intigraph/shantytown/releases/download/v{SHANTYTOWN_VERSION}/shantytown-{SHANTYTOWN_VERSION}-py3-none-any.whl"
        ),
        &wheel,
    )?;
    verify_fixed_checksum(&wheel, SHANTYTOWN_WHEEL_SHA256, "Shantytown wheel")?;"""


def tambo_release_target(repo, forge):
    from .publication_providers import GitHub, lookup
    return repo == "intigraph/tambo" and isinstance(lookup(forge), GitHub)


def _wheel_checksum_lines(read, commit):
    """Prove the split Rust literal even when only its value is in the hunk."""
    try:
        text = read("show", f"{commit}:{_TAMBO_CREW}")
    except Exception:
        return {}
    # Reject ambiguous declarations instead of picking a matching copy.
    for name in ("SHANTYTOWN_VERSION", "SHANTYTOWN_WHEEL_SHA256"):
        if len(re.findall(r"\bconst\s+" + name + r"\b", text)) != 1:
            return {}
    lines = text.split("\n")
    if _WHEEL_PIN[0] not in lines:
        return {}
    start = lines.index(_WHEEL_PIN[0])
    if tuple(lines[start:start + 3]) != _WHEEL_PIN:
        return {}
    # A second URL or a commented-out copy cannot establish the download.
    if text.count("shantytown-{SHANTYTOWN_VERSION}-py3-none-any.whl") != 2:
        return {}
    before, found, _ = text.partition("\n" + _WHEEL_DOWNLOAD + "\n")
    if not found or "/*" in before or 'r#"' in before:
        return {}
    literal = _WHEEL_PIN[2]
    return {start + 3: (literal, literal.index(SHANTYTOWN_WHEEL_SHA256) + 1)}


def _tambo_checksum_lines(read, commit):
    """Bind canonical target assignments to the parsed package and release."""
    try:
        text = read("show", f"{commit}:{_TAMBO_PINS}")
        package = tomllib.loads(text).get("desire-path", {})
    except Exception:
        raise Refused("public publication refused: unreadable release pins") from None
    if isinstance(package, dict) and "sha256" not in package:
        return {}
    expected = {
        "repo": "intigraph/desire-path",
        "tag": "v{version}",
        "version": "0.19.2",
        "revision": "9c0e11c4978bfb36b327362dfbe9af3415f25a6c",
        "asset": "desire-path_{version}_{target}.tar.gz",
        "sums_asset": "checksums.txt",
        "sha256": _DESIRE_PATH_SUMS,
    }
    if package != expected and package != dict(expected, program="dp"):
        raise Refused("public publication refused: unproved release digest")
    # A multiline string could contain a second, apparent table and assignments.
    if '"""' in text or "'" * 3 in text:
        return {}
    proven = {}
    active = False
    for number, line in enumerate(text.split("\n"), 1):
        if line.lstrip().startswith("["):
            active = line.strip() == "[desire-path.sha256]"
        elif active:
            match = re.fullmatch(r'[ \t]*([a-z0-9_]+)[ \t]*=[ \t]*"([a-f0-9]{64})"[ \t]*', line)
            if match and _DESIRE_PATH_SUMS.get(match[1]) == match[2]:
                proven[number] = (line, match.start(2) + 1)
    return proven


def _scan_patch(read, patch, head, *, item_exists, public, repo=None, forge="github"):
    sha = r"[a-f0-9]{40}|[a-f0-9]{64}"
    additions = []
    in_hunk = False
    workflow = False
    path = ""
    commit = head
    new_line = 0
    proven_literals = set()
    post_images = {}
    script_lines = None
    pending_script = False
    pin_lines = {}

    def prove_literal(value, number):
        proof = pin_lines.get(number)
        if proof and proof[0] == value:
            proven_literals.add((len(additions), proof[1]))
            return
        if path == _TAMBO_PINS:
            return
        literal = re.fullmatch(r'\s*"([a-f0-9]{64})",?\s*', value, re.I)
        if not literal:
            return
        key = (commit, path)
        if key not in post_images:
            try:
                text = read("show", f"{commit}:{path}")
                post_images[key] = (text.splitlines(keepends=True), _asserted_checksums(text))
            except Exception:
                post_images[key] = ([], set())
        lines, spans = post_images[key]
        if not 1 <= number <= len(lines) or lines[number - 1].rstrip('\r\n') != value:
            return
        offset = sum(map(len, lines[:number - 1]))
        if (offset + literal.start(1), offset + literal.end(1)) in spans:
            proven_literals.add((len(additions), literal.start(1) + 1))

    def flush():
        # Empty and binary additions can have a diff header but no +++ line.
        if pending_script:
            raise Refused("public publication refused: missing script lock post-image")
        hits = findings([("added lines", "\n".join(additions))], item_exists=item_exists,
             workflow_checksums=workflow, release_checksums=path != _TAMBO_PINS,
             public=public, test_vectors=test_path(path),
             lockfile_checksums=lockfile_kind(path),
             content_digests=inventory_digests(read, commit) if path == _INVENTORY else ())
        hits = [hit for hit in hits
                if not (hit[1] == "digest" and (hit[2], hit[3]) in proven_literals)]
        if hits:
            raise Refused("public publication refused: " + "; ".join(
                f"{field}: {kind} at {line}:{column}" for field, kind, line, column in hits))
        additions.clear()
        proven_literals.clear()

    for line in patch.splitlines():
        if re.fullmatch(sha, line):
            flush()
            commit = line
            in_hunk = False
        elif line.startswith("diff --git "):
            flush()
            in_hunk = False
            workflow = False
            path = ""
            script_lines = None
            pending_script = public and line.endswith((".py.lock", '.py.lock"'))
        elif pending_script and line.startswith("deleted file mode "):
            pending_script = False
        elif not in_hunk and line.startswith("+++ b/"):
            path = line[6:].removesuffix("\t")
            pin_lines = {}
            if public and tambo_release_target(repo, forge):
                if path == _TAMBO_PINS:
                    pin_lines = _tambo_checksum_lines(read, commit)
                elif path == _TAMBO_CREW:
                    pin_lines = _wheel_checksum_lines(read, commit)
            if public and path.endswith(".py.lock"):
                script_lines = _scan_script_lock(read, commit, path, item_exists)
                pending_script = False
            workflow = (path.startswith(".github/workflows/")
                        and path.endswith((".yml", ".yaml")))
        elif line.startswith("@@ "):
            flush()
            hunk = re.match(r"@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@", line)
            new_line = int(hunk[1]) if hunk else 0
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            if script_lines is not None:
                if not 1 <= new_line <= len(script_lines) or line[1:] != script_lines[new_line - 1]:
                    raise Refused("public publication refused: script lock patch mismatch")
            else:
                additions.append(line[1:])
                prove_literal(line[1:], new_line)
            new_line += 1
        elif in_hunk and line.startswith(" "):
            new_line += 1
    flush()


def check_push(checkout, urls, src, dst, *, run):
    """Check effective forge push destinations before any peer receives work."""
    from .forgejo import parse_remote
    from .pr_preflight import github, GitHubError
    from .publication_providers import from_host

    def read(*args):
        rc, out = run(checkout, *args)
        if rc:
            raise Refused("publication refused: Git range read failed")
        return out

    item_exists = item_checker()
    for url in urls:
        parsed = parse_remote(url)
        if not parsed or not from_host(parsed[0]).cli_transport:
            continue
        repo = "/".join(parsed[1:])
        public = public_target(github, repo, forge="github")
        head = read("rev-parse", "--verify", src + "^{commit}").strip()
        try:
            remote = github(f"repos/{repo}/commits/{quote(dst, safe='')}")
        except GitHubError as error:
            if error.status not in (404, 422):
                raise Refused("publication refused: destination history unreadable") from None
            info = github(f"repos/{repo}")
            default = info.get("default_branch")
            if not isinstance(default, str) or not default:
                raise Refused("publication refused: destination history unreadable")
            remote = github(f"repos/{repo}/commits/{quote(default, safe='')}")
        base = remote.get("sha") if isinstance(remote, dict) else None
        if not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}", base):
            raise Refused("publication refused: destination history unreadable")
        read("fetch", "--no-tags", url, base)
        commits(read, base, head, item_exists=item_exists, public=public, repo=repo,
                forge=from_host(parsed[0]).name)
