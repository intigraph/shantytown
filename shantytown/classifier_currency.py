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
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# The refresh job fetches twice an hour, also while it holds an update back.
# Past this age "matches main" is a statement about an old main.
MAX_FETCH_AGE = 2 * 3600
_SHA = re.compile(r"[0-9a-f]{40}")
# What the classifier loads besides its sibling scripts.
_DATA = ("scripts/lib", "config/pr-risk", "config/stack-repositories.json")
# Calls that run a file named by path: the position of that path.
_PATH_LOADERS = {"spec_from_file_location": 1, "SourceFileLoader": 1, "SourcelessFileLoader": 1,
                 "ExtensionFileLoader": 1, "run_path": 0}
_NAME_LOADERS = {"import_module", "__import__", "run_module"}
_LOADERS = {*_PATH_LOADERS, *_NAME_LOADERS}


def _constant(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _path(node, script: Path) -> Path | None:
    """The path an expression built from `__file__` and literals names, else None."""
    if isinstance(node, ast.Name) and node.id == "__file__":
        return script
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base, name = _path(node.left, script), _constant(node.right)
        return base / name if base and name else None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _path(node.value, script)
        return base.parent if base else None
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents" and isinstance(node.slice, ast.Constant)):
        base, depth = _path(node.value.value, script), node.slice.value
        return base.parents[depth] if base and type(depth) is int and 0 <= depth < len(base.parents) else None
    if isinstance(node, ast.Call) and not node.keywords:
        if isinstance(node.func, ast.Name) and node.func.id in {"Path", "str"} and len(node.args) == 1:
            return _path(node.args[0], script)
        if isinstance(node.func, ast.Attribute):
            base = _path(node.func.value, script)
            if base and node.func.attr in {"resolve", "absolute"} and not node.args:
                return base
            if base and node.func.attr == "with_name" and len(node.args) == 1:
                name = _constant(node.args[0])
                return base.parent / name if name else None
    return None


def _not_python(node) -> bool:
    """Whether a computed file name surely ends in something other than .py."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        node = node.right
    elif isinstance(node, ast.JoinedStr) and node.values:
        node = node.values[-1]
    tail = _constant(node)
    return tail is not None and "." in tail and not tail.endswith(".py")


def _module(base: Path, dotted: str, names=()) -> tuple[set[Path], set[Path]]:
    """(compare, follow) for one import below `base`.

    The file and the folder of the first name are both compared: a package wins
    over a module of the same name, so a stale folder beside a current file is
    what runs. `names` may be modules of a package or plain attributes."""
    parts = dotted.split(".") if dotted else []
    compare = {base / f"{part}{end}" for part in (parts[:1] or names) for end in (".py", "")}
    follow = set(compare)
    if not parts:
        follow.add(base / "__init__.py")
    for depth in range(1, len(parts) + 1):
        here = base.joinpath(*parts[:depth])
        follow |= {here.with_name(here.name + ".py"), here / "__init__.py"}
    follow |= {base.joinpath(*parts, name + ".py") for name in names}
    follow |= {base.joinpath(*parts, name, "__init__.py") for name in names}
    return compare, {path for path in follow if path.suffix == ".py"}


def _loads(text: str, script: Path, scripts: Path) -> tuple[set[Path], set[Path]]:
    """(compare, follow): the paths one script loads, by path and by import.

    The syntax tree, not a pattern: the classifier imports inside functions too,
    and a pattern that misses one import calls a stale rule current. A load whose
    target cannot be read from the source raises, because the file it would run
    was never compared. Code that hides a loader, for example behind getattr, or
    that imports from a folder it adds to sys.path, is not seen."""
    compare, follow, called = set(), set(), set()

    def unresolved(node):
        raise ValueError(f"{script.name}:{node.lineno} loads code from a path that cannot be resolved")

    def module(base, dotted, names=()):
        found = _module(base, dotted, names)
        compare.update(found[0])
        follow.update(found[1])
        return found[1]

    # ast.walk goes from the outside in, so a call is seen before its own name.
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module(scripts, alias.name)
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            if any(alias.asname and alias.name in _LOADERS for alias in node.names):
                unresolved(node)  # called under a name this check does not know
            base = scripts
            if node.level:
                base = script.parents[node.level - 1] if node.level <= len(script.parents) else None
                if base is None or not base.is_relative_to(scripts):
                    unresolved(node)
            if "*" in names and (base / (node.module or "").replace(".", "/")).is_dir():
                unresolved(node)
            found = module(base, node.module or "", names)
            # Without a file, an absolute import is the standard library. A
            # relative one is a file that is not where this check looked.
            if node.level and not any(path.exists() for path in found):
                unresolved(node)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            called.add(id(node.func))
            if name in _PATH_LOADERS:
                at = _PATH_LOADERS[name]
                target = _path(node.args[at], script) if len(node.args) > at else None
                if target is None:
                    unresolved(node)
                compare.add(target)
                follow.add(target)
            elif name in _NAME_LOADERS:
                dotted = _constant(node.args[0]) if len(node.args) == 1 and not node.keywords else None
                if not dotted or dotted.startswith("."):
                    unresolved(node)
                module(scripts, dotted)
            elif name == "with_name":
                target = _constant(node.args[0]) if len(node.args) == 1 else None
                if target is None and not (node.args and _not_python(node.args[0])):
                    unresolved(node)
                if target and target.endswith(".py"):
                    compare.add(script.parent / target)
                    follow.add(script.parent / target)
            elif isinstance(node.func, ast.Name) and name in {"exec", "eval"}:
                unresolved(node)
        elif isinstance(node, (ast.Name, ast.Attribute)) and id(node) not in called:
            if getattr(node, "attr", getattr(node, "id", None)) in _LOADERS:
                unresolved(node)  # passed on or renamed: its calls are not visible here
    return compare, follow


def _refuse_links(root: Path, path: Path) -> None:
    """Git compares a link as the text of its target, never what the target holds."""
    def fail(error):
        raise error

    inside = [root.joinpath(*path.parts[:n]) for n in range(1, len(path.parts) + 1)]
    if (root / path).is_dir() and not any(p.is_symlink() for p in inside):
        for folder, folders, files in os.walk(root / path, onerror=fail):
            inside += [Path(folder, name) for name in (*folders, *files)]
    for found in inside:
        if found.is_symlink():
            raise ValueError(f"{found.relative_to(root)} is a link, and its target is not compared")


def _closure(scripts: Path) -> list[str]:
    """The classifier and the sibling code it loads, by path or by import.

    The checkout moves only after its own CI, so it is almost always some
    commits behind main. Comparing all of it would make every answer UNKNOWN.

    An import with no file beside the script is the standard library or a
    package, so it is not followed. Its name is still compared: git then shows a
    sibling that was deleted here, or that exists only on main."""
    root = scripts.parent
    seen, pending, compared = set(), {scripts / "pr-risk.py"}, {root / name for name in _DATA}
    compared |= pending
    while pending:
        script = min(pending)  # in order, so the same cause gives the same line
        pending.remove(script)
        seen.add(script)
        if not script.is_relative_to(root):
            raise ValueError(f"{script.name} is loaded from outside the compared checkout")
        _refuse_links(root, script.relative_to(root))
        try:
            text = script.read_text()
        except (FileNotFoundError, NotADirectoryError):
            if script == scripts / "pr-risk.py":
                raise
            continue
        compare, follow = _loads(text, script, scripts)
        compared |= compare
        pending |= follow - seen
    paths = sorted(path.relative_to(root) for path in compared)
    for path in paths:
        _refuse_links(root, path)
    return [path.as_posix() for path in paths]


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
