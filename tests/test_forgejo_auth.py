"""Explicit file delivery authenticates without exposing credentials or hiding refusals."""
from types import SimpleNamespace

import pytest

from shantytown import forgejo_auth
from shantytown.pr_preflight import ForgejoAPI, Refused


@pytest.fixture
def host_token(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    path = tmp_path / 'delivered-token'
    path.write_text('synthetic-shared-token\n')
    path.chmod(0o600)
    return path


def test_delivered_file_authenticates_get_and_post(host_token, monkeypatch):
    requests = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{}'
    def open_request(request, **kwargs):
        requests.append(request)
        return Response()
    monkeypatch.setattr('urllib.request.build_opener',
                        lambda *args: SimpleNamespace(open=open_request))
    api = ForgejoAPI('forge.example', environ={'SHANTY_FORGE_TOKEN_FILE': str(host_token)})
    api('repos/example/project')
    api('repos/example/project/pulls', {'title': 'Example'})
    assert [request.method for request in requests] == ['GET', 'POST']
    assert all(request.get_header('Authorization') == 'token synthetic-shared-token'
               for request in requests)


def test_missing_delivered_file_refuses_before_http(host_token, monkeypatch):
    host_token.unlink()
    monkeypatch.setattr('urllib.request.build_opener',
                        lambda *args: pytest.fail('HTTP reached without a credential'))
    with pytest.raises(Refused, match='SHANTY_FORGE_TOKEN_FILE'):
        ForgejoAPI('forge.example', environ={'SHANTY_FORGE_TOKEN_FILE': str(host_token)})(
            'repos/example/project')


@pytest.mark.parametrize('kind', ['empty', 'public', 'symlink', 'directory', 'oversize', 'multiline', 'nul', 'fifo'])
def test_unsafe_delivered_file_refuses(host_token, kind):
    if kind == 'empty': host_token.write_text('\n')
    elif kind == 'public': host_token.chmod(0o644)
    elif kind == 'symlink':
        target = host_token.with_name('credential')
        host_token.rename(target)
        host_token.symlink_to(target)
    elif kind == 'directory':
        host_token.unlink()
        host_token.mkdir()
    elif kind == 'multiline': host_token.write_text('first\nsecond')
    elif kind == 'nul': host_token.write_bytes(b'first\0second')
    elif kind == 'fifo':
        import os
        host_token.unlink()
        os.mkfifo(host_token, 0o600)
    else: host_token.write_text('x' * (1024 * 1024 + 1))
    with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN_FILE') as error:
        forgejo_auth.token({'SHANTY_FORGE_TOKEN_FILE': str(host_token)})
    assert 'synthetic-shared-token' not in str(error.value)


def test_explicit_values_and_job_refusal_win_over_host_file(host_token):
    env = {'HOME': str(host_token.parent)}
    assert forgejo_auth.token({**env, 'SHANTY_FORGE_TOKEN': 'explicit'}) == 'explicit'
    missing = str(host_token.with_name('missing'))
    with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN_FILE'):
        forgejo_auth.token({**env, 'SHANTY_FORGE_TOKEN_FILE': missing})
    with pytest.raises(forgejo_auth.CredentialError, match='resolution failed'):
        forgejo_auth.token({**env, 'SHANTY_FORGE_AUTH_ERROR': '1'})


def test_explicit_file_and_legacy_alias_precede_default(host_token):
    explicit = host_token.with_name('explicit')
    explicit.write_text('synthetic-explicit\n')
    explicit.chmod(0o600)
    env = {'HOME': str(host_token.parent)}
    for key in ('SHANTY_FORGE_TOKEN_FILE', 'SHANTY_FORGEJO_TOKEN_FILE'):
        assert forgejo_auth.token({**env, key: str(explicit)}) == 'synthetic-explicit'


def test_no_guessed_host_file(host_token):
    with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN'):
        forgejo_auth.token({'HOME': str(host_token.parent)})


def test_env_delivery_accepts_file_newline_without_header_injection():
    assert forgejo_auth.token({'SHANTY_FORGE_TOKEN': 'synthetic\n'}) == 'synthetic'
    for value in ('\n', 'first\nsecond', 'bad\0value'):
        with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN'):
            forgejo_auth.token({'SHANTY_FORGE_TOKEN': value})
