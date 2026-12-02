from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from models import PersonalEventState, PersonalUniversityEvent
from services.adaptive_preparation_service import (
    AdaptivePreparationService, CalendarRoute, DraftPlanSyncService,
    DraftCalendarProjector, DraftOperation, DraftPreparationBlock,
    PreparationPlacementCache, UserPlanningProfile, _PreparationBusyConstraint, calendar_route_for,
)
from services.draft_operation_store import DraftOperationStore
from services.weekly_plan_service import CommitmentType, FixedCommitment
from planning_engine import PlanningItem, PlanningItemType, Schedule, TimeSlot
from unittest.mock import Mock

import pytest


def personal_event(session_type='practical'):
    start = datetime(2026, 9, 10, 12)
    return PersonalUniversityEvent(
        id='event-1', title='ОС (ПР)', description='', start_time=start,
        end_time=start + timedelta(hours=1), university_event_uid='source-1',
        state=PersonalEventState.CONFIRMED,
        metadata={'session_type': session_type},
    )


def test_preparation_busy_constraint_preserves_open_boundaries():
    beginning = datetime(2026, 9, 1, 10, tzinfo=timezone.utc)

    def at(minutes):
        return beginning + timedelta(minutes=minutes)

    constraint = _PreparationBusyConstraint(((at(20), at(25)), (at(0), at(40)),
                                             (at(50), at(53)), (at(40), at(45))))
    item = PlanningItem('candidate', 'Preparation', '', PlanningItemType.PREPARATION_BLOCK)
    schedule = Schedule()

    assert constraint.evaluate(item, TimeSlot(at(-5), at(0)), schedule) == 0.0
    assert constraint.evaluate(item, TimeSlot(at(25), at(30)), schedule) == float('-inf')
    assert constraint.evaluate(item, TimeSlot(at(40), at(45)), schedule) == float('-inf')
    assert constraint.evaluate(item, TimeSlot(at(45), at(50)), schedule) == 0.0
    assert constraint.evaluate(item, TimeSlot(at(51), at(54)), schedule) == float('-inf')
    item.flexible = False
    assert constraint.evaluate(item, TimeSlot(at(51), at(54)), schedule) == 0.0


@pytest.mark.parametrize('season', ('spring', 'fall'))
def test_preparation_busy_constraint_preserves_datetime_comparisons_across_dst(season):
    new_york = ZoneInfo('America/New_York')
    if season == 'spring':
        def wall(hour, minute):
            return datetime(2026, 3, 8, hour, minute, tzinfo=new_york)

        local = wall(1, 15), wall(2, 15)
        busy_utc = tuple(value.astimezone(timezone.utc) for value in local)
        overlap = wall(3, 0), wall(3, 15)
        free = wall(3, 15), wall(3, 30)
    else:
        def wall(hour, minute, fold=0):
            return datetime(2026, 11, 1, hour, minute, tzinfo=new_york, fold=fold)

        local = wall(0, 0), wall(1, 0, fold=1)
        busy_utc = (datetime(2026, 11, 1, 4, 15, tzinfo=timezone.utc),
                    datetime(2026, 11, 1, 5, 15, tzinfo=timezone.utc))
        overlap = wall(1, 0), wall(1, 15)
        free = wall(1, 0, fold=1), wall(1, 15, fold=1)

    constraint = _PreparationBusyConstraint((local, busy_utc))
    item = PlanningItem('candidate', 'Preparation', '', PlanningItemType.PREPARATION_BLOCK)
    schedule = Schedule()
    for zone in (new_york, timezone.utc):
        assert constraint.evaluate(
            item, TimeSlot(*(value.astimezone(zone) for value in overlap)), schedule,
        ) == float('-inf')
        assert constraint.evaluate(
            item, TimeSlot(*(value.astimezone(zone) for value in free)), schedule,
        ) == 0.0


def test_saturday_preference_is_found_from_a_weekday():
    planner = AdaptivePreparationService()
    assert planner._preferred_start(
        datetime(2026, 9, 4, 12), datetime(2026, 9, 7, 6), 60,
    ) == datetime(2026, 9, 5, 10)


def test_saturday_preference_never_rounds_into_the_past():
    planner = AdaptivePreparationService()
    assert planner._preferred_start(
        datetime(2026, 9, 5, 10, 0, 30), datetime(2026, 9, 7, 6), 60,
    ) == datetime(2026, 9, 5, 10, 5)


def test_draft_uses_weekly_0600_window_and_user_durations():
    event = personal_event()
    draft = AdaptivePreparationService(UserPlanningProfile()).build_draft(
        [event], now=datetime(2026, 9, 1),
    )

    assert draft.blocks[0].minutes == 60
    assert datetime(2026, 9, 3, 6) <= draft.blocks[0].start
    assert draft.blocks[0].end <= datetime(2026, 9, 10, 6)
    assert draft.blocks[0].start.minute % 5 == 0


def test_placement_cache_tracks_an_off_minute_grid_boundary(monkeypatch):
    planner = AdaptivePreparationService()
    cache = PreparationPlacementCache()
    place_items = Mock(wraps=planner._place_items)
    monkeypatch.setattr(planner, '_place_items', place_items)
    event = personal_event()
    event.start_time = datetime(2026, 9, 14, 12)
    event.end_time = event.start_time + timedelta(hours=1)
    boundary = datetime(2026, 9, 8, 9, 0, 10)
    commitment = FixedCommitment('busy', 'Meeting', boundary - timedelta(minutes=45), boundary)
    tick = timedelta(microseconds=1)

    def build(now, placement_cache=cache):
        return planner.build_draft([event], now=now, fixed_commitments=[commitment],
                                   placement_cache=placement_cache)

    before = build(boundary - tick)
    assert build(boundary).blocks == before.blocks
    assert place_items.call_count == 1
    after = build(boundary + tick)
    assert place_items.call_count == 2
    uncached = build(boundary + tick, placement_cache=None)
    assert after.blocks == uncached.blocks and after.no_slot_reasons == uncached.no_slot_reasons


def test_accepted_duration_targets_one_eligible_occurrence():
    selected = personal_event()
    unrelated = personal_event()
    unrelated.id = 'event-2'
    unrelated.start_time += timedelta(days=1)
    unrelated.end_time += timedelta(days=1)
    disabled = personal_event('lab')
    disabled.id = 'event-3'
    excluded = personal_event('lecture')
    excluded.id = 'event-4'
    excluded.metadata['auto_preparation'] = False
    planner = AdaptivePreparationService(
        UserPlanningProfile(practical_minutes=50, lab_minutes=0),
        preparation_minutes={selected.id: 80, disabled.id: 30, excluded.id: 30},
    )

    draft = planner.build_draft(
        [selected, unrelated, disabled, excluded], now=datetime(2026, 9, 1),
    )

    assert {block.source_event_id: block.minutes for block in draft.blocks} == {
        selected.id: 80, unrelated.id: 50,
    }
    for block in draft.blocks:
        assert block.end - block.start == timedelta(minutes=block.minutes)


@pytest.mark.parametrize('requested, expected', [(9, 60), (121, 60), ('80', 60), (90, 70)])
def test_accepted_duration_respects_bounds(requested, expected):
    event = personal_event()
    planner = AdaptivePreparationService(
        UserPlanningProfile(max_single_block_minutes=70),
        preparation_minutes={event.id: requested},
    )

    draft = planner.build_draft([event], now=datetime(2026, 9, 1))

    assert draft.blocks[0].minutes == expected


def test_same_course_sessions_on_one_date_have_separate_requirements():
    lecture = personal_event('lecture')
    lecture.metadata['course'] = 'Операционные системы'
    practical = personal_event('practical')
    practical.id = 'event-2'
    practical.title = 'ОС (ПР)'
    practical.start_time = datetime(2026, 9, 10, 14)
    practical.end_time = datetime(2026, 9, 10, 15)
    practical.metadata['course'] = 'Операционные системы'

    draft = AdaptivePreparationService().build_draft(
        [lecture, practical], now=datetime(2026, 9, 1),
    )

    assert len(draft.blocks) == 2
    assert sorted(block.minutes for block in draft.blocks) == [60, 60]
    assert any('к ЛК' in block.title for block in draft.blocks)
    assert any('к ПР' in block.title for block in draft.blocks)
    assert len({block.source_event_id for block in draft.blocks}) == 2


def test_future_lesson_after_the_academic_day_anchor_reports_no_slot():
    event = personal_event()
    event.start_time = datetime(2026, 9, 10, 12)
    event.end_time = datetime(2026, 9, 10, 13)
    service = AdaptivePreparationService()

    expired = service.build_draft([event], now=datetime(2026, 9, 10, 6))

    assert expired.blocks == []
    assert expired.no_slot_reasons[event.id] == 'допустимое окно подготовки уже прошло'
    assert any('подготовка не создана' in text for text in expired.explanations)


def test_study_preparation_id_does_not_change_with_conflict_status():
    start = datetime(2026, 9, 10, 10)
    assert AdaptivePreparationService._block_id('event', start, start + timedelta(minutes=20)) == (
        AdaptivePreparationService._block_id(
            'event', start, start + timedelta(minutes=20), manual_conflict=True,
        )
    )


def test_projection_does_not_treat_string_false_as_manual_conflict():
    start = datetime(2026, 9, 12, 10)
    block = DraftPreparationBlock('prep', 'source', 'Подготовка', start,
                                  start + timedelta(minutes=20), 20, 'reason',
                                  manual_conflict='false')
    event = DraftCalendarProjector._event_data(block, DraftOperation('operation', [block]))

    assert 'Manual conflict: true' not in event.description
    assert 'Конфликт — перенести вручную' not in event.summary


def test_past_university_lesson_does_not_create_a_manual_conflict_marker():
    event = personal_event()
    event.start_time = datetime(2026, 9, 10, 12)
    event.end_time = datetime(2026, 9, 10, 13)

    draft = AdaptivePreparationService().build_draft([event], now=datetime(2026, 9, 10, 13))

    assert not draft.blocks
    assert draft.no_slot_reasons[event.id] == 'допустимое окно подготовки уже прошло'


def test_too_short_remaining_time_does_not_create_a_post_lesson_conflict_marker():
    event = personal_event()
    event.start_time = datetime(2026, 9, 10, 10)
    event.end_time = datetime(2026, 9, 10, 11)

    draft = AdaptivePreparationService().build_draft([event], now=datetime(2026, 9, 10, 9, 30))

    assert draft.blocks == []
    assert draft.no_slot_reasons[event.id] == 'допустимое окно подготовки уже прошло'
    assert any('подготовка не создана' in explanation for explanation in draft.explanations)


def test_draft_covers_the_full_following_calendar_week_only():
    this_week = personal_event()
    this_week.start_time = datetime(2026, 9, 13, 12)
    this_week.end_time = datetime(2026, 9, 13, 13)
    next_after_horizon = personal_event()
    next_after_horizon.id = 'event-after-horizon'
    next_after_horizon.start_time = datetime(2026, 9, 14, 12)
    next_after_horizon.end_time = datetime(2026, 9, 14, 13)

    draft = AdaptivePreparationService().build_draft(
        [this_week, next_after_horizon], now=datetime(2026, 9, 2, 10),
    )

    assert len(draft.blocks) == 1
    assert datetime(2026, 9, 6, 6) <= draft.blocks[0].start
    assert draft.blocks[0].end <= datetime(2026, 9, 13, 6)


def test_excluded_or_cancelled_events_do_not_create_preparation():
    event = personal_event()
    event.state = PersonalEventState.CANCELLED

    assert not AdaptivePreparationService().build_draft([event]).blocks


def test_draft_transaction_confirms_and_rolls_back_idempotently():
    draft = AdaptivePreparationService().build_draft(
        [personal_event()], now=datetime(2026, 9, 1),
    )
    sync = DraftPlanSyncService()
    sync.stage(draft)
    assert sync.current_blocks
    sync.confirm(draft.id)
    assert sync.current_blocks[draft.blocks[0].id].status == 'confirmed'
    sync.rollback(draft.id)
    assert not sync.current_blocks
    assert sync.rollback(draft.id).status == 'rolled_back'


def test_calendar_routing_keeps_study_work_personal_and_sleep_separate():
    assert calendar_route_for('lab') == (CalendarRoute.STUDY, 'ЛБ')
    assert calendar_route_for('preparation') == (CalendarRoute.STUDY, 'PREPARATION')
    assert calendar_route_for('reading') == (CalendarRoute.PERSONAL, 'READING')
    assert calendar_route_for('sleep') == (CalendarRoute.SLEEP, 'SLEEP')


def test_calendar_draft_projector_is_idempotent_and_rolls_back_only_owned_event():
    operation = AdaptivePreparationService().build_draft(
        [personal_event()], now=datetime(2026, 9, 1),
    )
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'work'
    adapter.event_exists_by_uid.return_value = None
    adapter._insert_event.return_value = 'google-draft'
    block = operation.blocks[0]
    adapter.get_event_by_uid.side_effect = [None, {
        'id': 'google-draft',
        'description': f'AI Calendar Block: {block.id}\nStatus: draft',
        'start': {'dateTime': block.start.isoformat()},
        'end': {'dateTime': block.end.isoformat()},
        'extendedProperties': {'private': {
            'personal_os_block_id': block.id,
            'personal_os_operation_id': operation.id,
        }},
    }]
    projector = DraftCalendarProjector(adapter)

    projector.stage(operation)
    projector.rollback(operation)

    assert adapter._insert_event.call_count == 1
    assert adapter._insert_event.call_args.args[1] == 'work'
    adapter._delete_event.assert_called_once_with('work', 'google-draft')


def test_calendar_projector_restores_moved_system_block_without_creating_another():
    old_operation = AdaptivePreparationService().build_draft(
        [personal_event()], now=datetime(2026, 9, 1),
    )
    old_block = old_operation.blocks[0]
    moved = personal_event()
    moved.start_time += timedelta(days=1)
    moved.end_time += timedelta(days=1)
    operation = AdaptivePreparationService().build_draft([moved], now=datetime(2026, 9, 1))
    operation.previous_blocks = [old_block]
    operation.previous_calendar_event_ids = {old_block.id: 'google-old'}
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'work'
    adapter.event_exists_by_uid.return_value = None
    adapter._update_event.return_value = 'google-old'
    adapter.get_event_by_id.return_value = {
        'id': 'google-old',
        'extendedProperties': {'private': {'personal_os_block_id': old_block.id}},
    }
    projected = DraftCalendarProjector._event_data(operation.blocks[0], operation)
    adapter.get_event_by_uid.side_effect = [None, {
        'id': 'google-old', 'summary': projected.summary,
        'description': projected.description,
        'start': {'dateTime': projected.dtstart.isoformat()},
        'end': {'dateTime': projected.dtend.isoformat()},
        'extendedProperties': {'private': {
            'personal_os_block_id': projected.system_block_id,
            'personal_os_operation_id': projected.system_operation_id}},
    }]

    projector = DraftCalendarProjector(adapter)
    projector.stage(operation)
    projector.rollback(operation)

    adapter._insert_event.assert_not_called()
    assert adapter._update_event.call_count == 2
    adapter._delete_event.assert_not_called()


def test_calendar_projector_preserves_manually_moved_owned_block():
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'study'
    adapter.event_exists_by_uid.return_value = 'google-draft'
    start = datetime(2026, 9, 12, 10)
    block = DraftPreparationBlock(
        'prep:manual', 'source', 'Подготовка', start, start + timedelta(minutes=20),
        20, 'draft',
    )
    adapter.get_event_by_uid.return_value = {
        'id': 'google-draft',
        'extendedProperties': {'private': {'personal_os_block_id': block.id}},
        'start': {'dateTime': (start + timedelta(hours=2)).isoformat()},
        'end': {'dateTime': (start + timedelta(hours=2, minutes=20)).isoformat()},
    }
    operation = DraftOperation('operation', [block])
    operation.calendar_event_ids[block.id] = 'google-draft'

    DraftCalendarProjector(adapter).stage(operation)

    assert operation.manual_calendar_overrides[block.id]['start'] == (start + timedelta(hours=2)).isoformat()
    adapter._update_event.assert_not_called()


def test_calendar_projector_does_not_restore_manually_deleted_owned_block():
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'study'
    adapter.event_exists_by_uid.return_value = None
    start = datetime(2026, 9, 12, 10)
    block = DraftPreparationBlock('prep:deleted', 'source', 'Подготовка', start,
                                  start + timedelta(minutes=20), 20, 'draft')
    operation = DraftOperation('operation', [block])
    operation.calendar_event_ids[block.id] = 'google-draft'

    DraftCalendarProjector(adapter).stage(operation)

    assert operation.manually_deleted_block_ids == [block.id]
    adapter._insert_event.assert_not_called()


def test_calendar_projector_captures_manual_actions_with_strict_read():
    adapter = Mock()
    start = datetime(2026, 9, 12, 10)
    moved = DraftPreparationBlock('prep:moved', 'moved', 'Подготовка', start,
                                  start + timedelta(minutes=20), 20, 'draft')
    deleted = DraftPreparationBlock('prep:deleted', 'deleted', 'Подготовка', start,
                                    start + timedelta(minutes=20), 20, 'draft')
    operation = DraftOperation('operation', [moved, deleted], calendar_id='study')
    operation.calendar_event_ids = {moved.id: 'moved-event', deleted.id: 'deleted-event'}
    adapter.get_event_by_id.side_effect = [
        {'id': 'moved-event',
         'extendedProperties': {'private': {'personal_os_block_id': moved.id}},
         'start': {'dateTime': (start + timedelta(hours=1)).isoformat()},
         'end': {'dateTime': (start + timedelta(hours=1, minutes=20)).isoformat()}},
        None,
    ]

    changed = DraftCalendarProjector(adapter).capture_manual_actions(operation)

    assert changed
    assert moved.id in operation.manual_calendar_overrides
    assert operation.manually_deleted_block_ids == [deleted.id]
    assert [call.args[1] for call in adapter.get_event_by_id.call_args_list] == [
        'moved-event', 'deleted-event',
    ]
    assert all(call.kwargs == {'strict': True} for call in adapter.get_event_by_id.call_args_list)
    adapter.get_event_by_uid.assert_not_called()


def test_capture_manual_actions_uses_exact_event_id_when_uid_lookup_fails():
    adapter = Mock()
    start = datetime(2026, 9, 12, 10)
    block = DraftPreparationBlock('prep:exact', 'source', 'Подготовка', start,
                                  start + timedelta(minutes=20), 20, 'draft')
    operation = DraftOperation('operation', [block], calendar_id='study')
    operation.calendar_event_ids[block.id] = 'saved-event'
    adapter.get_event_by_id.return_value = {
        'id': 'saved-event',
        'extendedProperties': {'private': {'personal_os_block_id': block.id}},
        'start': {'dateTime': (start + timedelta(hours=1)).isoformat()},
        'end': {'dateTime': (start + timedelta(hours=1, minutes=20)).isoformat()},
    }
    adapter.get_event_by_uid.side_effect = RuntimeError('should not be called')

    assert DraftCalendarProjector(adapter).capture_manual_actions(operation)
    assert block.id in operation.manual_calendar_overrides
    adapter.get_event_by_id.assert_called_once_with('study', 'saved-event', strict=True)
    adapter.get_event_by_uid.assert_not_called()


def test_capture_manual_actions_read_failure_is_safe_and_does_not_mutate():
    import pytest
    from services.update_all_workflow import UpdateAllBlocked

    class HttpError(Exception):
        def __init__(self, status):
            super().__init__('secret title https://private.example/token')
            self.status_code = status

    for error in (HttpError(401), HttpError(403), HttpError(429), TimeoutError('private timeout')):
        adapter = Mock()
        start = datetime(2026, 9, 12, 10)
        first = DraftPreparationBlock('prep:first', 'one', 'Подготовка', start,
                                     start + timedelta(minutes=20), 20, 'draft')
        second = DraftPreparationBlock('prep:second', 'two', 'Подготовка', start,
                                       start + timedelta(minutes=20), 20, 'draft')
        operation = DraftOperation('operation', [first, second], calendar_id='study')
        operation.calendar_event_ids = {first.id: 'first-event', second.id: 'second-event'}
        moved = {'id': 'first-event',
                 'extendedProperties': {'private': {'personal_os_block_id': first.id}},
                 'start': {'dateTime': (start + timedelta(hours=1)).isoformat()},
                 'end': {'dateTime': (start + timedelta(hours=1, minutes=20)).isoformat()}}
        adapter.get_event_by_id.side_effect = [moved, error]
        checkpoint = Mock()

        with pytest.raises(UpdateAllBlocked) as caught:
            DraftCalendarProjector(adapter).capture_manual_actions(operation, checkpoint)

        message = str(caught.value)
        assert any(part in message for part in ('авторизация', 'доступ запрещён', 'сервис временно', 'соединение'))
        assert 'secret title' not in message and 'private.example' not in message
        assert operation.manual_calendar_overrides == {}
        assert operation.manually_deleted_block_ids == []
        checkpoint.assert_not_called()


def test_capture_manual_actions_rejects_wrong_id_without_classifying_deletion():
    import pytest
    from services.update_all_workflow import UpdateAllBlocked

    adapter = Mock()
    start = datetime(2026, 9, 12, 10)
    block = DraftPreparationBlock('prep:wrong', 'source', 'Подготовка', start,
                                  start + timedelta(minutes=20), 20, 'draft')
    operation = DraftOperation('operation', [block], calendar_id='study')
    operation.calendar_event_ids[block.id] = 'saved-event'
    adapter.get_event_by_id.return_value = {'id': 'different-event'}

    with pytest.raises(UpdateAllBlocked, match='не совпало'):
        DraftCalendarProjector(adapter).capture_manual_actions(operation)
    assert operation.manually_deleted_block_ids == []


def test_duplicate_cleanup_only_selects_system_owned_draft_duplicates():
    operation = AdaptivePreparationService().build_draft(
        [personal_event()], now=datetime(2026, 9, 1),
    )
    operation.calendar_event_ids[operation.blocks[0].id] = 'current-draft'
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'study'
    adapter.list_events_in_calendar.return_value = [
        {
            'id': 'old-draft', 'summary': operation.blocks[0].title + ' [черновик]',
            'updated': '2026-09-01T10:00:00Z',
            'description': 'AI Calendar Block: old\nStatus: draft',
            'extendedProperties': {'private': {'personal_os_block_id': 'old'}},
        },
        {
            'id': 'current-draft', 'summary': operation.blocks[0].title + ' [черновик]',
            'updated': '2026-09-01T11:00:00Z',
            'description': 'AI Calendar Block: current\nStatus: draft',
            'extendedProperties': {'private': {'personal_os_block_id': 'current'}},
        },
        {
            'id': 'user-event', 'summary': operation.blocks[0].title,
            'description': 'личная заметка',
        },
    ]
    adapter.get_event_by_id.side_effect = lambda calendar, event_id, **kwargs: next(
        (event for event in adapter.list_events_in_calendar.return_value
         if event.get('id') == event_id), None)
    projector = DraftCalendarProjector(adapter)

    assert projector.duplicate_draft_event_ids(operation) == ['old-draft']
    assert projector.delete_duplicate_drafts(operation) == 1
    adapter._delete_event.assert_called_once_with('study', 'old-draft', strict=True)


def test_reset_selects_only_system_owned_drafts_not_confirmed_or_personal_events():
    adapter = Mock()
    adapter._get_or_create_calendar.return_value = 'study'
    adapter.list_events_in_calendar.return_value = [
        {'id': 'draft', 'description': 'AI Calendar Block: p\nStatus: draft',
         'extendedProperties': {'private': {'personal_os_block_id': 'p'}}},
        {'id': 'confirmed', 'description': 'AI Calendar Block: p\nStatus: confirmed'},
        {'id': 'personal', 'description': 'личная встреча'},
    ]
    adapter.get_event_by_id.side_effect = lambda calendar, event_id, **kwargs: next(
        (event for event in adapter.list_events_in_calendar.return_value
         if event.get('id') == event_id), None)
    projector = DraftCalendarProjector(adapter)

    assert projector.delete_all_system_drafts() == 1
    adapter._delete_event.assert_called_once_with('study', 'draft', strict=True)


def test_operation_store_persists_version_hash_snapshot_and_calendar_ids(tmp_path):
    operation = AdaptivePreparationService().build_draft(
        [personal_event()], now=datetime(2026, 9, 1),
    )
    operation.calendar_id = 'work'
    operation.calendar_event_ids[operation.blocks[0].id] = 'google-draft'
    operation.created_calendar_block_ids.append(operation.blocks[0].id)
    operation.manual_calendar_overrides[operation.blocks[0].id] = {
        'start': '2026-09-02T10:00:00', 'end': '2026-09-02T10:20:00',
    }
    operation.manually_deleted_block_ids.append('prep:deleted')
    store = DraftOperationStore(tmp_path / 'user-1' / 'drafts.json')

    store.save(operation)
    restored = store.load(operation.id)

    assert restored.version == 1
    assert restored.content_hash == operation.content_hash
    assert restored.blocks == operation.blocks
    assert restored.calendar_event_ids == operation.calendar_event_ids
    assert restored.manual_calendar_overrides == operation.manual_calendar_overrides
    assert restored.manually_deleted_block_ids == operation.manually_deleted_block_ids


def test_planning_engine_places_one_block_around_sleep_and_fixed_commitments():
    event = personal_event()
    event.start_time = datetime(2026, 9, 10, 12)
    event.end_time = datetime(2026, 9, 10, 13)
    sleep = FixedCommitment(
        id='sleep', title='Сон', start=datetime(2026, 9, 8, 22),
        end=datetime(2026, 9, 9, 7), commitment_type=CommitmentType.SLEEP,
    )
    recovery = FixedCommitment(
        id='recovery', title='Восстановление', start=datetime(2026, 9, 8, 18),
        end=datetime(2026, 9, 8, 20), commitment_type=CommitmentType.RECOVERY,
    )

    draft = AdaptivePreparationService().build_draft(
        [event], now=datetime(2026, 9, 8, 8),
        fixed_commitments=[sleep, recovery],
    )

    assert len(draft.blocks) == 1
    block = draft.blocks[0]
    window_start = datetime(2026, 9, 3, 6)
    window_end = datetime(2026, 9, 10, 6)
    assert block.start >= window_start
    assert block.end <= window_end
    assert block.end <= recovery.start or block.start >= recovery.end
    assert block.end <= sleep.start or block.start >= sleep.end


def test_university_day_reserves_commute_both_ways_and_recovery_once():
    service = AdaptivePreparationService()
    first = personal_event('lecture')
    first.id = 'first'
    first.start_time = datetime(2026, 9, 10, 10)
    first.end_time = datetime(2026, 9, 10, 11)
    second = personal_event('lab')
    second.id = 'second'
    second.start_time = datetime(2026, 9, 10, 14)
    second.end_time = datetime(2026, 9, 10, 16)

    commitments = service._university_commitments(
        [first, second], datetime(2026, 9, 9), datetime(2026, 9, 11),
    )
    spans = {commitment.title: (commitment.start, commitment.end) for commitment in commitments}

    assert spans['Дорога в университет'] == (
        datetime(2026, 9, 10, 9), datetime(2026, 9, 10, 10),
    )
    assert spans['Дорога из университета'] == (
        datetime(2026, 9, 10, 16), datetime(2026, 9, 10, 17),
    )
    assert spans['Восстановление после университета'] == (
        datetime(2026, 9, 10, 17), datetime(2026, 9, 10, 18),
    )
    assert spans['Университетский день'] == (
        datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 16),
    )
    assert len([item for item in commitments if item.commitment_type == CommitmentType.UNIVERSITY]) == 1


def test_final_invariant_rejects_a_preparation_in_a_gap_between_classes():
    first = personal_event('lecture')
    first.start_time = datetime(2026, 9, 10, 10)
    first.end_time = datetime(2026, 9, 10, 11)
    last = personal_event('lab')
    last.id = 'last'
    last.start_time = datetime(2026, 9, 10, 15)
    last.end_time = datetime(2026, 9, 10, 16)

    assert AdaptivePreparationService._overlaps_university_day(
        datetime(2026, 9, 10, 12), datetime(2026, 9, 10, 13), [first, last],
    )
    assert not AdaptivePreparationService._overlaps_university_day(
        datetime(2026, 9, 10, 16), datetime(2026, 9, 10, 17), [first, last],
    )


def test_non_attended_tpu_class_still_reserves_the_whole_university_day():
    """Attendance controls requirements, never availability on campus."""
    first = personal_event('lecture')
    first.state = PersonalEventState.EXPECTED
    first.start_time = datetime(2026, 9, 10, 10)
    first.end_time = datetime(2026, 9, 10, 11)
    last = personal_event('lab')
    last.id = 'excluded-lab'
    last.state = PersonalEventState.EXPECTED
    last.start_time = datetime(2026, 9, 10, 15)
    last.end_time = datetime(2026, 9, 10, 16)

    commitments = AdaptivePreparationService()._university_commitments(
        [first, last], datetime(2026, 9, 9), datetime(2026, 9, 11),
    )
    campus_day = next(item for item in commitments if item.title == 'Университетский день')

    assert (campus_day.start, campus_day.end) == (
        datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 16),
    )
    assert AdaptivePreparationService._overlaps_university_day(
        datetime(2026, 9, 10, 12), datetime(2026, 9, 10, 13), [first, last],
    )


def test_higher_priority_lab_displaces_project_task_with_an_explanation():
    event = personal_event('lab')
    event.start_time = datetime(2026, 9, 10, 12)
    event.end_time = datetime(2026, 9, 10, 13)
    now = datetime(2026, 9, 8, 18)
    deadline = datetime(2026, 9, 10, 6)
    # Only one hour remains available in the near-term part of the window.
    fixed = FixedCommitment(
        id='busy', title='Fixed', start=now + timedelta(hours=1), end=deadline,
    )
    project = PlanningItem(
        id='project', title='Проектный дедлайн', description='',
        item_type=PlanningItemType.PROJECT_TASK, duration_minutes=60,
        earliest_start=now, latest_end=deadline, priority=1,
    )

    draft = AdaptivePreparationService().build_draft(
        [event], now=now, fixed_commitments=[fixed], flexible_items=[project],
    )

    assert len(draft.blocks) == 1
    assert any('Проектный дедлайн' in reason and 'перенесено' in reason
               for reason in draft.explanations)


def test_timezone_aware_ics_events_and_naive_sleep_share_one_planning_timeline():
    event = personal_event()
    event.start_time = datetime(2026, 9, 10, 12, tzinfo=timezone.utc)
    event.end_time = datetime(2026, 9, 10, 13, tzinfo=timezone.utc)
    sleep = FixedCommitment(
        id='sleep', title='Сон', start=datetime(2026, 9, 8, 23),
        end=datetime(2026, 9, 9, 7), commitment_type=CommitmentType.SLEEP,
    )

    draft = AdaptivePreparationService().build_draft(
        [event], now=datetime(2026, 9, 8, 8), fixed_commitments=[sleep],
    )

    assert draft.blocks
    assert draft.blocks[0].start.tzinfo is not None


def test_preparation_blocks_keep_a_fifteen_minute_break():
    first = personal_event('practical')
    first.start_time = datetime(2026, 9, 9, 12)
    first.end_time = datetime(2026, 9, 9, 13)
    second = personal_event('lab')
    second.id = 'event-2'
    second.start_time = datetime(2026, 9, 9, 14)
    second.end_time = datetime(2026, 9, 9, 15)

    draft = AdaptivePreparationService().build_draft(
        [first, second], now=datetime(2026, 9, 2, 10),
    )

    blocks = sorted(draft.blocks, key=lambda block: block.start)
    assert len(blocks) == 2
    assert blocks[1].start - blocks[0].end >= timedelta(minutes=15)


def test_sunday_accepts_only_urgent_preparation_after_ten():
    monday = personal_event('practical')
    monday.start_time = datetime(2026, 9, 7, 12)
    monday.end_time = datetime(2026, 9, 7, 13)
    later = personal_event('practical')
    later.id = 'later'
    later.start_time = datetime(2026, 9, 9, 12)
    later.end_time = datetime(2026, 9, 9, 13)

    draft = AdaptivePreparationService().build_draft(
        [monday, later], now=datetime(2026, 9, 6, 9),
    )

    monday_block = next(block for block in draft.blocks if block.source_event_id == 'event-1')
    assert monday_block.start.weekday() != 6 or monday_block.start.hour >= 10


def test_full_window_sleep_does_not_create_a_late_conflict_pileup():
    from dataclasses import replace

    now = datetime(2026, 9, 9, 21, 10)
    events = [replace(personal_event('lecture'), id=f'lecture-{index}') for index in range(3)]
    sleep = FixedCommitment('profile-night', 'Сон и вечерний ритуал',
                            now.replace(minute=30), datetime(2026, 9, 10, 7), CommitmentType.SLEEP)
    operation = AdaptivePreparationService().build_draft(events, now=now, fixed_commitments=[sleep])
    assert len(operation.blocks) == 0
    assert len(operation.no_slot_reasons) == 3
    assert all(not block.manual_conflict for block in operation.blocks)
    assert sum('подготовка не создана' in text for text in operation.explanations) == 3


def test_explicit_sleep_replaces_default_bedtime_without_mutating_supplied_engine():
    from planning_engine import PlanningEngine, TimeWindowConstraint, FixedCommitmentConstraint, SleepConstraint

    engine = PlanningEngine(constraints=[TimeWindowConstraint(), FixedCommitmentConstraint(), SleepConstraint()],
                            num_candidates=1, strategy_weights={'greedy': 1.0})
    original = list(engine.constraints)
    now = datetime(2026, 9, 9, 22)
    sleep = FixedCommitment('profile-night', 'Сон', now.replace(minute=20),
                            datetime(2026, 9, 10, 7), CommitmentType.SLEEP)
    operation = AdaptivePreparationService().build_draft(
        [personal_event('lecture')], now=now, fixed_commitments=[sleep], planning_engine=engine)
    assert len(operation.blocks) == 0
    assert len(operation.no_slot_reasons) == 1
    assert engine.constraints == original


def test_placement_cache_tracks_sleep_mode_outside_the_placement_window():
    planner = AdaptivePreparationService()
    cache = PreparationPlacementCache()
    event = personal_event()
    now = event.start_time.replace(hour=4, minute=45)
    sleep_start = now.replace(hour=23, minute=0)
    later_sleep = FixedCommitment('later-sleep', 'Сон', sleep_start,
                                  sleep_start + timedelta(hours=7), CommitmentType.SLEEP)

    default_sleep = planner.build_draft([event], now=now, placement_cache=cache)
    assert not default_sleep.blocks

    fresh = planner.build_draft([event], now=now, fixed_commitments=[later_sleep])
    placed, = fresh.blocks
    assert placed.end <= event.start_time.replace(hour=6)
    cached = planner.build_draft([event], now=now, fixed_commitments=[later_sleep], placement_cache=cache)
    assert cached.blocks == fresh.blocks
    assert cached.no_slot_reasons == fresh.no_slot_reasons

    restored = planner.build_draft([event], now=now, placement_cache=cache)
    assert restored.blocks == default_sleep.blocks
    assert restored.no_slot_reasons == default_sleep.no_slot_reasons


def _fragmented_evening_case(*, end_hour=21, end_minute=30, centered=True):
    """Two 60-minute requirements share a 165-minute legal evening window."""
    from planning_engine import PlanningEngine

    now = datetime(2026, 10, 27, 18)
    events = []
    for identity, course, session_type, hour, minute in [
        ('law', 'Основы права', 'practical', 12, 40),
        ('business', 'Бизнес-инжиниринг', 'lecture', 10, 25),
    ]:
        start = datetime(2026, 10, 28, hour, minute)
        events.append(PersonalUniversityEvent(
            id=identity, title=course, description='', start_time=start,
            end_time=start + timedelta(hours=1), university_event_uid=identity,
            state=PersonalEventState.CONFIRMED,
            metadata={'session_type': session_type, 'course': course},
        ))
    fixed = [
        FixedCommitment('personal-busy', 'Личная занятость', now,
                        now.replace(hour=18, minute=45)),
        FixedCommitment('sleep', 'Сон', now.replace(hour=end_hour, minute=end_minute),
                        datetime(2026, 10, 28, 6), CommitmentType.SLEEP),
    ]
    # A finite soft preference can center the first block at 19:55 and split a
    # sufficient window. Hard constraints are the real engine's full defaults.
    center = now.replace(hour=19, minute=55)
    def preference(item, slot, schedule):
        return -abs((slot.start - center).total_seconds()) / 60 if centered else 0.0
    engine = PlanningEngine(scoring_functions=[preference], num_candidates=1,
                            strategy_weights={'greedy': 1.0})
    return now, events, fixed, engine


def _record_preparation_schedules(monkeypatch):
    from planning_engine import PlanningEngine

    calls = []
    original = PlanningEngine.schedule_items
    def record(engine, items, *args, **kwargs):
        schedule = original(engine, items, *args, **kwargs)
        calls.append((list(items), list(engine.constraints), schedule))
        return schedule
    monkeypatch.setattr(PlanningEngine, 'schedule_items', record)
    return calls


def _scheduled_ids(schedule):
    return {slot.scheduled_item_id for slot in schedule.slots if slot.scheduled_item_id}


@pytest.mark.parametrize('break_minutes', [15, 30])
def test_one_early_packing_fallback_fits_both_preparations_with_configured_pause(monkeypatch, break_minutes):
    from planning_engine import PreparationBreakConstraint

    calls = _record_preparation_schedules(monkeypatch)
    now, events, fixed, engine = _fragmented_evening_case()
    planner = AdaptivePreparationService(UserPlanningProfile(preparation_break_minutes=break_minutes))
    operation = planner.build_draft(events, now=now, fixed_commitments=fixed, planning_engine=engine)
    assert len(calls) == 2
    baseline, packed = calls[0][2], calls[1][2]
    assert len([item for item in baseline.unscheduled_items if item.metadata.get('is_preparation')]) == 1
    assert _scheduled_ids(baseline) <= _scheduled_ids(packed)
    assert [item.id for item in calls[0][0]] == [item.id for item in calls[1][0]]
    assert [type(constraint) for constraint in calls[1][1]][:-1] == [type(constraint) for constraint in calls[0][1]]
    for _, constraints, _ in calls:
        assert next(c for c in constraints if isinstance(c, PreparationBreakConstraint)).break_minutes == break_minutes
    assert next(c for c in engine.constraints if isinstance(c, PreparationBreakConstraint)).break_minutes == 15
    blocks = sorted(operation.blocks, key=lambda block: block.start)
    assert len(blocks) == 2 and operation.no_slot_reasons == {}
    assert blocks[0].start == datetime(2026, 10, 27, 18, 45)
    assert blocks[0].end == datetime(2026, 10, 27, 19, 45)
    assert blocks[1].start == blocks[0].end + timedelta(minutes=break_minutes)
    assert all(block.minutes == 60 and block.end - block.start == timedelta(minutes=60) for block in blocks)
    assert all(block.end <= datetime(2026, 10, 27, 21, 30) for block in blocks)
    assert all(block.end <= commitment.start or block.start >= commitment.end
               for block in blocks for commitment in fixed)
    assert all(not block.manual_conflict for block in blocks)
    # Repeated calculation has stable owned block identities and times.
    repeated = planner.build_draft(events, now=now, fixed_commitments=fixed, planning_engine=engine)
    assert repeated.blocks == operation.blocks


@pytest.mark.parametrize('break_minutes', [15, 0])
def test_complete_preparation_baseline_never_runs_packing_fallback(monkeypatch, break_minutes):
    from planning_engine import PreparationBreakConstraint

    calls = _record_preparation_schedules(monkeypatch)
    now, events, fixed, engine = _fragmented_evening_case(centered=False)
    operation = AdaptivePreparationService(UserPlanningProfile(preparation_break_minutes=break_minutes)).build_draft(
        events, now=now, fixed_commitments=fixed, planning_engine=engine)
    assert len(operation.blocks) == 2
    assert len(calls) == 1
    assert next(c for c in calls[0][1] if isinstance(c, PreparationBreakConstraint)).break_minutes == break_minutes
    blocks = sorted(operation.blocks, key=lambda block: block.start)
    assert blocks[1].start - blocks[0].end == timedelta(minutes=break_minutes)


def test_insufficient_window_stays_partial_and_keeps_baseline_on_tie(monkeypatch):
    calls = _record_preparation_schedules(monkeypatch)
    now, events, fixed, engine = _fragmented_evening_case(end_hour=20, end_minute=45)
    operation = AdaptivePreparationService().build_draft(
        events, now=now, fixed_commitments=fixed, planning_engine=engine)
    assert len(calls) == 2
    assert len(operation.blocks) == 1
    assert set(operation.no_slot_reasons) == {'business'}
    assert 'нужно 60 мин' in operation.no_slot_reasons['business']
    assert 'самый длинный промежуток' in operation.no_slot_reasons['business']
    assert '06:00' in operation.no_slot_reasons['business']
    baseline_slots = [slot for slot in calls[0][2].slots if slot.scheduled_item_id.startswith('draft-preparation:')]
    assert operation.blocks[0].start == min(slot.start for slot in baseline_slots)
    assert operation.blocks[0].end == max(slot.end for slot in baseline_slots)
    assert not operation.blocks[0].manual_conflict


def test_packing_cannot_gain_preparation_by_dropping_previously_scheduled_other_work(monkeypatch):
    calls = _record_preparation_schedules(monkeypatch)
    now, events, fixed, engine = _fragmented_evening_case()
    project = PlanningItem(
        id='project', title='Сохранённый проектный слот', description='',
        item_type=PlanningItemType.PROJECT_TASK, duration_minutes=30,
        earliest_start=now.replace(hour=18, minute=45),
        latest_end=now.replace(hour=19, minute=45), priority=1,
    )
    operation = AdaptivePreparationService().build_draft(
        events, now=now, fixed_commitments=fixed, planning_engine=engine, flexible_items=[project])
    assert len(calls) == 2
    assert 'project' in _scheduled_ids(calls[0][2])
    assert 'project' not in _scheduled_ids(calls[1][2])
    assert len(operation.blocks) == 1
    assert set(operation.no_slot_reasons) == {'business'}
    assert not any('Сохранённый проектный слот' in reason and 'перенесено' in reason
                   for reason in operation.explanations)
