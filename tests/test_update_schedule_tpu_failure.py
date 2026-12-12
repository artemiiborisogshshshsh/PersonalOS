from datetime import timedelta
from unittest.mock import Mock

from services import closed_beta_runtime, tpu_preview_cache
from services.closed_beta_runtime import PilotSource
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_closed_beta_runtime import ICS, NOW, application, confirmation, onboard


def test_update_schedule_reports_tpu_failure_until_a_manual_retry_succeeds(tmp_path, monkeypatch):
    app = application(tmp_path)
    onboard(app)
    previous_approval = confirmation(app.handle_text('101', '/update_schedule'))
    previous_status = app.learning._state()['tpu_read_status']
    assert previous_status['failed'] is False
    previous_snapshot = app.snapshot.path.read_bytes()
    saved = app.handle_text('101', '/saved_schedule')['text']
    assert 'ОС (ЛК)' in saved

    # Route subsequent previews through the production cache and keep its upstream offline.
    cache = tpu_preview_cache.TpuPreviewCache()
    clock = Mock(return_value=100)
    monkeypatch.setattr(tpu_preview_cache, 'monotonic', clock)
    monkeypatch.setattr(closed_beta_runtime, 'tpu_preview_cache', cache)
    app.source = PilotSource(app.source.state_store)
    fetch = Mock(side_effect=[UniversityScheduleFetchError('private provider details'), ICS])
    monkeypatch.setattr(app.source, '_fetch', fetch)
    render_saved = Mock(wraps=app.access.saved_schedule_text)
    monkeypatch.setattr(app.access, 'saved_schedule_text', render_saved)
    failure_time = NOW + timedelta(minutes=1)
    app.now = lambda: failure_time

    try:
        failure = app.handle_text('101', '/update_schedule@pilot')
        assert failure == {
            'text': 'Не удалось загрузить расписание ТПУ. Новый план не готов. '
                    'Google Calendar не изменён.\n\n'
                    'Повтори /update_schedule через 10 секунд или открой сохранённое расписание — /saved_schedule.',
            'buttons': [],
        }
        assert app.pending is None
        assert 'Подтверждение устарело' in app.handle_callback('101', previous_approval)['text']
        assert not app.adapter.writes
        assert app.snapshot.path.read_bytes() == previous_snapshot
        assert app.learning._state()['tpu_read_status'] == {**previous_status, 'failed': True}
        fetch.assert_called_once()

        clock.return_value += cache.FAILURE_COOLDOWN - 1
        assert app.handle_text('101', '/update_schedule') == failure
        assert app.learning._state()['tpu_read_status'] == {**previous_status, 'failed': True}
        fetch.assert_called_once()
        render_saved.assert_not_called()
        assert app.handle_text('101', '/saved_schedule')['text'] == saved
        render_saved.assert_called_once()

        clock.return_value += 1
        recovered = app.handle_text('101', '/update_schedule')
        assert confirmation(recovered) != previous_approval
        assert fetch.call_count == 2
        assert app.learning._state()['tpu_read_status'] == {
            **previous_status, 'failed': False, 'last_success_at': failure_time.isoformat(),
        }
        assert not app.adapter.writes
    finally:
        cache._executor.shutdown(wait=True)
