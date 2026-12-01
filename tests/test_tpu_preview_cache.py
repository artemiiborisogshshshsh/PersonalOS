from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock
from unittest.mock import Mock, patch

import pytest

from services import tpu_preview_cache as module


PAGE = 'https://ro-rasp.tpu.ru/gruppa_41736/2026/1/view.html'


def test_shared_cache_uses_effective_week_and_expires():
    cache = module.TpuPreviewCache()
    load = Mock(side_effect=[b'first', b'other group', b'fresh'])
    with patch.object(module, 'monotonic', return_value=100) as clock:
        assert cache.get(PAGE, load) == b'first'
        assert cache.get(PAGE.replace('/1/', '/2/'), load) == b'first'
        assert cache.get(PAGE.replace('41736', '41737'), load) == b'other group'
        clock.return_value += 900
        assert cache.get(PAGE, load) == b'fresh'
    assert load.call_count == 3


def test_concurrent_preview_shares_fetch_and_failed_fetch_can_retry():
    cache = module.TpuPreviewCache()
    entered, release = Event(), Event()

    def fetch(_page, _now):
        entered.set()
        assert release.wait(5)
        return b'schedule'

    load = Mock(side_effect=fetch)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(cache.get, PAGE, load)
        assert entered.wait(5)
        second = workers.submit(cache.get, PAGE, load)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5) == b'schedule'
    load.assert_called_once()

    other = PAGE.replace('41736', '41737')
    with pytest.raises(ValueError, match='offline'):
        cache.get(other, Mock(side_effect=ValueError('offline')))
    assert cache.get(other, Mock(return_value=b'recovered'), fresh=True) == b'recovered'


def test_total_wait_is_bounded_and_next_preview_can_use_completed_fetch():
    from services.university_schedule_source import UniversityScheduleFetchError

    cache = module.TpuPreviewCache()
    cache.FETCH_TIMEOUT = 0.05
    started, release = Event(), Event()

    def slow_load(_page, _now):
        started.set()
        assert release.wait(5)
        return b'schedule'

    load = Mock(side_effect=slow_load)
    try:
        for _ in range(2):
            with pytest.raises(UniversityScheduleFetchError, match='total wait limit'):
                cache.get(PAGE, load)
            assert started.is_set()
        load.assert_called_once()
    finally:
        release.set()
    cache.FETCH_TIMEOUT = 5
    assert cache.get(PAGE, load) == b'schedule'
    load.assert_called_once()


@pytest.mark.parametrize('old_fails', [True, False])
def test_mandatory_rechecks_share_one_successor_after_an_older_read(monkeypatch, old_fails):
    cache = module.TpuPreviewCache()
    entered, release, both_waiting = Event(), Event(), Event()
    lock, waiters = Lock(), []

    @contextmanager
    def observe(stage):
        if stage == 'tpu_cache_wait':
            with lock:
                waiters.append(stage)
                if len(waiters) == 2:
                    both_waiting.set()
        yield

    def old_read(page, now):
        entered.set()
        assert release.wait(5)
        if old_fails:
            raise ValueError('old request failed')
        return b'old'

    monkeypatch.setattr(module, 'preview_stage', observe)
    fresh_load = Mock(return_value=b'new')
    with ThreadPoolExecutor(3) as clients:
        old = clients.submit(cache.get, PAGE, old_read)
        try:
            assert entered.wait(5)
            checks = [clients.submit(cache.read, PAGE, fresh_load) for _ in range(2)]
            assert both_waiting.wait(5)
            fresh_load.assert_not_called()
        finally:
            release.set()
        assert [check.result(5) for check in checks] == [b'new', b'new']
        if old_fails:
            with pytest.raises(ValueError):
                old.result(5)
        else:
            assert old.result(5) == b'old'
    fresh_load.assert_called_once()
    assert cache.get(PAGE, old_read) == b'new'


def test_maintenance_scan_reuses_only_observations_from_this_scan():
    cache = module.TpuPreviewCache()
    load = Mock(side_effect=[b'preview', b'first scan', b'pre-write', b'next scan'])
    assert cache.get(PAGE, load) == b'preview'
    with module.tpu_background_wave():
        with module.shared_tpu_observation(background=True):
            assert cache.read(PAGE, load) == b'first scan'
        with module.tpu_background_wave(), module.shared_tpu_observation(background=True):
            assert cache.read(PAGE, load) == b'first scan'
        assert cache.read(PAGE, load) == b'pre-write'
        with module.shared_tpu_observation(background=True):
            assert cache.read(PAGE, load) == b'pre-write'
    with module.tpu_background_wave(), module.shared_tpu_observation(background=True):
        assert cache.read(PAGE, load) == b'next scan'
    assert load.call_count == 4


def test_failed_group_is_tried_once_per_scan_and_next_scan_recovers():
    from services.university_schedule_source import UniversityScheduleFetchError

    cache = module.TpuPreviewCache()
    load = Mock(side_effect=[UniversityScheduleFetchError('offline'), b'other group', b'recovered'])
    with module.tpu_background_wave(), module.shared_tpu_observation(background=True):
        for _ in range(3):
            with pytest.raises(UniversityScheduleFetchError):
                cache.read(PAGE, load)
        assert cache.read(PAGE.replace('41736', '41737'), load) == b'other group'
    with module.tpu_background_wave(), module.shared_tpu_observation(background=True):
        assert cache.read(PAGE, load) == b'recovered'
    assert load.call_count == 3


def test_display_failure_cooldown_is_group_scoped_and_clears_after_a_fresh_success():
    from services.university_schedule_source import UniversityScheduleFetchError

    cache = module.TpuPreviewCache()
    load = Mock(side_effect=[UniversityScheduleFetchError('upstream error'), b'other group',
                             UniversityScheduleFetchError('still unavailable'), b'recovered'])
    with patch.object(module, 'monotonic', return_value=100) as clock:
        with pytest.raises(UniversityScheduleFetchError, match='upstream error'):
            cache.get(PAGE, load)
        for _ in range(3):
            with pytest.raises(UniversityScheduleFetchError, match='temporarily unavailable'):
                cache.get(PAGE, load)
        assert cache.get(PAGE.replace('41736', '41737'), load) == b'other group'
        assert load.call_count == 2
        clock.return_value += cache.FAILURE_COOLDOWN
        with pytest.raises(UniversityScheduleFetchError, match='still unavailable'):
            cache.get(PAGE, load)
        assert cache.read(PAGE, load) == b'recovered'
        assert cache.get(PAGE, load) == b'recovered'
    assert load.call_count == 4


def test_full_cache_reserves_no_extra_work_while_a_mandatory_check_waits_for_capacity(monkeypatch):
    cache = module.TpuPreviewCache()
    cache.MAX_FETCHES = 1
    entered, waiting, release = Event(), Event(), Event()

    def slow(page, now):
        entered.set()
        assert release.wait(5)
        return b'first group'

    @contextmanager
    def observe(stage):
        if stage == 'tpu_capacity_wait':
            waiting.set()
        yield

    new = Mock(return_value=b'second group')
    monkeypatch.setattr(module, 'preview_stage', observe)
    with ThreadPoolExecutor(2) as clients:
        first = clients.submit(cache.get, PAGE, slow)
        try:
            assert entered.wait(5)
            second = clients.submit(cache.read, PAGE.replace('41736', '41737'), new)
            assert waiting.wait(5)
            new.assert_not_called()
        finally:
            release.set()
        assert [first.result(5), second.result(5)] == [b'first group', b'second group']
    new.assert_called_once()
