"""TPU group-page schedule source.

TPU exposes a stable public page for a group and creates an iCal feed URL from
that page.  The feed URL contains a short-lived/shareable export key, therefore
it must never be used as the user's configuration or be printed in logs.  This
module keeps the stable group page as configuration and discovers the current
feed only in memory immediately before downloading it.
"""

from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from copy import copy, deepcopy
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock
from typing import Iterable
from urllib.parse import parse_qs, urljoin, urlparse
import re
from hashlib import sha256
import json
import logging
import socket
import ssl
import time
from zoneinfo import ZoneInfo

import requests
from icalendar import Calendar
from urllib3.exceptions import ReadTimeoutError
from urllib3.util import create_urllib3_context

from services.preview_timing import preview_stage, record_stage
from services.university_schedule_source import (
    UniversityScheduleFetchError,
    UniversityScheduleFetchResult,
    _download_university_schedule,
    _get_with_timeout_retry,
    _parse_university_schedule,
    save_university_schedule,
)


TPU_HOST = 'ro-rasp.tpu.ru'
_GROUP_PAGE_PATTERN = re.compile(r'^/gruppa_\d+/\d+/\d+/view\.html$')
_MARKDOWN_LINK_PATTERN = re.compile(r'^\[[^\]]*\]\((https?://[^)]+)\)$')
_HTTP_URL_PATTERN = re.compile(r'https?://[^\s\"\'<>]+')
logger = logging.getLogger(__name__)
# Shared by previews, background checks and direct imports in this process.
_MAX_PAIRS = 2
_export_pairs = BoundedSemaphore(_MAX_PAIRS)
_week_downloads = ThreadPoolExecutor(max_workers=2 * _MAX_PAIRS, thread_name_prefix='tpu-week')


class _TpuMergeFailure(Enum):
    DUPLICATE_IDENTITY = (
        'duplicate_identity', 'TPU export contains duplicate event identities',
    )
    CONFLICTING_EVENT_VERSION = (
        'conflicting_event_version', 'TPU exports contain conflicting versions of the same event',
    )
    DUPLICATE_SEMANTIC_EVENT = (
        'duplicate_semantic_event', 'TPU export contains indistinguishable schedule events',
    )
    CONFLICTING_TIMEZONE = (
        'conflicting_timezone', 'TPU exports contain conflicting time zones',
    )
    NORMALIZED_UID_COLLISION = (
        'normalized_uid_collision', 'TPU export contains indistinguishable schedule events',
    )

    def as_error(self) -> UniversityScheduleFetchError:
        # User-facing translation also depends on the exact exception type.
        error = UniversityScheduleFetchError(self.value[1])
        error._tpu_merge_failure = self
        return error


class _TpuConflictCategory(Enum):
    TIMING = 'timing'
    RECURRENCE = 'recurrence'
    STATE = 'state'
    TEXT = 'text'
    OTHER = 'other'
    MULTIPLE = 'multiple'
    ORDER_OR_STRUCTURE = 'order_or_structure'


_TPU_CONFLICT_PROPERTIES = {
    'DTSTART': _TpuConflictCategory.TIMING,
    'DTEND': _TpuConflictCategory.TIMING,
    'DURATION': _TpuConflictCategory.TIMING,
    'RECURRENCE-ID': _TpuConflictCategory.RECURRENCE,
    'RRULE': _TpuConflictCategory.RECURRENCE,
    'RDATE': _TpuConflictCategory.RECURRENCE,
    'EXRULE': _TpuConflictCategory.RECURRENCE,
    'EXDATE': _TpuConflictCategory.RECURRENCE,
    'STATUS': _TpuConflictCategory.STATE,
    'SEQUENCE': _TpuConflictCategory.STATE,
    'SUMMARY': _TpuConflictCategory.TEXT,
    'DESCRIPTION': _TpuConflictCategory.TEXT,
    'LOCATION': _TpuConflictCategory.TEXT,
    'BEGIN': _TpuConflictCategory.ORDER_OR_STRUCTURE,
    'END': _TpuConflictCategory.ORDER_OR_STRUCTURE,
}


def _error_chain(error):
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend((current.__cause__, current.__context__))
        reason = getattr(current, 'reason', None)
        if isinstance(reason, BaseException):
            pending.append(reason)
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))


def _safe_error_label(error):
    chain = tuple(_error_chain(error))
    if any(isinstance(item, socket.gaierror) for item in chain):
        return 'dns_error'
    if any(isinstance(item, requests.exceptions.SSLError) for item in chain):
        return 'tls_error'
    if any(isinstance(item, requests.exceptions.ConnectTimeout) for item in chain):
        return 'connect_timeout'
    if any(isinstance(item, (requests.exceptions.ReadTimeout, ReadTimeoutError)) for item in chain):
        return 'read_timeout'
    if any(isinstance(item, requests.exceptions.Timeout) for item in chain):
        return 'timeout'
    if any(isinstance(item, requests.exceptions.HTTPError) for item in chain):
        return 'http_error'
    if any(isinstance(item, requests.exceptions.ProxyError) for item in chain):
        return 'proxy_error'
    if any(isinstance(item, requests.exceptions.ConnectionError) for item in chain):
        return 'connection_error'
    if any(isinstance(item, (TypeError, ValueError)) for item in chain):
        return 'invalid_response'
    if isinstance(error, UniversityScheduleFetchError):
        return 'schedule_validation'
    return 'unexpected_error'


def _http_status(error):
    for item in _error_chain(error):
        response = getattr(item, 'response', None)
        status = getattr(response, 'status_code', None)
        if type(status) is int and 100 <= status <= 599:
            return status
    return None


def _warn_fetch_failure(stage, export, started, error):
    status = _http_status(error)
    merge_failure = getattr(error, '_tpu_merge_failure', None)
    detail = ''
    if stage == 'parse_merge' and isinstance(merge_failure, _TpuMergeFailure):
        category = getattr(error, '_tpu_conflict_category', None)
        if (merge_failure is _TpuMergeFailure.CONFLICTING_EVENT_VERSION
                and isinstance(category, _TpuConflictCategory)):
            detail = f' conflict_category={category.value}'
        detail += f' merge_reason={merge_failure.value[0]}'
    logger.warning(
        'TPU fetch failed stage=%s export=%s elapsed_ms=%d error=%s http_status=%s%s',
        stage, export, max(0, int((time.perf_counter() - started) * 1000)),
        _safe_error_label(error), status if status is not None else 'none', detail,
    )


@contextmanager
def _diagnostic_stage(stage, export):
    started = time.perf_counter()
    try:
        with preview_stage(f'tpu_{export.replace("+", "_")}_{stage}'):
            yield
    except Exception as error:
        if stage == 'ics_fetch':
            stage = ('ics_download' if any(
                isinstance(cause, requests.RequestException) for cause in _error_chain(error)
            ) else 'validation')
        _warn_fetch_failure(stage, export, started, error)
        raise


_tpu_contexts = deque()
_tpu_origin = f'https://{TPU_HOST}/'
_trust_file = Path(requests.adapters.DEFAULT_CA_BUNDLE_PATH)


def _trust_version():
    try:
        info = _trust_file.stat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def prepare_tpu_https():
    """Load Requests' own public trust bundle locally before polling."""
    if _tpu_contexts:
        return
    try:
        stamp = _trust_version()
        if stamp is None:
            return
        contexts = []
        for _ in range(2 * _MAX_PAIRS):
            context = create_urllib3_context()
            context.load_verify_locations(cafile=str(_trust_file))
            if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
                return
            contexts.append((context, stamp))
        if stamp == _trust_version():
            _tpu_contexts.extend(contexts)
    except (OSError, ValueError):
        logger.info('Using standard TPU HTTPS setup.')


class _TpuHttpsAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, fallback, context, stamp):
        self.fallback = fallback
        self.context = context
        self.stamp = stamp
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, ssl_context=self.context, **kwargs)

    def send(self, request, **kwargs):
        if not kwargs.get('verify', True):
            raise requests.exceptions.SSLError('TPU requires certificate verification')
        if (kwargs.get('verify', True) is not True or kwargs.get('cert') is not None or kwargs.get('proxies')
                or not request.url.startswith(_tpu_origin) or self.stamp != _trust_version()):
            return self.fallback.send(request, **kwargs)
        return super().send(request, **kwargs)

    def cert_verify(self, conn, url, verify, cert):
        super().cert_verify(conn, url, verify, cert)
        # Requests normally instructs urllib3 to parse this same bundle again.
        if (conn.cert_reqs == 'CERT_REQUIRED' and conn.ca_certs == str(_trust_file)
                and getattr(conn, 'conn_kw', {}).get('ssl_context') is self.context):
            conn.ca_certs = None


@contextmanager
def _week_session():
    # Borrow only a TLS context. Sessions, sockets and cookies remain per week.
    try:
        prepared = _tpu_contexts.pop()
    except IndexError:
        prepared = None
    try:
        with _TpuSession() as session:
            if prepared is not None:
                session.mount(_tpu_origin, _TpuHttpsAdapter(session.get_adapter(_tpu_origin), *prepared))
            yield session
    finally:
        if prepared is not None:
            _tpu_contexts.append(prepared)


class _TpuSession(requests.Session):
    """Connect directly, including when the process has environment proxies."""

    def __init__(self):
        super().__init__()
        self.trust_env = False

    def send(self, request, **kwargs):
        # Requests calls send again for redirects. Count each attempt before
        # transport, including failures and retries by the schedule reader.
        if request.method in ('GET', 'POST'):
            record_stage(f'tpu_http_{request.method.lower()}', 0)
        return super().send(request, **kwargs)


class _LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.attributes: list[dict[str, str]] = []
        self.text_parts: list[str] = []
        self.raw_text = ''

    def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.attributes.append({key: value or '' for key, value in attrs})

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)


def normalize_tpu_group_page_url(view_url: str) -> str:
    """Accept a URL pasted from Markdown without storing the Markdown wrapper."""
    candidate = view_url.strip()
    match = _MARKDOWN_LINK_PATTERN.fullmatch(candidate)
    return match.group(1) if match else candidate


def validate_tpu_group_page_url(view_url: str) -> str:
    """Accept only the public TPU group page, never an arbitrary redirect."""
    normalized = normalize_tpu_group_page_url(view_url)
    parsed = urlparse(normalized)
    if (
        parsed.scheme != 'https'
        or parsed.hostname != TPU_HOST
        or not _GROUP_PAGE_PATTERN.fullmatch(parsed.path)
    ):
        raise ValueError(
            'TPU source must be an HTTPS group page like '
            'https://ro-rasp.tpu.ru/gruppa_41736/2026/1/view.html'
        )
    return normalized


def alternate_tpu_group_page_url(view_url: str) -> str:
    """Compatibility helper: return the following academic week."""
    normalized = validate_tpu_group_page_url(view_url)
    parsed = urlparse(normalized)
    parts = parsed.path.strip('/').split('/')
    parts[-2] = str(int(parts[-2]) + 1)
    return parsed._replace(path='/' + '/'.join(parts)).geturl()


def current_tpu_group_page_url(view_url: str, now: datetime,
                               week_one_start: date | None = None) -> str:
    """Resolve the academic week, never increment once per process run.

    Default anchor is the Monday of September 1's week in the configured
    academic year. An explicit anchor supports other academic calendars.
    The configured year remains unchanged across New Year.
    """
    parsed = urlparse(validate_tpu_group_page_url(view_url))
    parts = parsed.path.strip('/').split('/')
    anchor = week_one_start or date(int(parts[-3]), 9, 1)
    anchor -= timedelta(days=anchor.weekday())
    local_date = now.astimezone(ZoneInfo('Asia/Tomsk')).date() if now.tzinfo else now.date()
    parts[-2] = str(max(1, (local_date - anchor).days // 7 + 1))
    return parsed._replace(path='/' + '/'.join(parts)).geturl()


def _has_nearby_events(ics_path: Path, now: datetime) -> bool:
    """Whether an exported calendar is useful for the current period."""
    from icalendar import Calendar

    calendar = Calendar.from_ical(ics_path.read_bytes())
    threshold = now.astimezone(timezone.utc) - timedelta(days=1)
    for component in calendar.walk():
        if component.name != 'VEVENT' or component.get('DTSTART') is None:
            continue
        value = component.decoded('DTSTART')
        if isinstance(value, date) and not isinstance(value, datetime):
            value = datetime.combine(value, time.min, tzinfo=timezone.utc)
        elif value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        if value >= threshold:
            return True
    return False


def _parse_html(content: bytes) -> _LinkCollector:
    parser = _LinkCollector()
    parser.raw_text = content.decode('utf-8', errors='replace')
    parser.feed(parser.raw_text)
    return parser


class _ExportControlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.control: tuple[str, str | None, str] | None = None

    def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.control is not None:
            return
        attributes = dict(attrs)
        source = attributes.get('data-source') or ''
        if '/app/modal/source.html' not in source:
            return
        source = unescape(source)
        key = parse_qs(urlparse(source).query).get('kalendar', [''])[0]
        if key:
            self.control = source, attributes.get('data-action') or None, key


def _same_tpu_ical_url(candidate: str, base_url: str) -> str | None:
    # JSON API responses commonly escape forward slashes and ampersands.
    decoded = unescape(candidate).replace(r'\/', '/').replace(r'\u0026', '&')
    absolute = urljoin(base_url, decoded.strip())
    parsed = urlparse(absolute)
    if (
        parsed.scheme != 'https'
        or parsed.hostname != TPU_HOST
        or parsed.path != '/export/ical.html'
        or not parse_qs(parsed.query).get('key')
    ):
        return None
    return absolute


def _ical_candidates(page: _LinkCollector, base_url: str) -> Iterable[str]:
    for attrs in page.attributes:
        for value in attrs.values():
            candidate = _same_tpu_ical_url(value, base_url)
            if candidate:
                yield candidate
    # Some versions of the TPU modal render the link as text rather than href.
    raw_content = page.raw_text.replace(r'\/', '/').replace(r'\u0026', '&')
    for candidate in re.findall(
        r'(?:https?://[^\s\"\'<>]+|/export/ical\.html\?[^\s\"\'<>]+)',
        raw_content + ''.join(page.text_parts),
    ):
        safe = _same_tpu_ical_url(candidate, base_url)
        if safe:
            yield safe


def _safe_export_response_message(content: bytes) -> str:
    """Return a short TPU validation message without leaking export links."""
    page = _parse_html(content)
    message = ' '.join((page.raw_text + ' '.join(page.text_parts)).split())
    message = _HTTP_URL_PATTERN.sub('[скрытая ссылка]', message)
    # JSON can contain the generated URL without a literal http prefix.
    message = re.sub(
        r'(?P<name>key|sig|token)\\?"?\s*[:=]\s*"?[^,}\s]+',
        r'\g<name>=[скрыто]', message,
    )
    return message[:500] or 'пустой ответ сервера'


def _modal_urls(content: bytes, view_url: str) -> tuple[str, str | None, str]:
    parser = _ExportControlParser()
    html = content.decode('utf-8', errors='replace')
    # The HTTP response has already been consumed so the following modal GET
    # can reuse its connection. The timetable below the control needs no parsing.
    chunk_size = 4096
    for offset in range(0, len(html), chunk_size):
        parser.feed(html[offset:offset + chunk_size])
        if parser.control is not None:
            source, action, key = parser.control
            return (
                urljoin(view_url, source),
                urljoin(view_url, unescape(action)) if action else None,
                key,
            )
    raise UniversityScheduleFetchError(
        'TPU group page does not expose an iCal export control'
    )


def discover_tpu_ical_url(
    view_url: str,
    timeout_seconds: float = 20.0,
    session: requests.Session | None = None,
    export_variant_id: int = 2,
    export_label: str = 'current',
) -> str:
    """Find the current iCal URL without persisting or displaying its key.

    TPU's form creates the link after the export variant has been selected and
    the schedule-change acknowledgement is submitted. ``2`` is TPU's “На две
    недели” option, which covers the current and following planning week.
    Older TPU pages can still return an existing link from the source modal.
    Both endpoints are constrained to the same TPU origin.
    """
    view_url = validate_tpu_group_page_url(view_url)
    if timeout_seconds <= 0:
        raise ValueError('timeout_seconds must be positive')
    if export_variant_id not in {1, 2, 3}:
        raise ValueError('TPU export_variant_id must be 1, 2 or 3')
    export_label = export_label if export_label in {'current', 'next', 'selected'} else 'selected'
    client = session or _TpuSession()
    headers = {'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.1'}
    try:
        with _diagnostic_stage('group_get', export_label):
            page_response = _get_with_timeout_retry(
                client, view_url, timeout_seconds=timeout_seconds, headers=headers,
            )
            page_response.raise_for_status()
        with _diagnostic_stage('group_parse', export_label):
            source_url, action_url, calendar_key = _modal_urls(page_response.content, view_url)
        with _diagnostic_stage('modal_get', export_label):
            source_response = _get_with_timeout_retry(
                client, source_url, timeout_seconds=timeout_seconds, headers=headers,
            )
            source_response.raise_for_status()
        if not action_url:
            with _diagnostic_stage('modal_parse', export_label):
                candidate = next(_ical_candidates(_parse_html(source_response.content), source_url), None)
                if candidate:
                    return candidate
                raise UniversityScheduleFetchError(
                    'TPU did not return an iCal link after submitting its export form.'
                )
        # This is the same save action as the public TPU export dialog.
        # Keep the modal GET on this session so cookies set by either
        # discovery response are available to the POST.
        with _diagnostic_stage('form_post', export_label):
            action_response = client.post(
                action_url,
                data={
                    'GroupExportForm[kalendar]': calendar_key,
                    'GroupExportForm[variant_id]': str(export_variant_id),
                    'GroupExportForm[agree]': '1',
                },
                timeout=timeout_seconds,
                headers={
                    **headers,
                    'Accept': 'application/json,text/html;q=0.9,*/*;q=0.1',
                    'Referer': view_url,
                    'X-Requested-With': 'XMLHttpRequest',
                },
            )
            action_response.raise_for_status()
        with _diagnostic_stage('form_parse', export_label):
            candidate = next(_ical_candidates(_parse_html(action_response.content), action_url), None)
            if candidate:
                return candidate
            diagnostic = _safe_export_response_message(action_response.content)
            suffix = f' Ответ TPU: {diagnostic}' if diagnostic else ''
            raise UniversityScheduleFetchError(
                'TPU did not return an iCal link after submitting its export form.'
                + suffix
            )
    except requests.RequestException as error:
        raise UniversityScheduleFetchError(
            'Could not obtain the current TPU iCal export link'
        ) from error


def _tpu_event_version(component) -> list[str]:
    # Compare canonical content lines without folding them for transport.
    comparable = copy(component)
    for field in ('DTSTAMP', 'CREATED', 'LAST-MODIFIED'):
        comparable.pop(field, None)
    return comparable.content_lines()


def _tpu_conflict_category(first_version: list[str], second_version: list[str]) -> _TpuConflictCategory:
    differences = Counter(first_version)
    differences.subtract(second_version)
    categories = {
        _TPU_CONFLICT_PROPERTIES.get(line.partition(':')[0].partition(';')[0],
                                     _TpuConflictCategory.OTHER)
        for line, count in differences.items() if count
    }
    if len(categories) > 1:
        return _TpuConflictCategory.MULTIPLE
    return next(iter(categories), _TpuConflictCategory.ORDER_OR_STRUCTURE)


def _merge_tpu_calendars(calendars: Iterable[Calendar], *, own_components=False) -> Calendar:
    """Combine overlapping exports without dropping distinct recurrence instances.

    The same UID/recurrence ID with differing lesson data is ambiguous: preserve
    the existing snapshot by failing rather than choosing an arbitrary export.
    Export timestamps do not count as lesson changes.
    """
    merged = None
    events = {}
    semantic_events = set()
    other_components = set()
    timezones = {}
    for calendar in calendars:
        if merged is None:
            # Copy the calendar headers now; copy chosen subcomponents below.
            merged = deepcopy(calendar, {id(calendar.subcomponents): []})
        semantic_seen_in_calendar = set()
        identities_seen_in_calendar = set()
        for component in calendar.subcomponents:
            if component.name == 'VEVENT':
                recurrence_id = component.decoded('RECURRENCE-ID', None)
                identity = (str(component['UID']), recurrence_id)
                if identity in identities_seen_in_calendar:
                    raise _TpuMergeFailure.DUPLICATE_IDENTITY.as_error()
                identities_seen_in_calendar.add(identity)
                if identity in events:
                    first_version = _tpu_event_version(events[identity])
                    second_version = _tpu_event_version(component)
                    if first_version != second_version:
                        error = _TpuMergeFailure.CONFLICTING_EVENT_VERSION.as_error()
                        try:
                            error._tpu_conflict_category = _tpu_conflict_category(first_version, second_version)
                        except Exception:
                            # Diagnostics must preserve the original rejection.
                            pass
                        raise error
                    continue
                semantic_key = _tpu_semantic_properties(
                    component, include_status_sequence=True,
                )
                if semantic_key in semantic_seen_in_calendar:
                    raise _TpuMergeFailure.DUPLICATE_SEMANTIC_EVENT.as_error()
                semantic_seen_in_calendar.add(semantic_key)
                events[identity] = component
                if semantic_key in semantic_events:
                    continue
                semantic_events.add(semantic_key)
            else:
                encoded = component.to_ical()
                if component.name == 'VTIMEZONE':
                    identity = str(component.get('TZID', ''))
                    if identity in timezones and timezones[identity] != encoded:
                        raise _TpuMergeFailure.CONFLICTING_TIMEZONE.as_error()
                    timezones[identity] = encoded
                if encoded in other_components:
                    continue
                other_components.add(encoded)
            merged.add_component(component if own_components else deepcopy(component))
    if merged is None:
        raise UniversityScheduleFetchError('TPU returned no calendar exports')
    return merged


_TPU_VOLATILE_PROPERTIES = {'UID', 'DTSTAMP', 'CREATED', 'LAST-MODIFIED'}
_TPU_IDENTITY_IGNORED_PROPERTIES = _TPU_VOLATILE_PROPERTIES | {'SEQUENCE', 'STATUS'}


def _tpu_semantic_properties(component, *, include_status_sequence=False) -> str:
    ignored = (_TPU_VOLATILE_PROPERTIES if include_status_sequence
               else _TPU_IDENTITY_IGNORED_PROPERTIES)
    properties = []
    for name, value in component.property_items():
        name = str(name).upper()
        if name in ignored or name in {'BEGIN', 'END'}:
            continue
        encoded = value.to_ical() if hasattr(value, 'to_ical') else str(value)
        if isinstance(encoded, str):
            encoded = encoded.encode('utf-8')
        elif not isinstance(encoded, bytes):
            encoded = bytes(encoded)
        properties.append((name, encoded.hex()))
    return json.dumps(sorted(properties), ensure_ascii=False, separators=(',', ':'))


def tpu_group_identity_namespace(view_url: str) -> str:
    """Return the stable group/year namespace, excluding the rolling week."""
    parsed = urlparse(validate_tpu_group_page_url(view_url))
    group, year, _week, _view = parsed.path.strip('/').split('/')
    return f'tpu:{group}:{year}'


def _normalize_tpu_event_uids(calendar: Calendar, identity_namespace: str) -> None:
    """Replace regenerated TPU UIDs with deterministic semantic identities.

    The identity includes every VEVENT property except the source UID and
    export/version metadata. If two events are indistinguishable on those
    fields, fail closed rather than collapsing separate timetable entries.
    """
    seen: set[str] = set()
    for component in calendar.walk():
        if component.name != 'VEVENT':
            continue
        identity = json.dumps([identity_namespace, _tpu_semantic_properties(component)],
                              ensure_ascii=False, separators=(',', ':'))
        stable_uid = 'tpu-' + sha256(identity.encode('utf-8')).hexdigest() + '@personalos.invalid'
        if stable_uid in seen:
            raise _TpuMergeFailure.NORMALIZED_UID_COLLISION.as_error()
        seen.add(stable_uid)
        component['UID'] = stable_uid


def _download_tpu_calendar(ical_url, label, timeout_seconds, client, *, allow_empty=False):
    with _diagnostic_stage('ics_fetch', label):
        content = _download_university_schedule(ical_url, timeout_seconds, client)
        calendar, _ = _parse_university_schedule(content, allow_empty=allow_empty)
    return calendar


def _fetch_export_week(page, label, timeout_seconds, session=None):
    with (nullcontext(session) if session is not None else _week_session()) as client:
        ical_url = discover_tpu_ical_url(page, timeout_seconds, client, 2, label)
        return _download_tpu_calendar(ical_url, label, timeout_seconds, client, allow_empty=True)


def _fetch_both_weeks(candidate, timeout_seconds, session):
    if timeout_seconds <= 0:
        raise ValueError('timeout_seconds must be positive')
    pages = ((candidate, 'current'), (alternate_tpu_group_page_url(candidate), 'next'))
    if session is not None:
        # Caller-owned sessions may carry cookies and have no thread-safety contract.
        return [_fetch_export_week(page, label, timeout_seconds, session) for page, label in pages]

    # Three GETs (each can retry once) and one export POST per week.
    budget = 7 * timeout_seconds
    deadline = time.monotonic() + budget
    capacity = _export_pairs
    if not capacity.acquire(timeout=budget):
        raise UniversityScheduleFetchError('TPU exports exceeded total wait limit')

    abandoned = Event()
    guard = Lock()
    unfinished = {label for _, label in pages}

    def finish(label):
        with guard:
            if label in unfinished:
                unfinished.remove(label)
                if not unfinished:
                    capacity.release()

    def download(page, label):
        try:
            if not abandoned.is_set() and time.monotonic() < deadline:
                return _fetch_export_week(page, label, timeout_seconds)
            raise UniversityScheduleFetchError('TPU exports exceeded total wait limit')
        finally:
            finish(label)

    futures = []
    try:
        for page, label in pages:
            try:
                future = _week_downloads.submit(copy_context().run, download, page, label)
            except RuntimeError as error:
                raise UniversityScheduleFetchError('TPU week downloads unavailable') from error
            futures.append(future)
        remaining = max(0, deadline - time.monotonic())
        done, pending = wait(futures, timeout=remaining, return_when=FIRST_EXCEPTION)
        if pending:
            for future in done:
                future.result()  # Propagate a failed week without waiting for its sibling.
            raise UniversityScheduleFetchError('TPU exports exceeded total wait limit')
        return [future.result() for future in futures]
    finally:
        # Submitted wrappers free their pair only once both actually exit.
        # A cancelled Future can otherwise leave work in an unbounded executor queue.
        abandoned.set()
        for _, label in pages[len(futures):]:
            finish(label)


def _fetch_tpu_two_week_content(view_url, candidate, timeout_seconds, session):
    calendars = _fetch_both_weeks(candidate, timeout_seconds, session)
    with _diagnostic_stage('parse_merge', 'current+next'):
        # The calendars were parsed for this fetch and have no other consumers.
        combined = _merge_tpu_calendars(calendars, own_components=True)
        _normalize_tpu_event_uids(combined, tpu_group_identity_namespace(view_url))
        return combined.to_ical()


def fetch_tpu_group_preview_calendar(
    view_url: str,
    *,
    now: datetime | None = None,
    timeout_seconds: float = 20.0,
) -> tuple[bytes, Calendar]:
    """Fetch both current academic pages and validate the exact serialized export."""
    view_url = validate_tpu_group_page_url(view_url)
    candidate = current_tpu_group_page_url(view_url, now or datetime.now(timezone.utc))
    content = _fetch_tpu_two_week_content(view_url, candidate, timeout_seconds, None)
    with _diagnostic_stage('validation', 'current+next'):
        calendar, event_count = _parse_university_schedule(content)
    logger.info('TPU schedule loaded current_ics=direct next_ics=direct events=%d', event_count)
    return content, calendar


def fetch_tpu_group_schedule(
    view_url: str,
    output_path: str | Path,
    timeout_seconds: float = 20.0,
    session: requests.Session | None = None,
    export_variant_id: int = 2,
    auto_period: bool = False,
    now: datetime | None = None,
    week_one_start: date | None = None,
) -> UniversityScheduleFetchResult:
    """Refresh a schedule from a TPU group page and keep only that page as ID.

    ``auto_period`` is the legacy option name for automatic academic weeks.
    Select the current week directly, including when a feed is empty due to
    holidays. The automatic two-week mode always combines exports from the
    current and following academic pages, so a weekday refresh does not drop
    the supplemental page fetched on the weekend. This relies on TPU anchoring
    exports to the selected page; it cannot prove completeness when TPU omits
    future classes.
    Manual page selection and explicit one-week/month variants keep their range.
    """
    normalized_view_url = validate_tpu_group_page_url(view_url)
    reference_time = now or datetime.now(timezone.utc)
    candidate = normalized_view_url
    if auto_period:
        candidate = current_tpu_group_page_url(normalized_view_url, reference_time, week_one_start)
    if auto_period and export_variant_id == 2:
        serialized = _fetch_tpu_two_week_content(normalized_view_url, candidate, timeout_seconds, session)
        with _diagnostic_stage('validation', 'current+next'):
            result = save_university_schedule(serialized, output_path, candidate)
        if session is None:
            logger.info('TPU schedule loaded current_ics=direct next_ics=direct events=%d',
                        result.event_count)
        return result
    export_label = 'current' if auto_period else 'selected'
    with (nullcontext(session) if session is not None else _TpuSession()) as client:
        ical_url = discover_tpu_ical_url(
            candidate, timeout_seconds, client, export_variant_id, export_label,
        )
        calendar = _download_tpu_calendar(ical_url, export_label, timeout_seconds, client)
    # TPU regenerates UIDs for identical exports. Normalize only this source
    # type; ordinary ICS imports retain their publisher's UIDs.
    with _diagnostic_stage('parse_merge', export_label):
        _normalize_tpu_event_uids(calendar, tpu_group_identity_namespace(normalized_view_url))
        return save_university_schedule(calendar.to_ical(), output_path, candidate)
