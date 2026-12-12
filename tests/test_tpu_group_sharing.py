"""Offline checks of shared public TPU exports through the Telegram entrypoint."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from threading import Event, Lock
from unittest.mock import Mock

from icalendar import Calendar as ICalendar
import pytest

from services import closed_beta_runtime, tpu_preview_cache, tpu_schedule_source
from services.invited_beta_runtime import InvitedBot
from tests.test_closed_beta_runtime import Calendar, ICS, NOW, URL, confirmation
from tests.test_invited_beta import envelope, onboard


@pytest.fixture
def shared_tpu(tmp_path, monkeypatch):
    cache = tpu_preview_cache.TpuPreviewCache()
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', cache)
    calendars = {chat: Calendar() for chat in ('101', '202', '303')}
    bot = InvitedBot('synthetic', tmp_path, calendars.__getitem__,
                     partial(closed_beta_runtime.ClosedBetaApplication, now=lambda: NOW, enable_plan_updates=True),
                     open_registration=True)
    monkeypatch.setattr(bot, 'send_message', Mock())
    titles = {'41736': 'Алгебра', '41737': 'Физика'}
    calls = Counter()
    lock = Lock()

    def export_week(page, label, timeout_seconds):
        group = page.split('/gruppa_')[1].split('/')[0]
        with lock:
            calls[group, label] += 1
            title = titles[group]
        return ICalendar.from_ical(ICS.replace('ОС'.encode(), title.encode()))

    monkeypatch.setattr(tpu_schedule_source, '_fetch_export_week', export_week)
    try:
        yield bot, calendars, titles, calls
    finally:
        cache._executor.shutdown(wait=True)


def test_classmates_share_both_weeks_but_keep_own_settings(shared_tpu, monkeypatch):
    bot, calendars, titles, calls = shared_tpu
    started, joined, release = Event(), Event(), Event()
    export = tpu_schedule_source._fetch_export_week
    real_stage = tpu_preview_cache.preview_stage

    def wait_for_classmates(page, label, timeout_seconds):
        started.set()
        assert release.wait(5)
        return export(page, label, timeout_seconds)

    @contextmanager
    def stage(name):
        if name == 'tpu_cache_wait':
            joined.set()
        with real_stage(name):
            yield

    monkeypatch.setattr(tpu_schedule_source, '_fetch_export_week', wait_for_classmates)
    monkeypatch.setattr(tpu_preview_cache, 'preview_stage', stage)
    clock = Mock(wraps=tpu_preview_cache.monotonic)
    monkeypatch.setattr(tpu_preview_cache, 'monotonic', clock)
    for chat in calendars:
        assert bot.process_update(envelope(1, chat))['step'] == 'source'
    with ThreadPoolExecutor(2) as users:
        first = users.submit(bot.process_update, envelope(2, '101', '/connect_tpu ' + URL))
        try:
            assert started.wait(5)
            second = users.submit(bot.process_update, envelope(2, '202', URL.replace('/1/', '/2/')))
            assert joined.wait(5)
        finally:
            release.set()
        for response in (first.result(), second.result()):
            assert response['step'] == 'timezone' and titles['41736'] in response['text']
    pair = Counter({('41736', 'current'): 1, ('41736', 'next'): 1})
    assert calls == pair
    assert titles['41736'] in bot.process_update(envelope(3, '202', URL))['text']
    assert calls == pair
    other = bot.process_update(envelope(2, '303', URL.replace('41736', '41737')))
    assert titles['41737'] in other['text'] and titles['41736'] not in other['text']
    assert calls == pair + Counter({('41737', 'current'): 1, ('41737', 'next'): 1})

    titles['41736'] = 'Новый предмет'
    clock.return_value = clock() + tpu_preview_cache.TpuPreviewCache.TTL + 1
    assert titles['41736'] in bot.process_update(envelope(4, '101', URL))['text']
    assert calls == pair + pair + Counter({('41737', 'current'): 1, ('41737', 'next'): 1})
    for chat, zone in [('101', 'Asia/Tomsk'), ('202', 'Europe/Moscow')]:
        assert bot.process_update(envelope(5, chat, data='ob:timezone:' + zone))['step'] == 'calendar'
    assert [bot.applications[chat][1].profile.load().profile.timezone for chat in ('101', '202')] == [
        'Asia/Tomsk', 'Europe/Moscow']
    assert not any(calendar.writes for calendar in calendars.values())


def test_confirmation_rechecks_changed_group_before_calendar_write(shared_tpu):
    bot, calendars, titles, calls = shared_tpu
    onboard(bot, '101')
    preview = bot.process_update(envelope(101, '101', '/weekly_preview'))
    assert preview['buttons'] and not calendars['101'].writes
    before = calls.copy()
    titles['41736'] = 'Изменённый предмет'
    response = bot.process_update(envelope(102, '101', data=confirmation(preview)))
    assert calls - before == Counter({('41736', 'current'): 1, ('41736', 'next'): 1})
    assert 'preview' in response['text'] or 'предпросмотр' in response['text']
    assert not any(calendar.writes for calendar in calendars.values())
