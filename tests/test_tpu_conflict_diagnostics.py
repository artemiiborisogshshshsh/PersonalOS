import logging

import pytest
from icalendar import Calendar

from services import tpu_schedule_source as tpu
from services.university_schedule_source import UniversityScheduleFetchError


_GROUP_URL = 'https://ro-rasp.tpu.ru/gruppa_99999/2026/1/view.html'
_ERROR = 'TPU exports contain conflicting versions of the same event'


def _calendar(*properties, start='20260901T030000Z', end='20260901T043000Z'):
    lines = (
        'BEGIN:VCALENDAR', 'VERSION:2.0', 'BEGIN:VEVENT',
        'UID:private-provider-uid', f'DTSTART:{start}', f'DTEND:{end}',
        *properties, 'END:VEVENT', 'END:VCALENDAR',
    )
    return Calendar.from_ical('\r\n'.join(lines))


@pytest.mark.parametrize(('first', 'second', 'category'), [
    (_calendar(), _calendar(start='20260901T031500Z'), 'timing'),
    (_calendar(), _calendar('RRULE:FREQ=WEEKLY;COUNT=3'), 'recurrence'),
    (_calendar(), _calendar('STATUS:CANCELLED', 'SEQUENCE:2'), 'state'),
    (_calendar('SUMMARY;LANGUAGE=en:private-summary'),
     _calendar('SUMMARY;LANGUAGE=ru:private-summary'), 'text'),
    (_calendar(), _calendar('X-PRIVATE-EXTENSION:private-value'), 'other'),
    (_calendar('X-PRIVATE-EXTENSION:private-a', 'X-PRIVATE-EXTENSION:private-b'),
     _calendar('X-PRIVATE-EXTENSION:private-b', 'X-PRIVATE-EXTENSION:private-a'), 'order_or_structure'),
    (_calendar(), _calendar('STATUS:CANCELLED', start='20260901T031500Z'), 'multiple'),
])
def test_tpu_conflict_logs_only_an_allowlisted_category(monkeypatch, caplog, first, second, category):
    with caplog.at_level(logging.WARNING, logger=tpu.__name__):
        for pair in ((first, second), (second, first)):
            monkeypatch.setattr(tpu, '_fetch_both_weeks', lambda *_: pair)
            with pytest.raises(UniversityScheduleFetchError) as error:
                tpu.fetch_tpu_group_preview_calendar(_GROUP_URL)
            assert type(error.value) is UniversityScheduleFetchError
            assert str(error.value) == _ERROR

    messages = [record.getMessage() for record in caplog.records if record.name == tpu.__name__]
    assert len(messages) == 2
    for message in messages:
        assert message.endswith(
            f'error=schedule_validation http_status=none conflict_category={category}'
            ' merge_reason=conflicting_event_version'
        )
        for private in ('private-', '99999', 'ro-rasp.tpu.ru', '20260901', 'X-PRIVATE-EXTENSION',
                        'LANGUAGE', 'CANCELLED', 'FREQ=WEEKLY'):
            assert private not in message


def test_failed_conflict_diagnostic_preserves_rejection(monkeypatch, caplog):
    pair = (_calendar(), _calendar('STATUS:CANCELLED'))
    monkeypatch.setattr(tpu, '_fetch_both_weeks', lambda *_: pair)

    def broken_classifier(*_):
        raise ValueError('private-diagnostic-error')

    monkeypatch.setattr(tpu, '_tpu_conflict_category', broken_classifier)
    with caplog.at_level(logging.WARNING, logger=tpu.__name__):
        with pytest.raises(UniversityScheduleFetchError) as error:
            tpu.fetch_tpu_group_preview_calendar(_GROUP_URL)

    assert str(error.value) == _ERROR
    assert error.value.__context__ is None
    [message] = [record.getMessage() for record in caplog.records if record.name == tpu.__name__]
    assert message.endswith(' merge_reason=conflicting_event_version')
    assert 'conflict_category=' not in message
    assert 'private-diagnostic-error' not in message


def test_matching_events_skip_conflict_diagnostic(monkeypatch):
    pair = (_calendar(), _calendar('DTSTAMP:20260901T000000Z'))
    monkeypatch.setattr(tpu, '_fetch_both_weeks', lambda *_: pair)
    classified = []
    monkeypatch.setattr(tpu, '_tpu_conflict_category', lambda *args: classified.append(args))

    _, calendar = tpu.fetch_tpu_group_preview_calendar(_GROUP_URL)

    assert len(calendar.walk('VEVENT')) == 1
    assert classified == []
