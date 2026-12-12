"""Telegram delivery and preview timings without user data."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from threading import Lock
from time import monotonic, time


logger = logging.getLogger(__name__)
stages = ContextVar('preview_stages', default=None)
google_read_phase = ContextVar('google_read_phase', default=None)
preview_commands = {'/weekly_preview', '/update_schedule', '/preparations', '/update_all'}
preview_buttons = {'main:plan', 'nt:plan', 'manage:preview'}
_TPU_WEEK_STAGES = ('group_get', 'group_parse', 'modal_get', 'form_post', 'form_parse', 'ics_fetch')


def transport_route(update):
    """Log only fixed action names; other callback data and message text are private."""
    callback = update.get('callback_query')
    if callback:
        data = callback.get('data')
        return data if isinstance(data, str) and data in preview_buttons else 'callback'
    text = (update.get('message') or {}).get('text')
    words = text.split(maxsplit=1) if isinstance(text, str) else []
    command = words[0].split('@', 1)[0] if words else ''
    return command if command in preview_commands else 'message'


def record_transport(route, stage, accepted_at):
    elapsed = 'unknown' if accepted_at is None else round((monotonic() - accepted_at) * 1000)
    logger.info('Telegram delivery route=%s stage=%s since_accept_ms=%s', route, stage, elapsed)


@contextmanager
def measure_preview(update):
    message = update.get('message') or {}
    command = transport_route(update)
    if command not in preview_commands and command not in preview_buttons:
        yield
        return

    timings = {}
    counts = {}
    google_reads = {}
    lock = Lock()
    token = stages.set((timings, counts, google_reads, lock))
    started = monotonic()
    sent = message.get('date')
    delay = round(max(0, time() - sent) * 1000) if type(sent) is int else 'unknown'
    try:
        yield
    finally:
        stages.reset(token)
        with lock:
            timings = timings.copy()
            counts = counts.copy()
            google_reads = {phase: values.copy() for phase, values in google_reads.items()}
            # Hosting log viewers truncate long lines. Keep user-facing latency
            # and its principal stages ahead of individual provider requests.
            summary_stages = ('calendar_availability', 'build_plan', 'calendar_plan_check', 'source_fetch',
                              'calendar_availability_prefetch_http_batch', 'tpu_prefetch_overlap',
                              'tpu_prefetch_wait', 'calendar_initialize')
            cache = ('miss' if 'tpu_fetch_wait' in timings else 'hit' if 'tpu_cache_hit' in timings
                     else 'joined' if 'tpu_cache_wait' in timings else 'none')
            ordered = [name for name in summary_stages if name in timings]
            ordered.extend(name for name in timings if name not in summary_stages)
            metrics = ' '.join(f'{stage}_ms={round(timings[stage] * 1000)} {stage}_count={counts[stage]}'
                               for stage in ordered)
        elapsed = monotonic() - started
        def ms(stage):
            return round(1000 * timings.get(stage, 0))
        if 'source_inputs' in timings:
            logger.info('Preview detail command=%s ack_ms=%d dispatch_ms=%d dispatch_access_ms=%d '
                        'source_local_ms=%d snapshot_ms=%d snapshot_prepared_ms=%d snapshot_accepted=%d '
                        'snapshot_write_skipped=%d lessons_ms=%d google_wait_ms=%d '
                        'bound_lookup_ms=%d calendar_initialize_ms=%d google_prefetch_ms=%d '
                        'tpu_prefetch_overlap_ms=%d tpu_prefetch_wait_ms=%d card_ms=%d preview_total_ms=%d',
                        command, ms('ack'), round(1000 * elapsed) - ms('preview_total') - ms('ack'),
                        ms('dispatch_access'), ms('source_inputs') - ms('source_fetch') - ms('speculative_snapshot'),
                        ms('snapshot_reconcile'), ms('speculative_snapshot'), counts.get('speculative_snapshot_hit', 0),
                        counts.get('snapshot_write_skipped', 0), ms('lesson_reconcile'),
                        ms('availability_wait'), ms('bound_lookup'), ms('calendar_initialize'),
                        ms('calendar_availability_prefetch_http_batch'), ms('tpu_prefetch_overlap'),
                        ms('tpu_prefetch_wait'), ms('plan_render'), ms('preview_total'))
        logger.info('Preview timing command=%s telegram_to_handler_ms=%s handler_ms=%d tpu_cache=%s %s',
                    command, delay, round((monotonic() - started) * 1000),
                    cache, metrics)
        if cache in {'miss', 'joined'}:
            def sample(stage):
                return f'{counts.get(stage, 0)}/{ms(stage)}'

            weeks = ' '.join(f'{week}=' + ','.join(
                f'{stage}:{sample(f"tpu_{week}_{stage}")}' for stage in _TPU_WEEK_STAGES)
                for week in ('current', 'next'))
            logger.info('Preview TPU command=%s cache=%s http_get=%d http_post=%d stages=count/ms '
                        '%s merge=%s validation=%s placement=%s placement_accepted=%d', command, cache,
                        counts.get('tpu_http_get', 0), counts.get('tpu_http_post', 0), weeks,
                        sample('tpu_current_next_parse_merge'), sample('tpu_current_next_validation'),
                        sample('speculative_placement'), counts.get('speculative_placement_hit', 0))
        elif cache == 'hit':
            logger.info('Preview TPU command=%s cache=hit http_get=%d http_post=%d', command,
                        counts.get('tpu_http_get', 0), counts.get('tpu_http_post', 0))
        for phase, values in sorted(google_reads.items()):
            if phase == 'discovery':
                hint_source = next((name for name in ('saved', 'memory', 'none') if values.get(f'hints_{name}')), 'none')
                logger.info('Preview Google discovery mode=%s visible=%d reused=%d hints=%s',
                            'fused' if values.get('fused') else 'list', values.get('visible', 0),
                            values.get('reused', 0), hint_source)
                continue
            # Members count requests handed to the SDK, including application retries.
            # HTTP attempts also see separate calls made by the SDK/auth transport.
            logger.info('Preview Google phase=%s ms=%d calls=%d members=%d client_retries=%d '
                        'http_attempts=%d responses=%d decoded_body_bytes=%s items=%d errors=%d http_ms=%d',
                        phase, round(values.get('seconds', 0) * 1000), values.get('calls', 0),
                        values.get('members', 0), values.get('retries', 0), values.get('attempts', 0),
                        values.get('responses', 0), values.get('body_bytes', 'unknown'),
                        values.get('items', 0), values.get('errors', 0), round(values.get('http_seconds', 0) * 1000))


@contextmanager
def preview_stage(name):
    if stages.get() is None:
        yield
        return
    started = monotonic()
    try:
        yield
    finally:
        record_stage(name, monotonic() - started)


def record_stage(name, seconds):
    sample = stages.get()
    if sample is not None:
        timings, counts, _, lock = sample
        with lock:
            timings[name] = timings.get(name, 0) + seconds
            counts[name] = counts.get(name, 0) + 1


def record_google_read(phase, **metrics):
    sample = stages.get()
    if sample is not None and phase is not None:
        _, _, google_reads, lock = sample
        with lock:
            values = google_reads.setdefault(phase, {})
            for name, value in metrics.items():
                values[name] = values.get(name, 0) + value


@contextmanager
def measure_google_read(phase, members):
    if stages.get() is None:
        yield
        return
    token = google_read_phase.set(phase)
    started = monotonic()
    try:
        yield
    finally:
        google_read_phase.reset(token)
        record_google_read(phase, seconds=monotonic() - started, calls=1, members=members)
