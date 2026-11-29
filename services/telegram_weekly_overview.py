"""Build the Sunday overview from local learning records."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from services.learning_lifecycle import PREPARATION_OUTCOMES

_DELIVERED_WEEK = 'weekly_overview_sent_week'
_PENDING_WEEK = 'weekly_overview_pending_week'
_SEND_HOUR = 19
_MAX_DEADLINES = 5


def _due_week(state: dict, now: datetime) -> date | None:
    weekday = now.weekday()
    sunday_window = weekday == 6 and now.hour >= _SEND_HOUR
    monday_window = weekday == 0 and now.hour < _SEND_HOUR
    monday = now.date() - timedelta(days=weekday)
    week = monday if sunday_window else monday - timedelta(days=7)
    key = week.isoformat()
    if key <= state.get(_DELIVERED_WEEK, ''):
        return None
    # A saved pending week survives quiet hours, but only until the next
    # Sunday overview becomes eligible.
    if sunday_window or monday_window or state.get(_PENDING_WEEK) == key:
        return week
    return None


def queue_weekly_overview(state: dict, now: datetime) -> bool:
    """Set the pending week on the supplied state for the caller to save."""
    week = _due_week(state, now)
    if week is None or state.get(_PENDING_WEEK) == week.isoformat():
        return False
    state[_PENDING_WEEK] = week.isoformat()
    return True


def weekly_overview_due(state: dict, now: datetime) -> bool:
    """Check whether the latest overview is eligible or already queued."""
    return _due_week(state, now) is not None


def _local(value: str, zone) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(zone) if stamp.tzinfo else stamp.replace(tzinfo=zone)


def _occurrence(block, zone):
    if not block or not block.get('start') or not block.get('end'):
        # Older remainder replies did not refer to a scheduled block.
        return None
    start = _local(block['start'], zone).astimezone(timezone.utc)
    end = _local(block['end'], zone).astimezone(timezone.utc)
    return block['id'], start, end


def _minutes(occurrences):
    return sum(int((end - start).total_seconds() // 60) for _, start, end in occurrences)


def _overview_text(week, now, blocks, feedback, lessons):
    next_week = week + timedelta(days=7)
    next_week_end = next_week + timedelta(days=7)
    zone, cutoff = now.tzinfo, now.astimezone(timezone.utc)

    planned, upcoming = set(), set()
    for block in blocks:
        occurrence = _occurrence(block, zone)
        if occurrence is None:
            continue
        start = occurrence[1]
        day = start.astimezone(zone).date()
        if week <= day < next_week:
            planned.add(occurrence)
        elif next_week <= day < next_week_end and start >= cutoff:
            upcoming.add(occurrence)

    replies = {}
    for entry in feedback:
        outcome, actual = entry['outcome'], entry['actual_minutes']
        if (entry['stage'] != 'saved' or outcome not in PREPARATION_OUTCOMES
                or type(actual) is not int or not (0 if outcome == 'skipped' else 1) <= actual <= 10080):
            continue
        occurrence = _occurrence(entry['block'], zone)
        if occurrence is None:
            continue
        _, start, end = occurrence
        if week <= start.astimezone(zone).date() < next_week and end <= cutoff:
            replies[occurrence] = (outcome, actual)

    counts = Counter(outcome for outcome, _ in replies.values())
    total_actual = sum(actual for _, actual in replies.values())
    without_reply = sum(end <= cutoff for _, _, end in planned.difference(replies))
    lines = [f'Итоги недели · {week:%d.%m}–{next_week - timedelta(days=1):%d.%m.%Y}']
    if replies:
        lines.append(f'Выполнено — {counts["done"]}, частично — {counts["partial"]}, '
                     f'пропущено — {counts["skipped"]}. Фактическое время по ответам — {total_actual} мин.')
    else:
        lines.append('За неделю нет сохранённых ответов о подготовке.')
    planned.update(replies)
    if planned:
        lines.append(f'Подготовки в плане — {len(planned)}, всего {_minutes(planned)} мин.')
    if without_reply:
        lines.append(f'Завершившиеся блоки без сохранённого ответа — {without_reply}.')

    deadlines = []
    for lesson in lessons:
        if (not lesson['active'] or lesson['completed'] or lesson['homework_state'] != 'assigned'
                or not lesson['due_at']):
            continue
        due = _local(lesson['due_at'], zone)
        if next_week <= due.date() < next_week_end and due.astimezone(timezone.utc) >= cutoff:
            course = ' '.join((lesson['course'] or '').split()) or 'ДЗ'
            deadlines.append((due, course[:79] + '…' if len(course) > 80 else course))
    deadlines.sort(key=lambda item: (item[0].astimezone(timezone.utc), item[1]))

    lines.extend(['', f'Следующая неделя · {next_week:%d.%m}–{next_week_end - timedelta(days=1):%d.%m.%Y}'])
    if upcoming:
        lines.append(f'Подготовки в плане — {len(upcoming)}, всего {_minutes(upcoming)} мин.')
    if deadlines:
        lines.append('Сроки сдачи ДЗ')
        lines.extend(f'• {due:%d.%m %H:%M} — {course}' for due, course in deadlines[:_MAX_DEADLINES])
        if len(deadlines) > _MAX_DEADLINES:
            lines.append(f'Ещё сроков — {len(deadlines) - _MAX_DEADLINES}.')
    if not upcoming and not deadlines:
        lines.append('Предстоящих подготовок и сроков сдачи ДЗ в сохранённом плане нет.')
    return '\n'.join(lines)


def deliver_weekly_overview(app, now: datetime, send_message) -> None:
    """Recheck the receipt and deliver under the caller's per-user operation lock."""
    state = app.learning._state()
    week = _due_week(state, now)
    if week is None:
        return
    if queue_weekly_overview(state, now):
        app.learning._save(state)
    text = _overview_text(week, now, *app.learning.store.weekly_overview_data())
    receipt = send_message(app.chat_id, text, [])
    if isinstance(receipt, dict) and type(receipt.get('message_id')) is int:
        state[_DELIVERED_WEEK] = week.isoformat()
        state.pop(_PENDING_WEEK, None)
        app.learning._save(state)
