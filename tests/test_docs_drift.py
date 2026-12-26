"""The DOCS are pinned to the code, not just cli.py's docstring (GitHub #8).

test_command_count.py already makes the cli.py docstring and the parser prove each
other. That left the actual reader-facing surface — README.md and docs/cli.md —
unenforced, and they drifted exactly as far as you would predict:

  * README advertised `st triage`, which has never been a subcommand.
  * README's badges said 10 commands / 57 tests at 13 commands / 292 tests.
  * docs/cli.md said "Twelve" with thirteen wired, and — the worst one — spelled
    every single one of its 29 examples `shanty <cmd>` when the installed entry
    point is `st`. Every command a reader copied out of the CLI reference was
    uninvokable.

"A count nobody enforces is a comment" was already this repo's line. These tests
extend it from the docstring to the documents, because that is where the reader
actually looks.
"""
from __future__ import annotations
import argparse
import os
import shlex
import re
import subprocess
import sys
from pathlib import Path

import pytest

import shantytown.cli as cli

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CLI_MD = ROOT / "docs" / "cli.md"
DOCS = sorted((ROOT / "docs").glob("*.md"))


def _surface() -> dict[str, frozenset[str] | None]:
    """{verb: None, group: frozenset(leaves)}, read off the wired parser. Six
    verbs and five groups since the regrouping (2026-09-17); the hidden aliases
    for the old spellings are not part of the surface and do not iterate."""
    parser = cli.build_parser()
    top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    out: dict[str, frozenset[str] | None] = {}
    for name in top.choices:
        sub = next((a for a in top.choices[name]._actions
                    if isinstance(a, argparse._SubParsersAction)), None)
        is_group = cli.SURFACE.get(name) is not None
        out[name] = frozenset(sub.choices) if (sub is not None and is_group) else None
    return out


def _subcommands() -> set[str]:
    """Every name that may follow `st` directly: the verbs and the groups."""
    return set(_surface())


def _leaf_count() -> int:
    """THE COUNT: thirty-three LEAVES — the six verbs plus the twenty-seven
    grouped commands, i.e. everything that runs a handler. A group is a
    namespace, runs nothing, and earns no slot. README's badge, its versus-table
    row, its prose sentence and docs/cli.md's count paragraph all state this
    number, and each is checked against the parser below."""
    return sum(1 if leaves is None else len(leaves) for leaves in _surface().values())


def _surface_in_block(text: str, fence_contains: str) -> dict[str, frozenset[str] | None]:
    """Pull the surface out of the fenced block that contains a marker.

    `st <name>` at the start of a line is a verb or a group; a line indented by
    EXACTLY two spaces and then a word is a leaf of the most recent group.
    Continuation lines of a description are indented far deeper, so they never
    read as a leaf. A leaf under a verb is a drift and fails here."""
    for block in re.findall(r"```[a-z]*\n(.*?)```", text, re.S):
        if fence_contains not in block:
            continue
        out: dict[str, set[str] | None] = {}
        current: str | None = None
        for line in block.splitlines():
            if m := re.match(r"^st ([a-z]+)", line):
                current = m.group(1)
                out.setdefault(current, set() if cli.SURFACE.get(current) else None)
            elif m := re.match(r"^  ([a-z]+(?:-[a-z]+)*)", line):
                assert current is not None and out[current] is not None, (
                    f"leaf line {line!r} under a verb (or no group) in the surface block")
                out[current].add(m.group(1))       # type: ignore[union-attr]
        return {k: (frozenset(v) if v is not None else None) for k, v in out.items()}
    raise AssertionError(f"no fenced block containing {fence_contains!r}")


# --- the surface listing in each document must BE the surface ----------------

def test_readme_whole_surface_block_lists_exactly_the_wired_commands():
    if "← the anchor" not in README.read_text():
        # The short stack README routes the complete reference to the book.
        # Its surface is still checked in the next test, against the same parser.
        # The book is served from the organization the repository moved to; an
        # earlier Pages address returns 404, so every github.io link must use it.
        text = README.read_text()
        assert "[full CLI reference](https://intigraph.github.io/shantytown/cli.html)" in text
        assert set(re.findall(r"https://([a-z0-9-]+)\.github\.io/", text)) == {"intigraph"}
        return
    listed = _surface_in_block(README.read_text(), "← the anchor")
    assert listed == _surface(), (
        f"README's 'whole surface' block drifted: it lists {listed}, the "
        f"parser wires {_surface()}."
    )


def test_cli_md_whole_surface_block_lists_exactly_the_wired_commands():
    listed = _surface_in_block(CLI_MD.read_text(), "st anchor")
    assert listed == _surface(), (
        f"docs/cli.md's surface block drifted: it lists {listed}, the "
        f"parser wires {_surface()}."
    )


# --- no document may advertise a command that does not exist -----------------

# A doc may NAME a command we refuse to have — "No `st handoff`", "if it grows a
# `st convoy`, we've rebuilt the thing we left". Those sentences are the opposite
# of advertising and are load-bearing prose; the test must tell them apart from a
# promise. Disavowal is recognised from the line, not from a hardcoded allowlist,
# so a NEW refusal needs no test edit but a new PROMISE still fails.
_DISAVOWS = re.compile(r"\bNo `st|if it grows|we've rebuilt|never a subcommand", re.I)


def test_no_doc_advertises_a_command_the_cli_does_not_have():
    """THE `st triage` TEST. triage is a library module, never a subcommand, and
    the README sold it as one from the first commit."""
    wired = _subcommands() | {"hygiene"}  # documented short spelling of ops hygiene
    offenders: list[str] = []
    for doc in [README, *DOCS]:
        for line in doc.read_text().splitlines():
            if _DISAVOWS.search(line):
                continue
            for m in re.finditer(r"`st ([a-z]+)(?: ([a-z]+(?:-[a-z]+)*))?", line):
                first, second = m.group(1), m.group(2)
                if first not in wired:
                    # Since the regrouping this is also where `st agent cycle` (now
                    # `st agent cycle`) fails: the old spelling is an alias
                    # the CLI accepts for two releases, not a command it has.
                    offenders.append(f"{doc.relative_to(ROOT)}: `st {first}`")
                elif cli.SURFACE.get(first) and second and second not in cli.SURFACE[first]:
                    offenders.append(f"{doc.relative_to(ROOT)}: `st {first} {second}`")
    assert not offenders, (
        "docs advertise commands the CLI does not wire: " + ", ".join(sorted(set(offenders)))
        + ". Either build it or stop promising it."
    )


# --- the binary is `st`; `shanty` is somebody else's command -----------------

def test_no_doc_tells_the_reader_to_run_shanty():
    """`shanty` is the operator's tmux wrapper — a DIFFERENT program that is not us and
    is not on PATH here. Naming a command `shanty <cmd>` is not a typo; it sends
    the reader to another tool. vision.md may still MENTION shanty as a peer
    project; what it may not do is present it as our invocation.
    """
    entry = (ROOT / "pyproject.toml").read_text()
    assert re.search(r"^st = ", entry, re.M), "the entry point is no longer `st`; fix these tests"

    offenders = []
    for doc in [README, *DOCS]:
        for m in re.finditer(r"shanty ([a-z]+)", doc.read_text()):
            if m.group(1) in _subcommands() | set(cli.GROUP_OF):
                offenders.append(f"{doc.relative_to(ROOT)}: shanty {m.group(1)}")
    assert not offenders, (
        "docs invoke `shanty <cmd>`; the installed binary is `st`: " + ", ".join(offenders)
    )


# --- the badges are claims, so they get checked too --------------------------

def test_readme_command_badge_matches_the_wired_count():
    m = re.search(r"badge/commands-(\d+)-", README.read_text())
    if m is None:  # No numeric claim to drift; the book's count remains checked.
        return
    assert int(m.group(1)) == _leaf_count(), (
        f"README badge claims {m.group(1)} commands; the parser wires {_leaf_count()}."
    )


WHY = ROOT / "docs" / "why.md"     # the comparison and the measured table live in the book now


def test_readme_versus_table_matches_the_wired_count():
    m = re.search(r"\| Commands \| ~110 \| \*\*(\d+)\*\* \|", WHY.read_text())
    assert m, "the Versus Gas Town command row is gone"
    assert int(m.group(1)) == _leaf_count()


def test_readme_test_badge_matches_the_real_collected_count():
    """The badge said 57 while the suite was 292 — a 5x-stale number on the repo
    whose pitch is 'a check that cannot fail is not a check'.

    Collected, not run: --collect-only does not execute tests, so this cannot
    recurse. If pytest can't be re-invoked we SKIP rather than pass — an unrun
    check must not report green (this repo's own rule, applied to its own test).
    """
    m = re.search(r"badge/tests-(\d+)%20passing", README.read_text())
    if m is None:
        # A live CI result replaces the old hand-maintained passing-test count.
        assert "actions/workflows/ci.yml/badge.svg" in README.read_text()
        return
    claimed = int(m.group(1))

    try:
        out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q"],
                             cwd=ROOT, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:      # pragma: no cover
        pytest.skip(f"could not re-invoke pytest to count tests: {e}")
    got = re.search(r"^(\d+) tests? collected", out.stdout, re.M)
    if not got:                                            # pragma: no cover
        pytest.skip(f"could not parse a collection count from pytest: {out.stdout[-300:]!r}")

    actual = int(got.group(1))

    # Two different faults, and only one of them is a lie.
    #
    # OVERSTATING is a lie and is never tolerated: a badge claiming more passing
    # tests than exist is the same species as `hooks: ok` with no hook file.
    assert claimed <= actual, (
        f"README badge claims {claimed} tests; the suite only collects {actual}. "
        f"A badge may lag the suite. It may not exceed it."
    )
    # UNDERSTATING is staleness, and demanding exact equality would mean every
    # commit that adds a test must also edit README — friction that buys nothing
    # and gets routed around. The bound is not a guess at "close enough": it is
    # the point where the number stops informing the reader at all. The drift
    # this test was written for was 57-vs-292 (80% stale); a sibling landing a
    # dozen tests is not that, and should not break the build.
    assert actual - claimed <= actual * 0.20, (
        f"README badge claims {claimed} tests; the suite collects {actual} — "
        f"{100 * (actual - claimed) / actual:.0f}% stale, past the point where the "
        f"number means anything. Update it."
    )


def test_cli_md_stated_count_matches_the_wired_count():
    words = {8: "Eight", 9: "Nine", 10: "Ten", 11: "Eleven", 12: "Twelve",
             13: "Thirteen", 14: "Fourteen", 15: "Fifteen", 16: "Sixteen",
             17: "Seventeen", 18: "Eighteen", 19: "Nineteen", 20: "Twenty",
             21: "Twenty-one", 22: "Twenty-two",
             23: "Twenty-three", 24: "Twenty-four", 25: "Twenty-five",
             26: "Twenty-six", 27: "Twenty-seven", 28: "Twenty-eight",
             29: "Twenty-nine", 30: "Thirty", 31: "Thirty-one", 32: "Thirty-two", 33: "Thirty-three", 34: "Thirty-four", 35: "Thirty-five", 36: "Thirty-six", 37: "Thirty-seven", 38: "Thirty-eight", 39: "Thirty-nine", 40: "Forty", 41: "Forty-one", 42: "Forty-two", 43: "Forty-three", 44: "Forty-four", 45: "Forty-five", 46: "Forty-six", 47: "Forty-seven", 48: "Forty-eight", 49: "Forty-nine", 50: "Fifty", 51: "Fifty-one", 52: "Fifty-two", 53: "Fifty-three", 54: "Fifty-four", 55: "Fifty-five", 56: "Fifty-six"}
    n = _leaf_count()
    assert n in words, "add the number word and update docs/cli.md"
    text = CLI_MD.read_text()
    assert re.search(rf"^{words[n]}\.", text, re.M), (
        f"docs/cli.md does not open its count paragraph with {words[n]!r} for "
        f"{n} wired commands."
    )


# --- the Configuration table must list every env var st actually reads --------
#
# README:296's Configuration section opens "Everything optional is an environment
# variable" — a completeness claim. It was false: SHANTY_ROOT, the variable that
# decides WHICH STORE st reads, was in no doc, and so was SHANTY_CANONICAL_SOURCE
# (aegis-sob1). The table's own rule — "a count nobody enforces is a comment" —
# applies here: pin the table to the code so an operator-facing env var can never
# again be settable-but-undocumented.

SRC = ROOT / "shantytown"

# SHANTY_* names that are NOT operator-facing configuration and so do NOT belong
# in the README table. Each needs a reason; the test refuses a bare skip.
_ENV_ALLOWLIST = {
    # A tmux SESSION variable st sets on the panes it launches and reads back via
    # `tmux showenv` (not os.environ) to prove it owns a session before reaping
    # it. Internal provenance marker, never set by an operator.
    "SHANTY_OWNED": "tmux session ownership marker, set by st, not operator config",
    "SHANTY_AGY_RECEIPT": "native process receipt pointer set by the agy launcher, not operator config",
    # Operator-facing, but configuration.md is being edited by open PRs right now.
    # Move this to the table once they land; the rot test below fails if both list it.
    "SHANTY_MAIN_RED_PARENT": "main-red mint parent item; unset creates no parent (table row pending)",
}


def _shanty_env_names_in_code() -> set[str]:
    """Every `SHANTY_*` string literal that appears in the package source.

    Literal-based, not call-site-based, on purpose: SHANTY_CANONICAL_SOURCE is
    read via a module constant (`os.environ.get(_CANONICAL_ENV)`), so scanning
    only `os.environ.get("SHANTY_...")` call sites would miss exactly the kind of
    indirection that hides a variable. If the name is spelled anywhere in the
    code, an operator can set it, so it must be documented or allowlisted.
    """
    names: set[str] = set()
    for py in SRC.glob("*.py"):
        for m in re.finditer(r"""['"](SHANTY_[A-Z_]+)['"]""", py.read_text()):
            names.add(m.group(1))
    return names


CONFIG = ROOT / "docs" / "configuration.md"   # the Configuration chapter of the book


def _config_table_names() -> set[str]:
    """The env-var names in backticks inside the book's Configuration chapter
    (docs/configuration.md — it moved out of the README when the README was cut
    to a pitch; the completeness claim moved with it)."""
    text = CONFIG.read_text()
    # Deprecated aliases live in the linked migration note so the reference
    # table teaches the supported names without losing completeness coverage.
    migration = "migration/provider-neutral-config.md"
    assert migration in text
    text += (CONFIG.parent / migration).read_text()
    return set(re.findall(r"`([A-Z][A-Z0-9_]+)`", text))


def test_config_table_lists_every_shanty_env_var_the_code_reads():
    documented = _config_table_names()
    undocumented = {
        n for n in _shanty_env_names_in_code()
        if n not in documented and n not in _ENV_ALLOWLIST
    }
    assert not undocumented, (
        f"these SHANTY_* env vars are read by the code but absent from "
        f"docs/configuration.md: {sorted(undocumented)}. "
        f"Add each to the table, or to _ENV_ALLOWLIST with a reason if it is not "
        f"operator-facing. SHANTY_ROOT is the one that already bit us."
    )


def test_env_allowlist_has_not_rotted():
    """An allowlisted name must still exist in the code (else drop it) and must
    NOT have quietly become documented (else it belongs in neither list)."""
    in_code = _shanty_env_names_in_code()
    documented = _config_table_names()
    for name in _ENV_ALLOWLIST:
        assert name in in_code, (
            f"{name} is allowlisted but no longer appears in the code — remove it "
            f"from _ENV_ALLOWLIST."
        )
        assert name not in documented, (
            f"{name} is on the internal allowlist but is now in the Configuration chapter — "
            f"pick one."
        )


# --- adapter protocols in the docs are pinned to the code (aegis-ks9b) --------
#
# The knowledge adapter layer was described as shipped — a `Knowledge(Protocol)`
# with two implementations, in three docs and this suite's own leak-test
# docstring — while no Knowledge/Fact/Episode/TxId existed anywhere in
# shantytown/. test_command_count pins command NAMES; nothing pinned the adapter
# rows, so that drifted freely for weeks. This pins every Protocol the docs write
# in a ```python block to the code: a documented protocol must either EXIST in
# shantytown.protocols, or be marked PLANNED right above its class line. You
# cannot have it both ways — a PLANNED protocol that actually exists fails too,
# so building one forces un-marking the doc (and the leak-test docstring with it).

ADAPTERS_MD = ROOT / "docs" / "adapters.md"


def _documented_protocols(md_text: str) -> dict[str, bool]:
    """{ProtocolName: is_marked_planned} for every `class X(Protocol):` written
    in a fenced ```python block. `planned` is true when the contiguous COMMENT
    block immediately above the class (its doc-comment) contains PLANNED
    (case-insensitive)."""
    out: dict[str, bool] = {}
    for block in re.findall(r"```python\n(.*?)```", md_text, re.S):
        lines = block.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"\s*class\s+([A-Z]\w+)\s*\(\s*Protocol\s*\)", line)
            if not m:
                continue
            # walk up through the contiguous comment lines directly above.
            planned = False
            j = i - 1
            while j >= 0 and lines[j].lstrip().startswith("#"):
                if "planned" in lines[j].lower():
                    planned = True
                    break
                j -= 1
            out[m.group(1)] = planned
    return out


def _protocols_defined_in_code() -> set[str]:
    """Every `class X(Protocol)` DEFINED anywhere in the shantytown package.
    Protocols live across modules (protocols.py, runtime.py, …), so this scans
    source rather than one module — a doc'd protocol must be defined somewhere,
    not in a particular file."""
    defined: set[str] = set()
    for py in (ROOT / "shantytown").glob("*.py"):
        for m in re.finditer(
            r"^class\s+([A-Z]\w+)\s*\([^)]*\bProtocol\b[^)]*\)", py.read_text(), re.M
        ):
            defined.add(m.group(1))
    return defined


def test_documented_adapter_protocols_match_the_code():
    documented = _documented_protocols(ADAPTERS_MD.read_text())
    assert documented, "no `class X(Protocol)` blocks found in adapters.md — parser broke?"
    defined = _protocols_defined_in_code()

    for name, planned in sorted(documented.items()):
        exists = name in defined
        if planned:
            assert not exists, (
                f"adapters.md marks `{name}` PLANNED, but a `class {name}(Protocol)` "
                f"EXISTS in shantytown/. It was built — remove the PLANNED marker "
                f"(and update tests/test_leak.py's docstring + the leak run)."
            )
        else:
            assert exists, (
                f"adapters.md documents `class {name}(Protocol)` as shipped, but no "
                f"`class {name}(Protocol)` is defined anywhere in shantytown/. Either "
                f"build it (with its second implementation + the leak-test wiring) or "
                f"mark the block PLANNED. This is exactly the aegis-ks9b drift: a row "
                f"written before the code."
            )


def test_knowledge_layer_is_absent_until_built():
    """The specific aegis-ks9b invariant, pinned directly: if any of the
    knowledge-layer symbols appear in the code, the docs must stop calling the
    layer PLANNED (this test then flips to requiring the full set). Guards against
    a half-build that adds Knowledge but leaves the docs/leak-test lying either
    way."""
    import shantytown.protocols as protocols

    knowledge_symbols = [hasattr(protocols, n) for n in ("Knowledge", "Fact", "Episode", "TxId")]
    if any(knowledge_symbols):
        assert all(knowledge_symbols), (
            "a PARTIAL knowledge layer exists in shantytown.protocols "
            f"(present: {[n for n in ('Knowledge','Fact','Episode','TxId') if hasattr(protocols,n)]}). "
            "Build the whole protocol (Knowledge/Fact/Episode/TxId) or none of it, "
            "and update the docs off PLANNED — aegis-ks9b."
        )


# --- the harness doc is pinned to the harnesses that exist --------------------
#
# docs/harnesses.md is the OPERATOR's doc: it is where somebody setting up a host
# looks to find out what they may put on a card. A harness this build implements
# and that doc does not name is one nobody can discover — which is the same
# failure as an adapter row written before the code, in the other direction.
# Cheap to assert, and it makes adding a third harness update its own docs.

HARNESSES_MD = ROOT / "docs" / "harnesses.md"


def test_the_harness_doc_names_every_harness_this_build_implements():
    from shantytown import harness as harness_mod
    text = HARNESSES_MD.read_text()
    for program in harness_mod.all_harnesses():
        assert f"`{program.name}`" in text, (
            f"harness {program.name!r} is implemented and docs/harnesses.md never "
            f"names it. An operator cannot put on a card what no doc mentions.")


def test_the_config_example_shows_the_harness_table():
    """[harness] is the fleet-wide switch, and shantytown.toml.example is the one
    file an operator copies. A table that exists only in the parser is a feature
    nobody finds."""
    example = (ROOT / "docs" / "shantytown.toml.example").read_text()
    assert "[harness]" in example and "[harness.by_role]" in example, \
        "shantytown.toml.example does not document the [harness] table"


def test_readme_prose_count_matches_the_parser():
    """The sentence under the whole-surface block said "Twenty, and the count is
    load-bearing" while the parser wired thirty-three. The block was pinned; the
    sentence a reader quotes was not — the same drift test_command_count.py found
    in cli.py's docstring, one file over. Now the README word moves with the parser."""
    words = {20: "twenty", 21: "twenty-one", 22: "twenty-two", 23: "twenty-three",
             24: "twenty-four", 25: "twenty-five", 26: "twenty-six",
             27: "twenty-seven", 28: "twenty-eight", 29: "twenty-nine",
             30: "thirty", 31: "thirty-one", 32: "thirty-two", 33: "thirty-three",
             34: "thirty-four", 35: "thirty-five", 36: "thirty-six", 37: "thirty-seven", 38: "thirty-eight", 39: "thirty-nine", 40: "forty", 41: "forty-one", 42: "forty-two", 43: "forty-three", 44: "forty-four", 45: "forty-five", 46: "forty-six", 47: "forty-seven", 48: "forty-eight", 49: "forty-nine"}
    m = re.search(r"^([A-Z][a-z-]+), and the count is load-bearing", README.read_text(), re.M)
    if m is None:  # Counts are optional claims, not required marketing copy.
        return
    n = _leaf_count()
    assert m.group(1).lower() == words[n], (
        f"README prose says {m.group(1)!r} commands; the parser wires {n}.")


def test_readme_first_success_preview_matches_real_dry_run(tmp_path):
    """Run the documented preview with no inherited project configuration."""
    text = README.read_text()
    section = text.split("## First success in three commands\n", 1)[1].split("\n## ", 1)[0]
    command = next(line for line in section.splitlines() if line.startswith("st --root "))
    expected = re.search(r"```text\n(.*?)```", section, re.S)
    assert expected is not None
    argv = shlex.split(command)
    assert argv[-1] == "--dry-run"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "LANG": "C.UTF-8", "PYTHONPATH": str(ROOT)}
    result = subprocess.run(
        [sys.executable, "-c", "from shantytown.cli import main; raise SystemExit(main())", *argv[1:]],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected.group(1).strip()
    assert list(tmp_path.iterdir()) == [], "the README dry run wrote project files"


def test_readme_preview_guard_rejects_a_stale_agent_count(tmp_path, monkeypatch):
    """A plausible but stale preview must fail the same executable check."""
    fake_readme = tmp_path / "README.md"
    text = README.read_text()
    assert "2 agent(s)" in text
    fake_readme.write_text(text.replace("2 agent(s)", "3 agent(s)"))
    monkeypatch.setitem(globals(), "README", fake_readme)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(AssertionError):
        test_readme_first_success_preview_matches_real_dry_run(run_dir)
