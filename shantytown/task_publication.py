"""Explicit publication by a live task job; no non-fast-forward updates or test bypasses."""
from . import publication_providers as providers
import json
import os
import re
import subprocess
from pathlib import Path

from . import ephemeral as eph
from .forgejo import parse_remote


def _git(*args):
    return subprocess.run(['git', *args], capture_output=True, text=True, timeout=eph._push_timeout() if "push" in args else 60)


#: Read failures that need an operator, and what to tell them.
_CONFIGURATION = {
    'Forgejo PR authentication unavailable: set SHANTY_FORGE_TOKEN or SHANTY_FORGE_TOKEN_FILE':
        'configure SHANTY_FORGE_TOKEN or SHANTY_FORGE_TOKEN_FILE through declared credential delivery',
    'Forgejo PR authentication unavailable: SHANTY_FORGE_TOKEN_FILE must be a readable 0600 regular file containing a nonempty single-line token':
        'declared Forge credential requires a readable 0600 token file',
    'Forgejo PR authentication unavailable: forge_token_ref resolution failed':
        'declared forge_token_ref resolver failed',
    'SHANTY_FORGE_TOKEN must contain a nonempty single-line token':
        'declared Forge credential must be a nonempty single-line token',
    'forge lifecycle requires SHANTY_FORGE_URL':
        'configure SHANTY_FORGE_URL for the declared forge',
    'forge API URL does not match origin host':
        'declared forge API URL does not match the checkout origin host',
}


def outage(error):
    """Whether a failed forge read may succeed later with nothing changed here.

    An answer that denies the read, or credentials that are missing or wrong,
    stay that way until somebody acts."""
    if str(error) in _CONFIGURATION:
        # A resolver is a program that asks another service, so it can recover.
        return 'resolution failed' in str(error)
    status = getattr(error, 'status', None)
    if status is None and (found := re.search(r'\(HTTP (\d{3})\)', str(error))):
        status = int(found[1])
    return (status not in (400, 401, 403, 404, 410, 422)
            or status == 403 and 'rate limit' in str(error).lower())


def read_refusal(error):
    """The launch refusal for a PR that could not be read."""
    return (eph.Passing if outage(error) else eph.Refused)(binding_read_failure(error))


def binding_read_failure(error):
    """Expose only typed status and fixed diagnoses, never remote text or secrets."""
    from .pr_preflight import GitHubError
    prefix = 'task launch PR publication binding refused: '
    if isinstance(error, GitHubError):
        status = error.status
        if type(status) is int and 100 <= status <= 599:
            return prefix + f'forge GET returned HTTP {status}; check repository access and declared forge credentials'
        return prefix + 'forge GET failed without HTTP status; check declared forge credentials and transport'
    if str(error) in _CONFIGURATION:
        return prefix + _CONFIGURATION[str(error)]
    if isinstance(error, OSError):
        return prefix + 'transport OSError; check declared forge connectivity'
    return prefix + ('read failure ValueError' if isinstance(error, ValueError)
                     else 'read failure RuntimeError')


def pr_binding(repo, pr, info, *, forge="github"):
    """The launch-time publication lease, also checked against fresh forge reads."""
    # Author association describes membership, not ownership of the head ref.
    # The forge's head/base repository identities prove where publication goes.
    source, base = info.get('head') or {}, info.get('base') or {}
    branch, tip = source.get('ref'), source.get('sha')
    if (type(info.get('number')) is not int or info['number'] != pr
            or info.get('state') != 'open' or info.get('merged')
            or (source.get('repo') or {}).get('full_name') != repo
            or (base.get('repo') or {}).get('full_name') != repo
            or not isinstance(branch, str) or not branch or branch == base.get('ref')
            or branch in ('main', 'master') or not eph._SHA.fullmatch(tip or '')):
        raise eph.Refused('actual internal in-repository PR head branch is unproved; no fork/base publication')
    return dict(repo=repo, pr=pr, branch=branch, head=tip)


def pr_links(repo, text, host="github.com"):
    """The PR numbers one text links in `repo` on `host`: full URLs or OWNER/NAME#N."""
    links = set()
    for match in re.finditer(
            r"https?://([^/\s]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pulls?/([1-9][0-9]*)(?![0-9A-Za-z])",
            text):
        origin, slug, number = match.groups()
        if origin.lower() == host.lower() and slug.lower() == repo.lower():
            links.add(int(number))
    for slug, number in re.findall(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)(?![0-9A-Za-z])", text):
        if slug.lower() == repo.lower():
            links.add(int(number))
    return links


# A brief that says the job must not work a PR. Deliberately narrow phrases: a
# bare "no PR" is common ("no PR yet") and must not refuse ordinary work.
_PR_EXCLUSION = re.compile(
    r"\bmain[- ]only\b|\bexact[- ]main(?![\w-])|(?<![\w-])--no-pr\b|\bno[- ]pr[- ]binding\b"
    r"|\bpr[- ]binding (?:is )?excluded\b|\bexclud(?:e|es|ed|ing) (?:the |any )?pr(?: binding)?\b"
    r"|\bdo not (?:bind|touch|work|push to) (?:the |any |a )?pr\b",
    re.IGNORECASE)


def pr_exclusion(text):
    """The first phrase in `text` that excludes PR work, or None."""
    found = _PR_EXCLUSION.search(text or "")
    return found.group(0) if found else None


def refuse_landed_pr(repo, number, evidence):
    raise eph.Refused(f"{repo}#{number} {evidence}; nothing launched. "
                      "For deliberate follow-up work pass --despite-landed REASON")


def names_item(text, item):
    """Whether `text` names `item` as a whole ID: 'x-1' is not named by 'x-1.2' or 'x-12'."""
    if not item or not isinstance(text, str):
        return False
    return re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(item)}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
                     text) is not None


def pr_owned(info, item, *, job_names=(), job_prs=()):
    """Whether the forge's own PR proves it belongs to `item`.

    A link in item text is only a mention: a task job bound to another item's
    open PR because that PR's number appeared in an auto-written checkpoint
    comment. Ownership comes from the PR itself (its title, body or head ref
    names the item), from the ledger (a job for this item recorded that PR),
    or from its head ref being the wt/<job> branch of a job for this item."""
    head = (info.get('head') or {}).get('ref')
    if any(names_item(info.get(key), item) for key in ('title', 'body')) or names_item(head, item):
        return True
    if info.get('number') in set(job_prs):
        return True
    return isinstance(head, str) and head.startswith('wt/') and head[3:] in set(job_names)


def merged_link_context(root, repo, item, info, comments, host):
    """Explain a refusal only. A haul PR body may also name unfinished members."""
    from . import bound_haul, job_context, publication_binding
    head = info.get("head") or {}
    branch = head.get("ref")
    if info["state"] != "closed" or not isinstance(branch, str) or not branch.startswith("wt/"):
        return None
    name = branch[3:]
    if not eph.name_fits(name, "task"):
        return None
    rec = eph.read(root, name) or {}
    if (not publication_binding._final(rec, name, repo, info["number"], branch)
            or head.get("sha") != rec["publication"]["head"]
            or (head.get("repo") or {}).get("full_name") != repo):
        return None
    group = rec.get("bound_haul")
    if not group:
        return "current item's publication" if rec.get("item") == item else None
    members = [m for m in group["members"] if m["id"] == item]
    if len(members) != 1 or group.get("undelivered"):
        return None
    member, = members
    outcomes = [m["outcome"] for m in group["actuals"]["members"] if m["id"] == item]
    if outcomes != [member.get("outcome", "not-started")]:
        return None
    if member.get("outcome") == "done":
        return "current Haul member's publication"
    if (group.get("handoff") != "yield" or (rec.get("result") or {}).get("verdict") != "yielded"
            or "base" in member or "outcome" in member or "commit" in member
            or not bound_haul.completed(rec)
            or info["number"] not in pr_links(repo, rec["publication"]["url"], host)):
        return None
    for row in comments:
        if row.get("text") != member.get("checkpoint_comment"):
            continue
        proven = job_context._proven_checkpoint(root, item, row)
        if proven and proven[0] == rec:
            return "yielded Haul checkpoint for prior members, current member unstarted at yield"
    return None


def linked_pr(repo, texts, *, gh, host="github.com", despite_landed=False,
              owned=None, on_unowned=None, merged_context=None):
    """Resolve explicit PR links, never bare issue numbers or nearest matches.

    A link to a PR in another repository or forge is not this job's PR, so it
    is skipped rather than refused. Refusing it blocked new work on any item
    that mentioned a related PR elsewhere (a version pin, a diagnosis), with
    no PR here to bind: the task starts a fresh branch instead.

    `owned(info)` decides whether an open PR belongs to the item. One that does
    not is skipped the same way, and reported through `on_unowned(number)`."""
    links = set()
    for text in texts:
        links |= pr_links(repo, text, host)
    if len(links) > 20:
        raise eph.Refused('item PR link bound exceeded; pass an explicit --pr')
    opened = []
    for number in sorted(links):
        try:
            info = gh(f'repos/{repo}/pulls/{number}')
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            raise (eph.Passing if outage(error) else eph.Refused)(
                'linked PR state unreadable; pass an explicit --pr') from None
        if (not isinstance(info, dict) or info.get('number') != number
                or ((info.get('base') or {}).get('repo') or {}).get('full_name') != repo
                or info.get('state') not in ('open', 'closed')):
            raise eph.Refused('linked PR identity/state unproved')
        if info.get('merged') is True and not despite_landed:
            context = "current item ownership unconfirmed"
            if merged_context:
                try:
                    context = merged_context(info) or context
                except Exception:  # A diagnostic read must never displace the merge refusal.
                    pass
            refuse_landed_pr(repo, number, f"already merged ({context}). Verify remaining work on main")
        if info['state'] == 'open':
            if owned is not None and not owned(info):
                if on_unowned is not None:
                    on_unowned(number)
                continue
            opened.append(number)
    if len(opened) > 1:
        raise eph.Refused('item links several open PRs; pass an explicit --pr')
    return opened[0] if opened else None


def pending_receipt(rec, workspace):
    """The job's own pending publication receipt file, or None.

    The ledger is read-only inside the sandbox, so a job's verified push is
    recorded here first and merged by the supervisor later. Only shape and
    identity are checked here; callers still prove the head against the forge
    and the workspace before trusting it."""
    from .publication_receipt import FILE
    path = Path(workspace) / FILE
    try:
        if path.parent.is_symlink():
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            raw = stream.read(16385)
        doc = json.loads(raw) if len(raw) <= 16384 else None
    except (OSError, ValueError):
        return None
    receipt = doc.get('publication') if isinstance(doc, dict) and doc.get('job') == rec.get('name') else None
    if (isinstance(receipt, dict) and receipt.get('verified') is True
            and receipt.get('repo') == rec.get('repo')
            and type(receipt.get('pr')) is int and receipt['pr'] > 0
            and isinstance(receipt.get('branch'), str) and receipt['branch']
            and isinstance(receipt.get('head'), str) and eph._SHA.fullmatch(receipt['head'])):
        return receipt
    return None


def adopt_pending_pr(rec):
    """The record bound to the task job's own pending draft, or the record unchanged.

    aegis-n27d.8.2 P3/C1: after a job creates its draft, the read-only ledger
    inside the sandbox shows no PR until the supervisor merges the receipt.
    Only a receipt from this same job and repository, on its own wt/<job>
    branch, is adopted. The adopted record carries 'pr_from_receipt' so that
    callers re-prove the forge's head ref, not just the number."""
    if rec.get('pr') or rec.get('job') != 'task' or not rec.get('workspace'):
        return rec
    own = pending_receipt(rec, rec['workspace'])
    if own is None or own['branch'] != f"wt/{rec.get('name')}":
        return rec
    return {**rec, 'pr': own['pr'], 'pr_from_receipt': True,
            'publication_binding': {key: own[key] for key in ('repo', 'pr', 'branch', 'head')}}


def own_published_heads(rec, workspace, branch) -> set:
    """Heads this job itself published and read back.

    Two sources: the controller ledger's verified receipt, and the job's own
    pending receipt file. The second matters because the ledger is read-only
    inside the sandbox, and the supervisor merges a receipt only later. Either
    one only NAMES a head; publish() still requires that head to exist locally
    and to descend from the launch lease before it is accepted."""
    heads = set()
    pub = rec.get('publication')
    if (isinstance(pub, dict) and pub.get('verified') is True and pub.get('pr') == rec.get('pr')
            and pub.get('repo') == rec.get('repo') and pub.get('branch') == branch
            and eph._SHA.fullmatch(pub.get('head') or '')):
        heads.add(pub['head'])
    receipt = pending_receipt(rec, workspace)
    if receipt is not None and receipt['pr'] == rec.get('pr') and receipt['branch'] == branch:
        heads.add(receipt['head'])
    return heads


def advanced_by_own_publish(rec, lease, current, *, git=_git):
    """A receipt names a candidate. Prove the branch and local descent too."""
    workspace = rec.get('workspace')
    if not workspace or any(current.get(k) != lease.get(k) for k in ('repo', 'pr', 'branch')):
        return False
    moved = current['head']
    if moved not in own_published_heads(rec, workspace, current['branch']):
        return False
    if git('-C', workspace, 'cat-file', '-e', f'{moved}^{{commit}}').returncode:
        return False
    return not git('-C', workspace, 'merge-base', '--is-ancestor', lease['head'], moved).returncode


def publish(rec, head, *, gh, git=_git, run=subprocess.run, ending_public=None, root=None):
    """Publish the tested commit to this existing PR's actual in-repo head ref.

    A lost reply is UNKNOWN and is never retried here. The caller must inspect
    the remote before deciding whether another action is needed.
    """
    from . import read_only_job
    read_only_job.refuse_publication(rec)
    if (not rec or not eph.source_job(rec) or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or rec.get('uid_binding') or not rec.get('repo') or not rec.get('pr')):
        raise eph.Refused('publication requires a live attended task job repairing its own PR')
    if not re.fullmatch(r'[0-9a-f]{40}', head or ''):
        raise eph.Refused('--head must be the full tested commit SHA')
    workspace, name, repo, pr = rec.get('workspace'), rec.get('name'), rec['repo'], rec['pr']
    if not workspace or not name or not Path(workspace).is_dir():
        raise eph.Refused('task publication workspace is unproved')

    def read(*args):
        result = git('-C', workspace, *args)
        if result.returncode:
            raise eph.Refused('task publication Git precondition failed: ' + args[0])
        return result.stdout if args[0] in {"show", "log"} else result.stdout.strip()

    lease = rec.get('publication_binding')
    if (not isinstance(lease, dict) or lease.get('repo') != repo or lease.get('pr') != pr
            or not isinstance(lease.get('branch'), str)
            or not eph._SHA.fullmatch(lease.get('head') or '')):
        raise eph.Refused('task launch publication binding is missing; respawn against the current PR head')
    # aegis-js1 cause 6: the LOCAL branch name carries no authority. Jobs named
    # their own branches (eph-task-b65bd6-repair, fix/ssx53-grants) and every
    # such repair needed a hand fast-forward. What is published is decided
    # below: the job's own worktree, HEAD == the tested --head, the pinned PR
    # head an ancestor of it, a lease on that head and a read-back. Only a
    # local main/master stays refused, so "never push main" reads plainly.
    local = git('-C', workspace, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if local.returncode not in (0, 1):
        raise eph.Refused('task publication Git precondition failed: symbolic-ref')
    if local.returncode == 0 and local.stdout.strip() in ('main', 'master'):
        raise eph.Refused('publication source must not be a local main/master branch')
    if read('rev-parse', 'HEAD') != head:
        raise eph.Refused('local HEAD differs from the tested --head')
    # Share the existing source-cleanliness policy, including provisioning's
    # sanctioned tooling-block edits. Kit files must not strand a repair.
    from . import pr_preflight
    try:
        pr_preflight.require_clean_source(workspace)
    except pr_preflight.Refused as exc:
        raise eph.Refused(str(exc)) from None
    origin = parse_remote(read('remote', 'get-url', 'origin'))
    if not origin or providers.from_host(origin[0]).name != rec.get('forge', 'github') or '/'.join(origin[1:]).lower() != repo.lower():
        raise eph.Refused('publication origin does not match this task job\'s forge repository')

    def binding(info):
        if rec.get('job') == 'triage':
            from .pr_triage import eligible
            if not eligible(info, repo, forge=rec.get("forge", "github")) or info['head']['sha'] != rec.get('head'):
                raise eph.Refused('PR triage ownership, holds or observed head changed')
        current = pr_binding(repo, pr, info, forge=rec.get("forge", "github"))
        if current != lease and not advanced_by_own_publish(rec, lease, current, git=git):
            raise eph.Refused('PR publication binding moved since task launch; inspect and re-test before publishing')
        branch, tip = current['branch'], current['head']
        if git('-C', workspace, 'check-ref-format', '--branch', branch).returncode:
            raise eph.Refused('actual PR head ref is invalid')
        return branch, tip

    push_urls = read('remote', 'get-url', '--push', '--all', 'origin').splitlines()
    push_origin = parse_remote(push_urls[0]) if len(push_urls) == 1 else None
    if (not push_origin or push_origin[0].lower() != origin[0].lower()
            or '/'.join(push_origin[1:]).lower() != repo.lower()):
        raise eph.Refused('publication push URL is not uniquely bound to this repository')

    info = gh(f'repos/{repo}/pulls/{pr}')
    branch, tip = binding(info)
    # Fetch only the exact observed source, then prove the normal push is FF.
    read('fetch', '--no-tags', 'origin', tip)
    if git('-C', workspace, 'merge-base', '--is-ancestor', tip, head).returncode:
        raise eph.Refused('PR head is not an ancestor of the tested commit; never force publication')
    info = gh(f'repos/{repo}/pulls/{pr}')
    if binding(info) != (branch, tip):
        raise eph.Refused('PR publication binding moved; inspect and re-test before publishing')
    from . import publication_text
    item_exists = publication_text.item_checker()
    warnings = []
    try:
        public = ending_public
        if public is None:
            public = publication_text.public_target(gh, repo, forge=rec.get("forge", "github"))
        publication_text.commits(read, tip, head, item_exists=item_exists, public=public,
                                 repo=repo, forge=rec.get('forge', 'github'),
                                 public_base=lambda: publication_text.fetch_public_base(
                                     read, 'origin', info['base']['sha']))
        if public:
            # Existing metadata is already public and this repair does not edit it.
            # Keep cleanup visible without stranding a clean commit-only repair.
            for field in ("PR title", "PR body"):
                key = "title" if field == "PR title" else "body"
                try:
                    hits = publication_text.findings([(field, info.get(key) or '')],
                                                     item_exists=item_exists)
                    kinds = sorted({kind for _, kind, _, _ in hits})
                except publication_text.Refused:
                    kinds = ["unreadable"]
                warnings.extend(dict(level="WARNING", field=field, **{"class": kind})
                                for kind in kinds)
    except publication_text.Refused as error:
        raise eph.Refused(str(error)) from None
    # Ancestry forbids rewriting history; the explicit old-SHA lease atomically
    # rejects any intervening ref change, even one an ordinary FF could replace.
    # Keep hooks and push the immutable tested commit only once.
    if read('rev-parse', 'HEAD') != head:
        raise eph.Refused('local HEAD moved before publication')
    from . import pr_hold, hold_comment
    forge = rec.get("forge", "github")
    held = pr_hold.wanted(rec)
    because = ""
    if held or branch == f"wt/{name}":
        # An explicit repair hold can coincide with a newly protected file.
        because = pr_hold.branch_reason(read, (info.get("base") or {}).get("ref"), head)
    policy = pr_hold.policy(held, rec.get("hold_details"), because)
    held = not policy["review_only"]
    if held:
        # Before the push: a new head must never reach a pull request that was
        # to wait and does not show it.
        try:
            interval = pr_hold.ensure(gh, repo, pr, forge=forge)
        except Exception as error:
            refused = eph.Refused(f"PR #{pr} is NOT HELD: {error}; nothing was pushed; "
                                  "set the hold label by hand")
            refused.needs_hold = True
            raise refused from error
        comment = hold_comment.prepare(pr_hold.explanation(
            rec.get("hold_details"), because, policy.get("release", "")), interval)
        outcome = rec.get("end_publication")
        if outcome is not None:
            # Finalization can fail even after the push and its read-back succeeded.
            outcome.update(pr=pr, hold={"set": False, "reason": "publication failed", **comment})
    try:
        # A merge armed before the label does not read labels again: withdraw it too.
        if providers.provider_for(forge).queue and (head != tip or held):
            from .pr_auto_merge import disarm
            state, _ = disarm(repo, pr, tip, gh=gh, run=run,
                              reason="publication moves the reviewed head")
            if state != "unarmed":
                raise eph.Refused("publication disarm is unproved: " + state)
        if held:
            comment = hold_comment.explain(gh, repo, pr, comment, forge=forge, job=(root, rec))
            if outcome is not None:
                outcome["hold"] = {"set": False, "reason": "publication failed", **comment}
            # A failed comment is retryable, but the label may have vanished during it.
            if not pr_hold._state(gh, repo, pr)[0]:
                raise eph.Refused(f"PR #{pr} is NOT HELD: final label read-back failed; nothing was pushed")
        try:
            result = git('-C', workspace, 'push',
                         f'--force-with-lease=refs/heads/{branch}:{tip}',
                         'origin', f'{head}:refs/heads/{branch}')
        except (OSError, subprocess.SubprocessError):
            raise eph.Refused('publication acknowledgement UNKNOWN; inspect the remote before any retry') from None
        if result.returncode:
            raise eph.Refused('normal publication push refused or unacknowledged; inspect remote and hook result, never bypass')
        try:
            remote = read('ls-remote', '--heads', 'origin', f'refs/heads/{branch}')
        except (eph.Refused, OSError, subprocess.SubprocessError):
            raise eph.Refused('publication read-back UNKNOWN; inspect remote before any retry') from None
        if remote.split() != [head, f'refs/heads/{branch}']:
            raise eph.Refused('publication read-back UNKNOWN; inspect remote, never blindly repeat the push')
    except Exception as error:
        if held:
            error.needs_hold = True
        raise
    result = dict(repo=repo, pr=pr, branch=branch, head=head, verified=True)
    if held:
        result["hold"] = {"set": True, **comment}
    if held or branch == f"wt/{name}":
        result["hold_policy"] = policy
    if warnings:
        result["warnings"] = warnings
    return result
