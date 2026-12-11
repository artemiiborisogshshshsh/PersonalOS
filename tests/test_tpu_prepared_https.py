"""Verify TPU transport policy without opening sockets."""
from collections import deque
from contextlib import ExitStack
from email.message import Message
import ssl
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from urllib3.util import create_urllib3_context

from services import tpu_schedule_source as tpu


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setattr(tpu, '_tpu_contexts', deque())
    tpu.prepare_tpu_https()
    assert len(tpu._tpu_contexts) == 2 * tpu._MAX_PAIRS


def test_same_trust_roots_and_isolated_transports(ready):
    reference = create_urllib3_context()
    reference.load_verify_locations(requests.adapters.DEFAULT_CA_BUNDLE_PATH)
    roots = set(reference.get_ca_certs(binary_form=True))
    assert roots
    target = requests.Request('GET', tpu._tpu_origin).prepare()
    size = len(tpu._tpu_contexts)
    with ExitStack() as stack:
        clients = [stack.enter_context(tpu._week_session()) for _ in range(size)]
        clients[0].cookies.set('test', 'one')
        assert not clients[1].cookies
        contexts = set()
        for client in clients:
            adapter = client.get_adapter(target.url)
            assert adapter.max_retries.total == 0
            assert isinstance(adapter, tpu._TpuHttpsAdapter)
            assert type(client.get_adapter('https://example.com/')) is requests.adapters.HTTPAdapter
            pool = adapter.get_connection_with_tls_context(target, True)
            adapter.cert_verify(pool, target.url, True, None)
            assert pool.cert_reqs == 'CERT_REQUIRED' and pool.ca_certs is None
            context = pool.conn_kw['ssl_context']
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            assert context.verify_flags == reference.verify_flags
            assert set(context.get_ca_certs(binary_form=True)) == roots
            contexts.add(context)
        assert len(contexts) == size
        with tpu._week_session() as extra:
            assert type(extra.get_adapter(target.url)) is requests.adapters.HTTPAdapter
    assert len(tpu._tpu_contexts) == size
    with tpu._week_session() as fresh:
        assert not fresh.cookies
        assert fresh.get_adapter(target.url).context in contexts


def test_custom_options_and_changed_bundle_take_standard_path(ready):
    class OfflineFallback:
        def send(self, request, **kwargs):
            return kwargs

    target = requests.Request('GET', tpu._tpu_origin).prepare()
    adapter = tpu._TpuHttpsAdapter(OfflineFallback(), *tpu._tpu_contexts[0])
    for options in ({'verify': '/custom.pem'}, {'cert': '/other.pem'},
                    {'proxies': {'https': 'https://proxy.invalid/'}}):
        assert adapter.send(target, **options) == options
    with pytest.raises(requests.exceptions.SSLError):
        adapter.send(target, verify=False)
    with patch.object(tpu, '_trust_file') as changed:
        changed.stat.side_effect = PermissionError
        assert adapter.send(target, verify=True) == {'verify': True}
    adapter.stamp = ()
    assert adapter.send(target, verify=True) == {'verify': True}


def test_parallel_weeks_keep_fresh_cookies_across_same_host_redirects(ready):
    rendezvous = Barrier(2, timeout=5)
    contexts = set()
    page = tpu._tpu_origin + 'gruppa_123/2026/1/view.html'

    def offline(adapter, request, **kwargs):
        assert isinstance(adapter, tpu._TpuHttpsAdapter)
        assert kwargs['verify'] is True
        result = requests.Response()
        result.url = request.url
        result.request = request
        result._content_consumed = True
        result.status_code = 200
        if request.url.endswith('/view.html'):
            assert 'Cookie' not in request.headers
            result.status_code = 302
            result.headers['Location'] = request.url.replace('view.html', 'moved.html')
            headers = Message()
            headers['Set-Cookie'] = f'week={request.url.split("/")[-2]}; Path=/; Secure'
            result.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=headers))
            result._content = b''
        elif request.url.endswith('/moved.html'):
            contexts.add(adapter.context)
            rendezvous.wait()
            week = request.url.split('/')[-2]
            assert request.headers['Cookie'] == f'week={week}'
            result._content = f'<a data-source="/app/modal/source.html?kalendar={week}">'.encode()
        elif '/app/modal/source.html' in request.url:
            week = request.url.split('=')[-1]
            assert request.headers['Cookie'] == f'week={week}'
            result._content = f'<a href="/export/ical.html?key={week}">'.encode()
        else:
            assert '/export/ical.html' in request.url
            assert request.headers['Cookie'] == 'week=' + request.url.split('=')[-1]
            result._content = b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n'
        return result

    size = len(tpu._tpu_contexts)
    with patch.object(requests.adapters.HTTPAdapter, 'send', offline):
        weeks = tpu._fetch_both_weeks(page, 5, None)
    assert len(weeks) == len(contexts) == 2
    assert len(tpu._tpu_contexts) == size
