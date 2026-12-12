from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import closed_beta_runtime
from services.adaptive_preparation_service import DraftOperation
from services.attendance_preferences import AttendancePreferenceStore
from services.closed_beta_runtime import PilotSource
from services.published_plan_updates import PublishedPlanUpdates
from services.tpu_preview_cache import TpuPreviewCache
from tests.test_closed_beta_runtime import application, confirmation, onboard
from tests.test_cold_ready_plan import classes


@pytest.mark.parametrize(('suppression', 'fresh_count', 'preparation_count', 'speculative'), [
    ('all', 4, 0, False),
    ('all', 5, 1, False),
    ('some', 4, 1, True),
    ('disabled', 4, 0, False),
])
def test_replacement_preview_skips_only_unneeded_speculative_placement(
        tmp_path, monkeypatch, suppression, fresh_count, preparation_count, speculative):
    app = application(tmp_path, content={'ics': classes(4)})
    onboard(app)
    app.updates = PublishedPlanUpdates(app)
    settings, _, saved_events, _, _ = app._source_only_inputs()
    app.adapter.calendars['replacement'] = 'Учёба'
    suppressed = [event.id for event in saved_events if suppression == 'all' or (
        suppression == 'some' and not event.title.startswith('Предмет 0'))]
    if suppression == 'disabled':
        prefs = AttendancePreferenceStore.load(app.directory / 'attendance_preferences.json')
        for preference in prefs.subjects.values():
            preference.auto_preparation = False
        prefs.save()
    app.operations.save(DraftOperation(
        id='replacement', status='confirmed', blocks=[], content_hash='previous-plan', calendar_id='replacement',
        published_plan={'calendar_id': 'replacement', 'replacement_needs_publication': True, 'rows': {},
                        'replacement_preferences': {'no_preparation': suppressed,
                                                    'unresolved_preparations': ['prep:historical']}},
    ))

    cache = TpuPreviewCache()
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', cache)
    app.source = PilotSource(app.source.state_store)
    release_tpu = Event()

    def fetch(_page, _now):
        assert release_tpu.wait(5)
        return classes(fresh_count)

    def place_then_release_tpu(run, place):
        try:
            run(place)
        finally:
            release_tpu.set()

    export = Mock(side_effect=fetch)
    worker = Mock(side_effect=place_then_release_tpu)
    estimates = Mock(wraps=app.learning.store.future_preparation_minutes)
    settings_type = type(settings)
    routine = Mock(wraps=settings_type.routine_commitments)
    monkeypatch.setattr(app.source, '_fetch', export)
    monkeypatch.setattr(closed_beta_runtime, '_placement_worker', SimpleNamespace(submit=worker))
    monkeypatch.setattr(app.learning.store, 'future_preparation_minutes', estimates)
    monkeypatch.setattr(settings_type, 'routine_commitments', lambda *args: routine(*args))
    try:
        reply = app.handle_text('101', '/update_schedule')
        assert confirmation(reply)
        assert (app.plan_ui.view['classes'], app.plan_ui.view['preparations']) == (fresh_count, preparation_count)
        assert estimates.call_count == routine.call_count == 1 + speculative
        worker.assert_called_once()
        export.assert_called_once()
        assert not app.adapter.writes

        first_plan = app.pending[3]
        repeated = app.handle_text('101', '/update_schedule')
        assert repeated['text'] == reply['text']
        assert app.pending[3] == first_plan
        assert estimates.call_count == routine.call_count == 2 + speculative
        export.assert_called_once()
    finally:
        release_tpu.set()
        cache._executor.shutdown(wait=True)
