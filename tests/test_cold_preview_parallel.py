from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from services import closed_beta_runtime
from services.adaptive_preparation_service import AdaptivePreparationService
from services.preview_timing import measure_preview
from services.published_plan_updates import PublishedPlanUpdates
from services.tpu_preview_cache import TpuPreviewCache
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_closed_beta_runtime import Calendar, ICS, confirmation
from tests.test_invited_beta import envelope, onboard, setup


@pytest.fixture
def unpublished_user(tmp_path, monkeypatch):
    bot, calendars, _ = setup(tmp_path)
    bot.invites.set_access('101', True)
    onboard(bot)
    app = bot.applications['101'][1]
    app.updates = PublishedPlanUpdates(app)
    calendar = calendars['101']
    source = closed_beta_runtime.PilotSource(app.source.state_store)
    monkeypatch.setattr(app, 'source', source)
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', TpuPreviewCache())
    assert not app.operations.load_all() and not calendar.writes
    return bot, app, calendar, source


def test_unpublished_preview_overlaps_tpu_with_google_initialization_listing_and_events(unpublished_user, monkeypatch):
    bot, app, calendar, source = unpublished_user
    calendar.is_initialized = False
    calendar.config = {'initialize_calendar': False, 'allow_interactive_auth': False}
    calendar.calendars['personal'] = 'personal'
    tpu_started, events_started, source_reconciled = Event(), Event(), Event()
    release_tpu, release_google = Event(), Event()
    google_calls = []
    source_threads = []
    visible_calendars = calendar.list_visible_calendars
    calendar_events = calendar.list_events_in_calendar

    def fetch(_url, _now):
        tpu_started.set()
        assert release_tpu.wait(10)
        return ICS

    async def initialize():
        assert tpu_started.wait(5)
        google_calls.append(('initialize', get_ident()))
        calendar.is_initialized = True
        return True

    def list_calendars():
        google_calls.append(('list', get_ident()))
        return visible_calendars()

    def read_events(identifier, *horizon):
        google_calls.append(('events', get_ident()))
        if identifier == 'personal':
            assert len(horizon) == 2
            events_started.set()
            assert release_google.wait(10)
        return calendar_events(identifier, *horizon)

    reconcile = app._reconcile_plan_inputs

    def reconcile_source(*args, **kwargs):
        source_threads.append(get_ident())
        result = reconcile(*args, **kwargs)
        source_reconciled.set()
        return result

    export = Mock(side_effect=fetch)
    monkeypatch.setattr(source, '_fetch', export)
    monkeypatch.setattr(calendar, 'initialize', initialize)
    monkeypatch.setattr(calendar, 'list_visible_calendars', list_calendars)
    monkeypatch.setattr(calendar, 'list_events_in_calendar', read_events)
    monkeypatch.setattr(app, '_reconcile_plan_inputs', reconcile_source)

    with ThreadPoolExecutor(max_workers=1) as telegram:
        preview = telegram.submit(bot.process_update, envelope(101, text='/weekly_preview'))
        try:
            assert events_started.wait(5), 'All three Calendar stages should start while TPU waits'
            assert not preview.done()
            release_tpu.set()
            assert source_reconciled.wait(5), 'Source reconciliation should proceed while events are being read'
            assert not preview.done()
        finally:
            release_tpu.set()
            release_google.set()
        reply = preview.result(timeout=5)

    assert confirmation(reply).startswith('pilot:apply:')
    assert [phase for phase, _ in google_calls] == ['initialize', 'list', 'events']
    assert len({thread for _, thread in google_calls}) == 1
    assert google_calls[0][1] != source_threads[0]
    export.assert_called_once()
    assert not app.operations.load_all() and not calendar.writes

    # Approval observes TPU again and still performs its own Calendar reads.
    result = bot.process_update(envelope(102, data=confirmation(reply)))
    assert 'План опубликован' in result['text']
    assert export.call_count == 2
    assert [phase for phase, _ in google_calls[3:5]] == ['list', 'events']
    assert all(thread == source_threads[-1] for _, thread in google_calls[3:])


@pytest.mark.parametrize(('tpu_fails', 'calendar_result', 'expected'), [
    (True, 'unavailable', 'Не удалось загрузить расписание ТПУ'),
    (False, 'unavailable', 'Google Calendar временно недоступен'),
    (False, 'disconnected', 'Сначала подключи Google Calendar'),
    (False, 'empty', 'Подготовки'),
])
def test_unpublished_preview_keeps_source_first_errors_and_accepts_empty_calendar_list(
        unpublished_user, monkeypatch, tpu_fails, calendar_result, expected):
    bot, app, calendar, source = unpublished_user
    google_checked = Event()

    def list_calendars():
        google_checked.set()
        if calendar_result == 'unavailable':
            raise HttpError(Response({'status': '503'}), b'{}')
        return []

    if calendar_result == 'disconnected':
        calendar.is_initialized = False
        calendar.config = {'initialize_calendar': False, 'allow_interactive_auth': False}

        async def initialize():
            google_checked.set()
            return False

        monkeypatch.setattr(calendar, 'initialize', initialize)

    def fetch(_url, _now):
        assert google_checked.wait(5)
        if tpu_fails:
            raise UniversityScheduleFetchError('synthetic TPU failure')
        return ICS

    list_once = Mock(side_effect=list_calendars)
    read_events = Mock(side_effect=AssertionError('No calendar requires an events read'))
    export = Mock(side_effect=fetch)
    monkeypatch.setattr(calendar, 'list_visible_calendars', list_once)
    monkeypatch.setattr(calendar, 'list_events_in_calendar', read_events)
    monkeypatch.setattr(source, '_fetch', export)

    reply = bot.process_update(envelope(101, text='/weekly_preview'))

    assert expected in reply['text']
    assert bool(app.pending) is (calendar_result == 'empty')
    assert not app.operations.load_all() and not calendar.writes
    export.assert_called_once()
    assert list_once.call_count == (0 if calendar_result == 'disconnected' else 1)
    read_events.assert_not_called()


def test_unpublished_source_failure_skips_calendar_listing_after_initialization(unpublished_user, monkeypatch):
    bot, app, calendar, source = unpublished_user
    calendar.is_initialized = False
    calendar.config = {'initialize_calendar': False, 'allow_interactive_auth': False}
    initialization_started = Event()
    abort_signals = []
    connect = app._connection_calendars

    def connect_calendars(*, abandon=None):
        abort_signals.append(abandon)
        return connect(abandon=abandon)

    async def initialize():
        initialization_started.set()
        assert abort_signals[0].wait(5)
        return True

    def fetch(_url, _now):
        assert initialization_started.wait(5)
        raise UniversityScheduleFetchError('synthetic TPU failure')

    list_once = Mock(wraps=calendar.list_visible_calendars)
    monkeypatch.setattr(app, '_connection_calendars', connect_calendars)
    monkeypatch.setattr(calendar, 'initialize', initialize)
    monkeypatch.setattr(calendar, 'list_visible_calendars', list_once)
    monkeypatch.setattr(source, '_fetch', fetch)

    reply = bot.process_update(envelope(101, text='/weekly_preview'))
    assert 'Не удалось загрузить расписание ТПУ' in reply['text']
    list_once.assert_not_called()


def test_initial_placement_reuse_refreshes_calendar_recomputes_busy_blocks_and_reissues_approval(
        unpublished_user, monkeypatch):
    bot, app, calendar, source = unpublished_user
    calendar.calendars['personal'] = 'personal'
    place_items = Mock(wraps=AdaptivePreparationService._place_items)
    busy_read = Mock(wraps=calendar.list_events_in_calendar)
    enrichment = Mock(wraps=app.learning.enrich_blocks)
    export = Mock(return_value=ICS)
    monkeypatch.setattr(AdaptivePreparationService, '_place_items', staticmethod(place_items))
    monkeypatch.setattr(calendar, 'list_events_in_calendar', busy_read)
    monkeypatch.setattr(app.learning, 'enrich_blocks', enrichment)
    monkeypatch.setattr(source, '_fetch', export)

    first = bot.process_update(envelope(101, text='/weekly_preview'))
    first_block, = app.pending[2].blocks
    repeat = bot.process_update(envelope(102, text='/weekly_preview'))
    repeated_block, = app.pending[2].blocks
    assert confirmation(first) != confirmation(repeat)
    assert (repeated_block.start, repeated_block.end) == (first_block.start, first_block.end)
    place_items.assert_called_once()
    assert busy_read.call_count == enrichment.call_count == 2

    calendar.remote['personal', 'external'] = {
        'id': 'external', 'summary': 'Meeting', 'start': {'dateTime': first_block.start.isoformat()},
        'end': {'dateTime': first_block.end.isoformat()},
    }
    changed = bot.process_update(envelope(103, text='/weekly_preview'))
    changed_block, = app.pending[2].blocks
    assert confirmation(changed) not in {confirmation(first), confirmation(repeat)}
    assert changed_block.end <= first_block.start or changed_block.start >= first_block.end
    assert place_items.call_count == 2
    assert busy_read.call_count == enrichment.call_count == 3
    export.assert_called_once()

    app.preview(background=True)
    assert place_items.call_count == 3
    assert busy_read.call_count == enrichment.call_count == 4
    assert export.call_count == 2
    assert not app.operations.load_all() and not calendar.writes


@pytest.fixture
def published_user(tmp_path, monkeypatch):
    bot, calendars, _ = setup(tmp_path)
    bot.invites.set_access('101', True)
    onboard(bot)
    app = bot.applications['101'][1]
    app.updates = PublishedPlanUpdates(app)
    preview = bot.process_update(envelope(101, text='/weekly_preview'))
    published = bot.process_update(envelope(102, data=confirmation(preview)))
    assert 'опубликован' in published['text']
    operations = app.operations.load_all()
    bound_id = next(iter(operations.values())).published_plan['calendar_id']
    calendar = calendars['101']
    before_writes = list(calendar.writes)
    before_remote = deepcopy(calendar.remote)

    cache = TpuPreviewCache()
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', cache)
    try:
        yield bot, app, calendar, bound_id
    finally:
        assert calendar.writes == before_writes
        assert calendar.remote == before_remote
        assert app.operations.load_all() == operations


@pytest.fixture
def builtin_source(published_user, monkeypatch):
    _, app, _, _ = published_user
    source = closed_beta_runtime.PilotSource(app.source.state_store)
    monkeypatch.setattr(app, 'source', source)
    return source


@pytest.mark.parametrize('authenticated', [True, False])
def test_bound_preview_reports_google_initialization_before_tpu(
        published_user, builtin_source, tmp_path, monkeypatch, caplog, authenticated):
    bot, app, calendar, _ = published_user
    calendar.is_initialized = False
    calendar.config = {'initialize_calendar': False, 'allow_interactive_auth': False}
    calendar.token_path = tmp_path / 'synthetic-token.json'
    calendar.token_path.touch()
    snapshot = app.snapshot.path.read_bytes()
    export = Mock(return_value=ICS)
    prefetch = Mock(wraps=app._prefetch_active_tpu_export)

    async def initialize():
        prefetch.assert_not_called()
        calendar.is_initialized = authenticated
        return authenticated

    monkeypatch.setattr(calendar, 'initialize', initialize)
    monkeypatch.setattr(builtin_source, '_fetch', export)
    monkeypatch.setattr(app, '_prefetch_active_tpu_export', prefetch)

    update = envelope(103, text='/update_schedule')
    caplog.set_level('INFO', logger='services.preview_timing')
    with measure_preview(update):
        reply = bot.process_update(update)

    assert not reply['buttons'] and app.pending is None
    if authenticated:
        assert 'уже опубликован' in reply['text']
        prefetch.assert_called_once_with()
        export.assert_called_once()
    else:
        assert 'Сначала подключи Google Calendar' in reply['text']
        prefetch.assert_not_called()
        export.assert_not_called()
        assert app.snapshot.path.read_bytes() == snapshot
    assert 'calendar_initialize_ms=' in caplog.text
    assert 'calendar_initialize_count=1' in caplog.text


def test_cold_tpu_fetch_overlaps_bound_google_lookup_and_five_previews_reuse_export(
    published_user, builtin_source, monkeypatch,
):
    bot, app, calendar, bound_id = published_user
    app._last_calendar_list = None
    tpu_started, google_started, release = Event(), Event(), Event()

    def fetch(url, now):
        assert '/gruppa_41736/' in url
        assert now.tzinfo is not None
        tpu_started.set()
        assert release.wait(10)
        return ICS

    def lookup(hints, start, end):
        assert start < end
        google_started.set()
        assert release.wait(10)
        return calendar.list_visible_calendars(), {}

    fetch_export = Mock(side_effect=fetch)
    bound_lookup = Mock(side_effect=lookup)
    monkeypatch.setattr(builtin_source, '_fetch', fetch_export)
    monkeypatch.setattr(Calendar, 'prefetch_preview_availability', bound_lookup, raising=False)

    with ThreadPoolExecutor(max_workers=1) as telegram:
        cold = telegram.submit(bot.process_update, envelope(103, text='/update_schedule'))
        try:
            assert google_started.wait(5), 'Google bound lookup did not start'
            assert tpu_started.wait(5), 'TPU fetch did not start while Google lookup was blocked'
            assert not cold.done()
        finally:
            release.set()
        reply = cold.result(timeout=5)

    assert 'уже опубликован' in reply['text']
    assert not reply['buttons'] and app.pending is None
    fetch_export.assert_called_once()
    assert bound_lookup.call_args.args[0] == []
    for update_id in range(104, 109):
        assert bot.process_update(envelope(update_id, text='/update_schedule')) == reply
    fetch_export.assert_called_once()
    assert bound_lookup.call_count == 6
    assert [call.args[0] for call in bound_lookup.call_args_list[1:]] == [[bound_id]] * 5
    assert app.pending is None


def test_google_bound_lookup_error_leaves_published_state_untouched(
    published_user, builtin_source, monkeypatch,
):
    bot, app, _, _ = published_user
    app._last_calendar_list = None
    snapshot = app.snapshot.path.read_bytes()

    def lookup(hints, _start, _end):
        assert hints == []
        raise HttpError(Response({'status': '503'}), b'{}')

    monkeypatch.setattr(builtin_source, '_fetch', Mock(return_value=ICS.replace(b'20260924', b'20260925')))
    bound_lookup = Mock(side_effect=lookup)
    monkeypatch.setattr(Calendar, 'prefetch_preview_availability', bound_lookup, raising=False)

    reply = bot.process_update(envelope(103, text='/update_schedule'))

    assert 'Google Calendar временно недоступен' in reply['text']
    assert 'Calendar не изменялся' in reply['text']
    assert not reply['buttons'] and app.pending is None
    assert app.snapshot.path.read_bytes() == snapshot
    bound_lookup.assert_called_once()


def test_injected_tpu_fetcher_is_not_shared_through_the_group_cache(published_user, monkeypatch):
    bot, app, _, _ = published_user
    fetch_export = Mock(wraps=app.source.fetcher)

    def lookup(calendar, _hints, _start, _end):
        return calendar.list_visible_calendars(), {}

    monkeypatch.setattr(app.source, 'fetcher', fetch_export)
    monkeypatch.setattr(Calendar, 'prefetch_preview_availability', lookup, raising=False)

    first = bot.process_update(envelope(103, text='/update_schedule'))
    second = bot.process_update(envelope(104, text='/update_schedule'))

    assert 'уже опубликован' in first['text']
    assert second == first
    assert fetch_export.call_count == 2
    assert all(call.kwargs == {'auto_period': True, 'export_variant_id': 2}
               for call in fetch_export.call_args_list)
