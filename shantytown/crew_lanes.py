"""Crew lanes: the one sanctioned writer and the consumer re-check.

Quipu refuses SHACL-SPARQL at registry load, so `CrewLaneShape` is Core-only.
The two cross-lane invariants are enforced here instead:

* Selector uniqueness BY IDENTITY. A lane's IRI is minted from its normalized
  selector (`lane:ops` -> `a:crew-lane-ops`), so two records with one selector
  are the same node. Restating a lane identically collapses; a conflicting
  restatement is refused.
* The share cap. `write` validates the WHOLE prospective lane set (existing
  lanes plus the proposal) under one host lock before anything is written, and
  refuses when the minimum capacity shares sum above one.

Every consumer re-checks both on read (`read_lanes`). A violation, failed,
empty or incomplete read is UNKNOWN, never a valid allocation.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

# The deployment's ontology namespace (aegis-oo2). At import this is the
# ambient SHANTY_ONTO_NS or the example default; main() rebinds it to the
# deployment's for the duration of one command, and refuses the example.
NS = os.environ.get("SHANTY_ONTO_NS") or "http://shantytown.example/ontology/"
PROV = "http://www.w3.org/ns/prov#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
XSD = "http://www.w3.org/2001/XMLSchema#"
BANDS = ("milestone", "normal", "never-starved")
EXECUTORS = ("ephemeral-codex", "crew")
DEFAULT_EXECUTOR = "ephemeral-codex"
DEFAULT_UNATTENDED_HOURS = 8
SHARE_CAP = Decimal("1")
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
_LOCAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class LaneRefused(ValueError):
    """The prospective lane set breaks an invariant; nothing was written."""


def normalize_selector(raw: str) -> str:
    """`lane:<slug>`, lower case. Anything else is refused, not repaired."""
    if not isinstance(raw, str):
        raise LaneRefused("selector must be a string")
    selector = raw.strip().lower()
    slug = selector.removeprefix("lane:")
    if not selector.startswith("lane:") or not _SLUG.fullmatch(slug):
        raise LaneRefused(f"selector {raw!r} is not lane:<a-z0-9->")
    return selector


def lane_iri(selector: str) -> str:
    return f"{NS}crew-lane-{normalize_selector(selector).removeprefix('lane:')}"


@dataclasses.dataclass(frozen=True)
class Lane:
    name: str
    lead: str          # local name of an aegis:CrewMember
    selector: str
    epic: str          # local name of an aegis:WorkItem
    band: str
    share: Decimal
    source: str        # local name of the operator message the lane derives from
    executor: str = DEFAULT_EXECUTOR
    unattended_hours: int = DEFAULT_UNATTENDED_HOURS

    @property
    def iri(self) -> str:
        return lane_iri(self.selector)

    @classmethod
    def from_dict(cls, row: dict) -> "Lane":
        try:
            share = Decimal(str(row["share"]))
        except (KeyError, InvalidOperation) as error:
            raise LaneRefused(f"lane share is not a decimal: {row.get('share')!r}") from error
        if not share.is_finite():
            raise LaneRefused(f"lane share is not finite: {row.get('share')!r}")
        return cls(name=row.get("name"), lead=row.get("lead"),
                   selector=normalize_selector(row.get("selector")),
                   epic=row.get("epic"), band=row.get("band"), share=share,
                   source=row.get("source"),
                   executor=row.get("executor", DEFAULT_EXECUTOR),
                   unattended_hours=row.get("unattended_hours", DEFAULT_UNATTENDED_HOURS))


def lane_problems(lane: Lane) -> list[str]:
    """Per-lane checks, mirroring CrewLaneShape so a refusal names its field."""
    problems = []
    if not isinstance(lane.name, str) or not lane.name.strip():
        problems.append("name is empty")
    for field in ("lead", "epic", "source"):
        value = getattr(lane, field)
        if not isinstance(value, str) or not _LOCAL.fullmatch(value):
            problems.append(f"{field} {value!r} is not an ontology local name")
    if lane.band not in BANDS:
        problems.append(f"band {lane.band!r} not in {BANDS}")
    if lane.executor not in EXECUTORS:
        problems.append(f"executor {lane.executor!r} not in {EXECUTORS}")
    if not isinstance(lane.share, Decimal) or not lane.share.is_finite():
        problems.append(f"share {lane.share!r} is not a finite decimal")
    elif not (Decimal(0) <= lane.share <= SHARE_CAP):
        problems.append(f"share {lane.share} outside [0, 1]")
    if (not isinstance(lane.unattended_hours, int) or isinstance(lane.unattended_hours, bool)
            or lane.unattended_hours < 1):
        problems.append(f"unattended_hours {lane.unattended_hours!r} is not an integer >= 1")
    return [f"{lane.selector}: {p}" for p in problems]


def merge(existing: list[Lane], proposed: list[Lane]) -> dict[str, Lane]:
    """The prospective set by identity. Identical restatement collapses."""
    lanes: dict[str, Lane] = {}
    for lane in [*existing, *proposed]:
        held = lanes.get(lane.iri)
        if held is not None and held != lane:
            raise LaneRefused(f"{lane.selector}: conflicting restatement of {lane.iri}; "
                              "changing a lane is not this writer's job")
        lanes[lane.iri] = lane
    return lanes


def set_problems(lanes: dict[str, Lane] | list[Lane]) -> list[str]:
    """Whole-set invariants: per-lane fields, one node per selector, share cap."""
    rows = list(lanes.values()) if isinstance(lanes, dict) else list(lanes)
    problems = [p for lane in rows for p in lane_problems(lane)]
    seen: dict[str, int] = {}
    for lane in rows:
        seen[lane.selector] = seen.get(lane.selector, 0) + 1
    problems += [f"{s}: selector is held by {n} lanes" for s, n in seen.items() if n > 1]
    total = sum((lane.share for lane in rows
                 if isinstance(lane.share, Decimal) and lane.share.is_finite()), Decimal(0))
    if total > SHARE_CAP:
        problems.append(f"minimum capacity shares sum to {total}, above {SHARE_CAP}")
    return problems


def _literal(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def to_turtle(lanes: list[Lane]) -> str:
    """Exact-IRI Turtle for the governed adapter: every subject typed."""
    out = []
    for lane in sorted(lanes, key=lambda item: item.iri):
        out.append(
            f"<{lane.iri}> a <{NS}CrewLane> ;\n"
            f"    <{RDFS}label> {_literal(lane.name)} ;\n"
            f"    <{NS}laneLead> <{NS}{lane.lead}> ;\n"
            f"    <{NS}laneSelectorLabel> {_literal(lane.selector)} ;\n"
            f"    <{NS}laneEpic> <{NS}{lane.epic}> ;\n"
            f"    <{NS}priorityBand> {_literal(lane.band)} ;\n"
            f"    <{NS}minCapacityShare> \"{format(lane.share, 'f')}\"^^<{XSD}decimal> ;\n"
            f"    <{NS}laneExecutor> {_literal(lane.executor)} ;\n"
            f"    <{NS}unattendedAfterHours> \"{lane.unattended_hours}\"^^<{XSD}integer> ;\n"
            f"    <{PROV}wasDerivedFrom> <{NS}{lane.source}> .\n")
    return "\n".join(out)


# --- reading ----------------------------------------------------------------

def _derived(ns: str) -> dict:
    fields = {
        "name": f"{RDFS}label", "lead": f"{ns}laneLead", "selector": f"{ns}laneSelectorLabel",
        "epic": f"{ns}laneEpic", "band": f"{ns}priorityBand", "share": f"{ns}minCapacityShare",
        "executor": f"{ns}laneExecutor", "unattended_hours": f"{ns}unattendedAfterHours",
        "source": f"{PROV}wasDerivedFrom",
    }
    #: Every lane triple, one row per value, so a second value for a singleton is
    #: seen rather than silently picked (the crew_lanes OPTIONAL form hides it).
    pattern = (f"?lane a <{ns}CrewLane> ; ?p ?o . "
               f"VALUES ?p {{ {' '.join(f'<{p}>' for p in fields.values())} }}")
    return {"NS": ns, "FIELDS": fields, "_PATTERN": pattern,
            "LANE_TRIPLES": f"SELECT ?lane ?p ?o WHERE {{ {pattern} }}"}


def configure(ns: str) -> dict:
    """Bind the module to namespace `ns`; return the previous binding."""
    previous = {key: globals()[key] for key in ("NS", "FIELDS", "_PATTERN", "LANE_TRIPLES")}
    globals().update(_derived(ns))
    return previous


globals().update(_derived(NS))
_IRI = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|\\^`]+')


def lane_triples(graph: str | None = None) -> str:
    """The lane read, scoped to the graph the writer writes (default dataset if none)."""
    if graph is None:
        return LANE_TRIPLES
    if not _IRI.fullmatch(graph):
        raise LaneRefused(f"graph {graph!r} is not an absolute IRI")
    return f"SELECT ?lane ?p ?o WHERE {{ GRAPH <{graph}> {{ {_PATTERN} }} }}"


def read_rows(registry, graph: str | None = None) -> list[dict]:
    """One complete lane read, or Unknown. Truncated, failed, refused: never rows."""
    from .answer import CouldNotLook
    from .quipu import QuipuQueryRejected
    try:
        answer = registry._query_answer(lane_triples(graph))
    except (CouldNotLook, QuipuQueryRejected, OSError, ValueError) as error:
        raise Unknown(f"lane read failed: {type(error).__name__}: {error}") from error
    if not answer.complete:
        raise Unknown(f"lane read truncated: {answer.note() or 'quipu capped the result'}")
    return answer.exact()


def _value(cell):
    if isinstance(cell, dict):
        cell = cell.get("value")
    return None if cell is None else str(cell)


def _local(iri: str | None):
    if iri is None:
        return None
    for prefix in (NS, "aegis:", "a:"):
        if iri.startswith(prefix):
            return iri[len(prefix):]
    return iri


class Unknown(Exception):
    """A lane read that cannot be trusted as an allocation."""


def lanes_from_triples(rows: list[dict]) -> list[Lane]:
    """Build lanes from LANE_TRIPLES rows, or raise Unknown."""
    by_field = {v: k for k, v in FIELDS.items()}
    values: dict[str, dict[str, list[str]]] = {}
    for row in rows:
        lane, predicate, obj = (_value(row.get(k)) for k in ("lane", "p", "o"))
        if lane is None or predicate is None or obj is None:
            raise Unknown("lane row has an unbound column")
        predicate = predicate.replace("rdfs:", RDFS).replace("prov:", PROV).replace("aegis:", NS)
        field = by_field.get(predicate)
        if field is None:
            raise Unknown(f"unexpected lane predicate {predicate}")
        values.setdefault(lane.replace("aegis:", NS), {}).setdefault(field, []).append(obj)
    lanes = []
    for iri, fields in values.items():
        missing = [f for f in FIELDS if f not in fields]
        multiple = [f for f, v in fields.items() if len(set(v)) > 1]
        if missing or multiple:
            raise Unknown(f"{iri}: missing {missing} multiple {multiple}")
        one = {f: v[0] for f, v in fields.items()}
        try:
            hours = int(one["unattended_hours"])
            lane = Lane(name=one["name"], lead=_local(one["lead"]),
                        selector=normalize_selector(one["selector"]),
                        epic=_local(one["epic"]), band=one["band"],
                        share=Decimal(one["share"]), source=_local(one["source"]),
                        executor=one["executor"], unattended_hours=hours)
        except (ValueError, InvalidOperation, LaneRefused) as error:
            raise Unknown(f"{iri}: {error}") from error
        if lane.iri != iri:
            raise Unknown(f"{iri} does not match its selector identity {lane.iri}")
        lanes.append(lane)
    return lanes


def read_lanes(rows, *, truncated: bool = False) -> list[Lane]:
    """The consumer re-check. Returns lanes only when the set is trustworthy."""
    if rows is None or truncated:
        raise Unknown("lane read failed or was truncated")
    lanes = lanes_from_triples(rows)
    if not lanes:
        raise Unknown("no lanes: empty is not an allocation")
    problems = set_problems(lanes)
    if problems:
        raise Unknown("; ".join(problems))
    return lanes


# --- the serialized writer -----------------------------------------------------

@contextlib.contextmanager
def _writer_lock(path: Path):
    path.parent.mkdir(exist_ok=True)          # inside an existing root only; never creates a root
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def write(proposed: list[Lane], *, read_existing, project, lock_path: Path) -> list[str]:
    """Validate the whole prospective set, then project only what is new.

    `read_existing()` returns LANE_TRIPLES rows (raise to refuse). `project(turtle)`
    performs the governed write and raises unless it is verified. The lock is
    held across read, check and write so two writers cannot both pass the cap.
    Returns the IRIs written; an identical restatement writes nothing.
    """
    with _writer_lock(lock_path):
        rows = read_existing()
        existing = lanes_from_triples(rows) if rows else []
        prospective = merge(existing, proposed)
        problems = set_problems(prospective)
        if problems:
            raise LaneRefused("; ".join(problems))
        held = {lane.iri for lane in existing}
        new = [lane for iri, lane in prospective.items() if iri not in held]
        if new:
            project(to_turtle(new))
        return sorted(lane.iri for lane in new)


def _adapter_project(task: str, graph: str | None):
    adapter = Path(os.environ.get("ST_GRAPH_EXTRACT_ADAPTER") or
                   Path.home() / ".claude/skills/graph-extract/scripts/ingest-episode.py")

    def project(turtle: str) -> None:
        argv = [sys.executable, str(adapter), "--turtle", "-", "--task", task]
        if graph:
            argv += ["--graph", graph]
        done = subprocess.run(argv, input=turtle, text=True, capture_output=True, timeout=300)
        sys.stderr.write(done.stdout[-2000:] + done.stderr[-2000:])
        if done.returncode != 0:
            raise RuntimeError(f"governed write not verified (adapter exit {done.returncode}); "
                               "inspect the destination before any retry")
    return project


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m shantytown.crew_lanes")
    sub = parser.add_subparsers(dest="verb", required=True)
    w = sub.add_parser("write", help="validate the whole lane set, then write new lanes")
    w.add_argument("spec", type=Path, help="JSON list of lanes")
    w.add_argument("--task", required=True)
    w.add_argument("--graph")
    w.add_argument("--dry-run", action="store_true")
    w.add_argument("--root", type=Path, default=None,
                   help="deployment root (default: st's resolver: SHANTY_ROOT, walk-up, pointer)")
    c = sub.add_parser("check", help="read every lane and apply the consumer re-check")
    c.add_argument("--graph")
    c.add_argument("--root", type=Path, default=None,
                   help="deployment root (default: st's resolver: SHANTY_ROOT, walk-up, pointer)")
    args = parser.parse_args(argv)
    from .deployment import resolve_root, BY_CWD
    from .quipu import QuipuRegistry, DEFAULT_ONTO
    root, how = resolve_root(args.root)
    deployment = root if how != BY_CWD and root.is_dir() else None
    try:
        registry = QuipuRegistry(client_label="crew-lanes", timeout=30, root=deployment)
    except Exception as error:
        print(f"crew lanes UNKNOWN: registry unavailable: {type(error).__name__}: {error}")
        return 3
    if registry.onto == DEFAULT_ONTO:
        print("refused: the ontology namespace is not configured (SHANTY_ONTO_NS); "
              "lanes are never read or written under the example namespace")
        return 2
    previous = configure(registry.onto)
    try:
        return _run(args, registry, root, how)
    finally:
        configure(previous["NS"])


def _run(args, registry, root, how) -> int:
    if args.graph is not None and not _IRI.fullmatch(args.graph):
        print(f"usage: --graph must be an absolute IRI, got {args.graph!r}")
        return 2
    if args.verb == "check":
        try:
            lanes = read_lanes(read_rows(registry, args.graph))
        except (Unknown, LaneRefused) as error:
            print(f"crew lanes UNKNOWN: {error}")
            return 3
        for lane in sorted(lanes, key=lambda item: item.selector):
            print(f"{lane.selector} {lane.name} lead={lane.lead} share={lane.share} band={lane.band}")
        return 0
    try:
        rows = json.loads(args.spec.read_text())
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise LaneRefused("spec must be a JSON list of lane objects")
        proposed = [Lane.from_dict(row) for row in rows]
        lane_triples(args.graph)
    except (OSError, ValueError, LaneRefused) as error:
        print(f"refused: {error}")
        return 2
    # One lock per DEPLOYMENT (rex-4): resolve the root the way st does, and never
    # invent one; a cwd-relative fallback would give each operator a private lock.
    from .deployment import BY_CWD
    if how == BY_CWD or not root.is_dir():
        print(f"refused: no shantytown deployment root found ({root}); pass --root or set SHANTY_ROOT")
        return 2
    project = ((lambda turtle: print(turtle)) if args.dry_run
               else _adapter_project(args.task, args.graph))
    try:
        written = write(proposed, read_existing=lambda: read_rows(registry, args.graph),
                        project=project, lock_path=root / "crew-lanes" / "writer.lock")
    except LaneRefused as error:
        print(f"refused: {error}")
        return 2
    except Unknown as error:
        print(f"refused, existing lanes UNKNOWN: {error}")
        return 3
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"write UNKNOWN: {error}")
        return 3
    verb = "would write" if args.dry_run else "written"
    # --dry-run stdout is the Turtle alone, so it can be piped to a validator;
    # the summary goes to stderr there.
    print(f"{verb}: " + (", ".join(written) if written else "nothing new"),
          file=sys.stderr if args.dry_run else sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
