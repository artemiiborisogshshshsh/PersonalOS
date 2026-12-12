from datetime import timedelta
import re
from types import SimpleNamespace
from unittest.mock import Mock

from services.invited_beta_runtime import InvitedBot
from services.tpu_preview_cache import is_tpu_display_observation
from services.tutoring_service import TutoringMode, TutoringSession
from services.user_project_store import UserProjectStore
from services.user_tutoring_store import UserTutoringStore
from tests.test_closed_beta_runtime import NOW, application, onboard
from tests.test_invited_beta import envelope
from tests.test_published_plan_updates import setup as published_plan
from tests.test_telegram_personal_plans import PersonalCalendar


def code(reply):
    return re.search(r'Код (\w{8})', reply['text'])[1]


def add_button(reply):
    return next(button['callback_data'] for row in reply['buttons'] for button in row
                if button['callback_data'].startswith('projects:save:'))


def test_invited_projects_persist_dependencies_and_enter_the_shared_plan(tmp_path):
    calendar = PersonalCalendar()
    runtime = InvitedBot('mock', tmp_path, lambda _: calendar,
                         lambda directory, _, adapter: application(directory, adapter))
    runtime.invites.set_access('101', True)
    runtime.process_update(envelope(1, '101', '/projects'))
    app = runtime.applications['101'][1]
    onboard(app)

    def send(number, text='', data=None):
        return runtime.process_update(envelope(number, '101', text, data=data))

    assert 'Проектов пока нет' in send(2, data='projects:open')['text']
    project = code(send(3, '/project Курсовая'))
    source = code(send(4, f'/project_task {project} | Собрать данные | 45'))
    follow = code(send(5, f'/project_task {project} | Написать отчёт | 30 | {source}'))
    assert 'Сначала заверши: Собрать данные' in send(6, f'/project_done {follow}')['text']

    preview = app.projects._preview()
    slots = preview.selected_candidate.schedule.slots
    first = [slot for slot in slots if (slot.scheduled_item_id or '').startswith(f'project-task:{source}')]
    second = [slot for slot in slots if (slot.scheduled_item_id or '').startswith(f'project-task:{follow}')]
    assert first and second and max(slot.end for slot in first) <= min(slot.start for slot in second)
    rendered = send(7, '/unified_plan')['text']
    assert 'Собрать данные' in rendered and 'Написать отчёт' in rendered
    assert 'отмечена выполненной' in send(8, f'/project_done {source}')['text']
    listing = send(9, f'/project_view {project}')['text']
    assert 'Написать отчёт (к работе)' in listing
    restarted = application(app.root, calendar)
    assert 'отмечена выполненной' in restarted.handle_text('101', f'/project_done {follow}')['text']
    projects, tasks = UserProjectStore(restarted.directory).load()
    assert len(projects) == 1 and len(tasks) == 2
    assert restarted.handle_text('202', '/projects') is None
    assert not calendar.writes


def test_tutoring_acceptance_rechecks_calendar_and_retry_has_no_duplicates(tmp_path):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    draft = '/tutoring Лена | завтра в 17:00 | 45 | 30'
    proposal = app.handle_text('101', draft)
    assert 'Предложение по подготовке · 30 мин.' in proposal['text'], proposal
    assert 'Время подготовки рассчитывается заново' in proposal['text']
    stale = add_button(proposal)
    store = UserTutoringStore(app.directory)
    assert not store.load()
    assert app.handle_callback('202', stale) is None
    start = NOW.replace(day=23, hour=17)
    calendar.remote['primary', 'other'] = {
        'id': 'other', 'summary': 'Встреча', 'start': {'dateTime': start.isoformat()},
        'end': {'dateTime': (start + timedelta(minutes=45)).isoformat()},
    }
    assert 'Занятость изменилась' in app.handle_callback('101', stale)['text']
    assert not store.load()
    calendar.remote.clear()
    token = add_button(app.handle_text('101', draft))
    accepted = app.handle_callback('101', token)['text']
    assert 'Занятие добавлено' in accepted and 'Её время может измениться' in accepted
    assert 'устарел' in app.handle_callback('101', token)['text']
    assert len(store.load()) == 1
    restarted = application(tmp_path, calendar)
    summary = restarted.handle_text('101', '/unified_plan')['text']
    assert 'Репетиторство: Лена' in summary and 'Материалы для Лена' in summary
    assert 'ОС (ЛК)' in summary
    lesson = store.load()[0]
    first = restarted.projects._prep_slots(restarted.projects._preview(), lesson)
    calendar.remote['primary', 'later-busy'] = {
        'id': 'later-busy', 'summary': 'Новая встреча',
        'start': {'dateTime': first[0][0].isoformat()},
        'end': {'dateTime': first[-1][1].isoformat()},
    }
    second = restarted.projects._prep_slots(restarted.projects._preview(), lesson)
    assert first != second and store.load() == [lesson]
    assert not calendar.writes


def test_unified_plan_reuses_tpu_observation_only_for_display(tmp_path, monkeypatch):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    read_source = app._source_only_inputs
    observation_modes = []

    def observe_source(*args, **kwargs):
        observation_modes.append(is_tpu_display_observation())
        return read_source(*args, **kwargs)

    monkeypatch.setattr(app, '_source_only_inputs', observe_source)
    assert 'Черновик недели' in app.handle_text('101', '/unified_plan')['text']
    assert 'Черновик недели' in app.handle_callback('101', 'projects:plan')['text']
    token = add_button(app.handle_text('101', '/tutoring Лена | завтра в 17:00 | 45 | 0'))
    assert 'Занятие добавлено' in app.handle_callback('101', token)['text']
    assert observation_modes == [True, True, False, False]
    assert not calendar.writes


def test_saved_tutoring_blocks_ordinary_study_preview_and_personal_create(tmp_path):
    calendar = PersonalCalendar()
    app = application(tmp_path, calendar)
    onboard(app)
    app.handle_text('101', '/weekly_preview')
    initial = app.pending[2].blocks[0]
    lesson = TutoringSession('reserved-review-test', 'Лена', initial.start, 45, TutoringMode.ONLINE)
    UserTutoringStore(app.directory).upsert(lesson, confirmed=True)

    app.handle_text('101', '/weekly_preview')
    blocks = app.pending[2].blocks
    assert blocks and all(block.end <= lesson.start or block.start >= lesson.end for block in blocks)
    before = lesson.start
    proposal = app.handle_text('101', f'Добавь личный план Сделать звонок {before:%d.%m.%Y} в {before:%H:%M} на 30 минут')
    confirm = next(button['callback_data'] for row in proposal['buttons'] for button in row
                   if button['callback_data'].startswith('personal:save:'))
    assert 'Репетиторство: Лена' in app.handle_callback('101', confirm)['text']
    assert not calendar.writes


def test_published_academic_busy_time_and_commute_block_tutoring(tmp_path):
    app, calendar, _, _ = published_plan(tmp_path)
    before = list(calendar.writes)
    # Class starts at 10:00, Tomsk time, with a 30-minute commute.
    draft = app.handle_text('101', '/tutoring Лена | 24.09 в 09:30 | 45 | 15')
    assert 'пересекается' in draft['text'], draft
    assert 'projects:save:' not in str(draft['buttons'])
    assert 'ОС (ЛК)' in app.handle_text('101', '/unified_plan')['text']
    assert calendar.writes == before


def test_hidden_published_preparation_blocks_tutoring_and_unified_plan(tmp_path):
    app, calendar, _, _ = published_plan(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    bound_id = operation.published_plan['calendar_id']
    prep = next(row for row in operation.published_plan['rows'].values() if row['kind'] == 'preparation')
    calendar.list_visible_calendars = Mock(return_value=[{'id': 'primary'}])
    calendar.calendar_is_accessible = Mock(return_value=True)
    calendar.list_events_in_calendar = Mock(wraps=calendar.list_events_in_calendar)
    writes = list(calendar.writes)

    def assert_one_busy_read():
        calendar.list_visible_calendars.assert_called_once_with()
        calendar.calendar_is_accessible.assert_called_once_with(bound_id)
        assert [request.args[0] for request in calendar.list_events_in_calendar.call_args_list] == [
            'primary', bound_id,
        ]
        calendar.list_visible_calendars.reset_mock()
        calendar.calendar_is_accessible.reset_mock()
        calendar.list_events_in_calendar.reset_mock()

    command = '/tutoring Лена | завтра в 17:00 | 45 | 0'
    token = add_button(app.handle_text('101', command))
    assert_one_busy_read()

    start = NOW.replace(day=23, hour=17)
    calendar.remote[bound_id, prep['event_id']].update(
        summary='Подготовка в скрытом календаре',
        start={'dateTime': start.isoformat()},
        end={'dateTime': (start + timedelta(minutes=45)).isoformat()},
    )
    assert 'Занятость изменилась' in app.handle_callback('101', token)['text']
    assert_one_busy_read()

    rejected = app.handle_text('101', command)
    assert 'пересекается' in rejected['text'] and 'projects:save:' not in str(rejected['buttons'])
    assert_one_busy_read()

    assert 'Подготовка в скрытом календаре' in app.handle_text('101', '/unified_plan')['text']
    assert_one_busy_read()

    calendar.calendar_is_accessible.return_value = None
    assert 'Не удалось проверить занятость' in app.handle_text('101', command)['text']
    calendar.calendar_is_accessible.assert_called_once_with(bound_id)
    calendar.list_events_in_calendar.assert_not_called()
    assert not app.projects.tutoring.load() and calendar.writes == writes


def test_projects_and_tutoring_are_isolated_between_users(tmp_path):
    first, first_calendar, _, factory = published_plan(tmp_path)
    second_calendar = PersonalCalendar()
    second = factory(tmp_path / 'other-account', '202', second_calendar)
    onboard(SimpleNamespace(
        handle_text=lambda _, text: second.handle_text('202', text),
        handle_callback=lambda _, data: second.handle_callback('202', data),
    ))

    project_code = code(first.handle_text('101', '/project Курсовая первого'))
    assert 'Проектов пока нет' in second.handle_text('202', '/projects')['text']
    foreign_task = second.handle_text('202', f'/project_task {project_code} | Чужая задача | 45')
    assert 'Активный проект с таким кодом не найден' in foreign_task['text']
    assert not second.projects.store.load()[1]

    writes = list(first_calendar.writes)
    first_token = add_button(first.handle_text('101', '/tutoring Лена | завтра в 17:00 | 45 | 0'))
    assert 'устарел' in second.handle_callback('202', first_token)['text']
    assert 'Занятие добавлено' in first.handle_callback('101', first_token)['text']
    assert 'Репетиторство: Лена' in first.handle_text('101', '/unified_plan')['text']
    assert 'Репетиторство: Лена' not in second.handle_text('202', '/unified_plan')['text']
    second_token = add_button(second.handle_text('202', '/tutoring Саша | завтра в 17:00 | 45 | 0'))
    assert 'Занятие добавлено' in second.handle_callback('202', second_token)['text']
    assert [lesson.student for lesson in first.projects.tutoring.load()] == ['Лена']
    assert [lesson.student for lesson in second.projects.tutoring.load()] == ['Саша']
    assert first_calendar.writes == writes and not second_calendar.writes
