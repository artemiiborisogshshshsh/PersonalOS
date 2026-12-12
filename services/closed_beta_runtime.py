"""Restricted, operator-provisioned single-student pilot; no legacy write routes."""
from __future__ import annotations

import requests
from googleapiclient.errors import HttpError

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
import asyncio
import logging
import os
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event
from types import MappingProxyType
from uuid import uuid4
from zoneinfo import ZoneInfo
from icalendar import Calendar as ICalendar

from models import EventType, PersonalAttendanceRule, PersonalEventState, UniversityEvent, UniversityEventStatus
from scripts.parse_ics import parse_ics_events
from services.preview_timing import logger as preview_logger, preview_stage, record_google_read, record_stage
from services.adaptive_preparation_service import (
    AdaptivePreparationService, DraftCalendarProjector, PreparationPlacementCache,
)
from services.attendance_preferences import AttendancePreferenceStore, SubjectAttendancePreference, course_name, lab_slot_key
from services.attendance_service import AttendanceRuleService
from services.calendar.personal_event_sync_service import PersonalEventSyncService
from services.calendar.projection_state import CalendarProjectionState
from services.calendar_availability_service import CalendarAvailabilityService, calendars_with_binding
from services.draft_operation_store import DraftOperationStore
from services.onboarding_service import OnboardingStep, OnboardingStore, TelegramOnboardingService
from services.preview_calendar_hints import CalendarPreviewHints
from services.product_state import UserProductStateStore
from services.published_plan_updates import PlanConflict, PublishedPlanUpdates, decode, digest, unplaced_preparation_lines
from services.class_calendar_recovery import inspect_recovery, apply_recovery, journal_path as class_recovery_path, saved_row
from services.schedule_source_service import ScheduleSourceService
from services.telegram_onboarding_handler import TelegramOnboardingHandler
from services.telegram_schedule_bot import TelegramScheduleBot
from services.tpu_preview_cache import (
    is_tpu_display_observation, shared_tpu_observation, tpu_background_wave, tpu_preview_cache,
    use_prefetched_tpu_read,
)
from services.tpu_schedule_source import (
    fetch_tpu_group_preview_calendar, fetch_tpu_group_schedule, tpu_group_identity_namespace,
)
from services.university_schedule_source import UniversityScheduleFetchError
from services.university_snapshot_store import UniversitySnapshotStore, ProtectedHistoryConflict
from services.user_planning_profile_store import UserPlanningProfileStore
from services.user_registry import UserRegistryStore, UserStatePaths
from services.image_schedule import (ImageScheduleReader, ImageScheduleError, merged_image_calendar,
                                    download_telegram_image, image_calendar_events, is_single_week,
                                    stop_weekly_image_calendar)
from services.product_state import ScheduleSource
from services.telegram_replacement_review import TelegramReplacementReview
from services.telegram_natural_text_proposals import (
    create_per_user_natural_text_flow, normalized_request, TEXT_PREVIEW_REQUESTS, TEXT_TASK_REQUESTS,
)
from services.image_schedule import validate_extraction
from services.user_facing_errors import provider_hint
from services.telegram_learning_flow import TelegramLearningFlow
from services.runtime_schedule import RuntimeSchedule
from services.telegram_access_flow import TelegramAccessFlow
from services.telegram_main_menu import menu_reply, with_menu_button
from services.telegram_personal_plans import (
    HOMEWORK_ACTION, PREPARATION_ACTION, PREFIX as PERSONAL_PLAN_PREFIX, TelegramPersonalPlans,
)
from services.telegram_projects import PROJECT_COMMANDS, TelegramProjects
from services.telegram_voice_transcription import groq_free_api_key
from services.telegram_plan_preview import TelegramPlanPreview, unresolved_preparations
from services.source_update_notices import (
    IDENTITY_NOTICE_TEXT, NOTICE_TEXT, REVIEW_NOTICE_TEXT, acknowledge_notice, clear_incidents,
    pending_notice, queue_success_notice, record_issue,
)
from services.telegram_weekly_overview import deliver_weekly_overview, queue_weekly_overview, weekly_overview_due
import os
import re
from tempfile import NamedTemporaryFile

_logger = logging.getLogger(__name__)
_placement_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='preview-placement')
_placement_slot = BoundedSemaphore(1)
_SAFE_DIAGNOSTIC_EXCEPTION_CLASSES = frozenset({
    'AttributeError', 'CalendarNotConnected', 'KeyError', 'OSError', 'RuntimeError', 'TimeoutError',
    'TypeError', 'ValueError', 'UniversityScheduleFetchError',
})


def _file_revisions(paths):
    revisions = []
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            revisions.append(None)
        except OSError:
            return None
        else:
            revisions.append((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return revisions


def _planning_source_rows(events, zone):
    def local(value):
        return value.astimezone(zone) if value.tzinfo else value.replace(tzinfo=zone)
    return [replace(event, dtstart=local(event.dtstart), dtend=local(event.dtend)) for event in events]


def _safe_diagnostic_exception_class(error):
    name = type(error).__name__
    return name if name in _SAFE_DIAGNOSTIC_EXCEPTION_CLASSES else 'unexpected'


def _ended_unpublished_review_is_safe(event, now, published_ids, published_source_ids, raw_by_uid):
    """Whether a stale source review can stay visible without blocking future work."""
    if event.id in published_ids or event.university_event_uid in published_source_ids:
        return False
    if event.end_time > now:
        return False
    related_uids = {event.university_event_uid}
    candidates = event.metadata.get('replacement_candidates', [])
    if not isinstance(candidates, list):
        return False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            return False
        candidate_uid = candidate.get('uid')
        if not candidate_uid or candidate_uid in published_ids or candidate_uid in published_source_ids:
            return False
        try:
            candidate_end = datetime.fromisoformat(candidate['end_time'])
        except (KeyError, TypeError, ValueError):
            return False
        if candidate_end > now:
            return False
        related_uids.add(candidate_uid)
    return not any(
        observation.dtend > now
        for uid in related_uids
        for observation in raw_by_uid.get(uid, [])
    )


def _observed_moved_source_slot(published, saved, raw, now, *, saved_sources):
    """Verify that the source still reports the saved move of a published class."""
    if (saved is None or saved.university_event_uid == published['system_source_event_id']
            or not datetime.fromisoformat(published['dtend']) <= now
            or not datetime.fromisoformat(published['dtend']) <= saved.start_time < saved.end_time
            or any(event.uid == published['system_source_event_id'] for event in raw)):
        return None
    matches = [event for event in raw if event.uid == saved.university_event_uid]
    if not matches:
        saved_source = saved_sources.get(saved.university_event_uid)
        if saved_source is None:
            return None
        # TPU can regenerate the export UID even when the saved destination
        # is unchanged. The snapshot store keeps the saved UID on an exact
        # one-to-one match. Prove the same match before checking frozen rows.
        identity = UniversitySnapshotStore._source_semantic_key(saved_source)
        matches = [event for event in raw
                   if UniversitySnapshotStore._source_semantic_key(event) == identity]
    if len(matches) != 1:
        return None
    event = matches[0]
    published_title = published['summary'].removesuffix(' (перенесено)')
    if (event.is_cancelled or event.dtstart != saved.start_time or event.dtend != saved.end_time
            or event.summary != saved.title or published_title.split() != saved.title.split()):
        return None
    return replace(event, uid=saved.university_event_uid)


def _observed_started_source_slot(published, saved, observations, now):
    """Match a historical correction by its saved slot, even after export metadata changes."""
    if (saved.state not in {PersonalEventState.EXPECTED, PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
            or not datetime.fromisoformat(published['dtend']) <= saved.start_time <= now
            or saved.start_time >= saved.end_time):
        return None
    title = ' '.join(saved.title.split()).casefold()
    if title != ' '.join(published['summary'].removesuffix(' (перенесено)').split()).casefold():
        return None
    if any(event.uid == published['system_source_event_id'] and not event.is_cancelled
           and (event.dtstart, event.dtend) != (saved.start_time, saved.end_time)
           for event in observations):
        return None
    matches = [event for event in observations
               if (event.dtstart, event.dtend) == (saved.start_time, saved.end_time)
               and event.summary_normalized.casefold() == title]
    if len(matches) != 1 or matches[0].is_cancelled:
        return None
    return matches[0]


class CalendarNotConnected(RuntimeError):
    """The user must complete or repeat Google Calendar OAuth."""


@dataclass(frozen=True, slots=True)
class _PilotScheduleExport:
    content: bytes
    rows: tuple[MappingProxyType, ...]


class PilotSource(ScheduleSourceService):
    """Only public TPU pages; ephemeral exports, current academic week."""
    def __init__(self, state_store, fetcher=fetch_tpu_group_schedule):
        super().__init__(state_store)
        self.fetcher = fetcher
        self._parsed_export = (None, ())

    def prefetch_export(self, source):
        if source.kind == 'tpu_group_page' and self.fetcher is fetch_tpu_group_schedule:
            return tpu_preview_cache.prefetch(source.location, self._fetch)
        return None

    def _read(self, source):
        if source.kind == 'local_file':
            return Path(source.location).read_bytes()
        if source.kind != 'tpu_group_page':
            raise ValueError('Only TPU is supported in this pilot')
        if self.fetcher is fetch_tpu_group_schedule:
            return tpu_preview_cache.read(source.location, self._fetch)
        return self._fetch(source.location)

    def _fetch(self, location, now=None):
        if self.fetcher is fetch_tpu_group_schedule:
            content, calendar = fetch_tpu_group_preview_calendar(location, now=now)
            components = calendar.walk('VEVENT')
            for component in components:
                for field in ('DTSTART', 'DTEND'):
                    value = component[field]
                    stamp = getattr(value, 'dt', None)
                    zone = getattr(stamp, 'tzinfo', None)
                    # Preserve the legacy reader for irregular time values or
                    # custom timezone objects that may not be immutable.
                    if (type(stamp) not in (date, datetime)
                            or (zone is None and value.params.get('TZID'))
                            or (zone is not None and type(zone) not in (ZoneInfo, timezone))):
                        return content
            return _PilotScheduleExport(content, tuple(map(MappingProxyType, parse_ics_events(components))))
        with TemporaryDirectory(prefix='personalos-tpu-') as directory:
            path = Path(directory) / 'schedule.ics'
            options = {'now': now} if now is not None else {}
            self.fetcher(location, path, auto_period=True, export_variant_id=2, **options)
            return path.read_bytes()

    @classmethod
    def _preview(cls, source, content):
        if isinstance(content, _PilotScheduleExport):
            content = content.content
        return super()._preview(source, content)

    def _event_rows(self, content):
        components = self._validated_events(content)
        # A nonstandard nested VTIMEZONE can register a TZID too late for the
        # first pass. Preserve the legacy second pass when a TZID stayed naive.
        if any(
            getattr(value, 'params', {}).get('TZID')
            and getattr(getattr(value, 'dt', None), 'tzinfo', None) is None
            for component in components
            for value in (component['DTSTART'], component['DTEND'])
        ):
            components = ICalendar.from_ical(content).walk('VEVENT')
        return parse_ics_events(components)

    def events(self, source):
        export = self._read(source)
        content = export.content if isinstance(export, _PilotScheduleExport) else export
        cached_content, events = self._parsed_export
        if content == cached_content:
            return [replace(event) for event in events]
        rows = export.rows if isinstance(export, _PilotScheduleExport) else self._event_rows(content)
        events = [UniversityEvent(
            uid=row['uid'], summary=row['summary'], description=row['description'],
            location=row['location'], dtstart=row['dtstart'], dtend=row['dtend'],
            event_type=EventType.from_string(row['event_type'] or ''), is_group_event=True,
            status=UniversityEventStatus.from_string(row['status']), sequence=row['sequence'],
        ) for row in rows]
        self._parsed_export = (content, events)
        return [replace(event) for event in events]


class ClosedBetaApplication:
    """Explicit preview/apply with a frozen published plan and durable retry.

    Every entry is serialized by PilotBot's operation lock. Approval tokens live
    only in memory, expire in ten minutes and are invalidated by any new command.
    Durable operations survive restart; resuming them requires a fresh preview.
    """
    HELP = ('Выбери действие в главном меню. Предпросмотр плана показывает изменения, не записывая их в Google Calendar. '
            'Чтобы опубликовать предложенный план, нажми кнопку подтверждения.')

    SCHEDULE_OCR_DEFERRED = ('Импорт расписания по фото перенесён в следующее обновление. '
                             'Подключи расписание TPU через /connect_tpu. Фото конспектов и ДЗ по-прежнему можно сохранять к занятиям.')

    def __init__(self, root, chat_id, adapter, *, source_factory=PilotSource, now=None, enable_plan_updates=False, access_store=None, enable_schedule_ocr=False):
        self.root = Path(root)
        self.chat_id = str(chat_id)
        # Internal opt-in exists only for dormant engine regression tests.
        # Production constructors intentionally keep schedule OCR deferred.
        self.enable_schedule_ocr = enable_schedule_ocr
        registry = UserRegistryStore(self.root / 'users_registry.json')
        accounts = registry.accounts()
        if any(account.telegram_chat_id != self.chat_id for account in accounts):
            raise ValueError('Pilot directory belongs to another account')
        self.account = accounts[0] if accounts else registry.get_or_create(self.chat_id)
        self.directory = UserStatePaths(self.root).directory(self.account.id)
        self.profile = UserPlanningProfileStore(self.directory / 'planning_profile.json')
        self.source = source_factory(UserProductStateStore(self.directory / 'product_state.json'))
        self.snapshot = UniversitySnapshotStore(self.directory / 'university_reconciliation.json')
        self.operations = DraftOperationStore(self.directory / 'draft_operations.json')
        self.adapter = adapter
        self.projector = DraftCalendarProjector(adapter)
        self.classes = PersonalEventSyncService(adapter, CalendarProjectionState(
            self.directory / 'university_calendar_projection.json'))
        self.now = now or (lambda: datetime.now(ZoneInfo(self.profile.load().profile.timezone)))
        self.pending = None
        self._last_calendar_list = None
        self._preview_calendar_hints = CalendarPreviewHints(self.directory / 'google_calendar_preview_hints.json')
        self._initial_preparation_placement = PreparationPlacementCache()
        self._schedule_delivery_check_after = None
        self.image_pending = None
        self.image_editing = False
        self.menu_setting_pending = None
        self.plan_ui = TelegramPlanPreview(self)
        self.personal_plans = TelegramPersonalPlans(self)
        self.projects = TelegramProjects(self)
        self.image_reader = ImageScheduleReader()
        self.image_path = self.directory / 'image_schedule.ics'
        self.updates = PublishedPlanUpdates(self) if enable_plan_updates else None
        self.replacements = TelegramReplacementReview(self)
        self.natural_text = create_per_user_natural_text_flow(
            self.account, self.directory, supported_intents=['create_task']) if enable_plan_updates else None
        if self.updates:
            self.HELP += (' Исчезнувшие пары: /review_missing. Переносы и удаления в Calendar: /review_calendar.')
        self.onboarding = TelegramOnboardingService(OnboardingStore(self.directory / 'onboarding.json'))
        self.handler = TelegramOnboardingHandler(
            self.account, self.directory, self.onboarding, self.source, self._source_events,
            self.profile, self._connected, lambda: 'Открой /weekly_preview для расчёта и подтверждения.',
            calendar_list=lambda: self._last_calendar_list or (),
            attendance_events_for_source=self._attendance_source_events,
        )
        if self.enable_schedule_ocr:
            self.HELP += ' Пришли фото расписания или JPEG/PNG/WebP; даты недели можно указать в подписи.'
            self.HELP += ' В предпросмотре можно выбрать «Повторять каждую неделю».'
        else:
            self.HELP += ' Фото конспектов и ДЗ можно сохранять к занятиям. Расписание подключается из TPU.'
        self.HELP += ' Сохранённые ранее занятия из фото: /image_status. Остановить их повторения: /stop_image_repeats.'
        self.HELP += ' Политика конфиденциальности: /privacy.'
        self.HELP += ' Неоднозначные замены занятий: /review_replacements.'
        self.HELP += ' Не посещаю предмет целиком: /exclude_subject Название предмета.'
        self.learning = TelegramLearningFlow(self)
        if self.natural_text:
            self.HELP += (' Можно написать «Покажи план», «Покажи мои задачи» или '
                          '«Добавь задачу купить учебник». Создание задачи — после подтверждения. '
                          'Задачи хранятся в /tasks, время в Calendar им ещё не назначено.')

        self.HELP += ' /projects — проекты и репетиторство; /unified_plan — общий план.'
        self.HELP += ' /manage — посещаемость занятий и предпросмотр плана.'
        self.HELP += ' /access — доступ и пробный период; /referral — приглашения; /saved_schedule, /materials и /export_data — сохранённые данные.'
        self.configure_access(access_store)

    @property
    def voice_plans_enabled(self):
        return bool(groq_free_api_key())

    def configure_access(self, store):
        """Inject the invite host ledger without changing custom factory signatures."""
        self.access = TelegramAccessFlow(self, store)

    def _attendance_source_events(self, source):
        if source.kind == 'tpu_group_page':
            snapshot = self.snapshot._load()
            namespace = tpu_group_identity_namespace(source.location)
            if snapshot['identity_namespace'] == namespace and snapshot['source_events']:
                return snapshot['source_events']
        return self._source_events(source)

    def _source_events(self, source):
        if getattr(source, 'kind', None) == 'tpu_group_page':
            events = self._read_tpu_events(source)
        else:
            events = self.source.events(source) if source.id != 'image-primary' else []
        if self.image_path.exists():
            now = self.now()
            horizon = self.profile.load().profile.planning_horizon_end(now)
            events += [UniversityEvent(
                uid=row['uid'], summary=row['summary'], description=row['description'],
                location=row['location'], dtstart=row['dtstart'], dtend=row['dtend'],
                event_type=EventType.from_string(row['event_type'] or ''), is_group_event=True,
                status=UniversityEventStatus.from_string(row['status']), sequence=row['sequence'],
            ) for row in image_calendar_events(self.image_path, now, horizon)]
        unique = {}
        for event in events:
            title = re.sub(r'\s*\((ЛК|ЛБ|ПР)\)\s*', ' ', event.summary, flags=re.IGNORECASE)
            key = (' '.join(title.casefold().split()), event.dtstart, event.dtend,
                   event.event_type, ' '.join(event.location.casefold().split()))
            unique.setdefault(key, event)
        return list(unique.values())

    def _read_tpu_events(self, source):
        fingerprint = sha256(source.location.encode()).hexdigest()
        failed = True
        try:
            events = self.source.events(source)
            failed = False
            return events
        finally:
            try:
                state = self.learning._state()
                status = state.get('tpu_read_status', {})
                if status.get('source') != fingerprint:
                    status = {'source': fingerprint}
                status['failed'] = failed
                if not failed:
                    status['last_success_at'] = self.now().isoformat()
                state['tpu_read_status'] = status
                self.learning._save(state)
            except (OSError, ValueError):
                _logger.warning('Could not store TPU read status')

    def _integration_status(self, *, refresh_tpu=False):
        settings = self.profile.load()
        product = self.source.state_store.load(self.account.id)
        source = product.sources.get(product.active_source_id)
        buttons = []
        if source and source.enabled and source.kind == 'tpu_group_page':
            if refresh_tpu:
                try:
                    self._read_tpu_events(source)
                except Exception:
                    pass  # The read records its outcome for the status below.
            state = self.learning._state()
            status = state.get('tpu_read_status', {})
            if status.get('source') != sha256(source.location.encode()).hexdigest():
                status = {}
            if status.get('failed'):
                tpu = 'Последняя загрузка не удалась. Повтори проверку позже.'
                if self.snapshot.personal_events():
                    tpu += ' Сохранённое расписание доступно.'
            elif status.get('last_success_at'):
                tpu = 'Расписание загрузилось.'
            else:
                tpu = 'Источник подключён. Время последней загрузки пока неизвестно.'
            if status.get('last_success_at'):
                stamp = datetime.fromisoformat(status['last_success_at']).astimezone(
                    ZoneInfo(settings.profile.timezone))
                tpu += f'\nПоследняя успешная загрузка — {stamp:%d.%m.%Y в %H:%M} ({settings.profile.timezone}).'
            incidents = state.get('source_update_incidents', [])
            if incidents and incidents[-1].get('category') in {'identity_conflict', 'plan_conflict', 'pending_confirmation'}:
                tpu += '\nПоследняя автопроверка плана потребовала внимания. Открой «Мой план» для деталей.'
            buttons.append([{'text': 'Повторить проверку ТПУ и Google', 'callback_data': 'main:integration_refresh'}])
        else:
            tpu = 'Источник ТПУ не подключён. Для первой настройки открой /start.'
            buttons.append([{'text': 'Проверить Google Calendar', 'callback_data': 'main:calendar'}])
        calendar = self.handler._calendar_status(status_only=True)
        buttons.extend(row for row in calendar['buttons'] if any(
            button['callback_data'] == 'main:connect_google' for button in row))
        buttons.append([{'text': '← Настройки', 'callback_data': 'main:settings'}])
        return self.reply(f'Расписание ТПУ\n{tpu}\n\nGoogle Calendar\n{calendar["text"]}', buttons)

    def schedule_ocr_deferred(self):
        self.image_pending = None
        self.image_editing = False
        return self.reply(self.SCHEDULE_OCR_DEFERRED)

    def handle_image(self, chat_id, content, caption=''):
        if str(chat_id) != self.chat_id:
            return None
        denied = self.access.guard()
        if denied:
            return denied
        if not self.enable_schedule_ocr:
            return self.schedule_ocr_deferred()
        self.pending = self.image_pending = None
        self.image_editing = False
        if not self.onboarding.store.load().timezone_configured:
            return self.reply('Сначала выбери часовой пояс через /start, затем пришли картинку.')
        try:
            timezone = self.profile.load().profile.timezone
            rows = self.image_reader.extract(content, caption, now=self.now(), timezone=timezone)
            token = uuid4().hex
            self.image_pending = (token, self.now() + timedelta(minutes=10), rows, timezone)
            self.image_editing = False
            return self._image_preview()
        except ImageScheduleError as error:
            return self.reply(str(error))
        except Exception:
            return self.reply('Не удалось распознать картинку. Расписание не изменено. Попробуй ещё раз.')

    def _image_preview(self):
        token, _, rows, _ = self.image_pending
        lines = ['Распознано из картинки. Проверь каждое занятие:']
        lines += [f'• {index}. {row["start"]:%d.%m.%Y %H:%M}–{row["end"]:%d.%m %H:%M}: {row["summary"]}'
                  + (f' ({row["location"]})' if row['location'] else '')
                  for index, row in enumerate(rows, 1)]
        buttons = [[{'text': 'Добавить расписание', 'callback_data': 'img:confirm:' + token},
                    {'text': 'Отмена', 'callback_data': 'img:cancel:' + token}]]
        if is_single_week(rows):
            buttons.append([{'text': 'Повторять каждую неделю', 'callback_data': 'img:weekly:' + token}])
            lines.append('Можно повторять эти занятия каждую неделю в те же дни и часы, начиная с указанной недели.')
        buttons.append([{'text': 'Исправить занятие', 'callback_data': 'img:edit:' + token}])
        lines.append('Добавить в источник расписания? Calendar изменится только после подтверждения /weekly_preview.')
        return self.reply('\n'.join(lines), buttons)

    def _edit_image_text(self, text):
        pending = self.image_pending
        if not pending or self.now() >= pending[1] or self.profile.load().profile.timezone != pending[3]:
            self.image_pending, self.image_editing = None, False
            return self.reply('Предложение устарело. Пришли картинку ещё раз.')
        try:
            number, title, start, end, location = (part.strip() for part in text.split('|'))
            index = int(number) - 1
            if not 0 <= index < len(pending[2]):
                raise ValueError('row')
            original = pending[2][index]
            corrected = validate_extraction({'events': [{
                'summary': title, 'start': datetime.strptime(start, '%d.%m.%Y %H:%M').isoformat(timespec='minutes'),
                'end': datetime.strptime(end, '%d.%m.%Y %H:%M').isoformat(timespec='minutes'),
                'location': location, 'event_type': original['event_type'],
            }]}, pending[3])[0]
            rows = list(pending[2])
            rows[index] = corrected
            # Do not let a correction silently merge two selected lessons.
            if len({row['uid'] for row in rows}) != len(rows):
                raise ValueError('duplicate')
            self.image_pending = (uuid4().hex, pending[1], rows, pending[3])
            self.image_editing = False
            return self._image_preview()
        except (ValueError, TypeError):
            return self.reply('Исправление не применено. Укажи номер из списка, название, начало, конец и место через |. '
                              'Например: 1 | Математика | 24.09.2026 10:00 | 24.09.2026 11:30 | Ауд. 204. '
                              'Чтобы выйти, открой /image_status или отправь новую команду.')

    def _image_callback(self, data):
        pending = self.image_pending
        if pending is None or self.now() >= pending[1]:
            self.image_pending = None
            self.image_editing = False
            return self.reply('Предложение устарело. Пришли картинку ещё раз.')
        if data.split(':')[-1] != pending[0]:
            return self.reply('Предложение устарело. Используй кнопки последнего предпросмотра.')
        if data == 'img:edit:' + pending[0]:
            self.image_editing = True
            return self.reply('Укажи номер занятия из предпросмотра и исправленные поля через |:\n'
                              '1 | Математика | 24.09.2026 10:00 | 24.09.2026 11:30 | Ауд. 204\n'
                              'Место можно оставить пустым после последнего |. Расписание ещё не изменено.')
        if data == 'img:cancel:' + pending[0]:
            self.image_pending = None
            self.image_editing = False
            return self.reply('Импорт отменён. Расписание не изменено.')
        weekly = data == 'img:weekly:' + pending[0]
        if data != 'img:confirm:' + pending[0] and not weekly:
            return self.reply('Кнопка не распознана.')
        if self.profile.load().profile.timezone != pending[3]:
            self.image_pending = None
            return self.reply('Часовой пояс изменился. Пришли картинку ещё раз.')
        self.pending = self.image_pending = None
        self.image_editing = False
        try:
            content = merged_image_calendar(self.image_path, pending[2], weekly=weekly)
            self._save_image_calendar(content)
            state = self.source.state_store.load(self.account.id)
            if not state.active_source_id:
                source = ScheduleSource('image-primary', 'local_file', str(self.image_path), 'Расписание из картинок')
                self.source.connect_and_preview(self.account.id, source)
                self.source.activate(self.account.id, source.id)
            if self.onboarding.store.load().step == OnboardingStep.SOURCE:
                response = self.onboarding.source_connected(state.active_source_id or 'image-primary')
                return self.reply(('Еженедельное расписание добавлено.\n' if weekly else 'Расписание добавлено.\n') + response['text'])
            return self.reply(('Еженедельное расписание добавлено. ' if weekly else 'Расписание добавлено. ')
                              + 'Открой /weekly_preview, чтобы проверить пары и подготовки перед записью в Calendar.')
        except Exception:
            return self.reply('Импорт не завершён. Пришли картинку ещё раз и проверь /weekly_preview.')

    def _save_image_calendar(self, content):
        temporary = None
        try:
            with NamedTemporaryFile('wb', dir=self.directory, delete=False) as output:
                temporary = Path(output.name)
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.image_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def reply(text, buttons=None):
        return {'text': text, 'buttons': buttons or []}

    def _connected(self):
        return self._connection_calendars() is not None

    def _initialize_calendar(self):
        return self.adapter.is_initialized or asyncio.run(self.adapter.initialize())

    def _connection_calendars(self, *, abandon=None):
        if abandon is not None and abandon.is_set():
            return None
        if not self._initialize_calendar():
            return None
        if abandon is not None and abandon.is_set():
            return None
        return self._list_visible_calendars()

    def _list_visible_calendars(self):
        # The pilot adapter authenticates without creating a calendar.
        calendars = self.adapter.list_visible_calendars()
        self._last_calendar_list = calendars
        return calendars

    def _calendar_disconnected(self):
        token_path = getattr(self.adapter, 'token_path', None)
        if not token_path:
            return False
        try:
            Path(token_path).stat()
        except FileNotFoundError:
            return True
        return False

    def handle_text(self, chat_id, text, *, message=None):
        if str(chat_id) != self.chat_id:
            return None
        access_reply = self.access.text(text)
        if access_reply is not None:
            return access_reply
        if not self.enable_schedule_ocr:
            self.image_pending = None
            self.image_editing = False
        if isinstance(text, str) and text.strip() and text.split()[0].split('@')[0] == '/image_status':
            self.image_editing = False
            return self._image_status()
        if self.image_editing and isinstance(text, str) and text.strip() and not text.lstrip().startswith('/'):
            return self._edit_image_text(text)
        self.image_editing = False
        self.pending = None
        self.image_pending = None
        if not isinstance(text, str) or not text.strip():
            return self.reply(self.HELP)
        command = text.split()[0].split('@')[0]
        reply_context, is_reply = self.learning.reply_context(message or {})
        if not text.lstrip().startswith('/') and reply_context and (
                reply_context['kind'].startswith('feedback:') or reply_context['kind'] in {'remaining', 'preparation_end'}):
            return self.learning.handle_text(text, lesson_id=reply_context['lesson_id'],
                                             source_message_id=(message or {}).get('message_id'),
                                             prompt_kind=reply_context['kind'], prompt_revision=reply_context.get('revision'))
        if text.lstrip().startswith('/'):
            self.handler.cancel_profile_preferences()
            self.plan_ui.clear()
        self.projects.pending = None
        if command in PROJECT_COMMANDS:
            self.personal_plans.clear()
            self.menu_setting_pending = None
            denied = self.access.guard()
            if denied:
                return denied
            try:
                return self.projects.text(command, text.strip()[len(text.split()[0]):].strip())
            except (OSError, ValueError):
                return self.reply('Не удалось безопасно прочитать или сохранить проект. Повтори позже.')
        if command in {'/help', '/menu'} or text.strip().casefold() in {'помощь', 'команды', 'меню', 'что ты умеешь'}:
            self.personal_plans.clear()
            self.menu_setting_pending = None
            self._clear_menu_lesson_selection()
            if self.natural_text:
                self.natural_text.awaiting_title = False
            return menu_reply()
        if text.lstrip().startswith('/'):
            self.personal_plans.clear()
        elif not (message or {}).get('reply_to_message') and (
                self.personal_plans.awaiting or PERSONAL_PLAN_PREFIX.match(text.strip())
                or HOMEWORK_ACTION.match(text) or PREPARATION_ACTION.match(text)):
            denied = self.access.guard()
            if denied:
                self.personal_plans.clear()
                return denied
            self.personal_plans.awaiting = True
            return self.personal_plans.propose(text)
        if self.menu_setting_pending:
            setting = self.menu_setting_pending
            self.menu_setting_pending = None
            if command == '/cancel':
                return menu_reply()
            if not text.lstrip().startswith('/'):
                command_name = {'source': '/connect_tpu', 'sleep': '/sleep', 'travel': '/travel'}[setting]
                response = self.handle_text(chat_id, command_name + ' ' + text.strip())
                if setting in {'sleep', 'travel'} and isinstance(response, dict):
                    retry = 'main:' + setting
                    response = dict(response)
                    response['buttons'] = [*response.get('buttons', []), [
                        {'text': 'Повторить ввод', 'callback_data': retry},
                    ]]
                    return with_menu_button(response)
                return response
        try:
            if command == '/start':
                self._clear_menu_lesson_selection()
            if command == '/start' and self.onboarding.store.load().step == OnboardingStep.COMPLETE:
                return menu_reply()
            if command == '/manage':
                return self.management_home()
            preference = self.handler.try_handle_profile_preferences(text)
            if preference is not None:
                return preference
            preference = self.handler.try_handle_preferences(text)
            if preference is not None:
                return preference
            if self.natural_text:
                normalized = normalized_request(text)
                if command == '/cancel' or normalized in {'отмена', 'отмени', 'отменить'}:
                    state = self.learning._state()
                    state.pop('selection', None)
                    state.pop('schedule_image', None)
                    self.learning._save(state)
                    self.learning.cancel_estimate_input()
                    context = self.learning.store.get_context()
                    if context and context.get('lesson_id'):
                        self.learning.store.set_context(context['lesson_id'])
                    return self.natural_text.cancel()
                if not is_reply and normalized in TEXT_PREVIEW_REQUESTS:
                    self.natural_text.awaiting_title = False
                    return self.preview()
                if not is_reply and normalized in TEXT_TASK_REQUESTS:
                    self.natural_text.awaiting_title = False
                    return self.natural_text.list_tasks(chat_id)
                if not is_reply and not text.lstrip().startswith('/') and self.natural_text.accepts_task_text(text):
                    return self.natural_text.propose(chat_id, text, now=self.now())
            reply_lesson = reply_context.get('lesson_id') if reply_context else None
            learning = self.learning.handle_text(text, lesson_id=reply_lesson,
                source_message_id=(message or {}).get('message_id'), unknown_reply=is_reply and reply_lesson is None,
                prompt_kind=reply_context.get('kind') if reply_context else None,
                prompt_revision=reply_context.get('revision') if reply_context else None)
            if learning is not None:
                return learning
            if self.natural_text:
                if command == '/tasks':
                    self.natural_text.awaiting_title = False
                    parts = text.split()
                    if len(parts) == 1 or len(parts) == 2 and parts[1].isdigit() and len(parts[1]) <= 6:
                        return self.natural_text.list_tasks(chat_id, int(parts[1]) if len(parts) == 2 else 1)
                    return self.reply('Открой /tasks или /tasks 2 для следующей страницы.')
                if command == '/done':
                    self.natural_text.awaiting_title = False
                    title = text.partition(' ')[2].strip()
                    return (self.natural_text.request_completion(title) if title
                            else self.natural_text.list_tasks(chat_id))
                if command == '/task':
                    self.natural_text.awaiting_title = False
                    title = text.partition(' ')[2].strip()
                    return (self.natural_text.propose(chat_id, 'Добавь задачу ' + title, now=self.now())
                            if title else self.natural_text.handle_callback(chat_id, 'nt:new'))
                if not is_reply and not text.lstrip().startswith('/') and (
                        self.natural_text.accepts_task_text(text)
                        or self.onboarding.store.load().step in {
                            OnboardingStep.CALENDAR, OnboardingStep.COMPLETE}):
                    response = self.natural_text.propose(chat_id, text, now=self.now())
                    return response
                if text.lstrip().startswith('/'):
                    self.natural_text.awaiting_title = False
            if command == '/exclude_subject':
                name = text.partition(' ')[2].strip()
                prefs = AttendancePreferenceStore.load(self.directory / 'attendance_preferences.json')
                known = set(prefs.subjects)
                known.update(course_name(event.title) for event in self.snapshot.personal_events())
                known.update(course_name(event) for event in self.snapshot._load()['source_events'])
                matches = [subject for subject in known if subject.casefold() == name.casefold()]
                if len(matches) != 1:
                    return self.reply('Укажи точное название из расписания: /exclude_subject Название предмета.')
                prefs.exclude_subject(matches[0])
                prefs.save()
                return self.reply(f'«{matches[0]}»: не посещаю предмет. Он исключён из новых планов '
                                  'и разбора неопубликованных замен. Остальная посещаемость сохранена. '
                                  'Google Calendar не изменён; опубликованные события требуют отдельного разбора. '
                                  'Продолжи /review_replacements или /weekly_preview.')
            if command == '/review_replacements':
                response = self.replacements.review()
                self.access.previewed()
                return response
            if command == '/stop_image_repeats':
                if self.image_path.exists():
                    self._save_image_calendar(stop_weekly_image_calendar(self.image_path))
                return self.reply('Еженедельные повторения из фото остановлены. Уже записанный Calendar не изменён. '
                                  'Открой /weekly_preview и /review_missing, чтобы проверить изменения.')
            if command == '/review_missing' and self.updates:
                response = self.updates.review_missing()
                self.access.previewed()
                return response
            if command == '/review_calendar' and self.updates:
                arguments = text.split()[1:]
                if arguments:
                    if len(arguments) == 2 and arguments[0] == 'archive':
                        preview_logger.info('Calendar archive reconciliation outcome=dispatched')
                        return self.updates.reconcile_archived_deletion(arguments[1])
                    return self.reply('Для сверки используй /review_calendar archive и код архивной записи.')
                response = self.updates.review_calendar()
                self.access.previewed()
                return response
            if command in {'/weekly_preview', '/preparations', '/update_all', '/update_schedule'}:
                return self.preview(compact_tpu_failure=command == '/update_schedule')
            if command in {'/start', '/connect_tpu', '/attendance', '/sleep', '/travel', '/calendar_status'}:
                return self.handler.handle_text(chat_id, text)
            return self.reply(self.HELP)
        except PlanConflict as error:
            return self.reply(str(error))
        except HttpError as error:
            status = getattr(error.resp, 'status', None)
            try:
                details = json.loads(error.content).get('error', {})
                reasons = {item.get('reason') for item in details.get('errors', []) if isinstance(item, dict)}
                reasons.update(item.get('reason') for item in details.get('details', []) if isinstance(item, dict))
            except (ValueError, TypeError, AttributeError):
                reasons = set()
            if reasons & {'accessNotConfigured', 'SERVICE_DISABLED'}:
                message = ('Google Calendar API выключен в проекте приложения. '
                           'Оператору нужно включить Google Calendar API в Google Cloud и повторить /calendar_status.')
            elif status == 401:
                message = 'Google отклонил подключение. Повтори /connect_google, затем /calendar_status.'
            elif status == 403:
                message = 'Google запретил доступ к Calendar (403). Проверь разрешения приложения и включение Google Calendar API.'
            else:
                message = 'Google Calendar временно недоступен. Повтори /calendar_status позже.'
            return self.reply(message + ' Calendar не изменялся.')
        except Exception as error:
            if command == '/review_replacements':
                exception_class = _safe_diagnostic_exception_class(error)
                _logger.warning('replacement_source_validation_failed stage=review_runtime exception_class=%s',
                                exception_class)
                return self.reply('Проверка не завершена (код: replacement_review_runtime, '
                                  f'ошибка: {exception_class}). Calendar не изменялся. Повтори команду; '
                                  'при повторной ошибке обратись к оператору.')
            if command in {'/weekly_preview', '/preparations', '/update_all', '/update_schedule'}:
                exception_class = _safe_diagnostic_exception_class(error)
                _logger.warning('plan_preview_failed stage=command_preview exception_class=%s',
                                exception_class)
                return self.reply('Проверка не завершена. Calendar не изменялся. Повтори команду; '
                                  'при повторной ошибке обратись к оператору. '
                                  f'(код: plan_preview_runtime, ошибка: {exception_class}).'
                                  + ('\n' + provider_hint(error) if provider_hint(error) else ''))
            return self.reply('Проверка не завершена. Calendar не изменялся. Повтори команду; '
                              'при повторной ошибке обратись к оператору.')

    def handle_attachment(self, chat_id, message):
        if str(chat_id) != self.chat_id:
            return None
        denied = self.access.guard()
        if denied:
            return denied
        if not self.enable_schedule_ocr and self.learning.is_schedule_image_caption(message.get('caption', '')):
            return self.schedule_ocr_deferred()
        return self.learning.handle_attachment(message)

    def sync_learning(self):
        denied = self.access.guard()
        if denied or self.access._state().get('resume_required'):
            return denied or self.reply('Сначала нужен новый /weekly_preview и подтверждение.')
        if self.updates is None:
            return 'Материалы сохранены; автоматическая синхронизация этих изменений сейчас недоступна.'
        message = self.updates.sync_learning()
        state = self.learning._state()
        state['sync_pending'] = getattr(self, '_learning_plan_blocked', False)
        self.learning._save(state)
        self.learning.refresh()
        return message

    @staticmethod
    def _source_update_notice(previous, current, timezone_name):
        """Describe verified applied rows without preview or planner internals."""
        zone = ZoneInfo(timezone_name)
        before = previous.published_plan.get('rows', {})
        after = current.published_plan.get('rows', {})

        def interval(row):
            data = decode(row['data'])
            start = data.dtstart.replace(tzinfo=zone) if data.dtstart.tzinfo is None else data.dtstart.astimezone(zone)
            end = data.dtend.replace(tzinfo=zone) if data.dtend.tzinfo is None else data.dtend.astimezone(zone)
            end_format = '%d.%m %H:%M' if end.date() != start.date() else '%H:%M'
            return f'{start:%d.%m %H:%M}–{end:{end_format}}'

        def title(row):
            return ' '.join(row['data']['summary'].split())[:120]

        lessons = []
        preparation_counts = {'добавлено': 0, 'перенесено': 0, 'удалено': 0}
        for uid in sorted(before.keys() | after.keys()):
            old, new = before.get(uid), after.get(uid)
            row = new or old
            if row['kind'] == 'preparation':
                if old is None:
                    preparation_counts['добавлено'] += 1
                elif new is None:
                    preparation_counts['удалено'] += 1
                elif any(old['data'][key] != new['data'][key] for key in ('dtstart', 'dtend')):
                    preparation_counts['перенесено'] += 1
                continue
            if old is None:
                lessons.append(f'• Добавлено: {title(new)}, {interval(new)}.')
            elif new is None:
                lessons.append(f'• Отменено: {title(old)}, {interval(old)}.')
            elif any(old['data'][key] != new['data'][key] for key in ('dtstart', 'dtend', 'summary')):
                name = title(new) if title(old) == title(new) else f'{title(old)} → {title(new)}'
                lessons.append(f'• {name}: {interval(old)} → {interval(new)}.')
            elif (old['data'].get('location') != new['data'].get('location')
                  or old['data'].get('description', '').split('\nСтабильный ID личного события:')[0]
                  != new['data'].get('description', '').split('\nСтабильный ID личного события:')[0]):
                lessons.append(f'• {title(new)}, {interval(new)}: обновлены сведения о занятии.')
        lines = ['Расписание изменилось. Google Calendar обновлён.', *lessons[:8]]
        if len(lessons) > 8:
            lines.append(f'И ещё занятий с изменениями: {len(lessons) - 8}.')
        counts = [f'{kind} — {count}' for kind, count in preparation_counts.items() if count]
        if counts:
            lines.append('Подготовки: ' + ', '.join(counts) + '.')
        lines.extend(unplaced_preparation_lines(getattr(current, 'no_slot_reasons', {}), after, timezone_name))
        return '\n'.join(lines)

    @tpu_background_wave()
    def _refresh_background_schedule(self, timezone_name):
        operations = list(self.operations.load_all().values())
        if not self.updates or len(operations) != 1 or operations[0].status != 'confirmed':
            return
        old = operations[0]
        if old.published_plan.get('partial_checkpoint_review_required'):
            return
        if old.pending_plan_update.get('kind') == 'learning':
            raise PlanConflict('Сначала нужно завершить сохранение материалов в Google Calendar.')
        previous_pending, self.pending = self.pending, None
        review_diagnostic = None
        try:
            self.updates.sync_source_cancellations()
            response = self.preview(background=True)
            pending = self.pending
            if pending and pending[2] == 'plan-update':
                payload = pending[3]
                if payload.get('tpu_moves') or payload.get('retained_attendance_classes'):
                    review_diagnostic = digest(payload['rows'])
                else:
                    response = self.apply(pending[0], background=True)
        finally:
            self.pending = previous_pending
            # A verified cancellation can finish before a later preview fails.
            # Save its report even when the rest of the check needs another try.
            current = self.operations.load(old.id)
            updated = current.version != old.version
            state = self.learning._state()
            if updated:
                state['sync_pending'] = True
                clear_incidents(state)
                queue_success_notice(state, self._source_update_notice(old, current, timezone_name))
                self.learning._save(state)

        if review_diagnostic is not None:
            record_issue(state, category='pending_confirmation', diagnostic=review_diagnostic,
                         notice=REVIEW_NOTICE_TEXT)
        elif any(phrase in response['text'] for phrase in (
                'Изменений и повторных записей нет', 'Этот план уже опубликован')):
            clear_incidents(state)
        elif not updated or response.get('buttons'):
            self._record_schedule_conflict(state, response['text'], response.get('buttons'))
        self.learning._save(state)

    @staticmethod
    def _record_schedule_conflict(state, diagnostic, buttons=None):
        identity_issue = 'идентичност' in diagnostic.lower()
        record_issue(
            state,
            category='identity_conflict' if identity_issue else (
                'pending_confirmation' if buttons else 'plan_conflict'),
            diagnostic=diagnostic,
            notice=IDENTITY_NOTICE_TEXT if identity_issue else NOTICE_TEXT,
        )

    def _run_background_schedule(self, settings, now):
        schedule = RuntimeSchedule(self.directory / 'runtime_schedule.json', settings.maintenance_hours)
        state = self.learning._state()
        previous_attempt = state.get('source_attempt_at')
        slot = schedule.latest_due(now, previously_attempted=bool(previous_attempt))
        if slot is None:
            return
        now_utc = now.astimezone(timezone.utc)
        retry_minutes = state.get('source_retry_minutes', 0)
        if previous_attempt:
            previous_utc = datetime.fromisoformat(previous_attempt).astimezone(timezone.utc)
            if timedelta(0) <= now_utc - previous_utc < timedelta(minutes=max(5, retry_minutes)):
                return
        # Persist the attempt before provider work. An unfinished slot remains
        # due after restart and can be retried after the configured hour ends.
        state['source_attempt_at'] = now_utc.isoformat()
        state['source_retry_minutes'] = min(60, max(5, 2 * retry_minutes))
        self.learning._save(state)
        try:
            self._refresh_background_schedule(settings.profile.timezone)
        except PlanConflict as error:
            state = self.learning._state()
            self._record_schedule_conflict(state, str(error))
            self.learning._save(state)
        except Exception as error:
            state = self.learning._state()
            # Provider messages can contain URLs, credentials or account data.
            record_issue(state, category='provider_unavailable',
                         diagnostic=_safe_diagnostic_exception_class(error))
            self.learning._save(state)
            return
        schedule.mark_completed(slot.hour, slot)
        state = self.learning._state()
        state.pop('source_retry_minutes', None)
        self.learning._save(state)

    def _personal_calendar_busy_until(self, now):
        if self._calendar_disconnected():
            return None
        if not self._connected():
            raise CalendarNotConnected()

        # Use exact provider IDs when available. The legacy projection can
        # also establish ownership when no published-plan record exists.
        projections = self.classes.projection_state.rows
        class_uids = set(projections)
        class_ids = {(row.get('calendar_id'), row['event_id'])
                     for row in projections.values() if row.get('event_id')}
        for operation in self.operations.load_all().values():
            plan = operation.published_plan
            for uid, row in plan.get('rows', {}).items():
                if row['kind'] != 'class':
                    continue
                class_uids.add(uid)
                if row.get('event_id'):
                    class_ids.add((plan.get('calendar_id'), row['event_id']))

        for calendar in self._last_calendar_list:
            calendar_id = calendar.get('id')
            if not calendar_id:
                continue
            events = self.adapter.list_events_in_calendar(calendar_id, now, now + timedelta(seconds=1))
            for event in events:
                if (event.get('status') == 'cancelled' or event.get('transparency') == 'transparent'
                        or event.get('showAs') == 'free'):
                    continue
                uid = event.get('iCalUID')
                if ((calendar_id, event.get('id')) in class_ids
                        or (uid in class_uids and self.classes._owned(event, uid))):
                    continue
                interval = CalendarAvailabilityService._interval(event)
                if interval is None and (event.get('transparency') == 'opaque' or event.get('showAs') == 'busy'):
                    start = event.get('start', {}).get('date')
                    end = event.get('end', {}).get('date')
                    if start and end:
                        calendar_zone = ZoneInfo(calendar['timeZone']) if calendar.get('timeZone') else now.tzinfo
                        interval = tuple(datetime.fromisoformat(value).replace(tzinfo=calendar_zone)
                                         for value in (start, end))
                if interval and interval[0] <= now < interval[1]:
                    return interval[1]
        return None

    def _deliver_schedule_messages(self, settings, now, send_message):
        state = self.learning._state()
        notice = pending_notice(state)
        try:
            if queue_weekly_overview(state, now):
                self.learning._save(state)
            overview_due = weekly_overview_due(state, now)
        except Exception:
            _logger.warning('Weekly overview due check deferred')
            overview_due = False
        if not notice and not overview_due:
            return
        if any(block.start <= now < block.end
               for block in settings.sleep_commitments(now, now + timedelta(seconds=1))):
            return
        now_utc = now.astimezone(timezone.utc)
        if self._schedule_delivery_check_after and now_utc < self._schedule_delivery_check_after:
            return
        recheck = now_utc + timedelta(minutes=1)
        try:
            busy_until = self._personal_calendar_busy_until(now)
        except Exception:
            self._schedule_delivery_check_after = recheck
            _logger.warning('Schedule notifications deferred after Calendar availability check failed')
            return
        if busy_until is not None:
            self._schedule_delivery_check_after = min(busy_until.astimezone(timezone.utc), recheck)
            return
        self._schedule_delivery_check_after = None
        if notice:
            try:
                receipt = send_message(self.chat_id, notice['text'], [])
                if isinstance(receipt, dict) and type(receipt.get('message_id')) is int:
                    acknowledge_notice(state, notice['fingerprint'])
                    self.learning._save(state)
            except Exception:
                _logger.warning('Schedule notice delivery deferred')
        if overview_due:
            try:
                deliver_weekly_overview(self, now, send_message)
            except Exception:
                _logger.warning('Weekly overview delivery deferred')

    def background_tick(self, send_message, send_photo, send_document=None):
        """Called under the user's operation lock on every polling interval."""
        if not self.access.background_allowed(send_message):
            return []
        def guarded(sender):
            def deliver(*args, **kwargs):
                if not self.access.allowed():
                    raise PlanConflict(TelegramAccessFlow.DENIED)
                return sender(*args, **kwargs)
            return deliver
        send_message, send_photo = guarded(send_message), guarded(send_photo)
        send_document = guarded(send_document) if send_document else None
        if self.onboarding.store.load().step != OnboardingStep.COMPLETE:
            return []
        self.learning.refresh()
        settings = self.profile.load()
        zone = ZoneInfo(settings.profile.timezone)
        state = self.learning._state()
        if (state.get('sync_pending') or self.learning.store.has_pending_calendar_sync()
                or self.learning.store.pending_feedback_remainders()):
            try:
                self.sync_learning()
            except Exception:
                pass
        self._run_background_schedule(settings, self.now().astimezone(zone))
        state = self.learning._state()
        if (state.get('sync_pending') or self.learning.store.has_pending_calendar_sync()
                or self.learning.store.pending_feedback_remainders()):
            try:
                self.sync_learning()
            except Exception:
                pass
        self._deliver_schedule_messages(settings, self.now().astimezone(zone), send_message)
        return self.learning.deliver_due(send_message, send_photo, send_document)

    def _image_status(self):
        """Count saved image templates without changing state or contacting providers."""
        try:
            if not self.image_path.exists():
                weekly = dated = 0
            else:
                calendar = ICalendar.from_ical(self.image_path.read_bytes())
                events = [component for component in calendar.walk()
                          if component.name == 'VEVENT']
                weekly = sum(bool(component.get('X-PERSONAL-OS-WEEKLY'))
                             for component in events)
                dated = len(events) - weekly
        except Exception:
            return self.reply('Не удалось проверить локальное расписание из фото. '
                              'Файл и Google Calendar не изменены. Обратись к оператору.')
        return self.reply('Расписание из фото: '
                          f'еженедельных шаблонов — {weekly}; разовых занятий — {dated}. '
                          'Google Calendar не изменён.')

    def management_home(self):
        self.pending = None
        self.handler._attendance_editor = None
        self.handler._attendance_session = None
        return self.reply('Настройки учебного расписания. Выбери нужный раздел. Изменения посещаемости попадут в Calendar после нового предпросмотра и подтверждения.', [[
            {'text': 'Посещаемость занятий', 'callback_data': 'manage:attendance'},
        ], [
            {'text': 'Предпросмотр плана', 'callback_data': 'manage:preview'},
        ], [
            {'text': '← Главное меню', 'callback_data': 'main:open'},
        ]])

    def _clear_menu_lesson_selection(self):
        state = self.learning._state()
        if state.pop('selection', None) is not None:
            self.learning._save(state)
        self.learning.cancel_estimate_input()

    def handle_callback(self, chat_id, data):
        if str(chat_id) != self.chat_id:
            return None
        safe_menu_callbacks = {
            'main:open', 'main:cancel', 'main:help', 'main:learning',
            'main:tasks', 'main:materials_saved', 'main:referral', 'main:access',
        }
        denied = None if isinstance(data, str) and data in safe_menu_callbacks else self.access.guard()
        if denied:
            return denied
        if not isinstance(data, str):
            return self.reply(self.HELP)
        if data.startswith('projects:'):
            self.pending = self.image_pending = None
            self.image_editing = False
            self.menu_setting_pending = None
            self.handler.cancel_profile_preferences()
            self.plan_ui.clear()
            self.personal_plans.clear()
            try:
                return self.projects.callback(data)
            except (OSError, ValueError):
                return self.reply('Не удалось безопасно прочитать или сохранить проект. Повтори позже.')
        self.projects.pending = None
        if data.startswith('personal:'):
            self.pending = self.image_pending = None
            self.image_editing = False
            self.menu_setting_pending = None
            self.handler.cancel_profile_preferences()
            self.plan_ui.clear()
            self._clear_menu_lesson_selection()
            return self.personal_plans.callback(data)
        self.personal_plans.clear()
        if not data.startswith('pref:'):
            self.handler.cancel_profile_preferences()
        if data.startswith(('planui:', 'planpref:', 'planomit:')):
            self.handler.cancel_profile_preferences()
            return self.plan_ui.callback(data)
        if data.startswith('pref:'):
            if any(operation.projection_pending or operation.pending_plan_update
                   for operation in self.operations.load_all().values()):
                self.handler.cancel_profile_preferences()
                return self.reply('Сначала проверь незавершённую публикацию. Настройки не изменены.', [[
                    {'text': 'Проверить план', 'callback_data': 'main:plan'}]])
            self.pending = None
            self.plan_ui.clear()
            return self.handler.handle_callback(chat_id, data)
        if data.startswith('main:'):
            self.handler.cancel_profile_preferences()
            self.plan_ui.clear()
            self.pending = self.image_pending = None
            self.image_editing = False
            self.menu_setting_pending = None
            self._clear_menu_lesson_selection()
            if data in {'main:open', 'main:cancel'}:
                return menu_reply()
            if data == 'main:help':
                return self.reply('«Добавить личный план» запишет встречу, тренировку или другое событие '
                                  'в основной Google Calendar после проверки и подтверждения. '
                                  'Чтобы добавить ДЗ или материал, открой '
                                  '«Задания и материалы» → «Добавить ДЗ или материалы», выбери занятие и отправь текст, '
                                  'фото или файл. Можно также ответить на сообщение бота с вопросом по конкретной паре. '
                                  'После сохранения проверь срок и время подготовки. Кнопки «Изменить срок» и '
                                  '«Изменить время» помогут уточнить дату и длительность ДЗ. '
                                  'Подготовка привязана к занятию; отдельный список заданий не назначает время в календаре. '
                                  'Предпросмотр плана ничего не меняет в Google Calendar; публикация предложенного плана '
                                  'требует нажатия кнопки подтверждения. '
                                  'Если что-то непонятно, напиши в комментарии канала.', [
                    [{'text': 'Открыть задания и материалы', 'callback_data': 'main:learning'}],
                    [{'text': 'Канал и комментарии', 'url': 'https://t.me/myaicalendar_updates'}],
                    [{'text': '← Главное меню', 'callback_data': 'main:open'}],
                ])
            if data == 'main:plan':
                return with_menu_button(self.handle_text(chat_id, '/weekly_preview'))
            if data == 'main:learning':
                buttons = [
                    [{'text': 'Список заданий', 'callback_data': 'main:tasks'}],
                    [{'text': 'Добавить ДЗ или материалы', 'callback_data': 'main:materials'}],
                    [{'text': 'Сохранённые материалы', 'callback_data': 'main:materials_saved'}],
                ]
                if self.natural_text:
                    buttons.insert(1, [{'text': 'Добавить задачу', 'callback_data': 'main:task_add'}])
                buttons.append([{'text': '← Главное меню', 'callback_data': 'main:open'}])
                return self.reply('Задания и материалы. Выбери раздел.', buttons)
            if data == 'main:task_add':
                return with_menu_button(self.natural_text.handle_callback(chat_id, 'nt:new')) if self.natural_text else menu_reply()
            if data == 'main:tasks':
                return with_menu_button(self.reply('Список заданий — личный список без назначения времени в Google Calendar.\n'
                                                  + self.handle_text(chat_id, '/tasks')['text']))
            if data == 'main:materials':
                return with_menu_button(self.learning.material_entry())
            if data == 'main:materials_saved':
                return with_menu_button(self.handle_text(chat_id, '/materials'))
            if data == 'main:attendance':
                return with_menu_button(self.handler.attendance_editor_start())
            if data == 'main:settings':
                current = self.profile.load()
                product = UserProductStateStore(self.directory / 'product_state.json').load(self.account.id)
                source = product.sources.get(product.active_source_id)
                source_text = source.location if source else 'не подключён'
                return self.reply(f'Настройки\nСон: {current.sleep_start}–{current.sleep_end}; выходные до {current.weekend_sleep_end}.\n'
                                  f'Дорога в одну сторону: {current.profile.travel_minutes_each_way} мин.\n'
                                  f'Подготовка ЛК / ПР / ЛБ: {current.profile.lecture_minutes} / {current.profile.practical_minutes} / {current.profile.lab_minutes} мин.\n'
                                  f'Окно: {current.profile.preparation_window_days} дней; блок до {current.profile.max_single_block_minutes} мин.\n'
                                  f'Часовой пояс: {current.profile.timezone}.\nИсточник: {source_text[:250]}', [
                    [{'text': 'Статус доступа', 'callback_data': 'main:access'}],
                    [{'text': 'Статус ТПУ и Google Calendar', 'callback_data': 'main:calendar'}],
                    [{'text': 'Подключить Google Calendar', 'callback_data': 'main:connect_google'}],
                    [{'text': 'Источник расписания TPU', 'callback_data': 'main:source'}],
                    [{'text': 'Режим сна', 'callback_data': 'main:sleep'},
                     {'text': 'Время на дорогу', 'callback_data': 'main:travel'}],
                    [{'text': 'Длительность подготовки', 'callback_data': 'planpref:open:duration'}],
                    [{'text': 'Окно и лимиты', 'callback_data': 'planpref:open:limits'}],
                    [{'text': 'Посещаемость', 'callback_data': 'main:attendance'}],
                    [{'text': '← Главное меню', 'callback_data': 'main:open'}],
                ])
            if data in {'main:calendar', 'main:integration_refresh'}:
                return self._integration_status(refresh_tpu=data == 'main:integration_refresh')
            if data == 'main:connect_google':
                return self.reply('Подключение Google в этом режиме недоступно. Открой подключение через основной бот.', [[
                    {'text': '← Настройки', 'callback_data': 'main:settings'},
                ]])
            if data == 'main:source':
                return self.reply('Источник расписания уже выбран. Смена TPU-источника после завершения настройки '
                                  'требует отдельной проверки. Обратись к оператору; эта кнопка не переключает источник.', [[
                    {'text': '← Настройки', 'callback_data': 'main:settings'},
                ]])
            if data in {'main:sleep', 'main:travel'}:
                return self.handler.profile_preferences_start(data.split(':')[1])
            if data == 'main:access':
                return with_menu_button(self.handle_text(chat_id, '/access'))
            if data == 'main:referral':
                return with_menu_button(self.handle_text(chat_id, '/referral'))
            return menu_reply()
        if data.startswith(('manage:', 'ate:')):
            self.pending = self.image_pending = None
            self.image_editing = False
            if data == 'manage:home':
                return self.management_home()
            if data == 'manage:attendance':
                return self.handler.attendance_editor_start()
            if data == 'manage:preview':
                return self.preview()
            if data.startswith('ate:'):
                return self.handler.attendance_editor_callback(data)
            return self.management_home()
        if data.startswith('learn:'):
            return with_menu_button(self.learning.handle_callback(data))
        if self.natural_text and data.startswith(('nl:', 'nt:')):
            self.pending = self.image_pending = None
            self.image_editing = False
            if data == 'nt:plan':
                self.natural_text.awaiting_title = False
                return self.handle_text(chat_id, '/weekly_preview')
            return self.natural_text.handle_callback(chat_id, data)
        if data.startswith('img:'):
            if not self.enable_schedule_ocr:
                return self.schedule_ocr_deferred()
            return self._image_callback(data)
        self.image_pending = None
        self.image_editing = False
        if data.startswith('replacement:'):
            return self.replacements.handle_callback(data)
        if data.startswith('pilot:apply:'):
            return self.apply(data.removeprefix('pilot:apply:'))
        self.pending = None
        if data == 'pilot:cancel':
            return self.reply('Предложение отменено. Запись в Calendar не выполнялась.')
        try:
            if data.startswith(('ob:timezone:', 'ob:style:', 'att:')) or data == 'ob:calendar:check':
                return self.handler.handle_callback(chat_id, data)
        except Exception:
            return self.reply('Не удалось проверить настройки. Повтори /start; Calendar не изменялся.')
        return self.reply('Эта кнопка больше не поддерживается. Открой /weekly_preview.')

    def planning_busy(self, start, end, *, calendars=None, first_pages=None):
        """Read shared Google occupancy plus confirmed local tutoring."""
        availability = CalendarAvailabilityService(self.adapter, excluded_calendar_names=())
        return availability.load(start, end, calendars=calendars, first_pages=first_pages,
                                 local_commitments=self.projects.tutoring.fixed_commitments())

    @staticmethod
    def _classes_overlap_tutoring(class_intervals, tutoring):
        return any(start < block.end and end > block.start
                   for block in tutoring for start, end in class_intervals)

    def _planning_window(self):
        settings = self.profile.load()
        return settings, self.now().astimezone(ZoneInfo(settings.profile.timezone))

    def _initial_plan_draft(self, settings, now, events, busy, *, placement_cache):
        horizon = settings.profile.planning_horizon_end(now)
        commitments = [*settings.sleep_commitments(now, horizon),
                       *settings.routine_commitments(now, horizon, events),
                       *CalendarAvailabilityService(self.adapter).hard_commitments(busy)]
        estimates = self.learning.store.future_preparation_minutes(events)
        planner = AdaptivePreparationService(settings.profile, preparation_minutes=estimates)
        return planner.build_draft([event for event in events if now <= event.start_time < horizon],
                                   now=now + timedelta(minutes=15), fixed_commitments=commitments,
                                   placement_cache=placement_cache)

    def _start_preparation_candidate(self, operation, settings, now, busy, tpu_prefetch, candidate):
        source, read = tpu_prefetch
        if not read.is_pending() or not _placement_slot.acquire(blocking=False):
            return

        def place():
            # The worker may finish after the actual inputs arrive. Only its
            # request-local cache can change, and the actual planner checks it.
            try:
                snapshot = self.snapshot._load()
                if (not snapshot['personal_events'] or snapshot['identity_namespace']
                        != tpu_group_identity_namespace(source.location)):
                    return
                prefs = AttendancePreferenceStore.load(self.directory / 'attendance_preferences.json')
                events = self.snapshot.personal_events_with_preferences(
                    prefs, snapshot['personal_events'], source_events=snapshot['source_events'])
                events = [replace(event, start_time=event.start_time.astimezone(now.tzinfo),
                                  end_time=event.end_time.astimezone(now.tzinfo)) for event in events
                          if event.end_time > now and not event.metadata.get('source_duplicate_of')
                          and not prefs.subject_is_excluded(event.title)]
                if not read.is_pending():
                    return
                if operation is not None:
                    preferences = operation.published_plan.get('replacement_preferences', {})
                    suppressed = set(preferences.get('no_preparation', ()))
                    # The placement worker only warms automatic preparation slots.
                    if all(event.id in suppressed or event.metadata.get('auto_preparation') is False
                           for event in events):
                        return
                with preview_stage('speculative_placement'):
                    if operation is None:
                        self._initial_plan_draft(settings, now, events, busy, placement_cache=candidate)
                    else:
                        self.updates._personal_calendar_draft(operation, settings, now, events, busy,
                            placement_cache=candidate, placement_only=True)
            except Exception as error:
                _logger.debug('Tentative preparation placement skipped (%s).',
                              _safe_diagnostic_exception_class(error))
            finally:
                _placement_slot.release()

        try:
            _placement_worker.submit(copy_context().run, place)
        except RuntimeError:
            _placement_slot.release()

    def _inputs(self, *, allow_source_review=False, allow_replacement_review=False,
                check_calendar=True, preview_calendars=None, read_calendars=None,
                planning_window=None, first_availability_pages=None, tpu_prefetch=None,
                candidate_placement=None, candidate_operation=None):
        """Fill the optional preview list from this request's connection check."""
        self._input_signature_context = None
        self.verified_tpu_moves = {}
        self.started_tpu_moves = {}
        settings, now = planning_window or self._planning_window()
        zone = now.tzinfo
        def source_inputs():
            with preview_stage('source_inputs'):
                return self._reconcile_plan_inputs(settings, zone, now, allow_source_review,
                                                   allow_replacement_review, tpu_prefetch)

        def calendar_inputs(calendars, abandon=None):
            if calendars is None:
                with preview_stage('calendar_discovery'):
                    calendars = self._connection_calendars(abandon=abandon)
                if calendars is None:
                    raise CalendarNotConnected()
            if abandon is not None and abandon.is_set():
                return calendars, []
            with preview_stage('calendar_availability'):
                busy = self.planning_busy(now, settings.profile.planning_horizon_end(now),
                                          calendars=calendars, first_pages=first_availability_pages)
            if candidate_placement is not None:
                self._start_preparation_candidate(candidate_operation, settings, now, busy, tpu_prefetch,
                                                  candidate_placement)
            return calendars, busy

        if check_calendar and (read_calendars is not None or tpu_prefetch is not None):
            # Only this worker touches the Calendar transport until we join.
            # An unpublished preview discovers calendars while the TPU read runs.
            abandon = Event() if read_calendars is None else None

            def read_calendar():
                with tpu_prefetch[1].during_lookup() if abandon is not None else nullcontext():
                    return calendar_inputs(read_calendars, abandon)

            with ThreadPoolExecutor(max_workers=1) as worker:
                future = worker.submit(copy_context().run, read_calendar)
                try:
                    # Preserve the unpublished path's source-before-Calendar error order.
                    events, signature, alternatives, verified_moves = source_inputs()
                except BaseException:
                    if abandon is not None:
                        abandon.set()
                        future.cancel()
                    raise
                with preview_stage('availability_wait'):
                    calendars, busy = future.result()
        else:
            events, signature, alternatives, verified_moves = source_inputs()
            busy = []
            if check_calendar:
                calendars, busy = calendar_inputs(None)
        if check_calendar and preview_calendars is not None:
            preview_calendars.extend(calendars)
        self._input_signature_context = (signature, alternatives)
        self.verified_tpu_moves = verified_moves
        return settings, now, events, signature, busy

    def _reconcile_source_snapshot(self, raw, snapshot, prefs, operations, now, horizon_end, namespace,
                                   *, prepare=False):
        zone = now.tzinfo
        historical = set()
        verified_moves = {}
        started_moves = {} if prepare else self.started_tpu_moves
        moved_lab_origins = {}
        if len(operations) == 1:
            base = operations[0].published_plan
            historical = {uid for uid in self.updates.frozen_rows(base, now)
                          if base['rows'][uid]['kind'] == 'class'}
            recovery_history = base.get('recovery_history', {})
            historical.update(uid for uid, item in recovery_history.items()
                              if item.get('row', {}).get('kind') == 'class')
            saved_events = {event.id: event for event in snapshot['personal_events']}
            saved_sources = {event.uid: event for event in snapshot['source_events']}
            observations = raw
            same_tpu_source = namespace and snapshot['identity_namespace'] in {None, namespace}
            if same_tpu_source:
                observations = [replace(event) for event in raw]
                try:
                    self.snapshot._apply_durable_identity_aliases(
                        namespace, observations, snapshot['identity_aliases'])
                except ProtectedHistoryConflict as error:
                    raise PlanConflict(str(error)) from error
            for uid in sorted(historical):
                archived = recovery_history.get(uid, {})
                data = (archived.get('row') or base['rows'][uid])['data']
                saved = saved_events.get(uid)
                decision = (base.get('manual_resolutions', {}).get(uid)
                            or archived.get('resolution'))
                evidence = decision.get('source_identity') if decision else {
                    'uid': data['system_source_event_id'],
                    'start': data['dtstart'], 'end': data['dtend'],
                }
                if same_tpu_source and not archived and decision is None and saved is not None:
                    started = _observed_started_source_slot(data, saved, observations, now)
                    if (started and started.uid not in {event.university_event_uid
                                                         for event in saved_events.values() if event.id != uid}
                            and not any(row['kind'] == 'class' and row['data']['system_source_event_id'] == started.uid
                                        for other, row in base['rows'].items() if other != uid)
                            and not any(record.get('row', {}).get('data', {}).get('system_source_event_id') == started.uid
                                        for record in recovery_history.values())):
                        if started.uid != saved.university_event_uid:
                            # Reuse the protected personal row for this occurrence.
                            index = observations.index(started)
                            if any(event.uid == saved.university_event_uid for event in observations):
                                raise PlanConflict('ТПУ вернул несколько записей для сохранённого занятия.')
                            raw[index] = replace(raw[index], uid=saved.university_event_uid)
                            observations[index] = replace(started, uid=saved.university_event_uid)
                        started_moves[uid] = (started.dtstart, started.dtend)
                        continue
                if (same_tpu_source and uid in base['rows']
                        and not archived and decision is None and saved is not None
                        and saved.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}):
                    future = _observed_moved_source_slot(
                        data, saved, observations, now, saved_sources=saved_sources)
                    if (future and sum(event.university_event_uid == saved.university_event_uid
                                       for event in saved_events.values()) == 1
                            and not any(row['kind'] == 'class'
                                        and row['data']['system_source_event_id'] == future.uid
                                        for other, row in base['rows'].items() if other != uid)
                            and not any(record.get('row', {}).get('data', {}).get('system_source_event_id') == future.uid
                                        for record in recovery_history.values())):
                        if future.dtstart <= now:
                            started_moves[uid] = (future.dtstart, future.dtend)
                            continue
                        if future.dtstart < horizon_end:
                            original = datetime.fromisoformat(data['dtstart']).astimezone(zone)
                            original_end = datetime.fromisoformat(data['dtend']).astimezone(zone)
                            origin_uid, slot = data['system_source_event_id'], f'{original.weekday()}:{original:%H:%M}'
                            if future.event_type == EventType.LAB:
                                previous_origin = saved.metadata.get('tpu_move_lab_origin')
                                if (isinstance(previous_origin, list) and len(previous_origin) == 3
                                        and previous_origin[0] == origin_uid):
                                    origin_uid, slot = previous_origin[1:]
                            preference = prefs.subjects.get(course_name(future))
                            previous = replace(future, uid=origin_uid, dtstart=original,
                                               dtend=original_end, attendance_slot_key=slot)
                            if (preference is None or preference.attends(future) is True
                                    or preference.attends(previous) is not False):
                                verified_moves[uid] = (future.uid, future.dtstart, future.dtend)
                                if future.event_type == EventType.LAB:
                                    moved_lab_origins[uid] = (future.uid, origin_uid, slot)
                                continue
                        else:
                            continue  # The move will enter planning when its new slot is in range.
                # Completed source corrections cannot feed future planning.
                if (decision is None and saved is not None
                        and datetime.fromisoformat(data['dtend']) <= now
                        and saved.end_time <= now
                        and not any(
                            event.uid in {data['system_source_event_id'], saved.university_event_uid}
                            and event.dtend > now
                            for event in observations
                        )):
                    continue
                # A preview reconciles source state before approval. That mutable
                # snapshot must never redefine the identity of published history.
                reason = None
                if saved is None:
                    reason = 'нет сохранённой строки источника'
                elif saved.university_event_uid != data['system_source_event_id']:
                    reason = 'идентификаторы в сохранённом и опубликованном расписаниях различаются'
                elif evidence and evidence['uid'] != saved.university_event_uid:
                    reason = 'идентификатор в журнале ручных решений отличается'
                elif evidence and (datetime.fromisoformat(evidence['start']) != saved.start_time
                                   or datetime.fromisoformat(evidence['end']) != saved.end_time):
                    reason = 'время сохранённого занятия отличается от исходного'
                elif not evidence and any(event.uid == data['system_source_event_id'] for event in raw):
                    reason = 'в старом ручном решении нет исходной идентичности, а занятие есть в экспорте ТПУ'
                if reason:
                    title = ' '.join(data['summary'].split())[:100]
                    start = datetime.fromisoformat(data['dtstart']).astimezone(zone)
                    end = datetime.fromisoformat(data['dtend']).astimezone(zone)
                    def interval(left, right):
                        return f'{left.astimezone(zone):%d.%m.%Y %H:%M}–{right.astimezone(zone):%d.%m.%Y %H:%M}'

                    details = []
                    related = {data['system_source_event_id']: 'опубликованного ID'}
                    if saved:
                        details.append('Снимок: ' + interval(saved.start_time, saved.end_time))
                        related.setdefault(saved.university_event_uid, 'сохранённого ID')
                    if decision:
                        kind = {'moved': 'перенос', 'deleted': 'удаление'}.get(decision.get('kind'), 'неизвестное')
                        details.append(f'Ручное решение: {kind}, ' + ('есть исходное время' if evidence else 'нет исходного времени'))
                        if evidence:
                            related.setdefault(evidence['uid'], 'ID из журнала')
                    for event in raw:
                        if event.uid in related:
                            details.append(f'Экспорт ТПУ для {related[event.uid]}: ' + interval(event.dtstart, event.dtend))
                    diagnostic = ('Исходная идентичность уже начавшегося занятия не подтверждена.\n'
                                  f'{title} · {start:%d.%m.%Y %H:%M}–{end:%H:%M} ({zone.key}).\n'
                                  f'Причина: {reason}.\n' + '\n'.join(details[:6])
                                  + '\nИстория и журналы сохранены.')
                    raise PlanConflict(diagnostic)
        published_ids = {uid for operation in operations
                         for uid in {*operation.published_plan.get('rows', {}),
                                     *operation.published_plan.get('recovery_history', {}),
                                     *operation.published_plan.get('source_resolutions', []),
                                     *operation.published_plan.get('manual_resolutions', {})}}
        published_source_ids = set()
        for operation in operations:
            plan = operation.published_plan
            published_source_ids.update(plan.get('source_resolutions', []))
            for row in plan.get('rows', {}).values():
                data = row.get('data', {})
                if data.get('system_source_event_id'):
                    published_source_ids.add(data['system_source_event_id'])
            for record in plan.get('recovery_history', {}).values():
                row = record.get('row', {})
                data = row.get('data', {})
                if data.get('system_source_event_id'):
                    published_source_ids.add(data['system_source_event_id'])
            for decision in plan.get('manual_resolutions', {}).values():
                identity = decision.get('source_identity') or {}
                if identity.get('uid'):
                    published_source_ids.add(identity['uid'])
                row = decision.get('row', {})
                data = row.get('data', {})
                if data.get('system_source_event_id'):
                    published_source_ids.add(data['system_source_event_id'])
        prior_personal_ids = {event.id for event in snapshot['personal_events']}
        reconcile = self.snapshot.prepare_reconciliation if prepare else self.snapshot.reconcile
        try:
            result = reconcile(raw, AttendanceRuleService(PersonalAttendanceRule(
                id='pilot-attendance', description='Pilot attendance',
                metadata={'attendance_preferences': prefs.as_rule_metadata()},
            )), required_horizon=(now, horizon_end),
                protected_personal_ids=historical,
                published_personal_ids=published_ids,
                moved_lab_origins=moved_lab_origins,
                loaded_state=snapshot,
                identity_namespace=namespace)
        except ProtectedHistoryConflict as error:
            raise PlanConflict(str(error)) from error
        return result, historical, verified_moves, started_moves, published_ids, published_source_ids, prior_personal_ids

    def _reconcile_plan_inputs(self, settings, zone, now, allow_source_review, allow_replacement_review,
                               tpu_prefetch=None):
        state = self.source.state_store.load(self.account.id)
        source = state.sources[state.active_source_id]
        prefetched_read = tpu_prefetch[1] if tpu_prefetch is not None and tpu_prefetch[0] == source else None
        prefs_path = self.directory / 'attendance_preferences.json'
        candidate = None
        if source.kind == 'tpu_group_page' and prefetched_read is not None and prefetched_read.is_pending():
            try:
                with preview_stage('speculative_snapshot'):
                    # The foreground handler holds the user's mutation lock.
                    # A revision change still forces the ordinary post-fetch reads.
                    paths = (self.snapshot.path, prefs_path, self.operations.path)
                    revisions = _file_revisions(paths)
                    namespace = tpu_group_identity_namespace(source.location)
                    snapshot = self.snapshot._load(capture_payload=True) if revisions is not None else None
                    if (snapshot and snapshot['source_events'] and snapshot['identity_namespace'] == namespace
                            and prefetched_read.is_pending()):
                        previous = _planning_source_rows(snapshot['source_events'], zone)
                        aliases = snapshot['identity_aliases'].get(namespace, {})
                        incoming_uids = {record['legacy_uid']: uid for uid, record in aliases.items()}
                        for event in previous:
                            event.uid = incoming_uids.get(event.uid, event.uid)
                        expected = [self.snapshot._source_to_dict(event) for event in previous]
                        prefs = AttendancePreferenceStore.load(prefs_path)
                        operations = list(self.operations.load_all().values()) if self.updates else []
                        projection = self._reconcile_source_snapshot(previous, snapshot, prefs, operations, now,
                            settings.profile.planning_horizon_end(now), namespace, prepare=True)
                        projected = projection[0].result
                        # The authoritative observation timestamps history
                        # records after the fresh export is available.
                        if not (projected.changed or projected.affected_count or projected.created_count):
                            candidate = expected, previous, prefs, operations, projection
            except Exception as error:
                _logger.debug('Tentative snapshot reconciliation skipped (%s).',
                              _safe_diagnostic_exception_class(error))
        with preview_stage('source_fetch'), use_prefetched_tpu_read(prefetched_read):
            raw = self._source_events(source)
        raw = _planning_source_rows(raw, zone)
        result = None
        if (candidate is not None and candidate[0] == [self.snapshot._source_to_dict(event) for event in raw]
                and revisions == _file_revisions(paths)):
            _, projected_raw, prefs, operations, projection = candidate
            prepared, *context = projection
            with preview_stage('snapshot_reconcile'):
                result = self.snapshot.save_reconciliation(prepared)
            if result is not None:
                raw = projected_raw
                record_stage('speculative_snapshot_hit', 0)
        if result is None:
            snapshot = self.snapshot._load(capture_payload=True)
            if not snapshot['source_events']:
                self.handler.initialize_attendance_defaults(raw)
            prefs = AttendancePreferenceStore.load(prefs_path)
            operations = list(self.operations.load_all().values()) if self.updates else []
            namespace = tpu_group_identity_namespace(source.location) if source.kind == 'tpu_group_page' else None
            result, *context = self._reconcile_source_snapshot(raw, snapshot, prefs, operations, now,
                settings.profile.planning_horizon_end(now), namespace)
        historical, verified_moves, started_moves, published_ids, published_source_ids, prior_personal_ids = context
        self.started_tpu_moves = started_moves
        # Extend onboarding defaults only after source reconciliation has
        # separated ordinary additions from ambiguous replacement candidates.
        safe_new_uids = {event.university_event_uid for event in result.personal_events
                         if event.id not in prior_personal_ids and event.state == PersonalEventState.EXPECTED
                         and not event.metadata.get('replacement_candidates')
                         and event.metadata.get('change_reason') != 'ambiguous_replacement_requires_confirmation'}
        defaults_changed = False
        for source_event in raw:
            if source_event.uid not in safe_new_uids or not source_event.is_group_event:
                continue
            subject = course_name(source_event)
            preference = prefs.subjects.get(subject)
            if preference and preference.excluded:
                continue
            preference = prefs.subjects.setdefault(subject, SubjectAttendancePreference())
            field, uid_field = {EventType.LECTURE: ('lectures', 'defaulted_lecture_uids'),
                                EventType.PRACTICAL: ('practicals', 'defaulted_practical_uids'),
                                EventType.LAB: ('labs_enabled', 'defaulted_lab_uids')}.get(source_event.event_type, (None, None))
            if not field:
                continue
            if source_event.event_type == EventType.LAB:
                slots = {lab_slot_key(event) for event in raw
                         if course_name(event) == subject and event.event_type == EventType.LAB}
                if len(slots) != 1:
                    continue
            provenance = getattr(preference, uid_field)
            value = getattr(preference, field)
            if value is None or value is True and provenance:
                setattr(preference, field, True)
                provenance.add(source_event.uid)
                if source_event.event_type == EventType.LAB:
                    preference.lab_slots.add(lab_slot_key(source_event))
                defaults_changed = True
        if defaults_changed:
            prefs.save()
            refreshed = self.snapshot.refresh_attendance_choices(AttendanceRuleService(PersonalAttendanceRule(
                id='pilot-attendance', description='Pilot attendance',
                metadata={'attendance_preferences': prefs.as_rule_metadata()})), historical)
            result = replace(result, personal_events=refreshed)
        historical.difference_update(verified_moves)
        current_source_uids = {event.uid for event in raw}
        excluded_unpublished = {event.id for event in result.personal_events
                                if (event.metadata.get('source_duplicate_of') is not None
                                    or prefs.subject_is_excluded(event.title)
                                    or event.metadata.get('replacement_rejected_by_user') is True
                                    and event.university_event_uid not in current_source_uids)
                                and event.id not in published_ids}

        raw_by_uid = {}
        for source_event in raw:
            raw_by_uid.setdefault(source_event.uid, []).append(source_event)

        ended_unpublished_reviews = {
            event.id for event in result.personal_events
            if event.id not in excluded_unpublished
            and event.state in {
                PersonalEventState.NEEDS_REVIEW,
                PersonalEventState.POSSIBLY_CANCELLED,
                PersonalEventState.CANCELLED,
            }
            and _ended_unpublished_review_is_safe(
                event, now, published_ids, published_source_ids, raw_by_uid,
            )
        }
        unresolved = [event for event in result.personal_events if event.state in {
            PersonalEventState.NEEDS_REVIEW, PersonalEventState.POSSIBLY_CANCELLED, PersonalEventState.CANCELLED,
        } and event.id not in excluded_unpublished and event.id not in ended_unpublished_reviews]
        if self.updates:
            resolved = (set(operations[0].published_plan.get('source_resolutions', []))
                        - set(operations[0].published_plan.get('rows', {}))) if len(operations) == 1 else set()
            if len(operations) == 1:
                resolved.update(uid for uid, decision in operations[0].published_plan.get('manual_resolutions', {}).items()
                                if decision['kind'] == 'deleted'
                                and operations[0].published_plan['rows'].get(uid, {}).get('kind') == 'class')
            unresolved = [event for event in unresolved if event.id not in historical
                          and (event.id not in resolved or not self.updates.reviewable(event))]
            if unresolved and not allow_source_review and len(operations) == 1 and operations[0].projection_pending:
                raise PlanConflict('Источник изменился при незавершённой записи. Журнал сохранён; нужен оператор.')
            blocked = [event for event in unresolved if not self.updates.reviewable(event)]
            if blocked and not allow_replacement_review:
                lines = ['Неоднозначная замена занятия. Запись остановлена; нужен разбор оператором.',
                         f'Требуют проверки: {len(blocked)}. Первые занятия:']
                for event in blocked[:3]:
                    title = ' '.join(event.title.split())[:100]
                    candidates = event.metadata.get('replacement_candidates', [])
                    count = len(candidates) if isinstance(candidates, list) else 0
                    lines.append(f'• {event.start_time:%d.%m.%Y %H:%M} — {title} '
                                 f'(состояние: {event.state.value}, вариантов замены: {count})')
                lines.append('Выбери замены по одному: /review_replacements. Google Calendar не изменён.')
                raise PlanConflict('\n'.join(lines))
            if unresolved and not allow_source_review:
                local_missing = [event for event in unresolved
                                 if event.state in {PersonalEventState.POSSIBLY_CANCELLED,
                                                    PersonalEventState.CANCELLED}
                                 and event.metadata.get('change_reason') == 'missing_from_university_schedule'
                                 and event.university_event_uid not in current_source_uids
                                 and event.id not in published_ids]
                if local_missing and len(local_missing) == len(unresolved):
                    raise PlanConflict('Неопубликованные занятия отсутствуют в подтверждённом расписании. '
                                       'Разбери их через /review_replacements; Calendar не изменён.')
                raise PlanConflict('Есть исчезнувшие или отменённые занятия. Эта команда не выполняла запись. Открой /review_missing.')
        elif unresolved:
            raise ValueError('Source change needs operator review')
        preferred = self.snapshot.personal_events_with_preferences(prefs, result.personal_events, source_events=result.source_events)
        with preview_stage('lesson_reconcile'):
            self.learning.store.reconcile_lessons(preferred)
        signature_candidates = self.learning.enrich_events([
            event for event in preferred if event.id not in excluded_unpublished
            and (not self.updates or event.id not in historical)])
        events = [event for event in signature_candidates
                  if event.id not in ended_unpublished_reviews and event.end_time > now]
        horizon_end = settings.profile.planning_horizon_end(now)
        reconciled_source = result.source_events if self.updates else []

        def input_signature(eligible):
            # Keep the existing two hash schemas byte-for-byte compatible.
            value = sha256(json.dumps({
                'source': source.location, 'profile': asdict(settings),
                'events': [(e.id, e.title, e.start_time.isoformat(), e.end_time.isoformat(),
                            ('missing' if self.updates and e.metadata.get('change_reason') == 'missing_from_university_schedule'
                             else e.state.value), e.description, e.location) for e in sorted(eligible, key=lambda e: e.id)],
            }, sort_keys=True, default=str).encode()).hexdigest()
            if self.updates:
                value = sha256(json.dumps({
                    'signature': value, 'attendance': prefs.as_rule_metadata(),
                    'horizon_end': horizon_end.isoformat(),
                    # Use verified reconciled identities for exact TPU aliases.
                    'raw': sorted([self.snapshot._source_to_dict(event) for event in reconciled_source],
                                  key=lambda row: row['uid']),
                }, sort_keys=True, default=str).encode()).hexdigest()
            return value

        signature = input_signature(events)
        alternatives = set()
        if self.updates:
            cutoffs = {event.end_time - timedelta(microseconds=1) for event in signature_candidates
                       if event.id not in published_ids
                       and event.university_event_uid not in published_source_ids
                       and event.state not in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
                       and event.end_time <= now}
            for cutoff in cutoffs:
                if (cutoff.astimezone(zone).date() != now.date()
                        or settings.profile.planning_horizon_end(cutoff) != horizon_end):
                    continue
                eligible = [event for event in signature_candidates if event.end_time > cutoff]
                # Never restore expired published/selected events through a
                # compatibility hash; only unselected unpublished expirations.
                restored = [event for event in eligible if event.end_time <= now]
                if any(event.id in published_ids or event.university_event_uid in published_source_ids
                       or event.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
                       for event in restored):
                    continue
                alternatives.add(input_signature(eligible))
        return events, signature, alternatives, verified_moves

    def signature_matches(self, expected, actual):
        """Recognize only hashes proven by the latest successful fresh inputs."""
        context = getattr(self, '_input_signature_context', None)
        return bool(context and actual == context[0]
                    and (expected == actual or expected in context[1]))

    def _source_only_inputs(self, *, allow_source_review=False, allow_replacement_review=False,
                            tpu_prefetch=None, planning_window=None):
        """Revalidate source decisions without an unrelated Calendar availability read."""
        return self._inputs(allow_source_review=allow_source_review,
                            allow_replacement_review=allow_replacement_review,
                            check_calendar=False, tpu_prefetch=tpu_prefetch, planning_window=planning_window)

    def _prefetch_active_tpu_export(self):
        if not is_tpu_display_observation() or not isinstance(self.source, PilotSource):
            return None
        try:
            state = self.source.state_store.load(self.account.id)
            source = state.sources[state.active_source_id]
            prefetched_read = self.source.prefetch_export(source)
        except (KeyError, OSError, TypeError, ValueError, UniversityScheduleFetchError):
            # Source errors belong to the authoritative read after binding is checked.
            return None
        return (source, prefetched_read) if prefetched_read is not None else None

    @preview_stage('preview_total')
    def preview(self, *, background=False, compact_tpu_failure=False):
        denied = self.access.guard()
        if denied:
            return denied
        try:
            with shared_tpu_observation(background=background):
                response = self._preview_permitted(background=True) if background else self._preview_permitted()
        except UniversityScheduleFetchError:
            if background:
                raise
            self.pending = None
            if compact_tpu_failure:
                _logger.warning('TPU preview unavailable; plan not built')
                return self.reply('Не удалось загрузить расписание ТПУ. Новый план не готов. '
                                  'Google Calendar не изменён.\n\n'
                                  f'Повтори /update_schedule через {tpu_preview_cache.FAILURE_COOLDOWN} секунд '
                                  'или открой сохранённое расписание — /saved_schedule.')
            _logger.warning('TPU preview unavailable; showing saved schedule')
            return self.reply('Не удалось загрузить расписание ТПУ. Сохранённые данные могут быть устаревшими. '
                              'Для обновления повтори запрос позже.\n\n' + self.access.saved_schedule_text())
        if (self.access._state().get('resume_required') and not self.pending
                and 'Этот план уже опубликован' in response.get('text', '')):
            token = uuid4().hex
            self.pending = (token, self.now() + timedelta(minutes=10), 'access-resume')
            response = self.reply(response['text'] + '\nВозобновить обновления и напоминания по проверенному плану?', [[
                {'text': 'Возобновить', 'callback_data': 'pilot:apply:' + token}]])
        self.access.previewed()
        return response

    def _preview_permitted(self, *, background=False):
        if self.onboarding.store.load().step != OnboardingStep.COMPLETE:
            return self.reply('Сначала заверши /start: Google Calendar, стиль общения, сон и дорогу.')
        operations = list(self.operations.load_all().values())
        operation = operations[0] if self.updates and len(operations) == 1 else None
        bound_id = operation.published_plan.get('calendar_id') if operation else None
        preview_calendars = []
        read_calendars = None
        planning_window = None
        first_availability_pages = None
        tpu_prefetch = None
        candidate_placement = None
        hint_scope = None
        relaxed = bool(operation and operation.published_plan.get('replacement_needs_publication'))
        try:
            if bound_id:
                journal = operation.pending_plan_update
                with preview_stage('calendar_availability'), preview_stage('bound_lookup'):
                    with preview_stage('calendar_initialize'):
                        if not self._initialize_calendar():
                            raise CalendarNotConnected()
                    prefetch = getattr(type(self.adapter), 'prefetch_preview_availability', None)
                    batch_availability = not journal and callable(prefetch)
                    if batch_availability:
                        planning_window = self._planning_window()
                        settings, now = planning_window
                    if (not background and not journal and not operation.projection_pending
                            and not operation.pending_calendar_writes):
                        tpu_prefetch = self._prefetch_active_tpu_export()
                    with (tpu_prefetch[1].during_lookup() if tpu_prefetch is not None else nullcontext()):
                        if batch_availability:
                            if (not background and operation.status == 'confirmed'
                                    and not operation.projection_pending and not operation.pending_calendar_writes
                                    and not class_recovery_path(self).exists()):
                                scope = getattr(type(self.adapter), 'preview_calendar_hint_scope', None)
                                if callable(scope):
                                    hint_scope = scope(self.adapter, self.account.id)
                            hints = [item['id'] for item in self._last_calendar_list or () if item.get('id')]
                            hint_source = 'memory' if hints else 'none'
                            if self._last_calendar_list is None and hint_scope is not None:
                                hints = self._preview_calendar_hints.load(hint_scope, now)
                                if hints:
                                    hint_source = 'saved'
                            record_google_read('discovery', **{f'hints_{hint_source}': 1})
                            options = {}
                            if bound_id in hints:
                                # An unlisted binding still needs its authoritative separate probe.
                                hints = [bound_id, *(identifier for identifier in hints if identifier != bound_id)]
                            if hint_source == 'saved':
                                options['saved_hints'] = True
                            if (relaxed and operation.published_plan.get('rows') == {}
                                    and callable(getattr(type(self.adapter), 'calendar_is_empty_for_preview', None))):
                                options['replacement_id'] = bound_id
                            elif (not background and operation.status == 'confirmed'
                                  and not operation.projection_pending and not operation.pending_calendar_writes
                                  and not relaxed and not class_recovery_path(self).exists()):
                                rows = operation.published_plan.get('rows', {})
                                collection_limit = getattr(type(self.adapter), 'preview_collection_limit', None)
                                limit = self.adapter.preview_collection_limit() if callable(collection_limit) else 0
                                if (0 < len(rows) <= limit and not operation.published_plan.get('manual_resolutions')
                                        and all(row.get('event_id') for row in rows.values())):
                                    options['collection_id'] = bound_id
                            listed, first_availability_pages = self.adapter.prefetch_preview_availability(
                                hints, now, settings.profile.planning_horizon_end(now), **options)
                            self._last_calendar_list = listed
                        else:
                            listed = self._list_visible_calendars()
                        if listed is None:
                            raise CalendarNotConnected()
                        with preview_stage('calendar_bound_probe'):
                            read_calendars, accessible = calendars_with_binding(self.adapter, listed, bound_id)
                can_replace = (callable(getattr(self.adapter, 'create_replacement_calendar', None))
                               and not class_recovery_path(self).exists())
                ordinary_partial = bool(journal and not journal.get('kind') and journal.get('signature'))
                if accessible is False and (can_replace or ordinary_partial):
                    self.pending = None
                    if background:
                        return self.reply('Прежний календарь недоступен. Открой /update_schedule в Telegram.')
                    settings, now, events, signature, _ = self._source_only_inputs(
                        allow_source_review=True, allow_replacement_review=True, tpu_prefetch=tpu_prefetch,
                        planning_window=planning_window)
                    with preview_stage('calendar_availability'):
                        busy = self.planning_busy(now, settings.profile.planning_horizon_end(now),
                                                  calendars=listed, first_pages=first_availability_pages)
                    preview_logger.info('Plan calendar unavailable direct=404 attempted=%d applied=%d',
                                        len(journal.get('attempted', [])), len(journal.get('applied', {})))
                    with preview_stage('build_plan'):
                        if can_replace:
                            return self.updates.preview_unavailable_calendar(
                                operation, settings, now, events, busy, signature=signature)
                        return self.updates.preview_unavailable_calendar(operation, settings, now, events, busy)
                if journal.get('kind') == 'learning':
                    return self.updates.sync_learning(preview_only=True)
                if ordinary_partial:
                    self.pending = None
                    _, now, _, signature, _ = self._source_only_inputs(
                        allow_source_review=True, allow_replacement_review=True)
                    if not self.signature_matches(journal['signature'], signature):
                        if background:
                            return self.reply('Для сверки прерванной записи открой /update_schedule.')
                        return self.updates.preview_partial_checkpoint(operation, signature, now)
            elif not background and not operations:
                config = getattr(self.adapter, 'config', None) or {}
                # The pilot uses read-only, noninteractive initialization. Keep
                # legacy adapters that can create calendars or prompt in order.
                read_only_init = (config.get('initialize_calendar') is False
                                  and config.get('allow_interactive_auth') is False)
                if self.adapter.is_initialized or read_only_init:
                    planning_window = self._planning_window()
                    tpu_prefetch = self._prefetch_active_tpu_export()
            if tpu_prefetch is not None and (not operations or (
                    relaxed and operation.status == 'confirmed' and operation.published_plan.get('rows') == {}
                    and not operation.pending_plan_update and not class_recovery_path(self).exists())):
                last_placement = (self._initial_preparation_placement if operation is None else
                                  getattr(self, '_replacement_preparation_placement', None))
                candidate_placement = PreparationPlacementCache(previous=last_placement)
            settings, now, events, signature, busy = self._inputs(
                preview_calendars=preview_calendars, read_calendars=read_calendars,
                planning_window=planning_window, first_availability_pages=first_availability_pages,
                tpu_prefetch=tpu_prefetch,
                candidate_placement=candidate_placement, candidate_operation=operation,
                allow_source_review=relaxed, allow_replacement_review=relaxed)
        except CalendarNotConnected:
            if background and not self._calendar_disconnected():
                raise
            return self.reply('Сначала подключи Google Calendar: открой /connect_google и подтверди доступ.')
        if hint_scope is not None and self.adapter.preview_calendar_hint_scope(self.account.id) == hint_scope:
            self._preview_calendar_hints.remember(hint_scope, listed, bound_id, now)
        existing = list(self.operations.load_all().values())
        if len(existing) > 1:
            return self.reply('Нужна проверка сохранённых операций оператором. Записи остановлены.')
        operation = existing[0] if existing else None
        if self.updates and operation and (operation.status == 'confirmed' or operation.pending_plan_update):
            if operation.status == 'confirmed' and not operation.pending_plan_update:
                try:
                    with preview_stage('calendar_recovery_check'):
                        recovery = inspect_recovery(self, operation, events, [
                            event.id for event in events if event.state in {
                                PersonalEventState.CONFIRMED, PersonalEventState.MOVED
                            } and now <= event.start_time < settings.profile.planning_horizon_end(now)
                        ], signature, now, read_calendars={item['id'] for item in preview_calendars if item.get('id')})
                except PlanConflict as error:
                    if background and error.__cause__ is not None:
                        # Recovery wraps failure of the read-only calendar probe.
                        raise error.__cause__
                    return self.reply(str(error))
                if recovery is not None:
                    token = uuid4().hex
                    operation_id = operation.id
                    self.pending = (token, now + timedelta(minutes=10), 'class-calendar-recovery',
                                    recovery, operation_id)
                    listed = []
                    for uid in recovery['selected_ids'][:8]:
                        data = decode(saved_row(operation.published_plan, uid)['data'])
                        listed.append(f'• {data.dtstart:%d.%m %H:%M} — {data.summary}')
                    if len(recovery['selected_ids']) > len(listed):
                        listed.append(f'• и ещё {len(recovery["selected_ids"]) - len(listed)} пар')
                    proposal = ('Опубликованный календарь пар удалён. После подтверждения будет создан новый календарь '
                                'и восстановлены эти будущие пары:\n' + '\n'.join(listed) +
                                '\nИстория и ручные решения сохраняются. Calendar пока не изменён.')
                    return self.reply(proposal, [[
                        {'text': 'Восстановить календарь', 'callback_data': f'pilot:apply:{token}'},
                        {'text': 'Отмена', 'callback_data': 'pilot:cancel'},
                    ]])
            response = self.updates.preview(
                operation, settings, now, events, signature, busy, visible_calendars=preview_calendars,
                replacement_empty=getattr(first_availability_pages, 'replacement_empty', None),
                identity_collection=getattr(first_availability_pages, 'identity_collection', None),
                placement_candidate=candidate_placement)
            bound = operation.published_plan.get('calendar_id')
            if (self.pending and self.pending[2] == 'plan-update'
                    and not any(item.get('id') == bound for item in self._last_calendar_list)):
                self.pending = None
                return self.reply(response['text'] + '\nДля публикации верни прежний календарь в список '
                                  'Google Calendar и снова открой /update_schedule.')
            return response
        if operation and operation.content_hash != signature:
            if self.updates and operation.projection_pending:
                return self.reply('Источник, настройки или горизонт изменились при незавершённой публикации. '
                                  'Журнал сохранён; продолжение требует оператора.')
            return self.reply('Расписание или настройки изменились. Опубликованный план сохранён. '
                              'Замену нужно проверить с оператором; автоматическая запись остановлена.')
        if operation is None:
            with preview_stage('build_plan'):
                placement_cache = None if background else self._initial_preparation_placement
                if placement_cache is not None:
                    placement_cache.offer(candidate_placement)
                operation = self._initial_plan_draft(settings, now, events, busy, placement_cache=placement_cache)
            operation.blocks = self.learning.enrich_blocks(operation.blocks)
            operation.content_hash = signature
            # Write confirmed-looking blocks only after explicit approval; no
            # separate remote draft/confirm cycle or automatic replan is exposed.
            operation.blocks = [replace(block, status='confirmed') for block in operation.blocks]
        selected = [e for e in events if e.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
                    and now <= e.start_time < settings.profile.planning_horizon_end(now)]
        if unresolved_preparations(operation, events, settings, now) or any(b.manual_conflict for b in operation.blocks):
            self.pending = None
            return self.plan_ui.render(operation, selected, diagnostic_events=events,
                omission_signature=signature if not existing else None)
        if operation.status == 'confirmed':
            if not self._published_matches(operation, selected):
                return self.reply('Calendar расходится с сохранённым планом. Ручные изменения сохранены; '
                                  'записей не было. Нужна проверка оператором.')
            return self.plan_ui.render(operation, selected, status='Этот план уже опубликован. Повторных записей нет.')
        if not selected and not operation.blocks:
            return self.plan_ui.render(operation, selected, status='Нет выбранных занятий. Проверь посещаемость.')
        token = uuid4().hex
        self.pending = (token, now + timedelta(minutes=10), operation, signature,
                        frozenset(event.id for event in selected))
        return self.plan_ui.render(operation, selected, approval=token)

    def _verified_preparation_ids(self, operation):
        owned = set()
        for block in operation.blocks:
            calendar_id = operation.calendar_ids.get(block.calendar.value)
            if not calendar_id:
                continue
            remote = self.adapter.get_event_by_uid(calendar_id, block.id, strict=True)
            if remote is None:
                if block.id in operation.calendar_event_ids:
                    raise ValueError('Published preparation was removed')
                continue
            if not self.projector._matches_projection(remote, self.projector._event_data(block, operation)):
                raise ValueError('Published preparation was edited')
            owned.add((calendar_id, remote['id']))
        return owned

    def _published_matches(self, operation, selected):
        try:
            if len(self._verified_preparation_ids(operation)) != len(operation.blocks):
                return False
        except ValueError:
            return False
        calendars = [c['id'] for c in self.adapter.list_visible_calendars()
                     if c.get('summary') == 'Personal University Schedule']
        if len(calendars) != 1:
            return False
        for event in selected:
            remote = self.adapter.get_event_by_uid(calendars[0], event.id, strict=True)
            if (not remote or not self.classes._owned(remote, event.id)
                    or not self.classes._same_time(remote, event.start_time, event.end_time)
                    or self.classes._get_hash_and_version_from_description(remote.get('description', ''))
                    != (self.classes._compute_event_hash(event), self.classes.VERSION)):
                return False
        return True

    def _check_write_time(self, starts, profile, horizon):
        if not self.access.allowed():
            raise PlanConflict(TelegramAccessFlow.DENIED)
        current = self.now().astimezone(ZoneInfo(profile.timezone))
        if any(start <= current for start in starts):
            raise PlanConflict('Время изменяемого события уже наступило. Журнал сохранён; нужен оператор.')
        if profile.planning_horizon_end(current) != horizon:
            raise PlanConflict('Горизонт изменился во время записи. Журнал сохранён; нужен новый разбор.')

    def apply(self, token, *, background=False):
        denied = self.access.guard()
        if denied:
            return denied
        if self.access._state().get('resume_required') and token != self.access.fresh_token:
            self.pending = None
            return self.reply('После перерыва нужен новый /weekly_preview и подтверждение.')
        response = self._apply_permitted(token, background=True) if background else self._apply_permitted(token)
        self.access.applied(token, response)
        return response

    def _apply_permitted(self, token, *, background=False):
        pending = self.pending
        self.pending = None  # one attempt; failures require a fresh read/preview
        if not pending or token != pending[0] or self.now() >= pending[1]:
            return self.reply('Подтверждение устарело. Открой /weekly_preview.')
        if pending[2] == 'learning-resume':
            operations = list(self.operations.load_all().values())
            if len(operations) != 1 or digest(operations[0].pending_plan_update) != pending[3]:
                return self.reply('Сохранённый журнал изменился. Нужен новый /weekly_preview.')
            self._access_manual_learning_resume = True
            try:
                message = self.updates.sync_learning()
                current = self.operations.load(operations[0].id)
                if current.pending_plan_update or current.projection_pending:
                    return self.reply('Сохранение материалов не завершено. Журнал сохранён; нужен оператор.')
                return self.reply('Сохранённое обновление материалов проверено. Обновления и напоминания возобновлены.'
                                  + ('\n' + message if message else ''))
            except Exception as error:
                return self.reply((str(error) if isinstance(error, PlanConflict) else 'Проверка обновления не завершена.')
                                  + ' Журнал сохранён. Открой /weekly_preview или обратись к оператору.')
            finally:
                self._access_manual_learning_resume = False
        if pending[2] == 'access-resume':
            response = self._preview_permitted()
            if not self.pending and 'Этот план уже опубликован' in response.get('text', ''):
                return self.reply(response['text'] + '\nОбновления и напоминания возобновлены.')
            return response
        if pending[2] == 'replacement-review':
            return self.reply('Используй кнопку выбора замены. Google Calendar не изменён.')
        if pending[2] == 'plan-delete':
            return self.updates.apply_deletion(pending)
        if pending[2] == 'calendar-resolution':
            return self.updates.accept_calendar(pending)
        if pending[2] == 'replace-missing-calendar':
            if background:
                return self.reply('Создание нового календаря нужно подтвердить в Telegram.')
            return self.updates.confirm_calendar_replacement(pending)
        if pending[2] == 'partial-checkpoint':
            if background:
                return self.reply('Сверку прерванной записи нужно подтвердить в Telegram.')
            return self.updates.confirm_partial_checkpoint(pending)
        if pending[2] == 'plan-update':
            return self.updates.apply(pending, raise_on_error=True) if background else self.updates.apply(pending)
        if pending[2] == 'class-calendar-recovery':
            try:
                payload = pending[3]
                plan = payload['operation_snapshot']['published_plan']
                approved_classes = [decode(saved_row(plan, uid)['data']) for uid in payload['selected_ids']]
                if self._classes_overlap_tutoring([(row.dtstart, row.dtend) for row in approved_classes],
                                                  self.projects.tutoring.fixed_commitments()):
                    return self.reply('Пары пересекаются с репетиторством. Calendar не изменён. '
                                      'После устранения пересечения открой /weekly_preview.')
                return apply_recovery(self, pending)
            except Exception as error:
                if isinstance(error, PlanConflict):
                    return self.reply(str(error))
                return self.reply('Восстановление календаря не завершено; журнал сохранён. Открой /weekly_preview '
                                  'для безопасной сверки или обратись к оператору.')
        _, _, operation, signature, selected_ids = pending
        writing = False
        try:
            settings, now, events, current_signature, busy = self._inputs()
            if signature != current_signature:
                return self.reply('Данные изменились после preview. Открой /weekly_preview; записи не было.')
            if (any(block.start <= now for block in operation.blocks)
                    or any(event.id in selected_ids and event.start_time <= now for event in events)):
                return self.reply('Время плана устарело. Нужен новый preview или проверка оператором.')
            if unresolved_preparations(operation, events, settings, now) or any(block.manual_conflict for block in operation.blocks):
                return self.reply('Не все подготовки согласованы. Нужен новый предпросмотр; записи не было.')
            class_intervals = [(event.start_time, event.end_time) for event in events if event.id in selected_ids]
            if self._classes_overlap_tutoring(class_intervals, (event for event in busy if event.calendar_id is None)):
                return self.reply('Пары пересекаются с репетиторством. Calendar не изменён. '
                                  'После устранения пересечения открой /weekly_preview.')
            owned_ids = self._verified_preparation_ids(operation)
            for block in operation.blocks:
                conflict = next((event for event in busy
                                 if (event.calendar_id, event.event_id) not in owned_ids
                                 and event.start < block.end and event.end > block.start), None)
                if conflict is not None:
                    reason = ('В Calendar появился конфликт.' if conflict.calendar_id is not None
                              else 'Появилось пересечение с занятием по репетиторству.')
                    return self.reply(f'{reason} Запись остановлена; открой /weekly_preview.')
            # Journal precedes ALL writes, including classes, for restart safety.
            operation.projection_pending = True
            self.operations.save(operation)
            if not self.access.allowed():
                raise PlanConflict(TelegramAccessFlow.DENIED)
            writing = True
            calendar_id = self.adapter._get_or_create_calendar('Personal University Schedule')
            horizon = settings.profile.planning_horizon_end(now)
            for event in events:
                if event.id in selected_ids:
                    before_write = (lambda: self._check_write_time([event.start_time], settings.profile, horizon)) if self.updates else None
                    if not self.classes.sync_personal_event_to_calendar(event, calendar_id, before_write=before_write):
                        raise RuntimeError('Class projection not verified')
            self.projector.stage(operation, checkpoint=self.operations.save,
                                 before_write=(lambda block: self._check_write_time(
                                     [block.start], settings.profile, horizon)) if self.updates else None)
            if operation.manually_deleted_block_ids or operation.manual_calendar_overrides:
                raise RuntimeError('Manual override needs operator review')
            if self.updates:
                self.updates.capture(operation, [event for event in events if event.id in selected_ids], calendar_id)
            operation.status = 'confirmed'
            operation.projection_pending = False
            self.operations.save(operation)
            return self.reply(
                'План опубликован. Выбери «Проверить план», чтобы сверить источник и открыть предпросмотр без новых записей.',
                [[{'text': 'Проверить план', 'callback_data': 'main:plan'}],
                 [{'text': 'Добавить ДЗ или материалы', 'callback_data': 'main:materials'}],
                 [{'text': 'Главное меню', 'callback_data': 'main:open'}]],
            )
        except Exception as error:
            return self.reply(('Запись не завершена; часть событий могла сохраниться. ' if writing else
                               'Проверка не завершена; запись не начиналась. ') +
                              'Повтори /weekly_preview для сверки и нового подтверждения. '
                              'Не очищай состояние; при повторной ошибке обратись к оператору.'
                              + ('\n' + provider_hint(error) if provider_hint(error) else ''))


class PilotBot(TelegramScheduleBot):
    """Reuse polling/locking, while keeping every legacy command unreachable."""
    def __init__(self, token, chat_id, application):
        super().__init__(token, chat_id, '', application.directory / 'unused')
        self.application = application
        self.private_owner_only = True
        if application.updates:
            self.scheduled_tick = lambda: application.background_tick(self.send_message, self.send_photo, self.send_document)

    def handle_text(self, chat_id, text):
        if str(chat_id) != str(self.allowed_chat_id):
            return None
        if not self.operation_lock.acquire(blocking=False):
            return self.application.reply('Проверка уже выполняется. Дождись результата.')
        try:
            return self._handle_text(chat_id, text)
        finally:
            self.operation_lock.release()

    def _handle_text(self, chat_id, text):
        return self.application.handle_text(chat_id, text)

    def handle_message(self, chat_id, message):
        if str(chat_id) != str(self.allowed_chat_id):
            return None
        if not self.operation_lock.acquire(blocking=False):
            return self.application.reply('Проверка уже выполняется. Дождись результата.')
        try:
            if message.get('reply_to_message') or message.get('message_id'):
                return self.application.handle_text(chat_id, message.get('text'), message=message)
            return self._handle_text(chat_id, message.get('text'))
        finally:
            self.operation_lock.release()

    def handle_image(self, chat_id, message):
        if str(chat_id) != str(self.allowed_chat_id):
            return None
        if not self.operation_lock.acquire(blocking=False):
            return self.application.reply('Проверка уже выполняется. Дождись результата.')
        try:
            denied = self.application.access.guard()
            if denied:
                return denied
            if not self.application.learning.wants_schedule_image(message.get('caption', '')):
                return self.application.handle_attachment(chat_id, message)
            if not self.application.enable_schedule_ocr:
                return self.application.schedule_ocr_deferred()
            self.application.pending = self.application.image_pending = None
            try:
                self.send_message(chat_id, 'Распознаю расписание… Проверю все занятия перед добавлением.')
            except requests.RequestException:
                pass
            content = download_telegram_image(self.base_url, message)
            return self.application.handle_image(chat_id, content, message.get('caption', ''))
        except ImageScheduleError as error:
            return self.application.reply(str(error))
        except Exception:
            return self.application.reply('Не удалось загрузить изображение. Отправь его ещё раз.')
        finally:
            self.operation_lock.release()

    def _handle_callback(self, chat_id, data):
        return self.application.handle_callback(chat_id, data)
