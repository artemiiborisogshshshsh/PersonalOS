from dataclasses import replace
from datetime import datetime
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from models import PersonalEventState, UniversityEventStatus
from services.attendance_preferences import AttendancePreferenceStore
from services.preview_timing import measure_preview, record_stage
from services.published_plan_updates import PublishedPlanUpdates
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_closed_beta_runtime import ICS, application, onboard


@pytest.mark.parametrize('observation', ['unchanged', 'changed_rows', 'changed_preferences', 'ready', 'failure'])
def test_preview_snapshot_candidate_requires_verified_rows_and_unchanged_local_state(
    tmp_path, monkeypatch, caplog, observation,
):
    app = application(tmp_path)
    onboard(app)
    app._source_only_inputs()
    state = app.source.state_store.load(app.account.id)
    source = state.sources[state.active_source_id]
    verified_rows = app._source_events(source)
    before = app.snapshot.path.read_bytes()
    prepare = Mock(wraps=app.snapshot.prepare_reconciliation)
    save_candidate = Mock(wraps=app.snapshot.save_reconciliation)
    reconcile = Mock(wraps=app.snapshot.reconcile)
    monkeypatch.setattr(app.snapshot, 'prepare_reconciliation', prepare)
    monkeypatch.setattr(app.snapshot, 'save_reconciliation', save_candidate)
    monkeypatch.setattr(app.snapshot, 'reconcile', reconcile)

    def observe(selected_source):
        record_stage('tpu_fetch_wait', 0)
        assert selected_source == source
        assert app.snapshot.path.read_bytes() == before
        if observation == 'ready':
            prepare.assert_not_called()
        else:
            prepare.assert_called_once()
        save_candidate.assert_not_called()
        reconcile.assert_not_called()
        if observation == 'failure':
            raise UniversityScheduleFetchError('Fixture export unavailable')
        if observation == 'changed_rows':
            return [replace(verified_rows[0], location='Another classroom')]
        if observation == 'changed_preferences':
            prefs = AttendancePreferenceStore.load(app.directory / 'attendance_preferences.json')
            next(iter(prefs.subjects.values())).lectures = False
            prefs.save()
        return verified_rows

    monkeypatch.setattr(app, '_source_events', observe)
    prefetched = source, SimpleNamespace(is_pending=lambda: observation != 'ready')
    caplog.set_level(logging.INFO, logger='services.preview_timing')
    command = {'message': {'text': '/update_schedule'}}
    if observation == 'failure':
        with pytest.raises(UniversityScheduleFetchError, match='Fixture export unavailable'), measure_preview(command):
            app._source_only_inputs(tpu_prefetch=prefetched)
        assert app.snapshot.path.read_bytes() == before
        save_candidate.assert_not_called()
        reconcile.assert_not_called()
        assert 'snapshot_accepted=0' in caplog.text
        return

    with measure_preview(command):
        _, _, events, _, _ = app._source_only_inputs(tpu_prefetch=prefetched)
    if observation == 'unchanged':
        save_candidate.assert_called_once()
        reconcile.assert_not_called()
        assert app.snapshot.path.read_bytes() == before
        assert 'snapshot_accepted=1' in caplog.text
    else:
        save_candidate.assert_not_called()
        reconcile.assert_called_once()
        assert 'snapshot_accepted=0' in caplog.text
        if observation == 'changed_rows':
            assert events[0].location == 'Another classroom'
        elif observation == 'changed_preferences':
            assert events[0].metadata['attendance_choice'] is False


@pytest.mark.parametrize('change', ['cancelled', 'missing'])
def test_fresh_change_records_history_only_after_observation(tmp_path, monkeypatch, change):
    extra = ('BEGIN:VEVENT\r\nUID:another-class\r\nDTSTART:20260925T030000Z\r\n'
             'DTEND:20260925T043000Z\r\nSUMMARY:Программирование (ЛК)\r\nEND:VEVENT\r\n').encode()
    app = application(tmp_path, content={'ics': ICS.replace(b'END:VCALENDAR', extra + b'END:VCALENDAR')})
    app.updates = PublishedPlanUpdates(app)
    onboard(app)
    app._source_only_inputs()
    state = app.source.state_store.load(app.account.id)
    source = state.sources[state.active_source_id]
    original_rows = app._source_events(source)
    target = original_rows[0]
    original = next(event for event in app.snapshot.personal_events() if event.university_event_uid == target.uid)
    rows = (original_rows[1:] if change == 'missing' else
            [replace(target, status=UniversityEventStatus.CANCELLED), *original_rows[1:]])
    save_candidate = Mock(wraps=app.snapshot.save_reconciliation)
    monkeypatch.setattr(app.snapshot, 'save_reconciliation', save_candidate)

    def observe(_):
        nonlocal observed_after
        assert app.snapshot.path.read_bytes() == before
        observed_after = datetime.now()
        return rows

    def reconcile():
        return app._source_only_inputs(allow_source_review=True, allow_replacement_review=True,
                                       tpu_prefetch=(source, SimpleNamespace(is_pending=lambda: True)))

    monkeypatch.setattr(app, '_source_events', observe)
    before = app.snapshot.path.read_bytes()
    observed_after = None
    reconcile()
    event = next(event for event in app.snapshot.personal_events() if event.id == original.id)
    expected = PersonalEventState.POSSIBLY_CANCELLED if change == 'missing' else PersonalEventState.CANCELLED
    assert event.state == expected
    assert datetime.fromisoformat(event.metadata['schedule_change_history'][-1]['processed_at']) >= observed_after

    before = app.snapshot.path.read_bytes()
    if change == 'missing':
        rows = original_rows
    reconcile()
    event = next(event for event in app.snapshot.personal_events() if event.id == original.id)
    if change == 'missing':
        assert event.state == original.state
        assert event.metadata.get('missing_sync_count') is None
    else:
        assert event.state == PersonalEventState.CANCELLED
        assert datetime.fromisoformat(event.metadata['schedule_change_history'][-1]['processed_at']) >= observed_after
    save_candidate.assert_not_called()
