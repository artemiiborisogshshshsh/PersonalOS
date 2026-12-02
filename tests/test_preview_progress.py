import threading
import json

import pytest
import requests

from services.invited_beta_runtime import DurablePolling, InvitedBot
from services.telegram_schedule_bot import message_transport


def update(update_id, chat_id='101', text='/weekly_preview'):
    return {'update_id': update_id, 'message': {
        'chat': {'id': chat_id, 'type': 'private'},
        'from': {'id': chat_id},
        'text': text,
    }}


@pytest.mark.parametrize('command', [
    '/weekly_preview', '/preparations', '/update_all', '/update_schedule',
    '/weekly_preview@calendar_bot', '/preparations@calendar_bot',
    '/update_all@calendar_bot', '/update_schedule@calendar_bot',
])
def test_preview_ack_precedes_handler_and_keeps_final_reply(tmp_path, command):
    order, sent = [], []

    class App:
        def handle_text(self, chat_id, text):
            order.append('handler')
            return {'text': 'FINAL PREVIEW', 'buttons': []}

    bot = InvitedBot('synthetic', tmp_path, lambda chat: None,
                     application_factory=lambda *args: App())
    bot.invites.set_access('101', True)

    def send_message(chat_id, text, buttons=None):
        cursor = bot.invites.directory(chat_id) / 'last_update.json'
        assert json.loads(cursor.read_text()) == 1
        sent.append(text)
        order.append('ack')

    bot.send_message = send_message
    result = bot.process_update(update(1, text=command))

    assert order == ['ack', 'handler']
    assert sent == [bot.PREVIEW_ACK]
    assert result == {'text': 'FINAL PREVIEW', 'buttons': []}


def test_durable_progress_overlaps_handler_and_precedes_final_reply(tmp_path, caplog):
    caplog.set_level('INFO', logger='services.preview_timing')
    entered, progress_started, release, final_sent, other_sent = (threading.Event() for _ in range(5))
    sent, transports = [], {}

    class App:
        def handle_text(self, chat_id, text):
            if chat_id == '101':
                assert progress_started.wait(5)
                transports['handler'] = (threading.get_ident(), message_transport.get())
                entered.set()
                return {'text': 'FINAL PREVIEW', 'buttons': []}
            return {'text': 'HELP', 'buttons': []}

    bot = InvitedBot('synthetic', tmp_path, lambda chat: None,
                     application_factory=lambda *args: App())
    bot.invites.set_access('101', True)
    bot.invites.set_access('202', True)

    def send_message(chat_id, text, buttons=None):
        sent.append((chat_id, text))
        if text == bot.PREVIEW_ACK:
            transports['progress'] = (threading.get_ident(), message_transport.get())
            with polling.condition:
                assert polling.state['entries'][0]['status'] == 'started'
            cursor = bot.invites.directory(chat_id) / 'last_update.json'
            assert json.loads(cursor.read_text()) == 7
            progress_started.set()
            assert release.wait(5)
        if text == 'FINAL PREVIEW':
            transports['final'] = (threading.get_ident(), message_transport.get())
            final_sent.set()
        if text == 'HELP':
            other_sent.set()

    bot.send_message = send_message
    polling = DurablePolling(bot, workers=2, max_pending=4)
    polling.start()
    try:
        spoofed = update(6)
        spoofed['message']['from']['id'] = '202'
        group = update(6)
        group['message']['chat']['type'] = 'group'
        assert polling.accept(spoofed) is False
        assert polling.accept(group) is False
        preview = update(7)
        assert polling.accept(preview)
        assert entered.wait(5)
        assert sent == [('101', bot.PREVIEW_ACK)]
        assert polling.accept(preview) is False
        assert polling.accept(update(8, chat_id='303')) is False
        assert polling.accept(update(9, chat_id='202', text='/help'))
        assert other_sent.wait(5)
        assert not final_sent.is_set()
    finally:
        release.set()
        polling.close()

    assert final_sent.is_set()
    assert sent == [('101', bot.PREVIEW_ACK), ('202', 'HELP'), ('101', 'FINAL PREVIEW')]
    assert transports['handler'][0] == transports['final'][0]
    assert transports['progress'][0] != transports['final'][0]
    assert transports['handler'][1] is not transports['progress'][1]
    assert transports['progress'][1] is transports['final'][1]
    assert all(isinstance(session, requests.Session) for _, session in transports.values())
    load = [record.getMessage() for record in caplog.records
            if record.getMessage().startswith('Telegram preview load')]
    assert load == ['Telegram preview load route=/weekly_preview queued_entries=0 other_active_workers=0']


def test_non_preview_command_and_duplicate_application_claim_do_not_ack(tmp_path):
    sent = []

    class App:
        def handle_text(self, chat_id, text):
            return {'text': 'HELP', 'buttons': []}

    bot = InvitedBot('synthetic', tmp_path, lambda chat: None,
                     application_factory=lambda *args: App())
    bot.invites.set_access('101', True)
    bot.send_message = lambda chat_id, text, buttons=None: sent.append(text)

    assert bot.process_update(update(3, text='/help'))['text'] == 'HELP'
    assert bot.process_update(update(3, text='/weekly_preview')) is None
    assert sent == []


def test_preview_connection_is_only_used_for_the_current_update(tmp_path):
    sent = []

    class App:
        def handle_text(self, chat_id, text):
            return {'text': text}

    bot = InvitedBot('synthetic', tmp_path, lambda chat: None,
                     application_factory=lambda *args: App())
    for chat_id in ('101', '202'):
        bot.invites.set_access(chat_id, True)
    bot.send_message = lambda chat, text, buttons=None: sent.append((chat, text, message_transport.get()))
    polling = DurablePolling(bot, workers=1)
    assert polling.accept(update(1, chat_id='101'))
    assert polling.accept(update(2, chat_id='202', text='/help'))
    polling.start()
    polling.close()

    assert [(chat, text) for chat, text, _ in sent] == [
        ('101', bot.PREVIEW_ACK), ('101', '/weekly_preview'), ('202', '/help'),
    ]
    assert sent[0][2] is sent[1][2]
    assert sent[1][2] is not sent[2][2]


@pytest.mark.parametrize('error', [requests.ConnectionError, RuntimeError])
def test_failed_progress_delivery_does_not_prevent_final_preview(tmp_path, error):
    handled = []
    transports = {}

    class App:
        def handle_text(self, chat_id, text):
            handled.append(text)
            transports['handler'] = message_transport.get()
            return {'text': 'FINAL PREVIEW', 'buttons': []}

    bot = InvitedBot('synthetic', tmp_path, lambda chat: None,
                     application_factory=lambda *args: App())
    bot.invites.set_access('101', True)

    sent = []

    def send_message(chat_id, text, buttons=None):
        if text == bot.PREVIEW_ACK:
            transports['progress'] = message_transport.get()
            raise error('synthetic Telegram failure')
        transports['final'] = message_transport.get()
        sent.append(text)

    bot.send_message = send_message
    polling = DurablePolling(bot, workers=1, max_pending=4)
    assert polling.accept(update(4))
    polling.start()
    polling.close()

    assert handled == ['/weekly_preview']
    assert sent == ['FINAL PREVIEW']
    assert transports['progress'] is not transports['final']
    assert transports['handler'] is transports['final']
    assert not (bot.invites.directory('101') / 'interrupted_update.json').exists()
