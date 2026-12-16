"""Narrow documentation review exemptions from exact-head forge evidence."""
import re


_EXCLUDED_PARTS = {
    '.github', '.forgejo', '.gitea', 'workflows', 'shapes', 'config', 'configuration',
    'codeowners', 'src', 'scripts', 'tests',
}
_DOC_SUFFIXES = {'md', 'rst', 'txt', 'adoc', 'pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp'}


def documentation_path(path):
    if not isinstance(path, str) or not path or '\\' in path:
        return False
    parts = path.casefold().split('/')
    if any(p in {'', '.', '..'} or p in _EXCLUDED_PARTS for p in parts):
        return False
    stem, _, suffix = parts[-1].rpartition('.')
    if stem in _EXCLUDED_PARTS or suffix not in _DOC_SUFFIXES:
        return False
    return parts[0] == 'docs' or suffix == 'md'


def exact_docs_count(repo, pr, head, gh):
    """Return the file count only for a complete, stable documentation change.

    A rename has two affected paths: looking only at its destination could
    waive review for a code deletion disguised as a new design document.
    """
    if type(pr) is not int or pr < 1 or not re.fullmatch('[0-9a-f]{40}', head or ''):
        return None
    try:
        endpoint = f'repos/{repo}/pulls/{pr}'
        info = gh(endpoint)
        count = info.get('changed_files')
        base = (info.get('base') or {}).get('sha')
        node = info.get('node_id')
        if (type(count) is not int or not 1 <= count <= 3000
                or info.get('number') != pr or not isinstance(node, str) or not node
                or (info.get('head') or {}).get('sha') != head
                or not isinstance(base, str) or not re.fullmatch('[0-9a-f]{40}', base)):
            return None
        names = set()
        for page in range(1, (count + 99) // 100 + 1):
            batch = gh(endpoint + f'/files?per_page=100&page={page}')
            if not isinstance(batch, list) or len(batch) != min(100, count - len(names)):
                return None
            for file in batch:
                if not isinstance(file, dict):
                    return None
                name, previous = file.get('filename'), file.get('previous_filename')
                status = file.get('status')
                if (not documentation_path(name) or name in names
                        or status not in {'added', 'modified', 'removed', 'renamed', 'copied', 'changed', 'unchanged'}
                        or status == 'renamed' and previous is None
                        or previous is not None and not documentation_path(previous)):
                    return None
                names.add(name)
        current = gh(endpoint)
        if (current.get('number') != pr or current.get('node_id') != node
                or current.get('changed_files') != count
                or (current.get('head') or {}).get('sha') != head
                or (current.get('base') or {}).get('sha') != base):
            return None
        return count
    except Exception:  # noqa: BLE001 - optional evidence cannot waive review on failure
        return None
