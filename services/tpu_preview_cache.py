"""Share only the public, validated TPU export for a group and academic week."""
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count
from threading import Condition
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

from services.preview_timing import preview_stage
from services.tpu_schedule_source import current_tpu_group_page_url, TPU_HOST
from services.university_schedule_source import UniversityScheduleFetchError


_read_mode = ContextVar('tpu_read_mode', default='fresh')
_background_wave = ContextVar('tpu_background_wave', default=None)
# Order requests and exports even when several are admitted in the same clock tick.
_observation_order = count()


@dataclass
class _BackgroundWave:
    since: int = field(default_factory=lambda: next(_observation_order))
    failed_pages: set[str] = field(default_factory=set)


@contextmanager
def tpu_background_wave():
    """One maintenance scan. A later scan always starts a new observation."""
    if _background_wave.get() is not None:
        yield
        return
    token = _background_wave.set(_BackgroundWave())
    try:
        yield
    finally:
        _background_wave.reset(token)


@contextmanager
def shared_tpu_observation(*, background=False):
    """Allow reuse for a display or the discovery phase of a maintenance scan."""
    token = _read_mode.set('wave' if background else 'display')
    try:
        yield
    finally:
        _read_mode.reset(token)


class TpuPreviewCache:
    TTL = 15 * 60
    FAILURE_COOLDOWN = 10
    MAX_ENTRIES = 128
    MAX_FETCHES = 4
    FETCH_TIMEOUT = 15
    # Direct checks previously allowed three GETs (one retry each) and one POST.
    FRESH_TIMEOUT = 7 * 20

    def __init__(self):
        self._lock = Condition()
        self._executor = ThreadPoolExecutor(max_workers=self.MAX_FETCHES, thread_name_prefix='tpu-preview')
        self._entries = OrderedDict()
        self._retry_after = OrderedDict()
        self._pending = {}

    def read(self, location, load):
        mode = _read_mode.get()
        wave = _background_wave.get() if mode == 'wave' else None
        return self.get(location, load, fresh=mode != 'display', wave=wave)

    def get(self, location, load, *, fresh=False, wave=None):
        since = wave.since if wave is not None else None
        if fresh and since is None:
            since = next(_observation_order)
        deadline = monotonic() + (self.FRESH_TIMEOUT if fresh else self.FETCH_TIMEOUT)
        now = datetime.now(timezone.utc)
        path = urlsplit(current_tpu_group_page_url(location, now)).path
        page = urlunsplit(('https', TPU_HOST, path, '', ''))
        while True:
            with self._lock:
                stamp = monotonic()
                while self._entries and next(iter(self._entries.values()))[0] <= stamp:
                    self._entries.popitem(last=False)
                entry = self._entries.get(page)
                if entry is not None and (since is None or entry[1] >= since):
                    with preview_stage('tpu_cache_hit'):
                        return entry[2]
                if wave is not None and page in wave.failed_pages:
                    raise UniversityScheduleFetchError('TPU group unavailable during this scan')
                if stamp >= deadline:
                    raise UniversityScheduleFetchError('TPU preview fetch exceeded total wait limit')
                pending = self._pending.get(page)
                wait_stage = 'tpu_cache_wait'
                if pending is None:
                    if not fresh and self._retry_after.get(page, 0) > stamp:
                        raise UniversityScheduleFetchError('TPU group temporarily unavailable')
                    if len(self._pending) >= self.MAX_FETCHES:
                        if not fresh:
                            raise UniversityScheduleFetchError('TPU preview fetch capacity exhausted')
                        with preview_stage('tpu_capacity_wait'):
                            self._lock.wait(timeout=deadline - stamp)
                        continue
                    future = Future()
                    started = next(_observation_order)
                    pending = self._pending[page] = (started, future)
                    try:
                        self._executor.submit(copy_context().run, self._load, page, now, load, started, future)
                    except RuntimeError as error:
                        del self._pending[page]
                        raise UniversityScheduleFetchError('TPU preview fetch unavailable') from error
                    wait_stage = 'tpu_fetch_wait'
                started, future = pending
                suitable = since is None or started >= since

            with preview_stage(wait_stage):
                try:
                    content = future.result(timeout=max(0, deadline - monotonic()))
                except TimeoutError as error:
                    if wave is not None and len(wave.failed_pages) < self.MAX_ENTRIES:
                        wave.failed_pages.add(page)
                    raise UniversityScheduleFetchError('TPU preview fetch exceeded total wait limit') from error
                except Exception:
                    if suitable:
                        if wave is not None and len(wave.failed_pages) < self.MAX_ENTRIES:
                            wave.failed_pages.add(page)
                        raise
                else:
                    if suitable:
                        return content
            # A load started before this mandatory check. Recheck under the lock:
            # all callers that waited on it can join one sufficiently recent successor.

    def _load(self, page, now, load, started, pending):
        try:
            content = load(page, now)
        except BaseException as error:
            with self._lock:
                del self._pending[page]
                self._retry_after[page] = monotonic() + self.FAILURE_COOLDOWN
                self._retry_after.move_to_end(page)
                if len(self._retry_after) > self.MAX_ENTRIES:
                    self._retry_after.popitem(last=False)
                pending.set_exception(error)
                self._lock.notify_all()
        else:
            with self._lock:
                self._retry_after.pop(page, None)
                self._entries[page] = (monotonic() + self.TTL, started, content)
                self._entries.move_to_end(page)
                if len(self._entries) > self.MAX_ENTRIES:
                    self._entries.popitem(last=False)
                del self._pending[page]
                pending.set_result(content)
                self._lock.notify_all()


tpu_preview_cache = TpuPreviewCache()
