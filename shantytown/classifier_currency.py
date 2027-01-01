"""Whether this host's execution copy of the PR classifier is current.

Two copies of `pr-risk.py` on one host, both weeks old, once gave opposite
answers for the same pull request, and a job reported one of them as the
verdict. The execution copy is the only one that counts, and only while it is
proved to match its own main branch. Everything else is UNKNOWN.

`python -m shantytown.classifier_currency` prints the answer: exit 0 when
current, exit 2 when UNKNOWN. It reads local git state and changes nothing.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess
import sys
import time

# The refresh job fetches twice an hour, also while it holds an update back.
# Past this age "matches main" is a statement about an old main.
MAX_FETCH_AGE = 2 * 3600
_SHA = re.compile(r"[0-9a-f]{40}")
_SIBLING = re.compile(r"""with_name\(\s*['"]([A-Za-z0-9_.-]+\.py)['"]""")
# What the classifier loads besides its sibling scripts.
_DATA = ("scripts/lib", "config/pr-risk", "config/stack-repositories.json")


def _loads(text: str) -> tuple[set[str], set[str]]:
    """The .py names one script loads: by path, and by plain import.

    The syntax tree, not a pattern: the classifier imports inside functions too,
    and a pattern that misses one import calls a stale rule current."""
    imported = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imported.add(node.module)
    return set(_SIBLING.findall(text)), {f"{name.split('.')[0]}.py" for name in imported}


def _closure(scripts: Path) -> list[str]:
    """The classifier and the sibling scripts it loads, by path or by import.

    The checkout moves only after its own CI, so it is almost always some
    commits behind main. Comparing all of it would make every answer UNKNOWN.

    An import with no file beside the script is the standard library or a
    package, so it is not followed. Its name is still compared: git then shows a
    sibling that was deleted here, or that exists only on main."""
    names, pending = set(), {"pr-risk.py"}
    while pending:
        name = pending.pop()
        names.add(name)
        script = scripts / name
        try:
            text = script.read_text()
        except FileNotFoundError:
            # A link to nowhere is there and unreadable, not absent.
            if name == "pr-risk.py" or script.is_symlink():
                raise
            continue
        by_path, by_import = _loads(text)
        pending |= (by_path | by_import) - names
    return [f"scripts/{name}" for name in sorted(names)] + list(_DATA)


def _unknown(why) -> str:
    return f"UNKNOWN: classifier currency unproved ({why}); take no tier or verdict from any copy"


def read(path: Path, *, run=subprocess.run, now=None) -> tuple[str | None, str]:
    """(revision, line): the revision when the classifier is current, else None."""
    root = path.parents[1]

    def git(*argv, ok=(0,)):
        result = run(["git", "-C", str(root), *argv], capture_output=True, text=True, timeout=30)
        if result.returncode not in ok:
            raise ValueError(f"git {argv[0]} failed")
        return result

    try:
        paths = _closure(path.parent)
        head = git("rev-parse", "HEAD").stdout.strip()
        main = git("rev-parse", "refs/remotes/origin/main").stdout.strip()
        if not _SHA.fullmatch(head) or not _SHA.fullmatch(main):
            raise ValueError("revision unreadable")
        fetched = Path(git("rev-parse", "--absolute-git-dir").stdout.strip()) / "FETCH_HEAD"
        age = (time.time() if now is None else now) - fetched.stat().st_mtime
        if not -60 <= age <= MAX_FETCH_AGE:
            raise ValueError(f"main was last fetched {age / 3600:.1f} h ago")
        if git("status", "--porcelain", "--", *paths).stdout.strip():
            raise ValueError("the execution copy has local changes")
        if git("diff", "--quiet", head, main, "--", *paths, ok=(0, 1)).returncode:
            raise ValueError(f"the execution copy at {head[:12]} is behind main {main[:12]}")
    except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as error:
        why = str(error) if type(error) is ValueError else type(error).__name__
        return None, _unknown(why)
    return head, f"current: {path} at {head}"


def main() -> int:
    from .ephemeral import Refused
    from .forge_lifecycle import _helper
    try:
        revision, line = read(_helper())
    except Refused as error:
        revision, line = None, _unknown(error)
    print(line)
    return 0 if revision else 2


if __name__ == "__main__":
    sys.exit(main())
