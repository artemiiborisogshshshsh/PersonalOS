import logging
from datetime import datetime, timezone

import pytest

from services import tpu_schedule_source as tpu
from services.university_schedule_source import UniversityScheduleFetchError
from tests.test_tpu_transport_retry import ScriptedSession, ok_response


HOST = 'https://ro-rasp.tpu.ru'
VIEW = f'{HOST}/gruppa_99999/2026/1/view.html'
NOW = datetime(2026, 9, 1, tzinfo=timezone.utc)
PRIVATE_UID = 'private-provider-uid'
PRIVATE_TITLE = 'private-lesson-title'
PRIVATE_TZID = 'Private-TPU-Diagnostic-Zone'


def _event(uid=PRIVATE_UID, *, status='CONFIRMED'):
    return (
        f'BEGIN:VEVENT\r\nUID:{uid}\r\nSUMMARY:{PRIVATE_TITLE}\r\n'
        'DTSTART:20260901T030000Z\r\nDTEND:20260901T043000Z\r\n'
        f'STATUS:{status}\r\nEND:VEVENT\r\n'
    )


def _calendar(*events, offset=None):
    zone = ''
    if offset is not None:
        zone = (
            f'BEGIN:VTIMEZONE\r\nTZID:{PRIVATE_TZID}\r\nBEGIN:STANDARD\r\n'
            f'DTSTART:19700101T000000\r\nTZOFFSETFROM:{offset}\r\nTZOFFSETTO:{offset}\r\n'
            'END:STANDARD\r\nEND:VTIMEZONE\r\n'
        )
    return ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\n' + zone + ''.join(events) + 'END:VCALENDAR\r\n').encode()


def _session(current, next_week):
    pages = (VIEW, tpu.alternate_tpu_group_page_url(VIEW))
    gets, post_results, actions = {}, [], []
    for label, page, content in zip(('first', 'second'), pages, (current, next_week)):
        key = f'private-export-{label}'
        modal = f'{HOST}/app/modal/source.html?kalendar={key}'
        action = f'{HOST}/app/modal/update.html?kalendar={key}'
        feed = f'{HOST}/export/ical.html?key={key}'
        control = f'<a data-source="{modal}" data-action="{action}">iCal</a>'.encode()
        gets[page] = [ok_response(control)]
        gets[modal] = [ok_response(b'<form>Export</form>')]
        gets[feed] = [ok_response(content)]
        post_results.append(ok_response(f'{{"url":"{feed}"}}'.encode()))
        actions.append(action)
    return ScriptedSession(gets, post_results), list(gets), actions


@pytest.mark.parametrize(('current', 'next_week', 'reason', 'error_message'), [
    (_calendar(_event(), _event()), _calendar(_event()), 'duplicate_identity',
     'TPU export contains duplicate event identities'),
    (_calendar(_event()), _calendar(_event(status='CANCELLED')), 'conflicting_event_version',
     'TPU exports contain conflicting versions of the same event'),
    (_calendar(_event(), _event('rotated-provider-uid')), _calendar(), 'duplicate_semantic_event',
     'TPU export contains indistinguishable schedule events'),
    (_calendar(_event(), offset='+0500'), _calendar(_event(), offset='+0600'), 'conflicting_timezone',
     'TPU exports contain conflicting time zones'),
    (_calendar(_event()), _calendar(_event('rotated-provider-uid', status='CANCELLED')),
     'normalized_uid_collision', 'TPU export contains indistinguishable schedule events'),
    (_calendar(), _calendar(), None, 'The university schedule feed contains no events'),
])
def test_merge_failure_reports_only_its_allowlisted_reason_and_preserves_snapshot(
        tmp_path, caplog, current, next_week, reason, error_message):
    output = tmp_path / 'schedule.ics'
    output.write_bytes(b'protected schedule')
    session, expected_gets, expected_posts = _session(current, next_week)
    caplog.set_level(logging.WARNING, logger=tpu.__name__)

    with pytest.raises(UniversityScheduleFetchError) as error:
        tpu.fetch_tpu_group_schedule(VIEW, output, session=session, auto_period=True, now=NOW)

    assert type(error.value) is UniversityScheduleFetchError
    assert str(error.value) == error_message
    assert output.read_bytes() == b'protected schedule'
    assert [url for url, _ in session.get_calls] == expected_gets
    assert [url for url, _ in session.post_calls] == expected_posts
    [message] = [record.getMessage() for record in caplog.records if record.name == tpu.__name__]
    expected_stage = 'parse_merge' if reason else 'validation'
    assert f'stage={expected_stage} export=current+next' in message
    assert 'error=schedule_validation http_status=none' in message
    if reason:
        assert message.endswith(f' merge_reason={reason}')
    else:
        assert 'merge_reason=' not in message
    for private in (PRIVATE_UID, PRIVATE_TITLE, PRIVATE_TZID, 'private-export-', '99999', HOST):
        assert private not in message
