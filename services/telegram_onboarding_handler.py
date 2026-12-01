"""Per-user Telegram onboarding application handler.

The handler deliberately coordinates existing domain services only.  It never
calls a Calendar provider, mutates a university source, or accepts a user ID
from a Telegram command.  The surrounding router binds it to the authenticated
chat before any request reaches this class.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import time
import logging
from pathlib import Path
import secrets
from typing import Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from models import EventType, UniversityEvent
from services.attendance_preferences import (
    AttendancePreferenceStore, SubjectAttendancePreference, course_name, lab_slot_key,
)
from services.onboarding_service import OnboardingStep, TelegramOnboardingService
from services.product_analytics import ProductAnalyticsStore
from services.product_state import ScheduleSource, UserProductStateStore
from services.schedule_source_service import ScheduleSourceService
from services.telegram_attendance_onboarding import TelegramAttendanceOnboarding
from services.telegram_attendance_editor import TelegramAttendanceEditor
from services.telegram_task_planning import TelegramTaskPlanningFlow
from services.tpu_preview_cache import shared_tpu_observation
from services.university_schedule_source import UniversityScheduleFetchError
from services.user_planning_profile_store import (
    COMMUNICATION_STYLES, UserPlanningProfileStore, normalize_communication_style,
)
from services.user_registry import UserAccount


CalendarConnectionStatus = Callable[[], bool]
WeeklyPreview = Callable[[], str]
SourceEvents = Callable[[ScheduleSource], Iterable[UniversityEvent]]


class TelegramOnboardingHandler:
    """A resumable, ownership-checked onboarding flow for one B2C user."""

    def __init__(
        self,
        account: UserAccount,
        state_directory: Path,
        onboarding: TelegramOnboardingService,
        source_service: ScheduleSourceService,
        events_for_source: SourceEvents,
        profile_store: UserPlanningProfileStore,
        calendar_connected: CalendarConnectionStatus,
        weekly_preview: WeeklyPreview,
        analytics: ProductAnalyticsStore | None = None,
        natural_text_proposals=None,
        task_planning: TelegramTaskPlanningFlow | None = None,
        calendar_list: Callable[[], Iterable[dict]] | None = None,
        attendance_events_for_source: SourceEvents | None = None,
    ) -> None:
        self.account = account
        self.state_directory = state_directory
        self.onboarding = onboarding
        self.source_service = source_service
        self.events_for_source = events_for_source
        self.attendance_events_for_source = attendance_events_for_source or events_for_source
        self.profile_store = profile_store
        self.calendar_connected = calendar_connected
        self.calendar_list = calendar_list
        self.weekly_preview = weekly_preview
        self.analytics = analytics
        self._attendance_session = None
        self._attendance_session_source = None
        self._attendance_session_timezone = None
        self._attendance_session_fingerprint = None
        self._attendance_editor = None
        self._attendance_editor_source = None
        self._attendance_editor_timezone = None
        self.natural_text_proposals = natural_text_proposals
        self.task_planning = task_planning if task_planning is not None else TelegramTaskPlanningFlow(
            account.telegram_chat_id, state_directory,
        )

    def handle_text(self, chat_id: str, text: str) -> Optional[dict]:
        if not self._owns(chat_id):
            return None
        pending = self._profile_draft()
        if pending and not text.strip().startswith('/'):
            return self._profile_custom_text(text.strip())
        command, _, value = text.strip().partition(' ')
        command = command.split('@', 1)[0]
        if command == '/start':
            return self.onboarding.start()
        if command == '/style':
            return self._set_style(value.strip())
        if not text.strip().startswith('/') and self._looks_like_tpu_link(text.strip()):
            return self._connect_tpu(text.strip())
        if not text.strip().startswith('/') and self._style_from_message(text) is not None:
            return self._set_style(self._style_from_message(text))
        if command == '/connect_tpu':
            return self._connect_tpu(value.strip())
        if command == '/attendance':
            return self._attendance_start()
        if command == '/sleep':
            return self.profile_preferences_start('sleep') if not value.strip() else self._set_sleep(value)
        if command == '/travel':
            return self.profile_preferences_start('travel') if not value.strip() else self._set_travel(value)
        if command == '/calendar_status':
            return self._calendar_status()
        if command == '/weekly_preview':
            return self._weekly_preview()
        if command in {'/tasks', '/task_estimate', '/planned_tasks'}:
            return self.task_planning.handle_text(chat_id, text)
        if not text.strip().startswith('/') and self.natural_text_proposals is not None:
            return self.natural_text_proposals.propose(chat_id, text)
        return {
            'text': 'Продолжи onboarding через /start.',
            'buttons': [],
        }

    def try_handle_preferences(self, text: str) -> Optional[dict]:
        """Handle a schedule link or explicit style change before other intents."""
        if self._looks_like_tpu_link(text.strip()):
            return self._connect_tpu(text.strip())
        style = self._style_from_message(text)
        return self._set_style(style) if style is not None else None

    def try_handle_profile_preferences(self, text: str) -> Optional[dict]:
        """Consume ordinary text only while a button-first profile draft is active."""
        if self._profile_draft() is None:
            return None
        if text.strip() == '/cancel':
            draft = self._profile_draft()
            self.cancel_profile_preferences()
            return self._profile_recovery('Отменено. Сохранённые настройки не изменены.', draft=None)
        if text.strip().startswith('/'):
            return None
        return self._profile_custom_text(text.strip())

    def cancel_profile_preferences(self) -> None:
        self._clear_profile_draft()

    def initialize_attendance_defaults(self, events: Iterable[UniversityEvent]) -> None:
        """Persist safe defaults for unanswered sessions without changing user choices.

        Lectures and practicals default to attended. A lab defaults to attended
        only when the source offers one unambiguous weekly slot; multiple lab
        choices remain unanswered for the existing /attendance flow.
        """
        store = AttendancePreferenceStore.load(self.state_directory / 'attendance_preferences.json')
        zone = ZoneInfo(self.profile_store.load().profile.timezone)
        grouped: dict[str, list[UniversityEvent]] = {}
        for event in events:
            event = replace(event, dtstart=(event.dtstart.astimezone(zone)
                            if event.dtstart.tzinfo else event.dtstart.replace(tzinfo=zone)))
            if event.is_group_event:
                grouped.setdefault(course_name(event), []).append(event)
        changed = False
        for subject, subject_events in grouped.items():
            preference = store.subjects.get(subject)
            if preference is not None and preference.excluded:
                continue
            if preference is None:
                preference = SubjectAttendancePreference()
                store.subjects[subject] = preference
                changed = True
            lectures = [event for event in subject_events if event.event_type == EventType.LECTURE]
            if preference.lectures is None and lectures:
                preference.lectures = True
                preference.defaulted_lecture_uids.update(event.uid for event in lectures if event.uid)
                changed = True
            practicals = [event for event in subject_events if event.event_type == EventType.PRACTICAL]
            if preference.practicals is None and practicals:
                preference.practicals = True
                preference.defaulted_practical_uids.update(event.uid for event in practicals if event.uid)
                changed = True
            labs = [event for event in subject_events if event.event_type == EventType.LAB]
            lab_slots = {lab_slot_key(event) for event in labs}
            if preference.labs_enabled is None and len(lab_slots) == 1:
                preference.labs_enabled = True
                preference.lab_slots.update(lab_slots)
                preference.defaulted_lab_uids.update(event.uid for event in labs if event.uid)
                changed = True
        if changed:
            store.save()

    def handle_callback(self, chat_id: str, data: str) -> Optional[dict]:
        if not self._owns(chat_id):
            return None
        if data.startswith('ob:timezone:'):
            if self.onboarding.store.load().step not in {OnboardingStep.TIMEZONE, OnboardingStep.SOURCE}:
                return {'text': 'Эта кнопка больше не актуальна. Открой /start.', 'buttons': []}
            return self._set_timezone(data.removeprefix('ob:timezone:'))
        if data.startswith('pref:'):
            return self._profile_callback(data)
        if data.startswith('ob:style:'):
            if self.onboarding.store.load().step != OnboardingStep.STYLE:
                return {'text': 'Эта кнопка больше не актуальна. Открой /start.', 'buttons': []}
            return self._set_style(data.removeprefix('ob:style:'), onboarding_choice=True)
        if data == 'ob:calendar:check':
            return self._calendar_status()
        if data.startswith('att:'):
            return self._attendance_callback(data)
        if data.startswith('nl:') and self.natural_text_proposals is not None:
            return self.natural_text_proposals.handle_callback(chat_id, data)
        if data.startswith('tp:'):
            return self.task_planning.handle_callback(chat_id, data)
        return {'text': 'Эта кнопка больше не актуальна. Открой /start.', 'buttons': []}

    def _set_timezone(self, timezone_name: str) -> dict:
        # Persist profile and source timezone before advancing onboarding so
        # failed writes leave a retryable step.
        ZoneInfo(timezone_name)
        settings = self.profile_store.load()
        settings.profile = replace(settings.profile, timezone=timezone_name)
        state = self.source_service.state_store.load(self.account.id)
        state.timezone = timezone_name
        try:
            self.profile_store.save(settings)
            self.source_service.state_store.save(state)
        except (OSError, ValueError):
            return {'text': 'Не удалось сохранить часовой пояс. Попробуй ещё раз.',
                    'step': self.onboarding.store.load().step.value,
                    'buttons': [[{'text': timezone_name,'callback_data':f'ob:timezone:{timezone_name}'}]]}
        return self.onboarding.set_timezone(timezone_name)

    def _set_style(self, value: str, onboarding_choice: bool = False) -> dict:
        try:
            style = normalize_communication_style(value)
        except ValueError:
            if value.strip():
                return {'text': 'Выбери стиль: «По делу», «Дружелюбно» или «Неформально».', 'buttons': []}
            return {'text': 'Формат: /style По делу', 'buttons': []}
        settings = self.profile_store.load()
        settings.communication_style = style
        self.profile_store.save(settings)
        if self.onboarding.store.load().step == OnboardingStep.STYLE:
            return self.onboarding.style_completed()
        return {'text': f'Стиль общения изменён: {COMMUNICATION_STYLES[style]}.', 'buttons': []}

    @staticmethod
    def _style_from_message(text: str) -> str | None:
        normalized = ' '.join(text.casefold().replace('ё', 'е').split())
        if any(phrase in normalized for phrase in ('по делу', 'короче и по делу', 'стиль по делу')):
            return 'direct'
        if any(phrase in normalized for phrase in ('дружелюбно', 'дружелюбный стиль')):
            return 'friendly'
        if any(phrase in normalized for phrase in ('неформально', 'неформальный стиль')):
            return 'casual'
        return None

    @staticmethod
    def _looks_like_tpu_link(value: str) -> bool:
        return 'ro-rasp.tpu.ru/gruppa_' in value and value.startswith(('https://', 'http://'))

    @shared_tpu_observation()
    def _connect_tpu(self, url: str) -> dict:
        if not url:
            return {
                'text': 'Формат: /connect_tpu https://ro-rasp.tpu.ru/gruppa_.../2026/1/view.html',
                'buttons': [],
            }
        if self.onboarding.store.load().step not in {OnboardingStep.SOURCE, OnboardingStep.TIMEZONE,
                                                      OnboardingStep.ATTENDANCE}:
            return {'text': 'Открой /start и продолжи настройку.', 'buttons': []}
        try:
            source = ScheduleSource(
                id='tpu-primary', kind='tpu_group_page', location=url,
                display_name='TPU',
            )
            preview = self.source_service.connect_and_preview(self.account.id, source)
            # A preview must be meaningful before we activate it.  The source
            # service already verifies ICS structure and intervals.
            if preview.event_count <= 0:
                raise ValueError('Источник не содержит событий')
            self.source_service.activate(self.account.id, source.id)
            response = self.onboarding.source_connected(source.id)
            self.initialize_attendance_defaults(self._active_source_events())
        except (OSError, ValueError, KeyError, UniversityScheduleFetchError):
            # Provider details may include URLs/tokens; keep the user-facing
            # reply useful without exposing either.
            return {
                'text': 'Не удалось проверить TPU-расписание. Проверь публичную ссылку группы и повтори попытку.',
                'buttons': [],
            }
        self._record_milestone('source_connected')
        samples = ', '.join(preview.sample_titles[:3]) or 'без названий'
        return {
            **response,
            'text': (
                f'Расписание TPU проверено: {preview.event_count} занятий. '
                f'Примеры: {samples}.\n\n{response["text"]}'
            ),
        }

    @shared_tpu_observation()
    def _attendance_start(self) -> dict:
        self._attendance_editor = None
        try:
            self._attendance_session = self._attendance_flow()
            events = self._active_source_events()
            response = self._attendance_session.start(events)
            self._attendance_session_source = self._attendance_source_identity()
            self._attendance_session_timezone = self.profile_store.load().profile.timezone
            self._attendance_session_fingerprint = self._attendance_event_fingerprint(
                self._attendance_session, events,
            )
            if response.get('attendance_complete'):
                self._record_milestone('attendance_completed')
            return response
        except (KeyError, ValueError, UniversityScheduleFetchError):
            self._attendance_session = None
            return {
                'text': 'Источник расписания недоступен для настройки посещаемости. Повтори /connect_tpu.',
                'buttons': [],
            }

    def _attendance_callback(self, data: str) -> dict:
        try:
            flow = self._attendance_session
            if flow is None:
                return self._attendance_reopen('Эти кнопки устарели. Открой /attendance заново.')
            if (self._attendance_session_source != self._attendance_source_identity()
                    or self._attendance_session_timezone != self.profile_store.load().profile.timezone):
                self._attendance_session = None
                return self._attendance_reopen('Источник или часовой пояс изменился. Открой /attendance заново.')
            if self._attendance_persists_choice(data):
                try:
                    fresh_events = self._active_source_events()
                except Exception:
                    self._attendance_session = None
                    return self._attendance_reopen(
                        'Не удалось проверить расписание. Ответ не сохранён; попробуй открыть /attendance ещё раз.'
                    )
                fresh = self._attendance_event_fingerprint(flow, fresh_events)
                if fresh != self._attendance_session_fingerprint:
                    self._attendance_session = None
                    self._attendance_session_fingerprint = None
                    return self._attendance_reopen(
                        'Расписание изменилось. Ответ не сохранён; открой /attendance заново.'
                    )
            # The wizard draft stays local; every callback sees current saved choices.
            flow.store = AttendancePreferenceStore.load(self.state_directory / 'attendance_preferences.json')
            response = flow.handle_callback(data)
        except (IndexError, KeyError, ValueError):
            return {'text': 'Не удалось применить ответ. Открой /attendance и выбери вариант ещё раз.', 'buttons': []}
        if response.get('attendance_complete'):
            self.onboarding.attendance_completed()
            self._record_milestone('attendance_completed')
        return response

    @staticmethod
    def _attendance_reopen(text: str) -> dict:
        return {'text': text, 'buttons': [[{
            'text': 'Открыть посещаемость', 'callback_data': 'manage:attendance',
        }]]}

    @staticmethod
    def _attendance_event_fingerprint(flow, events):
        editor = TelegramAttendanceEditor(flow.store, timezone=flow.timezone)
        return editor._snapshot(editor._eligible(events))

    @staticmethod
    def _attendance_persists_choice(data: str) -> bool:
        if data in {'att:reset'}:
            return True
        if not data.startswith('att:'):
            return False
        if data.endswith((':confirm', ':cancel', ':preview')) or any(
            marker in data for marker in (':toggle:', ':all_draft', ':none_draft')
        ):
            return False
        return True

    def _attendance_source_identity(self):
        state = self.source_service.state_store.load(self.account.id)
        source = state.sources[state.active_source_id]
        return state.active_source_id, source.kind, source.location

    @shared_tpu_observation()
    def attendance_editor_start(self) -> dict:
        self._attendance_session = None
        logger = logging.getLogger(__name__)
        stage = 'load_schedule'
        logger.warning('Attendance editor opening.')
        try:
            events = self._active_source_events(for_attendance_editor=True)
            stage = 'initialize_preferences'
            self.initialize_attendance_defaults(events)
            stage = 'load_editor_settings'
            self._attendance_editor_timezone = self.profile_store.load().profile.timezone
            self._attendance_editor_source = self._attendance_source_identity()
            self._attendance_editor = TelegramAttendanceEditor(
                AttendancePreferenceStore.load(self.state_directory / 'attendance_preferences.json'),
                timezone=self._attendance_editor_timezone,
            )
            stage = 'render_editor'
            reply = self._attendance_editor.start(events)
            logger.warning('Attendance editor opened.')
            return reply
        except Exception as error:
            logger.warning('Attendance editor failed at %s (%s).', stage, type(error).__name__)
            if not isinstance(error, (OSError, KeyError, ValueError, UniversityScheduleFetchError)):
                raise
            self._attendance_editor = None
            return {'text': 'Не удалось открыть расписание. Проверь источник через /connect_tpu и повтори /manage.',
                    'buttons': [[{'text': '← Назад', 'callback_data': 'manage:home'}]]}

    def attendance_editor_callback(self, data: str) -> dict:
        if self._attendance_editor is None:
            return TelegramAttendanceEditor._expired()
        try:
            if (self._attendance_editor_source != self._attendance_source_identity()
                    or self._attendance_editor_timezone != self.profile_store.load().profile.timezone):
                self._attendance_editor = None
                return TelegramAttendanceEditor._expired('Источник или часовой пояс изменился. Открой посещаемость заново.')
            # Revalidate the draft against the latest available schedule on save.
            events = self._active_source_events(for_attendance_editor=True) if data.endswith(':save') else None
            return self._attendance_editor.handle_callback(data, events=events)
        except (OSError, KeyError, ValueError):
            return {'text': 'Не удалось проверить расписание. Изменения не сохранены; повтори /manage.',
                    'buttons': [[{'text': 'Открыть посещаемость', 'callback_data': 'manage:attendance'}]]}

    def _set_sleep(self, raw: str) -> dict:
        values = raw.split()
        if len(values) != 2:
            return {'text': 'Формат: /sleep 23:00 06:40', 'buttons': []}
        try:
            time.fromisoformat(values[0])
            time.fromisoformat(values[1])
        except ValueError:
            return {'text': 'Время сна укажи в формате ЧЧ:ММ.', 'buttons': []}
        if self.onboarding.store.load().step not in {OnboardingStep.PROFILE, OnboardingStep.COMPLETE}:
            return {'text': 'Сначала заверши настройку посещаемости.', 'buttons': []}
        settings = self.profile_store.load()
        settings.sleep_start, settings.sleep_end = values
        self.profile_store.save(settings)
        self._clear_profile_draft()
        return self.onboarding.profile_setting_saved('sleep')

    def _set_travel(self, raw: str) -> dict:
        try:
            minutes = int(raw.strip())
        except ValueError:
            minutes = -1
        if minutes < 0 or minutes > 360:
            return {'text': 'Укажи дорогу целым числом от 0 до 360 минут: /travel 60', 'buttons': []}
        if self.onboarding.store.load().step not in {OnboardingStep.PROFILE, OnboardingStep.COMPLETE}:
            return {'text': 'Сначала заверши настройку посещаемости.', 'buttons': []}
        settings = self.profile_store.load()
        settings.profile = replace(settings.profile, travel_minutes_each_way=minutes)
        self.profile_store.save(settings)
        self._clear_profile_draft()
        return self.onboarding.profile_setting_saved('travel')

    def profile_preferences_start(self, kind: str) -> dict:
        """Open attached-button profile settings; values persist only on confirm."""
        if kind not in {'sleep', 'travel'}:
            return {'text': 'Эта настройка недоступна.', 'buttons': []}
        current = self.profile_store.load()
        draft = {'kind': kind, 'stage': 'bedtime' if kind == 'sleep' else 'travel',
                 'token': secrets.token_urlsafe(6),
                 'sleep_start': current.sleep_start, 'sleep_end': current.sleep_end,
                 'weekend_sleep_end': current.weekend_sleep_end,
                 'travel': current.profile.travel_minutes_each_way}
        self._save_profile_draft(draft)
        return self._render_profile_draft(draft)

    def _profile_callback(self, data: str) -> dict:
        draft = self._profile_draft()
        if draft and data.startswith('pref:cancel:') and data.split(':')[2] == draft.get('token'):
            self._clear_profile_draft()
            return self._profile_recovery('Отменено. Сохранённые настройки не изменены.')
        if not draft:
            return self._profile_recovery('Эта кнопка больше не актуальна. Открой настройку заново.')
        parts = data.split(':')
        try:
            if len(parts) != 4 or parts[2] != draft.get('token'):
                return self._profile_recovery('Эта кнопка больше не актуальна. Открой настройку заново.', draft)
            action = parts[3]
            if parts[1] == 'sleep' and action == 'confirm' and draft['kind'] == 'sleep' and draft['stage'] == 'confirm':
                return self._commit_profile_draft(draft)
            if parts[1] == 'sleep' and draft['kind'] == 'sleep':
                if len(action) == 4 and action.isdigit():
                    action = action[:2] + ':' + action[2:]
                if action == 'back':
                    draft['stage'] = 'bedtime'
                elif draft['stage'] == 'confirm' and action == 'weekend':
                    draft['stage'] = 'weekend_wake'
                elif draft['stage'] == 'weekend_wake' and action == 'weekday':
                    draft['weekend_sleep_end'] = draft['sleep_end']
                    draft['stage'] = 'confirm'
                elif draft['stage'] == 'bedtime':
                    time.fromisoformat(action); draft['sleep_start'] = action; draft['stage'] = 'wake'
                elif draft['stage'] == 'wake':
                    time.fromisoformat(action); draft['sleep_end'] = action; draft['stage'] = 'confirm'
                elif draft['stage'] == 'weekend_wake':
                    time.fromisoformat(action); draft['weekend_sleep_end'] = action; draft['stage'] = 'confirm'
                else:
                    return self._profile_recovery('Эта кнопка больше не актуальна.', draft)
            elif parts[1] == 'travel' and draft['kind'] == 'travel':
                if action == 'custom':
                    draft['stage'] = 'travel_custom'
                    self._save_profile_draft(draft)
                    return {'text': 'Введи минуты в одну сторону (0–360).', 'buttons': [[{'text':'Отмена','callback_data':f"pref:cancel:{draft['token']}"}]], 'edit_message': True}
                if action == 'confirm' and draft['stage'] == 'confirm':
                    return self._commit_profile_draft(draft)
                minutes = int(action)
                if draft['stage'] not in {'travel', 'confirm'} or not 0 <= minutes <= 360:
                    raise ValueError
                draft['travel'] = minutes; draft['stage'] = 'confirm'
            else:
                return self._profile_recovery('Эта кнопка больше не актуальна.', draft)
        except ValueError:
            return self._profile_recovery('Вариант не распознан. Выбери значение кнопкой или введи его текстом.', draft)
        draft['token'] = secrets.token_urlsafe(6)  # invalidate buttons from the previous revision
        self._save_profile_draft(draft)
        return self._render_profile_draft(draft)

    def _profile_custom_text(self, value: str) -> dict:
        draft = self._profile_draft()
        try:
            if draft['kind'] == 'sleep' and draft['stage'] in {'bedtime', 'wake', 'weekend_wake'}:
                time.fromisoformat(value)
                if draft['stage'] == 'bedtime':
                    draft['sleep_start'] = value; draft['stage'] = 'wake'
                elif draft['stage'] == 'wake':
                    draft['sleep_end'] = value; draft['stage'] = 'confirm'
                else:
                    draft['weekend_sleep_end'] = value; draft['stage'] = 'confirm'
            elif draft['kind'] == 'travel':
                minutes = int(value)
                if not 0 <= minutes <= 360: raise ValueError
                draft['travel'] = minutes; draft['stage'] = 'confirm'
            else:
                return self._render_profile_draft(draft)
        except ValueError:
            return self._profile_recovery('Значение не подходит. Выбери кнопку или введи время ЧЧ:ММ / минуты от 0 до 360.', draft)
        draft['token'] = secrets.token_urlsafe(6)
        self._save_profile_draft(draft)
        return self._render_profile_draft(draft)

    def _render_profile_draft(self, draft: dict) -> dict:
        def cb(kind, action): return f"pref:{kind}:{draft['token']}:{action}"
        if draft['kind'] == 'sleep':
            if draft['stage'] == 'bedtime':
                title, values = 'Во сколько обычно ложишься? Сейчас: ' + draft['sleep_start'], ['21:00','22:00','23:00','00:00']
                rows = [[{'text': x, 'callback_data': cb('sleep', x.replace(':',''))} for x in values]]
            elif draft['stage'] == 'wake':
                title, values = 'Во сколько встаёшь в будни? Сейчас: ' + draft['sleep_end'], ['06:00','06:40','07:00','08:00']
                rows = [[{'text': x, 'callback_data': cb('sleep', x.replace(':',''))} for x in values], [{'text':'← Назад','callback_data':cb('sleep','back')}]]
            elif draft['stage'] == 'weekend_wake':
                title, values = 'Во сколько встаёшь в выходные? Сейчас: ' + draft['weekend_sleep_end'], ['07:00','08:00','09:00','10:00']
                rows = [[{'text': x, 'callback_data': cb('sleep', x.replace(':',''))} for x in values],
                        [{'text':'Как в будни','callback_data':cb('sleep','weekday')}]]
            else:
                title = (f"Будни: сон {draft['sleep_start']} → подъём {draft['sleep_end']}\n"
                         f"Выходные: подъём {draft['weekend_sleep_end']}. Сохранить?")
                rows = [[{'text':'Сон в выходные','callback_data':cb('sleep','weekend')}],
                        [{'text':'Сохранить','callback_data':cb('sleep','confirm')}]]
        else:
            if draft['stage'] != 'confirm':
                title = f"Дорога в одну сторону. Сейчас: {draft['travel']} мин."
                rows = [[{'text':f'{x} мин','callback_data':cb('travel',str(x))} for x in [0,15,30,45,60,90]], [{'text':'Другое время','callback_data':cb('travel','custom')}]]
            else:
                title = f"Дорога: {draft['travel']} мин в одну сторону. Сохранить?"
                rows = [[{'text':'Сохранить','callback_data':cb('travel','confirm')}]]
        rows.append([{'text':'Отмена','callback_data':f"pref:cancel:{draft['token']}"}])
        return {'text': title, 'buttons': rows, 'edit_message': True}

    def _profile_recovery(self, notice: str, draft: dict | None = None) -> dict:
        if draft is not None:
            response = self._render_profile_draft(draft)
            response['text'] = f'{notice}\n\n{response["text"]}'
            return response
        response = self.onboarding.start()
        response['text'] = f'{notice}\n\n{response["text"]}'
        if not response.get('buttons'):
            response['buttons'] = [[{'text': 'Настройки', 'callback_data': 'main:settings'}]]
        return response

    def _commit_profile_draft(self, draft: dict) -> dict:
        settings = self.profile_store.load()
        if draft['kind'] == 'sleep':
            if draft['sleep_start'] in {draft['sleep_end'], draft['weekend_sleep_end']}:
                draft['stage'] = 'weekend_wake' if draft['sleep_start'] == draft['weekend_sleep_end'] else 'wake'
                draft['token'] = secrets.token_urlsafe(6)
                self._save_profile_draft(draft)
                return {'text':'Время отхода ко сну и подъёма совпадает. Выбери другое время подъёма.',
                        'buttons':self._render_profile_draft(draft)['buttons']}
            settings.sleep_start, settings.sleep_end = draft['sleep_start'], draft['sleep_end']
            settings.weekend_sleep_end = draft['weekend_sleep_end']
            key = 'sleep'
        else:
            settings.profile = replace(settings.profile, travel_minutes_each_way=draft['travel']); key = 'travel'
        self.profile_store.save(settings); self._clear_profile_draft()
        return self.onboarding.profile_setting_saved(key)

    def _profile_draft_path(self): return self.state_directory / 'onboarding_profile_draft.json'
    def _profile_draft(self):
        import json
        path = self._profile_draft_path()
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            return data if data.get('owner') == self.account.id else None
        except (OSError, ValueError): return None
    def _save_profile_draft(self, draft):
        import json
        import os
        from tempfile import NamedTemporaryFile
        path = self._profile_draft_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                json.dump({**draft, 'owner': self.account.id}, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
    def _clear_profile_draft(self):
        self._profile_draft_path().unlink(missing_ok=True)

    def _calendar_status(self, *, status_only=False) -> dict:
        if not status_only and self.onboarding.store.load().step not in {OnboardingStep.CALENDAR, OnboardingStep.COMPLETE}:
            return {'text': 'Сначала настрой расписание, Google Calendar, стиль и ограничения.', 'buttons': []}
        try:
            connected = self.calendar_connected()
        except Exception as error:
            status = getattr(getattr(error, 'resp', None), 'status', None)
            reasons = set()
            try:
                import json
                payload = json.loads(getattr(error, 'content', b'{}')).get('error', {})
                reasons = {entry['reason'] for field in ('errors', 'details')
                           for entry in payload.get(field, []) if isinstance(entry, dict)
                           and isinstance(entry.get('reason'), str)}
            except (AttributeError, ValueError, TypeError):
                pass
            reconnect = not reasons & {'accessNotConfigured', 'SERVICE_DISABLED'} and status in {401, 403}
            if reasons & {'accessNotConfigured', 'SERVICE_DISABLED'}:
                message = 'Google Calendar API выключен. Обратись к администратору проекта. Calendar не изменялся.'
            elif status == 401:
                message = 'Сессия Google устарела. Переподключи аккаунт: /connect_google. Calendar не изменялся.'
            elif status == 403:
                message = 'Google запретил доступ к Calendar. Переподключи аккаунт: /connect_google. Calendar не изменялся.'
            elif status and status >= 500:
                message = 'Google Calendar временно недоступен. Повтори проверку позже. Calendar не изменялся.'
            else:
                message = 'Не удалось проверить Google Calendar. Повтори проверку позже.'
            buttons = [[{'text': 'Проверить ещё раз', 'callback_data': 'ob:calendar:check'}]]
            if reconnect:
                buttons.append([{'text': 'Переподключить Google Calendar', 'callback_data': 'main:connect_google'}])
            return {'text': message, 'buttons': buttons}
        if not connected:
            return {
                'text': ('Подключение не подтверждено. Повтори проверку или подключи аккаунт Google.'
                         if status_only else 'Google Calendar пока не подключён. Подключи его и повтори проверку.'),
                'buttons': [[{'text':'Подключить Google Calendar','callback_data':'main:connect_google'},
                             {'text': 'Повторить проверку', 'callback_data': 'ob:calendar:check'}]],
            }
        primary_id = None
        if self.calendar_list is not None:
            try:
                calendars = list(self.calendar_list())
                primary = [row for row in calendars
                           if isinstance(row, dict) and row.get('primary') is True
                           and isinstance(row.get('id'), str) and row['id'].strip()]
                if len(primary) == 1:
                    primary_id = ' '.join(primary[0]['id'].split())[:200]
            except Exception:
                # Calendar connectivity already succeeded; a failed detail read
                # must not expose provider errors or block the existing status flow.
                pass
        details = f'\nОсновной календарь: {primary_id}' if primary_id else ''
        if status_only:
            return {'text': f'Подключён. Список календарей доступен.{details}', 'buttons': []}
        response = (self.onboarding.calendar_connected()
                    if self.onboarding.store.load().step == OnboardingStep.CALENDAR
                    else self.onboarding.calendar_checked())
        if response.get('step') == OnboardingStep.STYLE.value:
            return {**response, 'text': f'Google Calendar подключён.{details}\n\n{response["text"]}'}
        if response.get('step') == OnboardingStep.COMPLETE.value:
            return {**response, 'text': f'Google Calendar подключён.{details}\n\n{response["text"]}'}
        return {**response, 'text': f'Google Calendar подключён.{details}\n\n{self._weekly_preview()["text"]}'}

    def _weekly_preview(self) -> dict:
        step = self.onboarding.store.load().step
        if step not in {OnboardingStep.CALENDAR, OnboardingStep.COMPLETE}:
            return {'text': 'Сначала заверши предыдущие шаги onboarding.', 'buttons': []}
        text = self.weekly_preview()
        self._record_milestone('first_plan')
        return {'text': text, 'buttons': []}

    def _record_milestone(self, name: str) -> None:
        if self.analytics is None:
            return
        try:
            self.analytics.record_once(self.account.id, name)
        except (OSError, ValueError):
            # Analytics is deliberately best-effort and never blocks onboarding.
            pass

    def _attendance_flow(self) -> TelegramAttendanceOnboarding:
        return TelegramAttendanceOnboarding(
            AttendancePreferenceStore.load(self.state_directory / 'attendance_preferences.json'),
            timezone=self.profile_store.load().profile.timezone,
        )

    def _active_source_events(self, *, for_attendance_editor=False) -> tuple[UniversityEvent, ...]:
        state = self.source_service.state_store.load(self.account.id)
        if not state.active_source_id:
            raise KeyError('No active source')
        source = state.sources[state.active_source_id]
        reader = self.attendance_events_for_source if for_attendance_editor else self.events_for_source
        return tuple(reader(source))

    def _owns(self, chat_id: str) -> bool:
        return str(chat_id) == self.account.telegram_chat_id
