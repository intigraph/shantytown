#!/usr/bin/env python3
"""Keep squash subjects parseable by release-please."""
import json
import os
from pathlib import Path
import re
import sys

TYPES = ('feat', 'fix', 'perf', 'refactor', 'docs', 'test', 'chore', 'ci', 'build')
TITLE = re.compile(r'(' + '|'.join(TYPES) + r')(\([^()\s][^()\r\n]*\))?!?: [^\s].*')


# Tracker-ID prefixes are deployment detail: SHANTY_TRACKER_ID_PREFIXES names
# them (space or comma separated), and with none set only the shape is checked.
TRACKER_PREFIXES_ENV = 'SHANTY_TRACKER_ID_PREFIXES'
_PREFIX = re.compile(r'[a-z][a-z0-9]*')


def tracker_id(raw=None):
    """The configured tracker-ID pattern, None when unset; ValueError when malformed."""
    raw = os.environ.get(TRACKER_PREFIXES_ENV, '') if raw is None else raw
    prefixes = raw.replace(',', ' ').split()
    if not prefixes:
        return None
    if any(not _PREFIX.fullmatch(prefix) for prefix in prefixes):
        raise ValueError(TRACKER_PREFIXES_ENV + ' must list lowercase identifiers')
    return re.compile(r'(?<![\w-])(?:' + '|'.join(prefixes)
                      + r')-[a-z0-9]{3,}(?:\.[0-9]+)*(?![\w-]|\.[A-Za-z0-9])')


def _no_tracker_id(title):
    try:
        pattern = tracker_id()
    except ValueError:
        return False  # a malformed list must not silently admit every title
    return pattern is None or not pattern.search(title)


def valid(title):
    return (isinstance(title, str) and '\n' not in title and '\r' not in title
            and TITLE.fullmatch(title) is not None and _no_tracker_id(title))


def main():
    if os.environ.get('GITHUB_EVENT_NAME') != 'pull_request':
        print('PR title check: not a pull_request event')
        return 0
    try:
        title = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())['pull_request']['title']
    except (KeyError, OSError, ValueError, TypeError):
        print('PR title check: cannot read pull_request.title', file=sys.stderr)
        return 1
    try:
        tracker_id()
    except ValueError as error:
        print(f'PR title check: {error}', file=sys.stderr)
        return 1
    if not valid(title):
        print('PR title must use type(scope): summary or type: summary without tracker IDs; '
              'retitle visibly; types: ' + ', '.join(TYPES), file=sys.stderr)
        return 1
    print('PR title check: conventional subject accepted')
    return 0


if __name__ == '__main__':
    sys.exit(main())
