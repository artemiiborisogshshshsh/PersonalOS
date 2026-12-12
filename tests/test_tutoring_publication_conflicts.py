from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest

from services.class_calendar_recovery import journal_path
from services.published_plan_updates import decode
from services.tutoring_service import TutoringMode, TutoringSession
from tests.test_closed_beta_runtime import Calendar, _publish_class_only, _remove_calendar, application, confirmation, onboard


def confirm_tutoring(app, start):
    app.projects.tutoring.upsert(TutoringSession('tutor-1', 'Ученик', start, 45, TutoringMode.ONLINE),
                                 confirmed=True)


@pytest.mark.parametrize('local_tutoring', [True, False])
def test_initial_approval_rechecks_classes_for_local_tutoring_only(tmp_path, local_tutoring):
    app = application(tmp_path)
    onboard(app)
    approval = confirmation(app.handle_text('101', '/weekly_preview'))
    lesson, = app.snapshot.personal_events()
    if local_tutoring:
        confirm_tutoring(app, lesson.start_time)
    else:
        app.adapter.calendars['personal'] = 'Личное'
        app.adapter.remote['personal', 'meeting'] = {
            'id': 'meeting', 'summary': 'Встреча', 'start': {'dateTime': lesson.start_time.isoformat()},
            'end': {'dateTime': lesson.end_time.isoformat()},
        }

    response = app.handle_callback('101', approval)
    if local_tutoring:
        assert 'Пары пересекаются с репетиторством.' in response['text']
        assert not app.adapter.writes
        assert not app.operations.load_all()
    else:
        assert 'План опубликован.' in response['text']
        assert app.adapter.writes


def test_recovery_checks_approved_saved_class_time_before_creating_calendar(tmp_path):
    app, old_id, _ = _publish_class_only(tmp_path)
    operation = next(iter(app.operations.load_all().values()))
    uid, row = next(iter(operation.published_plan['rows'].items()))
    source = decode(row['data'])
    moved = deepcopy(row)
    moved_start = source.dtstart + timedelta(hours=2)
    moved['data'].update(dtstart=moved_start.isoformat(),
                         dtend=(source.dtend + timedelta(hours=2)).isoformat())
    operation.published_plan['manual_resolutions'] = {
        uid: {'kind': 'moved', 'row': moved, 'source_identity': {
            'uid': source.system_source_event_id, 'start': source.dtstart.isoformat(),
            'end': source.dtend.isoformat(),
        }},
    }
    app.operations.save(operation)
    _remove_calendar(app, old_id)
    approval = confirmation(app.handle_text('101', '/weekly_preview'))
    writes_before = list(app.adapter.writes)
    confirm_tutoring(app, moved_start)

    response = app.handle_callback('101', approval)
    assert 'Пары пересекаются с репетиторством.' in response['text']
    assert app.adapter.writes == writes_before
    assert not journal_path(app).exists()


def test_planning_busy_reuses_batch_pages_and_includes_confirmed_tutoring(tmp_path, monkeypatch):
    app = application(tmp_path)
    start = app.now()
    end = start + timedelta(days=1)
    confirm_tutoring(app, start)
    batched = Mock(return_value={'work': [{
        'id': 'meeting', 'start': {'dateTime': start.isoformat()}, 'end': {'dateTime': end.isoformat()},
    }]})
    monkeypatch.setattr(Calendar, 'list_availability_events', batched, raising=False)
    calendars = [{'id': 'work', 'summary': 'Работа'}]
    pages = object()

    busy = app.planning_busy(start, end, calendars=calendars, first_pages=pages)

    batched.assert_called_once_with(['work'], start, end, first_pages=pages)
    assert [(event.calendar_id, event.event_id) for event in busy] == [('work', 'meeting'), (None, 'tutor-1')]
