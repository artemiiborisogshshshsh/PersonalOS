from datetime import timedelta
import re

from services.invited_beta_runtime import InvitedBot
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
