"""Owned projects, tutoring and the combined Telegram planning preview."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from models import PersonalEventState, Project, ProjectStatus, Task, TaskPriority, TaskStatus
from planning_engine import PlanningEngine
from services.adaptive_preparation_service import AdaptivePreparationService
from services.calendar_availability_service import CalendarAvailabilityService, calendars_with_binding
from services.per_user_weekly_preview import PerUserWeeklyPreview, PREVIEW_GRANULARITY_MINUTES
from services.telegram_main_menu import with_menu_button
from services.telegram_personal_plans import parse_personal_plan
from services.tpu_preview_cache import shared_tpu_observation
from services.tutoring_service import TutoringMode, TutoringSession
from services.user_project_store import UserProjectStore
from services.user_tutoring_store import UserTutoringStore
from services.weekly_plan_service import CommitmentType, FixedCommitment, WeeklyPlan, WeeklyPlanPipeline, WeeklyPlanStatus


PROJECT_COMMANDS = {
    '/projects', '/project', '/project_view', '/project_task', '/project_done', '/tutoring', '/unified_plan',
}
PROJECT_CALLBACKS = {
    'projects:open': '/projects',
    'projects:new': '/project',
    'projects:task': '/project_task',
    'projects:tutoring': '/tutoring',
    'projects:plan': '/unified_plan',
}
DONE = {TaskStatus.DONE, TaskStatus.COMPLETED}
PROJECT_HELP = 'Чтобы добавить проект, напиши /project и название. Например: /project Курсовая'
TASK_HELP = (
    'Напиши /project_task <код проекта> | <название> | <минуты>. '
    'Через ещё одну вертикальную черту можно указать коды предшествующих задач через запятую. '
    'Например: /project_task abc12345 | Написать введение | 45 | def12345'
)
TUTORING_HELP = (
    'Напиши /tutoring <ученик> | <дата и время> | <минуты занятия> | <минуты подготовки>. '
    'Например: /tutoring Лена | завтра в 17:00 | 45 | 30. '
    'Длительность онлайн-занятия 45 или 90 минут, время начала кратно 15 минутам.'
)


def _select(items, code):
    matches = [item for item in items if item.id == code or item.id[:8] == code]
    return matches[0] if len(matches) == 1 else None


def _grid(value, *, up=False):
    quantum = PREVIEW_GRANULARITY_MINUTES * 60
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    elapsed = value - epoch
    number, remainder = divmod(elapsed, timedelta(seconds=quantum))
    return (epoch + timedelta(seconds=quantum * (number + (up and bool(remainder))))).astimezone(value.tzinfo)


class TelegramProjects:
    def __init__(self, app):
        self.app = app
        self.store = UserProjectStore(app.directory)
        self.tutoring = UserTutoringStore(app.directory)
        self.pending = None

    def _reply(self, text, buttons=None):
        return with_menu_button(self.app.reply(text, buttons))

    def _home(self, argument):
        projects, _ = self.store.load()
        offset = self._offset(argument)
        if offset is None:
            return self._reply('Укажи номер страницы. Например: /projects 2')
        lines = ['Проекты и репетиторство']
        if not projects:
            lines.append('Проектов пока нет.')
        elif offset >= len(projects):
            lines.append('На этой странице нет проектов.')
        for project in sorted(projects, key=lambda item: (item.name.casefold(), item.id))[offset:offset + 10]:
            lines.append(f'{project.name} · код {project.id[:8]}')
        if offset + 10 < len(projects):
            lines.append(f'Следующая страница: /projects {offset // 10 + 2}')
        if projects:
            lines.append('Задачи проекта: /project_view и код проекта.')
        return self._reply('\n'.join(lines), [
            [{'text': 'Новый проект', 'callback_data': 'projects:new'},
             {'text': 'Задача проекта', 'callback_data': 'projects:task'}],
            [{'text': 'Добавить занятие', 'callback_data': 'projects:tutoring'},
             {'text': 'Общий план', 'callback_data': 'projects:plan'}],
        ])

    @staticmethod
    def _offset(value):
        if not value:
            return 0
        if len(value) > 5 or not value.isascii() or not value.isdigit() or int(value) == 0:
            return None
        return (int(value) - 1) * 10

    def _view(self, argument):
        code, _, page = argument.partition(' ')
        offset = self._offset(page.strip())
        projects, tasks = self.store.load()
        project = _select(projects, code)
        if project is None or offset is None:
            return self._reply('Укажи код проекта из /projects и при необходимости номер страницы.')
        owned = sorted((task for task in tasks if task.project_id == project.id),
                       key=lambda item: (item.created_at, item.id))
        statuses = {task.id: task.status for task in tasks}
        lines = [project.name]
        for task in owned[offset:offset + 10]:
            waits = [dependency[:8] for dependency in task.dependencies if statuses[dependency] not in DONE]
            label = 'готово' if task.status in DONE else 'ждёт ' + ', '.join(waits) if waits else 'к работе'
            lines.append(f'{task.id[:8]} · {task.title} ({label})')
        if offset >= len(owned):
            lines.append('На этой странице нет задач.')
        if offset + 10 < len(owned):
            lines.append(f'Следующая страница: /project_view {project.id[:8]} {offset // 10 + 2}')
        if owned:
            lines.append('Отметить выполнение: /project_done и код задачи.')
        return self._reply('\n'.join(lines))

    def text(self, command, argument):
        self.pending = None
        if command == '/projects':
            return self._home(argument)
        if command == '/project':
            name = ' '.join(argument.split())
            if not 1 <= len(name) <= 80:
                return self._reply(PROJECT_HELP)
            projects, _ = self.store.load()
            existing = next((project for project in projects
                             if project.name.casefold() == name.casefold()), None)
            if existing is not None:
                return self._reply(f'«{existing.name}» уже есть. Код проекта {existing.id[:8]}.')
            now = self.app.now()
            project = Project(uuid4().hex, name, '', ProjectStatus.ACTIVE, now, now)
            self.store.upsert_project(project, confirmed=True)
            return self._reply(f'Проект «{name}» добавлен. Код {project.id[:8]}.\n{TASK_HELP}')
        if command == '/project_view':
            return self._view(argument)
        if command == '/project_task':
            return self._new_task(argument)
        if command == '/project_done':
            return self._done(argument)
        if command == '/tutoring':
            return self._propose_tutoring(argument)
        return self._reply(self._preview_text())

    def _new_task(self, argument):
        parts = [part.strip() for part in argument.split('|')]
        if (len(parts) not in {3, 4} or not 1 <= len(parts[1]) <= 80
                or len(parts[2]) > 3 or not parts[2].isascii() or not parts[2].isdigit()):
            return self._reply(TASK_HELP)
        minutes = int(parts[2])
        if minutes not in range(15, 181, 15):
            return self._reply('Выбери длительность от 15 до 180 минут, кратную 15.')
        projects, tasks = self.store.load()
        project = _select(projects, parts[0])
        if project is None or project.status is not ProjectStatus.ACTIVE:
            return self._reply('Активный проект с таким кодом не найден. Открой /projects.')
        owned = [task for task in tasks if task.project_id == project.id]
        codes = [value.strip() for value in parts[3].split(',')] if len(parts) == 4 else []
        dependencies = [_select(owned, code) for code in codes]
        if len(codes) > 8 or any(task is None or task.status is TaskStatus.ARCHIVED for task in dependencies):
            return self._reply('Укажи до восьми кодов уже созданных задач этого проекта.')
        identifiers = list(dict.fromkeys(task.id for task in dependencies))
        title = ' '.join(parts[1].split())
        existing = next((task for task in owned if task.status not in DONE and
                         task.title.casefold() == title.casefold() and
                         set(task.dependencies) == set(identifiers) and
                         task.estimated_hours == minutes / 60), None)
        if existing:
            return self._reply(f'Задача уже есть. Код {existing.id[:8]}.')
        now = self.app.now()
        task = Task(uuid4().hex, title, '', project.id, TaskStatus.TODO,
                    TaskPriority.MEDIUM, now, now, estimated_hours=minutes / 60, dependencies=identifiers)
        self.store.upsert_task(task, confirmed=True)
        return self._reply(f'Сохранено в «{project.name}»: {title}, {minutes} мин. Код {task.id[:8]}.', [
            [{'text': 'Общий план', 'callback_data': 'projects:plan'}],
        ])

    def _done(self, argument):
        _, tasks = self.store.load()
        task = _select([task for task in tasks if task.project_id], argument.strip())
        if task is None:
            return self._reply('Укажи код задачи из /project_view. Например: /project_done abc12345')
        if task.status in DONE:
            return self._reply(f'«{task.title}» уже выполнена.')
        if task.status not in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}:
            return self._reply('Эту задачу пока нельзя отметить выполненной.')
        unfinished = [other.title for other in tasks
                      if other.id in task.dependencies and other.status not in DONE]
        if unfinished:
            return self._reply('Сначала заверши: ' + ', '.join(unfinished) + '.')
        self.store.upsert_task(replace(task, status=TaskStatus.DONE, updated_at=self.app.now()), confirmed=True)
        return self._reply(f'«{task.title}» отмечена выполненной.')

    def _base_plan(self):
        settings, now, classes, _, _ = self.app._source_only_inputs()
        calendars = self.app._connection_calendars()
        if calendars is None:
            raise RuntimeError('Calendar availability could not be verified')
        bound_ids = {operation.published_plan['calendar_id']
                     for operation in self.app.operations.load_all().values()
                     if operation.published_plan.get('calendar_id')}
        for bound_id in bound_ids:
            calendars, accessible = calendars_with_binding(self.app.adapter, calendars, bound_id)
            if accessible is not True:
                raise RuntimeError('Published Calendar availability could not be verified')
        availability = CalendarAvailabilityService(self.app.adapter, excluded_calendar_names=())
        busy = availability.load(now, settings.profile.planning_horizon_end(now), calendars=calendars)
        start = _grid(now, up=True)
        end = _grid(min(settings.profile.planning_horizon_end(now), now + timedelta(days=7)))
        planned = [event for event in classes
                   if event.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}]
        local = [
            FixedCommitment(f'tpu:{event.id}', event.title, event.start_time, event.end_time,
                            CommitmentType.UNIVERSITY)
            for event in planned
        ]
        commitments = [
            *local, *AdaptivePreparationService(settings.profile)._university_commitments(planned, start, end),
            *settings.sleep_commitments(start, end),
            *settings.routine_commitments(start, end, planned),
            # The preview loads tutoring and its preparation separately.
            *availability.hard_commitments(busy),
        ]
        # Consolidate intersecting calendar/source reservations and round them
        # outwards to the scheduler's grid without moving any of the events.
        reserved = []
        for item in sorted(commitments, key=lambda value: (value.start, value.end, value.id)):
            left, right = max(start, _grid(item.start)), min(end, _grid(item.end, up=True))
            if right <= left:
                continue
            if reserved and left < reserved[-1].end:
                before = reserved[-1]
                label = before.title if item.title == before.title else (before.title + ' / ' + item.title)[:150]
                reserved[-1] = replace(before, end=max(before.end, right), title=label)
            else:
                reserved.append(replace(item, start=left, end=right))
        return WeeklyPlan(start, end, items=[], fixed_commitments=reserved)

    def _preview(self, lesson=None):
        def pipeline():
            return WeeklyPlanPipeline(PlanningEngine(num_candidates=1, strategy_weights={'greedy': 1}))

        return PerUserWeeklyPreview(self.app.directory, self._base_plan, pipeline).preview(tutoring_proposal=lesson)

    def _preview_text(self):
        try:
            with shared_tpu_observation():
                description = PerUserWeeklyPreview._render(self._preview())
        except Exception:
            return ('Не удалось проверить общую занятость. Проверь подключение расписания и Google Calendar '
                    'и повтори /unified_plan.')
        if len(description) > 3500:
            description = description[:3500].rsplit('\n', 1)[0] + '\nПоказана первая часть плана.'
        return description + '\nЧерновик ничего не записывает в Google Calendar.'

    def _propose_tutoring(self, argument):
        parts = [part.strip() for part in argument.split('|')]
        if (len(parts) != 4 or not 1 <= len(parts[0]) <= 70
                or parts[2] not in {'45', '90'} or len(parts[3]) > 3
                or not parts[3].isascii() or not parts[3].isdigit()):
            return self._reply(TUTORING_HELP)
        prep = int(parts[3])
        if prep not in range(0, 181, 15):
            return self._reply('Подготовка должна занимать от 0 до 180 минут, кратно 15.')
        now = self.app.now()
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        try:
            parsed = parse_personal_plan(f'Занятие {parts[1]} на {parts[2]} минут', now, zone)
        except ValueError:
            return self._reply(TUTORING_HELP)
        start = parsed.start
        if start.minute % PREVIEW_GRANULARITY_MINUTES or parsed.title != 'Занятие':
            return self._reply(TUTORING_HELP)
        horizon = min(self.app.profile.load().profile.planning_horizon_end(now.astimezone(zone)),
                      now + timedelta(days=7))
        if parsed.end > _grid(horizon):
            return self._reply('Выбери время в пределах текущего горизонта общего плана.')
        lesson = TutoringSession(uuid4().hex, parts[0], start, int(parts[2]), TutoringMode.ONLINE,
                                 material_preparation_minutes=prep)
        try:
            preview = self._preview(lesson)
        except Exception:
            return self._reply('Не удалось проверить занятость. Проверь расписание и Google Calendar и повтори /tutoring.')
        if preview.status is not WeeklyPlanStatus.SELECTED:
            return self._reply('Занятие или подготовка пересекается с общим планом либо нет подходящего окна. '
                               'Попробуй другое время или длительность.')
        preparation = self._prep_slots(preview, lesson)
        timeline = '\n'.join(f'• {left:%d.%m %H:%M}–{right:%H:%M}' for left, right in preparation)
        self.pending = (lesson, now + timedelta(minutes=10), zone.key)
        message = (
            f'Онлайн-занятие · {lesson.student}\n{lesson.start:%d.%m.%Y %H:%M}–{lesson.end:%H:%M}'
            + (f'\nПредложение по подготовке · {prep} мин.\n{timeline}' if prep else '')
            + '\nПодтверждение закрепит время занятия в общем плане бота.'
            + (' Время подготовки рассчитывается заново при проверке общего плана.' if prep else '')
            + '\nВ Google Calendar записи не будет.'
        )
        return self._reply(message, [[
            {'text': 'Добавить в общий план', 'callback_data': 'projects:save:' + lesson.id},
            {'text': 'Отмена', 'callback_data': 'projects:cancel:' + lesson.id},
        ]])

    @staticmethod
    def _prep_slots(preview, lesson):
        return tuple((slot.start, slot.end) for slot in preview.selected_candidate.schedule.slots
                     if slot.scheduled_item_id == f'tutoring:{lesson.id}:materials')

    def callback(self, data):
        if data in PROJECT_CALLBACKS:
            return self.text(PROJECT_CALLBACKS[data], '')
        if self.pending is None:
            return self._reply('Черновик устарел. Открой /tutoring заново.')
        lesson, expiry, zone = self.pending
        if data == 'projects:cancel:' + lesson.id:
            self.pending = None
            return self._reply('Черновик занятия отменён.')
        if data != 'projects:save:' + lesson.id:
            return self._reply('Открой актуальный черновик занятия.')
        if (self.app.now() >= min(lesson.start, expiry) or
                self.app.profile.load().profile.timezone != zone):
            self.pending = None
            return self._reply('Время или настройки изменились. Создай новый черновик.')
        try:
            if any(existing.id == lesson.id for existing in self.tutoring.load()):
                self.pending = None
                return self._reply('Занятие уже добавлено в общий план.')
            preview = self._preview(lesson)
            if preview.status is not WeeklyPlanStatus.SELECTED:
                self.pending = None
                return self._reply('Занятость изменилась. Выбери подходящее время в /tutoring.')
            self.tutoring.upsert(lesson, confirmed=True)
        except Exception:
            return self._reply('Не удалось подтвердить занятие. Повтори проверку или открой /tutoring.')
        self.pending = None
        summary = 'Занятие добавлено в общий план.'
        if lesson.material_preparation_minutes:
            summary += f' На подготовку учтено {lesson.material_preparation_minutes} мин. Её время может измениться.'
        return self._reply(summary, [
            [{'text': 'Общий план', 'callback_data': 'projects:plan'}],
        ])
