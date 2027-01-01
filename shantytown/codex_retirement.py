"""Observe runtime pressure without moving or deleting Codex homes."""
import shutil

from .codex_daemon import runtime_home


def warning(percent):
    path = runtime_home("probe").parents[2]
    try:
        usage = shutil.disk_usage(path)
        if not 0 <= usage.used <= usage.total or usage.total <= 0:
            raise ValueError
    except (OSError, ValueError):
        return f"Codex runtime filesystem {path} usage UNKNOWN"
    if usage.used * 100 >= usage.total * percent:
        return (f"Codex runtime filesystem {path} {usage.used / usage.total:.1%} used "
                f"({usage.used}/{usage.total} bytes, threshold {percent}%)")
