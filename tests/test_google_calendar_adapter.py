from unittest.mock import Mock
from types import SimpleNamespace
from datetime import datetime, timedelta
import asyncio

import pytest

from adapters.google_calendar_adapter import CalendarCreationRejected, GoogleCalendarAdapter
from googleapiclient.errors import HttpError
from httplib2 import Response


def test_get_or_create_calendar_remembers_existing_calendar_id():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList().list().execute.return_value = {
        'items': [{'id': 'calendar-42', 'summary': 'Personal schedule'}]
    }

    calendar_id = adapter._get_or_create_calendar('Personal schedule')

    assert calendar_id == 'calendar-42'
    assert adapter.calendar_id == 'calendar-42'


def test_get_or_create_calendar_remembers_created_calendar_id():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList().list().execute.return_value = {'items': []}
    adapter.service.calendars().insert().execute.return_value = {'id': 'calendar-99'}

    calendar_id = adapter._get_or_create_calendar('Personal schedule')

    assert calendar_id == 'calendar-99'
    assert adapter.calendar_id == 'calendar-99'


def test_private_delete_executes_immediately_for_sync_rollback():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter._set_initialized(True)

    assert adapter._delete_event('calendar-42', 'event-42') is True
    adapter.service.events().delete.assert_called_once_with(
        calendarId='calendar-42', eventId='event-42',
    )


def test_private_delete_treats_google_tombstone_as_success():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter._set_initialized(True)
    adapter.service.events().delete().execute.side_effect = HttpError(
        Response({'status': '410'}), b'Resource has been deleted',
    )

    assert adapter._delete_event('calendar-42', 'already-gone') is True


def test_event_exists_by_uid_also_uses_our_persisted_system_marker():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events().list().execute.return_value = {'items': [{
        'id': 'google-block',
        'iCalUID': 'google-generated-id',
        'extendedProperties': {'private': {'personal_os_block_id': 'prep:block'}},
    }]}

    assert adapter.event_exists_by_uid('calendar-42', 'prep:block') == 'google-block'


def test_get_event_by_uid_returns_full_exact_match_without_legacy_scan():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    events_api = adapter.service.events.return_value
    event = {'id': 'google-event', 'iCalUID': 'event-1', 'description': 'saved'}
    events_api.list.return_value.execute.return_value = {'items': [event]}

    assert adapter.get_event_by_uid('calendar-42', 'event-1') is event
    events_api.list.assert_called_once_with(
        calendarId='calendar-42', iCalUID='event-1',
    )


def test_get_event_by_uid_uses_legacy_scan_only_after_exact_miss():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    events_api = adapter.service.events.return_value
    legacy = {
        'id': 'legacy-event',
        'extendedProperties': {'private': {'personal_os_block_id': 'event-1'}},
    }
    events_api.list.return_value.execute.side_effect = [
        {'items': []}, {'items': [legacy]},
    ]

    assert adapter.get_event_by_uid('calendar-42', 'event-1') is legacy
    calls = events_api.list.call_args_list
    assert calls[0].kwargs == {'calendarId': 'calendar-42', 'iCalUID': 'event-1'}
    assert calls[1].kwargs['calendarId'] == 'calendar-42'
    assert calls[1].kwargs['singleEvents'] is True


def test_strict_get_event_by_uid_miss_does_not_scan_legacy_calendar_range():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    events_api = adapter.service.events.return_value
    events_api.list.return_value.execute.return_value = {'items': []}

    assert adapter.get_event_by_uid('calendar-42', 'new-event', strict=True) is None
    events_api.list.assert_called_once_with(
        calendarId='calendar-42', iCalUID='new-event',
    )


def test_get_event_by_uid_does_not_swallow_read_failure():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events().list().execute.side_effect = RuntimeError('read failed')

    with pytest.raises(RuntimeError, match='read failed'):
        adapter.get_event_by_uid('calendar-42', 'event-1')

    # The compatibility wrapper intentionally retains its old contract.
    assert adapter.event_exists_by_uid('calendar-42', 'event-1') is None


def test_legacy_adapter_logs_never_echo_provider_exception_details(capsys):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    secret = 'https://private.test/?token=TOP_SECRET'
    start = datetime(2026, 9, 3, 10, 0)
    event = SimpleNamespace(
        uid='event-1', summary='Subject', description='', location='',
        dtstart=start, dtend=start + timedelta(hours=1), event_type='',
    )
    adapter.service.events().insert().execute.side_effect = RuntimeError(secret)

    assert adapter._insert_event(event, 'calendar-42') is None

    output = capsys.readouterr().out
    assert 'Google Calendar insert failed' in output
    assert 'TOP_SECRET' not in output
    assert 'private.test' not in output


def test_sync_result_never_includes_an_untrusted_exception_message(capsys):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter._set_initialized(True)
    secret = 'https://private.test/?token=TOP_SECRET'
    adapter._get_events_in_range = Mock(side_effect=RuntimeError(secret))
    event = SimpleNamespace(
        uid='event-1', summary='Subject', summary_normalized='Subject',
        dtstart=datetime(2026, 9, 3, 10), dtend=datetime(2026, 9, 3, 11),
        is_group_event=True,
    )

    result = asyncio.run(adapter.sync_events_to_calendar([event]))

    assert result['success'] is False
    assert result['errors'] == ['Unexpected Google Calendar sync failure.']
    assert 'TOP_SECRET' not in str(result) + capsys.readouterr().out


@pytest.mark.parametrize('status', [401, 403, 400, 429, 500])
def test_strict_writes_propagate_http_errors_while_legacy_calls_return_none(status):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    error = HttpError(Response({'status': str(status)}), b'Google failure')
    adapter.service.events().insert().execute.side_effect = error
    start = datetime(2026, 9, 3, 10, 0)
    event = SimpleNamespace(
        uid='event-1', summary='Subject', description='', location='',
        dtstart=start, dtend=start + timedelta(hours=1), event_type='',
    )

    assert adapter._insert_event(event, 'calendar-42') is None
    with pytest.raises(HttpError):
        adapter._insert_event(event, 'calendar-42', strict=True)

    adapter.service.events().update().execute.side_effect = error
    assert adapter._update_event('calendar-42', 'event-42', event) is None
    with pytest.raises(HttpError):
        adapter._update_event('calendar-42', 'event-42', event, strict=True)


def test_strict_insert_propagates_failed_409_recovery_and_generic_errors():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    start = datetime(2026, 9, 3, 10, 0)
    event = SimpleNamespace(
        uid='event-1', summary='Subject', description='', location='',
        dtstart=start, dtend=start + timedelta(hours=1), event_type='',
    )
    api.insert.return_value.execute.side_effect = HttpError(
        Response({'status': '409'}), b'already exists',
    )
    api.list.return_value.execute.side_effect = RuntimeError('SSL lookup failed')

    with pytest.raises(RuntimeError, match='SSL lookup failed'):
        adapter._insert_event(event, 'calendar-42', strict=True)

    api.list.return_value.execute.side_effect = None
    api.list.return_value.execute.return_value = {
        'items': [{'id': 'existing-google-event', 'iCalUID': 'event-1'}],
    }
    api.update.return_value.execute.side_effect = HttpError(
        Response({'status': '500'}), b'recovery update failed',
    )
    with pytest.raises(HttpError):
        adapter._insert_event(event, 'calendar-42', strict=True)

    api.insert.return_value.execute.side_effect = RuntimeError('SSL write failed')
    with pytest.raises(RuntimeError, match='SSL write failed'):
        adapter._insert_event(event, 'calendar-42', strict=True)

    api.update.return_value.execute.side_effect = RuntimeError('SSL update failed')
    with pytest.raises(RuntimeError, match='SSL update failed'):
        adapter._update_event('calendar-42', 'event-42', event, strict=True)


def test_duplicate_insert_updates_the_existing_google_event():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events().insert().execute.side_effect = HttpError(
        Response({'status': '409'}), b'The requested identifier already exists.',
    )
    adapter.service.events().list().execute.return_value = {
        'items': [{'id': 'existing-google-event', 'iCalUID': 'event-1'}],
    }
    adapter.service.events().update.return_value.execute.return_value = {
        'id': 'existing-google-event',
    }
    start = datetime(2026, 9, 3, 10, 0)
    event = SimpleNamespace(
        uid='event-1', summary='Подготовка', description='', location='',
        dtstart=start, dtend=start + timedelta(hours=1), event_type='PREPARATION',
    )

    result = adapter._insert_event(event, 'personal-university-calendar')

    assert result == 'existing-google-event'
    adapter.service.events().update.assert_called_once_with(
        calendarId='personal-university-calendar',
        eventId='existing-google-event',
        body={
            'summary': 'Подготовка', 'location': '', 'description': '',
            'start': {'dateTime': '2026-09-03T10:00:00Z'},
            'end': {'dateTime': '2026-09-03T11:00:00Z'},
            'iCalUID': 'event-1', 'reminders': {'useDefault': True},
            'colorId': '3',
        },
    )


@pytest.mark.parametrize(('session_type', 'google_color'), [
    ('ЛК', '1'),
    ('ЛБ', '2'),
    ('ПР', '4'),
])
def test_university_session_types_use_distinct_google_colours(
    session_type, google_color,
):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events().insert().execute.return_value = {'id': 'google-event'}
    start = datetime(2026, 9, 3, 10, 0)
    event = SimpleNamespace(
        uid='event-1', summary='Предмет', description='', location='',
        dtstart=start, dtend=start + timedelta(hours=1), event_type=session_type,
    )

    adapter._insert_event(event, 'university-calendar')

    body = adapter.service.events().insert.call_args.kwargs['body']
    assert body['colorId'] == google_color


def test_guarded_update_patches_with_etag_and_preserves_user_reminders():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    api.patch.return_value.headers = {}
    api.patch.return_value.execute.return_value = {'id': 'google-id'}
    event = SimpleNamespace(uid='uid', summary='New', description='', location='',
                            dtstart=datetime(2026, 9, 24, 10), dtend=datetime(2026, 9, 24, 11))
    assert adapter._update_event('cal', 'google-id', event, strict=True, expected_etag='etag-1') == 'google-id'
    assert api.patch.return_value.headers == {'If-Match': 'etag-1'}
    assert 'reminders' not in api.patch.call_args.kwargs['body']
    api.update.assert_not_called()


def test_strict_insert_conflict_never_updates_existing_event():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    api.insert.return_value.execute.side_effect = HttpError(Response({'status': '409'}), b'conflict')
    api.list.return_value.execute.return_value = {'items': [{'id': 'user-event', 'iCalUID': 'uid'}]}
    event = SimpleNamespace(uid='uid', summary='New', dtstart=datetime(2026, 9, 24, 10),
                            dtend=datetime(2026, 9, 24, 11))
    with pytest.raises(HttpError):
        adapter._insert_event(event, 'cal', strict=True)
    api.update.assert_not_called()
    api.patch.assert_not_called()


@pytest.mark.parametrize('payload', [
    {'items': [{'id': '1', 'iCalUID': 'uid'}, {'id': '2', 'iCalUID': 'uid'}]},
    {'items': [{'id': '1', 'iCalUID': 'uid'}], 'nextPageToken': 'more'},
])
def test_strict_uid_lookup_rejects_ambiguity(payload):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events.return_value.list.return_value.execute.return_value = payload
    with pytest.raises(RuntimeError, match='неоднозначный'):
        adapter.get_event_by_uid('cal', 'uid', strict=True)


def test_guarded_delete_passes_etag_and_propagates_precondition_failure():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter._is_initialized = True
    request = adapter.service.events.return_value.delete.return_value
    request.headers = {}
    assert adapter._delete_event('cal', 'google-id', strict=True, expected_etag='etag-1')
    assert request.headers == {'If-Match': 'etag-1'}
    adapter.service.events.return_value.delete.assert_called_once_with(calendarId='cal', eventId='google-id')
    request.execute.side_effect = HttpError(Response({'status': '412'}), b'precondition failed')
    with pytest.raises(HttpError):
        adapter._delete_event('cal', 'google-id', strict=True, expected_etag='etag-1')


@pytest.mark.parametrize('status', [404, 410])
def test_missing_event_requires_readable_calendar(status):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    api.get.return_value.execute.side_effect = HttpError(Response({'status': str(status)}), b'private')
    api.list.return_value.execute.return_value = {'items': []}
    assert adapter.get_event_by_id('cal', 'gone') is None
    api.list.assert_called_once_with(calendarId='cal', maxResults=1, fields='items(id)')


@pytest.mark.parametrize('status', [404, 403, 500])
def test_calendar_read_failure_is_not_an_event_deletion(status):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    api.get.return_value.execute.side_effect = HttpError(Response({'status': '404'}), b'private')
    api.list.return_value.execute.side_effect = HttpError(Response({'status': str(status)}), b'private')
    with pytest.raises(Exception) as raised:
        adapter.get_event_by_id('cal', 'event')
    if status == 404:
        assert raised.value.calendar_unavailable is True
        assert raised.value.status == 404
        assert 'private' not in str(raised.value)
    else:
        assert raised.value.resp.status == status
    api.insert.assert_not_called()
    api.delete.assert_not_called()


def test_uid_collection_404_reports_calendar_unavailable():
    from adapters.google_calendar_adapter import CalendarReadUnavailable
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.events.return_value.list.return_value.execute.side_effect = HttpError(
        Response({'status': '404'}), b'PRIVATE_URL_TOKEN')
    with pytest.raises(CalendarReadUnavailable) as raised:
        adapter.get_event_by_uid('cal', 'uid', strict=True)
    assert raised.value.status == 404
    assert 'PRIVATE' not in str(raised.value)


def test_exact_event_read_does_not_probe_calendar():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    event = {'id': 'saved-event'}
    api = adapter.service.events.return_value
    api.get.return_value.execute.return_value = event
    assert adapter.get_event_by_id('cal', 'saved-event') is event
    api.list.assert_not_called()


def test_missing_event_probe_transport_failure_propagates():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    api = adapter.service.events.return_value
    api.get.return_value.execute.side_effect = HttpError(Response({'status': '404'}), b'private')
    api.list.return_value.execute.side_effect = TimeoutError('private')
    with pytest.raises(TimeoutError):
        adapter.get_event_by_id('cal', 'event')


def test_replacement_calendar_uses_full_paginated_list():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList.return_value.list.return_value.execute.side_effect = [
        {'items': [{'id': 'unrelated', 'summary': 'Other'}], 'nextPageToken': 'next'},
        {'items': [{'id': 'replacement', 'summary': 'Study', 'accessRole': 'owner'}]},
    ]
    adapter.service.events.return_value.list.return_value.execute.return_value = {'items': []}
    assert adapter.replacement_calendar('old', 'Study', allow_create=False) == 'replacement'
    adapter.service.calendars.return_value.insert.assert_not_called()


@pytest.mark.parametrize('items', [
    [{'id': 'old', 'summary': 'Study', 'accessRole': 'owner'}],
    [{'id': 'a', 'summary': 'Study', 'accessRole': 'reader'}],
    [{'id': 'a', 'summary': 'Study', 'accessRole': 'owner'},
     {'id': 'b', 'summary': 'Study', 'accessRole': 'writer'}],
])
def test_replacement_calendar_rejects_ambiguous_or_inaccessible_targets(items):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList.return_value.list.return_value.execute.return_value = {'items': items}
    with pytest.raises(RuntimeError):
        adapter.replacement_calendar('old', 'Study', allow_create=True)
    adapter.service.calendars.return_value.insert.assert_not_called()


def test_uncertain_calendar_creation_is_not_repeated_blindly():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList.return_value.list.return_value.execute.return_value = {'items': []}
    with pytest.raises(RuntimeError, match='unknown'):
        adapter.replacement_calendar('old', 'Study', allow_create=False)
    adapter.service.calendars.return_value.insert.assert_not_called()
    adapter.service.calendars.return_value.insert.return_value.execute.return_value = {'id': 'new'}
    assert adapter.replacement_calendar('old', 'Study', allow_create=True) == 'new'
    adapter.service.calendars.return_value.insert.assert_called_once()


def test_normal_calendar_lookup_reuses_replacement_on_later_page():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList.return_value.list.return_value.execute.side_effect = [
        {'items': [{'id': 'unrelated', 'summary': 'Other'}], 'nextPageToken': 'next'},
        {'items': [{'id': 'replacement', 'summary': 'Study', 'accessRole': 'owner'}]},
    ]
    assert adapter._get_or_create_calendar('Study') == 'replacement'
    adapter.service.calendars.return_value.insert.assert_not_called()


def test_replacement_records_creation_only_after_successful_read_preflight():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    before_create = Mock()
    listing = adapter.service.calendarList.return_value.list.return_value.execute
    listing.side_effect = TimeoutError('read failed')
    with pytest.raises(TimeoutError):
        adapter.replacement_calendar('old', 'Study', allow_create=True, before_create=before_create)
    before_create.assert_not_called()
    listing.side_effect = None
    listing.return_value = {'items': []}
    adapter.service.calendars.return_value.insert.return_value.execute.return_value = {'id': 'new'}
    assert adapter.replacement_calendar('old', 'Study', allow_create=True, before_create=before_create) == 'new'
    before_create.assert_called_once()


@pytest.mark.parametrize(('page', 'empty'), [
    ({'kind': 'calendar#events'}, True),
    ({'kind': 'calendar#events', 'items': []}, True),
    ({'kind': 'calendar#events', 'items': [{'id': 'deleted'}]}, False),
    ({'kind': 'calendar#events', 'nextPageToken': 'more', 'items': []}, False),
    ({'kind': 'calendar#events', 'nextPageToken': None}, False),
    ({'kind': 'calendar#events', 'items': None}, False),
    ({'kind': 'calendar#calendarList', 'items': []}, False),
    ({'items': []}, False), (None, False),
])
def test_preview_proves_empty_calendar_only_from_complete_collection(page, empty):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    listing = adapter.service.events.return_value.list
    listing.return_value.execute.return_value = page
    assert adapter.calendar_is_empty_for_preview('replacement') is empty
    listing.assert_called_once_with(calendarId='replacement', maxResults=1, showDeleted=True,
                                    fields='kind,nextPageToken,items(id)')
    listing.return_value.execute.assert_called_once_with()


def test_empty_calendar_preview_reads_again_and_propagates_google_failure():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    listing = adapter.service.events.return_value.list.return_value.execute
    listing.side_effect = [{'kind': 'calendar#events'}, HttpError(Response({'status': '404'}), b'{}')]
    assert adapter.calendar_is_empty_for_preview('replacement')
    with pytest.raises(HttpError):
        adapter.calendar_is_empty_for_preview('replacement')
    assert listing.call_count == 2


def test_marked_replacement_recovers_lost_create_response_on_hidden_later_page():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    listing = adapter.service.calendarList.return_value.list
    insert = adapter.service.calendars.return_value.insert
    before_create = Mock()
    unmarked = {'summary': 'Study', 'id': 'unrelated', 'accessRole': 'owner'}
    listing.return_value.execute.return_value = {'items': [unmarked]}
    insert.return_value.execute.side_effect = TimeoutError('response lost')
    with pytest.raises(TimeoutError):
        adapter.create_replacement_calendar('Study', 'run-1', allow_create=True, before_create=before_create)
    description = insert.call_args.kwargs['body']['description']
    marked = {'id': 'created', 'summary': 'Renamed', 'hidden': True, 'accessRole': 'owner',
              'description': description}
    listing.return_value.execute.side_effect = [
        {'items': [unmarked], 'nextPageToken': 'more'}, {'items': [marked]}, {'items': [marked]},
    ]
    assert adapter.create_replacement_calendar('Study', 'run-1', allow_create=False) == 'created'
    with pytest.raises(RuntimeError, match='unknown'):
        adapter.create_replacement_calendar('Study', 'run-2', allow_create=False)
    assert [call.kwargs['pageToken'] for call in listing.call_args_list] == [None, None, 'more', None]
    assert all(call.kwargs['showHidden'] for call in listing.call_args_list)
    before_create.assert_called_once_with()
    insert.return_value.execute.assert_called_once_with(num_retries=0)
    adapter.service.events.assert_not_called()


@pytest.mark.parametrize('conflicting', [
    {'id': 'other', 'accessRole': 'owner'}, {'id': 'old', 'accessRole': 'writer'},
    {'id': 'old', 'accessRole': 'owner', 'primary': True}, {'accessRole': 'owner'},
])
def test_marked_replacement_requires_one_owned_secondary_calendar(conflicting):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    description = 'PersonalOS plan recovery: run'
    adapter.service.calendarList.return_value.list.return_value.execute.side_effect = [
        {'items': [{'id': 'old', 'description': description, 'accessRole': 'owner'}], 'nextPageToken': 'more'},
        {'items': [dict(conflicting, description=description)]},
    ]
    before_create = Mock()
    with pytest.raises(RuntimeError):
        adapter.create_replacement_calendar('Plan', 'run', allow_create=True, before_create=before_create)
    before_create.assert_not_called()
    adapter.service.calendars.assert_not_called()


@pytest.mark.parametrize('error', [TimeoutError(), *(HttpError(Response({'status': str(status)}), b'{}')
                                                    for status in (400, 401, 403, 429, 503))])
def test_marked_replacement_requires_complete_lookup_before_journaling(error):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    listing = adapter.service.calendarList.return_value.list.return_value.execute
    listing.side_effect = [{'nextPageToken': 'more'}, error]
    before_create = Mock()
    with pytest.raises(type(error)) as raised:
        adapter.create_replacement_calendar('Study', 'run', allow_create=True, before_create=before_create)
    assert raised.value is error
    before_create.assert_not_called()
    adapter.service.calendars.assert_not_called()


def test_marked_replacement_never_sends_insert_if_journal_claim_fails():
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    adapter.service.calendarList.return_value.list.return_value.execute.return_value = {'items': []}
    with pytest.raises(OSError):
        adapter.create_replacement_calendar('Study', 'run', allow_create=True, before_create=Mock(side_effect=OSError))
    adapter.service.calendars.return_value.insert.return_value.execute.assert_not_called()


@pytest.mark.parametrize('status', [200, 307, 400, 401, 403, 408, 409, 429, 503, None])
def test_marked_calendar_issues_one_authorized_http_post_even_on_uncertain_response(monkeypatch, status):
    import json
    import google_auth_httplib2
    import requests
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from adapters.google_calendar_adapter import CalendarReadRequest

    listing = Mock(spec=['request', 'close'])
    listing.request.return_value = (Response({'status': '200'}), b'{"items":[]}')
    authorized_http = google_auth_httplib2.AuthorizedHttp(Credentials(token='synthetic'), http=listing)
    adapter = GoogleCalendarAdapter()
    adapter.service = build('calendar', 'v3', http=authorized_http, requestBuilder=CalendarReadRequest,
                            static_discovery=True, cache_discovery=False)
    sent = []
    def send(http_adapter, req, **kwargs):
        body = json.loads(req.body)
        sent.append(req)
        assert http_adapter.max_retries.total == 0 and kwargs['timeout'] == adapter.http_timeout_seconds
        assert req.method == 'POST' and req.headers['Authorization'] == 'Bearer synthetic'
        if status is None:
            raise requests.ConnectionError('connection closed before response')
        response = requests.Response()
        response.status_code = status
        response.request = req
        response.url = req.url
        if status == 307:
            response.headers['Location'] = 'https://example.invalid/redirection'
        response._content = json.dumps({'id': 'new', 'description': body['description']}).encode()
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    if status == 200:
        assert adapter.create_replacement_calendar('Study', 'run', allow_create=True) == 'new'
    else:
        with pytest.raises(requests.ConnectionError if status is None else HttpError) as raised:
            adapter.create_replacement_calendar('Study', 'run', allow_create=True)
        assert isinstance(raised.value, CalendarCreationRejected) == (status in {400, 401, 403, 429})
        if status is not None:
            assert raised.value.resp.status == status
        with pytest.raises(RuntimeError, match='unknown'):
            adapter.create_replacement_calendar('Study', 'run', allow_create=False)
    assert len(sent) == 1
