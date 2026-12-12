from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar

from models import EventType, UniversityEventStatus
from scripts.parse_ics import parse_ics
from services.closed_beta_runtime import PilotSource
from services.product_state import ScheduleSource


ICS = (
    'BEGIN:VCALENDAR\r\nVERSION:2.0\r\n'
    'BEGIN:VEVENT\r\nUID:class\r\n'
    'DTSTART;TZID=Asia/Tomsk:20261202T102500\r\n'
    'DTEND;TZID=Asia/Tomsk:20261202T115500\r\n'
    'SUMMARY:Физика  (ЛК) 8И41\r\nDESCRIPTION:1-я строка\\n2-я строка\r\n'
    'LOCATION:Корпус 3\\, аудитория 21\r\nEND:VEVENT\r\n'
    'BEGIN:VEVENT\r\nUID:class\r\n'
    'RECURRENCE-ID;TZID=Asia/Tomsk:20261209T102500\r\n'
    'DTSTART;TZID=Asia/Tomsk:20261209T112500\r\n'
    'DTEND;TZID=Asia/Tomsk:20261209T125500\r\n'
    'SUMMARY:Физика (ЛК)\r\nSTATUS:CANCELLED\r\nSEQUENCE:2\r\n'
    'X-PERSONAL-OS-EVENT-TYPE:ПР\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
).encode()


def test_pilot_reuses_validated_components_and_revalidates_exact_changed_bytes(tmp_path):
    path = tmp_path / 'schedule.ics'
    path.write_bytes(ICS)
    source = ScheduleSource('local', 'local_file', str(path), 'Schedule')
    reader = PilotSource(None)
    expected = parse_ics(path)

    with patch.object(Calendar, 'from_ical', wraps=Calendar.from_ical) as parse:
        first, recurrence = reader.events(source)
        assert parse.call_count == 1
        assert reader.events(source) == [first, recurrence]
        assert parse.call_count == 1
        first.summary = 'Changed by caller'
        assert reader.events(source)[0].summary == 'Физика  (ЛК) 8И41'
        assert parse.call_count == 1

        changed = ICS.replace(b'UID:class', b'UID:updated')
        path.write_bytes(changed)
        assert [event.uid for event in reader.events(source)] == ['updated', 'updated']
        assert parse.call_count == 2
        assert path.read_bytes() == changed

        duration_only = changed.replace(
            b'DTEND;TZID=Asia/Tomsk:20261209T125500', b'DURATION:PT90M',
        )
        path.write_bytes(duration_only)
        with pytest.raises(ValueError, match='Источник содержит неполное событие'):
            reader.events(source)
        assert parse.call_count == 3
        assert path.read_bytes() == duration_only

        path.write_bytes(changed)
        assert [event.uid for event in reader.events(source)] == ['updated', 'updated']
        assert parse.call_count == 3

    assert first.summary_normalized == expected[0]['summary_normalized'] == 'Физика (ЛК) 8И41'
    assert first.description == expected[0]['description'] == '1-я строка\n2-я строка'
    assert first.location == expected[0]['location'] == 'Корпус 3, аудитория 21'
    assert first.dtstart == datetime(2026, 12, 2, 10, 25, tzinfo=ZoneInfo('Asia/Tomsk'))
    assert (recurrence.uid, recurrence.dtstart, recurrence.dtend) == (
        expected[1]['uid'], expected[1]['dtstart'], expected[1]['dtend'],
    )
    assert recurrence.status == UniversityEventStatus.CANCELLED
    assert recurrence.event_type == EventType.PRACTICAL
    assert recurrence.sequence == 2


def test_pilot_reparses_an_unresolved_timezone_defined_inside_event(tmp_path):
    # A nested VTIMEZONE is irregular, but the prior second parse resolved it.
    # Use a fresh name so the global icalendar timezone cache starts empty.
    name = 'Pilot-test-' + uuid4().hex
    path = tmp_path / 'schedule.ics'
    path.write_bytes((
        f'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:late-timezone\r\n'
        f'DTSTART;TZID={name}:20261202T100000\r\nDTEND;TZID={name}:20261202T110000\r\n'
        f'BEGIN:VTIMEZONE\r\nTZID:{name}\r\nBEGIN:STANDARD\r\n'
        'DTSTART:19700101T000000\r\nTZOFFSETFROM:+0530\r\nTZOFFSETTO:+0530\r\n'
        'END:STANDARD\r\nEND:VTIMEZONE\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
    ).encode())
    source = ScheduleSource('local', 'local_file', str(path), 'Schedule')
    [event] = PilotSource(None).events(source)

    assert event.dtstart.utcoffset() == timedelta(hours=5, minutes=30)
    assert event.dtend - event.dtstart == timedelta(hours=1)
