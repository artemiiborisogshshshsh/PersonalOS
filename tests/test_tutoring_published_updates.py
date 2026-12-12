from services.adaptive_preparation_service import DraftOperation
from services.published_plan_updates import PublishedPlanUpdates
from services.tutoring_service import TutoringMode, TutoringSession
from tests.test_closed_beta_runtime import application, confirmation, onboard


def test_tutoring_conflict_blocks_replacement_publication_and_keeps_plan_visible(tmp_path):
    app = application(tmp_path)
    onboard(app)
    app.updates = PublishedPlanUpdates(app)
    _, _, events, _, _ = app._source_only_inputs()
    event = events[0]
    app.adapter.calendars['replacement'] = 'Учёба'
    operation = DraftOperation(
        id='replacement', status='confirmed', blocks=[], content_hash='old-plan', calendar_id='replacement',
        published_plan={'calendar_id': 'replacement', 'replacement_needs_publication': True, 'rows': {},
                        'replacement_preferences': {'no_preparation': [event.id]}},
    )
    app.operations.save(operation)

    approval = confirmation(app.handle_text('101', '/update_schedule'))
    app.projects.tutoring.upsert(
        TutoringSession('local-booking', 'Лена', event.start_time, 45, TutoringMode.ONLINE), confirmed=True,
    )
    failed = app.handle_callback('101', approval)
    assert 'пересечение с занятием по репетиторству' in failed['text']
    assert app.operations.load(operation.id) == operation
    assert not app.adapter.writes

    preview = app.handle_text('101', '/update_schedule')
    assert 'пересекается с занятием по репетиторству' in preview['text']
    assert app.plan_ui.view['classes'] == 1
    assert app.pending is None
    assert not app.adapter.writes
