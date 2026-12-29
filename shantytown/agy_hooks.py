"""Translate native agy lifecycle payloads to the existing st hook contract."""
from __future__ import annotations

import argparse
from asyncio import CancelledError
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

from . import agy_stop
from .agy import canonical, private_write, projected_hooks, receipt_path, native_process, native_settings_path

# projected_hooks gives the whole adapter 60s. Reserve one group cleanup
# and five seconds for startup and delivery of the exit-zero decision.
_CLEANUP_SECONDS = 10
_PRE_TOOL_SECONDS = 60 - _CLEANUP_SECONDS - 5

TOOLS = {'run_command': 'Bash', 'write_file': 'Write', 'view_file': 'Read', 'read_file': 'Read', 'write_to_file': 'Write',
         'replace_file_content': 'Edit', 'multi_replace_file_content': 'MultiEdit'}


def translated(event, native):
    if not isinstance(native, dict):
        raise ValueError('invalid native event')
    paths = native.get('workspacePaths', [])
    if event != 'PreToolUse':
        paths = paths or []
    if not isinstance(paths, list) or any(not isinstance(p, str) or not p.strip() for p in paths):
        raise ValueError('invalid native workspace')
    tool = native.get('toolCall') if event == 'PreToolUse' else native.get('toolCall') or {}
    if not isinstance(tool, dict):
        raise ValueError('invalid native tool call')
    name = tool.get('name', '')
    args = tool.get('args') if event == 'PreToolUse' else tool.get('args') or {}
    if event == 'PreToolUse' and name not in TOOLS and name != 'call_mcp_tool':
        raise ValueError('agy tool vocabulary is unqualified')
    if not isinstance(args, dict):
        raise ValueError('invalid native tool arguments')
    value = dict(args)
    if name == 'run_command':
        value = {'command': args.get('CommandLine'), 'cwd': args.get('Cwd')}
    elif name == 'read_file':
        path = args.get('Path')
        if args.keys() != {'Path'}:
            raise ValueError('expected one native read path')
        value = {'file_path': path}
    elif name == 'write_file':
        value = {'file_path': args.get('Path'), 'content': args.get('Content')}
    elif name in ('write_to_file', 'replace_file_content', 'multi_replace_file_content'):
        value['file_path'] = args.get('TargetFile')
        value['content'] = args.get('CodeContent')
        value['old_string'] = args.get('TargetContent')
        value['new_string'] = args.get('ReplacementContent')
        if name == 'multi_replace_file_content':
            value['edits'] = [{'old_string': x.get('TargetContent'),
                               'new_string': x.get('ReplacementContent')}
                              for x in args.get('ReplacementChunks', [])]
    elif name == 'view_file' and event == 'PreToolUse':
        value['file_path'] = args.get('AbsolutePath', args.get('file_path'))
    elif name == 'call_mcp_tool':
        server, method = args.get('ServerName'), args.get('ToolName')
        if (not isinstance(server, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', server)
                or not isinstance(method, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', method)
                or not isinstance(args.get('Arguments'), dict) or not paths):
            raise ValueError('agy MCP tool identity mapping is unqualified')
        kit = json.loads((Path(paths[0]) / '.agents/mcp_config.json').read_text())
        if server not in kit.get('mcpServers', {}):
            raise ValueError('agy MCP server is absent from the workspace kit')
        name = 'mcp__' + server + '__' + method
        value = args['Arguments']
    if event == 'PreToolUse' and name in TOOLS:
        target = value.get('command' if name == 'run_command' else 'file_path')
        if not isinstance(target, str) or not target.strip() or '\x00' in target:
            raise ValueError('invalid native tool target')
    return {'hook_event_name': event, 'session_id': native.get('conversationId'),
            'transcript_path': native.get('transcriptPath'),
            'cwd': paths[0] if paths else None,
            'tool_name': TOOLS.get(name, name), 'tool_input': value,
            'tool_response': {'error': native.get('error', '')},
            'prompt': native.get('lastUserInput', ''), 'stop_hook_active': False}


def execute(command, payload, timeout, env):
    """Bound each native hook child and its descendants; never inherit a model ID."""
    import signal
    end = time.monotonic() + timeout
    raw = json.dumps(payload)
    child = subprocess.Popen(['/bin/sh', '-c', command], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, start_new_session=True, text=True)
    try:
        stdout, stderr = child.communicate(raw, timeout=end - time.monotonic())
    except BaseException as exc:
        # A descendant may still hold the pipes after the shell exits. Discard
        # partial output and wait only once, even on cancellation.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=_CLEANUP_SECONDS)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise ValueError('st agy hook timed out') from None
        raise
    finally:
        child.stdin.close()
        child.stdout.close()
        child.stderr.close()
    if len(stdout) > 1024 * 1024:
        raise ValueError('st agy hook output exceeds limit')
    return child.returncode, stdout, stderr[:65536]


def _invalid_constant(value):
    raise ValueError('invalid JSON number')


def _unique_object(pairs):
    # Last-key-wins parsing can hide a second path or a refusal.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate hook field')
    return result


def dispatch(event, native, settings_path, *, runner=execute, started=None):
    deadline = None
    if event == 'PreToolUse':
        deadline = (time.monotonic() if started is None else started) + _PRE_TOOL_SECONDS
    text = Path(settings_path).read_text()
    data = canonical(text)
    if data is None:
        raise ValueError('agy canonical hook settings are unreadable')
    equivalent = 'UserPromptSubmit' if event == 'PreInvocation' else event
    try:
        if event == 'PreInvocation' and not agy_stop.new_prompt(settings_path, native):
            return {}
        if event == 'Stop':
            stop_snapshot, continuing = agy_stop.state(settings_path, native)
    except (OSError, ValueError):
        return {}
    payload = translated(equivalent, native)
    if event == 'Stop':
        payload['stop_hook_active'] = continuing
    env = dict(os.environ)
    for key in ('QUIPU_AGENT', 'QUIPU_SESSION', 'QUIPU_MODEL', 'QUIPU_HARNESS',
                'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_HOME',
                'CODEX_THREAD_ID', 'CODEX_SESSION_ID'):
        env.pop(key, None)
    env.update(QUIPU_HARNESS='agy', QUIPU_HOST=socket.gethostname())
    for key, value in (('QUIPU_AGENT', env.get('SHANTY_AGENT')),
                       ('QUIPU_SESSION', native.get('conversationId')),
                       ('QUIPU_MODEL', native.get('modelName'))):
        if isinstance(value, str) and value:
            env[key] = value
    if event == 'SessionStart' and env.get('SHANTY_ROOT') and env.get('SHANTY_AGENT'):
        paths = native.get('workspacePaths') or []
        if not paths:
            raise ValueError('native agy workspace is absent')
        ws = Path(paths[0]).resolve()
        hooks = json.loads((ws / '.agents/hooks.json').read_text())
        if hooks.get('shantytown') != projected_hooks(settings_path):
            raise ValueError('native agy hooks do not match the launch projection')
        receipt = {k: native.get(k) for k in ('conversationId', 'workspacePaths', 'modelName', 'transcriptPath')}
        pid, identity = native_process()
        if type(pid) is not int or pid <= 0 or not isinstance(identity, str) or not identity:
            raise ValueError('native agy process identity is unproved')
        if not pid or not identity:
            raise ValueError('native agy process ancestry unproved')
        receipt.update(pid=pid, process_identity=identity, at=time.time(), settings=str(Path(settings_path).resolve()),
                       settings_sha256=hashlib.sha256(text.encode()).hexdigest(),
                       hooks_sha256=hashlib.sha256((ws / '.agents/hooks.json').read_bytes()).hexdigest(),
                       native_settings_sha256=hashlib.sha256(native_settings_path(settings_path).read_bytes()).hexdigest())
        path = receipt_path(env['SHANTY_ROOT'], env['SHANTY_AGENT'])
        path.parent.mkdir(parents=True, exist_ok=True)
        private_write(path, json.dumps(receipt) + '\n')
    notes, reasons = [], []
    for group in data['hooks'].get(equivalent, []):
        matcher = group.get('matcher')
        if matcher and not re.search(matcher, payload['tool_name']):
            continue
        for hook in group.get('hooks', []):
            timeout = min(float(hook.get('timeout', 30)), 45)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('st agy hook deadline exhausted')
                timeout = min(remaining, timeout)
            code, stdout, stderr = runner(hook['command'], payload, timeout, env)
            try:
                answer = json.loads(stdout, object_pairs_hook=_unique_object, parse_constant=_invalid_constant) if stdout.strip() else {}
            except ValueError:
                if event == 'PreToolUse':
                    raise ValueError('st tool hook returned malformed JSON') from None
                answer = {}
                if event == 'SessionStart' and stdout.strip():
                    notes.append(stdout.strip())
            if not isinstance(answer, dict):
                raise ValueError('st hook response must be an object')
            specific = answer.get('hookSpecificOutput', {})
            if not isinstance(specific, dict):
                raise ValueError('st hook-specific response must be an object')
            denied = code == 2 or answer.get('decision') == 'block' or specific.get('permissionDecision') == 'deny'
            if event == 'PreToolUse':
                if (code != 0 or answer.get('decision', 'allow') not in ('allow', 'approve')
                        or specific.get('permissionDecision', 'allow') != 'allow'
                        or answer.get('continue', True) is not True):
                    reason = (answer.get('reason') or specific.get('permissionDecisionReason')
                              or stderr or 'st hook refused')
                    return {'decision': 'deny', 'reason': reason if isinstance(reason, str) else 'st hook refused'}
            if denied:
                reasons.append(answer.get('reason') or stderr or 'st hook requests continuation')
            note = specific.get('additionalContext') or answer.get('systemMessage')
            if isinstance(note, str) and note:
                notes.append(note)
    if event == 'PreToolUse':
        if time.monotonic() >= deadline:
            raise ValueError('st agy hook deadline exhausted')
        return {'decision': 'allow'}
    if event == 'Stop':
        return agy_stop.response(stop_snapshot, continuing, native, reasons, notes)
    if event in ('SessionStart', 'PreInvocation'):
        return {'injectSteps': [{'systemMessage': {'systemMessage': x}} for x in notes + reasons]}
    return {}


def _cancel(signum, frame):
    raise InterruptedError('st agy hook cancelled')


class _HookParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    import signal
    # AGY ignores even an explicit denial on nonzero exit. Until parsing
    # proves a different lifecycle event, assume this could authorize a tool.
    event = 'PreToolUse'
    try:
        started = time.monotonic()
        signal.signal(signal.SIGTERM, _cancel)
        parser = _HookParser(add_help=False, allow_abbrev=False)
        parser.add_argument('--settings', required=True, action='append')
        parser.add_argument('--event', required=True, action='append',
                            choices=['SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'Stop'])
        args = parser.parse_args(argv)
        event, = args.event
        settings, = args.settings
        limit = 1024 * 1024
        raw = sys.stdin.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('oversized hook event')
        native = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        answer = dispatch(event, native, settings, started=started)
        if event == 'PreToolUse' and (
                not isinstance(answer, dict) or answer.get('decision') not in ('allow', 'deny')):
            raise ValueError('invalid adapter decision')
        output = json.dumps(answer, allow_nan=False)
    except (Exception, CancelledError, KeyboardInterrupt, SystemExit) as exc:
        print(f'st agy hook: {type(exc).__name__}', file=sys.stderr)
        if event != 'PreToolUse':
            print('{}')
            return 1
        output = '{"decision":"deny","reason":"st agy hook could not verify tool"}'
    print(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
