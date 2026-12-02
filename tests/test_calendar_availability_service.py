from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from adapters.google_calendar_adapter import CalendarHttp, GoogleCalendarAdapter
from services.calendar_availability_service import CalendarAvailabilityService, CalendarBusyEvent
from services.update_all_workflow import UpdateAllBlocked


def _event(event_id, title, start, end, description=''):
    return {
        'id': event_id, 'summary': title, 'description': description,
        'start': {'dateTime': start}, 'end': {'dateTime': end},
    }


class AvailabilityPages:
    """Record transport round trips and serve individual events.list responses."""

    def __init__(self, read_page):
        self.read_page = read_page
        self.round_trips = []
        self.queries = []
        self._http = Mock()

    def events(self):
        return self

    def calendarList(self):
        return self

    def list(self, **query):
        self.queries.append(query)
        key = (query.get('calendarId'), 'full-empty' if query.get('showDeleted') else query.get('pageToken'))

        def execute():
            self.round_trips.append([key])
            return self.read_page(*key)

        return SimpleNamespace(key=key, execute=execute)

    def new_batch_http_request(self):
        entries = []

        def add(request, *, request_id, callback):
            entries.append((request.key, request_id, callback))

        def execute():
            self.round_trips.append([key for key, _, _ in entries])
            for key, request_id, callback in reversed(entries):
                try:
                    page = self.read_page(*key)
                except HttpError as error:
                    callback(request_id, None, error)
                else:
                    if page is not None:
                        callback(request_id, page, None)

        return SimpleNamespace(add=add, execute=execute)


def test_google_availability_batches_calendars_and_finishes_each_page():
    start, end = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 9, 8, tzinfo=timezone.utc)
    def event(name):
        return _event(name, name, '2026-09-03T10:00:00Z', '2026-09-03T11:00:00Z')
    pages = {('uni', None): {'items': [], 'nextPageToken': 'next'},
             ('uni', 'next'): {'items': [event('lecture')]},
             ('personal', None): {'items': [event('meeting')], 'nextPageToken': 'more'},
             ('personal', 'more'): {'items': [event('dinner')], 'nextPageToken': 'last'},
             ('personal', 'last'): {'items': []},
             ('misc', None): {'items': []}}
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, token: pages[(cal, token)])
    result = CalendarAvailabilityService(google).load(start, end, calendars=[
        {'id': key, 'summary': key} for key in ('uni', 'personal', 'misc')])
    assert [(row.calendar_id, row.event_id) for row in result] == [
        ('uni', 'lecture'), ('personal', 'meeting'), ('personal', 'dinner')]
    assert google.service.round_trips == [[('uni', None), ('personal', None), ('misc', None)],
                                          [('uni', 'next'), ('personal', 'more')], [('personal', 'last')]]
    for query in google.service.queries:
        assert query['singleEvents'] and query['orderBy'] == 'startTime' and query['maxResults'] == 2500
        assert (query['timeMin'], query['timeMax']) == (google._format_datetime(start), google._format_datetime(end))
        assert all(field in query['fields'] for field in (
            'nextPageToken', 'id', 'status', 'summary', 'description', 'start(dateTime)', 'end(dateTime)'))


@pytest.mark.parametrize('missing_callback', [False, True])
def test_incomplete_availability_fails_closed_after_a_partial_batch(missing_callback):
    def read(cal, token):
        if cal == 'personal':
            if missing_callback:
                return None
            raise HttpError(Response({'status': '404'}), b'private')
        return {'items': []}

    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)
    with pytest.raises(KeyError if missing_callback else HttpError):
        CalendarAvailabilityService(google).load(
            datetime(2026, 9, 1), datetime(2026, 9, 8), calendars=[{'id': 'work'}, {'id': 'personal'}])
    assert len(google.service.round_trips) == 1


def test_transient_availability_error_refreshes_the_whole_page_batch(monkeypatch, caplog):
    from services.preview_timing import measure_preview
    from services.sync_retry import retry_read

    reads = {'a': 0, 'b': 0}
    def read(cal, token):
        reads[cal] += 1
        if cal == 'b' and reads[cal] == 1:
            raise HttpError(Response({'status': '503'}), b'unavailable')
        return {'items': [{'id': f'{cal}-{reads[cal]}'}]}

    monkeypatch.setattr('adapters.google_calendar_adapter.retry_read',
                        lambda action, **kwargs: retry_read(action, sleep=lambda _: None, **kwargs))
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)
    with caplog.at_level('INFO'), measure_preview({'message': {'text': '/weekly_preview'}}):
        rows = google.list_availability_events(['a', 'b'], datetime(2026, 9, 1), datetime(2026, 9, 8))
    assert rows == {'a': [{'id': 'a-2'}], 'b': [{'id': 'b-2'}]}
    assert google.service.round_trips == [[('a', None), ('b', None)]] * 2
    google.service._http.close.assert_called_once()
    assert 'calls=2 members=4 client_retries=1' in caplog.text
    assert 'decoded_body_bytes=unknown items=3 errors=1' in caplog.text


def test_stable_preview_reads_current_calendar_list_and_busy_events_in_one_round_trip():
    calendars = [{'id': 'study', 'summary': 'Учёба'}, {'id': 'work', 'summary': 'Работа'}]
    pages = {(None, None): {'items': calendars}, ('study', None): {'items': []},
             ('work', None): {'items': [_event('meeting', 'Встреча', '2026-09-03T10:00:00Z',
                                             '2026-09-03T11:00:00Z')]}}
    start, end = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 9, 8, tzinfo=timezone.utc)
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, token: pages[(cal, token)])
    service = CalendarAvailabilityService(google)
    listed, first_pages = google.prefetch_preview_availability([], start, end)
    expected = service.load(start, end, calendars=listed, first_pages=first_pages)
    assert google.service.round_trips == [[(None, None)], [('study', None), ('work', None)]]
    assert google.service.queries[0]['fields'] == google.PREVIEW_CALENDAR_LIST_FIELDS

    google.service.round_trips.clear()
    listed, first_pages = google.prefetch_preview_availability(['study', 'work', 'study'], start, end)

    assert service.load(start, end, calendars=listed, first_pages=first_pages) == expected
    assert google.service.round_trips == [[(None, None), ('study', None), ('work', None)]]


@pytest.mark.parametrize(('proof', 'horizon', 'expected'), [
    ({}, {}, True),
    ({'items': [{'id': 'tombstone'}]}, {}, False),
    ({'nextPageToken': 'next'}, {}, False),
    ({'accessRole': 'reader'}, {}, None),
    ({}, {'items': [{'id': 'new'}]}, None),
])
def test_warm_preview_fuses_only_compatible_fresh_empty_collection_evidence(proof, horizon, expected):
    pages = {
        (None, None): {'items': [{'id': 'replacement', 'accessRole': 'owner'}]},
        ('replacement', None): {'accessRole': 'owner', **horizon},
        ('replacement', 'full-empty'): {'kind': 'calendar#events', 'accessRole': 'owner', **proof},
    }
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, token: pages[(cal, token)])
    _, first_pages = google.prefetch_preview_availability(
        ['replacement'], datetime(2026, 9, 1), datetime(2026, 9, 8), replacement_id='replacement')

    assert first_pages.replacement_empty is expected
    assert google.service.round_trips == [[(None, None), ('replacement', None), ('replacement', 'full-empty')]]
    assert google.service.queries[-1] == {
        'calendarId': 'replacement', 'maxResults': 1, 'showDeleted': True,
        'fields': 'kind,nextPageToken,items(id),accessRole',
    }


@pytest.mark.parametrize('status', [None, 403, 503])
def test_cold_replacement_probes_in_existing_event_batch_and_leaves_failed_proof_unknown(status):
    def read(cal, token):
        if cal is None:
            return {'items': [{'id': key, 'accessRole': 'owner'} for key in ('replacement', 'personal')]}
        if token == 'full-empty' and status:
            raise HttpError(Response({'status': str(status)}), b'{}')
        return {'kind': 'calendar#events', 'accessRole': 'owner', 'items': []}

    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)
    start, end = datetime(2026, 9, 1), datetime(2026, 9, 8)
    listed, first_pages = google.prefetch_preview_availability([], start, end, replacement_id='replacement')

    assert CalendarAvailabilityService(google).load(start, end, calendars=listed, first_pages=first_pages) == []
    assert first_pages.replacement_empty is (None if status else True)
    assert google.service.round_trips == [[(None, None)], [
        ('replacement', None), ('personal', None), ('replacement', 'full-empty'),
    ]]


def test_google_preview_telemetry_counts_decoded_bytes_without_credentials_or_urls(monkeypatch, caplog):
    from services.preview_timing import measure_google_read, measure_preview

    private = 'private-calendar-Н'.encode()
    monkeypatch.setattr('httplib2.Http.request', lambda self, uri: (Response({'status': '200'}), private))
    transport = CalendarHttp()
    with caplog.at_level('INFO'), measure_preview({'message': {'text': '/weekly_preview'}}):
        with measure_google_read('list', 1):
            transport.request('https://www.googleapis.com/calendar/v3/users/me/calendarList')
            transport.request('https://oauth2.googleapis.com/token')
            transport.request('https://www.googleapis.com/oauth2/v4/token')

    assert f'http_attempts=1 responses=1 decoded_body_bytes={len(private)}' in caplog.text
    assert 'private-calendar' not in caplog.text and 'googleapis.com' not in caplog.text


def test_preview_only_reuses_fresh_visible_calendars_and_skips_removed_errors():
    def read(cal, token):
        if cal == 'removed':
            raise HttpError(Response({'status': '403'}), b'{}')
        return pages[(cal, token)]

    pages = {(None, None): {'items': [{'id': 'study'}], 'nextPageToken': 'other'},
             (None, 'other'): {'items': [{'id': 'added'}]},
             ('study', None): {'items': [], 'nextPageToken': 'more'},
             ('study', 'more'): {'items': [_event('class', 'Пара', '2026-09-03T11:00:00Z',
                                                '2026-09-03T12:00:00Z')]},
             ('added', None): {'items': [_event('new', 'Встреча', '2026-09-03T10:00:00Z',
                                               '2026-09-03T11:00:00Z')]}}
    start, end = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 9, 8, tzinfo=timezone.utc)
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)

    listed, first_pages = google.prefetch_preview_availability(['study', 'removed'], start, end)
    events = CalendarAvailabilityService(google).load(start, end, calendars=listed, first_pages=first_pages)

    assert set(first_pages) == {'study'}
    assert [(event.calendar_id, event.event_id) for event in events] == [('study', 'class'), ('added', 'new')]
    assert google.service.round_trips == [[(None, None), ('study', None), ('removed', None)],
                                          [(None, 'other')], [('study', 'more'), ('added', None)]]


def test_preview_rechecks_event_page_when_calendar_list_reports_a_different_access_role():
    reads = iter([{'accessRole': 'writer', 'items': [{'id': 'private'}]},
                  {'accessRole': 'reader', 'items': [{'id': 'visible'}]}])
    start, end = datetime(2026, 9, 1), datetime(2026, 9, 8)
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, _: next(reads) if cal else {
        'items': [{'id': 'study', 'accessRole': 'reader'}]})

    listed, first_pages = google.prefetch_preview_availability(['study'], start, end)

    assert listed == [{'id': 'study', 'accessRole': 'reader'}] and first_pages == {}
    assert google.list_availability_events(['study'], start, end, first_pages=first_pages) == {
        'study': [{'id': 'visible'}]}
    assert google.service.round_trips == [[(None, None), ('study', None)], [('study', None)]]


def test_preview_batch_keeps_a_bounded_first_wave_without_omitting_any_calendar():
    ids = [f'calendar-{index}' for index in range(12)]
    start, end = datetime(2026, 9, 1), datetime(2026, 9, 8)
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, _: {'items': [{'id': cal}]} if cal else {
        'items': [{'id': calendar_id} for calendar_id in ids]})

    _, first_pages = google.prefetch_preview_availability(ids, start, end)

    assert google.list_availability_events(ids, start, end, first_pages=first_pages) == {
        calendar_id: [{'id': calendar_id}] for calendar_id in ids}
    assert google.service.round_trips == [[(None, None), *((cal, None) for cal in ids[:9])],
                                          [(cal, None) for cal in ids[9:]]]


@pytest.mark.parametrize('status', [401, 403, 404, 503])
def test_preview_applies_existing_access_and_retry_rules_to_required_event_pages(status):
    error = HttpError(Response({'status': str(status)}), b'{}')
    attempts = 0

    def read(cal, token):
        nonlocal attempts
        if cal is None:
            return {'items': [{'id': 'study'}]}
        attempts += 1
        if attempts == 1:
            raise error
        return {'items': []}

    start, end = datetime(2026, 9, 1), datetime(2026, 9, 8)
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)
    listed, first_pages = google.prefetch_preview_availability(['study'], start, end)

    if status == 503:
        assert CalendarAvailabilityService(google).load(start, end, calendars=listed, first_pages=first_pages) == []
        assert attempts == 2
    else:
        with pytest.raises(HttpError) as error_info:
            CalendarAvailabilityService(google).load(start, end, calendars=listed, first_pages=first_pages)
        assert error_info.value is error
        assert attempts == 1


@pytest.mark.parametrize('status', [401, 403, 413, 503])
def test_preview_batch_rejection_rechecks_calendar_list_only_for_recoverable_errors(status):
    start, end = datetime(2026, 9, 1), datetime(2026, 9, 8)
    google = GoogleCalendarAdapter()
    listed = [{'id': 'study'}]
    google.service = AvailabilityPages(lambda cal, token: {'items': listed})
    batch = google.service.new_batch_http_request()
    error = HttpError(Response({'status': str(status)}), b'{}')
    batch.execute = Mock(side_effect=error)
    google.service.new_batch_http_request = Mock(return_value=batch)

    if status in {401, 403}:
        with pytest.raises(HttpError) as error_info:
            google.prefetch_preview_availability(['study'], start, end)
        assert error_info.value is error
        assert google.service.round_trips == []
    else:
        assert google.prefetch_preview_availability(['study'], start, end) == (listed, {})
        assert google.service.round_trips == [[(None, None)]]


def test_telegram_previews_and_approval_load_fresh_availability_in_batches(tmp_path, monkeypatch, caplog):
    from services.preview_timing import measure_preview
    from tests.test_closed_beta_runtime import confirmation
    from tests.test_published_plan_updates import setup, move

    app, calendar, content, _ = setup(tmp_path)
    calendar.calendars.update({'work': 'work', 'personal': 'personal'})
    personal = []

    def read(cal, token):
        if cal is None:
            return {'items': calendar.list_visible_calendars()}
        events = personal if cal == 'personal' else [
            event for (calendar_id, _), event in calendar.remote.items() if calendar_id == cal]
        return {'items': events}

    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(read)
    monkeypatch.setattr(type(calendar), 'list_availability_events',
                        lambda self, *args, **kwargs: google.list_availability_events(*args, **kwargs), raising=False)
    monkeypatch.setattr(type(calendar), 'prefetch_preview_availability',
                        lambda self, *args: google.prefetch_preview_availability(*args), raising=False)
    writes = list(calendar.writes)
    app._last_calendar_list = None
    caplog.set_level('INFO', logger='services.preview_timing')
    with measure_preview({'message': {'text': '/weekly_preview'}}):
        assert 'Изменений и повторных записей нет' in app.handle_text('101', '/weekly_preview')['text']
    assert google.service.round_trips == [[(None, None)], [(cal, None) for cal in calendar.calendars]]
    assert 'Preview Google discovery mode=list visible=3 reused=0' in caplog.text
    caplog.clear()
    move(content)
    with measure_preview({'message': {'text': '/update_schedule'}}):
        preview = app.handle_text('101', '/update_schedule')
    assert preview['buttons'] and calendar.writes == writes
    assert google.service.round_trips[2:] == [
        [(None, None), *((cal, None) for cal in calendar.calendars)],
    ]
    assert 'Preview Google discovery mode=fused visible=3 reused=3' in caplog.text
    assert 'google_wait_ms=' in caplog.text and 'google_prefetch_ms=' in caplog.text
    prep = next(row['data'] for row in app.pending[3]['rows'].values() if row['kind'] == 'preparation')
    personal.append(_event('new', 'New meeting', prep['dtstart'], prep['dtend']))
    result = app.handle_callback('101', confirmation(preview))
    assert 'конфликт' in result['text'].lower() and calendar.writes == writes
    assert google.service.round_trips[3:] == [[(cal, None) for cal in calendar.calendars]]


def test_all_visible_google_calendar_events_are_hard_commitments():
    adapter = Mock()
    adapter.list_visible_calendars.return_value = [
        {'id': 'work', 'summary': 'Работа'}, {'id': 'personal', 'summary': 'личное'},
    ]
    adapter.list_events_in_calendar.side_effect = [
        [_event('hard', 'Встреча', '2026-09-03T10:00:00+07:00', '2026-09-03T11:00:00+07:00')],
        [
            _event('soft', 'Друзья', '2026-09-03T12:00:00+07:00', '2026-09-03T13:00:00+07:00'),
            _event('draft', 'Проект', '2026-09-03T14:00:00+07:00', '2026-09-03T15:00:00+07:00',
                   'AI Calendar Block: project\nStatus: draft'),
        ],
    ]
    service = CalendarAvailabilityService(adapter)
    events = service.load(
        datetime(2026, 9, 3, tzinfo=timezone.utc), datetime(2026, 9, 4, tzinfo=timezone.utc),
    )

    commitments = service.hard_commitments(events)
    drafts = service.movable_system_items(events)

    assert [item.title for item in commitments] == ['Встреча', 'Друзья', 'Проект']
    assert drafts == []
    assert next(item for item in events if item.event_id == 'soft').movable_with_confirmation


def test_university_calendars_skip_lessons_but_keep_system_preparations_busy():
    adapter = Mock()
    adapter.list_visible_calendars.return_value = [
        {'id': 'university', 'summary': 'University Schedule'},
        {'id': 'personal-university', 'summary': 'Personal University Schedule'},
    ]
    adapter.list_events_in_calendar.side_effect = [
        [_event('source', 'Лекция', '2026-09-03T10:00:00+07:00', '2026-09-03T11:00:00+07:00')],
        [
            _event('projection', 'Лабораторная', '2026-09-03T12:00:00+07:00', '2026-09-03T13:00:00+07:00',
                   'Стабильный ID личного события: source-1'),
            _event('manual', 'Личная встреча', '2026-09-03T16:00:00+07:00', '2026-09-03T17:00:00+07:00'),
            _event('prep', 'Подготовка', '2026-09-03T14:00:00+07:00', '2026-09-03T14:20:00+07:00',
                   'AI Calendar Block: university-prep\nStatus: draft'),
        ],
    ]
    service = CalendarAvailabilityService(adapter)

    events = service.load(
        datetime(2026, 9, 3, tzinfo=timezone.utc),
        datetime(2026, 9, 4, tzinfo=timezone.utc),
    )

    assert [event.event_id for event in events] == ['manual', 'prep']


def test_zero_duration_calendar_events_are_omitted_by_instant_including_offset_equivalence():
    adapter = Mock()
    adapter.list_visible_calendars.return_value = [{'id': 'personal', 'summary': 'личное'}]
    adapter.list_events_in_calendar.return_value = [
        _event('zero', 'Нулевая встреча', '2026-09-03T10:00:00+07:00', '2026-09-03T03:00:00Z'),
        _event('positive', 'Встреча', '2026-09-03T10:00:00+07:00', '2026-09-03T11:00:00+07:00'),
    ]

    events = CalendarAvailabilityService(adapter).load(
        datetime(2026, 9, 3, tzinfo=timezone.utc), datetime(2026, 9, 4, tzinfo=timezone.utc),
    )

    assert [event.event_id for event in events] == ['positive']
    assert not any(call[0] in {'insert_event', 'update_event', 'delete_event'}
                   for call in adapter.method_calls)


def test_reversed_calendar_interval_fails_closed_without_writing_or_leaking_event_details():
    adapter = Mock()
    adapter.list_visible_calendars.return_value = [{'id': 'personal', 'summary': 'личное'}]
    adapter.list_events_in_calendar.return_value = [
        _event('private-id', 'Секретное название', '2026-09-03T12:00:00+07:00', '2026-09-03T11:00:00+07:00'),
    ]

    with pytest.raises(UpdateAllBlocked, match='окончание раньше начала') as error:
        CalendarAvailabilityService(adapter).load(
            datetime(2026, 9, 3, tzinfo=timezone.utc), datetime(2026, 9, 4, tzinfo=timezone.utc),
        )

    assert 'private-id' not in str(error.value)
    assert 'Секретное название' not in str(error.value)
    assert not any('insert' in call[0] or 'update' in call[0] or 'delete' in call[0]
                   for call in adapter.method_calls)


def test_manual_busy_events_are_checked_without_mutation():
    service = CalendarAvailabilityService(Mock())
    equal = CalendarBusyEvent(
        'calendar', 'личное', 'equal', 'Zero', datetime(2026, 9, 3, 10, tzinfo=timezone.utc),
        datetime(2026, 9, 3, 10, tzinfo=timezone.utc), movable_with_confirmation=True,
    )
    positive = CalendarBusyEvent(
        'calendar', 'Работа', 'positive', 'Meeting', datetime(2026, 9, 3, 10, tzinfo=timezone.utc),
        datetime(2026, 9, 3, 11, tzinfo=timezone.utc),
    )
    reversed_event = CalendarBusyEvent(
        'calendar', 'личное', 'negative', 'Reversed', datetime(2026, 9, 3, 12, tzinfo=timezone.utc),
        datetime(2026, 9, 3, 11, tzinfo=timezone.utc), movable_with_confirmation=True,
    )

    assert [item.id for item in service.hard_commitments([equal, positive])] == ['google:calendar:positive']
    assert [item.id for item in service.personal_commitments([equal])] == []
    with pytest.raises(UpdateAllBlocked, match='окончание раньше начала'):
        service.hard_commitments([reversed_event])
    with pytest.raises(UpdateAllBlocked, match='окончание раньше начала'):
        service.personal_commitments([reversed_event])
    assert equal.start == equal.end
    assert reversed_event.end < reversed_event.start
