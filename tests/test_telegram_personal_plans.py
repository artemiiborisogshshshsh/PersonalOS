from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from services.invited_beta_runtime import InvitedBot
from services.telegram_personal_plans import parse_personal_plan
from services.telegram_voice_transcription import ENDPOINT, transcribe_voice
from tests.test_closed_beta_runtime import Calendar, NOW, application, onboard
from tests.test_invited_beta import envelope


class PersonalCalendar(Calendar):
    def __init__(self):
        super().__init__()
        self.calendars['primary'] = 'Основной'

    def get_event_by_id(self, calendar_id, event_id, *, strict):
        assert calendar_id == 'primary' and strict
        return self.remote.get((calendar_id, event_id))

    def insert_personal_plan(self, event_id, title, start, end):
        assert ('primary', event_id) not in self.remote
        self.writes.append(event_id)
        self.remote['primary', event_id] = {
            'id': event_id, 'summary': title, 'start': {'dateTime': start.isoformat()},
            'end': {'dateTime': end.isoformat()},
        }
        if self.fail_insert_after_write:
            raise RuntimeError('response lost after insert')


def button_for(reply, action):
    return next(b['callback_data'] for row in reply['buttons'] for b in row
                if b['callback_data'].startswith('personal:' + action + ':'))


def save_button(reply):
    return button_for(reply, 'save')


@pytest.mark.parametrize('phrase, hour, minute, length', [
    ('Тренировка завтра в 18:30 на 45 минут', 18, 30, 45),
    ('Тренировка завтра в восемнадцать тридцать на сорок пять минут', 18, 30, 45),
    ('Завтра в шесть вечера, Тренировка на полчаса.', 18, 0, 30),
    ('Добавь личное событие: Тренировка 23 сентября в 18 на час', 18, 0, 60),
    ('Тренировка 23.09.2026 в 18:30', 18, 30, 60),
])
def test_text_and_spoken_dates(phrase, hour, minute, length):
    plan = parse_personal_plan(phrase, NOW, ZoneInfo('Asia/Tomsk'))
    assert plan.title == 'Тренировка'
    assert plan.start == NOW.replace(day=23, hour=hour, minute=minute)
    assert plan.end - plan.start == timedelta(minutes=length)


@pytest.mark.parametrize('phrase', [
    'Тренировка завтра', 'Тренировка завтра в 25:99', 'Тренировка 31.02 в 18',
    'Тренировка сегодня в 8', 'Тренировка завтра в 18 на 0 минут',
    'Тренировка завтра в 18 и встреча послезавтра в 20',
])
def test_no_guessed_date_or_time(phrase):
    with pytest.raises(ValueError):
        parse_personal_plan(phrase, NOW, ZoneInfo('Asia/Tomsk'))


def test_menu_confirm_checks_ownership_and_retries_same_google_event(tmp_path):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    app.handle_callback('101', 'personal:new')
    draft = app.handle_text('101', 'Тренировка завтра в 18:30 на 45 минут')
    token = save_button(draft)
    assert '23.09.2026 18:30–19:15' in draft['text']
    assert not calendar.writes
    assert app.handle_callback('202', token) is None
    calendar.fail_insert_after_write = True
    assert 'не подтвердил' in app.handle_callback('101', token)['text']
    assert 'записано' in app.handle_callback('101', token)['text']
    assert len(calendar.writes) == 1
    assert 'устарел' in app.handle_callback('101', token)['text']
    assert len(calendar.writes) == 1


def test_calendar_conflict_blocks_write_and_old_confirmation(tmp_path):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    token = save_button(app.handle_text('101', 'Добавь личный план Тренировка завтра в 18'))
    when = NOW.replace(day=23, hour=18)
    calendar.calendars['Personal University Schedule'] = 'Учёба'
    calendar.remote['Personal University Schedule', 'lesson'] = {
        'id': 'lesson', 'summary': 'Пара',
        'start': {'dateTime': when.isoformat()},
        'end': {'dateTime': (when + timedelta(hours=1)).isoformat()},
        'description': 'Стабильный ID личного события: synthetic',
    }
    assert 'Пара' in app.handle_callback('101', token)['text']
    assert not calendar.writes
    app.handle_callback('101', 'main:open')
    assert 'устарел' in app.handle_callback('101', token)['text']
    assert not calendar.writes


def test_voice_route_requires_opt_in_and_never_writes_without_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv('Groq_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    calendar = PersonalCalendar()
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: calendar,
                     lambda directory, chat, adapter: application(directory, adapter))
    bot.invites.set_access('101', True)
    audio = {'file_id': 'audio1', 'duration': 21}
    stt = Mock(return_value='Завтра в шесть вечера, тренировка на 45 минут.')
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice', stt)

    def send_voice(seq, payload=audio):
        update = envelope(seq, '101', '')
        update['message']['voice'] = payload
        return bot.process_update(update)

    assert 'Ввести голосом' in send_voice(1)['text']
    stt.assert_not_called()
    entry = bot.process_update(envelope(2, '101', '', data='personal:voice'))
    assert 'Groq' in entry['text']
    assert '60 секунд' in send_voice(3, {**audio, 'duration': 61})['text']
    stt.assert_not_called()
    transcript = send_voice(4)
    assert 'Распознано:' in transcript['text']
    assert not calendar.writes and bot.applications['101'][1].personal_plans.pending is None
    accept = button_for(transcript, 'transcript_accept')
    draft = bot.process_update(envelope(5, '101', '', data=accept))
    assert '18:00–18:45' in draft['text']
    assert not calendar.writes
    assert 'устарела' in bot.process_update(envelope(6, '101', '', data=accept))['text']
    assert 'записано' in bot.process_update(envelope(7, '101', '', data=save_button(draft)))['text']
    assert len(calendar.writes) == 1


def test_audio_provider_uses_russian_ogg_and_never_sends_user_identifiers(monkeypatch):
    meta = Mock(status_code=200)
    meta.json.return_value = {'ok': True, 'result': {'file_path': 'voice/file_1.oga'}}
    stream = Mock(status_code=200)
    stream.iter_content.return_value = iter([b'OggS  OpusHead  test'])
    download = Mock()
    download.__enter__ = Mock(return_value=stream)
    download.__exit__ = Mock(return_value=None)
    monkeypatch.setattr('services.telegram_voice_transcription.requests.get',
                        Mock(side_effect=[meta, download]))
    provider = Mock(status_code=200)
    provider.json.return_value = {'text': 'Тренировка завтра в 18'}
    post = Mock(return_value=provider)
    monkeypatch.setattr('services.telegram_voice_transcription.requests.post', post)
    assert transcribe_voice('https://api.telegram.org/botmock', {'file_id': 'test', 'duration': 20},
                            'mock-key') == 'Тренировка завтра в 18'
    assert post.call_args.args == (ENDPOINT,)
    args = post.call_args.kwargs
    assert args['files']['file'] == ('voice.ogg', b'OggS  OpusHead  test', 'audio/ogg')
    assert args['data']['model'] == 'whisper-large-v3-turbo'
    assert args['data']['language'] == 'ru'
    assert args['allow_redirects'] is False


def test_homework_phrase_moves_existing_preparation_and_keeps_materials(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import setup, prepare_homework, operation, remote_for

    app, calendar, _, _ = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    lesson = app.learning.store.get_lesson(lesson_id)
    before = deepcopy(operation(app).published_plan['rows'])
    original = next(b for b in operation(app).blocks if b.id.startswith('learning-prep:'))
    writes = list(calendar.writes)
    first = app.handle_text('101', 'Буду делать ДЗ по ОС')
    assert 'Нашёл ДЗ: ОС' in first['text']
    assert calendar.writes == writes
    draft = app.handle_text('101', '24 сентября в 18:30')
    assert 'сохранённому ДЗ: ОС' in draft['text']
    assert calendar.writes == writes
    callback = next(b['callback_data'] for row in draft['buttons'] for b in row
                    if b['callback_data'].startswith('personal:hw_save:'))
    assert 'стоит в Google Calendar' in app.handle_callback('101', callback)['text']
    after = operation(app)
    blocks = [b for b in after.blocks if b.source_event_id == lesson['source_personal_id']
              and b.id.startswith('learning-prep:')]
    assert len(blocks) == 1 and blocks[0].start == NOW.replace(day=24, hour=18, minute=30)
    assert original.id not in after.published_plan['rows']
    assert 'Номера 15–20' in remote_for(app, calendar, blocks[0].id)['description']
    assert app.learning.store.get_lesson(lesson_id)['materials'] == lesson['materials']
    assert all(row == after.published_plan['rows'][uid] for uid, row in before.items() if uid != original.id)
    assert not app.natural_text.proposals.application_service.snapshot()['tasks']
    assert all(cid != 'primary' for cid, _ in calendar.remote)


def test_unknown_homework_never_creates_a_personal_event(tmp_path):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    reply = app.handle_text('101', 'Буду делать ДЗ по математике завтра в 18')
    assert 'Не нашёл сохранённого' in reply['text']
    assert app.personal_plans.pending is None and not calendar.writes


def test_pinned_homework_conflict_leaves_calendar_and_journal_untouched(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import setup, prepare_homework, operation

    app, calendar, _, _ = setup(tmp_path)
    prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    before = deepcopy(calendar.remote)
    writes = list(calendar.writes)
    draft = app.handle_text('101', 'Буду делать ДЗ по ОС 25 сентября в 10')
    callback = next(b['callback_data'] for row in draft['buttons'] for b in row
                    if b['callback_data'].startswith('personal:hw_save:'))
    response = app.handle_callback('101', callback)
    assert 'не хватает свободного времени' in response['text']
    assert calendar.remote == before and calendar.writes == writes
    assert not operation(app).pending_plan_update


def test_voice_math_homework_uses_saved_lesson_and_asks_which_when_ambiguous(tmp_path, monkeypatch):
    from tests.test_learning_lifecycle import event, seed

    monkeypatch.setenv('Groq_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    calendar = PersonalCalendar()
    app = application(tmp_path / 'state', calendar)
    seed(app.learning.store, [event('math1', 'Математика (ПР)', day=24),
                              event('math2', 'Математика (ПР)', day=25)])
    for lesson in app.learning.store.lessons():
        app.learning.store.add_material(lesson['id'], 'Сохранённое задание')
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: calendar,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice',
                        Mock(return_value='Буду делать ДЗ по математике.'))
    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    update = envelope(2, '101', '')
    update['message']['voice'] = {'file_id': 'audio1', 'duration': 9}
    transcript = bot.process_update(update)
    response = bot.process_update(envelope(3, '101', '', data=button_for(transcript, 'transcript_accept')))
    assert 'Какое сохранённое ДЗ' in response['text']
    picks = [b for row in response['buttons'] for b in row if b['callback_data'].startswith('personal:hw_pick:')]
    assert len(picks) == 2 and all('Математика' in b['text'] for b in picks)
    selected = bot.process_update(envelope(4, '101', '', data=picks[1]['callback_data']))
    assert 'Когда начать' in selected['text']
    assert app.personal_plans.pending is None and not calendar.writes
    assert all(len(row['materials']) == 1 for row in app.learning.store.lessons())


@pytest.mark.parametrize('recognized_time, outcome', [
    ('6.30', 'ambiguous'), ('6:30', 'ambiguous'), ('06:30', 'draft'),
    ('6.30 утра', 'draft'), ('18.30', 'draft'), ('6.99', 'invalid'), ('6.3', 'invalid'),
])
def test_selected_homework_voice_clarifies_ambiguous_time_and_keeps_saved_lesson(
        tmp_path, monkeypatch, recognized_time, outcome):
    from tests.test_learning_lifecycle import event, seed

    monkeypatch.setenv('Groq_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    calendar = PersonalCalendar()
    app = application(tmp_path / 'state', calendar)
    seed(app.learning.store, [event('math1', 'Математика (ПР)', day=24),
                              event('math2', 'Математика (ПР)', day=25)])
    for row in app.learning.store.lessons():
        app.learning.store.add_material(row['id'], 'Сохранённое задание')
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: calendar,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice',
                        Mock(return_value='Буду делать ДЗ по математике.'))
    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    lookup = envelope(2, '101', '')
    lookup['message']['voice'] = {'file_id': 'audio0', 'duration': 9}
    lookup_transcript = bot.process_update(lookup)
    choices = bot.process_update(envelope(3, '101', '', data=button_for(lookup_transcript, 'transcript_accept')))
    pick = next(b['callback_data'] for row in choices['buttons'] for b in row
                if b['callback_data'].startswith('personal:hw_pick:'))
    selected = bot.process_update(envelope(4, '101', '', data=pick))
    assert 'Когда начать' in selected['text']
    lesson_id, lesson_revision = app.personal_plans.homework_selected
    lesson = app.learning.store.get_lesson(lesson_id)
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice',
                        Mock(return_value=f'Добавь подготовку ДЗ по физике завтра в {recognized_time}'))
    update = envelope(5, '101', '')
    update['message']['voice'] = {'file_id': 'audio1', 'duration': 9}
    transcript = bot.process_update(update)
    clarification = bot.process_update(envelope(6, '101', '', data=button_for(transcript, 'transcript_accept')))
    assert app.personal_plans.homework_selected == (lesson['id'], lesson_revision)
    if outcome == 'ambiguous':
        assert '06:30 или 18:30' in clarification['text']
        assert 'Завтра в 06:30' in clarification['text']
        assert any(b['callback_data'] == 'personal:hw_voice'
                   for row in clarification['buttons'] for b in row)
        assert app.personal_plans.homework_pending is None and app.personal_plans.pending is None
        assert not calendar.writes
    elif outcome == 'draft':
        assert 'Подготовка к сохранённому ДЗ' in clarification['text']
        assert app.personal_plans.homework_pending[1:3] == (lesson['id'], lesson_revision)
        assert not calendar.writes
        if recognized_time == '6.30 утра':
            assert '06:30' in clarification['text']
        return
    else:
        assert app.personal_plans.homework_pending is None and app.personal_plans.pending is None
        assert any(prompt in clarification['text'] for prompt in ('Проверь дату и время', 'Когда начать?'))
        assert not calendar.writes
        return

    draft = bot.process_update(envelope(7, '101', 'Завтра в 18:30'))
    assert 'Подготовка к сохранённому ДЗ' in draft['text']
    assert '18:30' in draft['text']
    pending = app.personal_plans.homework_pending
    assert pending[1:3] == (lesson['id'], lesson_revision)
    assert not calendar.writes


def test_voice_disabled_until_free_tier_is_confirmed(tmp_path, monkeypatch):
    monkeypatch.setenv('Groq_API_KEY', 'mock-key')
    monkeypatch.delenv('PERSONAL_OS_GROQ_FREE_TIER', raising=False)
    app = application(tmp_path / 'state')
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: app.adapter,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    transcribe = Mock()
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice', transcribe)
    opened = bot.process_update(envelope(1, '101', '', data='personal:new'))
    assert not any(b['callback_data'] == 'personal:voice' for row in opened['buttons'] for b in row)
    update = envelope(2, '101', '')
    update['message']['voice'] = {'file_id': 'audio1', 'duration': 12}
    assert 'недоступен' in bot.process_update(update)['text']
    transcribe.assert_not_called()
    assert not (app.directory / 'personal_plan_voice_quota.json').exists()


def test_groq_rate_limit_falls_back_to_text_without_retry(tmp_path, monkeypatch):
    from services.telegram_voice_transcription import VoiceQuotaExhausted

    monkeypatch.delenv('Groq_API_KEY', raising=False)
    monkeypatch.setenv('GROQ_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    app = application(tmp_path / 'state')
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: app.adapter,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    transcribe = Mock(side_effect=VoiceQuotaExhausted)
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice', transcribe)
    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    update = envelope(2, '101', '')
    update['message']['voice'] = {'file_id': 'audio1', 'duration': 12}
    assert 'добавить план текстом' in bot.process_update(update)['text']
    transcribe.assert_called_once()
    assert transcribe.call_args.args[-1] == 'mock-key'
    assert app.personal_plans.pending is None


@pytest.mark.parametrize('failure_kind, reply_fragment, stage, status', [
    ('telegram', 'временно недоступен', 'telegram_metadata', None),
    ('metadata_json', 'временно недоступен', 'telegram_metadata', '200'),
    ('download_stream', 'временно недоступен', 'telegram_download', '200'),
    ('groq', 'временно недоступен', 'groq_response', '503'),
    ('groq_forbidden', 'временно недоступен', 'groq_response', '403'),
    ('groq_network', 'Groq отклонил подключение', 'groq_response', '403'),
    ('invalid', 'аудио', 'audio_validation', None),
    ('rate', 'исчерпан', 'groq_response', '429'),
])
def test_voice_failures_do_not_charge_quota_and_logs_are_sanitized(
        tmp_path, monkeypatch, caplog, failure_kind, reply_fragment, stage, status):
    import logging
    import requests

    monkeypatch.setenv('GROQ_API_KEY', 'private-api-key-sentinel')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    app = application(tmp_path / 'state')
    bot = InvitedBot('private-telegram-token-sentinel', tmp_path / 'bot', lambda chat: app.adapter,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    quota_file = app.directory / 'personal_plan_voice_quota.json'
    metadata = Mock(status_code=200)
    metadata.json.return_value = {'ok': True, 'result': {'file_path': 'voice/a.oga'}}
    stream = Mock(status_code=200)
    stream.iter_content.return_value = iter([b'OggS  OpusHead  private-audio-sentinel'])
    if failure_kind == 'invalid':
        stream.iter_content.return_value = iter([b'not an ogg private-audio-sentinel'])
    if failure_kind == 'download_stream':
        stream.iter_content.side_effect = requests.ConnectionError('private-stream-body-sentinel')
    download = Mock()
    download.__enter__ = Mock(return_value=stream)
    download.__exit__ = Mock(return_value=None)
    if failure_kind == 'telegram':
        get = Mock(side_effect=requests.ConnectionError('private-url-sentinel private-body-sentinel'))
    elif failure_kind == 'metadata_json':
        metadata.json.side_effect = ValueError('private-metadata-body-sentinel')
        get = Mock(return_value=metadata)
    else:
        get = Mock(side_effect=[metadata, download])
    monkeypatch.setattr('services.telegram_voice_transcription.requests.get', get)
    post = Mock()
    if failure_kind in {'groq', 'rate'}:
        response = Mock(status_code=429 if failure_kind == 'rate' else 503)
        response.json.side_effect = ValueError('private-response-body-sentinel')
        post.return_value = response
    if failure_kind == 'groq_forbidden':
        response = requests.Response()
        response.status_code = 403
        response._content = b'{"error":{"code":"unsupported_country_region_territory", "message":"private-response-body-sentinel"}}'
        post.return_value = response
    if failure_kind == 'groq_network':
        response = requests.Response()
        response.status_code = 403
        response._content = b'{"message":"Access denied. Please check your network settings."}'
        post.return_value = response
    monkeypatch.setattr('services.telegram_voice_transcription.requests.post', post)
    caplog.set_level(logging.WARNING)
    first = envelope(2, '101', '')
    first['message']['voice'] = {'file_id': 'private-file-id-sentinel', 'duration': 10}
    assert reply_fragment in bot.process_update(first)['text']
    assert not quota_file.exists()
    log_text = caplog.text
    assert stage in log_text
    if status:
        assert status in log_text
    if failure_kind == 'groq_forbidden':
        assert 'HTTP 403; reason unsupported_region' in log_text
    if failure_kind == 'groq_network':
        assert 'HTTP 403; reason network_access' in log_text
        assert 'Please check your network settings' not in log_text
    if failure_kind in {'telegram', 'metadata_json', 'download_stream', 'invalid'}:
        post.assert_not_called()
    for secret in ('private-api-key-sentinel', 'private-telegram-token-sentinel',
                   'private-url-sentinel', 'private-body-sentinel', 'private-response-body-sentinel',
                   'private-metadata-body-sentinel', 'private-stream-body-sentinel',
                   'private-audio-sentinel', 'private-file-id-sentinel'):
        assert secret not in log_text

    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice',
                        Mock(return_value='Тренировка завтра в 18'))
    second = envelope(3, '101', '')
    second['message']['voice'] = {'file_id': 'audio2', 'duration': 10}
    assert 'Распознано:' in bot.process_update(second)['text']
    import json
    assert json.loads(quota_file.read_text())['count'] == 1


def test_voice_transcript_edit_uses_corrected_text_only(tmp_path, monkeypatch):
    monkeypatch.setenv('GROQ_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    calendar = PersonalCalendar()
    app = application(tmp_path / 'state', calendar)
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: calendar,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice',
                        Mock(return_value='Удали встречу завтра в 18:30'))
    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    voice_message = envelope(2, '101', '')
    voice_message['message']['voice'] = {'file_id': 'voice', 'duration': 10}
    transcript = bot.process_update(voice_message)
    unsupported = bot.process_update(envelope(
        3, '101', '', data=button_for(transcript, 'transcript_accept')))
    assert 'выполнить нельзя' in unsupported['text']
    assert not calendar.writes and app.personal_plans.pending is None

    voice_message = envelope(4, '101', '')
    voice_message['message']['voice'] = {'file_id': 'next-voice', 'duration': 10}
    transcript = bot.process_update(voice_message)
    accept = button_for(transcript, 'transcript_accept')
    edit = button_for(transcript, 'transcript_edit')
    assert 'исправленный текст' in bot.process_update(envelope(5, '101', '', data=edit))['text']
    assert 'устарела' in bot.process_update(envelope(6, '101', '', data=accept))['text']
    corrected = bot.process_update(envelope(7, '101', 'Тренировка завтра в 20:00 на 40 минут'))
    assert '20:00–20:40' in corrected['text']
    assert not calendar.writes
    bot.process_update(envelope(8, '101', '', data=save_button(corrected)))
    assert len(calendar.writes) == 1
    assert next(iter(calendar.remote.values()))['summary'] == 'Тренировка'


def test_text_moves_and_resizes_the_same_existing_homework_preparation(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import operation, prepare_homework, setup

    app, calendar, _, factory = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    lesson = app.learning.store.get_lesson(lesson_id)
    block = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    rows = deepcopy(operation(app).published_plan['rows'])
    original = rows[block.id]
    writes = list(calendar.writes)

    move = app.handle_text('101', 'Перенеси подготовку по ОС на 24 сентября в 18:30')
    assert '18:30–19:30' in move['text']
    assert calendar.writes == writes
    callback = button_for(move, 'hw_save')
    assert 'стоит в Google Calendar' in app.handle_callback('101', callback)['text']
    assert 'устарел' in app.handle_callback('101', callback)['text']
    assert len(calendar.writes) == len(writes) + 1
    assert operation(app).published_plan['rows'][block.id]['event_id'] == original['event_id']

    resize = app.handle_text('101', 'Измени длительность подготовки по ОС на 45 минут')
    assert '18:30–19:15' in resize['text']
    assert app.learning.store.get_lesson(lesson_id)['duration_minutes'] == 60
    callback = button_for(resize, 'hw_save')
    assert 'стоит в Google Calendar' in app.handle_callback('101', callback)['text']
    assert 'устарел' in app.handle_callback('101', callback)['text']
    assert len(calendar.writes) == len(writes) + 2
    changed = operation(app).published_plan['rows']
    assert changed.keys() == rows.keys()
    assert changed[block.id]['event_id'] == original['event_id']
    assert 'Номера 15–20' in changed[block.id]['data']['description']
    assert 'Оставшееся время: 45 мин.' in changed[block.id]['data']['description']
    assert {uid: row for uid, row in changed.items() if uid != block.id} == {
        uid: row for uid, row in rows.items() if uid != block.id}
    saved = app.learning.store.get_lesson(lesson_id)
    assert saved['duration_minutes'] == saved['remaining_minutes'] == 45
    assert saved['materials'] == lesson['materials']

    restarted = factory(tmp_path)
    restarted.now = app.now
    assert restarted.sync_learning() == ''
    assert len(calendar.writes) == len(writes) + 2
    assert operation(restarted).published_plan['rows'] == changed


def test_resize_foreign_commitment_refuses_to_change_estimate(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import operation, prepare_homework, setup

    app, calendar, _, _ = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    block = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    calendar.calendars['personal'] = 'Личное'
    calendar.remote[('personal', 'meeting')] = {
        'id': 'meeting', 'summary': 'Занято',
        'start': {'dateTime': block.end.isoformat()},
        'end': {'dateTime': (block.end + timedelta(minutes=30)).isoformat()},
    }
    original = deepcopy(calendar.remote)
    before = list(calendar.writes)
    preview = app.handle_text('101', 'Измени длительность подготовки по ОС на 75 минут')
    response = app.handle_callback('101', button_for(preview, 'hw_save'))
    assert 'не хватает свободного времени' in response['text']
    assert app.learning.store.get_lesson(lesson_id)['duration_minutes'] == 60
    assert calendar.remote == original and calendar.writes == before
    assert not operation(app).pending_plan_update


def test_pinned_homework_preview_matches_explicit_forty_seven_minutes(tmp_path):
    from tests.test_learning_calendar import operation, prepare_homework, remote_for, setup

    app, calendar, _, _ = setup(tmp_path)
    prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    resize = app.handle_text('101', 'Измени длительность подготовки по ОС на 47 минут')
    assert 'стоит в Google Calendar' in app.handle_callback('101', button_for(resize, 'hw_save'))['text']
    writes = list(calendar.writes)

    preview = app.handle_text('101', 'Буду делать ДЗ по ОС 24 сентября в 18:30 на 47 минут')
    assert '18:30' in preview['text'] and '19:17' in preview['text']
    assert calendar.writes == writes
    token = button_for(preview, 'hw_save')
    assert 'стоит в Google Calendar' in app.handle_callback('101', token)['text']
    writes_after = list(calendar.writes)
    assert 'устарел' in app.handle_callback('101', token)['text'] and calendar.writes == writes_after
    block, = [block for block in operation(app).blocks if block.id.startswith('learning-prep:')]
    remote = remote_for(app, calendar, block.id)
    start = NOW.replace(day=24, hour=18, minute=30)
    assert datetime.fromisoformat(remote['start']['dateTime']) == start
    assert datetime.fromisoformat(remote['end']['dateTime']) == start + timedelta(minutes=47)


def test_duration_only_edit_keeps_off_grid_start_after_exact_replan(tmp_path):
    from tests.test_learning_calendar import add_personal_meeting, operation, prepare_homework, remote_for, setup

    app, calendar, _, _ = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=24, hour=15, minute=30))
    initial = app.handle_text('101', 'Измени длительность подготовки по ОС на 47 минут')
    assert 'стоит в Google Calendar' in app.handle_callback('101', button_for(initial, 'hw_save'))['text']
    block, = [block for block in operation(app).blocks if block.id.startswith('learning-prep:')]
    add_personal_meeting(calendar, block.start - timedelta(minutes=2), block.start + timedelta(minutes=17))
    app.learning.store.add_material(lesson_id, 'Тема: процессы', kind='note')
    assert 'обновлён' in app.sync_learning()
    shifted, = [block for block in operation(app).blocks if block.id.startswith('learning-prep:')]
    assert shifted.start.minute % 5 == 2 and shifted.minutes == 47
    event_id = remote_for(app, calendar, shifted.id)['id']
    writes = list(calendar.writes)

    preview = app.handle_text('101', 'Измени длительность подготовки по ОС на 46 минут')
    assert '13:17–14:03 · 46 мин.' in preview['text']
    assert calendar.writes == writes
    assert 'стоит в Google Calendar' in app.handle_callback('101', button_for(preview, 'hw_save'))['text']
    new = remote_for(app, calendar, shifted.id)
    assert new['id'] == event_id and datetime.fromisoformat(new['start']['dateTime']) == shifted.start
    assert datetime.fromisoformat(new['end']['dateTime']) == shifted.start + timedelta(minutes=46)
    assert len(calendar.writes) == len(writes) + 1


def test_stale_preparation_preview_does_not_retarget_other_event(tmp_path):
    from tests.test_learning_calendar import prepare_homework, setup

    app, calendar, _, _ = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    preview = app.handle_text('101', 'Перенеси подготовку по ОС на 24 сентября в 18:30')
    callback = button_for(preview, 'hw_save')
    app.learning.store.set_homework_duration(lesson_id, 55)
    before = list(calendar.writes)
    assert 'устарел' in app.handle_callback('101', callback)['text']
    assert calendar.writes == before


@pytest.mark.parametrize('change, reason', [
    ('revision', 'ДЗ или его срок изменились'),
    ('underway', 'Исходное время подготовки уже наступило'),
])
@pytest.mark.parametrize('phrase', [
    'Измени длительность подготовки по ОС на 45 минут',
    'Перенеси подготовку по ОС на 24 сентября в 18:30',
])
def test_homework_edit_does_not_retry_stale_write(tmp_path, monkeypatch, change, reason, phrase):
    from copy import deepcopy
    from services.published_plan_updates import PlanConflict
    from tests.test_learning_calendar import operation, prepare_homework, setup
    from tests.test_published_plan_updates import ProcessCrash

    app, calendar, _, factory = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    block = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    remote = deepcopy(calendar.remote)
    writes = list(calendar.writes)
    update = calendar._update_event

    def interrupt(*args, **kwargs):
        raise ProcessCrash

    monkeypatch.setattr(calendar, '_update_event', interrupt)
    preview = app.handle_text('101', phrase)
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', button_for(preview, 'hw_save'))
    journal = operation(app).pending_plan_update
    assert journal['homework_edit']['block_id'] == block.id
    assert block.id in journal['attempted']
    assert calendar.writes == writes

    monkeypatch.setattr(calendar, '_update_event', update)
    if change == 'revision':
        app.learning.store.set_homework_duration(lesson_id, 55)
    restarted = factory(tmp_path)
    if change == 'underway':
        restarted.now = lambda: block.start + timedelta(minutes=1)
    with pytest.raises(PlanConflict, match=reason):
        restarted.sync_learning()
    assert calendar.remote == remote and calendar.writes == writes
    assert operation(restarted).pending_plan_update == journal
    assert restarted.learning.store.get_lesson(lesson_id)['duration_minutes'] == (
        55 if change == 'revision' else 60)


@pytest.mark.parametrize('change', [None, 'revision', 'underway'])
def test_resize_resumes_after_provider_wrote_but_before_local_receipt(tmp_path, monkeypatch, change):
    from tests.test_learning_calendar import operation, prepare_homework, setup
    from tests.test_published_plan_updates import ProcessCrash

    app, calendar, _, factory = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    block = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    event_id = operation(app).published_plan['rows'][block.id]['event_id']
    writes = len(calendar.writes)
    update = calendar._update_event

    def interrupt(*args, **kwargs):
        update(*args, **kwargs)
        raise ProcessCrash

    monkeypatch.setattr(calendar, '_update_event', interrupt)
    preview = app.handle_text('101', 'Измени длительность подготовки по ОС на 45 минут')
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', button_for(preview, 'hw_save'))
    assert len(calendar.writes) == writes + 1
    assert operation(app).pending_plan_update.get('homework_edit')
    assert app.learning.store.get_lesson(lesson_id)['duration_minutes'] == 60

    monkeypatch.setattr(calendar, '_update_event', update)
    if change == 'revision':
        app.learning.store.set_homework_duration(lesson_id, 55)
    restarted = factory(tmp_path)
    if change == 'underway':
        restarted.now = lambda: block.start + timedelta(minutes=1)
    assert 'обновлён' in restarted.sync_learning()
    assert not operation(restarted).pending_plan_update
    assert restarted.learning.store.get_lesson(lesson_id)['duration_minutes'] == (
        55 if change == 'revision' else 45)
    assert operation(restarted).published_plan['rows'][block.id]['event_id'] == event_id
    if change is None:
        assert restarted.sync_learning() == ''
    assert len(calendar.writes) == writes + 1


def test_homework_move_keeps_elapsed_duration_across_clock_change(tmp_path):
    from dataclasses import replace
    from tests.test_learning_calendar import operation, prepare_homework, remote_for, setup

    app, calendar, _, _ = setup(tmp_path)
    prepare_homework(app, deadline=NOW.replace(year=2027, month=3, day=26, hour=20))
    block = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    settings = app.profile.load()
    settings.profile = replace(settings.profile, timezone='Asia/Jerusalem', planning_horizon_weeks=28)
    settings.sleep_start = '05:00'
    settings.sleep_end = settings.weekend_sleep_end = '10:00'
    app.profile.save(settings)
    writes = len(calendar.writes)

    preview = app.handle_text('101', 'Перенеси подготовку по ОС на 26.03.2027 в 01:30 на 60 минут')
    assert '01:30–03:30 · 60 мин.' in preview['text']
    assert len(calendar.writes) == writes
    response = app.handle_callback('101', button_for(preview, 'hw_save'))
    assert 'стоит в Google Calendar' in response['text'], response

    event = remote_for(app, calendar, block.id)
    start = datetime.fromisoformat(event['start']['dateTime'])
    end = datetime.fromisoformat(event['end']['dateTime'])
    assert (start.hour, end.hour) == (1, 3)
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=1)
    assert len(calendar.writes) == writes + 1


def test_preparation_text_asks_which_saved_lesson_before_preview(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import operation, prepare_homework, setup

    app, calendar, _, _ = setup(tmp_path)
    first_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    second = next(row for row in app.learning.store.lessons() if row['id'] != first_id)
    app.learning.store.add_material(second['id'], 'Второе ДЗ', due_at=NOW.replace(day=27, hour=20))
    assert 'обновлён' in app.sync_learning()
    before = deepcopy(operation(app).published_plan['rows'])
    writes = list(calendar.writes)
    choice = app.handle_text('101', 'Перенеси подготовку по ОС 26 сентября в 18:30')
    assert 'Подготовку к какому ДЗ' in choice['text']
    picks = [button['callback_data'] for row in choice['buttons'] for button in row
             if button['callback_data'].startswith('personal:hw_pick:')]
    assert len(picks) == 2 and calendar.writes == writes
    preview = app.handle_callback('101', picks[1])
    assert '18:30–19:30' in preview['text'] and calendar.writes == writes
    assert 'стоит в Google Calendar' in app.handle_callback('101', button_for(preview, 'hw_save'))['text']
    after = operation(app).published_plan['rows']
    changed = [uid for uid in before if before[uid] != after[uid]]
    assert len(changed) == 1
    assert after[changed[0]]['data']['system_source_event_id'] == second['source_personal_id']


def test_correcting_preparation_keeps_selected_homework_and_replaces_approval(tmp_path):
    from copy import deepcopy
    from tests.test_learning_calendar import operation, prepare_homework, setup

    app, calendar, _, _ = setup(tmp_path)
    first_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    second = next(row for row in app.learning.store.lessons() if row['id'] != first_id)
    app.learning.store.add_material(second['id'], 'Второе ДЗ', due_at=NOW.replace(day=27, hour=20))
    assert 'обновлён' in app.sync_learning()
    saved = deepcopy(operation(app).published_plan['rows'])
    writes = list(calendar.writes)

    choices = app.handle_text('101', 'Перенеси подготовку по ОС на 26 сентября в 18:30 на 45 минут')
    picks = [button['callback_data'] for row in choices['buttons'] for button in row
             if button['callback_data'].startswith('personal:hw_pick:')]
    initial = app.handle_callback('101', picks[1])
    assert '18:30–19:15' in initial['text']
    initial_token = button_for(initial, 'hw_save')
    prompt = app.handle_callback('101', button_for(initial, 'hw_edit'))
    assert '25.09' in prompt['text']
    assert 'устарел' in app.handle_callback('101', initial_token)['text']

    unrelated = app.handle_text('101', 'Встреча завтра в 20:00 на 30 минут')
    assert 'Личный план:' not in unrelated['text']
    assert not any(b['callback_data'].startswith('personal:save:') for row in unrelated['buttons'] for b in row)
    other_subject = app.handle_text('101', 'Подготовка по математике 26 сентября в 19:30')
    assert 'Укажи новое время или длительность' in other_subject['text']
    corrected = app.handle_text('101', 'Подготовка 26 сентября в 19:30')
    assert '26.09 19:30–20:15 · 45 мин.' in corrected['text']
    assert '25.09' in corrected['text']
    corrected_token = button_for(corrected, 'hw_save')
    assert corrected_token != initial_token and calendar.writes == writes
    assert operation(app).published_plan['rows'] == saved
    assert 'стоит в Google Calendar' in app.handle_callback('101', corrected_token)['text']
    assert 'устарел' in app.handle_callback('101', corrected_token)['text']

    changed = operation(app).published_plan['rows']
    altered, = [uid for uid in saved if changed[uid] != saved[uid]]
    assert changed[altered]['data']['system_source_event_id'] == second['source_personal_id']
    assert changed[altered]['event_id'] == saved[altered]['event_id']
    assert len(calendar.writes) == len(writes) + 1 and changed.keys() == saved.keys()


@pytest.mark.parametrize('accept_original', [False, True])
def test_voice_correction_can_cancel_and_fresh_confirmation_preserves_calendar_edit(tmp_path, monkeypatch,
                                                                                    accept_original):
    from copy import deepcopy
    from tests.test_learning_calendar import operation, prepare_homework, remote_for, setup
    from tests.test_published_plan_deletions import exact_pairs_reader

    app, calendar, _, _ = setup(tmp_path / 'state')
    prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    bot = InvitedBot('mock-token', tmp_path / 'bot', lambda chat: calendar,
                     lambda directory, chat, adapter: app)
    bot.invites.set_access('101', True)
    monkeypatch.setenv('GROQ_API_KEY', 'mock-key')
    monkeypatch.setenv('PERSONAL_OS_GROQ_FREE_TIER', '1')
    spoken_time = '19.30' if accept_original else '6.30'
    transcribe = Mock(return_value=f'Перенеси подготовку по ОС завтра в {spoken_time}')
    monkeypatch.setattr('services.invited_beta_runtime.transcribe_voice', transcribe)
    exact = Mock(side_effect=exact_pairs_reader(calendar))
    monkeypatch.setattr(calendar, 'get_event_pairs', exact, raising=False)
    saved = deepcopy(operation(app).published_plan['rows'])
    writes = list(calendar.writes)

    bot.process_update(envelope(1, '101', '', data='personal:voice'))
    voice = envelope(2, '101', '')
    voice['message']['voice'] = {'file_id': 'synthetic-voice', 'duration': 10}
    transcript = bot.process_update(voice)
    assert spoken_time in transcript['text']
    if accept_original:
        accept = button_for(transcript, 'transcript_accept')
        proposal = bot.process_update(envelope(4, '101', '', data=accept))
        assert '19:30–20:30' in proposal['text']
    else:
        edit = button_for(transcript, 'transcript_edit')
        assert 'исправленный текст' in bot.process_update(envelope(3, '101', '', data=edit))['text']
        proposal = bot.process_update(envelope(4, '101', 'Перенеси подготовку по ОС завтра в 18:30'))
        assert '18:30–19:30' in proposal['text']
    correct = bot.process_update(envelope(5, '101', '', data=button_for(proposal, 'hw_edit')))
    correction = '45 минут' if accept_original else 'Подготовка завтра в 19:30 на 45 минут'
    resized = bot.process_update(envelope(6, '101', correction))
    assert '19:30–20:15' in resized['text']
    cancel_prompt = bot.process_update(envelope(7, '101', '', data=button_for(resized, 'hw_edit')))
    cancel = bot.process_update(envelope(8, '101', '', data=button_for(cancel_prompt, 'hw_cancel')))
    assert 'отменено' in cancel['text']
    for update_id, card in [(9, proposal), (10, resized)]:
        assert 'устарел' in bot.process_update(envelope(update_id, '101', '', data=button_for(card, 'hw_save')))['text']
    assert 'исправ' in correct['text'].casefold()
    assert calendar.writes == writes and operation(app).published_plan['rows'] == saved
    exact.assert_not_called()

    preview = bot.process_update(envelope(11, '101', 'Перенеси подготовку по ОС завтра в 19:30'))
    target = next(block for block in operation(app).blocks if block.id.startswith('learning-prep:'))
    remote_for(app, calendar, target.id).update(summary='Изменено вручную', etag='manual-edit')
    remote_after_edit = deepcopy(calendar.remote)
    response = bot.process_update(envelope(12, '101', '', data=button_for(preview, 'hw_save')))
    assert '/review_calendar' in response['text']
    exact.assert_called()
    assert exact.call_args.args[1][target.id] == saved[target.id]['event_id']
    assert calendar.writes == writes and calendar.remote == remote_after_edit
    assert operation(app).published_plan['rows'] == saved and not operation(app).pending_plan_update


def test_resize_recovery_after_estimate_commit_does_not_bump_revision_twice(tmp_path, monkeypatch):
    from tests.test_learning_calendar import operation, prepare_homework, setup
    from tests.test_published_plan_updates import ProcessCrash

    app, calendar, _, factory = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    revision = app.learning.store.get_lesson(lesson_id)['revision']
    writes = len(calendar.writes)
    save = app.operations.save

    def interrupt_on_receipt(candidate):
        if candidate.published_plan and not candidate.pending_plan_update:
            raise ProcessCrash
        return save(candidate)

    monkeypatch.setattr(app.operations, 'save', interrupt_on_receipt)
    preview = app.handle_text('101', 'Измени длительность подготовки по ОС на 45 минут')
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', button_for(preview, 'hw_save'))
    assert app.learning.store.get_lesson(lesson_id)['revision'] == revision + 1
    assert operation(app).pending_plan_update.get('homework_edit')
    restarted = factory(tmp_path)
    assert 'обновлён' in restarted.sync_learning()
    assert restarted.learning.store.get_lesson(lesson_id)['revision'] == revision + 1
    assert restarted.sync_learning() == ''
    assert len(calendar.writes) == writes + 1
