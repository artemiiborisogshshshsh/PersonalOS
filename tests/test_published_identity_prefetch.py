from copy import deepcopy
from datetime import datetime
from time import sleep
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from adapters.google_calendar_adapter import GoogleCalendarAdapter
from tests.test_closed_beta_runtime import confirmation
from tests.test_published_plan_updates import move, setup


class ReadProvider:
    def __init__(self, calendar):
        self.calendar = calendar
        self.roles = {}
        self.trips = []
        self.queries = []
        self.prefetched = None
        self.availability_page = None
        self.body_limit = None
        self.delay = 0
        self._http = Mock()

    def calendarList(self):
        return self

    def events(self):
        return self

    def list(self, **query):
        if 'calendarId' not in query:
            mode = 'list'
        elif 'timeMin' in query:
            mode = 'availability'
        elif 'iCalUID' in query:
            mode = 'uid'
        else:
            mode = 'projected' if 'fields' in query else 'collection'
        return self._request(mode, query)

    def get(self, **query):
        return self._request('id', query)

    def _request(self, mode, query):
        self.queries.append((mode, query))

        def execute():
            self.trips.append([mode])
            if self.delay:
                sleep(self.delay)
            return self._read(mode, query)

        return SimpleNamespace(mode=mode, query=query, execute=execute)

    def _read(self, mode, query):
        if mode == 'list':
            return {'items': [{**item, 'accessRole': self.roles.get(item['id'], 'owner')}
                              for item in self.calendar.list_visible_calendars()]}
        calendar_id = query['calendarId']
        if mode == 'projected' and self.prefetched:
            return self.prefetched(query)
        items = [dict(deepcopy(event), status=event.get('status', 'confirmed'))
                 for (bound, _), event in self.calendar.remote.items() if bound == calendar_id]
        if mode == 'uid':
            items = [event for event in items if event['iCalUID'] == query['iCalUID']]
        elif mode == 'id':
            event = next((event for event in items if event['id'] == query['eventId']), None)
            if event is None:
                raise HttpError(Response({'status': '404'}), b'{}')
            return event
        elif mode == 'availability':
            start = datetime.fromisoformat(query['timeMin'])
            end = datetime.fromisoformat(query['timeMax'])
            items = [event for event in items if datetime.fromisoformat(event['start']['dateTime']) < end
                     and start < datetime.fromisoformat(event['end']['dateTime'])]
        page = {'kind': 'calendar#events', 'accessRole': self.roles.get(calendar_id, 'owner'), 'items': items}
        if mode == 'availability' and self.availability_page:
            return self.availability_page(query, page)
        return page

    def new_batch_http_request(self):
        requests = []

        def add(request, *, request_id, callback):
            requests.append((request, request_id, callback))

        def execute():
            modes = [request.mode for request, _, _ in requests]
            self.trips.append(modes)
            if self.delay:
                sleep(self.delay)
            if self.body_limit is not None and 'projected' in modes and len(modes) > self.body_limit:
                raise HttpError(Response({'status': '413'}), b'{}')
            for request, request_id, callback in reversed(requests):
                try:
                    result = self._read(request.mode, request.query)
                except HttpError as error:
                    callback(request_id, None, error)
                else:
                    callback(request_id, result, None)

        return SimpleNamespace(add=add, execute=execute)


def attach_provider(calendar, monkeypatch):
    adapter = GoogleCalendarAdapter()
    provider = adapter.service = ReadProvider(calendar)
    for method in ('prefetch_preview_availability', 'list_availability_events',
                   'get_preview_event_pairs', 'get_event_pairs'):
        monkeypatch.setattr(calendar.__class__, method, forward(getattr(adapter, method)), raising=False)
    monkeypatch.setattr(calendar.__class__, 'preview_collection_limit',
                        lambda self: self.PREVIEW_COLLECTION_LIMIT, raising=False)
    return provider


def forward(method):
    return lambda _calendar, *args, **kwargs: method(*args, **kwargs)


@pytest.fixture
def published(tmp_path, monkeypatch):
    app, calendar, content, _ = setup(tmp_path)
    calendar.calendars['personal'] = 'personal'
    provider = attach_provider(calendar, monkeypatch)
    monkeypatch.setattr(calendar.__class__, 'PREVIEW_COLLECTION_LIMIT',
                        GoogleCalendarAdapter.PREVIEW_COLLECTION_PREFETCH_LIMIT, raising=False)
    return app, calendar, content, provider


@pytest.mark.parametrize('cold', [False, True])
def test_published_preview_fuses_same_identity_read_and_preserves_reply(published, monkeypatch, cold):
    app, calendar, _, provider = published
    app._last_calendar_list = None if cold else calendar.list_visible_calendars()
    writes = list(calendar.writes)
    with monkeypatch.context() as disabled:
        disabled.setattr(calendar.__class__, 'PREVIEW_COLLECTION_LIMIT', 0)
        before = app.handle_text('101', '/weekly_preview')
    discovery = [['list'], ['availability', 'availability']] if cold else [['list', 'availability', 'availability']]
    assert provider.trips == [*discovery, ['collection']]
    provider.trips.clear()
    if cold:
        app._last_calendar_list = None

    assert app.handle_text('101', '/weekly_preview') == before
    assert 'Изменений и повторных записей нет' in before['text'] and not before['buttons']
    assert provider.trips == [*discovery[:-1], [*discovery[-1], 'projected']]
    query, = [query for mode, query in provider.queries if mode == 'projected']
    assert query['maxResults'] == 100 and query['pageToken'] is None
    assert calendar.writes == writes


def test_post_preview_approval_checks_exact_identity_again(published, monkeypatch):
    app, calendar, content, provider = published
    app._last_calendar_list = calendar.list_visible_calendars()
    move(content)
    with monkeypatch.context() as disabled:
        disabled.setattr(calendar.__class__, 'PREVIEW_COLLECTION_LIMIT', 0)
        before = app.handle_text('101', '/update_schedule')
        payload = deepcopy(app.pending[3])
    provider.trips.clear()

    preview = app.handle_text('101', '/update_schedule')
    assert preview['text'] == before['text'] and app.pending[3] == payload
    assert confirmation(preview) != confirmation(before)
    assert provider.trips == [['list', 'availability', 'availability', 'projected']]
    writes = list(calendar.writes)
    next(iter(calendar.remote.values())).update(summary='Preserve this manual edit', etag='manual-edit')
    provider.trips.clear()
    reply = app.handle_callback('101', confirmation(preview))
    assert 'Ручное изменение' in reply['text']
    assert calendar.writes == writes
    assert any('uid' in batch and 'id' in batch for batch in provider.trips)
    assert all(not {'projected', 'collection'}.intersection(batch) for batch in provider.trips)


def test_paginated_speculation_defers_to_ordinary_collection_and_exact_checks(published):
    app, calendar, _, provider = published
    app._last_calendar_list = calendar.list_visible_calendars()
    rows = [dict(event, status='confirmed') for event in calendar.remote.values()]
    bound, _ = next(iter(calendar.remote))
    calendar.remote[bound, 'duplicate'] = {**rows[0], 'id': 'duplicate'}

    provider.prefetched = lambda _query: {'kind': 'calendar#events', 'accessRole': 'owner',
                                           'items': [rows[0]], 'nextPageToken': 'next'}
    reply = app.handle_text('101', '/weekly_preview')
    assert 'Изменений и повторных записей нет' not in reply['text'] and not reply['buttons']
    assert provider.trips == [['list', 'availability', 'availability', 'projected'], ['collection'], ['uid', 'id']]


def test_complete_identity_collection_cannot_replace_forced_exact_check(published):
    _, calendar, _, provider = published
    adapter = GoogleCalendarAdapter()
    adapter.service = provider
    (bound, _), _ = next(iter(calendar.remote.items()))
    rows = [dict(event, status='confirmed') for event in calendar.remote.values()]
    identities = {event['iCalUID']: event['id'] for event in rows}
    pairs = adapter.get_preview_event_pairs(bound, identities, exact_uids={rows[0]['iCalUID']},
                                            first_page={'items': rows})
    assert pairs == {row['iCalUID']: (row, row) for row in rows}
    assert provider.trips == [['uid', 'id']]


@pytest.mark.parametrize('change', ['updated', 'moved-out', 'deleted'])
def test_collection_and_availability_disagreement_detects_manual_change(published, change):
    app, calendar, _, provider = published
    app._last_calendar_list = calendar.list_visible_calendars()
    rows = [dict(deepcopy(event), status='confirmed') for event in calendar.remote.values()]
    provider.prefetched = lambda _query: {'kind': 'calendar#events', 'accessRole': 'owner', 'items': rows}
    key = next(iter(calendar.remote))
    writes = list(calendar.writes)
    if change == 'deleted':
        calendar.remote.pop(key)
    elif change == 'moved-out':
        calendar.remote[key].update(start={'dateTime': '2026-10-24T11:00:00+07:00'},
                                    end={'dateTime': '2026-10-24T12:00:00+07:00'}, etag='manual-edit')
    else:
        calendar.remote[key].update(summary='Preserve this manual edit', etag='manual-edit')

    reply = app.handle_text('101', '/weekly_preview')
    assert 'Изменений и повторных записей нет' not in reply['text'] and not reply['buttons']
    assert calendar.writes == writes
    assert provider.trips[:2] == [['list', 'availability', 'availability', 'projected'], ['collection']]


def test_incomplete_horizon_falls_back_to_fresh_collection(published):
    app, calendar, _, provider = published
    app._last_calendar_list = calendar.list_visible_calendars()
    bound, _ = next(iter(calendar.remote))

    def page(query, result):
        if query['calendarId'] == bound and not query.get('pageToken'):
            return {**result, 'items': [], 'nextPageToken': 'next'}
        return result

    provider.availability_page = page
    reply = app.handle_text('101', '/weekly_preview')
    assert 'Изменений и повторных записей нет' in reply['text']
    assert provider.trips == [['list', 'availability', 'availability', 'projected'], ['availability'], ['collection']]
    first, second = [query for mode, query in provider.queries
                     if mode == 'availability' and query['calendarId'] == bound]
    assert 'etag' in first['fields'] and {**first, 'pageToken': 'next'} == second


@pytest.mark.parametrize('calendar_count', [1, 9])
def test_optional_collection_does_not_create_new_batch_or_exceed_capacity(published, calendar_count):
    app, calendar, _, provider = published
    calendar.calendars.pop('personal')
    calendar.calendars.update({f'external-{index}': 'External' for index in range(calendar_count - 1)})
    app._last_calendar_list = calendar.list_visible_calendars() if calendar_count == 9 else None
    reply = app.handle_text('101', '/weekly_preview')
    assert 'Изменений и повторных записей нет' in reply['text']
    discovery = [['list', *(['availability'] * 9)]] if calendar_count == 9 else [['list'], ['availability']]
    assert provider.trips == [*discovery, ['collection']]


def test_google_subclass_with_legacy_preview_override_does_not_advertise_extension():
    class LegacyPrefetch(GoogleCalendarAdapter):
        def prefetch_preview_availability(self, calendar_hints, start, end, *, replacement_id=None):
            return super().prefetch_preview_availability(calendar_hints, start, end, replacement_id=replacement_id)

    class LegacyVerifier(GoogleCalendarAdapter):
        def get_preview_event_pairs(self, calendar_id, identities, *, exact_uids=()):
            return super().get_preview_event_pairs(calendar_id, identities, exact_uids=exact_uids)

    assert GoogleCalendarAdapter().preview_collection_limit() == 100
    assert LegacyPrefetch().preview_collection_limit() == LegacyVerifier().preview_collection_limit() == 0


@pytest.mark.parametrize('condition', ['failed-member', 'role-change', 'too-large'])
def test_optional_identity_collection_defers_to_authoritative_read(published, condition):
    app, calendar, _, provider = published
    app._last_calendar_list = None
    if condition == 'too-large':
        provider.body_limit = 2
    elif condition == 'failed-member':
        def fail(_query):
            raise HttpError(Response({'status': '403'}), b'{}')
        provider.prefetched = fail
    else:
        provider.prefetched = lambda _query: {'kind': 'calendar#events', 'accessRole': 'reader', 'items': []}

    reply = app.handle_text('101', '/weekly_preview')
    assert 'Изменений и повторных записей нет' in reply['text']
    expected = [['list'], ['availability', 'availability', 'projected']]
    if condition == 'too-large':
        expected.append(['availability', 'availability'])
    assert provider.trips == [*expected, ['collection']]
