"""Offline checks for the Telegram preview transport lifetime."""

import json
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
import requests

from services.invited_beta_runtime import InvitedBot
from tests.test_preview_progress import update


def test_preview_reuses_bot_pool_only_after_getme(tmp_path, monkeypatch):
    bot = InvitedBot('synthetic', tmp_path, lambda _: None, application_factory=lambda *a:
                     SimpleNamespace(handle_text=lambda *_: {'text': 'READY'}))
    for chat in ('101', '202'):
        bot.invites.set_access(chat, True)
    bot.release_delivery_stopped = True
    previews, polls, closed = [], [], []
    progress = Event()
    close = requests.adapters.HTTPAdapter.close

    def close_adapter(adapter):
        closed.append(adapter)
        close(adapter)

    def send(session, request, **kwargs):
        adapter = session.get_adapter(request.url)
        if request.url.partition('?')[0].endswith('/getUpdates'):
            assert adapter is not bot._preview_adapter
            polls.append(session)
            if len(polls) > 1:
                assert progress.wait(5)
                raise KeyboardInterrupt
            result = [update(1, '101'), update(2, '202')]
        else:
            assert adapter is bot._preview_adapter
            assert adapter not in closed
            assert adapter.max_retries.total == 0
            assert session.get_adapter('https://api.telegram.org/botOTHER/sendMessage') is not adapter
            if request.url.endswith('/getMe'):
                assert not previews
                result = {'username': 'SyntheticBot'}
            else:
                assert request.url.endswith('/sendMessage')
                payload = json.loads(request.body)
                if payload['text'] == 'READY' and payload['chat_id'] == '202':
                    progress.set()
                result = {'message_id': 9}
            if not previews or session is not previews[-1][0]:
                assert 'Cookie' not in request.headers and 'X-Local' not in request.headers
                session.cookies.set('example', 'private')
                session.headers['X-Local'] = 'private'
            previews.append((session, adapter))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'ok': True, 'result': result})

    monkeypatch.setattr(requests.Session, 'send', send)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'close', close_adapter)
    with pytest.raises(KeyboardInterrupt):
        bot.run_forever(workers=1, max_pending=2)

    identity, ack1, final1, ack2, final2 = (item[0] for item in previews)
    assert ack1 is final1 and ack2 is final2
    assert len({identity, ack1, ack2, polls[0]}) == 4
    assert polls[0] is polls[1]
    pool, = {item[1] for item in previews}
    assert closed.count(pool) == 1
    assert bot._preview_adapter is None
    assert bot.bot_username() == 'SyntheticBot'


def test_startup_error_closes_only_this_bots_pool(tmp_path, monkeypatch):
    bot = InvitedBot('synthetic', tmp_path, lambda _: None)
    other = InvitedBot('different', tmp_path, lambda _: None)
    closed = []

    def interrupted(*, workers, max_pending):
        with bot._preview_session() as first, bot._preview_session() as second, other._preview_session() as third:
            assert first is not second
            assert first.get_adapter(bot.base_url + '/getMe') is second.get_adapter(bot.base_url + '/sendMessage')
            assert third.get_adapter(other.base_url + '/sendMessage') is not bot._preview_adapter
            monkeypatch.setattr(bot._preview_adapter, 'close', lambda: closed.append(True))
        assert not closed
        raise RuntimeError('startup')

    monkeypatch.setattr(bot, '_run_polling', interrupted)
    with pytest.raises(RuntimeError, match='startup'):
        bot.run_forever()
    assert bot._preview_adapter is None
    assert closed == [True]


def test_concurrent_progress_shares_pool_but_isolates_session_state(tmp_path, monkeypatch):
    bot = InvitedBot('synthetic', tmp_path, lambda _: None, bot_identity_provider=lambda: None,
                     application_factory=lambda *a: SimpleNamespace(handle_text=lambda *_: {'text': 'READY'}))
    bot.release_delivery_stopped = True
    for chat in ('101', '202'):
        bot.invites.set_access(chat, True)
    batch = [update(1, '101'), update(2, '202')]
    overlap = Barrier(2, timeout=5)
    progress, plans = {}, {}

    def send(session, request, **kwargs):
        if request.method == 'GET':
            if not batch:
                raise KeyboardInterrupt
            result = batch.copy()
            batch.clear()
        else:
            payload = json.loads(request.body)
            chat = payload['chat_id']
            if payload['text'] == bot.PREVIEW_ACK:
                session.headers['X-Local'] = chat
                session.cookies.set('owner', chat)
                overlap.wait()
                progress[chat] = session, session.get_adapter(request.url)
            elif payload['text'] == 'READY':
                plans[chat] = session, request.headers.get('X-Local'), request.headers.get('Cookie')
            result = {'message_id': 9}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'ok': True, 'result': result})

    monkeypatch.setattr(requests.Session, 'send', send)
    with pytest.raises(KeyboardInterrupt):
        bot.run_forever(workers=2, max_pending=2)
    assert progress['101'][0] is not progress['202'][0]
    assert progress['101'][1] is progress['202'][1]
    for chat in ('101', '202'):
        assert plans[chat] == (progress[chat][0], chat, 'owner=' + chat)
