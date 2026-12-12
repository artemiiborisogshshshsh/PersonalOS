from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import Response
from requests.exceptions import ReadTimeout

from adapters.google_calendar_adapter import CalendarReadRequest, CalendarUpdateRejected, GoogleCalendarAdapter
from tests.test_closed_beta_runtime import NOW, confirmation
from tests.test_learning_calendar import operation, prepare_homework, remote_for, setup
from tests.test_published_plan_deletions import exact_pairs_reader
from tests.test_telegram_personal_plans import button_for


@pytest.fixture
def prepared(tmp_path):
    app, calendar, _, factory = setup(tmp_path)
    lesson_id = prepare_homework(app, deadline=NOW.replace(day=26, hour=20))
    block, = [block for block in operation(app).blocks if block.id.startswith('learning-prep:')]
    return app, calendar, factory, lesson_id, block


def edit_token(app):
    draft = app.handle_text('101', 'Перенеси подготовку по ОС на 24 сентября в 18:30 на 47 минут')
    assert '18:30–19:17' in draft['text']
    return button_for(draft, 'hw_save')


def move_remote(app, calendar, block):
    start = NOW.replace(day=24, hour=16)
    event = remote_for(app, calendar, block.id)
    event.update(etag='manual-v2', start={'dateTime': start.isoformat()},
                 end={'dateTime': (start + timedelta(minutes=block.minutes)).isoformat()})
    return event


def install_single_send(calendar, monkeypatch, callback):
    attempt = Mock(side_effect=callback)
    monkeypatch.setattr(type(calendar), 'update_event_once',
                        lambda self, *args, **kwargs: attempt(*args, **kwargs), raising=False)
    return attempt


def test_native_adapter_marks_only_single_send_412_as_rejected(monkeypatch):
    adapter = GoogleCalendarAdapter()
    credentials = AnonymousCredentials()
    transport = Mock()
    http = AuthorizedHttp(credentials, http=transport)
    adapter.service = build('calendar', 'v3', http=http, requestBuilder=CalendarReadRequest,
                            cache_discovery=False, static_discovery=True)
    session = Mock()
    session_factory = Mock(return_value=nullcontext(session))
    monkeypatch.setattr('adapters.google_calendar_adapter.AuthorizedSession', session_factory)
    data = SimpleNamespace(dtstart=NOW, dtend=NOW + timedelta(minutes=47), summary='Подготовка', uid='owned')
    session.request.side_effect = [SimpleNamespace(status_code=412, content=b'{}'), ReadTimeout('synthetic')]

    with pytest.raises(CalendarUpdateRejected) as denied:
        adapter.update_event_once('bound', 'event', data, expected_etag='saved-v1')
    assert denied.value.resp.status == 412
    session_factory.assert_called_once_with(credentials, max_refresh_attempts=0)
    session.request.assert_called_once()
    assert session.request.call_args.args[0] == 'PATCH'
    assert session.request.call_args.kwargs['headers']['If-Match'] == 'saved-v1'
    assert session.request.call_args.kwargs['allow_redirects'] is False

    with pytest.raises(ReadTimeout):
        adapter.update_event_once('bound', 'event', data, expected_etag='saved-v1')
    assert session.request.call_count == 2
    transport.request.assert_not_called()


def test_definitive_412_clears_only_the_unapplied_edit_and_opens_review_after_restart(prepared, tmp_path, monkeypatch):
    app, calendar, factory, lesson_id, block = prepared
    baseline = operation(app)
    writes = list(calendar.writes)

    def reject(calendar_id, event_id, data, *, expected_etag):
        current = operation(app)
        assert current.pending_plan_update['attempted'] == [block.id]
        row = baseline.published_plan['rows'][block.id]
        assert (calendar_id, event_id, expected_etag) == (baseline.published_plan['calendar_id'], row['event_id'], row['etag'])
        move_remote(app, calendar, block)
        raise CalendarUpdateRejected(Response({'status': '412'}), b'{}')

    attempt = install_single_send(calendar, monkeypatch, reject)
    stale = edit_token(app)
    token = edit_token(app)
    assert 'устарел' in app.handle_callback('101', stale)['text']
    attempt.assert_not_called()
    response = app.handle_callback('101', token)
    assert '/review_calendar' in response['text'] and 'Текущая длительность сохранена' in response['text']
    assert 'устарел' in app.handle_callback('101', token)['text']
    attempt.assert_called_once()
    remote = deepcopy(calendar.remote)
    assert operation(app) == baseline and calendar.writes == writes
    assert app.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60

    restarted = factory(tmp_path)
    assert 'устарел' in restarted.handle_callback('101', token)['text']
    review = restarted.handle_text('101', '/review_calendar')
    assert 'Перенесена подготовка' in review['text'] and '16:00–17:00' in review['text']
    accepted = restarted.handle_callback('101', confirmation(review))
    assert 'приняты и сохранены' in accepted['text']
    assert calendar.remote == remote and calendar.writes == writes
    assert operation(restarted).published_plan['manual_resolutions'][block.id]['row']['etag'] == 'manual-v2'
    assert restarted.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60


@pytest.mark.parametrize('read_index', [1, 2])
def test_manual_move_before_any_send_releases_the_single_edit(prepared, tmp_path, monkeypatch, read_index):
    app, calendar, factory, lesson_id, block = prepared
    baseline = operation(app)
    read_pairs = exact_pairs_reader(calendar)
    pending_reads = 0

    def apply_manual_move_before_verification(*args):
        nonlocal pending_reads
        journal = operation(app).pending_plan_update
        if journal.get('homework_edit'):
            assert not journal['attempted'] and not journal['applied']
            pending_reads += 1
            if pending_reads == read_index:
                move_remote(app, calendar, block)
        return read_pairs(*args)

    monkeypatch.setattr(calendar, 'get_event_pairs', apply_manual_move_before_verification, raising=False)
    attempt = install_single_send(calendar, monkeypatch, AssertionError('no provider write expected'))
    writes = list(calendar.writes)
    response = app.handle_callback('101', edit_token(app))
    assert '/review_calendar' in response['text'] and pending_reads == read_index
    assert operation(app) == baseline and calendar.writes == writes
    assert app.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60
    attempt.assert_not_called()
    restarted = factory(tmp_path)
    review = restarted.handle_text('101', '/review_calendar')
    assert 'Перенесена подготовка' in review['text'] and review['buttons']


def test_ambiguous_patch_with_manual_move_retains_journal_and_routes_to_operator(prepared, tmp_path, monkeypatch):
    app, calendar, factory, lesson_id, block = prepared
    writes = list(calendar.writes)

    def lose_reply(*args, **kwargs):
        move_remote(app, calendar, block)
        raise ReadTimeout('the write outcome is unknown')

    attempt = install_single_send(calendar, monkeypatch, lose_reply)
    response = app.handle_callback('101', edit_token(app))
    assert 'не подтверждена' in response['text']
    journal = deepcopy(operation(app).pending_plan_update)
    remote = deepcopy(calendar.remote)
    assert journal['attempted'] == [block.id]

    restarted = factory(tmp_path)
    assert '/update_schedule' in restarted.handle_text('101', '/review_calendar')['text']
    resume = restarted.handle_text('101', '/update_schedule')
    assert 'Обратись к оператору' in resume['text'] and '/review_calendar' not in resume['text']
    conflicting = restarted.handle_callback('101', edit_token(restarted))
    assert 'предыдущее обновление' in conflicting['text']
    assert operation(restarted).pending_plan_update == journal
    assert restarted.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60
    assert calendar.remote == remote and calendar.writes == writes
    attempt.assert_called_once()


def test_lost_reply_after_applied_patch_recovers_without_second_write(prepared, tmp_path, monkeypatch):
    app, calendar, factory, lesson_id, _ = prepared
    writes = len(calendar.writes)

    def apply_then_lose_reply(calendar_id, event_id, data, *, expected_etag):
        calendar._update_event(calendar_id, event_id, data, strict=True, expected_etag=expected_etag)
        raise ReadTimeout('synthetic lost response after write')

    attempt = install_single_send(calendar, monkeypatch, apply_then_lose_reply)
    token = edit_token(app)
    assert 'не подтверждена' in app.handle_callback('101', token)['text']
    assert operation(app).pending_plan_update['attempted']
    assert app.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60

    restarted = factory(tmp_path)
    resume = restarted.handle_text('101', '/update_schedule')
    assert 'Эта проверка не выполняет запись в Calendar' in resume['text']
    assert 'Calendar пока не изменён' not in resume['text']
    assert 'Завершить обновление' in str(resume['buttons'])
    assert 'обновление материалов проверено' in restarted.handle_callback('101', confirmation(resume))['text']
    assert not operation(restarted).pending_plan_update
    assert restarted.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 47
    assert len(calendar.writes) == writes + 1
    attempt.assert_called_once()


def test_412_after_prior_attempt_does_not_discard_ambiguous_journal(prepared, tmp_path, monkeypatch):
    app, calendar, factory, lesson_id, block = prepared
    writes = list(calendar.writes)
    initial = install_single_send(calendar, monkeypatch, ReadTimeout('synthetic unknown outcome'))
    assert 'не подтверждена' in app.handle_callback('101', edit_token(app))['text']
    journal = deepcopy(operation(app).pending_plan_update)
    assert journal['attempted'] == [block.id]

    def reject_retry(*args, **kwargs):
        move_remote(app, calendar, block)
        raise HttpError(Response({'status': '412'}), b'{}')

    retry = Mock(side_effect=reject_retry)
    monkeypatch.setattr(calendar, '_update_event', retry)
    restarted = factory(tmp_path)
    resume = restarted.handle_text('101', '/update_schedule')
    restarted.handle_callback('101', confirmation(resume))
    assert 'Обратись к оператору' in restarted.handle_text('101', '/update_schedule')['text']
    assert operation(restarted).pending_plan_update == journal
    assert restarted.learning.store.get_lesson(lesson_id)['remaining_minutes'] == 60
    assert calendar.writes == writes
    initial.assert_called_once()
    retry.assert_called_once()
