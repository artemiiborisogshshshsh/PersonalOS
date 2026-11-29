import base64
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
import re
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import invited_beta_startup as startup


def valid():
    return {'user_id': 'user-' + 'a' * 24, 'expected_digest': 'b' * 64,
            'old_rows': 23, 'new_classes': 11, 'new_preparations': 1,
            'absent_preparations': 10}


def test_no_operator_file_leaves_normal_startup(tmp_path):
    assert startup.checkpoint_arguments(tmp_path / 'absent') is None


def test_operator_environment_uses_same_strict_configuration_without_file(tmp_path):
    args = startup.checkpoint_arguments(tmp_path / 'absent', json.dumps(valid()))
    assert '--apply' in args and '--expected-digest' in args
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(tmp_path / 'absent', json.dumps({**valid(), 'extra': 'bad'}))
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(tmp_path / 'absent', ' ' * 4097)


def test_encoded_environment_supports_forms_that_forbid_quotes(tmp_path):
    raw = json.dumps(valid())
    encoded = 'base64:' + base64.b64encode(raw.encode()).decode('ascii')
    assert startup.checkpoint_arguments(tmp_path / 'absent', encoded) == startup.checkpoint_arguments(tmp_path / 'absent', raw)


@pytest.mark.parametrize('encoded', ['base64:!!!', 'base64:bm90LWpzb24='])
def test_invalid_encoded_configuration_is_rejected(tmp_path, encoded):
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(tmp_path / 'absent', encoded)


@pytest.mark.parametrize('change', [
    {'expected_digest': 'bad'}, {'user_id': '../../other'}, {'new_classes': True},
    {'old_rows': -1}, {'new_preparations': 10001}, {'extra': 'value'},
])
def test_rejects_invalid_operator_configuration(tmp_path, change):
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps({**valid(), **change}))
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(path)


def test_rejects_symlink(tmp_path):
    target = tmp_path / 'target'; target.write_text(json.dumps(valid()))
    link = tmp_path / 'link'; link.symlink_to(target)
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(link)


def test_rejects_configuration_writable_by_other_users(tmp_path):
    path = tmp_path / 'operator.json'; path.write_text(json.dumps(valid()))
    path.chmod(0o666)
    with pytest.raises(ValueError):
        startup.checkpoint_arguments(path)


@pytest.mark.parametrize('role', [None, 'active'])
def test_starts_normal_bot_after_rejected_repair(tmp_path, monkeypatch, role):
    path = tmp_path / 'operator.json'; path.write_text(json.dumps(valid()))
    run, execute = Mock(return_value=SimpleNamespace(returncode=2)), Mock()
    if role is None:
        monkeypatch.delenv(startup.RUNTIME_ROLE_ENV, raising=False)
    else:
        monkeypatch.setenv(startup.RUNTIME_ROLE_ENV, role)
    monkeypatch.setattr(startup, 'OPERATOR_FILE', path)
    monkeypatch.setattr(startup.subprocess, 'run', run)
    monkeypatch.setattr(startup.os, 'execv', execute)
    startup.main()
    command = run.call_args.args[0]
    assert '--apply' in command and '--expected-digest' in command
    assert run.call_args.kwargs['timeout'] == 180
    assert execute.call_args.args[1][-1] == 'run'


def test_timeout_still_starts_normal_bot_without_error_payload(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'operator.json'; path.write_text(json.dumps(valid()))
    execute = Mock()
    monkeypatch.delenv(startup.RUNTIME_ROLE_ENV, raising=False)
    monkeypatch.setattr(startup, 'OPERATOR_FILE', path)
    monkeypatch.setattr(startup.subprocess, 'run', Mock(side_effect=RuntimeError('secret-provider-message')))
    monkeypatch.setattr(startup.os, 'execv', execute)
    startup.main()
    execute.assert_called_once()
    assert 'secret-provider-message' not in capsys.readouterr().out


@pytest.mark.parametrize('role', ['standby', '', 'stand-by'])
def test_only_active_role_can_run_operator_checkpoint(monkeypatch, role):
    monkeypatch.setenv(startup.RUNTIME_ROLE_ENV, role)
    monkeypatch.setenv(startup.OPERATOR_ENV, json.dumps(valid()))
    checkpoint, run, execute = Mock(), Mock(), Mock()
    monkeypatch.setattr(startup, 'checkpoint_arguments', checkpoint)
    monkeypatch.setattr(startup.subprocess, 'run', run)
    monkeypatch.setattr(startup.os, 'execv', execute)

    if role == 'standby':
        startup.main()
        execute.assert_called_once_with(sys.executable, [
            sys.executable, '-u', str(startup.ROOT / 'scripts/invited_beta_bot.py'), 'serve',
        ])
    else:
        with pytest.raises(SystemExit, match='Invalid PERSONAL_OS_RUNTIME_ROLE'):
            startup.main()
        execute.assert_not_called()
    checkpoint.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize('with_credentials', [False, True])
def test_standby_serves_public_http_without_loading_private_configuration(monkeypatch, with_credentials):
    from scripts import closed_beta_bot, invited_beta_bot
    from services import invited_beta_runtime

    credentials = {
        'TELEGRAM_BOT_TOKEN': 'synthetic-token',
        'GOOGLE_OAUTH_CLIENT_ID': 'synthetic-client',
        'GOOGLE_OAUTH_CLIENT_SECRET': 'synthetic-secret',
        'GOOGLE_OAUTH_REDIRECT_URI': 'https://calendar.example/google/oauth/callback',
    }
    env = {'PERSONAL_OS_HTTP_PORT': '8080'}
    if with_credentials:
        env.update(credentials)
    monkeypatch.setattr(os, 'environ', env)
    monkeypatch.setattr(sys, 'argv', ['invited_beta_bot', 'serve'])
    blocked = Mock(side_effect=AssertionError('Standby touched the active runtime'))
    monkeypatch.setattr(invited_beta_bot, 'configuration', blocked)
    monkeypatch.setattr(closed_beta_bot, 'instance_lock', blocked)
    monkeypatch.setattr(invited_beta_runtime, 'Invitations', blocked)
    monkeypatch.setattr(invited_beta_runtime, 'InvitedBot', blocked)
    monkeypatch.setattr(invited_beta_bot.GoogleOAuthWeb, 'complete', blocked)

    def expect_public_routes(server):
        assert server.server_address == ('0.0.0.0', 8080)

        def get(path):
            request = BytesIO(f'GET {path} HTTP/1.0\r\n\r\n'.encode())
            response = bytearray()
            connection = SimpleNamespace(
                makefile=lambda *_: request, sendall=response.extend, settimeout=lambda _: None,
            )
            server.finish_request(connection, ('127.0.0.1', 1234))
            return response.decode()

        for path in ('/', '/privacy', '/styles.css'):
            assert get(path).startswith('HTTP/1.0 200 ')
        health = get('/healthz')
        assert health.startswith('HTTP/1.0 200 ')
        assert 'Runtime role: standby.' in health
        assert re.search(r'Release fingerprint: [0-9a-f]{64}\. Runtime fingerprint: [0-9a-f]{16}\.$', health)
        for path in ('/google/oauth/callback?state=synthetic&code=synthetic',
                     '/google/oauth/complete', '/google/oauth/error', '/data'):
            assert get(path).startswith('HTTP/1.0 404 ')

    # Feed the real request handler without opening a TCP port.
    monkeypatch.setattr(ThreadingHTTPServer, 'server_bind', lambda self: None)
    monkeypatch.setattr(ThreadingHTTPServer, 'server_activate', lambda self: None)
    monkeypatch.setattr(ThreadingHTTPServer, 'serve_forever', expect_public_routes)
    monkeypatch.setattr(os, 'umask', Mock())
    assert invited_beta_bot.main() == 0
    blocked.assert_not_called()
