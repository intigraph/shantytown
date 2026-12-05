#!/usr/bin/env python3
"""Scan tracked file paths and contents using deployment-supplied regular expressions."""
import argparse
import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys


def lines(text):
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--denylist', type=Path, help='UTF-8 file, one regex per line')
    parser.add_argument('--allowlist', type=Path, help='UTF-8 file, one fixture path glob per line')
    args = parser.parse_args(argv)
    try:
        configured_file = args.denylist or os.environ.get('ST_NAME_DENYLIST_FILE')
        source = (Path(configured_file).read_text(encoding='utf-8') if configured_file
                  else os.environ.get('ST_NAME_DENYLIST', ''))
        patterns = [re.compile(pattern, re.IGNORECASE) for pattern in lines(source)]
        allow_file = args.allowlist or os.environ.get('ST_NAME_ALLOWLIST_FILE')
        allowed = lines(Path(allow_file).read_text(encoding='utf-8')) if allow_file else []
        if not patterns:
            print('SKIP: name lint has no configured denylist')
            return 0
        root = Path(subprocess.check_output(
            ['git', 'rev-parse', '--show-toplevel'], text=True).strip())
        tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=root)
        failures = scanned = excluded = 0
        for raw in tracked.split(b'\0'):
            if not raw:
                continue
            name = os.fsdecode(raw)
            if any(fnmatch.fnmatchcase(name, glob) for glob in allowed):
                excluded += 1
                continue
            path = root / name
            # Never follow a tracked symlink into an untracked private file.
            content = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
            scanned += 1
            if any(pattern.search(name) for pattern in patterns):
                print(f'{name!r}: path matches denylist')
                failures += 1
            for number, line in enumerate(content.decode('utf-8', errors='replace').splitlines(), 1):
                if any(pattern.search(line) for pattern in patterns):
                    print(f'{name!r}:{number}: matches denylist')
                    failures += 1
        print(f'Name lint: {scanned} tracked files scanned, {excluded} allowlisted, {failures} matches')
        return 1 if failures else 0
    except (OSError, UnicodeError, re.error, subprocess.CalledProcessError):
        # Configuration can contain private names; do not echo it on failure.
        print('ERROR: name lint could not read tracked files or valid configuration', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
