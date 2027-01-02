"""Privilege-drop boundary for the trusted operator's session introducer.

This prepares a process invocation, not an agent-controlled sudo path. The
controller must run outside every model process and is never made accessible
through a model's credential environment. Current sessions are not migrated.
"""
import os
import shlex
from .actor_identity import IdentityError

from .config import Config, load

FORBIDDEN_ENV_PREFIXES = Config().launch_forbidden_env_prefixes

def isolated_invocation(command, *, uid, gid, home, principal, env=None, forbidden_env_prefixes=None, reset_environment=True):
    if os.geteuid()!=0:
        raise IdentityError('isolated session introduction requires a separate privileged controller')
    if (type(uid)is not int or type(gid)is not int or uid<10000 or gid<10000
            or not home.startswith('/var/lib/shantytown/agents/crew-')
            or not principal or not isinstance(command,list) or not command):
        raise IdentityError('invalid isolated session binding')
    prefixes = FORBIDDEN_ENV_PREFIXES if forbidden_env_prefixes is None else tuple(forbidden_env_prefixes)
    safe={k:v for k,v in (env or {}).items() if not k.startswith(prefixes)}
    # A positive allowlist avoids leaking controller credentials with an
    # unforeseen spelling. Provider logins must be enrolled under the child UID.
    safe={k:v for k,v in safe.items() if k in ('PATH','LANG','LC_ALL','TERM')}
    safe.update(HOME=home,USER='crew-'+principal,SHANTY_AGENT=principal)
    argv=['/usr/bin/setpriv','--reuid',str(uid),'--regid',str(gid),'--clear-groups',
          '--no-new-privs','--bounding-set=-all','--inh-caps=-all','--ambient-caps=-all',
          *(['/usr/bin/env','-i',*[f'{k}={v}'for k,v in sorted(safe.items())]]
            if reset_environment else []),*command]
    return argv

def quoted_invocation(*args,**kwargs):
    return shlex.join(isolated_invocation(*args,**kwargs))


def wrap(card, launch, root=None):
    """Both harnesses use this same boundary; absent policy preserves migration mode."""
    from . import actor_identity
    row = actor_identity._policy(actor_identity.POLICY_PATH, for_principal=card.name)
    if row is None:
        return launch
    config_env = [f'{key}={value}' for key, value in actor_identity.config_environment(row).items()]
    if os.geteuid() == row['uid']:
        # Already inside the correct OS boundary (also the native Mac path).
        return shlex.join(['/usr/bin/env','-i','PATH=/usr/local/bin:/usr/bin:/bin',
            'HOME='+row['home'],'SHANTY_AGENT='+row['principal'],*config_env,
            '/bin/sh','-c',launch])
    if not __import__('sys').platform.startswith('linux'):
        raise IdentityError('introduce this session under its dedicated local user before launch')
    return quoted_invocation(['/usr/bin/env', *config_env, '/bin/sh','-c',launch], uid=row['uid'],gid=row['uid'],
        home=row['home'],principal=row['principal'],
        forbidden_env_prefixes=(load(root) if root is not None else Config()).launch_forbidden_env_prefixes,env={'PATH':'/usr/local/bin:/usr/bin:/bin'})


def inherited_environment(row, environment, *, credential_keys):
    """None denotes the standing session wrapper's env -i reset."""
    if row is None:
        return environment
    if credential_keys is None:
        return {}
    from .job_forgejo_auth import AUTH_KEYS
    allowed = {'LANG', 'LC_ALL', 'TERM', *AUTH_KEYS, *credential_keys}
    return {k: v for k, v in environment.items() if k in allowed}


def execute(card, launch, environment, *, credential_keys=()):
    """Resolve policy before dropping identity; secrets travel only via execve env."""
    from . import actor_identity
    row = actor_identity._policy(actor_identity.POLICY_PATH, for_principal=card.name)
    argv = ['/bin/sh', '-c', launch]
    env = inherited_environment(row, environment, credential_keys=credential_keys)
    if row is not None:
        # env -i would discard the resolved credential; its argv assignments would
        # expose it. Build the same restricted environment in memory instead.
        env.update(PATH='/usr/local/bin:/usr/bin:/bin', HOME=row['home'],
                   USER='crew-' + row['principal'], SHANTY_AGENT=row['principal'])
        env.update(actor_identity.config_environment(row))
        if os.geteuid() != row['uid']:
            if not __import__('sys').platform.startswith('linux'):
                raise IdentityError('introduce this session under its dedicated local user before launch')
            argv = isolated_invocation(argv, uid=row['uid'], gid=row['uid'],
                                       home=row['home'], principal=row['principal'],
                                       reset_environment=False)
    os.execve(argv[0], argv, env)
