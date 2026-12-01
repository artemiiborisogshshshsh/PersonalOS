from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from adapters.google_calendar_adapter import GoogleCalendarAdapter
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

    def list(self, **query):
        self.queries.append(query)
        key = (query['calendarId'], query.get('pageToken'))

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


def test_transient_availability_error_refreshes_the_whole_page_batch(monkeypatch):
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
    rows = google.list_availability_events(['a', 'b'], datetime(2026, 9, 1), datetime(2026, 9, 8))
    assert rows == {'a': [{'id': 'a-2'}], 'b': [{'id': 'b-2'}]}
    assert google.service.round_trips == [[('a', None), ('b', None)]] * 2
    google.service._http.close.assert_called_once()


def test_telegram_previews_and_approval_load_fresh_availability_in_batches(tmp_path, monkeypatch):
    from tests.test_closed_beta_runtime import confirmation
    from tests.test_published_plan_updates import setup, move

    app, calendar, content, _ = setup(tmp_path)
    calendar.calendars.update({'work': 'work', 'personal': 'personal'})
    personal = []
    google = GoogleCalendarAdapter()
    google.service = AvailabilityPages(lambda cal, _: {'items': personal} if cal == 'personal' else {
        'items': [event for (calendar_id, _), event in calendar.remote.items() if calendar_id == cal]})
    monkeypatch.setattr(type(calendar), 'list_availability_events',
                        lambda self, ids, start, end: google.list_availability_events(ids, start, end), raising=False)
    writes = list(calendar.writes)
    assert 'Изменений и повторных записей нет' in app.handle_text('101', '/weekly_preview')['text']
    move(content)
    preview = app.handle_text('101', '/update_schedule')
    assert preview['buttons'] and calendar.writes == writes
    assert len(google.service.round_trips) == 2
    assert all({cal for cal, _ in batch} == set(calendar.calendars) for batch in google.service.round_trips)
    prep = next(row['data'] for row in app.pending[3]['rows'].values() if row['kind'] == 'preparation')
    personal.append(_event('new', 'New meeting', prep['dtstart'], prep['dtend']))
    result = app.handle_callback('101', confirmation(preview))
    assert 'конфликт' in result['text'].lower() and calendar.writes == writes
    assert len(google.service.round_trips) == 3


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
