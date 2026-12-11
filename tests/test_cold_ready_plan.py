from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import logging
from threading import Event, current_thread
from unittest.mock import Mock

import pytest

from services import closed_beta_runtime
from services.adaptive_preparation_service import DraftOperation, PreparationPlacementCache
from services.invited_beta_runtime import InvitedBot
from services.preview_timing import measure_preview, record_google_read, record_stage
from services.published_plan_updates import PublishedPlanUpdates
from services.tpu_preview_cache import TpuPreviewCache
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_closed_beta_runtime import ICS, NOW, confirmation
from tests.test_invited_beta import envelope, onboard, setup


def classes(count):
    rows = []
    for index in range(count - 1):
        start = NOW.replace(hour=13, minute=25) + timedelta(days=index + 1)
        end = start + timedelta(minutes=80)
        kind = 'ПР' if index < 5 or index == 7 else 'ЛК'
        rows.extend(('BEGIN:VEVENT', f'UID:cold-ready-{index}', f'DTSTART:{start:%Y%m%dT%H%M%S}',
                     f'DTEND:{end:%Y%m%dT%H%M%S}', f'SUMMARY:Предмет {index} ({kind})', 'END:VEVENT'))
    return ICS.replace(b'END:VCALENDAR', '\r\n'.join([*rows, 'END:VCALENDAR']).encode())


@pytest.fixture
def prepared_users(tmp_path, monkeypatch):
    # process_update sends progress synchronously, including on a restarted bot.
    # Keep both users and every bot instance in this fixture offline.
    monkeypatch.setattr(InvitedBot, 'send_message', Mock())
    bot, calendars, content = setup(tmp_path)
    for chat_id in calendars:
        bot.invites.set_access(chat_id, True)
        onboard(bot, chat_id)
        calendars[chat_id].calendars['personal'] = 'Личный'
    content['ics'] = classes(8)
    for chat_id in calendars:
        app = bot.applications[chat_id][1]
        app.updates = PublishedPlanUpdates(app)
        if chat_id == '202':
            store = app.source.state_store
            product = store.load(app.account.id)
            active = product.sources[product.active_source_id]
            product.sources[active.id] = replace(active, location=active.location.replace('41736', '41737'))
            store.save(product)
        settings = app.profile.load()
        app.profile.save(replace(settings, profile=replace(settings.profile, lecture_minutes=0)))
        app._source_only_inputs()
    cache = TpuPreviewCache()
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', cache)
    try:
        yield bot, calendars, content
    finally:
        cache._executor.shutdown(wait=True)


@pytest.mark.parametrize(('replacement', 'fresh_count', 'preparation_count', 'placements'), [
    (False, 8, 5, 1),
    (True, 8, 5, 1),
    (True, 9, 6, 2),
    (True, None, None, 1),
])
def test_cold_preview_after_restart_uses_only_exact_placement_from_verified_inputs(
        prepared_users, monkeypatch, replacement, fresh_count, preparation_count, placements):
    bot, calendars, _ = prepared_users
    calendar = calendars['101']
    app = bot.applications['101'][1]
    unavailable_slot = None
    if replacement:
        calendar.calendars['replacement'] = 'Учёба'
        app.operations.save(DraftOperation(
            id='replacement', status='confirmed', blocks=[], content_hash='previous-plan', calendar_id='replacement',
            published_plan={'calendar_id': 'replacement', 'replacement_needs_publication': True, 'rows': {}},
        ))
    else:
        # A newly busy slot, absent from the saved schedule, must be avoided
        # even by the tentative placement.
        settings, now, events, _, _ = app._source_only_inputs()
        old_block = app._initial_plan_draft(settings, now, events, [], placement_cache=None).blocks[0]
        unavailable_slot = old_block.start, old_block.end
        calendar.remote['personal', 'meeting'] = {
            'id': 'meeting', 'summary': 'Встреча', 'start': {'dateTime': old_block.start.isoformat()},
            'end': {'dateTime': old_block.end.isoformat()},
        }

    # Restart drops in-memory plan placement and preserves only durable data.
    restarted = InvitedBot('synthetic', bot.invites.root, bot.adapter_factory, bot.application_factory)
    factory = restarted.application_factory
    candidate_ready, release_tpu = Event(), Event()
    observations = []
    remember = PreparationPlacementCache.remember

    def observe(cache, key, placement):
        remember(cache, key, placement)
        worker = current_thread().name.startswith('preview-placement')
        observations.append(worker)
        if worker:
            candidate_ready.set()

    def fetch(_page, _now):
        assert release_tpu.wait(10)
        if fresh_count is None:
            raise UniversityScheduleFetchError('synthetic TPU failure')
        return classes(fresh_count)

    export = Mock(side_effect=fetch)

    def create(*args):
        app = factory(*args)
        app.updates = PublishedPlanUpdates(app)
        app.source = closed_beta_runtime.PilotSource(app.source.state_store)
        monkeypatch.setattr(app.source, '_fetch', export)
        return app

    monkeypatch.setattr(PreparationPlacementCache, 'remember', observe)
    monkeypatch.setattr(restarted, 'application_factory', create)
    command = '/update_schedule' if replacement else '/weekly_preview'
    with ThreadPoolExecutor(1) as telegram:
        planned = telegram.submit(restarted.process_update, envelope(101, text=command))
        try:
            assert candidate_ready.wait(5)
            assert not planned.done()
            app = restarted.applications['101'][1]
            assert app.pending is None
        finally:
            release_tpu.set()
        ready = planned.result(timeout=5)

    restarted.send_message.assert_called_once_with('101', restarted.PREVIEW_ACK)
    assert observations == [True] + [False] * (placements - 1)
    assert not calendar.writes
    export.assert_called_once()
    if fresh_count is None:
        assert 'Не удалось загрузить расписание ТПУ' in ready['text']
        assert not ready['buttons'] and app.pending is None
        return
    assert confirmation(ready)
    assert (app.plan_ui.view['classes'], app.plan_ui.view['preparations']) == (fresh_count, preparation_count)
    if unavailable_slot:
        left, right = unavailable_slot
        assert all(block.end <= left or block.start >= right for block in app.pending[2].blocks)

    # The normal path constructs the same final output with an empty placement cache.
    app._initial_preparation_placement = PreparationPlacementCache()
    app._replacement_preparation_placement = PreparationPlacementCache()
    first_pending = app.pending[3] if replacement else replace(app.pending[2], id='initial')
    again = restarted.process_update(envelope(102, text=command))
    next_pending = app.pending[3] if replacement else replace(app.pending[2], id='initial')
    assert ready['text'] == again['text']
    assert first_pending == next_pending
    assert confirmation(ready) != confirmation(again)
    export.assert_called_once()


def test_pending_candidate_does_not_delay_or_leak_into_another_users_plan(prepared_users, monkeypatch):
    bot, calendars, content = prepared_users
    first, second = (bot.applications[chat][1] for chat in ('101', '202'))
    first.source = closed_beta_runtime.PilotSource(first.source.state_store)
    second.source = closed_beta_runtime.PilotSource(second.source.state_store)
    placing, release_tpu, release_candidate, finished, second_calendar_ready, release_second_tpu = (
        Event() for _ in range(6))

    def fetch(_page, _now):
        assert release_tpu.wait(10)
        return content['ics']

    original = first._initial_plan_draft
    warm_for_second = second._start_preparation_candidate

    def calendar_ready(*args, **kwargs):
        warm_for_second(*args, **kwargs)
        second_calendar_ready.set()

    def fetch_second(_page, _now):
        assert release_second_tpu.wait(10)
        return content['ics']

    def place(*args, **kwargs):
        if current_thread().name.startswith('preview-placement'):
            placing.set()
            assert release_candidate.wait(10)
            try:
                return original(*args, **kwargs)
            finally:
                finished.set()
        return original(*args, **kwargs)

    settings = second.profile.load()
    second.profile.save(replace(settings, profile=replace(settings.profile, practical_minutes=30)))
    first_export = Mock(side_effect=fetch)
    second_export = Mock(side_effect=fetch_second)
    monkeypatch.setattr(first.source, '_fetch', first_export)
    monkeypatch.setattr(second.source, '_fetch', second_export)
    monkeypatch.setattr(first, '_initial_plan_draft', place)
    monkeypatch.setattr(second, '_start_preparation_candidate', calendar_ready)
    with ThreadPoolExecutor(2) as telegram:
        first_result = telegram.submit(bot.process_update, envelope(101, '101', '/weekly_preview'))
        try:
            assert placing.wait(5)
            second_result = telegram.submit(bot.process_update, envelope(101, '202', '/weekly_preview'))
            assert second_calendar_ready.wait(5)
            release_second_tpu.set()
            assert confirmation(second_result.result(timeout=5))
            assert second.pending[2].blocks and {block.minutes for block in second.pending[2].blocks} == {30}
            assert first.pending is None
            release_tpu.set()
            assert confirmation(first_result.result(timeout=5))
            assert first.pending[2].blocks and {block.minutes for block in first.pending[2].blocks} == {60}
        finally:
            release_tpu.set()
            release_candidate.set()
            release_second_tpu.set()
        assert finished.wait(5)
    assert not any(calendar.writes for calendar in calendars.values())
    first_export.assert_called_once()
    second_export.assert_called_once()


def test_preview_tpu_timing_reports_compact_stage_counts_and_preserves_google_metrics(caplog):
    update = envelope(101, text='/update_schedule Personal information')
    with caplog.at_level(logging.INFO, logger='services.preview_timing'):
        with measure_preview(update):
            record_stage('tpu_fetch_wait', .620)
            record_stage('dispatch_access', .130)
            record_stage('source_inputs', .760)
            record_stage('tpu_current_group_get', .160)
            record_stage('tpu_next_group_get', .140)
            record_stage('tpu_next_group_get', .110)
            record_stage('tpu_http_get', .150)
            record_stage('tpu_http_get', .180)
            record_stage('tpu_http_post', .125)
            record_stage('tpu_current_next_parse_merge', .030)
            record_stage('tpu_current_next_validation', .020)
            record_stage('speculative_placement', .300)
            candidate = PreparationPlacementCache()
            candidate.remember('matching key', 'placement')
            actual_cache = PreparationPlacementCache()
            actual_cache.offer(candidate)
            assert actual_cache.get('matching key') == 'placement'
            record_google_read('discovery', fused=1, visible=2)
        with measure_preview(update):
            record_stage('tpu_cache_hit', 0)
        with measure_preview(update):
            record_stage('tpu_http_get', .160)
            record_stage('tpu_cache_hit', 0)
    miss, hit, hit_after_request = [line for line in caplog.messages if line.startswith('Preview TPU')]
    assert len(miss.encode()) <= 512
    assert 'cache=miss http_get=2 http_post=1 stages=count/ms' in miss
    assert 'current=group_get:1/160' in miss and 'next=group_get:2/250' in miss
    assert 'merge=1/30 validation=1/20 placement=1/300 placement_accepted=1' in miss
    assert hit == 'Preview TPU command=/update_schedule cache=hit http_get=0 http_post=0'
    assert hit_after_request == 'Preview TPU command=/update_schedule cache=hit http_get=1 http_post=0'
    assert 'Personal information' not in miss
    detail, = [line for line in caplog.messages if line.startswith('Preview detail')]
    assert 'dispatch_access_ms=130' in detail and len(detail.encode()) <= 512
    assert 'Preview Google discovery mode=fused visible=2 reused=0 hints=none' in caplog.messages
