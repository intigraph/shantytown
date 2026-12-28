"""Codex signed out on this host: name it at launch, hold Codex at admission.

MEASURED on a macOS host with codex-cli 0.163.0. Codex's saved ChatGPT login
had a revoked refresh token (its log: "refresh_token_invalidated ... Please log
out and sign in again"). Each new Codex pane first drew its composer. Two
seconds later the refresh failed and Codex replaced the composer with its
sign-in menu:

      Welcome to Codex, OpenAI's command-line coding agent
      Sign in with ChatGPT to use Codex as part of your paid plan
    > 1. Sign in with ChatGPT
      2. Sign in with Device Code
      3. Provide your own API key
      Press enter to continue

st typed the job into that menu and polled about 30 s for typed input that
could never appear. It recorded "typed Codex input not observed before initial
submission" and moved on to the next ticket, which failed the same way: 3 of 3
launches. `codex login status` still printed "Logged in using ChatGPT", because
it reads only the saved file. So the only evidence available is the screen.

Nothing here answers the menu. Every option starts a sign-in that needs a person
(a browser, a device code or a key), so st must never press Enter on it. A new
`codex login` rewrites auth.json, and that rewrite clears the hold by itself.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

MARKER_NAME = "codex-signed-out.json"
UNWATCHED_HOLD_S = 1800

# Numbered rows of the sign-in menu, anchored to a whole line. A pane that
# quotes them in passing (an agent reading this file, a grep of a saved pane)
# still has its composer, and signed_out() also requires that it is gone.
_MENU_ROW = re.compile(
    r"^\s*(?:>\s*)?\d+\.\s+(Sign in with ChatGPT|Sign in with Device Code"
    r"|Provide your own API key)\s*$")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def signed_out(screen: str) -> bool:
    """Is this Codex pane showing its sign-in menu instead of a composer?

    Two distinct menu rows are required, not one: one row alone is a line an
    agent can print, while a whole menu with no composer is what Codex draws.
    """
    from .triage import input_state, INPUT_ABSENT
    plain = _ANSI.sub("", screen or "")
    rows = {m.group(1) for ln in plain.splitlines() if (m := _MENU_ROW.match(ln))}
    return len(rows) >= 2 and input_state(screen) == INPUT_ABSENT


def _marker(root) -> Path:
    return Path(root) / "ephemeral" / MARKER_NAME


def _fingerprint(auth: Path) -> list | None:
    try:
        st = auth.resolve().stat()
    except OSError:
        return None
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def auth_file(codex_config) -> Path | None:
    """The auth.json beside a job's Codex config.toml, whatever it links to."""
    return Path(codex_config).parent / "auth.json" if codex_config else None


def provider_key(config: Path) -> str | None:
    """None selects normal login. An invalid provider must never inherit it."""
    import tomllib

    settings = tomllib.loads(config.read_text())
    providers = settings.get("model_providers", {})
    name = settings.get("model_provider", "openai")
    if not isinstance(providers, dict) or not isinstance(name, str):
        raise ValueError("invalid Codex provider settings")
    # Only built-ins may be selected without a model_providers table.
    if name not in providers and name not in {"openai", "ollama", "lmstudio"}:
        raise ValueError("undefined Codex model_provider")
    provider = providers.get(name, {})
    if not isinstance(provider, dict):
        raise ValueError("invalid Codex provider")
    key = provider.get("env_key")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise ValueError("invalid Codex provider env_key")
    return key


def login_available(config: Path, *, card, root, account=None) -> bool:
    """Check local evidence only. Revocation can still surface at launch."""
    if key := provider_key(config):
        from .account_auth import STRIPPED_ENV
        if account is not None and key in STRIPPED_ENV:
            return False
        from .credentials import provider_key_available
        return provider_key_available(card, root, key)
    login = auth_file(config)
    try:
        if not login.is_file():
            return False
        data = json.loads(login.read_bytes())
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False
    tokens = data.get("tokens")
    access = tokens.get("access_token") if isinstance(tokens, dict) else None
    return any(isinstance(value, str) and value.strip()
               for value in (data.get("OPENAI_API_KEY"), access))


def mark(root, pane: str, auth: Path | None) -> None:
    """Record that Codex on this host is signed out. Never raises: losing the
    hold costs one more failed launch, and the launch failure is named anyway."""
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "pane": pane,
              "auth": str(auth) if auth else None,
              "fingerprint": _fingerprint(auth) if auth else None}
    path = _marker(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record))
        os.replace(tmp, path)
    except OSError:
        pass


def refusal(root) -> str:
    """Why a Codex launch must wait here, or "" when it may go ahead.

    The hold lasts until the auth file it recorded changes. A file that cannot
    be read keeps the hold, because an unreadable login is not a new one.
    """
    path = _marker(root)
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        record = {}
    auth = record.get("auth")
    seen = record.get("fingerprint")
    if auth and seen is not None:
        now = _fingerprint(Path(auth))
        cleared = now is not None and now != seen
    else:
        # No auth file to watch: hold for a while, never forever. If Codex is
        # still signed out, the next launch sees the menu again and re-marks.
        try:
            cleared = time.time() - path.stat().st_mtime > UNWATCHED_HOLD_S
        except OSError:
            cleared = False
    if cleared:
        try:
            path.unlink()
        except OSError:
            pass
        return ""
    return (f"Codex is signed out on this host (its sign-in screen was seen at "
            f"{record.get('at', 'UNKNOWN')}): Codex jobs wait until someone runs "
            f"`codex login` here; this clears when auth.json changes")
