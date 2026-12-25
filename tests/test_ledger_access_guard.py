"""Only ephemeral and ephemeral_archive list the job ledger (aegis-wye3.2).

Finished records move from <root>/ephemeral/ to ephemeral/archive/YYYY-MM/.
Four review rounds each found one more reader that listed the hot directory
itself and so silently lost archived history. Every reader now goes through
ephemeral.records() / ledger_names() / hot_names() / ledger_files(); this test
turns "did we find them all" into a failure on any new direct listing.

A hit is, outside the two ledger modules, in shantytown/ or scripts/:
- a string glob for ledger records ("eph-*.json", "eph-*");
- a directory listing (os.scandir, os.listdir, os.walk, .iterdir, .glob,
  .rglob) whose expression names ledger_dir or PREFIX, or a variable that was
  assigned from ledger_dir(...) in the same function;
- a function that lists any directory AND tests names against the "eph-"
  record prefix (job_economics scanned a ledger path passed in by its caller);
- a function that lists any directory AND names the archive layout (the
  "archive" directory or a YYYY-MM month pattern): a second walker of it.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LEDGER_MODULES = {"shantytown/ephemeral.py", "shantytown/ephemeral_archive.py"}
# Not the ledger: these glob signed per-slot launch manifests named after the
# slot, in their own directories (job_manifest: the renderer's manifest dir;
# job_launch: /etc/shantytown/jobs or its macOS equivalent).
NOT_THE_LEDGER = {
    ("shantytown/job_manifest.py", "directory.glob('eph-*.json')"),
    ("shantytown/job_launch.py", "BASE.glob('eph-*.json')"),
}
# Functions that list a directory and test the "eph-" prefix on something that
# is not a ledger record: fleet_storage.inventory names ephemeral WORKTREES
# (eph-<job> checkouts) on the fleet mount.
PREFIX_NOT_THE_LEDGER = {("shantytown/fleet_storage.py", "inventory")}
# A test of a file name against the shapes of job names.
JOB_FILE_TESTS = {"PREFIX", "is_record_file", "looks_like_job"}
LISTERS = {"scandir", "listdir", "walk", "iterdir", "glob", "rglob"}
MONTH_PATTERN = re.compile(r"\[0-9\]\{4\}-\[0-9\]\{2\}|\\d\{4\}-\\d\{2\}")
# Functions that walk some other "archive" directory, not the job ledger's.
LAYOUT_NOT_THE_LEDGER: set[tuple[str, str]] = set()
RECORD_GLOB = re.compile(r"(^|[/\\])eph-(\*|\[)")


def _segmenter(source: str):
    """ast.get_source_segment without re-splitting the file on every call.

    The stdlib helper splits the whole source each time, so calling it per node
    is quadratic: on the largest module that took over 60 s under Python 3.11
    and tripped the per-test timeout. Offsets are UTF-8 byte columns, as in ast.
    """
    # Only \r\n, \r and \n end a line for ast; str.splitlines also splits on
    # form feeds and Unicode separators, which would shift line numbers.
    lines = [line.encode() for line in re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", source)]

    def segment(node):
        try:
            start, end = node.lineno - 1, node.end_lineno - 1
            first, last = node.col_offset, node.end_col_offset
        except AttributeError:
            return None
        if end is None or last is None:
            return None
        if start == end:
            return lines[start][first:last].decode()
        parts = [lines[start][first:], *lines[start + 1:end], lines[end][:last]]
        return b"".join(parts).decode()

    return segment


def _hits(source: str, path: str) -> list[str]:
    tree = ast.parse(source)
    segment_of = _segmenter(source)
    found = []
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def scope(node):
        while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents[node]
        return node

    ledger_vars: dict[ast.AST, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and "ledger_dir" in (segment_of(node.value) or ""):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    ledger_vars.setdefault(scope(node), set()).add(target.id)
    prefix_scopes = {scope(n) for n in ast.walk(tree)
                     if (isinstance(n, ast.Constant) and n.value == "eph-")
                     or (isinstance(n, ast.Attribute) and n.attr == "PREFIX")
                     or (isinstance(n, ast.Name) and n.id in JOB_FILE_TESTS)
                     or (isinstance(n, ast.Attribute) and n.attr in JOB_FILE_TESTS)}
    layout_scopes = {scope(n) for n in ast.walk(tree)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)
                     and (n.value == "archive" or MONTH_PATTERN.search(n.value))}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and RECORD_GLOB.search(node.value):
            call = parents.get(node)
            segment = segment_of(call) if isinstance(call, ast.Call) else repr(node.value)
            if (path, segment) not in NOT_THE_LEDGER:
                found.append(f"{path}:{node.lineno}: record glob {segment}")
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in LISTERS:
                continue
            segment = segment_of(node) or ""
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            if ("ledger_dir" in segment or "PREFIX" in segment
                    or names & ledger_vars.get(scope(node), set())
                    or (scope(node) in layout_scopes and isinstance(scope(node), ast.FunctionDef)
                        and (path, scope(node).name) not in LAYOUT_NOT_THE_LEDGER)
                    or (scope(node) in prefix_scopes
                        and (path, getattr(scope(node), "name", "")) not in PREFIX_NOT_THE_LEDGER)):
                found.append(f"{path}:{node.lineno}: ledger listing {segment}")
    return found


def test_no_code_outside_the_ledger_modules_lists_the_ledger():
    hits = []
    for base in ("shantytown", "scripts"):
        for file in sorted((REPO / base).rglob("*.py")):
            rel = file.relative_to(REPO).as_posix()
            if rel in LEDGER_MODULES or "__pycache__" in file.parts:
                continue
            hits += _hits(file.read_text(), rel)
        for file in sorted((REPO / base).rglob("*.sh")):
            for n, line in enumerate(file.read_text().splitlines(), 1):
                if RECORD_GLOB.search(line) or "ephemeral/eph-" in line:
                    hits.append(f"{file.relative_to(REPO).as_posix()}:{n}: {line.strip()}")
    assert hits == [], ("list the ledger through ephemeral.records/ledger_names/"
                        "hot_names/ledger_files, never directly:\n" + "\n".join(hits))


def test_the_allowlist_still_names_real_lines():
    for rel, segment in NOT_THE_LEDGER:
        assert segment in (REPO / rel).read_text(), (rel, segment)
    for rel, function in PREFIX_NOT_THE_LEDGER:
        assert f"def {function}(" in (REPO / rel).read_text(), (rel, function)


def test_the_guard_catches_every_listing_shape():
    """Positive control: each forbidden shape is reported."""
    shapes = [
        "def f(root):\n    return list(ledger_dir(root).glob('*.json'))\n",
        "def f(root):\n    d = eph.ledger_dir(root)\n    return os.listdir(d)\n",
        "def f(root):\n    d = eph.ledger_dir(root)\n    return sorted(d.iterdir())\n",
        "def f(root):\n    with os.scandir(ledger_dir(root)) as e:\n        return list(e)\n",
        "def f(d):\n    return list(d.glob('eph-*.json'))\n",
        "def f(d):\n    return list(d.glob(f'{eph.PREFIX}*.json'))\n",
        # job_economics before the fix: a ledger path from its caller.
        ("def f(directory):\n    with os.scandir(directory) as entries:\n"
         "        return [e for e in entries if e.name.startswith('eph-')]\n"),
        ("def f(directory):\n    with os.scandir(directory) as entries:\n"
         "        return [e for e in entries if job_names.is_record_file(e.name)]\n"),
        # A second archive walker (job_economics' first archive fix).
        ("def f(fd):\n    with os.scandir(fd) as entries:\n"
         "        return [e for e in entries if e.name == 'archive' or"
         " re.fullmatch(r'[0-9]{4}-[0-9]{2}', e.name)]\n"),
    ]
    for source in shapes:
        assert _hits(source, "x.py"), source
    assert _hits("def f(d):\n    return list(d.glob('agent-eph-*'))\n", "x.py") == []
    assert _hits("def f(root):\n    p = ledger_dir(root) / 'x.lock'\n    return p.exists()\n",
                 "x.py") == []
