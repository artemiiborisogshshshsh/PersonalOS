from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from services.telegram_learning_flow import TelegramLearningFlow
from services.telegram_weekly_overview import deliver_weekly_overview, queue_weekly_overview, weekly_overview_due


TOMSK = ZoneInfo('Asia/Tomsk')
SUNDAY = datetime(2027, 1, 3, 19, tzinfo=TOMSK)


@pytest.fixture
def outbox():
    sent = []

    def send(*message):
        sent.append(message)
        return {'message_id': len(sent)}

    return sent, send


def application(directory):
    app = SimpleNamespace(directory=directory, account=SimpleNamespace(id='42'), chat_id=42)
    app.learning = TelegramLearningFlow(app)
    return app


def block(block_id, lesson_id, start, minutes):
    start = datetime.fromisoformat(start)
    return {'id': block_id, 'lesson_id': lesson_id, 'start': start,
            'end': start + timedelta(minutes=minutes)}


def lesson(store, uid, *, course=None, deadline=None):
    start = datetime(2026, 12, 26, 10, tzinfo=TOMSK)
    events = [
        {'uid': row['source_uid'], 'course': row['course'], 'start': row['start'], 'end': row['end']}
        for row in store.lessons()
    ]
    store.reconcile_lessons(events + [{'uid': uid, 'course': course or uid, 'start': start,
                                      'end': start + timedelta(hours=1)}])
    lesson_id = next(row['id'] for row in store.lessons() if row['source_uid'] == uid)
    if deadline:
        store.add_material(lesson_id, 'Приватное описание задания', file_id='private-attachment-id')
        store.set_deadline(lesson_id, datetime.fromisoformat(deadline))
    return lesson_id


def reply(store, occurrence, outcome, actual=None):
    now = occurrence['end'] + timedelta(minutes=1)
    notification = next(item for item in store.due_notifications(now)
                        if item['kind'] == 'preparation_end' and item['block_id'] == occurrence['id'])
    entry = store.prepare_feedback(notification)
    assert store.choose_feedback_outcome(entry['token'], outcome, now)
    if actual is not None:
        assert store.save_feedback(entry['token'], actual, 3, None, '', now, None)


@pytest.mark.parametrize(('minutes', 'due'), [
    (-1, False),
    (0, True),
    (5 * 60 - 1, True),
    (5 * 60, True),
    (24 * 60 - 1, True),
    (24 * 60, False),
    (29 * 60, False),
    (7 * 24 * 60, True),
])
def test_due_window_uses_local_sunday_and_monday(minutes, due):
    now = SUNDAY + timedelta(minutes=minutes)
    state = {}
    assert weekly_overview_due(state, now) is due
    assert state == {}
    assert queue_weekly_overview(state, now) is due
    assert not queue_weekly_overview(state, now)


def test_acknowledges_only_after_success_and_survives_restart(tmp_path, outbox):
    app = application(tmp_path)
    pending = {'sync_pending': True}
    assert queue_weekly_overview(pending, SUNDAY)
    app.learning._save(pending)

    def fail(*_):
        raise RuntimeError('Telegram failed')

    with pytest.raises(RuntimeError):
        deliver_weekly_overview(app, SUNDAY, fail)
    assert app.learning._state() == pending
    assert weekly_overview_due(app.learning._state(), SUNDAY)

    sent, send = outbox
    monday = SUNDAY + timedelta(hours=10)
    deliver_weekly_overview(app, monday, send)
    restarted = application(tmp_path)
    deliver_weekly_overview(restarted, monday, send)
    deliver_weekly_overview(restarted, SUNDAY - timedelta(days=7), send)
    assert len(sent) == 1
    chat, text, buttons = sent[0]
    assert chat == 42 and buttons == []
    assert '28.12–03.01.2027' in text
    assert '04.01–10.01.2027' in text
    assert 'нет сохранённых ответов' in text
    assert restarted.learning._state() == {'sync_pending': True, 'weekly_overview_sent_week': '2026-12-28'}
    assert not weekly_overview_due(restarted.learning._state(), monday)
    assert weekly_overview_due(restarted.learning._state(), SUNDAY + timedelta(days=7))


@pytest.mark.parametrize('receipt', [None, {}, False, {'message_id': '1'}, {'message_id': True}])
def test_without_valid_message_id_overview_remains_pending(tmp_path, outbox, receipt):
    app = application(tmp_path)
    deliver_weekly_overview(app, SUNDAY, lambda *_: receipt)
    assert app.learning._state() == {'weekly_overview_pending_week': '2026-12-28'}

    restarted = application(tmp_path)
    tuesday = SUNDAY + timedelta(days=2)
    assert weekly_overview_due(restarted.learning._state(), tuesday)
    sent, send = outbox
    deliver_weekly_overview(restarted, tuesday, send)
    assert len(sent) == 1
    assert restarted.learning._state() == {'weekly_overview_sent_week': '2026-12-28'}


def test_next_sunday_supersedes_pending_week_and_prolonged_outage_does_not_replay(tmp_path, outbox):
    app = application(tmp_path)
    state = {}
    assert queue_weekly_overview(state, SUNDAY)
    next_sunday = SUNDAY + timedelta(days=7)
    assert weekly_overview_due(state, next_sunday - timedelta(minutes=1))
    assert not queue_weekly_overview(state, next_sunday - timedelta(minutes=1))
    assert not weekly_overview_due(state, next_sunday + timedelta(days=2))
    assert not queue_weekly_overview(state, next_sunday + timedelta(days=2))
    assert queue_weekly_overview(state, next_sunday)
    app.learning._save(state)

    sent, send = outbox
    deliver_weekly_overview(application(tmp_path), next_sunday, send)
    assert len(sent) == 1
    assert '04.01–10.01.2027' in sent[0][1]
    assert app.learning._state() == {'weekly_overview_sent_week': '2027-01-04'}


def test_report_counts_local_occurrences_and_saved_replies(tmp_path, outbox):
    app = application(tmp_path)
    store = app.learning.store
    lesson_id = lesson(store, 'math', course='Дискретная\n математика', deadline='2027-01-03T17:30:00+00:00')
    completed = lesson(store, 'already-done', deadline='2027-01-06T10:00:00+07:00')
    store.record_preparation_result(completed, completed=True)
    lesson(store, 'further-ahead', deadline='2027-01-10T17:30:00+00:00')
    lesson(store, 'no-homework')
    previous = block('previous', lesson_id, '2026-12-27T16:45:00+00:00', 30)
    done = block('done', lesson_id, '2026-12-27T19:00:00+00:00', 60)
    partial = block('partial', lesson_id, '2027-01-02T17:00:00+00:00', 45)
    skipped = block('skipped', lesson_id, '2027-01-03T08:00:00+00:00', 30)
    unsaved = block('unsaved', lesson_id, '2027-01-03T10:00:00+00:00', 30)
    tonight = block('tonight', lesson_id, '2027-01-03T15:00:00+00:00', 60)
    upcoming = block('upcoming', lesson_id, '2027-01-03T18:00:00+00:00', 45)
    beyond = block('beyond', lesson_id, '2027-01-10T17:00:00+00:00', 60)
    store.register_preparation_blocks([previous, done, partial, skipped, unsaved, tonight, upcoming, beyond])
    reply(store, previous, 'done', 25)
    reply(store, done, 'done', 45)
    reply(store, partial, 'partial', 15)
    reply(store, skipped, 'skipped', 0)
    reply(store, unsaved, 'skipped')
    store.register_preparation_blocks([partial, skipped, unsaved, tonight, upcoming, beyond])
    assert store.save_legacy_remainder(lesson_id, store.get_lesson(lesson_id)['revision'], 45,
                                       'Приватный остаток', SUNDAY, None, 1)
    before = store.path.read_bytes()

    sent, send = outbox
    deliver_weekly_overview(app, SUNDAY, send)
    assert len(sent) == 1
    text = sent[0][1]
    assert 'Выполнено — 1, частично — 1, пропущено — 1' in text
    assert 'Фактическое время по ответам — 60 мин.' in text
    assert 'Подготовки в плане — 5, всего 225 мин.' in text
    assert 'Завершившиеся блоки без сохранённого ответа — 1.' in text
    assert 'Подготовки в плане — 1, всего 45 мин.' in text
    assert '04.01 00:30 — Дискретная математика' in text
    for excluded in ('already-done', 'further-ahead', 'no-homework', 'private-attachment-id', 'Приватн'):
        assert excluded not in text
    assert store.path.read_bytes() == before


@pytest.mark.parametrize('hours', [15, 39])
def test_catch_up_keeps_last_weeks_results_and_lists_remaining_upcoming_work(tmp_path, outbox, hours):
    app = application(tmp_path)
    store = app.learning.store
    late = lesson(store, 'already-due', deadline='2027-01-04T09:00:00+07:00')
    future = lesson(store, 'upcoming-homework', deadline='2027-01-06T15:00:00+07:00')
    sunday_night = block('sunday', future, '2027-01-03T23:30:00+07:00', 60)
    monday_morning = block('monday', late, '2027-01-04T08:00:00+07:00', 45)
    wednesday = block('wednesday', future, '2027-01-06T14:00:00+07:00', 30)
    store.register_preparation_blocks([sunday_night, monday_morning, wednesday])
    state = {}
    assert queue_weekly_overview(state, SUNDAY)
    app.learning._save(state)
    reply(store, sunday_night, 'done', 60)
    reply(store, monday_morning, 'done', 42)

    sent, send = outbox
    restarted = application(tmp_path)
    when = SUNDAY + timedelta(hours=hours)
    assert weekly_overview_due(restarted.learning._state(), when)
    deliver_weekly_overview(restarted, when, send)
    deliver_weekly_overview(restarted, when, send)
    assert len(sent) == 1
    text = sent[0][1]
    assert 'Выполнено — 1, частично — 0, пропущено — 0' in text
    assert 'Фактическое время по ответам — 60 мин.' in text
    assert 'Подготовки в плане — 1, всего 60 мин.' in text
    assert 'Подготовки в плане — 1, всего 30 мин.' in text
    assert '06.01 15:00 — upcoming-homework' in text
    assert 'already-due' not in text
