"""Translate native agy lifecycle payloads to the existing st hook contract."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time

from .agy import canonical, private_write, projected_hooks, receipt_path, native_process, native_settings_path

TOOLS = {'run_command': 'Bash', 'write_file': 'Write', 'view_file': 'Read', 'write_to_file': 'Write',
         'replace_file_content': 'Edit', 'multi_replace_file_content': 'MultiEdit'}


def translated(event, native):
    tool = native.get('toolCall') or {}
    name, args = tool.get('name', ''), tool.get('args') or {}
    if event == 'PreToolUse' and name not in TOOLS and name != 'call_mcp_tool':
        raise ValueError('agy tool vocabulary is unqualified')
    if not isinstance(args, dict):
        raise ValueError('invalid native tool arguments')
    value = dict(args)
    if name == 'run_command':
        value = {'command': args.get('CommandLine'), 'cwd': args.get('Cwd')}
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
    elif name == 'call_mcp_tool':
        server, method = args.get('ServerName'), args.get('ToolName')
        paths = native.get('workspacePaths') or []
        if (not isinstance(server, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', server)
                or not isinstance(method, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', method)
                or not isinstance(args.get('Arguments'), dict) or not paths):
            raise ValueError('agy MCP tool identity mapping is unqualified')
        kit = json.loads((Path(paths[0]) / '.agents/mcp_config.json').read_text())
        if server not in kit.get('mcpServers', {}):
            raise ValueError('agy MCP server is absent from the workspace kit')
        name = 'mcp__' + server + '__' + method
        value = args['Arguments']
    paths = native.get('workspacePaths') or []
    identity = {}
    if event in ('PreToolUse', 'PostToolUse'):
        ids = [v for v in (tool.get('id'), tool.get('callId'), native.get('toolCallId'))
               if v is not None]
        if ids:
            if any(not isinstance(v, str) or not v.strip() or v != ids[0] for v in ids):
                raise ValueError('invalid or conflicting agy call identifiers')
            identity['tool_use_id'] = ids[0]
    return {**identity, 'hook_event_name': event, 'session_id': native.get('conversationId'),
            'transcript_path': native.get('transcriptPath'),
            'cwd': paths[0] if paths else None,
            'tool_name': TOOLS.get(name, name), 'tool_input': value,
            'tool_response': {'error': native.get('error', '')},
            'prompt': native.get('lastUserInput', ''), 'stop_hook_active': False}


def execute(command, payload, timeout, env):
    """Bound each native hook child and its descendants; never inherit a model ID."""
    import signal
    child = subprocess.Popen(['/bin/sh', '-c', command], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, start_new_session=True, text=True)
    try:
        try:
            stdout, stderr = child.communicate(json.dumps(payload), timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.communicate(timeout=10)
            raise ValueError('st agy hook timed out') from None
    finally:
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=10)
    if len(stdout) > 1024 * 1024:
        raise ValueError('st agy hook output exceeds limit')
    return child.returncode, stdout, stderr[:65536]


class IngestError(ValueError):
    """Only fixed diagnostics may cross the hook boundary."""


def _ingest(argv, payload, timeout, env, runner):
    if argv[2:] not in (['--source', 'agy'], ['--source', 'claude-code'],
                        ['--source=agy'], ['--source=claude-code']):
        raise IngestError('unsupported dp ingest command')
    fields = {key: payload.get(key) for key in
              ('session_id', 'tool_use_id', 'tool_name', 'cwd', 'tool_input')}
    if any(not isinstance(fields[k], str) or not fields[k].strip()
           for k in ('session_id', 'tool_use_id', 'tool_name')):
        raise IngestError('missing agy completion identity')
    error = payload['tool_response']['error']
    if not isinstance(error, str):
        raise IngestError('invalid agy completion error')
    error = error.strip()
    fields['hook_event_name'] = 'PostToolUseFailure' if error else 'PostToolUse'
    fields['tool_response'] = {'error': error}

    def request(args, body, diagnostic):
        try:
            code, stdout, _ = runner(shlex.join([argv[0], *args]), body, timeout, env)
            if not code:
                return json.loads(stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        raise IngestError(diagnostic)

    sources = request(['sources', '--json'], {}, 'dp source probe failed')
    if not isinstance(sources, list) or not any(
            isinstance(row, dict) and row.get('name') == 'agy' for row in sources):
        raise IngestError('dp lacks native agy support')
    # Hook mode exits zero even on a dropped call. Require the stored invocation.
    row = request(['ingest', '--source', 'agy', '--json'], fields, 'dp ingest unconfirmed')
    if not (isinstance(row, dict) and row.get('id') and row.get('source') == 'agy'
            and row.get('instance_id') == fields['session_id']
            and row.get('tool_name') == fields['tool_name']
            and row.get('is_error') is bool(error)
            and isinstance(row.get('metadata'), dict)
            and row['metadata'].get('tool_use_id') == fields['tool_use_id']):
        raise IngestError('dp invocation does not match agy completion')


def dispatch(event, native, settings_path, *, runner=execute):
    text = Path(settings_path).read_text()
    data = canonical(text)
    if data is None:
        raise ValueError('agy canonical hook settings are unreadable')
    equivalent = 'UserPromptSubmit' if event == 'PreInvocation' else event
    # Prompt hooks fire once per user turn, not on every tool-loop invocation.
    if event == 'PreInvocation' and native.get('invocationNum') != 0:
        return {}
    normal_stop = (native.get('fullyIdle') is True
                   and native.get('terminationReason') == 'NO_TOOL_CALL')
    payload = translated(equivalent, native)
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
    ingest = None
    for group in data['hooks'].get(equivalent, []):
        matcher = group.get('matcher')
        if matcher and not re.search(matcher, payload['tool_name']):
            continue
        for hook in group.get('hooks', []):
            command = hook['command']
            timeout = min(float(hook.get('timeout', 30)), 45)
            if event == 'PostToolUse' and 'ingest' in command:
                argv = shlex.split(command)
            else:
                argv = []
            if len(argv) >= 2 and Path(argv[0]).name == 'dp' and argv[1] == 'ingest':
                if ingest is not None:
                    raise IngestError('duplicate dp ingest hooks')
                ingest = argv, timeout
                continue
            if argv and re.search(r'\bdp\s+ingest\b', command):
                raise IngestError('expected direct dp ingest command')
            code, stdout, stderr = runner(command, payload, timeout, env)
            try:
                answer = json.loads(stdout) if stdout.strip() else {}
            except ValueError:
                if event == 'PreToolUse':
                    raise ValueError('st tool hook returned malformed JSON') from None
                answer = {}
                if event == 'SessionStart' and stdout.strip():
                    notes.append(stdout.strip())
            if not isinstance(answer, dict):
                raise ValueError('st hook response must be an object')
            specific = answer.get('hookSpecificOutput') or {}
            if not isinstance(specific, dict):
                raise ValueError('st hook-specific response must be an object')
            denied = code == 2 or answer.get('decision') == 'block' or specific.get('permissionDecision') == 'deny'
            if event == 'PreToolUse' and (denied or code != 0):
                return {'decision': 'deny', 'reason': answer.get('reason') or specific.get('permissionDecisionReason') or stderr or 'st hook refused'}
            if denied:
                reasons.append(answer.get('reason') or stderr or 'st hook requests continuation')
            note = specific.get('additionalContext') or answer.get('systemMessage')
            if isinstance(note, str) and note:
                notes.append(note)
    if ingest is not None:
        _ingest(ingest[0], payload, ingest[1], env, runner)
    if event == 'PreToolUse':
        return {'decision': 'allow'}
    if event == 'Stop':
        return ({'decision': 'continue', 'reason': '\n'.join(reasons + notes)}
                if normal_stop and reasons else {})
    if event in ('SessionStart', 'PreInvocation'):
        return {'injectSteps': [{'systemMessage': {'systemMessage': x}} for x in notes + reasons]}
    return {}


def _cancel(signum, frame):
    raise InterruptedError('st agy hook cancelled')


def main(argv=None):
    import signal
    signal.signal(signal.SIGTERM, _cancel)
    parser = argparse.ArgumentParser()
    parser.add_argument('--settings', required=True)
    parser.add_argument('--event', required=True,
                        choices=['SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'Stop'])
    args = parser.parse_args(argv)
    try:
        native = json.loads(sys.stdin.read(1024 * 1024))
        answer = dispatch(args.event, native, args.settings)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # Never let an adapter error become a tool authorization.
        answer = {'decision': 'deny', 'reason': 'st agy hook could not verify tool'} if args.event == 'PreToolUse' else {}
        reason = str(exc) if isinstance(exc, IngestError) else type(exc).__name__
        print(f'st agy hook: {reason}', file=sys.stderr)
        print(json.dumps(answer))
        return 1
    print(json.dumps(answer))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
