from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from services import closed_beta_runtime
from services.published_plan_updates import PublishedPlanUpdates
from services.tpu_preview_cache import TpuPreviewCache
from tests.test_closed_beta_runtime import Calendar, ICS, confirmation
from tests.test_invited_beta import envelope, onboard, setup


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
