#!/usr/bin/env python3
"""Install the checkout into an empty folder and search what a stranger gets.

lint-names.py reads the repository. This check reads the result of a fresh
install instead: the installed package and its metadata, the console scripts,
the shipped skills, examples, queries and installer, the files `st fleet init`
writes, and the text `st --help` and `st fleet init` print. A name of one
deployment in any of them reaches every stranger who installs shantytown.

The denylist comes from deployment configuration, never from this file:
`--denylist FILE`, then ST_NAME_DENYLIST_FILE, then the multiline
ST_NAME_DENYLIST (the convention lint-names.py uses). One case-insensitive
regular expression per line; blank lines and lines starting with `#` are
ignored. A line may start with a class, `host:`, `domain:`, `org:`, `crew:` or
`item:`, and the match is reported under it; other lines report as `name`.
`item` matches inside comments of shipped source are not counted, because
only an item id a stranger sees in help, messages or generated files matters.

Each match prints as `area<TAB>path:line<TAB>class`; the matched text is never
printed, so a public log cannot leak the list. The exit is 1 when the count
exceeds the baseline (`--baseline`, else ST_FRESH_INSTALL_BASELINE, default
0), so the check can land before the sweep and be lowered as areas are fixed.
"""
import argparse
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize

CLASSES = ('host', 'domain', 'org', 'crew', 'item')
CLASS_PREFIX = re.compile(r'(' + '|'.join(CLASSES) + r'):\s*(.+)$')
SHIPPED = ('skills', 'examples', 'queries', 'install.sh')
# Only what pip needs to reach an index passes through. Inherited operator
# settings would make the "fresh" install read the deployment running the
# check and report its names as if the package shipped them.
KEPT_ENV = ('LANG', 'LC_ALL', 'LC_CTYPE', 'TMPDIR', 'TEMP', 'TMP', 'SYSTEMROOT',
            'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'PIP_INDEX_URL',
            'PIP_EXTRA_INDEX_URL', 'PIP_CERT', 'PIP_FIND_LINKS', 'PIP_NO_INDEX',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy')


def parse_denylist(text):
    entries = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        matched = CLASS_PREFIX.match(line)
        kind, pattern = (matched.group(1), matched.group(2)) if matched else ('name', line)
        entries.append((kind, re.compile(pattern, re.IGNORECASE)))
    return entries


def python_comment_free(text):
    """The text with every comment blanked, keeping line numbers."""
    lines = text.splitlines(keepends=True)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return text
    for token in reversed(tokens):
        if token.type == tokenize.COMMENT:
            row, col = token.start
            line = lines[row - 1]
            lines[row - 1] = line[:col] + ' ' * (token.end[1] - col) + line[token.end[1]:]
    return ''.join(lines)


def visible_lines(path, text):
    """Lines an `item` match counts on: comments of shipped source are left out."""
    if path.suffix == '.py':
        return python_comment_free(text).splitlines()
    if path.suffix in ('.md', '.json', '.rq', '.ttl', '.txt', ''):
        return text.splitlines()
    return ['' if line.lstrip().startswith('#') else line for line in text.splitlines()]


def area_of(relative):
    parts = Path(relative).parts
    if parts[0] == 'package' and len(parts) > 2 and parts[1] == 'shantytown':
        return 'package/' + (parts[2] if len(parts) > 3 else 'shantytown')
    return '/'.join(parts[:2])


def scan(root, entries):
    """Every (area, path, line, class) match under root; line 0 is the path itself."""
    found = []
    for path in sorted(p for p in Path(root).rglob('*') if p.is_file() or p.is_symlink()):
        relative = path.relative_to(root).as_posix()
        if '__pycache__' in path.parts or path.name == 'RECORD':
            continue
        area = area_of(relative)
        for kind, pattern in entries:
            if pattern.search(relative):
                found.append((area, relative, 0, kind))
        data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        if b'\0' in data[:8192]:
            continue
        text = data.decode('utf-8', errors='replace')
        plain = text.splitlines()
        visible = None
        for kind, pattern in entries:
            if kind == 'item':
                visible = visible if visible is not None else visible_lines(path, text)
                lines = visible
            else:
                lines = plain
            for number, line in enumerate(lines, 1):
                if pattern.search(line):
                    found.append((area, relative, number, kind))
    return sorted(found, key=lambda row: (row[1], row[2], row[3]))


def clean_env(home, venv_bin):
    env = {key: value for key, value in os.environ.items() if key in KEPT_ENV}
    env.update(HOME=str(home), PATH=os.pathsep.join([str(venv_bin), '/usr/bin', '/bin']),
               XDG_CONFIG_HOME=str(home / '.config'), PIP_DISABLE_PIP_VERSION_CHECK='1')
    return env


def fresh_install(source, work):
    """Install source into a new venv under work; return the tree to scan."""
    venv, home, project, tree = (work / 'venv', work / 'home', work / 'project', work / 'scan')
    for folder in (home, project, tree / 'output'):
        folder.mkdir(parents=True)
    subprocess.run([sys.executable, '-m', 'venv', str(venv)], check=True)
    venv_bin = venv / ('Scripts' if os.name == 'nt' else 'bin')
    env = clean_env(home, venv_bin)
    subprocess.run([str(venv_bin / 'python'), '-m', 'pip', 'install', '-q', '--no-compile', str(source)],
                   check=True, env=env, cwd=work)
    site = Path(subprocess.check_output(
        [str(venv_bin / 'python'), '-c', 'import shantytown, pathlib; print(pathlib.Path(shantytown.__file__).parent.parent)'],
        env=env, cwd=work, text=True).strip())
    shutil.copytree(site / 'shantytown', tree / 'package' / 'shantytown',
                    ignore=shutil.ignore_patterns('__pycache__'))
    for info in site.glob('shantytown-*.dist-info'):
        shutil.copytree(info, tree / 'package' / 'metadata')
    for script in ('st', 'st-context'):
        if (venv_bin / script).exists():
            (tree / 'package' / 'bin').mkdir(parents=True, exist_ok=True)
            shutil.copy2(venv_bin / script, tree / 'package' / 'bin' / script)
    for name in SHIPPED:
        origin = Path(source) / name
        if origin.is_dir():
            shutil.copytree(origin, tree / 'shipped' / name, symlinks=True)
        elif origin.is_file():
            (tree / 'shipped').mkdir(exist_ok=True)
            shutil.copy2(origin, tree / 'shipped' / name)
    commands = {'st-help.txt': ['st', '--help'],
                'st-context-help.txt': ['st-context', '--help'],
                'st-fleet-init.txt': ['st', 'fleet', 'init', '-y', '--admin', 'admin', '--crew', 'worker1']}
    for output, command in commands.items():
        if not (venv_bin / command[0]).exists():
            # A missing entry point is a packaging fault, not a clean result.
            raise FileNotFoundError(command[0])
        result = subprocess.run([str(venv_bin / command[0])] + command[1:], cwd=project, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        # Replace the throwaway folder so its random name never matches a pattern.
        text = (result.stdout + result.stderr).replace(str(work), '<fresh>')
        (tree / 'output' / output).write_text(f'exit {result.returncode}\n{text}', encoding='utf-8')
    if (project / '.shanty').exists():
        shutil.copytree(project / '.shanty', tree / 'generated' / '.shanty', symlinks=True)
        for path in (tree / 'generated').rglob('*'):
            if path.is_file():
                path.write_text(path.read_text(encoding='utf-8', errors='replace').replace(str(work), '<fresh>'),
                                encoding='utf-8')
    return tree


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--denylist', type=Path, help='UTF-8 file, one optionally classed regex per line')
    parser.add_argument('--baseline', help='maximum match count that still passes')
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parent.parent,
                        help='checkout to install (default: this repository)')
    parser.add_argument('--installed', type=Path, help='scan this tree instead of installing')
    parser.add_argument('--keep', type=Path, help='install into this new folder and keep it')
    parser.add_argument('--summary', action='store_true', help='also print counts per area and class')
    args = parser.parse_args(argv)
    try:
        baseline_text = args.baseline or os.environ.get('ST_FRESH_INSTALL_BASELINE', '') or '0'
        if not re.fullmatch(r'[0-9]+', baseline_text):
            raise ValueError('invalid baseline')
        configured = args.denylist or os.environ.get('ST_NAME_DENYLIST_FILE')
        source = (Path(configured).read_text(encoding='utf-8') if configured
                  else os.environ.get('ST_NAME_DENYLIST', ''))
        entries = parse_denylist(source)
    except (OSError, UnicodeError, ValueError, re.error):
        # Configuration can contain private names; do not echo it on failure.
        print('ERROR: fresh-install check could not read a valid configuration', file=sys.stderr)
        return 2
    if not entries:
        print('SKIP: fresh-install check has no configured denylist')
        return 0
    try:
        if args.installed:
            tree = args.installed
        elif args.keep:
            args.keep.mkdir(parents=True)
            tree = fresh_install(args.source.resolve(), args.keep.resolve())
        else:
            with tempfile.TemporaryDirectory(prefix='st-fresh-install-') as work:
                return report(scan(fresh_install(args.source.resolve(), Path(work)), entries),
                              int(baseline_text), args.summary)
        return report(scan(tree, entries), int(baseline_text), args.summary)
    except (OSError, subprocess.SubprocessError) as error:
        print(f'ERROR: fresh install failed: {type(error).__name__}', file=sys.stderr)
        return 2


def report(found, baseline, summary):
    for area, path, line, kind in found:
        print(f'{area}\t{path}:{line}\t{kind}')
    if summary:
        counts = {}
        for area, _, _, kind in found:
            counts[(area, kind)] = counts.get((area, kind), 0) + 1
        for (area, kind), count in sorted(counts.items()):
            print(f'summary\t{area}\t{kind}\t{count}')
    print(f'Fresh-install names: {len(found)} matches, baseline {baseline}'
          + (f'; lower the baseline to {len(found)}' if len(found) < baseline else ''))
    return 1 if len(found) > baseline else 0


if __name__ == '__main__':
    sys.exit(main())
