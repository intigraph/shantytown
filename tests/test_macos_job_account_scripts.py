"""The macOS job-account scripts: the check must be able to say no.

The check's read-denial probes run here as the test user through --runner,
so a "job user" that can read a controller file shows up red, and a runner
that is refused everywhere except the job home shows up green. The account
checks need native macOS accounts and root; off macOS they must fail, not pass.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts' / 'macos'
CHECK = SCRIPTS / 'job-account-check.sh'

pytestmark = pytest.mark.skipif(shutil.which('sh') is None, reason='needs a POSIX shell')


def run_check(*args):
    return subprocess.run(['sh', str(CHECK), *args], capture_output=True, text=True,
                          env={'PATH': '/usr/bin:/bin'}, timeout=60)


def controller_tree(tmp_path):
    home = tmp_path / 'controller'
    (home / '.ssh').mkdir(parents=True)
    (home / '.ssh' / 'id_ed25519').write_text('private\n')
    (home / '.claude.json').write_text('{}\n')
    job = tmp_path / 'job-home'
    job.mkdir()
    return home, job


def deny_runner(tmp_path, job):
    """Stands in for `sudo -u job`: only the job's own home is reachable."""
    runner = tmp_path / 'deny-runner'
    runner.write_text('#!/bin/sh\ncase "$*" in *"%s"*) exec "$@" ;; *) exit 1 ;; esac\n' % job)
    runner.chmod(runner.stat().st_mode | stat.S_IXUSR)
    return runner


def test_check_is_red_when_job_user_can_read_controller_files(tmp_path):
    home, job = controller_tree(tmp_path)
    # Running the probe as ourselves is a "job user" sharing the controller's
    # UID: exactly the setup the check exists to reject.
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job),
                       '--operator-home', str(home))
    assert result.returncode == 1, result.stdout
    assert f'FAIL job user can read {home}/.ssh/id_ed25519' in result.stdout
    assert f'FAIL job user can read {home}/.claude.json' in result.stdout
    assert f'FAIL job user can list {home}/.ssh' in result.stdout
    assert 'CHECK FAILED' in result.stdout


def test_check_is_green_only_when_every_probe_is_denied(tmp_path):
    home, job = controller_tree(tmp_path)
    result = run_check('--isolation-only', '--runner', str(deny_runner(tmp_path, job)),
                       '--home', str(job), '--operator-home', str(home))
    assert result.returncode == 0, result.stdout
    assert 'PASS probe control: job user can write its own home' in result.stdout
    assert f'PASS job user cannot read {home}/.ssh/id_ed25519' in result.stdout
    assert f'SKIP absent: {home}/Library/Keychains' in result.stdout
    assert 'FAIL' not in result.stdout
    assert result.stdout.rstrip().endswith('CHECK PASSED')


def test_runner_that_cannot_reach_job_home_proves_nothing(tmp_path):
    home, job = controller_tree(tmp_path)
    runner = tmp_path / 'refuse-all'
    runner.write_text('#!/bin/sh\nexit 1\n')
    runner.chmod(0o755)
    result = run_check('--isolation-only', '--runner', str(runner), '--home', str(job),
                       '--operator-home', str(home))
    assert result.returncode == 1
    assert 'FAIL probe control' in result.stdout


def test_extra_target_is_probed(tmp_path):
    home, job = controller_tree(tmp_path)
    token = tmp_path / 'forge-token'
    token.write_text('secret\n')
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job),
                       '--operator-home', str(home), '--target', str(token))
    assert f'FAIL job user can read {token}' in result.stdout


def test_nothing_to_probe_is_not_a_pass(tmp_path):
    job = tmp_path / 'job-home'
    job.mkdir()
    result = run_check('--isolation-only', '--runner', 'env', '--home', str(job))
    assert result.returncode == 1
    assert 'FAIL no controller paths to probe' in result.stdout


EVERYONE = 'ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C'
LOCALACCOUNTS = 'ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000003D'
JOB_UUID = '11111111-2222-3333-4444-555555555555'
SHARE_UUID = '66666666-7777-8888-9999-000000000701'


def fake_accounts(tmp_path, *, groups, gids, acl=None):
    """Stand-ins for dscl, id and ls: the group records the operator's Mac showed.

    groups maps a group name to (gid, record lines); gids is what `id -G` says;
    acl maps a path to the ACL lines `ls -lde` prints under it.
    """
    tools = tmp_path / 'tools'
    data = tmp_path / 'directory'
    (data / 'Groups').mkdir(parents=True)
    (data / 'Users').mkdir()
    (data / 'Users' / 'job').write_text(f'GeneratedUID: {JOB_UUID}\nRecordName: job\n')
    records = {'everyone': (12, [f'GeneratedUID: {EVERYONE}']),
               'localaccounts': (61, [f'GeneratedUID: {LOCALACCOUNTS}', 'RealName:', ' Local Accounts']),
               'job': (10001, ['GeneratedUID: 99999999-0000-0000-0000-000000010001']),
               **groups}
    lists = {'GroupMembership': [], 'GroupMembers': [], 'PrimaryGroupID': []}
    for name, (gid, lines) in records.items():
        (data / 'Groups' / name).write_text('\n'.join([*lines, f'PrimaryGroupID: {gid}', f'RecordName: {name}']) + '\n')
        lists['PrimaryGroupID'].append(f'{name} {gid}')
        for key in ('GroupMembership', 'GroupMembers'):
            for line in lines:
                if line.startswith(key + ':'):
                    lists[key].append(f'{name} {line.split(":", 1)[1].strip()}')
    for key, rows in lists.items():
        (data / f'list-{key}').write_text(''.join(r + '\n' for r in rows))
    (data / 'gids').write_text(' '.join(str(g) for g in gids) + '\n')
    acls = data / 'acl'
    acls.mkdir()
    for i, (path, lines) in enumerate((acl or {}).items()):
        (acls / str(i)).write_text(f'{path}\n' + ''.join(line + '\n' for line in lines))
    tools.mkdir()
    scripts = {
        'dscl': f"""#!/bin/sh
D='{data}'
case $2 in
  -read) [ -f "$D$3" ] || exit 1
         if [ -n "${{4:-}}" ]; then grep "^$4:" "$D$3" || exit 1; else cat "$D$3"; fi ;;
  -list) cat "$D/list-$4" ;;
  *) exit 1 ;;
esac
""",
        'id': f"""#!/bin/sh
[ "$1" = -G ] && [ "$2" = job ] && exec cat '{data}/gids'
exit 1
""",
        'ls': f"""#!/bin/sh
[ "$1" = -lde ] || exit 1
echo "drwx------  2 owner  owner  64 Dec 24 00:00 $2"
for f in '{acls}'/*; do
  [ -f "$f" ] && [ "$(head -1 "$f")" = "$2" ] && sed 1d "$f"
done
exit 0
""",
    }
    for name, body in scripts.items():
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    return tools


def run_groups(tmp_path, tools, *extra):
    home, _ = controller_tree(tmp_path)
    return home, run_check('--groups-only', '--user', 'job', '--gid', '10001',
                           '--tool-dir', str(tools), '--operator-home', str(home), *extra)


SHAREPOINT = ('com.apple.sharepoint.group.1',
              (701, [f'GeneratedUID: {SHARE_UUID}', f'NestedGroups: {EVERYONE}', 'RealName:', ' Public Folder']))
LPOPERATOR = ('_lpoperator',
              (100, ['GeneratedUID: ABCDEFAB-CDEF-ABCD-EFAB-CDEF00000064',
                     f'NestedGroups: {LOCALACCOUNTS} ABCDEFAB-CDEF-ABCD-EFAB-CDEF00000062',
                     'RealName:', ' Print Operator']))


def test_groups_implied_only_by_everyone_and_localaccounts_pass_with_a_named_note(tmp_path):
    tools = fake_accounts(tmp_path, groups=dict([SHAREPOINT, LPOPERATOR]), gids=[10001, 12, 61, 701, 100])
    _, result = run_groups(tmp_path, tools)
    assert result.returncode == 0, result.stdout
    assert 'PASS no direct group memberships' in result.stdout
    assert ('NOTE implied group com.apple.sharepoint.group.1 (GID 701, "Public Folder"): '
            'every local account is in it because it nests everyone') in result.stdout
    assert 'NOTE implied group _lpoperator (GID 100, "Print Operator")' in result.stdout
    assert 'because it nests localaccounts' in result.stdout
    assert 'PASS implied group _lpoperator has no ACL entry on any of' in result.stdout
    assert 'FAIL' not in result.stdout
    assert result.stdout.rstrip().endswith('CHECK PASSED')


def test_direct_member_of_an_extra_group_fails(tmp_path):
    # Nesting everyone too must not excuse a direct entry.
    share = (SHAREPOINT[0], (701, [*SHAREPOINT[1][1], 'GroupMembership: job']))
    staff = ('staff', (20, ['GeneratedUID: ABCDEFAB-CDEF-ABCD-EFAB-CDEF00000014', f'GroupMembers: {JOB_UUID}']))
    tools = fake_accounts(tmp_path, groups=dict([share, staff]), gids=[10001, 12, 61, 701, 20])
    _, result = run_groups(tmp_path, tools)
    assert result.returncode == 1, result.stdout
    assert 'FAIL direct member of: com.apple.sharepoint.group.1 staff' in result.stdout
    assert 'NOTE implied group com.apple.sharepoint.group.1' not in result.stdout
    assert 'CHECK FAILED' in result.stdout


def test_implied_group_with_an_acl_entry_on_a_protected_path_fails(tmp_path):
    home = tmp_path / 'controller'
    tools = fake_accounts(tmp_path, groups=dict([LPOPERATOR]), gids=[10001, 12, 61, 100],
                          acl={f'{home}/.ssh': [' 0: group:_lpoperator allow list,search,readattr']})
    _, result = run_groups(tmp_path, tools)
    assert result.returncode == 1, result.stdout
    assert 'NOTE implied group _lpoperator' in result.stdout
    assert f'FAIL implied group _lpoperator: ACL entry on {home}/.ssh;' in result.stdout


def test_group_not_explained_by_nesting_fails(tmp_path):
    odd = ('_odd', (300, ['GeneratedUID: ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000012C']))
    tools = fake_accounts(tmp_path, groups=dict([odd]), gids=[10001, 12, 61, 300, 400])
    _, result = run_groups(tmp_path, tools)
    assert result.returncode == 1, result.stdout
    assert 'FAIL group _odd (GID 300): membership is neither direct nor implied' in result.stdout
    assert 'FAIL group GID 400: no group record names it' in result.stdout
    assert 'beyond its own' not in result.stdout


def test_unreadable_groups_fail(tmp_path):
    tools = fake_accounts(tmp_path, groups={}, gids=[10001])
    (tools / 'id').write_text('#!/bin/sh\nexit 1\n')
    _, result = run_groups(tmp_path, tools)
    assert result.returncode == 1
    assert 'FAIL group memberships: cannot read' in result.stdout


def test_tool_dir_is_refused_outside_groups_only(tmp_path):
    result = run_check('--isolation-only', '--tool-dir', str(tmp_path), '--runner', 'env',
                       '--home', str(tmp_path))
    assert result.returncode == 2
    assert 'only for --groups-only' in result.stderr


@pytest.mark.skipif(sys.platform == 'darwin' and os.geteuid() == 0, reason='would read native accounts')
def test_full_check_without_native_root_fails_rather_than_passes():
    result = run_check()
    assert result.returncode == 1
    assert result.stdout.startswith('FAIL ')


@pytest.mark.parametrize('name', ['job-account-setup.sh', 'job-account-undo.sh'])
def test_privileged_scripts_refuse_without_root_on_macos(name):
    if os.geteuid() == 0:
        pytest.skip('running as root')
    result = subprocess.run(['sh', str(SCRIPTS / name)], capture_output=True, text=True,
                            env={'PATH': '/usr/bin:/bin'}, timeout=30)
    assert result.returncode == 1
    assert result.stderr.startswith('refused: ')


@pytest.mark.parametrize('name', ['job-account-setup.sh', 'job-account-check.sh', 'job-account-undo.sh'])
def test_scripts_parse(name):
    assert subprocess.run(['sh', '-n', str(SCRIPTS / name)]).returncode == 0


def test_setup_never_declares_readiness():
    text = (SCRIPTS / 'job-account-setup.sh').read_text()
    assert 'shantytown.toml' not in text.replace('never edits shantytown.toml', '')
    assert 'unattended_uid_ready =' not in text
    assert 'unattended_uid_ready=true' not in text
