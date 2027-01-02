"""Advisory forge overlap inventory and guarded PR creation (aegis-26m).

Explicit lineage trailers authorize predecessor retirement after verified publish.
Overlap is information, never permission to create or merge. Optional dispositions
are checked as annotations, and cannot block opening a ready PR.

# arming: agent-invoked -- st repo pr is the explicit foreground creation path.
"""
from __future__ import annotations

from . import publication_providers as providers
from .deployment_values import forge_value

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from http.client import IncompleteRead
import json
import os
import random
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit, parse_qsl, urlencode
import urllib.request
import urllib.error

from .forgejo import parse_remote
from .job_names import looks_like_job


class Refused(ValueError):
    pass


class MissingBranch(Refused):
    def __init__(self, branch):
        self.branch = branch
        super().__init__("push the exact candidate branch and fetch its base before "
                         f"preflight (forge has no branch {branch})")


class Indeterminate(Refused):
    """A create may have committed; never suggest a blind retry."""


class CandidateChanged(Refused):
    """The source changed between the two candidate reads. Both reads ride on
    the refusal: an ending recorded only the message, so nobody could tell a
    moved head from main advancing under an unchanged, pushed head."""

    def __init__(self, first, final):
        self.candidates = {"first": first, "final": final}
        super().__init__("candidate changed; rerun preflight on the intended source")


def base_moved_only(first, final):
    """Only the live base SHA (and the base...head file list it yields) moved.
    A PR landing on the base mid-preflight is not a change to the candidate."""
    same = ("head", "head_ref", "base_ref")
    return (first["base"] != final["base"]
            and all(first[key] == final[key] for key in same))


class GitHubError(Refused):
    """A failed `gh api` call, with the call, exit status, HTTP status and a
    redacted stderr tail. aegis-za4f.15: two jobs stranded committed work behind
    an opaque "forge API failed; outcome unverified" that named no call and no
    status, so nobody could tell an unpushed branch (commits/<ref> 404/422) from
    missing job credentials (gh exits 4) from a real outage."""

    def __init__(self, method, path, returncode, status, stderr):
        self.method, self.path, self.returncode = method, path, returncode
        self.status, self.stderr = status, stderr
        super().__init__(f"forge API failed: {method} {path} -> exit {returncode}, "
                         f"HTTP {status if status is not None else 'none'}"
                         + (f"; stderr: {stderr}" if stderr else "")
                         + "; outcome unverified")

    def detail(self):
        return {"call": f"gh api --method {self.method} {self.path}",
                "exit": self.returncode, "http_status": self.status, "stderr": self.stderr}


# gh echoes neither tokens nor request bodies on error, but a proxy or a future
# gh might; redact every GitHub token shape and auth header before it reaches a
# job report that is posted on an item.
_SECRET = (re.compile(r"(?i:authorization)\s*:\s*(?:(?i:bearer|token|basic)\s+)?\S+"),
           re.compile(r"(?i:token)\s*[:=]\s*\S+"),
           re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"))
_HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")


def _redact(text):
    text = text or ""
    for pattern in _SECRET:
        text = pattern.sub("[redacted]", text)
    return " ".join(text.split())[-400:]


def github(path, body=None, *, method=None):
    method = method or ("GET" if body is None else "POST")
    argv = ["gh", "api", "--method", method, path]
    if body is not None:
        argv += ["--input", "-"]
    result = subprocess.run(argv, input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, timeout=45)
    if result.returncode:
        status = _HTTP_STATUS.search(result.stderr or "")
        raise GitHubError(method, path, result.returncode,
                          int(status[1]) if status else None, _redact(result.stderr))
    try:
        return json.loads(result.stdout)
    except ValueError as error:
        raise Refused("forge returned invalid JSON") from error


class ForgejoError(GitHubError):
    def detail(self):
        return {"call": f"forge {self.method} {self.path}",
                "http_status": self.status, "stderr": self.stderr}


class _NoForgeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Credentials and repository binding must not follow a redirect.
        return None


# A rate-limiting proxy in front of the forge answers 429 when the shared
# per-IP budget is spent; one such answer on an idempotent read used to fail a
# whole end-of-job publication. Retry only reads, within a small fixed budget,
# so a write is never replayed and a persistent limit still fails promptly.
_RETRY_STATUSES = {429: "rate limited", 503: "unavailable"}
_RETRY_METHODS = frozenset({"GET", "HEAD"})
_RETRY_ATTEMPTS = 4
_RETRY_AFTER_CAP = 10.0
_RETRY_TOTAL_CAP = 30.0
_RETRY_BASE = 0.5
_sleep = time.sleep
_clock = time.monotonic
_jitter = random.random


def _retry_after(headers, *, now=None):
    """Seconds named by Retry-After (delta-seconds or HTTP-date), else None."""
    value = (headers.get("Retry-After") if headers is not None else None) or ""
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,9}", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def _retry_wait(error, attempt):
    named = _retry_after(getattr(error, "headers", None))
    if named is not None:
        return min(named, _RETRY_AFTER_CAP)
    # Full jitter: crew jobs share one source IP, so lock-step retries would
    # spend the proxy's budget together again.
    return min(_RETRY_BASE * (2 ** (attempt - 1)) * (0.5 + _jitter()), _RETRY_AFTER_CAP)


DIFF_LIMIT = 4 * 1024 * 1024


class _UnreadableResponse(Refused):
    def __init__(self, error):
        self.shape = "truncated" if isinstance(error, IncompleteRead) else "invalid-json"
        super().__init__("forge response unverified: " + type(error).__name__)


class ForgejoAPI:
    """Bind requests to the checkout's forge, retaining exact-head create checks."""
    def __init__(self, host, *, environ=None):
        self.host = host
        self.environ = os.environ if environ is None else environ
        self.base = (forge_value("URL", self.environ) or f"http://{host}").rstrip("/")
        raw_aliases = forge_value("HOST_ALIASES", self.environ).strip()
        aliases = [alias.strip().lower() for alias in raw_aliases.split(",")] if raw_aliases else []
        for alias in aliases:
            if (len(alias) > 253 or not all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in alias.split("."))):
                raise Refused("SHANTY_FORGE_HOST_ALIASES requires exact hostnames without ports or wildcards")
        # Aliases authorize origin identity only; requests retain the configured base.
        self.origin_hosts = frozenset([urlsplit(self.base).hostname, *aliases])
        if host.lower() not in self.origin_hosts:
            raise Refused("forge API URL does not match origin host")

    def __call__(self, path, body=None, *, method=None, raw=False, timeout=45, counted=False):
        """`counted` returns (value, total): the forge's own row count for a
        paged list, from X-Total-Count, or None when it sends no usable one."""
        parsed = urlsplit(path)
        params = [("limit" if k == "per_page" else k, v)
                  for k, v in parse_qsl(parsed.query)]
        url = self.base + "/api/v1/" + parsed.path
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        from .forgejo_auth import token as read_token, CredentialError
        try:
            token = read_token(self.environ)
        except CredentialError as error:
            raise Refused(str(error)) from None
        if token:
            headers["Authorization"] = "token " + token
        request = urllib.request.Request(url, headers=headers,
                    data=json.dumps(body).encode() if body is not None else None,
                    method=method or ("POST" if body is not None else "GET"))
        retryable = request.method in _RETRY_METHODS
        started = _clock()
        attempt = 1
        while True:
            try:
                return self._open(request, raw=raw, timeout=timeout, counted=counted)
            except urllib.error.HTTPError as error:
                reason = _RETRY_STATUSES.get(error.code)
                if reason is None or not retryable:
                    raise ForgejoError(request.method, path, 1, error.code,
                                       "forge request rejected") from None
                wait = _retry_wait(error, attempt)
                error.close()
                if (attempt >= _RETRY_ATTEMPTS
                        or _clock() - started + wait > _RETRY_TOTAL_CAP):
                    raise ForgejoError(request.method, path, 1, error.code,
                                       f"{reason} ({error.code}) after {attempt} attempts"
                                       ) from None
                # The path carries no credential; the token is only a header.
                print(f"forge {request.method} {parsed.path}: HTTP {error.code}; "
                      f"retry {attempt + 1}/{_RETRY_ATTEMPTS} in {wait:.1f}s",
                      file=sys.stderr)
                _sleep(wait)
                attempt += 1

    def _open(self, request, *, raw, timeout, counted):
        try:
            with urllib.request.build_opener(_NoForgeRedirect).open(request, timeout=timeout) as response:
                if raw:
                    data = response.read(DIFF_LIMIT + 1)
                    if len(data) > DIFF_LIMIT:
                        raise Refused("forge diff exceeds read bound; response UNKNOWN")
                    return data.decode('utf-8')
                value = json.load(response)
                if not counted:
                    return value
                total = response.headers.get("X-Total-Count") or ""
                return value, int(total) if re.fullmatch(r"[0-9]{1,9}", total) else None
        except urllib.error.HTTPError:
            raise
        except (IncompleteRead, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise _UnreadableResponse(error) from None
        except (ValueError, OSError) as error:
            raise Refused("forge response unverified: " + type(error).__name__) from None


def canonical_identity(api, repo, *, require_private=None):
    """Refuse aliases before POST: a redirect can create under another slug."""
    identity = api(f"repos/{repo}")
    if (not isinstance(identity, dict) or type(identity.get("id")) is not int
            or identity["id"] <= 0 or not isinstance(identity.get("full_name"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", identity["full_name"])):
        raise Refused("canonical repository identity unverified; no PR creation attempted")
    canonical = identity["full_name"]
    if canonical != repo:
        raise Refused(f"repository {repo} now resolves to {canonical}; use the canonical "
                      "slug and matching origin; no PR creation attempted")
    if require_private:
        from . import publication_text
        try:
            if publication_text.target_visibility(identity, repo, forge=require_private):
                raise Refused("publication refused: target visibility changed")
        except publication_text.Refused as error:
            raise Refused(str(error)) from None
    return identity["id"]


def _page_shape(batch):
    if batch is None:
        return "null"
    if isinstance(batch, list):
        return "oversized-list"
    if isinstance(batch, dict):
        return "object"
    return "scalar"


def pages(api, path, *, maximum=3200):
    rows = []
    short_page_terminal = providers.for_client(api).short_page_terminal
    seen = set()
    comments = {} if not short_page_terminal and urlsplit(path).path.endswith("/comments") else None
    endpoint = urlsplit(path).path.rsplit("/", 1)[-1]

    def detail(page, shape):
        # Paths, query strings and rejected payloads can contain private text.
        if short_page_terminal or endpoint not in ("timeline", "comments"):
            return ""
        return f" endpoint={endpoint} page={page} shape={shape}"

    # Forgejo may cap limit below 100; only an empty page proves exhaustion.
    # Allow even one-row pages, but bound requests and refuse repeated pages.
    page_bound = maximum + 1 if not short_page_terminal else maximum // 100 + 1
    for page in range(1, page_bound + 1):
        repeated = detail(page, "repeated-list")
        join = "&" if "?" in path else "?"
        for _ in range(3):
            try:
                batch = api(f"{path}{join}per_page=100&page={page}")
            except ForgejoError as error:
                context = detail(page, f"http-{error.status}")
                if not context:
                    raise
                raise ForgejoError("GET", context.strip(), error.returncode, error.status,
                                   "forge request rejected") from None
            except _UnreadableResponse as error:
                raise Refused(str(error) + detail(page, error.shape)) from None
            if not isinstance(batch, list) or len(batch) > 100:
                raise Refused("invalid or incomplete paginated inventory"
                              + detail(page, _page_shape(batch)))
            if comments is None or not batch:
                break
            # A stale page can hide a later verdict. Retry the same offset
            # before advancing, even when volatile fields changed on replay.
            new = []
            for row in batch:
                key = row.get("id") if isinstance(row, dict) else None
                if type(key) is not int or key <= 0:
                    raise Refused("comment identity unproved" + detail(page, "list"))
                if key in comments:
                    if comments[key].get("body") != row.get("body"):
                        raise Refused("comment changed during pagination" + detail(page, "list"))
                    continue
                comments[key] = row
                new.append(row)
            if new:
                batch = new
                break
        else:
            raise Refused("inventory repeated a page; cannot prove completeness" + repeated)
        if not short_page_terminal and comments is None and batch:
            fingerprint = json.dumps(batch, sort_keys=True)
            if fingerprint in seen:
                raise Refused("inventory repeated a page; cannot prove completeness" + repeated)
            seen.add(fingerprint)
        rows.extend(batch)
        if len(rows) >= maximum:
            raise Refused("inventory reached its coverage bound; cannot prove completeness" + detail(page, "list"))
        if not batch or short_page_terminal and len(batch) < 100:
            return rows
    raise Refused("inventory pagination did not terminate")


# Bot identities plus specific generated branch/title pairs; advisory only.
AUTOMATION = {"release-plz[bot]", "release-please[bot]", "github-actions[bot]",
              "ledger-bot[bot]", "ledger-bot"}


def automation(pull):
    """Recognize automation with Bot identities or specific generated metadata.

    Release tools may use an operator token and appear as User, not Bot. This
    exclusion only reduces overlap advice; it grants no write/merge authority.
    """
    user = pull.get("user") or {}
    head = pull.get("head")
    ref = head.get("ref", "") if isinstance(head, dict) else ""
    title = pull.get("title", "")
    if not isinstance(ref, str) or not isinstance(title, str):
        return False
    generated_release = (
        re.fullmatch(r"release-plz-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z", ref)
        and re.fullmatch(r"chore(?:\([^()]+\))?: release(?: .+)?", title)
    )
    generated_ledger = (ref.startswith(("ledger/", "ledger-"))
                        and re.match(r"chore\(ledger\): ", title))
    if generated_release or generated_ledger:
        return True
    if not isinstance(user, dict):
        return False
    login = user.get("login")
    if not isinstance(login, str) or login not in AUTOMATION or user.get("type") != "Bot":
        return False
    if login == "github-actions[bot]":
        return ref.startswith(("release-plz-", "release-please--", "ledger/", "ledger-"))
    return True


def candidate_prs(api, repo, head_ref):
    """Separate duplicate-write check; no file/overlap coverage required."""
    path = f"repos/{repo}/pulls?state=open"
    if not providers.for_client(api).branch_refs:
        path += "&head=" + quote(repo.split("/")[0] + ":" + head_ref, safe="")
    rows = pages(api, path)
    found = []
    for row in rows:
        try:
            if row["head"]["ref"] == head_ref and (row["head"].get("repo") or {}).get("full_name") == repo:
                if type(row["number"]) is not int:
                    raise Refused("duplicate PR identity unverified")
                found.append(row["number"])
        except (KeyError, TypeError, AttributeError) as error:
            raise Refused("duplicate PR inventory unverified") from error
    return found


def inventory(api, repo):
    pulls = pages(api, f"repos/{repo}/pulls?state=open")
    result = []
    seen = set()
    for pull in pulls:
        if not isinstance(pull, dict):
            raise Refused("invalid PR inventory row")
        number = pull.get("number")
        if not isinstance(number, int) or number in seen:
            raise Refused("missing/duplicate PR in inventory")
        seen.add(number)
        path = f"repos/{repo}/pulls/{number}"
        detail = api(path)
        if automation(detail):
            continue
        files = pages(api, path + "/files", maximum=3000)
        again = api(path)
        try:
            head = detail["head"]["sha"]
            if (not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head)
                    or not isinstance(detail["head"]["ref"], str) or not detail["head"]["ref"]
                    or type(detail["changed_files"]) is not int):
                raise Refused("invalid PR head/file metadata")
            if (detail["state"] != "open" or again["state"] != "open"
                    or head != again["head"]["sha"]
                    or detail["changed_files"] != len(files)
                    or again["changed_files"] != len(files)):
                raise Refused("PR changed or file inventory is incomplete")
            if any(not isinstance(row, dict) or not isinstance(row.get("filename"), str)
                   or not row["filename"]
                   for row in files):
                raise Refused("missing changed-file name")
            if len({row["filename"] for row in files}) != len(files):
                raise Refused("duplicate changed-file metadata")
            names = {name for row in files for name in
                     (row.get("filename"), row.get("previous_filename")) if name}
            if any(not isinstance(name, str) for name in names):
                raise Refused("invalid changed-file name")
            result.append({"number": number, "head": head,
                           "head_ref": detail["head"]["ref"],
                           "head_repo": (detail["head"].get("repo") or {}).get("full_name"),
                           "base": detail["base"]["sha"],
                           "base_ref": detail["base"]["ref"],
                           "body": detail.get("body") or "", "title": detail["title"],
                           "draft": bool(detail.get("draft")), "files": sorted(names)})
        except (KeyError, TypeError) as error:
            raise Refused("incomplete PR metadata") from error
    return sorted(result, key=lambda row: row["number"])


def git(checkout, *args):
    from .ephemeral import _push_timeout
    r = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True,
                       text=True, timeout=_push_timeout() if args and args[0] == "push" else 30)
    if r.returncode:
        raise Refused("git candidate could not be verified: " + args[0])
    return r.stdout if "-z" in args or args[0] in {"show", "log"} else r.stdout.strip()


def verify_origin(checkout, repo, api):
    """A mapped owner move still needs the forge's same-ID redirect proof."""
    parsed = parse_remote(git(checkout, "remote", "get-url", "origin"))
    if providers.for_client(api).job_token:
        # Lifecycle clients use the canonical API host, while SSH checkouts can
        # use a declared alias. Reuse the same validated identity set here.
        if (parsed is None or parsed[0].lower() not in api.origin_hosts
                or parsed[1:] != tuple(repo.split("/"))):
            raise Refused("candidate origin does not match requested forge repository")
        return
    if parsed == ("github.com", *repo.split("/")):
        return
    fix = ("candidate origin does not match the requested forge repository; "
           "stack mapping and redirect must both be verified; use: git -C "
           + shlex.quote(str(checkout)) + " remote set-url origin "
           + shlex.quote(f"https://github.com/{repo}.git"))
    if parsed is None or parsed[0] != "github.com":
        raise Refused(fix)
    origin = "/".join(parsed[1:])
    # Optional deployment helper: exact origins work without it. Never widen an
    # unknown mapping into an owner-name heuristic (aegis-udp).
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    helper = data / "aegis-exec-src/scripts/lib/stack_repos.py"
    from .deployment_values import fleet_script
    try:
        helper = fleet_script("scripts/lib/stack_repos.py", helper)
    except ValueError as error:
        raise Refused(f"{error}; {fix}") from error
    try:
        mapping = subprocess.run([sys.executable, str(helper), "canonical", origin],
                                 capture_output=True, text=True, timeout=5)
        if mapping.returncode or mapping.stdout.strip() != repo:
            raise Refused(fix)
        expected_id = canonical_identity(api, repo)
        redirect = api(f"repos/{origin}")
        if (not isinstance(redirect, dict) or type(redirect.get("id")) is not int
                or redirect["id"] != expected_id or redirect.get("full_name") != repo):
            raise Refused(fix)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Refused(fix) from error


# What st itself writes into a job worktree (aegis-za4f.15). Jobs stranded
# committed work because preflight refused this kit as "uncommitted changes":
# directories admit any untracked content, files admit only themselves, and the
# instruction files admit only a change confined to st's tooling block.
SCRATCH_DIRS = {b".work", b".task-notes"}
KIT_DIRS = {b".claude", b".agents", b".codex", b".bobbin"}
KIT_FILES = {b".mcp.json", b".shantytown-tooling.json", b".shantytown-mcp.json"}
KIT_INSTRUCTIONS = {b"AGENTS.md", b"CLAUDE.md"}


def _without_tooling_block(text):
    from .tooling import BEGIN, END
    pattern = re.compile(r"\n*" + re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n*", re.S)
    return pattern.sub("\n", text).rstrip()


def _only_tooling_block_changed(checkout_root, checkout, name):
    """True only when the working file differs from HEAD inside st's projected
    block and nowhere else. Any other edit is real source and must be committed."""
    path = checkout_root / name
    if not stat.S_ISREG(path.lstat().st_mode):
        return False
    shown = subprocess.run(["git", "-C", str(checkout), "show", "HEAD:" + name],
                           capture_output=True, timeout=30)
    if shown.returncode:
        # A repository that tracks no AGENTS.md/CLAUDE.md gets both files
        # created by provisioning, holding only st's block. Treating them as
        # source refused every DONE ending in such a repository, so no PR
        # opened for a pushed, tested head. Only a path that HEAD verifiably
        # lacks qualifies; any other failed read stays a refusal.
        listed = subprocess.run(["git", "-C", str(checkout), "ls-tree", "-z", "HEAD", "--", name],
                                capture_output=True, timeout=30)
        if listed.returncode or listed.stdout:
            return False
        from .tooling import is_committed_plus_block
        return is_committed_plus_block("", path.read_bytes().decode()) is not None
    head, work = shown.stdout.decode(), path.read_bytes().decode()
    return head != work and _without_tooling_block(head) == _without_tooling_block(work)


def require_clean_source(checkout):
    """Permit only private scratch and st's own provisioning; never print names."""
    # The refusal names its CATEGORY, never a path (aegis-cxy): two codex jobs
    # were refused with the bare sentence, and nobody could tell st's own kit
    # from real dirt from a git that could not run, so the wrong fix was chased.
    refusal = "commit candidate changes before PR preflight"
    def refuse(why):
        return Refused(f"{refusal} ({why})")
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "status", "--porcelain=v1", "-z",
             "--untracked-files=all", "--ignore-submodules=none"],
            capture_output=True, timeout=30)
        raw = result.stdout
        if result.returncode or result.stderr or not isinstance(raw, bytes):
            raise refuse(f"git status exit {result.returncode}"
                         + (", with stderr" if result.stderr else ""))
        if not raw:
            return
        if not raw.endswith(b"\0"):
            raise refuse("malformed git status")
        # Porcelain paths are repository-relative, even for a subdirectory
        # checkout. --show-cdup contains only parent hops, never private names.
        checkout_root = Path(checkout) / git(checkout, "rev-parse", "--show-cdup")
        from .kit_projection import RECEIPT, read as read_projection, fingerprint, RUNTIME_DIRS
        has_projection = (checkout_root / RECEIPT).exists()
        try:
            projected = read_projection(checkout_root)
        except (ValueError, TypeError, AttributeError):
            raise refuse("invalid projection receipt") from None
        checked = set()
        for record in raw[:-1].split(b"\0"):
            if record[:3] in (b" M ", b"?? ") and record[3:] in KIT_INSTRUCTIONS:
                # Worktree-only modification (never staged) or a file provisioning
                # created in a repository that tracks none: st's tooling block.
                if not _only_tooling_block_changed(checkout_root, checkout,
                                                   record[3:].decode("ascii")):
                    raise refuse("instruction file changed outside st's tooling block")
                continue
            # Every other tracked/index status (including renames and conflicts),
            # unknown status and malformed record refuses regardless of path.
            if not record.startswith(b"?? "):
                raise refuse("tracked or staged change")
            path = record[3:]
            parts = path.split(b"/")
            if parts[-1] == b"":  # Git keeps nested repositories as directories.
                parts.pop()
            if any(part in {b"", b".", b".."} for part in parts):
                raise refuse("malformed untracked path")
            name = path.decode()
            if name in projected:
                try:
                    actual = fingerprint(checkout_root, name)
                except ValueError:
                    raise refuse("invalid projected kit path") from None
                if actual != projected[name]:
                    raise refuse("projected kit changed")
                continue
            if has_projection and parts[0] not in SCRATCH_DIRS | {s.encode() for s in RUNTIME_DIRS}:
                raise refuse("untracked path outside st's projection")
            if path in KIT_FILES:
                want = stat.S_ISREG
            elif b"/" in path and parts[0] in SCRATCH_DIRS | KIT_DIRS:
                want = stat.S_ISDIR
            else:
                raise refuse("untracked path outside st's kit")
            root = parts[0]
            if root not in checked:
                # lstat inspects the root itself; no private content or link
                # target is opened, even when a root has been replaced.
                mode = (checkout_root / root.decode("ascii")).lstat().st_mode
                if not want(mode):
                    raise refuse("kit path of the wrong type")
                checked.add(root)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as error:
        raise refuse(f"could not inspect the worktree: {type(error).__name__}") from None


def candidate(checkout, repo, base, api):
    verify_origin(checkout, repo, api)
    head_ref = git(checkout, "symbolic-ref", "--short", "HEAD")
    git(checkout, "check-ref-format", "--branch", base)
    if base == head_ref:
        raise Refused("candidate cannot be the base branch")
    require_clean_source(checkout)
    head = git(checkout, "rev-parse", "HEAD")
    branches = providers.for_client(api).branch_refs

    def branch_head(ref):
        # GitHub's commits endpoint can reject encoded slashes in branch names.
        # Resolve the branch itself, preserving its path below heads/.
        endpoint = "branches" if branches else "git/ref/heads"
        encoded = quote(ref, safe="" if branches else "/")
        try:
            row = api(f"repos/{repo}/{endpoint}/{encoded}")
        except GitHubError as error:
            if error.status == 404 or (not branches and error.status == 422):
                if not branches:
                    # A just-pushed ref can reach Git before the API. Exact Git
                    # read-back proves publication without retrying a write.
                    expected = f"refs/heads/{ref}"
                    remote = git(checkout, "ls-remote", "--heads", "origin", expected).split()
                    if (len(remote) == 2 and remote[1] == expected
                            and re.fullmatch(r"[a-f0-9]{40}", remote[0])):
                        return remote[0]
                    if remote:
                        raise Refused("publication remote SHA unverified") from error
                raise MissingBranch(ref) from error
            raise
        return ((row.get("commit") or {}).get("id") if branches
                else (row.get("object") or {}).get("sha"))

    remote_head = branch_head(head_ref)
    base_sha = branch_head(base)
    if head != remote_head or not isinstance(base_sha, str):
        raise Refused("push the exact candidate branch and fetch its base before preflight")
    git(checkout, "fetch", "--no-tags", "origin", base_sha)
    git(checkout, "cat-file", "-e", base_sha + "^{commit}")
    files = git(checkout, "diff", "--no-renames", "--name-only", "-z", base_sha + "..." + head)
    names = sorted(name for name in files.split("\0") if name)
    if not names:
        raise Refused("candidate has no changed files")
    return {"head": head, "head_ref": head_ref, "base": base_sha,
            "base_ref": base, "files": names}


# An ID is a prefix plus one or more hyphenated segments: some boards slug the
# title into it (project-docs-page-2sv). Every segment must be non-empty.
BEAD = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9]+)+(?:\.[A-Za-z0-9]+)*$")
MENTION = re.compile(r"\b[A-Za-z][A-Za-z0-9_]*-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*\b")


def family(bead):
    return bead.split(".", 1)[0]


def mentioned(families, text):
    """The FAMILIES that TEXT names.

    MENTION stops at one hyphenated segment, so a branch such as project-new-fix
    still names project-new. A longer family is matched whole: MENTION cannot
    tell where a slugged ID ends and a suffix begins.
    """
    found = {family(b) for b in MENTION.findall(text)}
    found |= {f for f in families if f.count("-") > 1
              and re.search(rf"(?<![\w-]){re.escape(f)}(?!\w)", text)}
    return families & found


def report(candidate, pulls, bead, bead_families=()):
    if not BEAD.fullmatch(bead) or any(not BEAD.fullmatch(b) for b in bead_families):
        raise Refused("item/family must be a concrete work-item ID")
    families = {family(b) for b in (bead, *bead_families)}
    matches = []
    for pull in pulls:
        same_files = sorted(set(candidate["files"]) & set(pull["files"]))
        same_family = sorted(mentioned(
            families, " ".join((pull["body"], pull["title"], pull["head_ref"]))))
        if same_files or same_family:
            matches.append({"number": pull["number"], "head": pull["head"],
                            "title": pull["title"], "draft": pull["draft"],
                            "files": same_files, "families": same_family})
    return {"candidate": candidate, "bead": bead, "open_count": len(pulls),
            "inventory_complete": True,
            "overlaps": matches,
            "inventory_digest": hashlib.sha256(json.dumps(pulls, sort_keys=True).encode()).hexdigest()}


def dispositions(checkout, repo, candidate, review, decisions, api):
    if not isinstance(decisions, list):
        raise Refused("dispositions file must be a JSON list")
    by_number = {}
    for d in decisions:
        if not isinstance(d, dict) or not isinstance(d.get("number"), int):
            raise Refused("disposition needs a PR number")
        if d["number"] in by_number:
            raise Refused("duplicate PR disposition")
        if not isinstance(d.get("reason"), str) or len(d["reason"].strip()) < 12:
            raise Refused("each disposition needs a concrete reason")
        if d.get("action") not in {"stack", "absorb", "independent"}:
            raise Refused("disposition action must be stack, absorb or independent")
        by_number[d["number"]] = d
    for overlap in review["overlaps"]:
        d = by_number.get(overlap["number"])
        if not d or d.get("head") != overlap["head"]:
            raise Refused(f"PR #{overlap['number']} needs an exact-head disposition")
        if d["action"] == "absorb":
            raise Refused("absorb requires closing the referenced PR first; this command never closes others")
        if d["action"] == "stack":
            if candidate["base"] != d["head"]:
                raise Refused("stack requires the overlapping PR's exact head as candidate base")
            git(checkout, "merge-base", "--is-ancestor", d["head"], candidate["head"])
    matched = {o["number"] for o in review["overlaps"]}
    for number, d in by_number.items():
        if number in matched:
            continue
        old = api(f"repos/{repo}/pulls/{number}")
        if (d["action"] != "absorb" or old.get("state") != "closed"
                or (old.get("head") or {}).get("sha") != d.get("head")):
            raise Refused("extra disposition must identify an exact-head closed absorbed PR")
    return sorted(by_number.values(), key=lambda d: d["number"])


def _created_matches(result, repo, candidate, api=None):
    return (isinstance(result, dict) and isinstance(result.get("head"), dict)
            and isinstance(result.get("base"), dict)
            and result["head"].get("sha") == candidate["head"]
            and result["base"].get("sha") == candidate["base"]
            and type(result.get("number")) is int and result["number"] > 0
            and result.get("html_url") == (f"{api.base}/{repo}/pulls/{result['number']}" if providers.for_client(api).bound_links
                                               else f"https://github.com/{repo}/pull/{result['number']}"))


def _read_back_created(api, repo, candidate, checkout=None):
    """The one open PR for the candidate head, verified like a POST response, or
    None. Any read-back failure or ambiguity is None: the caller stays UNKNOWN."""
    try:
        numbers = candidate_prs(api, repo, candidate["head_ref"])
        if providers.for_client(api).bound_links:
            matches = []
            for number in numbers:
                detail = api(f"repos/{repo}/pulls/{number}")
                if isinstance(detail, dict):
                    # Forgejo's browser origin can differ from its configured
                    # API origin. Do not trust or follow the response's URL:
                    # construct the link on our bound origin, then require all
                    # repository, branch and exact revision proofs below.
                    detail = {**detail, "html_url": f"{api.base}/{repo}/pulls/{number}"}
                if (_created_matches(detail, repo, candidate, api)
                        and detail.get("state") == "open"
                        and detail["head"].get("ref") == candidate["head_ref"]
                        and isinstance(detail["head"].get("repo"), dict)
                        and detail["head"]["repo"].get("full_name") == repo
                        and detail["base"].get("ref") == candidate["base_ref"]
                        and detail["number"] == number):
                    matches.append(detail)
            return matches[0] if len(matches) == 1 else None
        if len(numbers) != 1:
            return None
        detail = api(f"repos/{repo}/pulls/{numbers[0]}")
    except (Refused, OSError, subprocess.SubprocessError):
        if providers.for_client(api).bound_links and checkout is not None:
            # A gateway can lose both the POST reply and API reads while git
            # still serves the committed pull ref. Never replay that create.
            try:
                refs = git(checkout, "ls-remote", "origin", "refs/pull/*/head")
                matches = []
                for line in refs.splitlines():
                    fields = line.split()
                    if len(fields) != 2:
                        return None
                    match = re.fullmatch(r"refs/pull/([1-9][0-9]*)/head", fields[1])
                    if match and fields[0] == candidate["head"]:
                        matches.append(int(match[1]))
                if len(matches) == 1:
                    number = matches[0]
                    return {"number": number, "html_url": f"{api.base}/{repo}/pulls/{number}",
                            "head": {"sha": candidate["head"]},
                            "base": {"sha": candidate["base"]}}
            except (Refused, OSError, subprocess.SubprocessError):
                pass
        return None
    return detail if _created_matches(detail, repo, candidate, api) else None


def record_overlap(api, repo, number, review):
    """Label verified overlaps. The creation body already carries the advice."""
    warnings = []
    if review["overlaps"]:
        try:
            labels = pages(api, f"repos/{repo}/labels")
            label = next((row for row in labels if row.get("name") == "overlap"), None)
            if label is None:
                warnings.append("Overlap label absent; skipped (no label created).")
            else:
                value = label["id"] if providers.for_client(api).numeric_labels else "overlap"
                api(f"repos/{repo}/issues/{number}/labels", {"labels": [value]})
        except Exception as error:
            warnings.append("Overlap label not applied: " + str(error))
    return warnings


def _advice_has_issue_reference(review, public):
    # A filename or decision can close an issue from a PR description. Check
    # the inputs before formatting adds our own PR numbers or escapes newlines.
    def references_issue(text):
        return re.search(r"#\d|/issues/\d|GH-\d", text, re.I)

    for overlap in review["overlaps"]:
        if any(map(references_issue, overlap["files"])):
            return True
        if not public and any(map(references_issue, overlap["families"])):
            return True
    return (any(map(references_issue, review["warnings"]))
            or (not public and any(references_issue(d["reason"]) for d in review["dispositions"])))


def item_trailer(body, bead, public):
    """The private item link a non-public PR body carries, unless it names it already."""
    primary = re.findall(r"^Bead:\s*(\S+)\s*$", body, re.M)
    if primary and primary != [bead]:
        raise Refused("body must identify exactly the requested primary item")
    return "" if public or primary else "\n\nBead: " + bead


def run(*args, **kwargs):
    """`_run`, with every exception raised before the create request marked
    `create_sent = False`. A refusal there sent nothing, yet the ending recorded
    the PR as UNKNOWN, so the next job had to reconcile a PR that never existed."""
    progress = {"sent": False}
    try:
        return _run(*args, progress=progress, **kwargs)
    except Exception as error:
        if not progress["sent"]:
            error.create_sent = False
        elif progress.get("hold"):
            error.needs_hold = True      # the PR may exist, and its label is not proven
        raise


def _run(checkout, repo, base, bead, body, title, decisions, *, bead_families=(),
         create=False, draft=False, dry_run=False, api=None, patch_api=None, hold=False, hold_details=None,
         hold_paths=False, queue_hold=False, job=None, claimed=None, progress, ending_public=None):
    from . import pr_lineage
    if api is None:
        origin = parse_remote(git(checkout, "remote", "get-url", "origin"))
        if origin is None:
            raise Refused("candidate origin forge is unverified")
        api = providers.origin_client(origin[0])
    patch_api = patch_api or (lambda path, value: api(path, value, method="PATCH"))
    if providers.for_client(api).bound_links:
        try:
            if pr_lineage.declarations(body):
                raise Refused("predecessor retirement is not supported by this forge adapter")
        except pr_lineage.LineageError as error:
            raise Refused(str(error)) from error
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise Refused("repository must be owner/name")
    repository_id = canonical_identity(api, repo)
    from . import publication_text
    forge = providers.for_client(api).name
    try:
        public = ending_public
        if public is None:
            public = publication_text.public_target(api, repo, forge=forge)
    except publication_text.Refused as error:
        raise Refused(str(error)) from None
    try:
        first_candidate = candidate(checkout, repo, base, api)
    except MissingBranch as error:
        if not create or dry_run or error.branch == base:
            raise
        # Creation needs a forge-visible branch. The initial candidate read
        # has already checked origin identity and clean source before this write.
        head_ref = git(checkout, "symbolic-ref", "--short", "HEAD")
        head = git(checkout, "rev-parse", "HEAD")
        if error.branch != head_ref or not re.fullmatch(r"[a-f0-9]{40}", head):
            raise Refused("candidate changed before publication") from error
        from . import publication_text
        urls = git(checkout, "remote", "get-url", "--push", "--all", "origin").splitlines()
        if not urls:
            raise Refused("publication push URLs unreadable")
        def push_read(tree, *args):
            return 0, git(tree, *args)
        try:
            publication_text.scan([("PR title", title), ("PR body", body)], public=public)
            # Local base branches can lag behind already published history.
            git(checkout, "check-ref-format", "--branch", base)
            git(checkout, "fetch", "--no-tags", "origin", "refs/heads/" + base)
            fresh_base = git(checkout, "rev-parse", "FETCH_HEAD^{commit}")
            publication_text.commits(lambda *args: git(checkout, *args),
                                     fresh_base, head, public=public,
                                     repo=repo, forge=forge)
        except publication_text.Refused as error:
            raise Refused(str(error)) from None
        publication_text.check_push(checkout, urls, head, head_ref, run=push_read)
        git(checkout, "push", "origin", f"{head}:refs/heads/{head_ref}")
        remote = git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{head_ref}")
        if remote.split() != [head, f"refs/heads/{head_ref}"]:
            raise Refused("publication remote SHA unverified")
        first_candidate = candidate(checkout, repo, base, api)
    existing = candidate_prs(api, repo, first_candidate["head_ref"])
    if existing and create:
        raise Refused("candidate branch already has an open PR; update it rather than create another")
    warnings = []
    def overlap_review(value):
        try:
            pulls = inventory(api, repo)
            return report(value, [p for p in pulls if p["number"] not in existing], bead, bead_families)
        except (Refused, OSError, subprocess.SubprocessError):
            warnings.append("Overlap inventory UNKNOWN; inspect related PRs before merge.")
            return {**report(value, [], bead, bead_families), "inventory_complete": False}
    review = overlap_review(first_candidate)
    if not create:
        return {**review, "open_count": review["open_count"] + len(existing),
                "excluded_candidate_prs": existing, "warnings": warnings}
    if not title.strip() or not body.strip():
        raise Refused("creation needs title and body")
    for rerun in (False, True):
        try:
            lineage = pr_lineage.prepare(api, repo, body, bead, first_candidate)
        except pr_lineage.LineageError as error:
            raise Refused(str(error)) from error
        final_candidate = candidate(checkout, repo, base, api)
        if first_candidate == final_candidate:
            break
        if rerun or not base_moved_only(first_candidate, final_candidate):
            raise CandidateChanged(first_candidate, final_candidate)
        # The base advanced under an unchanged head (a merge landed): run the
        # checks once more against the new base, and refuse if it moves again.
        first_candidate = final_candidate
    if candidate_prs(api, repo, final_candidate["head_ref"]):
        raise Refused("candidate branch already has an open PR; update it rather than create another")
    review = overlap_review(final_candidate)
    try:
        chosen = dispositions(checkout, repo, final_candidate, review, decisions, api)
    except (Refused, OSError, subprocess.SubprocessError):
        chosen = []
        warnings.append("Overlap dispositions absent, stale or invalid; resolve integration before merge.")
    from . import publication_text
    item_exists = publication_text.item_checker()
    try:
        publication_text.scan([("PR title", title), ("PR body", body)], item_exists=item_exists, public=public)
        publication_text.commits(lambda *args: git(checkout, *args),
                                 final_candidate["base"], final_candidate["head"],
                                 item_exists=item_exists, public=public,
                                 repo=repo, forge=forge)
    except publication_text.Refused as error:
        raise Refused(str(error)) from None
    review = {**review, "warnings": list(dict.fromkeys(warnings)), "draft": draft,
              "dispositions": chosen}
    trailer = item_trailer(body, bead, public)
    required = trailer
    if not public:
        required += "\n\nOverlap preflight: " + review["inventory_digest"]
    budget = 65_536 - len(body)
    if len(required) > budget:
        raise Refused("Description and required trailers exceed the PR body limit.")
    appendix = required
    if public and (review["overlaps"] or review["warnings"]):
        appendix += "\n\nOverlap preflight (advisory):"
    headings = []
    for overlap in review["overlaps"]:
        # A path with a newline must not introduce a PR body trailer.
        files = ", ".join(name if name.splitlines() == [name]
                          else json.dumps(name) for name in overlap["files"])
        heading = f"\n- Advisory: PR #{overlap['number']} @ {overlap['head']}"
        headings.append(heading)
        appendix += heading + f"; files: {files or '(none)'}"
        if not public:
            appendix += f"; item families: {', '.join(overlap['families']) or '(none)'}"
    for warning in review["warnings"]:
        appendix += "\n- Advisory: " + warning
    dispositions_text = ""
    if not public:
        for d in chosen:
            dispositions_text += f"\n- PR #{d['number']} @ {d['head']}: {d['action']} — {d['reason']}"
    appendix += dispositions_text
    # Prefer decisions over paths, but neither may prevent a valid create.
    if _advice_has_issue_reference(review, public):
        review["warnings"].append("Overlap details withheld to avoid unintended issue links.")
        # Only inventory identities survive. Even a head can match a privacy rule.
        compact = "".join(headings)
        appendix = required
        if len(required) + len(compact) <= budget and not publication_text.findings(
                [("PR body", body + trailer + compact)],
                item_exists=item_exists, public=public):
            appendix += compact
    elif len(appendix) > budget:
        review["warnings"].append("Overlap details withheld to fit the PR body limit.")
        appendix = required
        if len(required) + len(dispositions_text) <= budget:
            appendix += dispositions_text
    elif public and appendix:
        # An unsafe filename used to suppress the separate advisory comment.
        # Keep that failure advisory without exempting the final body from scanning.
        try:
            publication_text.scan([("PR body", body + appendix)], item_exists=item_exists, public=True)
        except publication_text.Refused as error:
            review["warnings"].append("Overlap details withheld: " + str(error))
            appendix = ""
    because = ""
    if hold_paths:
        from . import pr_hold
        because = pr_hold.path_reason(lambda *args: git(checkout, *args),
                                      final_candidate["base"], final_candidate["files"])
        review["hold_policy"] = pr_hold.policy(hold, hold_details, because, draft=draft)
        hold = hold or bool(because)
    # GitHub lacks an atomic expected-head create API. Reconcile the result; do
    # not turn a lost response or raced head into a blind retry/new duplicate.
    if dry_run:
        return {**review, "would_create": True, "would_hold": hold, "body": body + appendix,
                "lineage": [{k: v for k, v in old.items() if k != "body"}
                            for old in lineage]}
    # Recheck private exemptions on the mandatory identity read before POST.
    private_forge = forge if ending_public is False else None
    if canonical_identity(api, repo, require_private=private_forge) != repository_id:
        raise Refused("repository identity changed; no PR creation attempted")
    try:
        if ending_public is None and publication_text.public_target(api, repo, forge=forge) != public:
            raise publication_text.Refused("publication refused: target visibility changed")
        scanned = appendix if public else appendix.replace(review["inventory_digest"], "")
        publication_text.scan([("PR title", title), ("PR body", body + scanned)],
                              item_exists=item_exists, public=public)
        publication_text.commits(lambda *args: git(checkout, *args),
                                 final_candidate["base"], final_candidate["head"],
                                 item_exists=item_exists, public=public,
                                 repo=repo, forge=forge)
    except publication_text.Refused as error:
        raise Refused(str(error)) from None
    # No forge opens a pull request with a label in one call. A held one opens as
    # a draft, which nothing can merge, and stays one.
    opens_draft = draft or hold
    if providers.for_client(api).title_drafts and opens_draft and not title.startswith("WIP:"):
        title = "WIP: " + title
    from . import github_publication
    try:
        final_body = github_publication.approved(
            api, repo, "pull.create", f"{first_candidate['head_ref']}@{final_candidate['head']}->{base}",
            body + appendix, forge=forge, job=job, repository_id=repository_id, claimed=claimed)
    except github_publication.Refused as error:
        raise Refused(str(error)) from None
    progress.update(sent=True, hold=hold)
    try:
        result = api(f"repos/{repo}/pulls", {"title": title, "body": final_body,
                                            "head": first_candidate["head_ref"],
                                            "base": base, "draft": opens_draft})
    except (Refused, OSError, subprocess.SubprocessError) as error:
        if not providers.for_client(api).bound_links and isinstance(error, GitHubError) and error.status is not None \
                and 400 <= error.status < 500 and error.status not in (408, 429):
            # GitHub rejected the request itself (validation, permission): nothing
            # was created, and the call/status/stderr say why.
            raise
        # A lost response or 5xx may still have committed. Read back before
        # calling it unverified (aegis-za4f.15): an open PR for this exact head
        # and base IS the created PR.
        result = _read_back_created(api, repo, first_candidate, checkout)
        if result is None:
            raise Indeterminate(f"create outcome unknown ({error}); read-back found no "
                                "verified PR for this head; inspect remote PR before "
                                "retrying") from error
    else:
        if providers.for_client(api).bound_links or not _created_matches(result, repo, first_candidate, api):
            # A committed create can have an unusable response. Bind success
            # and its publication receipt to remote evidence even after a 201.
            result = _read_back_created(api, repo, first_candidate, checkout)
    # Every field is still untrusted JSON after a successful POST. A non-object
    # head/base or missing number must not escape as AttributeError/KeyError and
    # lose the fact that the write may have committed (Wu's post-write control).
    if not _created_matches(result, repo, first_candidate, api):
        raise Indeterminate("create outcome/head/base unverified; inspect remote PR before retrying"
                            + ("; the hold label is not set" if hold else ""))
    if hold_paths:
        review["hold_policy"].update(
            forge=forge, repo=repo, repository_id=repository_id, pr=result["number"],
            node_id=result.get("node_id") or result.get("id"),
            head=final_candidate["head"], base=final_candidate["base"], base_ref=base)
    held_note = ""
    if hold:
        from . import pr_hold
        if queue_hold and providers.for_client(api).controller_hold:
            # A direct report runs in the job. Only reap may resolve the controller token.
            review["hold"] = {"set": False, "draft": pr_hold.forgejo_draft(result), "controller": "queued",
                              **({"because": because} if because else {})}
        else:
            release = (review.get("hold_policy") or {}).get("release", "")
            review["hold"] = pr_hold.settle_new(
                api, repo, result["number"], forge=forge, because=because, release=release, job=job,
                details=pr_hold.explanation(hold_details, because, release))
        held_note = "; " + pr_hold.line(review["hold"])
        if review["hold"]["draft"] is not None:
            review["draft"] = review["hold"]["draft"]
    try:
        lineage_receipts = pr_lineage.retire(api, patch_api, repo, lineage, result,
                                            bead, first_candidate, job=job)
    except (pr_lineage.LineageError, Refused, OSError, subprocess.SubprocessError) as error:
        raise Indeterminate(f"successor #{result['number']} exists; predecessor retirement "
                            "unverified; inspect lineage before retrying" + held_note) from error
    review["warnings"].extend(record_overlap(api, repo, result["number"], review))
    return {**review, "created": result["html_url"], "number": result["number"],
            "lineage": lineage_receipts,
            "node_id": created_node(api, repo, result)}


def created_node(api, repo, result):
    """The key authorship is recorded under. A GitHub reply carries node_id;
    a Forgejo reply has none, so key on (forge, repo, number). A GitHub reply
    without node_id stays None and fails loudly as malformed."""
    node = result.get("node_id")
    if isinstance(node, str) and node:
        return node
    if providers.for_client(api).synthetic_node:
        from .gate_verdict import forgejo_pr_node
        return forgejo_pr_node(repo, result["number"])
    return None


def authorship_error(stage, error):
    """Quipu wraps transport failures and may echo private response bodies."""
    cause = error.__cause__ or error
    if isinstance(cause, urllib.error.HTTPError) and isinstance(cause.code, int):
        detail = f"HTTP {cause.code}"
    elif isinstance(cause, TimeoutError):
        detail = "request timed out"
    elif isinstance(cause, (ConnectionError, urllib.error.URLError)):
        detail = "connection failed"
    elif isinstance(cause, OSError):
        detail = "I/O error"
    else:
        detail = "check the verdict graph and service configuration"
    return f"{stage} failed ({type(cause).__name__}): {detail}"


def authorship_failure(repo, number, why, *, loud):
    reason = " ".join(str(why).split())[:500]
    if loud:
        print(f"ERROR authorship NOT recorded for {repo}#{number}: {reason}", file=sys.stderr)
    return f"NOT recorded: {reason}"


def record_authorship(result, *, root=None, actor=None, quipu=None, policy=None, repo=None, loud=False):
    """Verify the same author fact the merge gate reads. The PR already exists."""
    from . import gate_verdict as gv

    def failure(why):
        return authorship_failure(repo or result.get("repo", "?"), result.get("number", "?"),
                                  why, loud=loud or looks_like_job(os.environ.get("SHANTY_AGENT")))

    stage = "config load"
    try:
        if not root or Path(root) == Path("."):
            root = os.environ.get("SHANTY_ROOT") or "."
        root = Path(root).absolute()
        if policy is None:
            from . import config
            cfg, error = config.load_or_default(root)
            if error and not cfg.ephemeral.verdict_graph:
                return failure(f"config load failed at {root}: check configuration")
            policy = cfg.ephemeral
        graph = policy.verdict_graph
        if not graph:
            return f"authorship off: no verdict_graph configured at {root}"
        node = result.get("node_id")
        if not node:
            return failure("create result missing node_id")
        stage = "agent identity"
        if actor is None:
            from .actor_identity import authenticated_actor
            actor = authenticated_actor() or os.environ.get("SHANTY_AGENT") or ""
        if not actor:
            return failure("no agent identity (a human-opened PR has no author agent)")
        stage = "write"
        if quipu is None:
            from .quipu import resolve_server
            quipu = gv.Quipu(resolve_server(None, root))
        iri = gv.write_authorship(quipu=quipu, graph=graph, node_id=node, agent=actor)
        stage = "read-back"
        actual = gv.author_agent(quipu, node, graph=graph)
        if actual != actor:
            return failure(f"read-back expected {actor}, got {actual or 'no unique author'}")
    except Exception as exc:  # A diagnostic must never invite a second create.
        return failure(authorship_error(stage, exc))
    return f"recorded {iri} authoredByAgent {actor}"


def read_dispositions(path):
    """Optional annotations cannot make PR creation depend on private scratch."""
    if not path:
        return []
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None  # dispositions() reports an advisory without leaking content.


def _job_hold(args):
    """Whether the calling job was to open its PR with hold, from its own record."""
    from . import ephemeral as eph, pr_hold
    name = os.environ.get("SHANTY_AGENT", "")
    # The ledger's own name rule, not the "eph-" prefix: the ledger refuses a name
    # no job can have, and that refusal once read as an unreadable job record.
    if not args.create or not eph.is_ephemeral_name(name) or getattr(args, "root", None) is None:
        return False
    try:
        rec = eph.read(args.root, name)
        if rec is None:
            print(f"no ledger record for job {name}: cannot tell whether it was launched with "
                  "--hold, so st does not set the hold label on this pull request",
                  file=sys.stderr)
        return rec if pr_hold.wanted(rec) else None
    except (eph.Refused, OSError, ValueError) as error:
        # A PR opened without its hold is what this option prevents.
        raise Refused(f"job record unreadable ({type(error).__name__}); cannot tell whether "
                      "this pull request must be held") from error


def command(args):
    try:
        from .ephemeral import is_ephemeral_name
        from . import hold_comment, ephemeral as eph
        if getattr(args, "renew_hold", None) is not None:
            from .forge_lifecycle import api
            if args.create or args.draft or is_ephemeral_name(os.environ.get("SHANTY_AGENT", "")):
                raise Refused("renewal is an operator action on an existing held PR")
            try:
                print(hold_comment.renew(api({"forge": args.forge}, github), args.repository,
                                         args.renew_hold, hold_comment.details(args), forge=args.forge, dry_run=args.dry_run))
            except eph.Refused as error:
                raise Refused(str(error)) from error
            return 0
        if any(getattr(args, "hold_" + key, None) is not None for key in hold_comment.DEFAULT):
            raise Refused("hold details require --renew-hold")
        job = _job_hold(args)
        options = {"hold": True} if job else {}
        if job and job.get("hold_details"):
            options["hold_details"] = job["hold_details"]
        if is_ephemeral_name(os.environ.get("SHANTY_AGENT", "")):
            options["hold_paths"] = True      # anybody else can label their own PR
        body = args.body_file.read_text() if args.body_file else ""
        decisions = read_dispositions(args.dispositions_file)
        result = run(args.checkout, args.repository, args.base, args.bead, body,
                     args.title or "", decisions, bead_families=args.bead_family,
                     create=args.create, draft=args.draft, dry_run=args.dry_run, **options)
        if (result.get("hold") or {}).get("set") is False:
            from . import pr_hold
            print("BLOCKED: " + pr_hold.line(result["hold"]), file=sys.stderr)
        if result.get("created"):
            note = record_authorship(result, root=getattr(args, "root", None), repo=args.repository)
            result["authorship"] = note
            name = os.environ.get("SHANTY_AGENT", "")
            if looks_like_job(name):
                from . import ephemeral as eph
                try:
                    from .publication_receipt import submit
                    result["publication_record"] = submit(args.root, name,
                        {"repo": args.repository, "head": result["candidate"]["head"],
                         "branch": result["candidate"]["head_ref"],
                         "pr": result["number"], "url": result["created"], "verified": True,
                         "authorship": note,
                         **({"hold_missing": True} if (result.get("hold") or {}).get("pending") else {})},
                        args.checkout)
                except (eph.Refused, OSError, AttributeError) as error:
                    result["publication_record"] = "UNKNOWN: " + str(error)
        print(json.dumps(result, indent=2))
        return 0
    except Indeterminate as error:
        print(f"PR creation outcome UNKNOWN: {error}", file=sys.stderr)
        print(json.dumps({"refused": str(error), "created": None, "outcome": "indeterminate",
                          **_github_detail(error)}))
        return 2
    except (Refused, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"PR preflight refused: {error}", file=sys.stderr)
        print(json.dumps({"refused": str(error), "created": False, **_github_detail(error)}))
        return 2


def _github_detail(error):
    """The failing gh call, for a job to paste into its report (aegis-za4f.15)."""
    while error is not None:
        if isinstance(error, ForgejoError):
            return {"forgejo": error.detail()}
        if isinstance(error, GitHubError):
            return {"github": error.detail()}
        error = error.__cause__
    return {}
