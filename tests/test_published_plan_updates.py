"""Versioned publication updates, temporary state and synthetic providers only."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.adaptive_preparation_service import AdaptivePreparationService, DraftOperation
from services.calendar_availability_service import CalendarBusyEvent
from services.closed_beta_runtime import ClosedBetaApplication, PilotSource
from services.invited_beta_runtime import InvitedBot
from services.draft_operation_store import DraftOperationStore
from services.user_state_backup import UserStateBackupService
from tests.test_closed_beta_runtime import Calendar, ICS, NOW, onboard, confirmation
from tests.test_invited_beta import envelope


class ProcessCrash(BaseException):
    pass


class UpdateCalendar(Calendar):
    def __init__(self):
        super().__init__()
        self.crash_after_write = False
        self.fail_update = False
        self.concurrent_edit = False
        self.update_count = 0

    def _insert_event(self, event, calendar_id, **kwargs):
        identifier = super()._insert_event(event, calendar_id, **kwargs)
        self.remote[(calendar_id, identifier)].update(location=getattr(event, 'location', ''), etag='v1')
        return identifier

    def _update_event(self, calendar_id, event_id, data, *, strict=False, expected_etag=None):
        assert strict and expected_etag
        old = self.remote[(calendar_id, event_id)]
        if self.concurrent_edit:
            self.concurrent_edit = False
            old['summary'] = 'User edit during apply'
            old['etag'] = 'user-edit'
        if old['etag'] != expected_etag:
            raise ValueError('synthetic precondition failed')
        if self.fail_update:
            raise ValueError('synthetic provider failure')
        self.update_count += 1
        self.writes.append(('update', data.uid))
        old.update(summary=data.summary, description=data.description, location=data.location,
                   iCalUID=data.uid, start={'dateTime': data.dtstart.isoformat()},
                   end={'dateTime': data.dtend.isoformat()}, etag=f'updated-{self.update_count}',
                   extendedProperties={'private': {'personal_os_block_id': data.system_block_id,
                       'personal_os_operation_id': data.system_operation_id,
                       'personal_os_source_event_id': data.system_source_event_id}})
        if self.crash_after_write:
            self.crash_after_write = False
            raise ProcessCrash()
        return event_id


def setup(tmp_path, *, ics=ICS):
    calendar = UpdateCalendar()
    content = {'ics': ics}
    def fetch(url, path, **kwargs):
        if content.get('fail'):
            raise ValueError('synthetic secret source')
        path.write_bytes(content['ics'])
    factory = partial(ClosedBetaApplication, enable_plan_updates=True, now=lambda: NOW,
                      source_factory=lambda store: PilotSource(store, fetcher=fetch))
    app = factory(tmp_path, '101', calendar)
    onboard(app)
    result = app.handle_callback('101', confirmation(app.handle_text('101', '/weekly_preview')))
    assert 'опубликован' in result['text'], result
    operation = next(iter(app.operations.load_all().values()))
    assert operation.published_plan
    return app, calendar, content, factory


def move(content):
    content['ics'] = ICS.replace(b'030000Z', b'040000Z').replace(b'043000Z', b'053000Z')


def test_auto_preparation_off_keeps_new_class_without_adding_a_block(tmp_path):
    from services.attendance_preferences import AttendancePreferenceStore

    app, calendar, content, _ = setup(tmp_path)
    preferences = AttendancePreferenceStore.load(app.directory / 'attendance_preferences.json')
    preferences.subjects['ОС'].auto_preparation = False
    preferences.save()
    new_class = ICS.split(b'BEGIN:VEVENT')[1].split(b'END:VEVENT')[0]
    content['ics'] = ICS.replace(b'END:VCALENDAR', b'BEGIN:VEVENT' + new_class.replace(
        b'pilot-lecture', b'other-lecture').replace(b'20260924', b'20260925') + b'END:VEVENT\r\nEND:VCALENDAR')
    before = list(calendar.writes)
    original = next(iter(app.operations.load_all().values()))
    preview = app.handle_text('101', '/update_schedule')
    assert '+ Добавить: ОС (ЛК)' in preview['text']
    assert '+ Добавить: Подготовка:' not in preview['text']
    assert calendar.writes == before
    assert 'обновлён' in app.handle_callback('101', confirmation(preview))['text']
    after = app.operations.load(original.id)
    assert {block.id for block in after.blocks} == {block.id for block in original.blocks}
    assert [action for action, _ in calendar.writes[len(before):]] == ['insert']


def test_confirmed_move_preview_repeat_and_version(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    writes = list(calendar.writes)
    old_ids = set(calendar.remote)
    move(content)
    preview = app.handle_text('101', '/update_all')
    assert 'v1 → v2' in preview['text'] and '10:00' in preview['text'] and '11:00' in preview['text']
    assert 'Удалений: 0' in preview['text']
    assert calendar.writes == writes
    assert not next(iter(app.operations.load_all().values())).pending_plan_update
    token = confirmation(preview)
    assert 'v2 обновлён' in app.handle_callback('101', token)['text']
    assert set(calendar.remote) == old_ids
    assert calendar.update_count > 0
    writes = list(calendar.writes)
    assert 'устарело' in app.handle_callback('101', token)['text']
    assert 'Изменений и повторных записей нет' in app.handle_text('101', '/update_all')['text']
    assert calendar.writes == writes
    assert next(iter(app.operations.load_all().values())).version == 2


def test_addition_is_previewed_and_inserted_once(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    added = ICS.split(b'BEGIN:VEVENT')[1].split(b'END:VEVENT')[0]
    added = b'BEGIN:VEVENT' + added.replace(b'pilot-lecture', b'pilot-new').replace(b'20260924', b'20260925') + b'END:VEVENT\r\n'
    content['ics'] = ICS.replace(b'END:VCALENDAR', added + b'END:VCALENDAR')
    before = list(calendar.writes)
    preview = app.handle_text('101', '/weekly_preview')
    assert '+ Добавить:' in preview['text'], preview
    assert calendar.writes == before
    assert 'обновлён' in app.handle_callback('101', confirmation(preview))['text']
    uids = [row['iCalUID'] for row in calendar.remote.values()]
    assert len(uids) == len(set(uids))
    assert len(uids) == 4


@pytest.mark.parametrize('failure', ['source', 'calendar', 'stale', 'manual_move', 'manual_delete', 'manual_title', 'etag_race'])
def test_apply_preflight_and_conditional_write_preserve_user_changes(tmp_path, failure):
    app, calendar, content, _ = setup(tmp_path)
    move(content)
    token = confirmation(app.handle_text('101', '/weekly_preview'))
    before = list(calendar.writes)
    event = next(iter(calendar.remote.values()))
    if failure == 'source':
        content['fail'] = True
    elif failure == 'calendar':
        calendar.read_failure = True
    elif failure == 'stale':
        content['ics'] = content['ics'].replace(b'040000Z', b'050000Z').replace(b'053000Z', b'063000Z')
    elif failure == 'manual_move':
        event['start']['dateTime'] = '2026-09-24T19:00:00+07:00'
    elif failure == 'manual_delete':
        calendar.remote.pop(next(iter(calendar.remote)))
    elif failure == 'manual_title':
        event['summary'] = 'My title'
    else:
        calendar.concurrent_edit = True
    result = app.handle_callback('101', token)
    assert 'обновлён и проверен' not in result['text']
    assert calendar.writes == before
    assert 'secret' not in result['text']


def test_crash_after_remote_write_restore_and_resume_without_duplicate(tmp_path):
    app, calendar, content, factory = setup(tmp_path / 'state')
    move(content)
    preview = app.handle_text('101', '/weekly_preview')
    calendar.crash_after_write = True
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', confirmation(preview))
    assert calendar.update_count == 1
    operation = next(iter(app.operations.load_all().values()))
    assert operation.pending_plan_update and operation.projection_pending
    archive = tmp_path / 'synthetic.zip'
    UserStateBackupService(app.root).backup(app.account.id, archive)
    restored_root = tmp_path / 'restored'
    UserStateBackupService(restored_root).restore(app.account.id, archive)
    restarted = factory(restored_root, '101', calendar)
    assert 'устарело' in restarted.handle_callback('101', confirmation(preview))['text']
    continuation = restarted.handle_text('101', '/weekly_preview')
    assert 'продолжение частичной записи' in continuation['text'], continuation
    assert 'обновлён' in restarted.handle_callback('101', confirmation(continuation))['text']
    classes = [row for row in calendar.writes if row == ('update', 'personal-university:pilot-lecture')]
    assert len(classes) == 1
    writes = list(calendar.writes)
    restarted.handle_text('101', '/weekly_preview')
    assert calendar.writes == writes


def test_missing_source_never_proposes_or_performs_delete(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    # A valid different snapshot leaves the original missing/ambiguous.
    content['ics'] = ICS.replace(b'pilot-lecture', b'unrelated').replace(b'20260924', b'20260926').replace(b'SUMMARY:', b'SUMMARY:New ')
    before = deepcopy(calendar.remote)
    for _ in range(3):
        assert not app.handle_text('101', '/weekly_preview')['buttons']
    assert calendar.remote == before


def test_legacy_publication_without_baseline_is_not_migrated(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    serialized = DraftOperationStore._serialize(operation)
    serialized.pop('published_plan')
    serialized.pop('pending_plan_update')
    restored = DraftOperationStore._deserialize(serialized)
    assert restored.published_plan == {} and restored.pending_plan_update == {}
    app.operations.save(restored)
    before = list(calendar.writes)
    move(content)
    result = app.handle_text('101', '/weekly_preview')
    assert 'миграции нет' in result['text']
    assert not result['buttons'] and calendar.writes == before


def test_invited_transport_foreign_and_revoked_update_confirmation(tmp_path):
    app, calendar, content, factory = setup(tmp_path / 'initial')
    bot = InvitedBot('synthetic', tmp_path / 'beta', lambda chat: calendar,
                     lambda root, chat, adapter: app if chat == '101' else factory(root, chat, UpdateCalendar()))
    bot.invites.set_access('101', True)
    bot.invites.set_access('202', True)
    move(content)
    preview = bot.process_update(envelope(1, text='/weekly_preview'))
    token = confirmation(preview)
    before = list(calendar.writes)
    bot.process_update(envelope(2, '202', data=token))
    bot.invites.set_access('101', False)
    assert bot.process_update(envelope(3, data=token)) is None
    assert calendar.writes == before


@pytest.mark.parametrize('delete_after_crash', [False, True])
def test_ambiguous_insert_resume_never_recreates_manual_deletion(tmp_path, delete_after_crash):
    app, calendar, content, factory = setup(tmp_path)
    addition = ICS.split(b'BEGIN:VEVENT')[1].split(b'END:VEVENT')[0]
    addition = b'BEGIN:VEVENT' + addition.replace(b'pilot-lecture', b'pilot-new').replace(b'20260924', b'20260925') + b'END:VEVENT\r\n'
    content['ics'] = ICS.replace(b'END:VCALENDAR', addition + b'END:VCALENDAR')
    preview = app.handle_text('101', '/weekly_preview')
    original = calendar._insert_event
    inserted = []
    def crash(data, calendar_id, **kwargs):
        identifier = original(data, calendar_id, **kwargs)
        inserted.append((calendar_id, identifier))
        raise ProcessCrash()
    calendar._insert_event = crash
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', confirmation(preview))
    calendar._insert_event = original
    if delete_after_crash:
        calendar.remote.pop(inserted[0])
    writes = list(calendar.writes)
    restarted = factory(tmp_path, '101', calendar)
    next_preview = restarted.handle_text('101', '/weekly_preview')
    if delete_after_crash:
        assert 'неоднозначен' in next_preview['text']
        assert not next_preview['buttons']
        assert calendar.writes == writes
    else:
        assert 'обновлён' in restarted.handle_callback('101', confirmation(next_preview))['text']
        uids = [row['iCalUID'] for row in calendar.remote.values()]
        assert len(uids) == len(set(uids)) == 4


def test_missing_etag_and_changed_identity_fail_before_writes(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    move(content)
    first = next(iter(calendar.remote.values()))
    first.pop('etag')
    writes = list(calendar.writes)
    result = app.handle_text('101', '/weekly_preview')
    assert not result['buttons']
    assert 'версию события' in result['text']
    assert calendar.writes == writes


def test_stale_expired_cancelled_and_restarted_update_buttons(tmp_path):
    from datetime import timedelta
    app, calendar, content, factory = setup(tmp_path)
    move(content)
    before = list(calendar.writes)
    token = confirmation(app.handle_text('101', '/weekly_preview'))
    app.now = lambda: NOW + timedelta(minutes=11)
    assert 'устарело' in app.handle_callback('101', token)['text']
    app.now = lambda: NOW
    token = confirmation(app.handle_text('101', '/weekly_preview'))
    app.handle_callback('101', 'pilot:cancel')
    assert 'устарело' in app.handle_callback('101', token)['text']
    token = confirmation(app.handle_text('101', '/weekly_preview'))
    restarted = factory(tmp_path, '101', calendar)
    assert 'устарело' in restarted.handle_callback('101', token)['text']
    assert calendar.writes == before


def crash_then_change_source(tmp_path):
    app, calendar, content, factory = setup(tmp_path)
    move(content)
    token = confirmation(app.handle_text('101', '/weekly_preview'))
    calendar.crash_after_write = True
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', token)
    content['ics'] = content['ics'].replace(b'040000Z', b'050000Z').replace(b'053000Z', b'063000Z')
    restarted = factory(tmp_path, '101', calendar)
    return restarted, calendar, content


def test_unavailable_calendar_recalculates_dates_and_free_time_without_receipts(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from services.calendar_availability_service import CalendarBusyEvent

    app, calendar, _ = crash_then_change_source(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    saved = deepcopy(DraftOperationStore._serialize(operation))
    writes = list(calendar.writes)
    settings, now, events, _, _ = app._source_only_inputs(allow_source_review=True, allow_replacement_review=True)
    calendar.read_failure = True
    render = Mock(wraps=app.plan_ui.render)
    monkeypatch.setattr(app.plan_ui, 'render', render)
    app.updates.preview_unavailable_calendar(operation, settings, now, events, [])
    initial, = render.call_args.args[0].blocks
    busy = CalendarBusyEvent('distinct-id', 'Personal University Schedule', initial.id,
                             'Личное дело', initial.start, initial.end)
    response = app.updates.preview_unavailable_calendar(operation, settings, now, events, [busy])
    updated, = render.call_args.args[0].blocks
    assert updated.end <= busy.start or updated.start >= busy.end
    assert 'Пары: 1 · Подготовки: 1' in response['text']
    assert 'Какие события успели записаться, проверить пока нельзя' in response['text']
    callback = next(button['callback_data'] for row in response['buttons'] for button in row
                    if button['text'] == 'План по датам')
    details = app.handle_callback('101', callback)['text']
    assert '24.09.2026' in details and '12:00–13:30' in details and 'Подготовка' in details
    assert 'pilot:apply:' not in str(response['buttons']) and app.pending is None
    assert saved['pending_plan_update'] and DraftOperationStore._serialize(app.operations.load(operation.id)) == saved
    assert calendar.writes == writes


def test_unavailable_calendar_keeps_individual_moves_deletions_and_attendance(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from models import PersonalEventState

    app, _, _, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    settings, now, (event,), _, _ = app._source_only_inputs()
    rows = operation.published_plan['rows']
    block, = operation.blocks
    decisions = operation.published_plan.setdefault('manual_resolutions', {})
    for uid, start, end in [(event.id, event.start_time, event.end_time), (block.id, block.start, block.end)]:
        row = deepcopy(rows[uid])
        row['data'].update(dtstart=(start + timedelta(hours=2)).isoformat(), dtend=(end + timedelta(hours=2)).isoformat())
        decisions[uid] = {'kind': 'moved', 'row': row}
    decisions['archived'] = {'kind': 'deleted'}
    extras = [replace(event, id='archived'), replace(event, id='cancelled', state=PersonalEventState.CANCELLED),
              replace(event, id='uncertain', state=PersonalEventState.POSSIBLY_CANCELLED),
              replace(event, id='missing', state=PersonalEventState.NEEDS_REVIEW),
              replace(event, id='skipped', metadata={**event.metadata, 'attendance_choice': False})]
    render = Mock(wraps=app.plan_ui.render)
    monkeypatch.setattr(app.plan_ui, 'render', render)
    app.updates.preview_unavailable_calendar(operation, settings, now, [event, *extras], [])
    candidate, selected = render.call_args.args
    moved_class, = selected
    moved_prep, = candidate.blocks
    assert (moved_class.id, moved_class.start_time) == (event.id, event.start_time + timedelta(hours=2))
    assert (moved_prep.id, moved_prep.start) == (block.id, block.start + timedelta(hours=2))
    decisions[block.id] = {'kind': 'deleted'}
    operation.blocks.clear()
    app.updates.preview_unavailable_calendar(operation, settings, now, [event, *extras], [])
    assert not render.call_args.args[0].blocks


def replacement_proposal(app, calendar):
    operation = next(iter(app.operations.load_all().values()))
    settings, now, events, signature, _ = app._source_only_inputs(allow_source_review=True, allow_replacement_review=True)
    card = app.updates.preview_unavailable_calendar(operation, settings, now, events, [], signature=signature)
    assert card['buttons'][0][0]['text'] == 'Создать новый календарь'
    return app.pending


def test_replacement_placement_reuse_tracks_planning_inputs_and_clock(tmp_path, monkeypatch):
    app, calendar, _, _ = setup(tmp_path)
    settings, now, (event,), signature, _ = app._source_only_inputs()
    now += timedelta(seconds=17)
    calendar.calendars['replacement'] = 'Учёба'
    operation = DraftOperation(id='replacement', blocks=[], published_plan={
        'calendar_id': 'replacement', 'replacement_needs_publication': True, 'rows': {},
    })
    place_items = Mock(wraps=AdaptivePreparationService._place_items)
    monkeypatch.setattr(AdaptivePreparationService, '_place_items', staticmethod(place_items))

    def build(when=now, *, current_event=event, profile=settings, busy=(), current_operation=operation):
        return app.updates.build(current_operation, profile, when, [current_event], signature, busy)

    first = build()
    prep_id, = set(first['rows']) - {event.id}
    assert build(now + timedelta(seconds=1)) == first
    assert place_items.call_count == 1

    lesson, = app.learning.store.lessons()
    app.learning.store.add_material(lesson['id'], text='Новая заметка', kind='note')
    with_note = build()
    assert 'Новая заметка' in with_note['rows'][prep_id]['data']['description']
    assert place_items.call_count == 1

    shifted_clock = now.replace(minute=5, second=0)
    after_clock = build(shifted_clock)
    assert place_items.call_count == 2
    assert build(shifted_clock) == after_clock
    assert place_items.call_count == 2

    candidate, _ = app.updates._personal_calendar_draft(operation, settings, shifted_clock, [event], [])
    expected, = candidate.blocks
    assert after_clock['rows'][expected.id]['data']['dtstart'] == expected.start.isoformat()
    busy = CalendarBusyEvent('work', 'Work', 'meeting', 'Meeting', expected.start, expected.end)
    with_busy = build(shifted_clock, busy=[busy])
    new_prep_id, = set(with_busy['rows']) - {event.id}
    assert new_prep_id != expected.id
    new_prep = with_busy['rows'][new_prep_id]['data']
    assert (datetime.fromisoformat(new_prep['dtend']) <= busy.start
            or datetime.fromisoformat(new_prep['dtstart']) >= busy.end)
    assert place_items.call_count == 4

    shorter = replace(settings, profile=replace(settings.profile, lecture_minutes=30))
    assert build(shifted_clock, profile=shorter, busy=[busy])['operation']['blocks'][0]['minutes'] == 30
    assert place_items.call_count == 5

    tomorrow = timedelta(days=1)
    moved = replace(event, start_time=event.start_time + tomorrow, end_time=event.end_time + tomorrow)
    with_move = build(shifted_clock, current_event=moved, profile=shorter, busy=[busy])
    assert with_move['rows'][event.id]['data']['dtstart'] == moved.start_time.isoformat()
    assert place_items.call_count == 6

    monkeypatch.setattr(app.learning.store, 'future_preparation_minutes', lambda events: {event.id: 45})
    with_estimate = build(shifted_clock, current_event=moved, profile=shorter, busy=[busy])
    assert with_estimate['operation']['blocks'][0]['minutes'] == 45
    assert place_items.call_count == 7

    suppressed = replace(operation, published_plan={**operation.published_plan,
        'replacement_preferences': {'no_preparation': [event.id]},
    })
    assert set(build(current_operation=suppressed)['rows']) == {event.id}

    deadline = event.start_time.replace(hour=6, minute=0) - timedelta(minutes=15)
    expired = build(deadline)
    assert set(expired['rows']) == {event.id}
    assert 'уже прошло' in expired['operation']['no_slot_reasons'][event.id]
    assert build(event.start_time)['rows'] == {}


def test_calendar_replacement_archives_partial_operation_and_publishes_only_after_second_consent(tmp_path, monkeypatch):
    app, calendar, _ = crash_then_change_source(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    old = operation.published_plan['calendar_id']
    del calendar.calendars[old]
    calendar.calendars['lookalike'] = 'Personal University Schedule'
    app.classes.projection_state.put('unrelated', calendar_id='another', event_id='personal')
    saved = DraftOperationStore._serialize(operation)
    prior = deepcopy(app.classes.projection_state.rows)
    original_events = deepcopy(calendar.remote)
    posts = []
    def create(name, marker, *, allow_create, before_create):
        assert allow_create and not posts
        before_create()
        posts.append(marker)
        calendar.calendars['fresh-id'] = name
        return 'fresh-id'
    calendar.create_replacement_calendar = create
    proposal = replacement_proposal(app, calendar)
    assert 'Новый календарь готов' in app.updates.confirm_calendar_replacement(proposal)['text']
    current = app.operations.load(operation.id)
    archive = json.loads((app.directory / 'calendar-replacements.json').read_text())
    record, = archive['records'].values()
    assert record['operation_before'] == saved and record['projections_before'] == prior
    assert record['marker'] == posts[0] and record['new_id'] == 'fresh-id'
    assert saved['pending_plan_update']['attempted'] and not current.pending_plan_update
    assert current.published_plan['calendar_id'] == 'fresh-id' and not current.published_plan['rows']
    assert app.classes.projection_state.rows == {'unrelated': prior['unrelated']}
    assert calendar.remote == original_events
    assert 'изменились' in app.updates.confirm_calendar_replacement(proposal)['text']
    place_items = Mock(wraps=AdaptivePreparationService._place_items)
    monkeypatch.setattr(AdaptivePreparationService, '_place_items', staticmethod(place_items))
    lookup = Mock(wraps=calendar.get_event_by_uid)
    monkeypatch.setattr(calendar, 'get_event_by_uid', lookup)
    preview = app.handle_text('101', '/weekly_preview')
    assert 'Пары: 1 · Подготовки: 1' in preview['text'], preview
    cold_token = confirmation(preview)
    cold_payload = deepcopy(app.pending[3])
    cold_lookups = lookup.call_count
    preview = app.handle_text('101', '/weekly_preview')
    assert confirmation(preview) != cold_token
    assert app.pending[3] == cold_payload
    assert place_items.call_count == 1
    assert lookup.call_count > cold_lookups > 0
    assert not app.operations.load(operation.id).pending_plan_update
    assert calendar.remote == original_events
    response = app.handle_callback('101', confirmation(preview))
    assert 'обновлён и проверен' in response['text'], response
    assert len([1 for key in calendar.remote if key[0] == 'fresh-id']) == 2
    assert all(calendar.remote[key] == value for key, value in original_events.items())
    assert 'replacement_needs_publication' not in app.operations.load(operation.id).published_plan


@pytest.mark.parametrize('changed', ['source', 'journal', 'projections', 'old-returned', 'forbidden'])
def test_calendar_replacement_refuses_stale_or_unproven_absence(tmp_path, changed):
    app, calendar, content = crash_then_change_source(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    old = operation.published_plan['calendar_id']
    del calendar.calendars[old]
    calendar.create_replacement_calendar = lambda *a, **k: pytest.fail('unexpected creation')
    proposal = replacement_proposal(app, calendar)
    if changed == 'source':
        move(content)
    elif changed == 'journal':
        operation.pending_plan_update['attempted'].clear()
        app.operations.save(operation)
    elif changed == 'projections':
        app.classes.projection_state.put('extra', calendar_id='different')
    elif changed == 'old-returned':
        calendar.calendars[old] = 'Renamed'
    else:
        calendar.read_failure = True
    result = app.updates.confirm_calendar_replacement(proposal)
    assert 'Новый календарь готов' not in result['text'] and 'не записаны' in result['text']
    assert not (app.directory / 'calendar-replacements.json').exists()


def test_replacement_recovers_ambiguous_calendar_creation_without_second_insert(tmp_path):
    app, calendar, _, factory = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    del calendar.calendars[operation.published_plan['calendar_id']]
    markers = []
    def create(name, marker, *, allow_create, before_create):
        if not markers:
            assert allow_create
            before_create()
            markers.append(marker)
            calendar.calendars['new'] = name
            raise ProcessCrash()
        assert markers == [marker] and not allow_create
        return 'new'
    calendar.create_replacement_calendar = create
    with pytest.raises(ProcessCrash):
        app.updates.confirm_calendar_replacement(replacement_proposal(app, calendar))
    restarted = factory(tmp_path, '101', calendar)
    assert 'Новый календарь готов' in restarted.updates.confirm_calendar_replacement(replacement_proposal(restarted, calendar))['text']
    assert all(cal != 'new' for cal, _ in calendar.remote)


def test_replacement_allows_new_confirmation_only_after_definitive_insert_rejection(tmp_path):
    from adapters.google_calendar_adapter import CalendarCreationRejected
    from httplib2 import Response

    app, calendar, _, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    del calendar.calendars[operation.published_plan['calendar_id']]
    attempts = []
    def create(name, marker, *, allow_create, before_create):
        assert allow_create
        before_create()
        attempts.append(marker)
        if len(attempts) == 1:
            raise CalendarCreationRejected(Response({'status': '403'}), b'{}')
        calendar.calendars['new'] = name
        return 'new'
    calendar.create_replacement_calendar = create
    first = app.updates.confirm_calendar_replacement(replacement_proposal(app, calendar))
    assert 'Google отклонил' in first['text'] and len(attempts) == 1
    ledger = json.loads((app.directory / 'calendar-replacements.json').read_text())
    assert next(iter(ledger['records'].values()))['creation_requested'] is False
    second = app.updates.confirm_calendar_replacement(replacement_proposal(app, calendar))
    assert 'Новый календарь готов' in second['text'] and attempts == [attempts[0]] * 2
    assert all(cal != 'new' for cal, _ in calendar.remote)


@pytest.mark.parametrize('prep_choice', ['moved', 'deleted', 'orphan'])
def test_replacement_keeps_personal_decisions_after_further_schedule_updates(tmp_path, prep_choice):
    app, calendar, content, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    old = operation.published_plan['calendar_id']
    prep, = operation.blocks
    source, = app._source_only_inputs()[2]
    base = operation.published_plan
    decisions = base.setdefault('manual_resolutions', {})
    start, end = source.start_time + timedelta(hours=3), source.end_time + timedelta(hours=3)
    cls = deepcopy(base['rows'][source.id])
    cls['data'].update(dtstart=start.isoformat(), dtend=end.isoformat())
    decisions[source.id] = {'kind': 'moved', 'row': cls, 'source_identity': {'uid': source.university_event_uid,
        'start': source.start_time.isoformat(), 'end': source.end_time.isoformat()}}
    if prep_choice == 'moved':
        row = deepcopy(base['rows'][prep.id])
        row['data'].update(dtstart=(prep.start + timedelta(minutes=30)).isoformat(), dtend=(prep.end + timedelta(minutes=30)).isoformat())
        decisions[prep.id] = {'kind': 'moved', 'row': row}
    elif prep_choice == 'deleted':
        decisions[prep.id] = {'kind': 'deleted', 'observed': {'by_id': None, 'by_uid': None}}
    else:
        decisions['prep:irreversible-hash'] = {'kind': 'deleted', 'observed': {'by_id': None, 'by_uid': None}}
    app.operations.save(operation)
    old_remote = deepcopy(calendar.remote)
    del calendar.calendars[old]
    def create(name, marker, *, allow_create, before_create):
        before_create()
        calendar.calendars['fresh'] = name
        return 'fresh'
    calendar.create_replacement_calendar = create
    assert 'Новый календарь готов' in app.updates.confirm_calendar_replacement(replacement_proposal(app, calendar))['text']
    preview = app.handle_text('101', '/update_schedule')
    assert 'План по датам' in str(preview['buttons']), preview
    assert '13:00' in str(app.plan_ui.view['details'])
    assert ('отложены до сверки' in preview['text']) == (prep_choice == 'orphan')
    assert 'обновлён и проверен' in app.handle_callback('101', confirmation(preview))['text']
    published = app.operations.load(operation.id)
    moved = published.published_plan['manual_resolutions'][source.id]
    assert moved['row']['event_id'] != cls['event_id'] and moved['source_identity'] == decisions[source.id]['source_identity']
    if prep_choice == 'moved':
        assert published.published_plan['manual_resolutions'][prep.id]['row']['data']['dtstart'] == row['data']['dtstart']
    else:
        assert not published.blocks
    new_class = ICS.split(b'BEGIN:VEVENT')[1].split(b'END:VEVENT')[0].replace(b'pilot-lecture', b'new-class').replace(b'20260924', b'20260926')
    content['ics'] = ICS.replace(b'END:VCALENDAR', b'BEGIN:VEVENT' + new_class + b'END:VEVENT\r\nEND:VCALENDAR')
    more = app.handle_text('101', '/update_schedule')
    assert 'обновлён и проверен' in app.handle_callback('101', confirmation(more))['text'], more
    updated = app.operations.load(operation.id)
    kept = [block for block in updated.blocks if block.source_event_id == source.id]
    if prep_choice == 'moved':
        assert len(kept) == 1 and kept[0].start == prep.start + timedelta(minutes=30)
    else:
        assert not kept
    assert any(block.source_event_id != source.id for block in updated.blocks)
    assert all(calendar.remote[key] == value for key, value in old_remote.items())


def test_changed_source_after_partial_write_keeps_journal_until_explicit_checkpoint(tmp_path):
    restarted, calendar, _ = crash_then_change_source(tmp_path)
    operation = next(iter(restarted.operations.load_all().values()))
    original = DraftOperationStore._serialize(operation)
    before = list(calendar.writes)
    response = restarted.handle_text('101', '/weekly_preview')
    assert 'после частичной записи' in response['text']
    assert response['buttons'][0][0]['text'] == 'Сверить частичную запись'
    assert DraftOperationStore._serialize(restarted.operations.load(operation.id)) == original
    assert calendar.writes == before
    token = confirmation(response)
    result = restarted.handle_callback('101', token)
    assert 'Частичная запись сверена' in result['text'], result
    assert 'устарело' in restarted.handle_callback('101', token)['text']
    checkpoint = restarted.operations.load(operation.id)
    assert not checkpoint.pending_plan_update and not checkpoint.projection_pending
    receipt, = checkpoint.published_plan['recovery_history'].values()
    assert receipt['journal'] == original['pending_plan_update']
    assert calendar.writes == before
    fresh = restarted.handle_text('101', '/update_schedule')
    assert 'Подтвердить обновление' == fresh['buttons'][0][0]['text'], fresh
    assert calendar.writes == before
    assert 'обновлён и проверен' in restarted.handle_callback('101', confirmation(fresh))['text']
    stable_writes = list(calendar.writes)
    assert 'уже опубликован' in restarted.handle_text('101', '/update_schedule')['text']
    assert calendar.writes == stable_writes


@pytest.mark.parametrize('change', ['remote', 'etag', 'source', 'journal'])
def test_partial_checkpoint_revalidates_before_archiving_journal(tmp_path, change):
    app, calendar, content = crash_then_change_source(tmp_path)
    preview = app.handle_text('101', '/weekly_preview')
    token = confirmation(preview)
    operation = next(iter(app.operations.load_all().values()))
    uid = operation.pending_plan_update['attempted'][0]
    if change in {'remote', 'etag'}:
        remote = next(event for event in calendar.remote.values() if event['iCalUID'] == uid)
        remote['summary' if change == 'remote' else 'etag'] = 'Ручная правка'
    elif change == 'source':
        move(content)
    else:
        operation.pending_plan_update['signature'] = 'other journal'
        app.operations.save(operation)
    original = DraftOperationStore._serialize(app.operations.load(operation.id))
    before = list(calendar.writes)
    result = app.handle_callback('101', token)
    assert 'Частичная запись сверена' not in result['text']
    assert DraftOperationStore._serialize(app.operations.load(operation.id)) == original
    assert calendar.writes == before


@pytest.mark.parametrize('stop_at,remove', [(1, False), (2, False), (1, True)])
def test_partial_checkpoint_verifies_inserted_classes_and_preparations(tmp_path, stop_at, remove):
    app, calendar, content, factory = setup(tmp_path)
    new_class = ICS.split(b'BEGIN:VEVENT')[1].split(b'END:VEVENT')[0]
    new_class = new_class.replace(b'pilot-lecture', b'added-class').replace(b'20260924', b'20260925')
    content['ics'] = ICS.replace(b'END:VCALENDAR', b'BEGIN:VEVENT' + new_class + b'END:VEVENT\r\nEND:VCALENDAR')
    preview = app.handle_text('101', '/weekly_preview')
    original_insert = calendar._insert_event
    inserted = []
    def interrupt(data, calendar_id, **kwargs):
        event_id = original_insert(data, calendar_id, **kwargs)
        inserted.append((calendar_id, event_id))
        if len(inserted) == stop_at:
            raise ProcessCrash()
        return event_id
    calendar._insert_event = interrupt
    with pytest.raises(ProcessCrash):
        app.handle_callback('101', confirmation(preview))
    calendar._insert_event = original_insert
    if remove:
        del calendar.remote[inserted[-1]]
    content['ics'] = content['ics'].replace(b'20260924T030000Z', b'20260924T040000Z').replace(
        b'20260924T043000Z', b'20260924T053000Z')
    restarted = factory(tmp_path, '101', calendar)
    original = next(iter(restarted.operations.load_all().values()))
    writes = list(calendar.writes)
    recovery = restarted.handle_text('101', '/update_schedule')
    if remove:
        assert 'неоднозначен' in recovery['text'] and not recovery['buttons']
        assert restarted.operations.load(original.id).pending_plan_update == original.pending_plan_update
    else:
        assert 'Сверить частичную запись' == recovery['buttons'][0][0]['text'], recovery
        saved = restarted.handle_callback('101', confirmation(recovery))
        assert 'Частичная запись сверена' in saved['text'], saved
        checkpoint = restarted.operations.load(original.id)
        saved_rows = checkpoint.published_plan['rows']
        for key in inserted:
            remote = calendar.remote[key]
            uid = remote['iCalUID']
            assert saved_rows[uid]['event_id'] == key[1]
            assert saved_rows[uid]['etag'] == remote['etag']
            if saved_rows[uid]['kind'] == 'preparation':
                assert checkpoint.calendar_event_ids[uid] == key[1]
                assert any(block.id == uid for block in checkpoint.blocks)
        assert checkpoint.published_plan['recovery_history']
    assert calendar.writes == writes


def test_real_entrypoint_onboarding_publish_and_confirmed_update(tmp_path, monkeypatch):
    import os
    import sys
    from scripts import invited_beta_bot
    from tests.test_invited_beta import onboard as onboard_transport
    calendar = UpdateCalendar()
    content = {'ics': ICS}
    monkeypatch.setattr(os, 'environ', {
        'TELEGRAM_BOT_TOKEN': 'synthetic',
        'PERSONAL_OS_BETA_DIR': str(tmp_path / 'beta'),
        'PERSONAL_OS_GOOGLE_DIR': str(tmp_path / 'google'),
    })
    monkeypatch.setattr('adapters.google_calendar_adapter.GoogleCalendarAdapter', lambda config: calendar)
    monkeypatch.setattr(PilotSource, '_read', lambda self, source: content['ics'])
    def run(bot):
        assert bot.process_update(envelope(0))['step'] == 'source'
        application = bot.applications['101'][1]
        assert application.updates is not None
        application.now = lambda: NOW
        onboard_transport(bot)
        assert not calendar.writes
        first = bot.process_update(envelope(101, text='/weekly_preview'))
        assert not calendar.writes
        assert 'опубликован' in bot.process_update(envelope(102, data=confirmation(first)))['text']
        move(content)
        before = list(calendar.writes)
        preview = bot.process_update(envelope(103, text='/update_all'))
        assert 'v1 → v2' in preview['text']
        assert calendar.writes == before
        assert 'v2 обновлён' in bot.process_update(envelope(104, data=confirmation(preview)))['text']
    monkeypatch.setattr(InvitedBot, 'run_forever', run)
    previous = os.umask(0o077)
    try:
        monkeypatch.setattr(sys, 'argv', ['invited_beta_bot', 'invite', '101'])
        assert invited_beta_bot.main() == 0
        monkeypatch.setattr(sys, 'argv', ['invited_beta_bot', 'run'])
        assert invited_beta_bot.main() == 0
    finally:
        os.umask(previous)


def test_guarded_preparation_update_never_falls_back_to_unguarded_adapter(tmp_path):
    app, calendar, content, _ = setup(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    block = operation.blocks[0]
    def unsafe_adapter(calendar_id, event_id, data):
        pytest.fail('An adapter without conditional-write support must not receive an unguarded retry')
    calendar._update_event = unsafe_adapter
    desired = app.projector._event_data(block, operation)
    with pytest.raises(TypeError):
        app.projector._write_verified(operation, block, operation.calendar_id, desired, 'update',
                                      operation.calendar_event_ids[block.id], app.operations.save,
                                      expected_etag='v1')
