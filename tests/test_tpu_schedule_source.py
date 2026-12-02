from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, BoundedSemaphore, Event as ThreadEvent, Lock
from unittest.mock import Mock, patch

import pytest
import requests
from icalendar import Calendar, Event

from services.tpu_schedule_source import (
    discover_tpu_ical_url,
    fetch_tpu_group_schedule,
    alternate_tpu_group_page_url,
    current_tpu_group_page_url,
    normalize_tpu_group_page_url,
    validate_tpu_group_page_url,
    _merge_tpu_calendars,
    _normalize_tpu_event_uids,
    tpu_group_identity_namespace,
)
from services.university_schedule_source import UniversityScheduleFetchError


VIEW_URL = 'https://ro-rasp.tpu.ru/gruppa_41736/2026/1/view.html'
SOURCE_URL = (
    'https://ro-rasp.tpu.ru/app/modal/source.html?class=export&kalendar=nUgbIg'
)
ICAL_URL = (
    'https://ro-rasp.tpu.ru/export/ical.html?key=nUgbIg&now=2026-09-03'
    '&variant_id=3&sig=private-signature'
)


def ics_payload() -> bytes:
    calendar = Calendar()
    event = Event()
    event.add('uid', 'tpu-event')
    event.add('summary', 'Архитектура ИС (ЛБ)')
    event.add('dtstart', datetime(2026, 9, 3, 10, 25, tzinfo=timezone.utc))
    event.add('dtend', datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc))
    calendar.add_component(event)
    return calendar.to_ical()


def response(content: bytes) -> Mock:
    item = Mock(content=content)
    item.raise_for_status.return_value = None
    return item


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.urls: list[str] = []

    def get(self, url, **_kwargs):
        self.urls.append(url)
        return self.responses[url]

    def post(self, url, data, **_kwargs):
        self.urls.append(url)
        self.post_data = data
        return self.responses[('POST', url)]


def test_discovers_current_ical_link_from_stable_tpu_group_page():
    session = FakeSession({
        VIEW_URL: response(
            b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg">'
            b'\xd0\xa4\xd0\xbe\xd1\x80\xd0\xbc\xd0\xb0\xd1\x82 iCal</a>'
        ),
        SOURCE_URL: response(
            f'<input value="{ICAL_URL}">'.encode(),
        ),
    })

    assert discover_tpu_ical_url(VIEW_URL, session=session) == ICAL_URL
    assert session.urls == [VIEW_URL, SOURCE_URL]


def test_group_control_discovery_keeps_first_matching_tag_across_parse_chunks():
    prefix = (
        b'<!-- <a data-source="/app/modal/source.html?kalendar=comment"> -->'
        b'<script>"<a data-source=\'/app/modal/source.html?kalendar=script\'>"</script>'
        b'<a data-source="/app/modal/source.html?class=export"></a>'
    )
    control = b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg">iCal</a>'
    group_page = (prefix.ljust(4090) + control
                  + b'<a data-source="/app/modal/source.html?kalendar=later"></a>')
    session = FakeSession({
        VIEW_URL: response(group_page),
        SOURCE_URL: response(f'<input value="{ICAL_URL}">'.encode()),
    })

    assert discover_tpu_ical_url(VIEW_URL, session=session) == ICAL_URL
    assert session.urls == [VIEW_URL, SOURCE_URL]


def test_existing_cached_export_does_not_bypass_requested_two_week_range():
    action = 'https://ro-rasp.tpu.ru/app/modal/update.html?class=export&kalendar=nUgbIg'
    session = FakeSession({
        VIEW_URL: response(b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg" '
            b'data-action="/app/modal/update.html?class=export&amp;kalendar=nUgbIg">iCal</a>'),
        SOURCE_URL: response(f'<input value="{ICAL_URL}">'.encode()),
        ('POST', action): response(f'{{"url":"{ICAL_URL}"}}'.encode()),
    })
    assert discover_tpu_ical_url(VIEW_URL, session=session, export_variant_id=2) == ICAL_URL
    assert session.urls == [VIEW_URL, SOURCE_URL, action]
    assert session.post_data['GroupExportForm[variant_id]'] == '2'


def test_creates_export_link_through_tpu_save_form_when_source_modal_is_a_form():
    action_url = (
        'https://ro-rasp.tpu.ru/app/modal/update.html?class=export&kalendar=nUgbIg'
    )
    escaped_ical_url = ICAL_URL.replace('/', '\\/')
    session = FakeSession({
        VIEW_URL: response(
            b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg" '
            b'data-action="/app/modal/update.html?class=export&amp;kalendar=nUgbIg">'
        ),
        SOURCE_URL: response(b'<form>select an export variant</form>'),
        ('POST', action_url): response(
            f'{{"url":"{escaped_ical_url}"}}'.encode(),
        ),
    })

    assert discover_tpu_ical_url(VIEW_URL, session=session) == ICAL_URL
    assert session.post_data == {
        'GroupExportForm[kalendar]': 'nUgbIg',
        'GroupExportForm[variant_id]': '2',
        'GroupExportForm[agree]': '1',
    }


def test_resolves_relative_ical_url_returned_by_real_tpu_export_response():
    action_url = (
        'https://ro-rasp.tpu.ru/app/modal/update.html?class=export&kalendar=nUgbIg'
    )
    relative_url = '/export/ical.html?key=nUgbIg&now=2026-09-03&sig=private-signature'
    session = FakeSession({
        VIEW_URL: response(
            b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg" '
            b'data-action="/app/modal/update.html?class=export&amp;kalendar=nUgbIg">'
        ),
        SOURCE_URL: response(b'<form>select an export variant</form>'),
        ('POST', action_url): response(
            f'{{"url":"{relative_url}" ,"error":false}}'.encode(),
        ),
    })

    assert discover_tpu_ical_url(VIEW_URL, session=session) == (
        'https://ro-rasp.tpu.ru' + relative_url
    )


def test_accepts_a_tpu_page_pasted_as_a_markdown_link():
    assert normalize_tpu_group_page_url(f'[TPU group]({VIEW_URL})') == VIEW_URL


def test_export_diagnostic_redacts_an_unexpected_ical_link():
    from services.tpu_schedule_source import _safe_export_response_message

    message = _safe_export_response_message(
        f'Error while handling {ICAL_URL}'.encode(),
    )

    assert 'private-signature' not in message
    assert '[скрытая ссылка]' in message


def test_fetch_uses_discovered_link_but_result_does_not_expose_ical_key(tmp_path):
    session = FakeSession({
        VIEW_URL: response(b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg">'),
        SOURCE_URL: response(f'<a href="{ICAL_URL}">download</a>'.encode()),
        ICAL_URL: response(ics_payload()),
    })

    result = fetch_tpu_group_schedule(VIEW_URL, tmp_path / 'schedule.ics', session=session)

    assert result.source_url == VIEW_URL
    assert 'private-signature' not in result.source_url
    assert result.event_count == 1
    assert (tmp_path / 'schedule.ics').exists()
    normalized = Calendar.from_ical((tmp_path / 'schedule.ics').read_bytes())
    assert str(normalized.walk('VEVENT')[0]['UID']).startswith('tpu-')


def test_repeated_tpu_fetches_with_random_uids_produce_identical_schedule_identities(tmp_path):
    session = FakeSession({
        VIEW_URL: response(b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg">'),
        SOURCE_URL: response(f'<a href="{ICAL_URL}">download</a>'.encode()),
        ICAL_URL: response(ics_payload()),
    })
    path = tmp_path / 'schedule.ics'

    first = fetch_tpu_group_schedule(VIEW_URL, path, session=session)
    first_uid = str(Calendar.from_ical(path.read_bytes()).walk('VEVENT')[0]['UID'])
    session.responses[ICAL_URL] = response(ics_payload().replace(b'tpu-event', b'regenerated-uid'))
    second = fetch_tpu_group_schedule(VIEW_URL, path, session=session)
    second_uid = str(Calendar.from_ical(path.read_bytes()).walk('VEVENT')[0]['UID'])

    assert first_uid == second_uid
    assert first.content_hash == second.content_hash


def test_single_export_does_not_replace_snapshot_if_uid_normalization_fails(tmp_path):
    duplicate = Calendar.from_ical(ics_payload())
    second_event = Calendar.from_ical(ics_payload()).walk('VEVENT')[0]
    second_event['UID'] = 'regenerated'
    duplicate.add_component(second_event)
    session = FakeSession({
        VIEW_URL: response(b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=nUgbIg">'),
        SOURCE_URL: response(f'<a href="{ICAL_URL}">download</a>'.encode()),
        ICAL_URL: response(duplicate.to_ical()),
    })
    path = tmp_path / 'schedule.ics'
    path.write_bytes(b'known snapshot')

    with pytest.raises(UniversityScheduleFetchError, match='indistinguishable'):
        fetch_tpu_group_schedule(VIEW_URL, path, session=session)

    assert path.read_bytes() == b'known snapshot'


def _semantic_tpu_calendar(uid, *, summary='Архитектура ИС (ЛБ)', location='Ауд. 101',
                           description='Группа: 8И41-1', start=None, status='CONFIRMED',
                           sequence=0):
    calendar = Calendar()
    event = Event()
    event.add('uid', uid)
    event.add('summary', summary)
    event.add('location', location)
    event.add('description', description)
    event.add('dtstart', start or datetime(2026, 9, 3, 10, 25, tzinfo=timezone.utc))
    event.add('dtend', (start or datetime(2026, 9, 3, 10, 25, tzinfo=timezone.utc))
              + timedelta(minutes=90))
    event.add('status', status)
    event.add('sequence', sequence)
    calendar.add_component(event)
    return calendar


def _stable_tpu_uid(calendar, namespace='tpu:gruppa_41736:2026'):
    _normalize_tpu_event_uids(calendar, namespace)
    return str(calendar.walk('VEVENT')[0]['UID'])


def test_tpu_export_uid_is_stable_across_regenerated_uid_and_export_metadata():
    first = _semantic_tpu_calendar('export-a')
    second = _semantic_tpu_calendar('export-b', status='CANCELLED', sequence=17)

    first_uid = _stable_tpu_uid(first)
    second_uid = _stable_tpu_uid(second)

    assert first_uid == second_uid
    normalized_status_event = second.walk('VEVENT')[0]
    assert str(normalized_status_event['STATUS']) == 'CANCELLED'
    assert int(normalized_status_event['SEQUENCE']) == 17
    assert tpu_group_identity_namespace(VIEW_URL) == 'tpu:gruppa_41736:2026'
    assert tpu_group_identity_namespace(VIEW_URL.replace('/1/', '/7/')) == 'tpu:gruppa_41736:2026'
    assert _stable_tpu_uid(_semantic_tpu_calendar('export-a'), 'tpu:gruppa_41736:2027') != first_uid


def test_tpu_semantic_edits_and_parallel_subgroups_keep_distinct_identities():
    base = _stable_tpu_uid(_semantic_tpu_calendar('export-a'))
    changed_subject = _stable_tpu_uid(
        _semantic_tpu_calendar('export-b', summary='Физика (ЛБ)'),
    )
    changed_time = _stable_tpu_uid(
        _semantic_tpu_calendar('export-c', start=datetime(2026, 9, 3, 11, 25, tzinfo=timezone.utc)),
    )
    parallel_subgroup = _stable_tpu_uid(
        _semantic_tpu_calendar('export-d', description='Группа: 8И41-2'),
    )

    assert len({base, changed_subject, changed_time, parallel_subgroup}) == 4


def test_overlapping_tpu_exports_deduplicate_only_exact_semantic_occurrences():
    merged = _merge_tpu_calendars([
        _semantic_tpu_calendar('export-week-a'),
        _semantic_tpu_calendar('export-week-b'),
    ])
    _normalize_tpu_event_uids(merged, 'tpu:gruppa_41736:2026')

    assert len(merged.walk('VEVENT')) == 1


def test_tpu_semantic_uid_collision_fails_closed_without_collapsing_events():
    calendar = _semantic_tpu_calendar('export-a')
    duplicate = _semantic_tpu_calendar('export-b').walk('VEVENT')[0]
    calendar.add_component(duplicate)

    with pytest.raises(UniversityScheduleFetchError, match='indistinguishable'):
        _normalize_tpu_event_uids(calendar, 'tpu:gruppa_41736:2026')
    assert len(calendar.walk('VEVENT')) == 2


def test_auto_period_uses_the_other_page_when_configured_period_is_stale(tmp_path):
    alternate = alternate_tpu_group_page_url(VIEW_URL)
    source_one = 'https://ro-rasp.tpu.ru/app/modal/source.html?class=export&kalendar=one'
    source_two = 'https://ro-rasp.tpu.ru/app/modal/source.html?class=export&kalendar=two'
    ical_one = 'https://ro-rasp.tpu.ru/export/ical.html?key=one'
    ical_two = 'https://ro-rasp.tpu.ru/export/ical.html?key=two'

    def payload(start: datetime) -> bytes:
        calendar = Calendar()
        event = Event()
        event.add('uid', start.isoformat())
        event.add('summary', 'Пара')
        event.add('dtstart', start)
        event.add('dtend', start + timedelta(minutes=90))
        calendar.add_component(event)
        return calendar.to_ical()

    now = datetime(2026, 9, 9, 10, tzinfo=timezone.utc)
    session = FakeSession({
        VIEW_URL: response(
            b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=one">'
        ),
        alternate: response(
            b'<a data-source="/app/modal/source.html?class=export&amp;kalendar=two">'
        ),
        source_one: response(f'<a href="{ical_one}">'.encode()),
        source_two: response(f'<a href="{ical_two}">'.encode()),
        ical_one: response(payload(now - timedelta(days=14))),
        ical_two: response(payload(now + timedelta(days=2))),
    })

    result = fetch_tpu_group_schedule(
        VIEW_URL, tmp_path / 'schedule.ics', session=session,
        auto_period=True, now=now, export_variant_id=1,
    )

    assert result.source_url == alternate
    assert alternate in session.urls
    assert VIEW_URL not in session.urls


@pytest.mark.parametrize('day,week', [(1, 1), (6, 1), (7, 2), (9, 2), (14, 3), (28, 5)])
def test_academic_week_advances_each_monday(day, week):
    now = datetime(2026, 9, day, 10, tzinfo=timezone.utc)
    expected = VIEW_URL.replace('/1/view.html', f'/{week}/view.html')
    assert current_tpu_group_page_url(VIEW_URL, now) == expected
    assert current_tpu_group_page_url(expected, now) == expected


def test_academic_week_uses_tomsk_monday_boundary():
    now = datetime(2026, 9, 6, 17, tzinfo=timezone.utc)
    assert '/2026/2/' in current_tpu_group_page_url(VIEW_URL, now)


def calendar_payload(*starts: datetime) -> bytes:
    calendar = Calendar()
    for start in starts:
        event = Event()
        event.add('uid', start.isoformat())
        event.add('summary', 'Пара')
        event.add('dtstart', start)
        event.add('dtend', start + timedelta(minutes=90))
        calendar.add_component(event)
    return calendar.to_ical()


def test_parallel_exports_use_isolated_sessions_and_keep_week_order(tmp_path, monkeypatch):
    from services import tpu_schedule_source as source

    now = datetime(2026, 9, 1, 10, tzinfo=timezone.utc)
    weeks = {'current': now, 'next': now + timedelta(weeks=1)}
    both_started = Barrier(2)
    next_closed = ThreadEvent()
    clients = {}

    class CalendarSession(requests.Session):
        def get(self, url, **kwargs):
            assert url.endswith(self.label)
            if self.label == 'current':
                assert next_closed.wait(3)
            return response(calendar_payload(weeks[self.label]))

        def close(self):
            super().close()
            self.closed = True
            if self.label == 'next':
                next_closed.set()

    def discover(page, timeout, client, variant, label):
        clients[label] = client
        client.label = label
        both_started.wait(3)
        return f'https://ro-rasp.tpu.ru/export/ical.html?key={label}'

    monkeypatch.setattr(source, '_TpuSession', CalendarSession)
    monkeypatch.setattr(source, 'discover_tpu_ical_url', discover)
    path = tmp_path / 'schedule.ics'
    result = fetch_tpu_group_schedule(VIEW_URL, path, auto_period=True, now=now)
    assert result.event_count == 2
    assert clients['next'] is not clients['current']
    assert all(client.closed for client in clients.values())
    assert [e.decoded('dtstart') for e in Calendar.from_ical(path.read_bytes()).walk('VEVENT')] == list(weeks.values())


@pytest.mark.parametrize('timeout', [False, True], ids=['failed_week', 'total_timeout'])
def test_parallel_export_failure_preserves_snapshot_while_sibling_finishes(tmp_path, monkeypatch, timeout):
    from services import tpu_schedule_source as source

    started, release, finished = ThreadEvent(), ThreadEvent(), ThreadEvent()
    def fetch_week(page, label, timeout_seconds):
        if label == 'next' and not timeout:
            assert started.wait(3)
            raise UniversityScheduleFetchError('next export unavailable')
        started.set()
        try:
            assert release.wait(3)
            return Calendar.from_ical(ics_payload())
        finally:
            finished.set()

    monkeypatch.setattr(source, '_fetch_export_week', fetch_week)
    path = tmp_path / 'schedule.ics'
    path.write_bytes(b'known snapshot')
    expected = 'total wait limit' if timeout else 'next export unavailable'
    try:
        with pytest.raises(UniversityScheduleFetchError, match=expected):
            fetch_tpu_group_schedule(VIEW_URL, path, timeout_seconds=.05, auto_period=True)
        assert started.is_set() and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(3)
    assert path.read_bytes() == b'known snapshot'


def test_timed_out_pairs_keep_executor_queue_bounded_and_release_capacity(tmp_path, monkeypatch):
    from services import tpu_schedule_source as source

    full, release, lock = ThreadEvent(), ThreadEvent(), Lock()
    pages = []

    def fetch_week(page, label, timeout_seconds):
        with lock:
            pages.append(page)
            if len(pages) == 4:
                full.set()
        assert release.wait(3)
        return Calendar.from_ical(ics_payload())

    monkeypatch.setattr(source, '_fetch_export_week', fetch_week)
    submit = Mock(wraps=source._week_downloads.submit)
    monkeypatch.setattr(source._week_downloads, 'submit', submit)
    with ThreadPoolExecutor(2) as callers:
        active = [
            callers.submit(fetch_tpu_group_schedule, VIEW_URL.replace('41736', group),
                           tmp_path / group, timeout_seconds=.05, auto_period=True)
            for group in ['41736', '41737']
        ]
        try:
            assert full.wait(3)
            for job in active:
                with pytest.raises(UniversityScheduleFetchError, match='total wait limit'):
                    job.result(timeout=2)
            for _ in range(6):
                with pytest.raises(UniversityScheduleFetchError, match='total wait limit'):
                    fetch_tpu_group_schedule(VIEW_URL, tmp_path / 'retry', timeout_seconds=.002,
                                             auto_period=True)
            assert submit.call_count == 4
            assert not (tmp_path / 'retry').exists()
        finally:
            release.set()
    assert fetch_tpu_group_schedule(VIEW_URL, tmp_path / 'retry', auto_period=True).event_count == 1
    assert len(pages) == submit.call_count == 6


@pytest.mark.parametrize('failed_submit', [1, 2])
def test_submit_failure_returns_capacity_after_submitted_work_exits(tmp_path, monkeypatch, failed_submit):
    from services import tpu_schedule_source as source

    started, release = ThreadEvent(), ThreadEvent()
    original_submit = source._week_downloads.submit
    def submit(*args):
        if mock_submit.call_count == failed_submit:
            if failed_submit == 2:
                assert started.wait(3)
            raise RuntimeError('executor unavailable')
        return original_submit(*args)

    def fetch_week(page, label, timeout_seconds):
        started.set()
        assert release.wait(3)
        return Calendar.from_ical(ics_payload())

    mock_submit = Mock(side_effect=submit)
    monkeypatch.setattr(source, '_export_pairs', BoundedSemaphore(1))
    monkeypatch.setattr(source, '_fetch_export_week', fetch_week)
    monkeypatch.setattr(source._week_downloads, 'submit', mock_submit)
    path = tmp_path / 'schedule.ics'
    try:
        with pytest.raises(UniversityScheduleFetchError, match='week downloads unavailable'):
            fetch_tpu_group_schedule(VIEW_URL, path, auto_period=True)
        if failed_submit == 2:
            with pytest.raises(UniversityScheduleFetchError, match='total wait limit'):
                fetch_tpu_group_schedule(VIEW_URL, path, timeout_seconds=.005, auto_period=True)
        assert not path.exists()
    finally:
        release.set()
    assert fetch_tpu_group_schedule(VIEW_URL, path, auto_period=True).event_count == 1


@pytest.mark.parametrize('now,weeks', [
    (datetime(2026, 9, 25, 16, 59, tzinfo=timezone.utc), [4, 5]),  # Tomsk Friday
    (datetime(2026, 9, 25, 17, tzinfo=timezone.utc), [4, 5]),   # Tomsk Saturday
    (datetime(2026, 9, 26, 10, tzinfo=timezone.utc), [4, 5]),
    (datetime(2026, 9, 27, 16, 59, tzinfo=timezone.utc), [4, 5]),
    (datetime(2026, 9, 27, 17, tzinfo=timezone.utc), [5, 6]),   # Tomsk Monday
    (datetime(2026, 9, 28, 10, tzinfo=timezone.utc), [5, 6]),
    (datetime(2027, 1, 2, 10, tzinfo=timezone.utc), [18, 19]),
    (datetime(2026, 9, 26, 0), [4, 5]),  # naive timestamps retain local meaning
])
def test_automatic_two_week_exports_always_fetch_both_academic_pages(tmp_path, now, weeks):
    pages = [VIEW_URL.replace('/1/view.html', f'/{week}/view.html') for week in weeks]
    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key=week-{week}' for week in weeks]
    session = FakeSession({feed: response(ics_payload()) for feed in feeds})
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=feeds) as discover:
        result = fetch_tpu_group_schedule(
            VIEW_URL, tmp_path / 'schedule.ics', session=session, auto_period=True, now=now,
        )
    assert [call.args[0] for call in discover.call_args_list] == pages
    assert all(call.args[3] == 2 for call in discover.call_args_list)
    assert result.source_url == pages[0]
    assert result.event_count == 1


def test_weekend_exports_keep_weekend_and_next_two_weeks_with_stable_deduplication(tmp_path):
    now = datetime(2026, 9, 26, 6, tzinfo=timezone.utc)
    weekend = datetime(2026, 9, 26, 10, tzinfo=timezone.utc)
    shared = datetime(2026, 9, 30, 10, tzinfo=timezone.utc)
    final_sunday = datetime(2026, 10, 11, 10, tzinfo=timezone.utc)
    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key={index}' for index in (1, 2)]
    session = FakeSession({
        feeds[0]: response(calendar_payload(weekend, shared)),
        feeds[1]: response(calendar_payload(shared, final_sunday)),
    })
    output = tmp_path / 'schedule.ics'
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=feeds * 2) as discover:
        first = fetch_tpu_group_schedule(VIEW_URL, output, session=session, auto_period=True, now=now)
        first_content = output.read_bytes()
        second = fetch_tpu_group_schedule(first.source_url, output, session=session, auto_period=True, now=now)
    events = Calendar.from_ical(output.read_bytes()).walk('VEVENT')
    assert [event.decoded('DTSTART') for event in events] == [weekend, shared, final_sunday]
    assert first.event_count == second.event_count == 3
    assert first.content_hash == second.content_hash
    assert first_content == output.read_bytes()
    assert [call.args[0] for call in discover.call_args_list[:2]] == [
        call.args[0] for call in discover.call_args_list[2:]
    ]


def test_tpu_semantic_identity_accepts_text_ical_property_encoding():
    from services.tpu_schedule_source import _tpu_semantic_properties

    class TextProperty:
        def to_ical(self):
            return 'Лекция — аудитория 101'

    class Component:
        def property_items(self):
            return [('SUMMARY', TextProperty())]

    value = _tpu_semantic_properties(Component())
    assert 'd09bd0b5d0bad186d0b8d18f' in value


@pytest.mark.parametrize('day', [26, 28, 29])
@pytest.mark.parametrize('failure', ['download', 'invalid', 'noncalendar', 'conflict', 'discovery'])
def test_failed_supplemental_export_preserves_existing_snapshot(tmp_path, failure, day):
    import requests

    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key={index}' for index in (1, 2)]
    second = response(ics_payload())
    if failure == 'download':
        second.raise_for_status.side_effect = requests.HTTPError('failed')
    elif failure == 'invalid':
        second.content = b'not a calendar'
    elif failure == 'noncalendar':
        second.content = Calendar.from_ical(ics_payload()).subcomponents[0].to_ical()
    elif failure == 'conflict':
        calendar = Calendar.from_ical(ics_payload())
        calendar.subcomponents[0]['SUMMARY'] = 'Changed lesson'
        second.content = calendar.to_ical()
    session = FakeSession({feeds[0]: response(ics_payload()), feeds[1]: second})
    output = tmp_path / 'schedule.ics'
    output.write_bytes(b'known snapshot')
    discoveries = [feeds[0], UniversityScheduleFetchError('no link') if failure == 'discovery' else feeds[1]]
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=discoveries):
        with pytest.raises(UniversityScheduleFetchError):
            fetch_tpu_group_schedule(
                VIEW_URL, output, session=session, auto_period=True,
                now=datetime(2026, 9, day, 6, tzinfo=timezone.utc),
            )
    assert output.read_bytes() == b'known snapshot'


@pytest.mark.parametrize('empty_index', [0, 1])
def test_either_empty_holiday_export_is_valid_when_combined_feed_has_events(tmp_path, empty_index):
    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key={index}' for index in (1, 2)]
    session = FakeSession({
        feed: response(calendar_payload() if index == empty_index else ics_payload())
        for index, feed in enumerate(feeds)
    })
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=feeds):
        result = fetch_tpu_group_schedule(
            VIEW_URL, tmp_path / 'schedule.ics', session=session, auto_period=True,
            now=datetime(2026, 9, 26, 6, tzinfo=timezone.utc),
        )
    assert result.event_count == 1


def test_both_empty_exports_preserve_existing_snapshot(tmp_path):
    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key={index}' for index in (1, 2)]
    session = FakeSession({feed: response(calendar_payload()) for feed in feeds})
    output = tmp_path / 'schedule.ics'
    output.write_bytes(b'known snapshot')
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=feeds):
        with pytest.raises(UniversityScheduleFetchError, match='no events'):
            fetch_tpu_group_schedule(
                VIEW_URL, output, session=session, auto_period=True,
                now=datetime(2026, 9, 26, 6, tzinfo=timezone.utc),
            )
    assert output.read_bytes() == b'known snapshot'


@pytest.mark.parametrize('auto_period,variant', [(False, 2), (True, 1), (True, 3)])
def test_manual_export_options_keep_single_requested_export(tmp_path, auto_period, variant):
    session = FakeSession({ICAL_URL: response(ics_payload())})
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', return_value=ICAL_URL) as discover:
        fetch_tpu_group_schedule(
            VIEW_URL, tmp_path / 'schedule.ics', session=session, auto_period=auto_period,
            export_variant_id=variant, now=datetime(2026, 9, 26, 6, tzinfo=timezone.utc),
        )
    assert discover.call_count == 1
    assert discover.call_args.args[3] == variant
    expected_page = VIEW_URL.replace('/1/view.html', '/4/view.html') if auto_period else VIEW_URL
    assert discover.call_args.args[0] == expected_page


def test_merge_preserves_recurrence_instances_and_ignores_export_timestamps():
    first = Calendar.from_ical(ics_payload())
    first.subcomponents[0].add('dtstamp', datetime(2026, 9, 1, tzinfo=timezone.utc))
    second = Calendar.from_ical(ics_payload())
    second.subcomponents[0].add('dtstamp', datetime(2026, 9, 2, tzinfo=timezone.utc))
    instance = Calendar.from_ical(ics_payload()).subcomponents[0]
    instance.add('recurrence-id', datetime(2026, 9, 10, 10, 25, tzinfo=timezone.utc))
    second.add_component(instance)
    merged = _merge_tpu_calendars([first, second])
    assert len(merged.walk('VEVENT')) == 2


def test_merge_keeps_calendar_headers_and_original_export_events():
    first = Calendar.from_ical(ics_payload())
    first.add('x-wr-calname', 'ТПУ')
    first.walk('VEVENT')[0].add('dtstamp', datetime(2026, 9, 1, tzinfo=timezone.utc))
    second = Calendar.from_ical(ics_payload())
    second.walk('VEVENT')[0].add('dtstamp', datetime(2026, 9, 2, tzinfo=timezone.utc))
    original = first.to_ical(), second.to_ical()

    merged = _merge_tpu_calendars([first, second])
    assert merged.to_ical() == original[0]
    _normalize_tpu_event_uids(merged, tpu_group_identity_namespace(VIEW_URL))
    assert (first.to_ical(), second.to_ical()) == original


def test_academic_week_keeps_configured_year_across_new_year_and_explicit_anchor():
    now = datetime(2027, 1, 2, 10, tzinfo=timezone.utc)
    assert '/2026/18/' in current_tpu_group_page_url(VIEW_URL, now)
    assert '/2026/17/' in current_tpu_group_page_url(VIEW_URL, now, date(2026, 9, 7))


@pytest.mark.parametrize('url', [
    'http://ro-rasp.tpu.ru/gruppa_41736/2026/1/view.html',
    'https://example.test/gruppa_41736/2026/1/view.html',
    'https://ro-rasp.tpu.ru/user_123/2026/1/view.html',
])
def test_rejects_non_tpu_group_pages(url):
    with pytest.raises(ValueError, match='TPU source'):
        validate_tpu_group_page_url(url)


def test_monday_and_tuesday_refresh_keep_second_requested_page(tmp_path):
    """A partial first export must not silently become the whole snapshot."""
    feeds = [f'https://ro-rasp.tpu.ru/export/ical.html?key=page-{i}' for i in (5, 6)]
    first_week = datetime(2026, 9, 30, 5, tzinfo=timezone.utc)
    second_week = datetime(2026, 10, 7, 5, tzinfo=timezone.utc)
    session = FakeSession({
        feeds[0]: response(calendar_payload(first_week)),
        feeds[1]: response(calendar_payload(second_week)),
    })
    output = tmp_path / 'schedule.ics'
    with patch('services.tpu_schedule_source.discover_tpu_ical_url', side_effect=feeds * 2) as discover:
        monday = fetch_tpu_group_schedule(VIEW_URL, output, session=session, auto_period=True,
                                         now=datetime(2026, 9, 28, 5, tzinfo=timezone.utc))
        tuesday = fetch_tpu_group_schedule(VIEW_URL, output, session=session, auto_period=True,
                                          now=datetime(2026, 9, 29, 5, tzinfo=timezone.utc))
    assert monday.event_count == tuesday.event_count == 2
    assert monday.content_hash == tuesday.content_hash
    assert [event.decoded('DTSTART') for event in Calendar.from_ical(output.read_bytes()).walk('VEVENT')] == [first_week, second_week]
    assert [call.args[0] for call in discover.call_args_list] == [
        VIEW_URL.replace('/1/view.html', f'/{week}/view.html') for week in (5, 6, 5, 6)]
