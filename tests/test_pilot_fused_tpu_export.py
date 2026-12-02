from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar

import services.closed_beta_runtime as runtime
from services import tpu_schedule_source as tpu, university_schedule_source as university
from services.product_state import ScheduleSource
from services.tpu_preview_cache import TpuPreviewCache, shared_tpu_observation


SOURCE = ScheduleSource('tpu', 'tpu_group_page',
                        'https://ro-rasp.tpu.ru/gruppa_41736/2026/1/view.html', 'ТПУ')


def export(week, *, zone='Asia/Tomsk', timezone_definition=''):
    return (
        f'BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{timezone_definition}'
        f'BEGIN:VEVENT\r\nUID:provider-{week}\r\n'
        f'DTSTART;TZID={zone}:202612{week:02d}T102500\r\n'
        f'DTEND;TZID={zone}:202612{week:02d}T115500\r\n'
        f'SUMMARY:Предмет {week}  (ЛК)\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
    ).encode()


def test_fused_tpu_reuses_shared_validated_bytes_without_hash_and_copies_events(tmp_path, monkeypatch):
    calls = Counter()

    def fetch_week(_page, label, _timeout):
        calls[label] += 1
        return Calendar.from_ical(export(2 if label == 'current' else 9))

    monkeypatch.setattr(tpu, '_fetch_export_week', fetch_week)
    path = tmp_path / 'schedule.ics'
    output = tpu.fetch_tpu_group_schedule(SOURCE.location, path, auto_period=True)
    assert output.event_count == 2
    assert output.content_hash == university.schedule_hash_from_ics(path.read_bytes())
    calls.clear()

    cache = TpuPreviewCache()
    monkeypatch.setattr(runtime, 'tpu_preview_cache', cache)
    first, classmate = runtime.PilotSource(None), runtime.PilotSource(None)
    try:
        with (shared_tpu_observation(), patch.object(Calendar, 'from_ical', wraps=Calendar.from_ical) as parse,
              patch.object(university, 'schedule_content_hash', wraps=university.schedule_content_hash) as hashed):
            events = first.events(SOURCE)
            assert parse.call_count == 3  # Both feeds and the final exact ICS export.
            assert [event.summary for event in events] == ['Предмет 2  (ЛК)', 'Предмет 9  (ЛК)']
            assert events[0].dtstart == datetime(2026, 12, 2, 10, 25, tzinfo=ZoneInfo('Asia/Tomsk'))
            events[0].summary = 'User changed this model'
            assert classmate.events(SOURCE)[0].summary == 'Предмет 2  (ЛК)'
            assert first.events(SOURCE)[0].summary == 'Предмет 2  (ЛК)'
            assert parse.call_count == 3
            hashed.assert_not_called()
            assert calls == {'current': 1, 'next': 1}
            shared = first._read(SOURCE)
            assert shared.content == path.read_bytes()
            with pytest.raises(TypeError):
                shared.rows[0]['summary'] = 'Cannot mutate shared event data'
    finally:
        cache._executor.shutdown(wait=True)


def test_fused_tpu_falls_back_to_bytes_for_custom_timezones(monkeypatch):
    zone = 'Custom-TPU-' + uuid4().hex
    definition = (
        f'BEGIN:VTIMEZONE\r\nTZID:{zone}\r\nBEGIN:STANDARD\r\n'
        'DTSTART:19700101T000000\r\nTZOFFSETFROM:+0530\r\nTZOFFSETTO:+0530\r\n'
        'END:STANDARD\r\nEND:VTIMEZONE\r\n'
    )
    content = export(2, zone=zone, timezone_definition=definition)
    monkeypatch.setattr(runtime, 'fetch_tpu_group_preview_calendar',
                        lambda _page, now: (content, Calendar.from_ical(content)))
    reader = runtime.PilotSource(None)

    result = reader._fetch(SOURCE.location)
    assert type(result) is bytes
    monkeypatch.setattr(reader, '_read', lambda _: result)
    [event] = reader.events(SOURCE)
    assert event.dtstart.utcoffset() == timedelta(hours=5, minutes=30)


def test_fused_tpu_still_validates_the_canonical_export(monkeypatch):
    bad_content = export(2).replace(b'DTEND', b'EXDATE')
    monkeypatch.setattr(tpu, '_fetch_tpu_two_week_content', lambda *_: bad_content)
    with pytest.raises(university.UniversityScheduleFetchError, match='incomplete event'):
        runtime.PilotSource(None)._fetch(SOURCE.location)
