from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import google_auth_httplib2
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from httplib2 import Response
import pytest

from adapters.google_calendar_adapter import CalendarHttp, GoogleCalendarAdapter
from services.preview_calendar_hints import CalendarPreviewHints


NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
END = NOW + timedelta(days=7)


def test_preview_hints_are_private_bounded_expiring_and_unchanged_on_a_repeat(tmp_path, monkeypatch):
    hint = CalendarPreviewHints(tmp_path / 'hints.json')
    calendar_ids = [{'id': f'calendar-{index}'} for index in range(12)]
    calendar_ids.append({'id': 'calendar-0'})
    assert hint.load('grant', NOW) == ()

    hint.remember('grant', calendar_ids, 'calendar-11', NOW)
    assert hint.path.stat().st_mode & 0o777 == 0o600
    stored = json.loads(hint.path.read_bytes())
    assert stored == {'scope': 'grant', 'observed_at': int(NOW.timestamp()),
                      'ids': ['calendar-11', *[f'calendar-{index}' for index in range(8)]]}
    restarted = CalendarPreviewHints(hint.path)
    assert restarted.load('grant', NOW) == tuple(stored['ids'])
    assert restarted.load('another-grant', NOW) == ()
    assert restarted.load('grant', NOW + timedelta(days=1)) == ()

    replace = Mock()
    monkeypatch.setattr('services.preview_calendar_hints.os.replace', replace)
    read = Mock()
    monkeypatch.setattr(restarted, '_read', read)
    restarted.remember('grant', calendar_ids, 'calendar-11', NOW + timedelta(seconds=1))
    replace.assert_not_called()
    read.assert_not_called()


@pytest.mark.parametrize('content', [
    b'null',
    b'[' * 1200 + b'0' + b']' * 1200,
    b'x' * (CalendarPreviewHints.MAX_FILE_BYTES + 1),
    json.dumps({'scope': 'grant', 'observed_at': 10 ** 400, 'ids': ['valid']}).encode(),
    json.dumps({'scope': 'grant', 'observed_at': int(NOW.timestamp()), 'ids': ['invalid\ud800']}).encode(),
    json.dumps({'scope': 'grant', 'observed_at': int(NOW.timestamp()), 'ids': ['repeated', 'repeated']}).encode(),
])
def test_corrupt_saved_hint_is_optional(tmp_path, content):
    hint = CalendarPreviewHints(tmp_path / 'hints.json')
    hint.path.write_bytes(content)
    hint.path.chmod(0o600)
    assert hint.load('grant', NOW) == ()


def test_preview_hint_scope_uses_grant_client_and_owner_not_access_token():
    def adapter_for(token, refresh='persistent-test-refresh', client='fixture-client', adapter_type=GoogleCalendarAdapter):
        adapter = adapter_type()
        credentials = Credentials(token, refresh_token=refresh, client_id=client)
        adapter.service = SimpleNamespace(_http=google_auth_httplib2.AuthorizedHttp(credentials, http=CalendarHttp()))
        return adapter

    first = adapter_for('bearer-1')
    assert first.preview_calendar_hint_scope('owner') is None
    first._set_initialized(True)
    initial = first.preview_calendar_hint_scope('owner')
    assert len(initial) == 64 and 'persistent' not in initial
    assert first.preview_calendar_hint_scope('other-owner') != initial
    for token, refresh, client, equal in (
            ('bearer-2', 'persistent-test-refresh', 'fixture-client', True),
            ('bearer-2', 'changed-grant', 'fixture-client', False),
            ('bearer-2', 'persistent-test-refresh', 'changed-client', False)):
        resumed = adapter_for(token, refresh, client)
        resumed._set_initialized(True)
        assert (resumed.preview_calendar_hint_scope('owner') == initial) is equal

    class LegacyAdapter(GoogleCalendarAdapter):
        def prefetch_preview_availability(self, calendar_hints, start, end, *, replacement_id=None):
            raise AssertionError('The test only checks capability discovery')

    legacy = adapter_for('bearer-1', adapter_type=LegacyAdapter)
    legacy._set_initialized(True)
    assert legacy.preview_calendar_hint_scope('owner') is None


def http_error(status):
    return HttpError(Response({'status': str(status)}), b'{}')


@pytest.mark.parametrize('failure', [KeyError('omitted MIME member'), http_error(401), http_error(403)])
def test_optional_saved_hint_batch_failure_falls_back_to_fresh_calendar_list(monkeypatch, failure):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    monkeypatch.setattr(adapter, '_execute_read_batch', Mock(side_effect=failure))
    listing = Mock(return_value=([], {}))
    monkeypatch.setattr(adapter, '_list_preview_calendars', listing)
    assert adapter.prefetch_preview_availability(['previous'], NOW, END, saved_hints=True) == ([], {})
    listing.assert_called_once_with(None, None)


def test_missing_required_calendar_list_callback_uses_canonical_list(monkeypatch):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    monkeypatch.setattr(adapter, '_execute_read_batch', Mock(return_value={}))
    listing = Mock(return_value=([], {}))
    monkeypatch.setattr(adapter, '_list_preview_calendars', listing)
    assert adapter.prefetch_preview_availability(['previous'], NOW, END, saved_hints=True) == ([], {})
    listing.assert_called_once_with(None, None)


def test_a_rejected_required_calendar_list_propagates_even_with_saved_hints(monkeypatch):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    denied = http_error(403)
    monkeypatch.setattr(adapter, '_execute_read_batch', Mock(return_value={None: (None, denied)}))
    listing = Mock()
    monkeypatch.setattr(adapter, '_list_preview_calendars', listing)
    with pytest.raises(HttpError) as failure:
        adapter.prefetch_preview_availability(['previous'], NOW, END, saved_hints=True)
    assert failure.value is denied
    listing.assert_not_called()


def test_saved_hint_member_denial_requires_fresh_read_of_still_listed_calendar(monkeypatch):
    adapter = GoogleCalendarAdapter()
    adapter.service = Mock()
    listed = {'id': 'still-visible', 'accessRole': 'reader'}
    monkeypatch.setattr(adapter, '_execute_read_batch', Mock(return_value={
        None: ({'items': [listed]}, None), 'still-visible': (None, http_error(403)),
    }))
    calendars, pages = adapter.prefetch_preview_availability(['still-visible'], NOW, END, saved_hints=True)
    assert calendars == [listed]
    assert 'still-visible' not in pages

    read = Mock(return_value={'items': [{'id': 'fresh-event'}]})
    monkeypatch.setattr(adapter, '_execute_preview_read', read)
    assert adapter.list_availability_events(['still-visible'], NOW, END, first_pages=pages) == {
        'still-visible': [{'id': 'fresh-event'}],
    }
    read.assert_called_once()
