"""Update 1 acceptance through the active transport and synthetic providers."""
from copy import deepcopy
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest
from httplib2 import Response

from adapters.google_calendar_adapter import CalendarReadRequest, GoogleCalendarAdapter, CalendarReadUnavailable
from services.closed_beta_runtime import ClosedBetaApplication, PilotSource
from services.invited_beta_runtime import InvitedBot
from services.image_schedule import ImageScheduleError, ImageScheduleReader
from services.natural_text_application import PerUserNaturalCommandExecutor
from tests.test_closed_beta_runtime import Calendar, ICS, NOW, confirmation, application
from tests.test_image_schedule import image_preview
from tests.test_invited_beta import envelope, onboard
from tests.test_published_plan_updates import setup as published_setup, move
from tests.test_published_plan_updates import ProcessCrash


def test_invited_text_tasks_confirm_restart_isolation_and_preview(tmp_path, monkeypatch):
    calendars = {'101': Calendar(), '202': Calendar()}
    def fetch(url, path, **kwargs):
        path.write_bytes(ICS)
    factory = partial(ClosedBetaApplication, enable_plan_updates=True, now=lambda: NOW,
                      source_factory=lambda store: PilotSource(store, fetcher=fetch))
    def make_bot():
        bot = InvitedBot('synthetic', tmp_path, calendars.__getitem__, factory)
        monkeypatch.setattr(bot, 'send_message', Mock())
        return bot
    bot = make_bot()
    for chat in calendars:
        bot.invites.set_access(chat, True)
        onboard(bot, chat)
    preview = bot.process_update(envelope(101, text='Добавь задачу купить учебник'))
    assert 'Создать задачу: купить учебник' in preview['text']
    first_app = bot.applications['101'][1]
    executor = PerUserNaturalCommandExecutor(first_app.directory / 'natural_commands.json')
    assert executor.snapshot()['tasks'] == []
    button = confirmation(preview)
    assert 'уже не актуально' in bot.process_update(envelope(101, '202', data=button))['text']
    bot = make_bot()
    assert '/tasks' in bot.process_update(envelope(102, data=button))['text']
    assert len(executor.snapshot()['tasks']) == 1
    assert bot.process_update(envelope(102, data=button)) is None
    assert 'уже не актуально' in bot.process_update(envelope(103, data=button))['text']
    assert 'купить учебник' in bot.process_update(envelope(104, text='Покажи мои задачи'))['text']
    assert 'Пока пусто' in bot.process_update(envelope(102, '202', text='/tasks'))['text']
    assert 'не поддерживаются' in bot.process_update(envelope(105, text='Перенеси встречу завтра'))['text']
    plan = bot.process_update(envelope(106, text='Покажи план!'))
    assert plan['buttons'] and 'Calendar' in plan['text']
    bot.send_message.assert_called_once_with('101', bot.PREVIEW_ACK)
    assert all(not calendar.writes for calendar in calendars.values())


def test_unknown_text_keeps_previous_task_proposal(tmp_path):
    app, calendar, _, _ = published_setup(tmp_path)
    old = app.handle_text('101', 'Создай задачу купить учебник')
    assert 'предложение сохранено' in app.handle_text('101', 'непонятный запрос')['text']
    assert 'выполнено' in app.handle_callback('101', confirmation(old))['text']
    assert len(PerUserNaturalCommandExecutor(app.directory / 'natural_commands.json').snapshot()['tasks']) == 1


def test_image_correction_is_inert_and_replaces_old_confirmation(tmp_path):
    app = application(tmp_path)
    app.handle_callback('101', 'ob:timezone:Asia/Tomsk')
    preview = image_preview(app)
    edit = next(button['callback_data'] for row in preview['buttons'] for button in row
                if button['callback_data'].startswith('img:edit:'))
    assert app.handle_callback('202', edit) is None
    assert 'через |' in app.handle_callback('101', edit)['text']
    assert 'не применено' in app.handle_text('101', '1 | Физика | неверно | неверно |')['text']
    corrected = app.handle_text('101', '1 | Физика | 25.09.2026 12:00 | 25.09.2026 13:30 | Ауд. 5')
    assert 'Физика' in corrected['text'] and '25.09.2026 12:00' in corrected['text']
    assert not app.image_path.exists() and app.adapter.writes == []
    assert 'устарело' in app.handle_callback('101', confirmation(preview))['text']
    assert app.image_pending is not None
    assert 'добавлено' in app.handle_callback('101', confirmation(corrected))['text']
    state = app.source.state_store.load(app.account.id)
    events = app._source_events(state.sources[state.active_source_id])
    assert len(events) == 1 and events[0].summary == 'Физика'
    assert events[0].dtstart.day == 25 and app.adapter.writes == []


def test_image_correction_cannot_outlive_original_preview(tmp_path):
    from datetime import timedelta
    app = application(tmp_path)
    app.handle_callback('101', 'ob:timezone:Asia/Tomsk')
    preview = image_preview(app)
    app.handle_callback('101', preview['buttons'][-1][0]['callback_data'])
    app.now = lambda: NOW + timedelta(minutes=11)
    assert 'устарело' in app.handle_text('101', '1 | Физика | 25.09.2026 12:00 | 25.09.2026 13:30 |')['text']
    assert not app.image_path.exists()


def test_cancelling_image_correction_returns_to_normal_text_routing(tmp_path):
    app = application(tmp_path)
    app.handle_callback('101', 'ob:timezone:Asia/Tomsk')
    preview = image_preview(app)
    app.handle_callback('101', preview['buttons'][-1][0]['callback_data'])
    app.handle_callback('101', preview['buttons'][0][1]['callback_data'])
    assert app.image_editing is False
    assert 'устарело' not in app.handle_text('101', 'обычный текст')['text']


class BatchService:
    def __init__(self):
        self._http = Mock()
        self.batches = 0
        self.fault = None
        self.pages = {}
        self.round_trips = []

    def events(self):
        return self

    def list(self, **kwargs):
        if 'iCalUID' in kwargs:
            return ('uid', kwargs['iCalUID'])
        token = kwargs.get('pageToken')
        def execute():
            self.round_trips.append([('page', token)])
            return self.pages[token]
        return SimpleNamespace(key=('page', token), execute=execute)

    def get(self, **kwargs):
        return ('id', kwargs['eventId'])

    def new_batch_http_request(self):
        service = self
        class Batch:
            def __init__(self):
                self.entries = []
            def add(self, request, *, request_id, callback):
                self.entries.append((getattr(request, 'key', request), request_id, callback))
            def execute(self):
                service.batches += 1
                assert len(self.entries) <= 100
                service.round_trips.append([key for key, _, _ in self.entries])
                for (kind, value), request_id, callback in reversed(self.entries):
                    error = None
                    if kind == 'page':
                        page = service.pages[value]
                        if isinstance(page, Exception):
                            callback(request_id, None, page)
                        elif page is not None:
                            callback(request_id, page, None)
                        continue
                    event = {'id': value, 'iCalUID': value}
                    result = {'items': [event]} if kind == 'uid' else event
                    if service.fault == 'contradictory_uid' and kind == 'uid':
                        event['iCalUID'] = 'other-uid'
                    if service.fault == 'duplicate' and kind == 'uid':
                        result = {'items': [event, event]}
                    if service.fault == 'pagination' and kind == 'uid':
                        result = {'items': [event], 'nextPageToken': 'more'}
                    if service.fault == 'missing_id' and kind == 'id':
                        error = HttpError(Response({'status': '404'}), b'secret')
                    if service.fault == 'denied' and kind == 'uid':
                        error = HttpError(Response({'status': '404'}), b'secret')
                    if service.fault == 'partial' and kind == 'id':
                        error = HttpError(Response({'status': '503'}), b'secret')
                    if service.fault in {'rate_once', 'rate_and_denied'}:
                        event['read_attempt'] = service.batches
                        if kind == 'id' and service.batches == 1:
                            error = HttpError(Response({'status': '403'}),
                                              b'{"error":{"errors":[{"reason":"userRateLimitExceeded"}]}}')
                        if service.fault == 'rate_and_denied' and kind == 'uid':
                            error = HttpError(Response({'status': '403'}),
                                              b'{"error":{"errors":[{"reason":"insufficientPermissions"}]}}')
                    if service.fault != 'lost_callback':
                        callback(request_id, result, error)
        return Batch()


def test_calendar_batches_60_identity_pairs_into_two_http_roundtrips():
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    identities = {f'event-{index}': f'event-{index}' for index in range(60)}
    pairs = adapter.get_event_pairs('calendar', identities)
    assert len(pairs) == 60 and adapter.service.batches == 2
    assert all(uid_read == id_read for uid_read, id_read in pairs.values())


@pytest.mark.parametrize('fault', ['duplicate', 'pagination', 'denied', 'partial', 'lost_callback'])
def test_batch_read_rejects_ambiguous_or_partial_results(fault, monkeypatch):
    from services.sync_retry import retry_read
    monkeypatch.setattr('adapters.google_calendar_adapter.retry_read',
                        lambda action, **kwargs: retry_read(action, sleep=lambda _: None, **kwargs))
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = fault
    with pytest.raises((RuntimeError, HttpError, KeyError)):
        adapter.get_event_pairs('calendar', {'uid': 'id'})


def test_batch_missing_id_needs_successful_collection_probe():
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = 'missing_id'
    assert adapter.get_event_pairs('calendar', {'uid': 'id'})['uid'][1] is None
    adapter.service.fault = 'denied'
    with pytest.raises(CalendarReadUnavailable):
        adapter.get_event_pairs('calendar', {'uid': 'id'})


def test_archive_batch_rejects_contradictory_uid_instead_of_reported_absence():
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = 'contradictory_uid'
    assert adapter.get_event_pairs('calendar', {'uid': 'id'})['uid'][0] is None
    with pytest.raises(RuntimeError, match='несовпадающий UID'):
        adapter.get_event_pairs('calendar', {'uid': 'id'}, require_matching_uid=True)


def test_archive_batch_leaves_quota_failure_for_manual_retry():
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = 'rate_once'
    with pytest.raises(HttpError):
        adapter.get_event_pairs('calendar', {'uid': 'id'}, require_matching_uid=True, retry_transient=False)
    assert adapter.service.batches == 1
    adapter.service._http.close.assert_not_called()


def test_batch_quota_retry_refreshes_successful_reads_too(monkeypatch):
    from services.sync_retry import retry_read
    sleeps = []
    monkeypatch.setattr('adapters.google_calendar_adapter.retry_read',
                        lambda action, **kwargs: retry_read(action, sleep=sleeps.append,
                                                           jitter=lambda: 1, **kwargs))
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = 'rate_once'
    uid, saved_id = adapter.get_event_pairs('calendar', {'uid': 'id'})['uid']
    assert adapter.service.batches == 2
    assert sleeps == [1.0]
    assert uid['read_attempt'] == saved_id['read_attempt'] == 2
    adapter.service._http.close.assert_called_once()


def test_batch_permission_denial_wins_over_quota_without_retry(monkeypatch):
    from services.sync_retry import retry_read
    sleeps = []
    monkeypatch.setattr('adapters.google_calendar_adapter.retry_read',
                        lambda action, **kwargs: retry_read(action, sleep=sleeps.append, **kwargs))
    adapter = GoogleCalendarAdapter()
    adapter.service = BatchService()
    adapter.service.fault = 'rate_and_denied'
    with pytest.raises(HttpError) as failure:
        adapter.get_event_pairs('calendar', {'uid': 'id'})
    assert b'insufficientPermissions' in failure.value.content
    assert adapter.service.batches == 1 and sleeps == []


def test_published_apply_uses_fresh_batches_and_still_detects_manual_edits(tmp_path, monkeypatch):
    app, calendar, content, _ = published_setup(tmp_path)
    calls = []
    def read_pairs(calendar_id, identities):
        calls.append(dict(identities))
        rows = {event['iCalUID']: event for (cal, _), event in calendar.remote.items() if cal == calendar_id}
        return {uid: (deepcopy(rows.get(uid)), deepcopy(calendar.remote.get((calendar_id, event_id))))
                for uid, event_id in identities.items()}
    monkeypatch.setattr(calendar, 'get_event_pairs', read_pairs, raising=False)
    move(content)
    preview = app.handle_text('101', '/weekly_preview')
    writes = list(calendar.writes)
    event = next(iter(calendar.remote.values()))
    event['summary'] = 'Manual edit'
    assert 'Ручное изменение' in app.handle_callback('101', confirmation(preview))['text']
    assert calendar.writes == writes and calls


@pytest.mark.parametrize('crash', [False, True])
def test_batched_apply_and_restart_keep_ids_without_duplicate_writes(tmp_path, monkeypatch, crash):
    app, calendar, content, factory = published_setup(tmp_path)
    calls = []
    def read_pairs(calendar_id, identities):
        calls.append(dict(identities))
        rows = {event['iCalUID']: event for (cal, _), event in calendar.remote.items() if cal == calendar_id}
        return {uid: (deepcopy(rows.get(uid)), deepcopy(calendar.remote.get((calendar_id, event_id))))
                for uid, event_id in identities.items()}
    monkeypatch.setattr(calendar, 'get_event_pairs', read_pairs, raising=False)
    old_ids = set(calendar.remote)
    move(content)
    preview = app.handle_text('101', '/weekly_preview')
    if crash:
        calendar.crash_after_write = True
        with pytest.raises(ProcessCrash):
            app.handle_callback('101', confirmation(preview))
        app = factory(tmp_path, '101', calendar)
        preview = app.handle_text('101', '/weekly_preview')
    assert 'обновлён и проверен' in app.handle_callback('101', confirmation(preview))['text']
    assert set(calendar.remote) == old_ids
    assert calendar.update_count == 2  # Class + preparation, exactly once each.
    writes = list(calendar.writes)
    assert 'повторных записей нет' in app.handle_text('101', '/weekly_preview')['text']
    assert calendar.writes == writes and len(calls) >= 5


@pytest.mark.parametrize('fault', ['id_mismatch', 'etag_mismatch', 'ownership'])
def test_batch_identity_validation_is_as_strict_as_individual_reads(tmp_path, monkeypatch, fault):
    app, calendar, content, _ = published_setup(tmp_path)
    def read_pairs(calendar_id, identities):
        rows = {event['iCalUID']: event for (cal, _), event in calendar.remote.items() if cal == calendar_id}
        result = {uid: (deepcopy(rows.get(uid)), deepcopy(calendar.remote.get((calendar_id, event_id))))
                  for uid, event_id in identities.items()}
        first = next(iter(result.values()))[1]
        if fault == 'id_mismatch':
            first['id'] = 'different'
        elif fault == 'etag_mismatch':
            first['etag'] = 'different'
        else:
            first['extendedProperties'] = {}
        return result
    monkeypatch.setattr(calendar, 'get_event_pairs', read_pairs, raising=False)
    writes = list(calendar.writes)
    move(content)
    assert not app.handle_text('101', '/weekly_preview')['buttons']
    assert calendar.writes == writes


@pytest.mark.parametrize('status, expected', [(402, 'Платные'), (404, 'бесплатная модель'), (413, 'меньший фрагмент')])
def test_photo_failures_explain_operator_or_user_action(monkeypatch, status, expected):
    response = Mock(status_code=status)
    response.json.return_value = {'error': {'message': 'secret provider body'}}
    monkeypatch.setattr('services.image_schedule.requests.post', Mock(return_value=response))
    with pytest.raises(ImageScheduleError, match=expected) as caught:
        ImageScheduleReader(api_key='synthetic').extract(b'\xff\xd8\xffimage', '', now=NOW, timezone='Asia/Tomsk')
    assert 'secret' not in str(caught.value)


def test_calendar_limit_during_apply_returns_actionable_hint_without_secrets(tmp_path):
    app, calendar, content, _ = published_setup(tmp_path)
    move(content)
    preview = app.handle_text('101', '/weekly_preview')
    before = list(calendar.writes)
    def fail(*args, **kwargs):
        raise HttpError(Response({'status': '429'}), b'secret provider body')
    calendar.list_visible_calendars = fail
    result = app.handle_callback('101', confirmation(preview))
    assert 'Подожди несколько минут' in result['text']
    assert 'secret' not in result['text'] and calendar.writes == before


def test_initial_publication_timeout_explains_partial_state(tmp_path):
    import requests
    from tests.test_closed_beta_runtime import onboard as onboard_app
    app = application(tmp_path)
    onboard_app(app)
    preview = app.handle_text('101', '/weekly_preview')
    def fail(*args, **kwargs):
        raise requests.Timeout('secret provider body')
    app.adapter._get_or_create_calendar = fail
    result = app.handle_callback('101', confirmation(preview))
    assert 'часть событий могла сохраниться' in result['text']
    assert 'не ответил вовремя' in result['text'] and 'secret' not in result['text']


def test_preview_collection_uses_exact_reads_only_for_unproven_rows(monkeypatch):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    one = {'id': 'id1', 'iCalUID': 'uid1', 'status': 'confirmed'}
    recurring = {'id': 'id2', 'iCalUID': 'uid2', 'status': 'confirmed', 'recurrence': ['RRULE:FREQ=WEEKLY']}
    duplicate = {'id': 'id3', 'iCalUID': 'uid1', 'status': 'confirmed'}
    execute = adapter.service.events.return_value.list.return_value.execute
    execute.side_effect = [
        {'items': [one], 'nextPageToken': 'page2'},
        {'items': [recurring]},
        {'items': [one, duplicate]},
    ]
    exact = Mock(side_effect=[{'uid2': (recurring, recurring)}, RuntimeError('duplicate UID')])
    monkeypatch.setattr(adapter, 'get_event_pairs', exact)
    assert adapter.get_preview_event_pairs('cal', {'uid1': 'id1', 'uid2': 'id2'}) == {
        'uid1': (one, one), 'uid2': (recurring, recurring),
    }
    exact.assert_called_once_with('cal', {'uid2': 'id2'})
    assert execute.call_count == 2
    with pytest.raises(RuntimeError, match='duplicate UID'):
        adapter.get_preview_event_pairs('cal', {'uid1': 'id1'})


@pytest.mark.parametrize(('ordinary_count', 'archived_count'), [(0, 40), (30, 20), (1, 50)])
def test_preview_batches_known_exact_reads_and_only_scans_for_ordinary_rows(ordinary_count, archived_count):
    adapter = GoogleCalendarAdapter()
    service = adapter.service = BatchService()
    archived = {f'archived-{i}': f'saved-{i}' for i in range(archived_count)}
    ordinary = {f'active-{i}': f'active-{i}' for i in range(ordinary_count)}
    active_rows = {uid: {'iCalUID': uid, 'id': ident, 'status': 'confirmed'} for uid, ident in ordinary.items()}
    service.pages[None] = {'items': [*active_rows.values(),
        {'iCalUID': 'archived-0', 'id': 'saved-0', 'status': 'confirmed'}]}
    service.fault = 'missing_id'
    pairs = adapter.get_preview_event_pairs('cal', {**ordinary, **archived, 'new': None}, exact_uids=archived)
    assert all(pairs[uid] == (row, row) for uid, row in active_rows.items())
    assert all(pairs[uid] == ({'iCalUID': uid, 'id': uid}, None) for uid in [*archived, 'new'])
    expected = [('uid', 'new')] + [('uid', uid) for uid in archived] + [('id', ident) for ident in archived.values()]
    if ordinary:
        expected.append(('page', None))
    assert len(service.round_trips) == (3 if archived_count == 50 else 1)
    assert sorted(key for trip in service.round_trips for key in trip) == sorted(expected)


@pytest.mark.parametrize('missing_callback', [False, True])
def test_mixed_preview_requires_the_collection_page_even_when_exact_reads_succeed(missing_callback):
    adapter = GoogleCalendarAdapter()
    service = adapter.service = BatchService()
    service.pages[None] = None if missing_callback else HttpError(Response({'status': '404'}), b'unavailable')
    with pytest.raises(KeyError if missing_callback else HttpError):
        adapter.get_preview_event_pairs('cal', {'ordinary': 'id', 'new': None})
    assert len(service.round_trips) == 1


@pytest.mark.parametrize('request_builder', [CalendarReadRequest, HttpRequest])
@pytest.mark.parametrize('recovers', [False, True])
def test_preview_retries_collection_get_only_once_per_attempt(monkeypatch, request_builder, recovers):
    from services.sync_retry import retry_read
    monkeypatch.setattr('adapters.google_calendar_adapter.retry_read',
                        lambda action, **kwargs: retry_read(action, sleep=lambda _: None, **kwargs))
    transport = Mock(spec=['request', 'close'])
    failed = (Response({'status': '503'}), b'{}')
    ok = (Response({'status': '200'}), b'{"items":[{"id":"id","iCalUID":"uid","status":"confirmed"}]}')
    transport.request.side_effect = [failed, ok] if recovers else [failed] * 101
    adapter = GoogleCalendarAdapter()
    adapter.service = build('calendar', 'v3', http=transport, requestBuilder=request_builder,
                            cache_discovery=False, static_discovery=True)
    if recovers:
        assert adapter.get_preview_event_pairs('cal', {'uid': 'id'})['uid'][0]['id'] == 'id'
    else:
        with pytest.raises(HttpError):
            adapter.get_preview_event_pairs('cal', {'uid': 'id'})
    assert transport.request.call_count == (2 if recovers else 10)


def test_preview_reuses_calendar_baseline_for_existing_rows(tmp_path, monkeypatch):
    app, calendar, content, _ = published_setup(tmp_path)
    baseline = next(iter(app.operations.load_all().values())).published_plan['rows']
    calls = []

    def read_pairs(calendar_id, identities):
        calls.append(dict(identities))
        rows = {event['iCalUID']: event for (cal, _), event in calendar.remote.items() if cal == calendar_id}
        return {uid: (deepcopy(rows.get(uid)), deepcopy(calendar.remote.get((calendar_id, event_id))))
                for uid, event_id in identities.items()}

    monkeypatch.setattr(calendar, 'get_event_pairs', read_pairs, raising=False)
    monkeypatch.setattr(calendar, 'get_preview_event_pairs',
                        lambda cal, identities, **_: read_pairs(cal, identities), raising=False)
    list_calendars = Mock(wraps=calendar.list_visible_calendars)
    list_events = Mock(wraps=calendar.list_events_in_calendar)
    monkeypatch.setattr(calendar, 'list_visible_calendars', list_calendars)
    monkeypatch.setattr(calendar, 'list_events_in_calendar', list_events)
    writes = list(calendar.writes)

    assert 'Изменений и повторных записей нет' in app.handle_text('101', '/weekly_preview')['text']
    list_calendars.assert_called_once_with()
    calls.clear()
    list_calendars.reset_mock()
    list_events.reset_mock()

    move(content)
    calendar.calendars['Личное'] = 'Личное'
    preview = app.handle_text('101', '/update_schedule')
    assert 'Обновление плана' in preview['text']
    list_calendars.assert_called_once_with()
    assert {call.args[0] for call in list_events.call_args_list} == set(calendar.calendars)
    assert len(calls) == 1 and calls[0].keys() == baseline.keys()
    assert calendar.writes == writes

    list_calendars.reset_mock()
    list_calendars.return_value = []
    result = app.handle_callback('101', confirmation(preview))
    assert 'Опубликованный календарь недоступен' in result['text']
    assert list_calendars.called and calendar.writes == writes
