"""Anonymous per-PR evidence from a local state snapshot, with no live lookups."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path

from . import ephemeral as eph, ephemeral_archive, pr_events as pe


@dataclass
class Evidence:
    has_jobs: bool = False
    admitted: set = field(default_factory=set)
    heads: Counter = field(default_factory=Counter)
    missing_head: bool = False
    comments: dict[tuple[str, str], set[int]] = field(default_factory=lambda: defaultdict(set))
    missing_comment: bool = False
    followups: int | None = 0
    repairs: int = 0
    merged: bool = False
    commits: set = field(default_factory=set)

    def job(self, row):
        self.has_jobs = True
        result = row.get("result") or {}
        verdict = result.get("verdict")
        if row.get("job") == "review" and verdict in ("approve", "request-changes"):
            head = eph.reported_review_head(row)
            if isinstance(head, str) and pe._SHA.fullmatch(head):
                self.heads[head] += 1
                # A replay can attach the same posted receipt to several jobs.
                receipt = row.get("review_comment")
                if (isinstance(receipt, dict) and receipt.get("state") == "posted"
                        and receipt.get("head") == head and receipt.get("verdict") == verdict
                        and type(receipt.get("id")) is int and receipt["id"] > 0):
                    self.comments[head, verdict].add(receipt["id"])
                else:
                    self.missing_comment = True
            else:
                self.missing_head = True
            # Older snapshots only have the findings in private prose.
            count = result.get("optional_followups")
            if type(count) is not int or count < 0:
                self.followups = None
            elif self.followups is not None:
                self.followups += count
        if (row.get("job") == "task" and (row.get("recruit") or {}).get("source")
                == pe.RECRUIT_SOURCES["task", "changes-requested"] and verdict == "done"):
            self.repairs += 1
        if verdict == "merged" or (row.get("landing") or {}).get("state") == "merged":
            self.merged = True
        proof = row.get("terminal_merge") or (row.get("terminal_reconciliation") or {}).get("merge")
        if (proof and proof.get("verified") is True
                and all(proof.get(k) == row.get(k) for k in ("repo", "pr", "head"))
                and isinstance(proof.get("base"), str) and proof["base"]
                and pe._SHA.fullmatch(proof.get("head") or "")
                and pe._SHA.fullmatch(proof.get("merge_commit") or "")):
            self.merged = True
            self.commits.add((proof["base"], proof["merge_commit"]))

    def metrics(self, red, coverage):
        jobs_known = self.has_jobs and coverage["jobs"] == "read"
        known = jobs_known and not self.missing_head
        return dict(
            admitted_review_rounds=len(self.admitted) if coverage["events"] == "read" else None,
            review_rounds=len(self.heads) if known else None,
            repeated_same_head_verdicts=self.heads.total() - len(self.heads) if known else None,
            repeated_same_head_comments=(
                sum(len(ids) - 1 for ids in self.comments.values())
                if known and self.heads and not self.missing_comment else None
            ),
            optional_followups=self.followups if jobs_known and (self.heads or self.missing_head) else None,
            blocker_repairs=self.repairs if jobs_known else None,
            merged=True if self.merged else None,
            post_merge_ci_red=True if len(self.commits) == 1 and self.commits & red else None,
        )


def _jobs(root):
    # The normal history reader silently skips damaged archives. Here that
    # could turn a lost verdict into an apparently clean first round.
    if not eph.ledger_dir(root).is_dir():
        raise OSError
    seen = set()
    for directory in [eph.ledger_dir(root), *ephemeral_archive._months(root)]:
        for path in eph.record_files(directory):
            if path.stem in seen:
                continue
            row = eph._read_record(root, path)
            if row.get("name") != path.stem:
                raise ValueError
            seen.add(path.stem)
            yield row


def _events(root):
    path = pe.ledger_path(root)
    with eph._open_record(root, path) as (stream, _):
        for line in stream:
            yield json.loads(line)


def report(root):
    prs = defaultdict(Evidence)
    red = defaultdict(set)
    coverage = {}
    for source, reader in (("jobs", _jobs), ("events", _events)):
        coverage[source] = "empty"
        try:
            for row in reader(root):
                coverage[source] = "read"
                repo, pr = row.get("repo"), row.get("pr")
                scope = (row.get("forge") or "github", repo)
                if not isinstance(repo, str) or not pe._REPO.fullmatch(repo):
                    continue
                if type(pr) is int and pr > 0:
                    if source == "jobs":
                        prs[scope, pr].job(row)
                    elif row.get("outcome") == "admitted":
                        if row.get("job") == "review":
                            if not pe._SHA.fullmatch(row.get("head") or ""):
                                raise ValueError
                            prs[scope, pr].admitted.add(row["head"])
                        if (row.get("auto_merge_execution") or {}).get("after") == "merged":
                            prs[scope, pr].merged = True
                # Settlement retains branch and failing checks but drops the
                # main-red reason. A PR check on the same SHA is not enough.
                elif (source == "events" and pr is None and row.get("job") == "task"
                      and row.get("branch") and isinstance(row.get("failing"), list)
                      and row["failing"] and row.get("outcome") == "admitted"
                      and all(isinstance(check, str) and check.strip() for check in row["failing"])):
                    red[scope].add((row["branch"], row.get("head")))
        except (OSError, ValueError, TypeError, AttributeError, eph.Refused):
            coverage[source] = "unknown"
    rows = [e.metrics(red[scope], coverage) for (scope, _), e in prs.items()]
    return {"sources": coverage, "prs": sorted(rows, key=json.dumps)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    print(json.dumps(report(parser.parse_args().snapshot), sort_keys=True))
