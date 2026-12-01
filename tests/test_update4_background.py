"""Recovery and quiet delivery with fake Calendar, TPU and Telegram transports."""
from dataclasses import replace
from datetime import timedelta, timezone
from unittest.mock import Mock

from services.published_plan_updates import PlanConflict
from services.runtime_schedule import RuntimeSchedule
from services.source_update_notices import NOTICE_TEXT, REVIEW_NOTICE_TEXT, queue_success_notice
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_closed_beta_runtime import NOW
from tests.test_published_plan_deletions import BOTH, setup as deletion_setup
from tests.test_published_plan_updates import move, setup


def sender():
    return Mock(return_value={'message_id': 1})


def messages(send, prefix):
    return [call.args[1] for call in send.call_args_list if call.args[1].startswith(prefix)]


def set_hours(app, *hours):
    app.profile.save(replace(app.profile.load(), maintenance_hours=list(hours)))


def tick_at(app, local, send):
    # Model a host clock in UTC, including the previous UTC date for local mornings.
    app.now = lambda: local.astimezone(timezone.utc)
    app.background_tick(send, Mock())


def queue_notice(app, text):
    state = app.learning._state()
    queue_success_notice(state, text)
    app.learning._save(state)


def test_learning_queue_waits_for_manual_plan_approval_after_partial_checkpoint(tmp_path, monkeypatch):
    from tests.test_closed_beta_runtime import confirmation

    app, calendar, content, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    operation.published_plan['partial_checkpoint_review_required'] = True
    app.operations.save(operation)
    app.learning.refresh()
    lesson = app.learning.store.lessons()[0]
    app.learning.store.add_material(lesson['id'], 'Отложенный конспект', kind='note')
    state = app.learning._state()
    state['sync_pending'] = True
    app.learning._save(state)
    before = list(calendar.writes)
    revision = app.learning.store.calendar_revision()
    sync = Mock(wraps=app.sync_learning)
    connected = Mock(wraps=app._connected)
    monkeypatch.setattr(app, 'sync_learning', sync)
    monkeypatch.setattr(app, '_connected', connected)
    set_hours(app, 12)

    tick_at(app, NOW, sender())

    assert sync.call_count == 2
    connected.assert_not_called()
    assert calendar.writes == before and app.operations.load(operation.id) == operation
    assert app.learning._state()['sync_pending'] and app.learning.store.has_pending_calendar_sync()
    assert app.learning.store.calendar_revision() == revision
    move(content)
    button = confirmation(app.handle_text('101', '/update_schedule'))
    assert 'обновлён и проверен' in app.handle_callback('101', button)['text']
    tick_at(app, NOW, sender())
    assert not app.learning._state()['sync_pending']
    assert not app.learning.store.has_pending_calendar_sync()


def test_source_updates_during_sleep_and_notice_delivers_after_restart(tmp_path):
    app, calendar, content, factory = setup(tmp_path)
    move(content)
    starting_writes = len(calendar.writes)
    asleep = NOW.replace(day=23, hour=5)
    send = sender()
    tick_at(app, asleep, send)
    assert len(calendar.writes) > starting_writes
    assert app.learning._state()['source_notice'].startswith('Расписание изменилось')
    assert not messages(send, 'Расписание изменилось')

    restarted = factory(tmp_path, '101', calendar)
    awake = asleep.replace(hour=6, minute=40)
    writes = list(calendar.writes)
    tick_at(restarted, awake - timedelta(seconds=1), send)
    assert not messages(send, 'Расписание изменилось')
    tick_at(restarted, awake, send)
    tick_at(restarted, awake + timedelta(seconds=30), send)
    assert len(messages(send, 'Расписание изменилось')) == 1
    assert not restarted.learning._state().get('source_notice')
    assert calendar.writes == writes


def test_only_personal_busy_defers_and_free_end_has_no_extra_reads(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app)
    operation = next(iter(app.operations.load_all().values()))
    class_row = next(row for row in operation.published_plan['rows'].values() if row['kind'] == 'class')
    class_event = calendar.remote[(operation.published_plan['calendar_id'], class_row['event_id'])]
    # Only the persisted provider ID identifies this class.
    class_event.pop('iCalUID')
    class_event.pop('extendedProperties')
    class_event['description'] = ''
    at_class = NOW.replace(day=24, hour=10, minute=30)
    free = at_class + timedelta(minutes=10)
    calendar.calendars['personal'] = 'Личное'
    calendar.remote[('personal', class_row['event_id'])] = {
        'id': class_row['event_id'], 'start': {'dateTime': at_class.isoformat()},
        'end': {'dateTime': free.isoformat()},
    }
    calendar.remote[('personal', 'transparent')] = {
        'id': 'transparent', 'transparency': 'transparent', 'start': {'dateTime': at_class.isoformat()},
        'end': {'dateTime': (free + timedelta(hours=1)).isoformat()},
    }
    app._personal_calendar_busy_until = Mock(wraps=app._personal_calendar_busy_until)
    send = sender()
    queue_notice(app, 'Проверка расписания')
    tick_at(app, at_class, send)
    tick_at(app, at_class + timedelta(seconds=30), send)
    assert not messages(send, 'Проверка расписания')
    assert app._personal_calendar_busy_until.call_count == 1
    tick_at(app, free, send)
    assert len(messages(send, 'Проверка расписания')) == 1
    tick_at(app, free + timedelta(seconds=30), send)
    assert app._personal_calendar_busy_until.call_count == 2


def test_weekly_overview_and_source_notice_share_busy_gate(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app)
    sunday = NOW.replace(day=27, hour=19)
    calendar.calendars['personal'] = 'Личное'
    calendar.remote[('personal', 'appointment')] = {
        'id': 'appointment', 'start': {'dateTime': sunday.isoformat()},
        'end': {'dateTime': (sunday + timedelta(minutes=30)).isoformat()},
    }
    queue_notice(app, 'Проверка расписания')
    send = sender()
    tick_at(app, sunday, send)
    assert not messages(send, 'Итоги недели')
    assert not messages(send, 'Проверка расписания')
    assert app.learning._state().get('source_notice')
    calendar.list_visible_calendars = Mock(wraps=calendar.list_visible_calendars)
    tick_at(app, sunday + timedelta(minutes=30), send)
    assert calendar.list_visible_calendars.call_count == 1
    assert len(messages(send, 'Итоги недели')) == len(messages(send, 'Проверка расписания')) == 1
    tick_at(app, sunday + timedelta(minutes=31), send)
    assert len(messages(send, 'Итоги недели')) == 1
    assert calendar.list_visible_calendars.call_count == 1


def test_sunday_overview_waits_until_tuesday_across_restart(tmp_path):
    app, calendar, _, factory = setup(tmp_path)
    set_hours(app)
    sunday = NOW.replace(day=27, hour=19)
    tuesday = sunday + timedelta(days=2)
    calendar.calendars['personal'] = 'Личное'
    calendar.remote[('personal', 'appointment')] = {
        'id': 'appointment', 'start': {'dateTime': sunday.isoformat()},
        'end': {'dateTime': tuesday.isoformat()},
    }
    send = sender()
    tick_at(app, sunday, send)
    assert not messages(send, 'Итоги недели')
    restarted = factory(tmp_path, '101', calendar)
    tick_at(restarted, tuesday - timedelta(seconds=30), send)
    assert not messages(send, 'Итоги недели')
    tick_at(restarted, tuesday, send)
    assert len(messages(send, 'Итоги недели · 21.09–27.09.2026')) == 1
    tick_at(restarted, tuesday + timedelta(seconds=30), send)
    assert len(messages(send, 'Итоги недели')) == 1


def test_explicit_all_day_busy_uses_its_calendar_timezone(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app)
    local_evening = NOW.replace(hour=20)
    calendar.list_visible_calendars = lambda: [{'id': 'personal', 'timeZone': 'UTC'}]
    calendar.remote[('personal', 'all-day')] = {
        'id': 'all-day', 'transparency': 'opaque',
        'start': {'date': '2026-09-22'}, 'end': {'date': '2026-09-23'},
    }
    # Set Monday through Friday sleep to a later time than the UTC day boundary.
    app.profile.save(replace(app.profile.load(), sleep_start='08:00', sleep_end='09:00'))
    queue_notice(app, 'Проверка расписания')
    send = sender()
    tick_at(app, local_evening, send)
    assert not messages(send, 'Проверка расписания')
    tick_at(app, local_evening.replace(day=23, hour=7), send)
    assert len(messages(send, 'Проверка расписания')) == 1


def test_unknown_busy_is_retried_but_missing_oauth_does_not_suppress(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app)
    queue_notice(app, 'Проверка расписания')
    send = sender()
    app._personal_calendar_busy_until = Mock(wraps=app._personal_calendar_busy_until)
    calendar.read_failure = True
    tick_at(app, NOW, send)
    tick_at(app, NOW + timedelta(seconds=30), send)
    assert not messages(send, 'Проверка расписания')
    assert app._personal_calendar_busy_until.call_count == 1
    calendar.token_path = str(tmp_path / 'no-token.json')
    tick_at(app, NOW + timedelta(minutes=1), send)
    assert app._personal_calendar_busy_until.call_count == 2
    assert len(messages(send, 'Проверка расписания')) == 1


def test_source_notice_waits_for_confirmed_sender_receipt(tmp_path):
    app, _, _, _ = setup(tmp_path)
    set_hours(app)
    queue_notice(app, 'Проверка расписания')
    unconfirmed = Mock(return_value=None)
    tick_at(app, NOW, unconfirmed)
    assert app.learning._state().get('source_notice')
    send = sender()
    tick_at(app, NOW + timedelta(seconds=30), send)
    assert len(messages(send, 'Проверка расписания')) == 1
    assert not app.learning._state().get('source_notice')


def test_transient_preview_failure_crosses_hour_and_is_throttled_on_restart(tmp_path):
    app, calendar, content, factory = setup(tmp_path)
    set_hours(app, 12)
    move(content)
    app._preview_permitted = Mock(side_effect=UniversityScheduleFetchError('synthetic secret'))
    send = sender()
    late = NOW.replace(hour=12, minute=58)
    writes = list(calendar.writes)
    tick_at(app, late, send)
    assert len(messages(send, NOTICE_TEXT)) == 1
    assert calendar.writes == writes
    assert 'synthetic secret' not in repr(app.learning._state())
    assert RuntimeSchedule(app.directory / 'runtime_schedule.json', (12,)).due_hours(late) == [12]

    restarted = factory(tmp_path, '101', calendar)
    restarted._preview_permitted = Mock(wraps=restarted._preview_permitted)
    tick_at(restarted, late + timedelta(minutes=2), send)
    restarted._preview_permitted.assert_not_called()
    tick_at(restarted, late + timedelta(minutes=5), send)
    assert restarted._preview_permitted.call_count == 1
    assert len(messages(send, 'Расписание изменилось')) == 1
    tick_at(restarted, late + timedelta(minutes=15), send)
    assert restarted._preview_permitted.call_count == 1
    assert len(messages(send, 'Расписание изменилось')) == 1


def test_stable_conflict_completes_current_slot(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app, 12)
    previous_pending = ('manual', NOW + timedelta(days=1), 'plan-update')
    app.pending = previous_pending
    app.updates.sync_source_cancellations = Mock(side_effect=PlanConflict('Ручное изменение сохранено.'))
    send = sender()
    slot = NOW.replace(hour=12)
    writes = list(calendar.writes)
    tick_at(app, slot, send)
    tick_at(app, slot + timedelta(minutes=10), send)
    assert app.pending is previous_pending
    assert app.updates.sync_source_cancellations.call_count == 1
    assert len(messages(send, NOTICE_TEXT)) == 1
    assert calendar.writes == writes


def test_unlisted_calendar_probe_failure_keeps_slot_due(tmp_path, monkeypatch):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app, 12)
    calendar.calendar_is_accessible = Mock(side_effect=TimeoutError)
    current = NOW.replace(hour=12)
    send = sender()
    # A saved calendar missing from the availability read still needs its own probe.
    with monkeypatch.context() as scoped:
        scoped.setattr(calendar, 'list_visible_calendars', lambda: [])
        tick_at(app, current, send)
    assert RuntimeSchedule(app.directory / 'runtime_schedule.json', (12,)).due_hours(current) == [12]
    assert app.learning._state()['source_update_incidents'][0]['diagnostic'] == 'TimeoutError'
    assert calendar.calendar_is_accessible.call_count == 1
    tick_at(app, current + timedelta(minutes=5), send)
    assert calendar.calendar_is_accessible.call_count == 1
    assert RuntimeSchedule(app.directory / 'runtime_schedule.json', (12,)).due_hours(current) == []


def test_transient_apply_failure_keeps_operation_and_recovers(tmp_path):
    app, calendar, content, factory = setup(tmp_path)
    set_hours(app, 12)
    move(content)
    calendar.fail_update = True
    before = list(calendar.writes)
    send = sender()
    late = NOW.replace(hour=12, minute=58)
    tick_at(app, late, send)
    operation = next(iter(app.operations.load_all().values()))
    assert operation.pending_plan_update and operation.projection_pending
    assert calendar.writes == before
    assert len(messages(send, NOTICE_TEXT)) == 1

    calendar.fail_update = False
    restarted = factory(tmp_path, '101', calendar)
    free = late + timedelta(minutes=5)
    tick_at(restarted, free, send)
    writes = list(calendar.writes)
    assert len(writes) > len(before)
    assert not restarted.operations.load(operation.id).pending_plan_update
    assert len(messages(send, 'Расписание изменилось')) == 1
    tick_at(restarted, free + timedelta(minutes=10), send)
    assert len(messages(send, 'Расписание изменилось')) == 1
    assert calendar.writes == writes


def test_repeated_outage_expands_durable_retry_delay(tmp_path):
    app, calendar, _, factory = setup(tmp_path)
    set_hours(app, 12)
    app.updates.sync_source_cancellations = Mock(side_effect=TimeoutError)
    send = sender()
    start = NOW.replace(hour=12)
    tick_at(app, start, send)
    tick_at(app, start + timedelta(minutes=5), send)
    assert app.updates.sync_source_cancellations.call_count == 2
    restarted = factory(tmp_path, '101', calendar)
    restarted.updates.sync_source_cancellations = Mock(side_effect=TimeoutError)
    tick_at(restarted, start + timedelta(minutes=10), send)
    restarted.updates.sync_source_cancellations.assert_not_called()
    tick_at(restarted, start + timedelta(minutes=15), send)
    tick_at(restarted, start + timedelta(minutes=34), send)
    assert restarted.updates.sync_source_cancellations.call_count == 1
    assert len(messages(send, NOTICE_TEXT)) == 1


def test_manual_confirmation_notice_does_not_apply_or_replace_open_button(tmp_path):
    app, calendar, _, _ = setup(tmp_path)
    set_hours(app, 12)
    app.updates.sync_source_cancellations = Mock()
    previous_pending = ('manual', NOW + timedelta(days=1), 'replacement-review')
    app.pending = previous_pending

    def preview(*, background):
        assert background
        assert app.pending is None
        app.pending = ('background', NOW + timedelta(days=1), 'plan-update',
                       {'tpu_moves': ['class'], 'rows': {'class': {}}})
        return app.reply('Изменилось время пары', [[{'text': 'Подтвердить'}]])

    app.preview = preview
    send = sender()
    writes = list(calendar.writes)
    tick_at(app, NOW.replace(hour=12), send)
    assert len(messages(send, REVIEW_NOTICE_TEXT)) == 1
    assert calendar.writes == writes
    assert app.pending is previous_pending


def test_cancellation_report_survives_followup_preview_failure(tmp_path):
    app, calendar, content, factory = deletion_setup(tmp_path)
    set_hours(app, 12)
    content['ics'] = BOTH.replace(b'UID:pilot-lecture', b'UID:pilot-lecture\r\nSTATUS:CANCELLED')
    app._preview_permitted = Mock(side_effect=UniversityScheduleFetchError('synthetic failure'))
    send = sender()
    current = NOW.replace(hour=12)
    tick_at(app, current, send)
    assert len(messages(send, 'Расписание изменилось')) == 1
    assert 'Отменено' in messages(send, 'Расписание изменилось')[0]
    writes = list(calendar.writes)
    restarted = factory(tmp_path)
    tick_at(restarted, current + timedelta(minutes=5), send)
    assert sum('Отменено' in message for message in messages(send, 'Расписание изменилось')) == 1
    assert calendar.writes[:len(writes)] == writes
    deletions = [entry for entry in writes if entry[0] == 'delete']
    assert deletions and [entry for entry in calendar.writes if entry[0] == 'delete'] == deletions
