"""Confirmed add/move updates using the existing draft and projection journals.

Source removal needs a separate explicit review. No migration of old publications.
A missing/edited baseline is a
conflict. Pending targets are immutable across restart and require fresh consent.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from adapters.google_calendar_adapter import CalendarUpdateRejected
from models import EventType, PersonalEventState
from services.preview_timing import preview_stage
from services.tpu_preview_cache import shared_tpu_observation
from services.attendance_preferences import AttendancePreferenceStore
from services.adaptive_preparation_service import (
    AdaptivePreparationService, CalendarRoute, DraftOperation, PreparationPlacementCache,
)
from services.calendar_availability_service import CalendarAvailabilityService, calendars_with_binding
from services.draft_operation_store import DraftOperationStore
from services.learning_lifecycle import REMAINDER_PREFIX, default_lesson_deadlines, plan_learning_preparations
from services.weekly_plan_service import FixedCommitment
from services.user_facing_errors import provider_hint


_ARCHIVED_DELETION_PREVIEW_NOTICE = (
    'Для записи в Google Calendar попроси оператора сверить архивную отметку об удалении.'
)
_UNKNOWN_PREPARATION_NOTICE = ('Для одной из ранее удалённых подготовок в архиве нет занятия. '
                               'Автоподготовки к прежним занятиям отложены до сверки.')
_HOMEWORK_EDIT_NEEDS_OPERATOR = ('Google Calendar изменился, и результат записи подготовки нельзя подтвердить. '
                                 'Журнал сохранён. Обратись к оператору для сверки.')


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def encode(data):
    return {key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in data.items()}


def decode(data):
    return SimpleNamespace(**{key: datetime.fromisoformat(value) if key in {'dtstart', 'dtend'} else value
                              for key, value in data.items()})


def format_interval(start, end, timezone):
    """Render stored instants in the user's profile timezone without changing them."""
    zone = ZoneInfo(timezone)
    local_start = (start.replace(tzinfo=zone) if start.tzinfo is None else start).astimezone(zone)
    local_end = (end.replace(tzinfo=zone) if end.tzinfo is None else end).astimezone(zone)
    end_format = '%d.%m %H:%M' if local_end.date() != local_start.date() else '%H:%M'
    return f'{local_start:%d.%m %H:%M}–{local_end:{end_format}}'


def unplaced_preparation_lines(reasons, rows, timezone):
    if not reasons:
        return []
    zone = ZoneInfo(timezone)
    lines = ['Не удалось запланировать подготовку:']
    for uid, reason in sorted(reasons.items(), key=lambda item: rows.get(item[0], {}).get('data', {}).get('dtstart', ''))[:5]:
        row = rows.get(uid)
        if row and row['kind'] == 'class':
            data = decode(row['data'])
            title = ' '.join(data.summary.split())[:100]
            label = f'{title} · {data.dtstart.astimezone(zone):%d.%m %H:%M}'
        else:
            label = 'Занятие из расписания'
        lines.append(f'• {label}: {reason}.')
    if len(reasons) > 5:
        lines.append(f'Других подготовок без слота: {len(reasons) - 5}.')
    return lines


class PlanConflict(ValueError):
    pass


class CalendarBusyConflict(PlanConflict):
    pass


class TutoringBusyConflict(CalendarBusyConflict):
    pass


class PublishedPlanUpdates:
    def __init__(self, app):
        self.app = app

    def _signature_matches(self, expected, actual):
        matches = getattr(self.app, 'signature_matches', None)
        return matches(expected, actual) if callable(matches) else expected == actual

    def _require_access(self, pending=None, *, background=False):
        access = getattr(self.app, 'access', None)
        if access is None:
            return
        if not access.allowed():
            raise PlanConflict(access.DENIED)
        if access._state().get('resume_required') and (
                background and not getattr(self.app, '_access_manual_learning_resume', False)
                or pending is not None and pending[0] != access.fresh_token):
            raise PlanConflict('После перерыва нужен новый /weekly_preview и подтверждение.')

    @staticmethod
    def matches(remote, data):
        if not remote or not remote.get('id') or remote.get('status') == 'cancelled':
            return False
        desired = decode(data)
        private = remote.get('extendedProperties', {}).get('private', {})
        from services.calendar.personal_event_sync_service import PersonalEventSyncService
        return (remote.get('iCalUID') == desired.uid
                and all(private.get(key) == getattr(desired, attribute) for key, attribute in (
                    ('personal_os_block_id', 'system_block_id'),
                    ('personal_os_operation_id', 'system_operation_id'),
                    ('personal_os_source_event_id', 'system_source_event_id')))
                and remote.get('summary', '') == desired.summary
                and remote.get('description', '') == desired.description
                and (remote.get('location') or '') == desired.location
                and PersonalEventSyncService._same_time(remote, desired.dtstart, desired.dtend))

    @staticmethod
    def _valid_saved_row(row, uid):
        required_data = {'uid', 'system_block_id', 'system_operation_id', 'system_source_event_id',
                         'summary', 'description', 'location', 'dtstart', 'dtend'}
        if (not isinstance(row, dict) or set(row) != {'kind', 'data', 'event_id', 'etag'}
                or row.get('kind') not in {'class', 'preparation'}
                or not isinstance(row.get('data'), dict) or not required_data.issubset(row['data'])
                or row['data'].get('uid') != uid
                or not isinstance(row.get('event_id'), str) or not row['event_id']
                or not isinstance(row.get('etag'), str) or not row['etag']):
            return False
        data = row['data']
        if (any(not isinstance(data.get(key), str) or not data[key]
                for key in ('system_block_id', 'system_operation_id', 'system_source_event_id'))
                or any(not isinstance(data.get(key), str) for key in ('summary', 'description', 'location'))
                or not isinstance(data.get('dtstart'), str) or not isinstance(data.get('dtend'), str)):
            return False
        try:
            start, end = datetime.fromisoformat(data['dtstart']), datetime.fromisoformat(data['dtend'])
            return start.tzinfo is not None and end.tzinfo is not None and start < end
        except (ValueError, TypeError):
            return False

    def rows(self, operation, events):
        rows = {event.id: {'kind': 'class', 'data': encode(self.app.classes.event_data(event))}
                for event in events}
        for block in operation.blocks:
            data = self.app.projector._event_data(block, operation)
            rows[block.id] = {'kind': 'preparation', 'data': encode({
                key: getattr(data, key) for key in ('uid', 'system_block_id', 'system_source_event_id',
                    'system_operation_id', 'summary', 'description', 'location', 'dtstart', 'dtend', 'event_type')})}
        return rows

    def capture(self, operation, events, calendar_id):
        """Record only projections reread after successful initial publication."""
        rows = self.rows(operation, events)
        pairs = (self.app.adapter.get_event_pairs(calendar_id, dict.fromkeys(rows))
                 if callable(getattr(self.app.adapter, 'get_event_pairs', None)) else None)
        for uid, row in rows.items():
            remote = pairs[uid][0] if pairs is not None else self.app.adapter.get_event_by_uid(calendar_id, uid, strict=True)
            if not self.matches(remote, row['data']) or not remote.get('etag'):
                raise PlanConflict('Calendar не подтвердил опубликованный план и версии событий.')
            row.update(event_id=remote['id'], etag=remote.get('etag'))
        operation.published_plan = {'version': operation.version, 'calendar_id': calendar_id, 'rows': rows}

    @staticmethod
    def _interval(remote):
        try:
            start = datetime.fromisoformat(remote['start']['dateTime'].replace('Z', '+00:00'))
            end = datetime.fromisoformat(remote['end']['dateTime'].replace('Z', '+00:00'))
            if start.tzinfo and end.tzinfo and start < end:
                return start, end
        except (KeyError, TypeError, ValueError):
            pass
        raise PlanConflict('Время Calendar неоднозначно или событие на весь день; нужен оператор.')

    def _remote(self, calendar, uid, row, *, pair=None, attempted_data=None):
        """A UID lookup alone cannot prove that the saved Google event survived."""
        if pair is not None:
            by_uid, by_id = pair
        else:
            by_uid = self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
            if hasattr(self.app.adapter, 'get_event_by_id'):
                by_id = self.app.adapter.get_event_by_id(calendar, row['event_id'], strict=True)
            else:
                # Synthetic adapters without ID reads still inspect the saved ID.
                matches = [item for item in self.app.adapter.list_events_in_calendar(calendar)
                           if item.get('id') == row['event_id']]
                if len(matches) > 1:
                    raise PlanConflict('Повторяющийся ID Calendar; нужен оператор.')
                by_id = matches[0] if matches else None
        if by_uid and by_uid.get('id') != row['event_id']:
            raise PlanConflict('UID Calendar теперь у другого события; нужен оператор.')
        if by_id and by_id.get('id') != row['event_id']:
            raise PlanConflict('ID Calendar изменился; нужен оператор.')
        expected = decode(row['data'])
        # A journaled class patch can migrate its source UID while retaining
        # the personal identity. Accept that transition only after BOTH lookup
        # routes prove the complete pending target on the saved Google event.
        if (attempted_data is not None
                and all(attempted_data.get(key) == row['data'][key]
                        for key in ('uid', 'system_block_id', 'system_operation_id'))
                and isinstance(attempted_data.get('system_source_event_id'), str)
                and attempted_data['system_source_event_id']
                and attempted_data['system_source_event_id'] != expected.system_source_event_id
                and by_uid and by_id and by_uid.get('etag')
                and by_uid['etag'] == by_id.get('etag')
                and self.matches(by_uid, attempted_data) and self.matches(by_id, attempted_data)):
            expected = decode(attempted_data)
        for candidate in (by_uid, by_id):
            if candidate is None:
                continue
            # Google tombstones may retain only ID and cancelled status.
            # Exact saved ID plus the deletion journal is the evidence; live
            # events must still prove every ownership marker below.
            if candidate.get('status') == 'cancelled':
                continue
            private = candidate.get('extendedProperties', {}).get('private', {})
            if (candidate.get('iCalUID') != uid
                    or private.get('personal_os_block_id') != expected.system_block_id
                    or private.get('personal_os_operation_id') != expected.system_operation_id
                    or private.get('personal_os_source_event_id') != expected.system_source_event_id):
                raise PlanConflict('UID или маркеры принадлежности Calendar изменились; нужен оператор.')
        if bool(by_uid) != bool(by_id):
            # A cancelled tombstone may be returned on one lookup route only.
            survivor = by_uid or by_id
            if survivor.get('status') != 'cancelled':
                raise PlanConflict('UID и ID Calendar расходятся; нужен оператор.')
        if by_uid and by_id and by_uid.get('status') != by_id.get('status'):
            raise PlanConflict('UID и ID Calendar расходятся; нужен оператор.')
        return by_uid, by_id

    def _resolution(self, uid, row, remote, by_id, now, horizon):
        if not row.get('etag'):
            raise PlanConflict('Нет сохранённой версии Calendar; решение остановлено.')
        deleted = (remote is None or remote.get('status') == 'cancelled') and (
            by_id is None or by_id.get('status') == 'cancelled')
        if deleted:
            if remote and remote.get('id') != row['event_id'] or by_id and by_id.get('id') != row['event_id']:
                raise PlanConflict('Удалённое событие заменено; нужен оператор.')
            if any(item and not item.get('etag') for item in (remote, by_id)):
                raise PlanConflict('Calendar не предоставил версию удалённого события.')
            # Confirmation must see the same absence/tombstone on each lookup
            # route. In particular, a tombstone ETag can change without the
            # status or event ID changing.
            def observed(item):
                return ({'id': item['id'], 'status': item['status'], 'etag': item['etag']}
                        if item is not None else None)
            return {'kind': 'deleted', 'observed': {'by_uid': observed(remote), 'by_id': observed(by_id)}}
        if not remote or not by_id or remote.get('status') == 'cancelled' or by_id.get('status') == 'cancelled':
            raise PlanConflict('UID и ID Calendar расходятся; нужен оператор.')
        if not remote.get('etag') or not by_id.get('etag') or remote['etag'] != by_id['etag']:
            raise PlanConflict('Calendar не предоставил согласованную версию события.')
        start, end = self._interval(remote)
        if start <= now or end > horizon:
            raise PlanConflict('Перенос в прошлом или вне горизонта планирования; нужен оператор.')
        data = deepcopy(row['data'])
        data['dtstart'], data['dtend'] = start.isoformat(), end.isoformat()
        if not self.matches(remote, data) or not self.matches(by_id, data):
            raise PlanConflict('Кроме времени изменены данные или маркеры события; нужен оператор.')
        if data == row['data']:
            raise PlanConflict('Изменилась версия без переноса времени; нужен оператор.')
        accepted = deepcopy(row)
        accepted['data'], accepted['etag'] = data, remote['etag']
        return {'kind': 'moved', 'row': accepted}

    def review_calendar(self):
        try:
            settings, now, events, signature, busy = self.app._inputs(allow_source_review=True)
            operations = list(self.app.operations.load_all().values())
            if len(operations) != 1 or not operations[0].published_plan:
                return self.app.reply('Нет проверенной опубликованной версии для разбора Calendar.')
            operation = operations[0]
            if operation.pending_plan_update or operation.projection_pending:
                if operation.pending_plan_update.get('homework_edit'):
                    return self.app.reply('Открой /update_schedule для проверки сохранённой записи подготовки. '
                                          'Если проверка покажет ручное изменение, обратись к оператору.')
                return self.app.reply('Сначала заверши начатое обновление или удаление плана.')
            base = operation.published_plan
            calendar = base['calendar_id']
            if calendar not in {item['id'] for item in self.app.adapter.list_visible_calendars()}:
                raise PlanConflict('Опубликованный календарь недоступен.')
            changes = {}
            for uid, row in base['rows'].items():
                remote, by_id = self._remote(calendar, uid, row)
                prior = base.get('manual_resolutions', {}).get(uid)
                if prior and prior['kind'] == 'deleted':
                    if not self.deleted(remote, row['event_id']) or not self.deleted(by_id, row['event_id']):
                        raise PlanConflict('Ранее удалённое событие снова появилось; нужен оператор.')
                    continue
                if (self.matches(remote, row['data']) and self.matches(by_id, row['data'])
                        and remote.get('etag') == row.get('etag') == by_id.get('etag')):
                    continue
                changes[uid] = self._resolution(uid, row, remote, by_id, now,
                                                settings.profile.planning_horizon_end(now))
            if not changes:
                return self.app.reply('Новых ручных переносов или удалений в Calendar нет.')
            self._safe_resolutions(base, changes, now, busy)
            payload = {'base_hash': digest(base), 'signature': signature, 'changes': changes,
                       'calendar_id': calendar}
            lines = [f'Ручные изменения Calendar, план v{operation.version} (без записи в Calendar):']
            for uid, decision in changes.items():
                old = decode(base['rows'][uid]['data'])
                kind = 'занятие' if base['rows'][uid]['kind'] == 'class' else 'подготовка'
                before = format_interval(old.dtstart, old.dtend, settings.profile.timezone)
                if decision['kind'] == 'moved':
                    new = decode(decision['row']['data'])
                    lines.append(f'↔ Перенесена {kind}: {old.summary}, {before} → '
                                 f'{format_interval(new.dtstart, new.dtend, settings.profile.timezone)}')
                else:
                    lines.append(f'− Удалена {kind}: {old.summary}, {before}')
                if kind == 'подготовка':
                    lines.append('  Для этого занятия новая подготовка автоматически не создастся.')
                elif decision['kind'] == 'deleted':
                    lines.append('  Занятие не восстановится; существующие связанные подготовки останутся без изменений.')
                else:
                    lines.append('  Подготовки будут пересчитаны отдельно с учётом нового времени занятия.')
            lines.append('Принятие сохранит решение локально. Пересчёт остальных событий — отдельный /weekly_preview.')
            token = uuid4().hex
            self.app.pending = (token, now + timedelta(minutes=10), 'calendar-resolution', payload, operation.id)
            return self.app.reply('\n'.join(lines), [[
                {'text': 'Принять ручные изменения', 'callback_data': 'pilot:apply:' + token},
                {'text': 'Отмена', 'callback_data': 'pilot:cancel'},
            ]])
        except PlanConflict as error:
            return self.app.reply(str(error))

    @staticmethod
    def _archived_deletion_observations(decision):
        observed = decision.get('observed')
        if (set(decision) not in ({'kind', 'observed'}, {'kind', 'observed', 'source_identity'})
                or not isinstance(observed, dict)
                or set(observed) != {'by_uid', 'by_id'}
                or any(item is not None and (
                    not isinstance(item, dict) or set(item) != {'id', 'status', 'etag'}
                    or not all(isinstance(item.get(key), str) and item.get(key)
                               for key in ('id', 'status', 'etag'))
                    or item.get('status') != 'cancelled'
                ) for item in observed.values())):
            raise PlanConflict('Решение об удалении без исходной строки неоднозначно; нужен оператор.')
        return observed

    @staticmethod
    def _archived_event_id(observed):
        saved = [item for item in observed.values() if item is not None]
        ids = {item['id'] for item in saved}
        if len(ids) != 1 or not all(item['id'].strip() and item['etag'].strip() for item in saved):
            raise PlanConflict('В архиве нет однозначной версии удалённого события; нужен оператор.')
        return ids.pop()

    def _stable_archived_observations(self, calendar, uid, event_id, observed):
        adapter = self.app.adapter
        read_pairs = getattr(adapter, 'get_event_pairs', None)

        def read_observations():
            if callable(read_pairs):
                by_uid, by_id = read_pairs(calendar, {uid: event_id}, require_matching_uid=True,
                                             retry_transient=False)[uid]
            else:
                by_uid = adapter.get_event_by_uid(calendar, uid, strict=True)
                by_id = adapter.get_event_by_id(calendar, event_id, strict=True)
            current = {'by_uid': by_uid, 'by_id': by_id}
            for route, candidate in current.items():
                if observed[route] is None and candidate is None:
                    continue
                if (observed[route] is None or not isinstance(candidate, dict)
                        or candidate.get('id') != event_id or candidate.get('status') != 'cancelled'
                        or candidate.get('iCalUID', uid) != uid
                        or not isinstance(candidate.get('etag'), str) or not candidate['etag'].strip()):
                    raise PlanConflict('Calendar вернул другие сведения об удалении; нужен оператор.')
            if by_uid and by_id and by_uid['etag'] != by_id['etag']:
                raise PlanConflict('Проверки Calendar по UID и ID вернули разные версии; повтори сверку позже.')
            return deepcopy(current)

        first = read_observations()
        if first != read_observations():
            raise PlanConflict('Отметка Calendar изменилась во время проверки; повтори сверку позже.')
        return {route: {**item, 'etag': first[route]['etag']} if item is not None else None
                     for route, item in observed.items()}

    def reconcile_archived_deletion(self, reference):
        self._require_access()
        if not re.fullmatch(r'[0-9a-fA-F]{12}', reference):
            raise PlanConflict('После /review_calendar archive укажи код архивной записи из 12 символов.')
        operations = list(self.app.operations.load_all().values())
        if len(operations) != 1 or operations[0].status != 'confirmed' or not operations[0].published_plan:
            raise PlanConflict('Для сверки нужен один проверенный опубликованный план.')
        operation = operations[0]
        if operation.pending_plan_update or operation.projection_pending or operation.pending_calendar_writes:
            raise PlanConflict('Сначала заверши начатое обновление или удаление плана.')
        base = operation.published_plan
        decisions = base.get('manual_resolutions', {})
        matches = [uid for uid in decisions if digest(uid)[:12] == reference.lower()]
        if len(matches) != 1:
            raise PlanConflict('По этому коду не удалось однозначно найти архивную отметку об удалении.')
        uid = matches[0]
        decision = decisions[uid]
        if uid in base['rows'] or not isinstance(decision, dict) or decision.get('kind') != 'deleted':
            raise PlanConflict('По этому коду нет принятой архивной отметки об удалении.')
        observed = self._archived_deletion_observations(decision)
        event_id = self._archived_event_id(observed)
        calendar = base['calendar_id']
        if not self.app._connected() or calendar not in {item['id'] for item in self.app._last_calendar_list}:
            raise PlanConflict('Опубликованный календарь недоступен.')
        refreshed = self._stable_archived_observations(calendar, uid, event_id, observed)
        if self.app.operations.load_all() != {operation.id: operation}:
            raise PlanConflict('Опубликованный план изменился во время проверки; повтори сверку позже.')

        # The caller holds the account operation lock. Persist the pause before
        # the refreshed journal becomes visible to the automatic updater.
        access = self.app.access
        state = access._state()
        if not state.get('resume_required'):
            state.update(resume_required=True, paused_at=self.app.now().isoformat())
            access._save(state)
        self.app.pending = None
        access.fresh_token = None
        if refreshed != observed:
            decision['observed'] = refreshed
            self.app.operations.save(operation)
            outcome = 'Архивная отметка об удалении сверена и сохранена локально.'
        else:
            outcome = 'Архивная отметка уже соответствует Calendar.'
        return self.app.reply(outcome + ' Открой /update_schedule для нового предпросмотра. '
                              'Фоновые обновления приостановлены до ручного возобновления.')

    def _safe_resolutions(self, base, changes, now, busy):
        decisions = {**base.get('manual_resolutions', {}), **changes}
        intervals = {}
        for uid, row in base['rows'].items():
            decision = decisions.get(uid, {})
            if decision.get('kind') == 'deleted':
                continue
            data = decode(decision.get('row', row)['data'])
            if uid in changes and decision['kind'] == 'moved':
                if data.dtstart <= now:
                    raise PlanConflict('Перенос уже в прошлом; нужен оператор.')
            intervals[uid] = (data.dtstart, data.dtend)
        for uid, decision in changes.items():
            if decision['kind'] != 'moved':
                continue
            start, end = intervals[uid]
            if any(other != uid and start < finish and end > begin
                   for other, (begin, finish) in intervals.items()):
                raise PlanConflict('Ручной перенос пересекается с опубликованным событием; нужен оператор.')
            owned = {(base['calendar_id'], row['event_id']) for row in base['rows'].values()}
            if any((item.calendar_id, item.event_id) not in owned and start < item.end and end > item.start
                   for item in busy):
                raise PlanConflict('Ручной перенос пересекается с другим событием; нужен оператор.')

    def accept_calendar(self, pending):
        self._require_access(pending)
        _, _, _, payload, operation_id = pending
        try:
            operation = self.app.operations.load(operation_id)
            if operation.pending_plan_update or operation.projection_pending or digest(operation.published_plan) != payload['base_hash']:
                raise PlanConflict('Версия плана изменилась. Нужен новый /review_calendar.')
            settings, now, events, signature, busy = self.app._inputs(allow_source_review=True)
            if signature != payload['signature'] or operation.published_plan['calendar_id'] != payload['calendar_id']:
                raise PlanConflict('Источник или настройки изменились. Нужен новый /review_calendar.')
            base = operation.published_plan
            calendar = base['calendar_id']
            for uid, row in base['rows'].items():
                remote, by_id = self._remote(calendar, uid, row)
                previous = base.get('manual_resolutions', {}).get(uid)
                if uid in payload['changes']:
                    fresh = self._resolution(uid, row, remote, by_id, now,
                                             settings.profile.planning_horizon_end(now))
                    if fresh != payload['changes'][uid]:
                        raise PlanConflict('Calendar изменился после review. Нужен новый /review_calendar.')
                elif previous and previous['kind'] == 'deleted':
                    if not self.deleted(remote, row['event_id']) or not self.deleted(by_id, row['event_id']):
                        raise PlanConflict('Calendar изменился после review. Нужен новый /review_calendar.')
                elif (not self.matches(remote, row['data']) or not self.matches(by_id, row['data'])
                      or remote.get('etag') != row.get('etag') or by_id.get('etag') != row.get('etag')):
                    raise PlanConflict('Calendar изменился после review. Нужен новый /review_calendar.')
            self._safe_resolutions(base, payload['changes'], now, busy)
            source_events = {event.id: event for event in self.app.snapshot.personal_events()}
            for uid, decision in payload['changes'].items():
                if base['rows'][uid]['kind'] == 'class':
                    source = source_events[uid]
                    decision['source_identity'] = {
                        'uid': source.university_event_uid,
                        'start': source.start_time.isoformat(), 'end': source.end_time.isoformat(),
                    }
                if decision['kind'] == 'moved':
                    base['rows'][uid] = deepcopy(decision['row'])
            base.setdefault('manual_resolutions', {}).update(deepcopy(payload['changes']))
            operation.content_hash = ''  # Separate approval for the remaining replan.
            self.app.operations.save(operation)
            return self.app.reply('Ручные изменения приняты и сохранены. Calendar не записывался. '
                                  'Открой /weekly_preview для отдельного пересчёта остальных событий.')
        except Exception as error:
            detail = str(error) if isinstance(error, PlanConflict) else 'Проверка источника или Calendar не завершена.'
            return self.app.reply(detail + ' Записи в Calendar не было; открой /review_calendar.')

    def validate(self, operation, payload=None, *, preview=False, preview_reads=None,
                 archived_etag_changes=None, local_checkpoint=False, identity_collection=None):
        base = operation.published_plan
        if not base:
            raise PlanConflict('У этого плана нет снимка опубликованной версии. Нужна проверка оператором; миграции нет.')
        calendar = base['calendar_id']
        # Identity is pinned, never rediscovered by a mutable calendar title.
        if preview_reads is None or calendar not in preview_reads:
            with preview_stage('calendar_plan_calendar_list'):
                listed = self.app.adapter.list_visible_calendars()
                if preview or local_checkpoint:
                    listed, _ = calendars_with_binding(self.app.adapter, listed, calendar)
                if calendar not in {item['id'] for item in listed}:
                    raise PlanConflict('Опубликованный календарь недоступен.')
            if preview_reads is not None:
                preview_reads[calendar] = {}
        desired = payload['rows'] if payload else base['rows']
        decisions = base.get('manual_resolutions', {})
        deleted = set()
        orphaned_deleted = set()
        for uid, decision in decisions.items():
            if not isinstance(decision, dict) or decision.get('kind') not in {'moved', 'deleted'}:
                raise PlanConflict('Журнал ручных решений повреждён или неизвестен; нужен оператор.')
            if decision['kind'] == 'moved':
                if set(decision) not in ({'kind', 'row'}, {'kind', 'row', 'source_identity'}):
                    raise PlanConflict('Журнал переноса повреждён или неизвестен; нужен оператор.')
                saved = decision.get('row')
                if saved is None and uid in base['rows']:
                    continue
                if not self._valid_saved_row(saved, uid):
                    raise PlanConflict('Решение о переносе без проверенной строки неоднозначно; нужен оператор.')
                continue
            deleted.add(uid)
            if uid in base['rows']:
                continue
            # Older accepted deletions can outlive their published row. Their
            # journal entry remains authoritative for exclusion. Its two
            # observations are the only baseline for checking the deleted event.
            self._archived_deletion_observations(decision)
            orphaned_deleted.add(uid)
        if orphaned_deleted.intersection(desired):
            raise PlanConflict('Удалённая идентичность снова появилась в плане; нужен оператор.')
        if not set(base['rows']).difference(deleted).issubset(desired):
            raise PlanConflict('Предложено удаление. Этот этап требует отдельного разрешения оператором.')
        remote_rows = {}
        rows = {**{uid: base['rows'][uid] for uid in deleted if uid in base['rows']}, **desired}
        pairs = None
        read_pairs = getattr(self.app.adapter, 'get_event_pairs', None)
        preview_pairs = getattr(self.app.adapter, 'get_preview_event_pairs', None) if preview else None
        if callable(read_pairs) or callable(preview_pairs):
            identities = {}
            for uid in rows:
                decision = base.get('manual_resolutions', {}).get(uid, {})
                old = decision.get('row') if decision.get('kind') == 'moved' else None
                old = old or base['rows'].get(uid)
                identities[uid] = old['event_id'] if old else None
            for uid in orphaned_deleted:
                observed = decisions[uid]['observed']
                identity = observed['by_uid'] or observed['by_id']
                identities[uid] = identity['id'] if identity else None
            if callable(preview_pairs):
                exact_uids = decisions.keys() | set((payload or {}).get('attempted', []))
                if preview_reads is None:
                    pairs = preview_pairs(calendar, identities, exact_uids=exact_uids)
                else:
                    observed = preview_reads[calendar]
                    missing = {uid: event_id for uid, event_id in identities.items()
                               if (uid, event_id) not in observed}
                    if missing:
                        if observed:
                            # The baseline is already verified. New rows need
                            # exact UID observations, not a second full scan.
                            fresh = read_pairs(calendar, missing)
                        else:
                            options = {}
                            if identity_collection and identity_collection[0] == calendar:
                                options['first_page'] = identity_collection[1]
                            fresh = preview_pairs(calendar, missing, exact_uids=exact_uids, **options)
                        observed.update(((uid, event_id), fresh[uid]) for uid, event_id in missing.items())
                    pairs = {uid: observed[(uid, event_id)] for uid, event_id in identities.items()}
            else:
                pairs = read_pairs(calendar, identities)
        for uid in orphaned_deleted:
            observed = decisions[uid]['observed']
            if pairs is not None:
                remote, by_id = pairs[uid]
            else:
                remote = self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                identity = observed['by_uid'] or observed['by_id']
                by_id = (self.app.adapter.get_event_by_id(calendar, identity['id'], strict=True)
                         if identity and callable(getattr(self.app.adapter, 'get_event_by_id', None)) else None)
            for route, candidate in (('by_uid', remote), ('by_id', by_id)):
                expected = observed[route]
                if candidate is None:
                    reason = 'запись об удалении исчезла' if expected is not None else None
                elif not isinstance(candidate, dict):
                    reason = 'Calendar вернул некорректную отметку об удалении'
                elif candidate.get('status') != 'cancelled':
                    reason = 'Calendar вернул активное событие'
                elif expected is None:
                    reason = 'Calendar вернул новую отметку об удалении'
                elif candidate.get('id') != expected['id']:
                    reason = 'изменился ID удалённого события'
                elif candidate.get('etag') != expected['etag']:
                    etag = candidate.get('etag')
                    if (archived_etag_changes is not None
                            and isinstance(etag, str) and etag.strip()
                            and expected['etag'].strip()
                            and all('iCalUID' not in item or item['iCalUID'] == uid
                                    for item in (remote, by_id) if isinstance(item, dict))):
                        # Only a read-only caller may collect drift for separate verification.
                        archived_etag_changes.add(uid)
                        continue
                    reason = 'изменилась версия отметки об удалении'
                else:
                    reason = None
                if reason:
                    source = decisions[uid].get('source_identity')
                    start = source.get('start', '') if isinstance(source, dict) else ''
                    reference = digest(uid)[:12]
                    raise PlanConflict(
                        'Ранее удалённая идентичность изменилась; нужен оператор. '
                        f'Запись {reference}, проверка {route}: {reason}. '
                        + (f'Начало исходного занятия: {start}.' if start else '')
                    )
        for uid, row in rows.items():
            old = base['rows'].get(uid)
            decision = base.get('manual_resolutions', {}).get(uid)
            if decision and decision.get('kind') == 'moved' and decision.get('row'):
                old = decision['row']
            if old:
                attempted_data = (row['data'] if payload and uid in payload.get('attempted', [])
                                  and old['kind'] == row['kind'] == 'class' and uid not in decisions else None)
                remote, by_id = self._remote(calendar, uid, old,
                    pair=pairs[uid] if pairs is not None else None, attempted_data=attempted_data)
            else:
                remote = pairs[uid][0] if pairs is not None else self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                by_id = None
            if uid in deleted:
                if not old.get('etag') or not self.deleted(remote, old['event_id']) or not self.deleted(by_id, old['event_id']):
                    raise PlanConflict('Принятое удаление изменилось в Calendar; нужен новый /review_calendar.')
                remote_rows[uid] = None
                continue
            if old is None and uid in base.get('attendance_deletions', {}):
                observation = (payload or {}).get('attendance_restores', {}).get(uid)
                restored = self.attendance_restore_remote(operation, uid, row, remote,
                    attempted=bool(payload and uid in payload.get('attempted', [])), observation=observation)
                if restored is not None:
                    if observation is None:
                        raise PlanConflict('Восстановление удалённого занятия требует нового preview.')
                    remote_rows[uid] = restored
                    continue
            if (old and not old.get('etag')) or (remote and not remote.get('etag')):
                raise PlanConflict('Calendar не предоставил версию события; запись остановлена.')
            attempted = payload and uid in payload.get('attempted', [])
            if old and remote and remote.get('id') != old['event_id']:
                raise PlanConflict('Идентичность события Calendar изменилась.')
            if old and by_id and remote and (by_id.get('etag') != remote.get('etag')
                                             or by_id.get('iCalUID') != uid):
                raise PlanConflict('UID и ID Calendar расходятся; нужен оператор.')
            if attempted and self.matches(remote, row['data']):
                pass  # A timeout/crash may follow a successful journaled write.
            elif old:
                if (not self.matches(remote, old['data'])
                        or old.get('etag') and remote.get('etag') != old['etag']):
                    raise PlanConflict('Ручное изменение или удаление в Calendar. Сохранено; открой /review_calendar.')
            elif remote is not None:
                raise PlanConflict('Новое событие столкнулось с существующим UID. Нужен разбор конфликта.')
            elif attempted:
                raise PlanConflict('Результат прежней вставки неоднозначен: событие отсутствует. Восстановление остановлено; нужен оператор.')
            remote_rows[uid] = remote
        return remote_rows

    @staticmethod
    def phase(row, now):
        data = decode(row['data'])
        return 'past' if data.dtend <= now else ('ongoing' if data.dtstart <= now else 'future')

    @classmethod
    def frozen_rows(cls, base, now):
        started = {uid for uid, row in base.get('rows', {}).items() if cls.phase(row, now) != 'future'}
        classes = {uid for uid in started if base['rows'][uid]['kind'] == 'class'}
        return started | {uid for uid, row in base.get('rows', {}).items()
                          if row['kind'] == 'preparation' and row['data']['system_source_event_id'] in classes
                          and not uid.startswith('learning-prep:')}

    @staticmethod
    def effective_events(base, events, *, published_times=False):
        """Apply protected Calendar decisions before deriving any busy time."""
        decisions = base.get('manual_resolutions', {})
        preferences = base.get('replacement_preferences', {})
        excluded = set(preferences.get('excluded', []))
        no_preparation = set(preferences.get('no_preparation', []))
        effective = []
        for event in events:
            decision = decisions.get(event.id, {})
            if decision.get('kind') == 'deleted' or event.id in excluded:
                continue
            if event.id in no_preparation:
                event = replace(event, metadata={**event.metadata, 'auto_preparation': False})
            span = preferences.get('class_moves', {}).get(event.id)
            if span and not decision:
                event = replace(event, start_time=datetime.fromisoformat(span[0]), end_time=datetime.fromisoformat(span[1]))
            row = decision.get('row') if decision.get('kind') == 'moved' else None
            if row is None and published_times:
                row = base.get('rows', {}).get(event.id)
            if row and row['kind'] == 'class':
                data = decode(row['data'])
                event = replace(event, start_time=data.dtstart, end_time=data.dtend)
            effective.append(event)
        return effective

    def learning_lessons(self, base, events):
        """Use effective lesson times for default deadlines, including manual moves."""
        if not hasattr(self.app, 'learning'):
            return []
        lessons = self.app.learning.store.lessons()
        effective = {event.id: event for event in events}
        decisions = base.get('manual_resolutions', {})
        for lesson in lessons:
            key = lesson.get('source_personal_id') or lesson['id']
            preferences = base.get('replacement_preferences', {})
            if decisions.get(key, {}).get('kind') == 'deleted' or key in preferences.get('excluded', []):
                lesson['active'] = False
            if key in preferences.get('no_preparation', []):
                lesson['auto_preparation'] = False
            if key in effective:
                event = effective[key]
                lesson.update(start=event.start_time.isoformat(), end=event.end_time.isoformat())
        for lesson, deadline in default_lesson_deadlines(lessons):
            lesson['due_at'] = deadline
        return lessons

    @staticmethod
    def learning_sources(lessons):
        managed = {row.get('source_personal_id') or row['id'] for row in lessons
                   if row['homework_state'] in {'assigned', 'none'} or row['completed']}
        for lesson in lessons:
            if (lesson['homework_state'] == 'assigned' and lesson.get('due_at')
                    and not lesson.get('attendance_opt_out') and lesson.get('auto_preparation', True)):
                managed.update(row.get('source_personal_id') or row['id'] for row in lessons
                               if row['course'].casefold() == lesson['course'].casefold()
                               and row['event_type'] == lesson['event_type']
                               and datetime.fromisoformat(row['start']) == datetime.fromisoformat(lesson['due_at']))
        return managed

    @staticmethod
    def check_preparation_conflicts(rows, now, deleted=()):
        active = {uid: (row, decode(row['data'])) for uid, row in rows.items() if uid not in deleted}
        for uid, (row, data) in active.items():
            if row['kind'] != 'preparation' or data.dtend <= now:
                continue
            for other, (_, interval) in active.items():
                if other != uid and data.dtstart < interval.dtend and data.dtend > interval.dtstart:
                    raise PlanConflict('Подготовка пересекается с занятием или другим блоком. '
                                       'Запись остановлена; нужен пересчёт свободного времени.')

    def build(self, operation, settings, now, events, signature, busy, *, preview_reads=None,
              archived_etag_changes=None, identity_collection=None, placement_candidate=None):
        with preview_stage('plan_baseline_check'):
            remotes = self.validate(operation, preview=archived_etag_changes is not None or preview_reads is not None,
                                    preview_reads=preview_reads,
                                    archived_etag_changes=archived_etag_changes,
                                    identity_collection=identity_collection)
        base = operation.published_plan
        calendar = base['calendar_id']
        if base.get('replacement_needs_publication') and not base['rows']:
            placement_cache = getattr(self.app, '_replacement_preparation_placement', None)
            if placement_cache is None:
                placement_cache = self.app._replacement_preparation_placement = PreparationPlacementCache()
            placement_cache.offer(placement_candidate)
            candidate, selected = self._personal_calendar_draft(
                operation, settings, now, events, busy, placement_cache=placement_cache)
            selected = [event for event in selected if event.start_time > now]
            candidate.blocks = [replace(block, status='confirmed') for block in candidate.blocks if block.start > now]
            if any(block.manual_conflict for block in candidate.blocks):
                error = PlanConflict('Ранее перенесённая подготовка пересекается с занятым временем.')
                error.preview_operation, error.preview_events = candidate, selected
                raise error
            candidate.id, candidate.version = operation.id, operation.version + 1
            candidate.content_hash, candidate.calendar_id = signature, calendar
            candidate.calendar_ids = dict(operation.calendar_ids)
            return {'base_hash': digest(base), 'signature': signature, 'rows': self.rows(candidate, selected),
                    'operation': DraftOperationStore._serialize(candidate), 'attempted': [], 'applied': {}}
        tpu_moves = set(getattr(self.app, 'verified_tpu_moves', {}))
        opted_out = {event.id for event in events
                     if event.metadata.get('attendance_choice') is False
                     and base['rows'].get(event.id, {}).get('kind') == 'class'
                     and event.id not in base.get('manual_resolutions', {})}
        opted_out.update(self.attendance_deletion_classes(operation, events, now))
        no_automatic_preparation = {event.id for event in events
                                    if event.metadata.get('auto_preparation') is False}
        frozen = (self.frozen_rows(base, now) - tpu_moves) | opted_out
        recovered_history = {uid for uid, item in base.get('recovery_history', {}).items()
                             if item.get('row', {}).get('kind') == 'class'}
        historical_classes = ({uid for uid in frozen - opted_out if base['rows'][uid]['kind'] == 'class'}
                              | recovered_history)
        decisions = base.get('manual_resolutions', {})
        deleted = {uid for uid, decision in decisions.items() if decision['kind'] == 'deleted'}
        effective = [event for event in self.effective_events(base, events)
                     if event.id not in historical_classes]
        with preview_stage('plan_learning_deadlines'):
            lessons = self.learning_lessons(base, effective)
        by_personal = {row.get('source_personal_id') or row['id']: row for row in lessons}
        protected_sources = {base['rows'][uid]['data']['system_source_event_id']
                             for uid in decisions if uid in base['rows']
                             and base['rows'][uid]['kind'] == 'preparation'}
        campus = AdaptivePreparationService(settings.profile)._university_commitments(
            effective, now, settings.profile.planning_horizon_end(now))
        owned = {(calendar, remote['id']) for remote in remotes.values() if remote}
        external = [event for event in busy if (event.calendar_id, event.event_id) not in owned]
        horizon = settings.profile.planning_horizon_end(now)
        commitments = [*settings.sleep_commitments(now, horizon),
                       *settings.routine_commitments(now, horizon, effective),
                       *CalendarAvailabilityService(self.app.adapter).hard_commitments(external)]
        estimates = self.app.learning.store.future_preparation_minutes(effective) if hasattr(self.app, 'learning') else {}
        effective_by_source = {event.id: event for event in effective if event.id in estimates}
        estimate_pins = set()
        for block in operation.blocks:
            event = effective_by_source.get(block.source_event_id)
            original = base['rows'].get(block.source_event_id)
            if (event and original and block.start > now and block.id in base['rows']
                    and not block.id.startswith(('learning-prep:', REMAINDER_PREFIX))
                    and event.start_time == decode(original['data']).dtstart
                    and block.end <= event.start_time
                    and not any(block.start < item.end and block.end > item.start for item in [*commitments, *campus])):
                estimate_pins.add(block.id)
        # Future homework belongs to its deadline, even when its originating
        # class has finished. Retain it only while the new source remains safe.
        replan_sources = set()
        reported_sources = self.app.learning.store.feedback_covered_sources() if hasattr(self.app, 'learning') else set()
        remainder_sources = {block.source_event_id for block in operation.blocks
                             if block.id.startswith(REMAINDER_PREFIX) and block.end > now
                             and not any(other.source_event_id == block.source_event_id and other.end > now
                                         and not other.id.startswith(REMAINDER_PREFIX)
                                         for other in operation.blocks)}
        for block in operation.blocks:
            if (not block.id.startswith('learning-prep:') or block.id in frozen | set(decisions)
                    or block.source_event_id in protected_sources | reported_sources or block.end <= now):
                continue
            lesson = by_personal.get(block.source_event_id)
            deadline = datetime.fromisoformat(lesson['due_at']) if lesson and lesson.get('due_at') else None
            if (deadline is None or block.end > deadline
                    or any(block.start < item.end and block.end > item.start for item in [*campus, *external])):
                replan_sources.add(block.source_event_id)
        pinned_preps = {uid for uid, row in base['rows'].items() if row['kind'] == 'preparation'
                        and (uid in frozen or uid in decisions
                             or row['data']['system_source_event_id'] in opted_out | no_automatic_preparation
                             or uid.startswith(REMAINDER_PREFIX)
                             or uid.startswith('learning-prep:') and row['data']['system_source_event_id'] not in replan_sources
                             or row['data']['system_source_event_id'] in deleted | protected_sources)
                        and uid not in deleted}
        pinned_preps.update(estimate_pins - deleted)
        selected = [event for event in effective if event.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
                    and now <= event.start_time < settings.profile.planning_horizon_end(now)]
        pause = timedelta(minutes=max(0, settings.profile.preparation_break_minutes))
        for uid in (pinned_preps | frozen) - deleted:
            data = decode(base['rows'][uid]['data'])
            if data.dtend > now:
                padding = pause if uid in estimate_pins or uid.startswith(REMAINDER_PREFIX) else timedelta(0)
                commitments.append(FixedCommitment(id='retained:' + uid, title=data.summary,
                                                   start=data.dtstart - padding, end=data.dtend + padding))
        # Moving a published class does not reopen its prior preparation.
        suppressed = deleted | historical_classes | tpu_moves | remainder_sources | self.learning_sources(lessons) | {
            item['row']['data']['system_source_event_id']
            for item in base.get('recovery_history', {}).values()
            if item.get('row', {}).get('kind') == 'class'
        } | {base['rows'][uid]['data']['system_source_event_id']
             for uid in (set(decisions) | pinned_preps) if uid in base['rows']
             and base['rows'][uid]['kind'] == 'preparation'}
        with preview_stage('plan_preparation_slots'):
            # Learned estimates apply to newly planned occurrences. When the
            # source is replanned, carry its already published duration.
            estimates.update({block.source_event_id: block.minutes for block in operation.blocks
                              if block.source_event_id in estimates
                              and not block.id.startswith(('learning-prep:', REMAINDER_PREFIX))})
            planner = AdaptivePreparationService(settings.profile, preparation_minutes=estimates) if estimates else AdaptivePreparationService(settings.profile)
            candidate = planner.build_draft(
                [event for event in effective if event.start_time < settings.profile.planning_horizon_end(now)],
                now=now + timedelta(minutes=15), fixed_commitments=commitments,
                completed_source_event_ids=suppressed)
        candidate.omitted_preparations = deepcopy(operation.omitted_preparations)
        if any(block.manual_conflict for block in candidate.blocks):
            error = PlanConflict('Подготовка пересекается с занятым временем. Обновление остановлено.')
            error.preview_operation = candidate
            error.preview_events = effective
            raise error
        # A missing draft slot is neither a cancellation nor permission to
        # delete a previously published preparation. Retain any such block
        # and let the normal checks reject actual overlaps.
        pinned_preps.update(block.id for block in operation.blocks
                            if block.id in base['rows'] and block.id not in deleted
                            and block.source_event_id in candidate.no_slot_reasons
                            and not block.id.startswith('learning-prep:'))
        old_blocks = {block.source_event_id: block for block in operation.blocks
                      if not block.id.startswith(('learning-prep:', REMAINDER_PREFIX))}
        candidate.blocks = [replace(block, status='confirmed', id=old_blocks[block.source_event_id].id
                                    if block.source_event_id in old_blocks else block.id)
                            for block in candidate.blocks]
        if replan_sources:
            moving = SimpleNamespace(lessons=lambda: [row for row in lessons
                if (row.get('source_personal_id') or row['id']) in replan_sources])
            fixed = [*commitments, *(FixedCommitment(id=block.id, title=block.title,
                                                   start=block.start, end=block.end) for block in candidate.blocks)]
            try:
                with preview_stage('plan_homework_slots'):
                    planned = plan_learning_preparations(moving, settings, now + timedelta(minutes=15), effective, fixed)
            except ValueError as error:
                raise PlanConflict(str(error)) from error
            for source in replan_sources:
                previous = sorted([block for block in operation.blocks if block.source_event_id == source
                                   and block.id not in pinned_preps], key=lambda block: block.start)
                targets = sorted([block for block in planned if block.source_event_id == source], key=lambda block: block.start)
                if len(targets) < len(previous):
                    raise PlanConflict('Нельзя потерять сохранённые блоки ДЗ при изменении источника; нужен пересчёт материалов.')
                candidate.blocks.extend(replace(block, id=previous[index].id if index < len(previous) else block.id)
                                        for index, block in enumerate(targets))
        candidate.blocks = self.app.learning.enrich_blocks(candidate.blocks) if hasattr(self.app, 'learning') else candidate.blocks
        for block in operation.blocks:
            if block.id in pinned_preps:
                data = decode(base['rows'][block.id]['data'])
                candidate.blocks.append(replace(block, start=data.dtstart, end=data.dtend,
                                                minutes=int((data.dtend - data.dtstart).total_seconds() / 60)))
        candidate.id, candidate.version = operation.id, operation.version + 1
        candidate.content_hash = signature
        candidate.calendar_id = calendar
        candidate.calendar_ids = dict(operation.calendar_ids)
        candidate.calendar_event_ids = dict(operation.calendar_event_ids)
        rows = self.rows(candidate, selected)
        for uid in frozen | pinned_preps | {uid for uid in decisions if decisions[uid]['kind'] == 'moved'}:
            if uid not in deleted:
                rows[uid] = deepcopy(decisions.get(uid, {}).get('row') or base['rows'][uid])
        missing = set(base['rows']) - deleted - rows.keys()
        if missing and not opted_out:
            raise PlanConflict('Из плана исчезли пары или подготовки. Удалений не будет; нужен разбор оператором.')
        if missing:
            # Attendance changes can change preparation groups or which
            # classes fit the horizon. A plan update has no deletion approval.
            for uid in sorted(missing):
                old = base['rows'][uid]
                if old['kind'] == 'class' and any(
                    row['kind'] == 'class' and row['data']['system_source_event_id'] == old['data']['system_source_event_id']
                    for row in rows.values()
                ):
                    raise PlanConflict('Занятие получило второй идентификатор. Нужна сверка, чтобы избежать дубля.')
                rows[uid] = deepcopy(old)
            candidate.blocks.extend(block for block in operation.blocks if block.id in missing)
        self.check_preparation_conflicts(rows, now, deleted)
        payload = {'base_hash': digest(operation.published_plan), 'signature': signature,
                'operation': DraftOperationStore._serialize(candidate), 'rows': rows,
                'attempted': [], 'applied': {}}
        if tpu_moves:
            payload['tpu_moves'] = sorted(tpu_moves)
        if opted_out:
            payload['retained_attendance_classes'] = sorted(opted_out)
        if missing:
            payload['retained_without_replacement'] = sorted(missing)
        return payload

    def guard(self, operation, payload, now, busy, *, preview=False, preview_reads=None,
              archived_etag_changes=None):
        if payload['base_hash'] != digest(operation.published_plan):
            raise PlanConflict('Версия опубликованного плана изменилась. Нужен новый preview.')
        remotes = self.validate(operation, payload, preview=preview, preview_reads=preview_reads,
                                archived_etag_changes=archived_etag_changes)
        self.check_preparation_conflicts(payload['rows'], now, {uid for uid, decision in
            operation.published_plan.get('manual_resolutions', {}).items() if decision['kind'] == 'deleted'})
        calendar = operation.published_plan['calendar_id']
        owned = {(calendar, remote['id']) for remote in remotes.values() if remote}
        for uid, row in payload['rows'].items():
            old = operation.published_plan['rows'].get(uid)
            if (operation.published_plan.get('replacement_needs_publication') and row['kind'] == 'class'
                    and self.app.classes.projection_state.get(uid).get('calendar_id') not in (None, calendar)):
                raise PlanConflict('У занятия есть привязка к другому календарю. Запись остановлена.')
            if uid in operation.published_plan.get('manual_resolutions', {}):
                decision = operation.published_plan['manual_resolutions'][uid]
                expected = decision.get('row', old)
                if row != expected:
                    raise PlanConflict('Принятое ручное решение изменилось в preview; нужен оператор.')
                continue
            data = decode(row['data'])
            verified_move = uid in payload.get('tpu_moves', ())
            if verified_move and not (old and old['kind'] == row['kind'] == 'class'
                                     and self.phase(old, now) == 'past'
                                     and getattr(self.app, 'verified_tpu_moves', {}).get(uid)
                                     == (data.system_source_event_id, data.dtstart, data.dtend)):
                raise PlanConflict('ТПУ больше не подтверждает перенос. Нужен новый предпросмотр.')
            if not old or old['data'] != row['data']:
                if data.dtstart <= now or old and decode(old['data']).dtstart <= now and not verified_move:
                    raise PlanConflict('Время изменяемого события уже наступило. Нужен разбор оператором.')
                conflict = next((item for item in busy
                                 if (item.calendar_id, item.event_id) not in owned
                                 and item.start < data.dtend and item.end > data.dtstart), None)
                if conflict is not None:
                    if conflict.calendar_id is None:
                        raise TutoringBusyConflict('Появилось пересечение с занятием по репетиторству. '
                                                  'Запись остановлена; нужен новый preview.')
                    raise CalendarBusyConflict('В Calendar появился конфликт. Запись остановлена; нужен новый preview.')
        return remotes

    def _verified_partial_checkpoint(self, operation):
        """Reconstruct only the effects of this journal that Calendar still proves."""
        journal = operation.pending_plan_update
        base = operation.published_plan
        conflict = 'Не удалось однозначно сверить частичную запись. Журнал сохранён; нужен оператор.'
        core = {'base_hash', 'signature', 'operation', 'rows', 'attempted', 'applied'}
        optional = {'tpu_moves', 'retained_attendance_classes', 'retained_without_replacement', 'attendance_restores'}
        if (operation.status != 'confirmed' or not operation.projection_pending
                or operation.pending_calendar_writes or not core.issubset(journal) or set(journal) - core - optional
                or journal.get('base_hash') != digest(base)):
            raise PlanConflict(conflict)
        rows, attempted, applied = journal['rows'], journal['attempted'], journal['applied']
        candidate = DraftOperationStore._deserialize(journal['operation'])
        if (candidate.id != operation.id or candidate.version != operation.version + 1
                or candidate.calendar_id != base['calendar_id']
                or not isinstance(attempted, list) or len(attempted) != len(set(attempted))
                or not isinstance(rows, dict) or not isinstance(applied, dict)
                or not set(attempted).issubset(rows) or not set(applied).issubset(rows)
                or not set(candidate.pending_calendar_writes).issubset(attempted)
                or set(candidate.pending_calendar_writes.values()) - {'insert', 'update'}
                or set(attempted).intersection(base.get('manual_resolutions', {}))
                or set(attempted).intersection(base.get('attendance_deletions', {}))):
            raise PlanConflict(conflict)

        # Exact lookups detect foreign UIDs, manual edits, deletions and ambiguous
        # unacknowledged inserts. In particular, absence after an insert is not
        # evidence that the insert never happened.
        archive_drift = set()
        remotes = self.validate(operation, journal, archived_etag_changes=archive_drift, local_checkpoint=True)
        checkpoint = deepcopy(operation)
        previous_archives = {}
        for uid in sorted(archive_drift):
            decision = checkpoint.published_plan['manual_resolutions'][uid]
            observed = self._archived_deletion_observations(decision)
            refreshed = self._stable_archived_observations(base['calendar_id'], uid,
                                                          self._archived_event_id(observed), observed)
            previous_archives[uid] = observed
            decision['observed'] = refreshed
        for uid, event_id in applied.items():
            if uid in base.get('manual_resolutions', {}):
                continue  # validate checked both routes against the saved decision.
            if (not remotes.get(uid) or remotes[uid]['id'] != event_id
                    or not self.matches(remotes[uid], rows[uid]['data'])):
                raise PlanConflict(conflict)
        identities = {uid: remotes[uid]['id'] for uid in attempted if remotes.get(uid)}
        if set(identities) != set(attempted):
            raise PlanConflict(conflict)
        reader = getattr(self.app.adapter, 'get_event_pairs', None)
        pairs = reader(base['calendar_id'], identities) if identities and callable(reader) else {}
        checkpoint_blocks = {item.id: item for item in checkpoint.blocks}
        target_blocks = {item.id: item for item in candidate.blocks}
        class_rows = {}
        previous_rows = {}
        for uid, event_id in identities.items():
            old = base['rows'].get(uid)
            target = rows[uid]
            row = {**target, 'event_id': event_id}
            by_uid, by_id = self._remote(base['calendar_id'], uid, old or row, pair=pairs.get(uid),
                attempted_data=target['data'] if old and target['kind'] == 'class' else None)
            verified = target if self.matches(by_uid, target['data']) else old
            if (not verified or not self.matches(by_id, verified['data'])
                    or not self.matches(by_uid, verified['data'])
                    or by_uid.get('etag') != by_id.get('etag') or not by_uid.get('etag')
                    or by_uid['etag'] != remotes[uid]['etag']
                    or old and (old['event_id'] != event_id or old['kind'] != target['kind'])
                    or verified is old and by_uid['etag'] != old['etag']):
                raise PlanConflict(conflict)
            saved = {**verified, 'event_id': event_id, 'etag': by_uid['etag']}
            if not self._valid_saved_row(saved, uid):
                raise PlanConflict(conflict)
            if saved != old:
                previous_rows[uid] = deepcopy(old)
            checkpoint.published_plan['rows'][uid] = saved
            if saved['kind'] == 'class':
                state = self.app.classes.projection_state.get(uid)
                if (state.get('calendar_id') not in (None, base['calendar_id'])
                        or state.get('event_id') not in (None, event_id)
                        or state.get('pending') not in (None, 'insert', 'update') or state.get('override')):
                    raise PlanConflict(conflict)
                class_rows[uid] = saved
            elif verified is target:
                block = target_blocks.get(uid)
                if not block:
                    raise PlanConflict(conflict)
                expected = self.app.projector._event_data(block, candidate)
                if encode({key: getattr(expected, key) for key in saved['data']}) != saved['data']:
                    raise PlanConflict(conflict)
                checkpoint_blocks[uid] = deepcopy(block)
                checkpoint.calendar_event_ids[uid] = event_id

        checkpoint.blocks = list(checkpoint_blocks.values())
        history = checkpoint.published_plan.setdefault('recovery_history', {})
        receipt = 'partial-update-' + digest(journal)
        if receipt in history:
            raise PlanConflict(conflict)
        history[receipt] = {'kind': 'verified-partial-update', 'journal': deepcopy(journal),
                            'previous_rows': previous_rows, 'previous_version': operation.version,
                            'previous_signature': operation.content_hash, 'previous_archives': previous_archives}
        checkpoint.published_plan['partial_checkpoint_review_required'] = True
        checkpoint.version = candidate.version
        checkpoint.published_plan['version'] = checkpoint.version
        checkpoint.content_hash = ''  # Recalculate current inputs on the next preview.
        checkpoint.pending_plan_update = {}
        checkpoint.projection_pending = False
        return checkpoint, class_rows

    def preview_partial_checkpoint(self, operation, signature, now):
        try:
            checkpoint, _ = self._verified_partial_checkpoint(operation)
        except Exception as error:
            self.app.pending = None
            detail = str(error) if isinstance(error, PlanConflict) else 'Сверка прерванной записи не завершена.'
            return self.app.reply(detail + ' Старый журнал сохранён.')
        token = uuid4().hex
        self.app.pending = (token, now + timedelta(minutes=10), 'partial-checkpoint',
                            (signature, digest(DraftOperationStore._serialize(checkpoint))), operation.id)
        return self.app.reply('Расписание изменилось после частичной записи. '
            f'Сверены прежние попытки записи: {len(operation.pending_plan_update["attempted"])}. '
            'Сохрани результат сверки, чтобы рассчитать план по текущему расписанию. '
            'События в Google Calendar останутся на своих местах.', [[
                {'text': 'Сверить частичную запись', 'callback_data': 'pilot:apply:' + token},
                {'text': 'Отмена', 'callback_data': 'pilot:cancel'}]])

    def _personal_calendar_draft(self, operation, settings, now, events, busy, *, placement_cache=None,
                                 placement_only=False):
        base = operation.published_plan
        horizon = settings.profile.planning_horizon_end(now)
        zone = ZoneInfo(settings.profile.timezone)
        decisions = base.get('manual_resolutions', {})
        deleted = {uid for uid, decision in decisions.items() if decision['kind'] == 'deleted'}
        preferences = base.get('replacement_preferences', {})
        excluded = (deleted | set(preferences.get('excluded', ()))
                    | (set(base.get('source_resolutions', ())) - base['rows'].keys()))
        effective = [replace(event, start_time=event.start_time.astimezone(zone), end_time=event.end_time.astimezone(zone))
                     for event in self.effective_events(base, events)
                     if event.id not in excluded and event.end_time > now and event.start_time < horizon
                     and event.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED,
                                         PersonalEventState.EXPECTED}
                     and str(event.metadata.get('source_status', '')).casefold() != 'cancelled']
        selected = [event for event in effective
                    if event.state in {PersonalEventState.CONFIRMED, PersonalEventState.MOVED}
                    and event.metadata.get('attendance_choice') is not False]
        excluded.update(event.id for event in events if event.state in {
            PersonalEventState.CANCELLED, PersonalEventState.POSSIBLY_CANCELLED, PersonalEventState.NEEDS_REVIEW}
            or event.metadata.get('attendance_choice') is False
            or str(event.metadata.get('source_status', '')).casefold() == 'cancelled'
            or event.metadata.get('auto_preparation') is False)
        lessons = self.learning_lessons(base, effective)
        suppressed = (self.learning_sources(lessons) | excluded | set(operation.completed_source_event_ids)
                      | self.app.learning.store.feedback_covered_sources())
        estimates = self.app.learning.store.future_preparation_minutes(effective)
        planner = AdaptivePreparationService(settings.profile, preparation_minutes=estimates)
        fixed = [*CalendarAvailabilityService(self.app.adapter).hard_commitments(busy),
                 *settings.sleep_commitments(now, horizon), *settings.routine_commitments(now, horizon, effective)]
        campus = planner._university_commitments(effective, now, horizon)
        pinned = []
        pinned_sources = set(preferences.get('no_preparation', ())) | {base['rows'][uid]['data']['system_source_event_id']
                          for uid in deleted | set(operation.manually_deleted_block_ids)
                          if base['rows'].get(uid, {}).get('kind') == 'preparation'}
        personal_blocks = {block.id: block for block in operation.blocks}
        for uid, item in preferences.get('pinned', {}).items():
            personal_blocks.setdefault(uid, DraftOperationStore._deserialize_block(item))
        for block in personal_blocks.values():
            uid, source = block.id, block.source_event_id
            decision = decisions.get(uid, {})
            if uid in deleted or uid in operation.manually_deleted_block_ids:
                pinned_sources.add(source)
                continue
            if source in excluded:
                continue
            moved = decision.get('row') if decision.get('kind') == 'moved' else None
            if moved is None and decision.get('kind') == 'moved':
                moved = base['rows'].get(uid)
            override = operation.manual_calendar_overrides.get(uid)
            if moved:
                data = decode(moved['data'])
                start, end = data.dtstart, data.dtend
            elif override:
                start, end = datetime.fromisoformat(override['start']), datetime.fromisoformat(override['end'])
            elif uid in preferences.get('pinned', {}) or uid.startswith(REMAINDER_PREFIX):
                start, end = block.start, block.end
            else:
                continue
            pinned_sources.add(source)
            if end <= now or start >= horizon:
                continue
            start, end = start.astimezone(zone), end.astimezone(zone)
            conflict = any(start < item.end and end > item.start for item in [*fixed, *campus])
            pinned.append(replace(block, start=start, end=end, minutes=int((end - start).total_seconds() / 60),
                                  manual_conflict=conflict))
            fixed.append(FixedCommitment(id='retained:' + uid, title=block.title, start=start, end=end))

        # A visible event is busy even if its title resembles a previous publication.
        # The old journal never supplies a provider receipt in this path.
        planning_start = now + timedelta(minutes=15)
        candidate = planner.build_draft(effective, now=planning_start, fixed_commitments=fixed,
                                        completed_source_event_ids=suppressed | pinned_sources,
                                        placement_cache=placement_cache)
        if placement_only:
            return
        candidate.omitted_preparations = deepcopy(operation.omitted_preparations)
        candidate.blocks.extend(pinned)
        assigned = (row for row in lessons if row['active'] and not row['completed']
                    and row['homework_state'] == 'assigned' and row.get('due_at')
                    and row.get('auto_preparation', True) and not row.get('attendance_opt_out'))
        for lesson in sorted(assigned, key=lambda row: datetime.fromisoformat(row['due_at'])):
            source = lesson.get('source_personal_id') or lesson['id']
            if source in excluded | pinned_sources or datetime.fromisoformat(lesson['due_at']) > horizon:
                continue
            try:
                blocks = plan_learning_preparations(SimpleNamespace(lessons=lambda: [lesson]), settings,
                    planning_start, effective, fixed, existing_blocks=candidate.blocks)
            except ValueError as error:
                candidate.no_slot_reasons[source] = str(error)
            else:
                candidate.blocks.extend(blocks)
        candidate.blocks = self.app.learning.enrich_blocks(candidate.blocks)
        return candidate, selected

    def preview_unavailable_calendar(self, operation, settings, now, events, busy, *, signature=None):
        """Calculate a personal schedule without treating an unreachable Calendar as empty."""
        self.app.pending = None
        preferences = self._replacement_preferences(operation, self.app.classes.projection_state.rows)
        personal = replace(operation, published_plan={**operation.published_plan, 'replacement_preferences': preferences})
        candidate, selected = self._personal_calendar_draft(personal, settings, now, events, busy)
        notice = ('План рассчитан по текущему расписанию и занятости в доступных календарях. '
                  'Прежний календарь Google недоступен. Какие события успели записаться, проверить пока нельзя. '
                  'Старый журнал сохранён. Для сверки и публикации восстанови доступ к прежнему календарю '
                  'в подключённом Google-аккаунте и открой /update_schedule.')
        if preferences['unresolved_preparations']:
            notice += ' ' + _UNKNOWN_PREPARATION_NOTICE
        response = self.app.plan_ui.render(candidate, selected, status=notice)
        if notice not in response['text']:
            # The normal renderer prioritizes unresolved preparation diagnostics.
            response['text'] += '\n' + notice
            self.app.plan_ui.view['summary'] = response['text']
        if signature is not None and callable(getattr(self.app.adapter, 'create_replacement_calendar', None)):
            token = uuid4().hex
            receipt = {'signature': signature, 'operation': digest(DraftOperationStore._serialize(operation)),
                       'projections': digest(self.app.classes.projection_state.rows)}
            self.app.pending = (token, now + timedelta(minutes=10), 'replace-missing-calendar', receipt, operation.id)
            response['text'] += ('\nМожно создать отдельный пустой календарь Google. '
                                 'Старый журнал останется в архиве. Для записи занятий понадобится второе подтверждение.')
            self.app.plan_ui.view['summary'] = response['text']
            self.app.plan_ui.view['replacement'] = token
            response['buttons'].insert(0, [{'text': 'Создать новый календарь', 'callback_data': 'pilot:apply:' + token}])
        return response

    def _replacement_preferences(self, operation, projections):
        """Carry personal choices separately from Google receipts for the lost calendar."""
        base, journal = operation.published_plan, operation.pending_plan_update
        previous = base.get('replacement_preferences', {})
        excluded = set(previous.get('excluded', [])) | (set(base.get('source_resolutions', [])) - base['rows'].keys())
        excluded.update(uid for uid, item in base.get('recovery_history', {}).items()
                        if uid not in base['rows'] and item.get('row', {}).get('kind') == 'class')
        no_preparation = set(previous.get('no_preparation', []))
        unresolved = set(previous.get('unresolved_preparations', []))
        moves, pinned = deepcopy(previous.get('class_moves', {})), deepcopy(previous.get('pinned', {}))
        ignored = set(operation.manually_deleted_block_ids)
        if journal.get('kind') == 'delete':
            ignored.update(journal['rows'])
        ignored.update(uid for uid, decision in base.get('manual_resolutions', {}).items() if decision['kind'] == 'deleted')
        blocks = {block.id: block for block in [*operation.previous_blocks, *operation.retired_blocks,
                                                *operation.retained_blocks, *operation.blocks]}
        active_block_ids = {block.id for block in operation.blocks}
        for uid in ignored:
            row = (base['rows'].get(uid) or base.get('recovery_history', {}).get(uid, {}).get('row')
                   or journal.get('rows', {}).get(uid) or journal.get('removed', {}).get(uid) or {})
            if row.get('kind') == 'preparation':
                no_preparation.add(row['data']['system_source_event_id'])
            elif uid in blocks:
                no_preparation.add(blocks[uid].source_event_id)
            elif uid in pinned:
                no_preparation.add(pinned[uid]['source_event_id'])
            elif uid in operation.manually_deleted_block_ids or uid.startswith(('prep:', 'learning-prep:', REMAINDER_PREFIX)):
                try:
                    lesson = self.app.learning.store.preparation_context(uid)['lesson']
                except KeyError:
                    # This legacy placement hash does not identify a lesson. It could
                    # belong to an occurrence in the old publication, never to a new one.
                    unresolved.add(uid)
                    for rows in (base['rows'], journal.get('rows', {})):
                        no_preparation.update(key if row['kind'] == 'class' else row['data']['system_source_event_id']
                                              for key, row in rows.items())
                    no_preparation.update(block.source_event_id for block in blocks.values())
                else:
                    no_preparation.add(lesson.get('source_personal_id') or lesson['id'])
            else:
                excluded.add(uid)
            pinned.pop(uid, None)
        for uid, projection in projections.items():
            if (projection.get('calendar_id') != base['calendar_id']
                    and not (projection.get('calendar_id') is None and uid in base['rows']
                             and projection.get('event_id') == base['rows'][uid].get('event_id'))):
                continue
            if projection.get('override') in {'cancelled', 'deleted', 'moved'}:
                if base.get('manual_resolutions', {}).get(uid, {}).get('kind') != 'moved':
                    excluded.add(uid)  # An old checkpoint alone cannot prove the moved time.
        for uid, decision in base.get('manual_resolutions', {}).items():
            if decision['kind'] != 'moved' or uid in ignored:
                continue
            row = decision.get('row') or base['rows'][uid]
            data = row['data']
            if row['kind'] == 'class':
                moves[uid] = [data['dtstart'], data['dtend']]
            elif uid in blocks:
                pinned[uid] = {**DraftOperationStore._serialize_block(blocks[uid]), 'start': data['dtstart'], 'end': data['dtend']}
        for uid, block in blocks.items():
            if uid in ignored or uid in pinned or uid not in active_block_ids:
                continue
            override = operation.manual_calendar_overrides.get(uid)
            if override or uid.startswith(REMAINDER_PREFIX):
                pinned[uid] = DraftOperationStore._serialize_block(block)
                if override:
                    pinned[uid].update(start=override['start'], end=override['end'])
        return {'excluded': sorted(excluded), 'no_preparation': sorted(no_preparation),
                'class_moves': moves, 'pinned': pinned, 'unresolved_preparations': sorted(unresolved)}

    def confirm_calendar_replacement(self, pending):
        """Create only the new collection. Publish its events through an ordinary later confirmation."""
        from services.class_calendar_recovery import _save

        self._require_access(pending)
        _, _, _, proposal, operation_id = pending
        path = self.app.directory / 'calendar-replacements.json'
        try:
            operation = self.app.operations.load(operation_id)
            base = operation.published_plan
            before = DraftOperationStore._serialize(operation)
            state = self.app.classes.projection_state
            _, _, _, signature, _ = self.app._source_only_inputs(allow_source_review=True, allow_replacement_review=True)
            if (signature != proposal['signature'] or digest(before) != proposal['operation']
                    or digest(state.rows) != proposal['projections']):
                raise PlanConflict('Расписание, журнал или отметки занятий изменились. Открой новый /update_schedule.')
            old = base['calendar_id']
            if not old or self.app.adapter.calendar_is_accessible(old) is not False:
                raise PlanConflict('Недоступность прежнего календаря больше не подтверждается. Открой /update_schedule.')
            ledger = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'version': 1, 'records': {}}
            if ledger.get('version') != 1:
                raise PlanConflict('Версия архива замены календаря неизвестна.')
            key = digest([operation.id, old])
            record = ledger['records'].get(key)
            if record is None:
                record = ledger['records'][key] = {'marker': uuid4().hex, 'operation_before': before,
                    'projections_before': deepcopy(state.rows), 'creation_requested': False, 'new_id': None}
                _save(path, ledger)
            if record['operation_before'] != before:
                raise PlanConflict('Операция отличается от архива начатой замены. Нужна проверка оператором.')
            prior = record['projections_before']
            # Remove only receipts proved to belong to this university binding. Preserve other calendars.
            cleared = {uid: row for uid, row in prior.items() if row.get('calendar_id') != old
                       and not (row.get('calendar_id') is None and uid in base['rows']
                                and row.get('event_id') == base['rows'][uid].get('event_id'))}
            if state.rows != prior and state.rows != cleared:
                raise PlanConflict('Отметки занятий изменились после начала замены. Нужна повторная сверка.')
            preferences = self._replacement_preferences(operation, prior)
            if not record['new_id']:
                allow_create = not record['creation_requested']
                def before_create():
                    record['creation_requested'] = True
                    _save(path, ledger)
                try:
                    new_id = self.app.adapter.create_replacement_calendar('Personal University Schedule', record['marker'],
                        allow_create=allow_create, before_create=before_create)
                except Exception as error:
                    from adapters.google_calendar_adapter import CalendarCreationRejected
                    if not isinstance(error, CalendarCreationRejected) or not allow_create:
                        raise
                    # Only an explicit rejection of this POST proves the reservation is reusable.
                    record['creation_requested'] = False
                    _save(path, ledger)
                    raise PlanConflict('Google отклонил создание календаря. Проверь доступ и повтори '
                                       '/update_schedule для нового подтверждения.') from error
                if not isinstance(new_id, str) or not new_id or new_id == old:
                    raise PlanConflict('Google не подтвердил идентификатор нового календаря.')
                record['new_id'] = new_id
                _save(path, ledger)
            new_id = record['new_id']
            if new_id == old or self.app.adapter.calendar_is_accessible(new_id) is not True:
                raise PlanConflict('Новый календарь пока недоступен. Повтори /update_schedule для сверки.')
            active = DraftOperation(id=operation.id, version=operation.version + 1, blocks=[], status='confirmed',
                calendar_id=new_id, calendar_ids={CalendarRoute.STUDY.value: new_id},
                completed_source_event_ids=list(operation.completed_source_event_ids),
                omitted_preparations=deepcopy(operation.omitted_preparations))
            active.published_plan = {'version': active.version, 'calendar_id': new_id, 'rows': {},
                'replacement_preferences': preferences, 'source_resolutions': sorted(preferences['excluded']),
                'replacement_needs_publication': True, 'partial_checkpoint_review_required': True}
            if state.rows != cleared:
                state.rows = deepcopy(cleared)
                try:
                    state._save()
                except BaseException:
                    state.rows = deepcopy(prior)
                    raise
            self.app.operations.save(active)
            return self.app.reply('Новый календарь готов. Старый журнал и отметки сохранены в архиве. '
                                  'Для записи занятий и подготовок открой /update_schedule и подтверди план.',
                                  [[{'text': 'Показать план', 'callback_data': 'main:plan'}]])
        except Exception as error:
            detail = str(error) if isinstance(error, PlanConflict) else 'Замена календаря не завершена. Повтори /update_schedule для сверки.'
            return self.app.reply(detail + ' Занятия и подготовки не записаны.')

    def confirm_partial_checkpoint(self, pending):
        self._require_access(pending)
        _, _, _, (expected_signature, expected_digest), operation_id = pending
        try:
            operation = self.app.operations.load(operation_id)
            _, _, _, signature, _ = self.app._source_only_inputs(
                allow_source_review=True, allow_replacement_review=True)
            if not self._signature_matches(expected_signature, signature):
                raise PlanConflict('Расписание снова изменилось. Открой новый предпросмотр.')
            checkpoint, class_rows = self._verified_partial_checkpoint(operation)
            if (digest(DraftOperationStore._serialize(checkpoint)) != expected_digest
                    or self.app.operations.load(operation_id) != operation):
                raise PlanConflict('Результат сверки изменился. Открой новый предпросмотр.')
            # Persist verified class receipts first. A crash leaves the old
            # operation journal in place and these exact local writes can repeat.
            for uid, row in class_rows.items():
                self.app.classes.projection_state.put(uid, pending=None, event_id=row['event_id'],
                    calendar_id=checkpoint.published_plan['calendar_id'],
                    start=row['data']['dtstart'], end=row['data']['dtend'])
            self.app.operations.save(checkpoint)
            return self.app.reply('Частичная запись сверена. Старый журнал сохранён. '
                                  'Открой /update_schedule для нового плана. Google Calendar не изменён.')
        except Exception as error:
            detail = str(error) if isinstance(error, PlanConflict) else 'Проверка не завершена. Повтори /update_schedule.'
            return self.app.reply(detail + ' Google Calendar не изменён.')

    @preview_stage('plan_render')
    def _replacement_plan_card(self, operation, payload, now, timezone, events, conflict=None):
        candidate = DraftOperationStore._deserialize(payload['operation'])
        selected = []
        zone = ZoneInfo(timezone)
        for event in events:
            row = payload['rows'].get(event.id)
            if row and row['kind'] == 'class':
                data = decode(row['data'])
                selected.append(replace(event, title=data.summary, start_time=data.dtstart.astimezone(zone),
                                        end_time=data.dtend.astimezone(zone)))
        selected.sort(key=lambda event: event.start_time)
        token = None if conflict or not payload['rows'] else uuid4().hex
        status = conflict or ('План для нового календаря готов. Проверь его по датам перед записью.'
                              if token else 'В выбранном периоде нет занятий для записи.')
        prefs = operation.published_plan.get('replacement_preferences', {})
        if prefs.get('unresolved_preparations'):
            status += ' ' + _UNKNOWN_PREPARATION_NOTICE
        result = self.app.plan_ui.render(candidate, selected, status=status, approval=token)
        if status not in result['text']:
            result['text'] += '\n' + status
            self.app.plan_ui.view['summary'] = result['text']
        self.app.pending = ((token, now + timedelta(minutes=10), 'plan-update', payload, operation.id)
                            if self.app.plan_ui.view['publishable'] else None)
        return result

    def preview(self, operation, settings, now, events, signature, busy, *, visible_calendars=(),
                replacement_empty=None, identity_collection=None, placement_candidate=None):
        if operation.pending_plan_update.get('kind') == 'delete':
            return self.app.reply('Удаление ещё не завершено. Открой /review_missing; не очищай журналы.')
        started_moves = []
        archived_etag_changes = set()
        timezone = settings.profile.timezone
        for uid, (start, end) in sorted(getattr(self.app, 'started_tpu_moves', {}).items(),
                                        key=lambda item: item[1][0]):
            old = decode(operation.published_plan['rows'][uid]['data'])
            started_moves.append(
                f'↔ Перенос ТПУ: {old.summary[:100]}, '
                f'{format_interval(old.dtstart, old.dtend, timezone)} → '
                f'{format_interval(start, end, timezone)}. Новое время уже наступило.')
        try:
            preview_reads = None
            if not operation.pending_plan_update and callable(getattr(self.app.adapter, 'get_preview_event_pairs', None)):
                # Each visible ID has already been read for this preview's availability check.
                preview_reads = {item['id']: {} for item in visible_calendars if item.get('id')}
            if not operation.pending_plan_update and self._signature_matches(operation.content_hash, signature):
                with preview_stage('calendar_plan_check'):
                    self.validate(operation, preview=True, preview_reads=preview_reads,
                                  archived_etag_changes=archived_etag_changes, identity_collection=identity_collection)
                notice = ''
                if operation.omitted_preparations:
                    notice = (f'\nС твоего согласия пропущено подготовок с прошедшим сроком: '
                              f'{len(operation.omitted_preparations)}. Пары сохранены; подготовки не отмечены выполненными.')
                missing = unplaced_preparation_lines(operation.no_slot_reasons, operation.published_plan['rows'],
                                                     settings.profile.timezone)
                if archived_etag_changes:
                    self.app.pending = None
                    # The normal unchanged-plan text can offer resuming automatic updates.
                    return self.app.reply('\n'.join([
                        'План уже опубликован. Изменений и повторных записей нет.' + notice,
                        *started_moves, *missing, _ARCHIVED_DELETION_PREVIEW_NOTICE,
                    ]))
                return self.app.reply('\n'.join(['Этот план уже опубликован. Изменений и повторных записей нет.' + notice,
                                                 *started_moves, *missing]))
            with preview_stage('build_plan'):
                payload = deepcopy(operation.pending_plan_update) or self.build(
                    operation, settings, now, events, signature, busy, preview_reads=preview_reads,
                    archived_etag_changes=archived_etag_changes, identity_collection=identity_collection,
                    placement_candidate=placement_candidate)
            if not self._signature_matches(payload['signature'], signature):
                if operation.pending_plan_update:
                    return self.preview_partial_checkpoint(operation, signature, now)
                raise PlanConflict('Источник изменился во время расчёта. Открой новый предпросмотр.')
            with preview_stage('calendar_plan_check'):
                base = operation.published_plan
                empty_probe = getattr(self.app.adapter, 'calendar_is_empty_for_preview', None)
                if (base.get('replacement_needs_publication') and not base['rows']
                        and not operation.pending_plan_update and preview_reads is not None):
                    if replacement_empty is None and callable(empty_probe):
                        replacement_empty = empty_probe(base['calendar_id'])
                    # One fresh empty collection (including deleted events) proves the
                    # absence of every proposed UID. Approval obtains fresh exact reads.
                    if replacement_empty is True:
                        with preview_stage('calendar_empty_confirmed'):
                            preview_reads[base['calendar_id']].update(
                                ((uid, None), (None, None)) for uid in payload['rows'])
                with preview_stage('calendar_attendance_restore_check'):
                    self.prepare_attendance_restores(operation, payload)
                try:
                    self.guard(operation, payload, now, busy, preview=True, preview_reads=preview_reads,
                               archived_etag_changes=archived_etag_changes)
                except CalendarBusyConflict as error:
                    if not base.get('replacement_needs_publication'):
                        raise
                    reason = ('Время в плане пересекается с занятием по репетиторству.'
                              if isinstance(error, TutoringBusyConflict)
                              else 'Время в плане пересекается с событием в доступном календаре.')
                    return self._replacement_plan_card(operation, payload, now, timezone, events,
                        reason + ' Проверь расписание по датам и устрани пересечение перед публикацией.')
            if base.get('replacement_needs_publication') and not operation.pending_plan_update:
                return self._replacement_plan_card(operation, payload, now, timezone, events)
            if (not archived_etag_changes and operation.pending_plan_update
                    and operation.pending_plan_update != payload):
                # A legacy interrupted insert may acquire exact restoration
                # evidence in this fresh preview. Keep its attempt history.
                operation.pending_plan_update = deepcopy(payload)
                self.app.operations.save(operation)
            phases = [self.phase(row, now) for uid, row in operation.published_plan['rows'].items()
                      if uid not in payload.get('tpu_moves', ())]
            lines = [f"Обновление плана v{operation.version} → v{payload['operation']['version']} (пока без записи):",
                     f"Сохранены без изменений: завершённые — {phases.count('past')}, текущие — {phases.count('ongoing')}.",
                     *started_moves]
            if operation.published_plan.get('replacement_preferences', {}).get('unresolved_preparations'):
                lines.append(_UNKNOWN_PREPARATION_NOTICE)
            lines.extend(unplaced_preparation_lines(payload['operation'].get('no_slot_reasons', {}), payload['rows'],
                                                   settings.profile.timezone))
            if payload.get('retained_attendance_classes'):
                lines.append('Ранее опубликованные занятия с отключённой посещаемостью и их подготовки '
                             'остаются в Calendar. Удаление можно проверить отдельно через /review_missing.')
            if payload.get('retained_without_replacement'):
                lines.append('Также сохранены опубликованные записи без нового интервала: '
                             f'{len(payload["retained_without_replacement"])}.')
            for uid, row in payload['rows'].items():
                old = operation.published_plan['rows'].get(uid)
                if uid in operation.published_plan.get('manual_resolutions', {}):
                    continue
                if old and row['data'] == old['data']:
                    continue
                target = decode(row['data'])
                after = format_interval(target.dtstart, target.dtend, settings.profile.timezone)
                if not old:
                    verb = 'Восстановить удалённое' if uid in payload.get('attendance_restores', {}) else 'Добавить'
                    lines.append(f'+ {verb}: {target.summary}, {after}')
                else:
                    before = decode(old['data'])
                    marker = '\nСтабильный ID личного события:' if row['kind'] == 'class' else '\n\nAI Calendar Operation:'
                    before_text = before.description.split(marker)[0]
                    after_text = target.description.split(marker)[0]
                    before_fields = {key: value for key, value in old['data'].items()
                                     if key != 'description'}
                    after_fields = {key: value for key, value in row['data'].items()
                                    if key != 'description'}
                    metadata_only = before_fields == after_fields and before_text == after_text
                    if metadata_only:
                        lines.append(f'Обновить служебную информацию: {target.summary}, {after} '
                                     '(время без изменений).')
                    else:
                        verb = 'Перенести' if row['kind'] == 'class' and before.dtstart != target.dtstart else 'Изменить'
                        lines.append(f'↔ {verb}: {before.summary}, '
                                     f'{format_interval(before.dtstart, before.dtend, settings.profile.timezone)}'
                                     f' → {target.summary}, {after}')
                        if before.location != target.location:
                            lines.append(f'  Место: {before.location or "—"} → {target.location or "—"}')
                    if before_text != after_text:
                        lines.append(f'  Описание: {before_text or "—"} → {after_text or "—"}')
            if operation.omitted_preparations:
                lines.append(f'Сохранены согласованные пропуски подготовок с прошедшим сроком: '
                             f'{len(operation.omitted_preparations)}. Они не отмечены выполненными.')
            lines.append('Удалений: 0. Ручные изменения не перезаписываются.')
            if operation.pending_plan_update:
                lines.append('Это продолжение частичной записи; уже записанное будет проверено без повторной записи.')
            if archived_etag_changes:
                self.app.pending = None
                lines.append(_ARCHIVED_DELETION_PREVIEW_NOTICE)
                return self.app.reply('\n'.join(lines))
            token = uuid4().hex
            self.app.pending = (token, now + timedelta(minutes=10), 'plan-update', payload, operation.id)
            return self.app.reply('\n'.join(lines), [[
                {'text': 'Подтвердить обновление', 'callback_data': 'pilot:apply:' + token},
                {'text': 'Отмена', 'callback_data': 'pilot:cancel'},
            ]])
        except PlanConflict as error:
            if hasattr(error, 'preview_operation'):
                self.app.pending = None
                response = self.app.plan_ui.render(error.preview_operation,
                    [event for event in error.preview_events if now <= event.start_time < settings.profile.planning_horizon_end(now)],
                    diagnostic_events=error.preview_events)
                moves = getattr(self.app, 'verified_tpu_moves', {})
                if moves:
                    timezone = settings.profile.timezone
                    lines = ['Переносы по расписанию ТПУ:']
                    for uid, (_, start, end) in sorted(moves.items(), key=lambda item: item[1][1])[:5]:
                        old = decode(operation.published_plan['rows'][uid]['data'])
                        lines.append(f'↔ Перенести: {old.summary[:100]}, '
                                     f'{format_interval(old.dtstart, old.dtend, timezone)} → '
                                     f'{format_interval(start, end, timezone)}')
                    if len(moves) > 5:
                        lines.append(f'Других переносов: {len(moves) - 5}.')
                    response['text'] = '\n'.join(lines) + '\n\n' + response['text']
                if started_moves:
                    response['text'] = '\n'.join(started_moves) + '\n\n' + response['text']
                return response
            return self.app.reply(str(error))

    def apply(self, pending, *, raise_on_error=False):
        self._require_access(pending)
        _, _, _, payload, operation_id = pending
        writing = False
        try:
            operation = self.app.operations.load(operation_id)
            if operation.published_plan.get('replacement_needs_publication'):
                settings, now, events, signature, busy = self.app._inputs(allow_source_review=True, allow_replacement_review=True)
            else:
                settings, now, events, signature, busy = self.app._inputs()
            if not self._signature_matches(payload['signature'], signature):
                raise PlanConflict('Данные изменились после preview. Нужен новый preview; записи не было.')
            if operation.pending_plan_update and operation.pending_plan_update != payload:
                raise PlanConflict('Сохранённая операция изменилась. Нужен новый preview.')
            remotes = self.guard(operation, payload, now, busy)
            operation.pending_plan_update = payload
            operation.projection_pending = True
            self.app.operations.save(operation)  # Journal before any remote mutation.
            writing = True
            candidate = DraftOperationStore._deserialize(payload['operation'])
            calendar = operation.published_plan['calendar_id']
            horizon = settings.profile.planning_horizon_end(now)
            def checkpoint(target):
                payload['operation'] = DraftOperationStore._serialize(target)
                self.app.operations.save(operation)
            for uid, row in payload['rows'].items():
                remote = remotes[uid]
                if uid in operation.published_plan.get('manual_resolutions', {}):
                    payload['applied'][uid] = row['event_id']
                    continue
                desired = decode(row['data'])
                if not self.matches(remote, row['data']):
                    # No-op rows need only the complete preflight/final checks.
                    # Before each actual mutation, however, refresh every row
                    # (including manual tombstones) and use the fresh version
                    # for this row's conditional write.
                    fresh_now = self.app.now()
                    fresh_busy = self.app.planning_busy(
                        fresh_now, settings.profile.planning_horizon_end(fresh_now))
                    remotes = self.guard(operation, payload, fresh_now, fresh_busy)
                    remote = remotes[uid]
                    if not self.matches(remote, row['data']):
                        if remote and not remote.get('etag'):
                            raise PlanConflict('Calendar не предоставил версию события; обновление остановлено.')
                        if uid not in payload['attempted']:
                            payload['attempted'].append(uid)
                        self.app.operations.save(operation)
                        action = 'update' if remote else 'insert'
                        event_id = remote['id'] if remote else None
                        etag = remote.get('etag') if remote else None
                        old = operation.published_plan['rows'].get(uid)
                        starts = [desired.dtstart] + ([decode(old['data']).dtstart]
                                                      if old and uid not in payload.get('tpu_moves', ()) else [])
                        before_write = lambda: self.app._check_write_time(starts, settings.profile, horizon)
                        if uid in payload.get('attendance_restores', {}):
                            from services.calendar.projection_state import restore_owned_verified

                            def before_restore():
                                _, current_now, _, current_signature, current_busy = self.app._inputs()
                                if not self._signature_matches(payload['signature'], current_signature):
                                    raise PlanConflict('Источник или посещаемость изменились. Восстановление остановлено.')
                                self.guard(operation, payload, current_now, current_busy)
                                before_write()

                            observation = payload['attendance_restores'][uid]
                            receipt = operation.published_plan['attendance_deletions'][uid]
                            restore_owned_verified(self.app.adapter, calendar, observation['event_id'], desired,
                                expected_etag=observation['etag'],
                                owns_cancelled=lambda event: self.matches_attendance_tombstone(event, receipt['row']),
                                matches_restored=lambda event: self.matches(event, row['data']),
                                before_write=before_restore)
                        elif row['kind'] == 'class':
                            self.app.classes._write_verified(calendar, uid, desired, action, event_id, expected_etag=etag, allow_insert_retry=False, before_write=before_write)
                        else:
                            block = next(block for block in candidate.blocks if block.id == uid)
                            self.app.projector._write_verified(candidate, block, calendar, desired, action,
                                                              event_id, checkpoint, expected_etag=etag, allow_insert_retry=False, before_write=before_write)
                        remote = self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                        if not self.matches(remote, row['data']):
                            raise PlanConflict('Результат записи не подтверждён.')
                candidate.pending_calendar_writes.pop(uid, None)
                payload['applied'][uid] = remote['id']
                if row['kind'] == 'preparation':
                    candidate.calendar_event_ids[uid] = remote['id']
                else:
                    self.app.classes.projection_state.put(uid, pending=None, event_id=remote['id'],
                                                          start=desired.dtstart.isoformat(), end=desired.dtend.isoformat(), override=None)
                checkpoint(candidate)
            # Verify the entire final result before marking the version published.
            final_rows = deepcopy(payload['rows'])
            for uid, decision in operation.published_plan.get('manual_resolutions', {}).items():
                if decision.get('kind') == 'deleted' and uid in operation.published_plan['rows']:
                    final_rows[uid] = deepcopy(operation.published_plan['rows'][uid])
            final_pairs = None
            if callable(getattr(self.app.adapter, 'get_event_pairs', None)):
                final_pairs = self.app.adapter.get_event_pairs(calendar, {
                    uid: payload['applied'].get(uid) or row.get('event_id')
                    for uid, row in final_rows.items()
                })
            for uid, row in final_rows.items():
                decision = operation.published_plan.get('manual_resolutions', {}).get(uid)
                if decision:
                    if decision['kind'] == 'deleted':
                        remote, by_id = self._remote(calendar, uid, row, pair=final_pairs[uid] if final_pairs is not None else None)
                        if not self.deleted(remote, row['event_id']) or not self.deleted(by_id, row['event_id']):
                            raise PlanConflict('Принятое удаление больше не подтверждается.')
                    else:
                        remote = final_pairs[uid][0] if final_pairs is not None else self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                        if (not self.matches(remote, row['data']) or remote.get('etag') != row['etag']
                                or remote.get('id') != row['event_id']):
                            raise PlanConflict('Принятый перенос изменился в Calendar.')
                    continue
                remote = final_pairs[uid][0] if final_pairs is not None else self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                if (not self.matches(remote, row['data']) or not remote.get('etag')
                        or remote['id'] != payload['applied'][uid]):
                    raise PlanConflict('Итоговый план не подтверждён; операция сохранена для проверки.')
                row.update(event_id=remote['id'], etag=remote.get('etag'))
            # Keep orphan deletion tombstones in the journal without inventing
            # a row or event ID that can no longer be proven.
            candidate.status, candidate.projection_pending = 'confirmed', False
            candidate.published_plan = {'version': candidate.version, 'calendar_id': calendar, 'rows': final_rows,
                                        'source_resolutions': operation.published_plan.get('source_resolutions', []),
                                        'manual_resolutions': deepcopy(operation.published_plan.get('manual_resolutions', {})),
                                        'recovery_history': deepcopy(operation.published_plan.get('recovery_history', {})),
                                        'attendance_deletions': {uid: deepcopy(receipt) for uid, receipt in
                                            operation.published_plan.get('attendance_deletions', {}).items()
                                            if uid not in final_rows}}
            if operation.published_plan.get('projected_feedback_remainders'):
                candidate.published_plan['projected_feedback_remainders'] = deepcopy(
                    operation.published_plan['projected_feedback_remainders'])
            preferences = operation.published_plan.get('replacement_preferences')
            if preferences is not None:
                candidate.published_plan['replacement_preferences'] = deepcopy(preferences)
                if operation.published_plan.get('replacement_needs_publication'):
                    # Only now are there receipts for these protected moves in this collection.
                    sources = {event.id: event for event in events}
                    for uid in (preferences['class_moves'].keys() | preferences['pinned'].keys()) & final_rows.keys():
                        decision = {'kind': 'moved', 'row': deepcopy(final_rows[uid])}
                        if uid in sources and final_rows[uid]['kind'] == 'class':
                            source = sources[uid]
                            decision['source_identity'] = {'uid': source.university_event_uid,
                                'start': source.start_time.isoformat(), 'end': source.end_time.isoformat()}
                        candidate.published_plan['manual_resolutions'][uid] = decision
            candidate.pending_plan_update = {}
            self.app.operations.save(candidate)
            return self.app.reply(f'План v{candidate.version} обновлён и проверен. Повторный preview не выполняет запись.')
        except Exception as error:
            if raise_on_error:
                raise
            detail = str(error) if isinstance(error, PlanConflict) else (provider_hint(error) or 'Проверка провайдера не завершена.')
            return self.app.reply(('Обновление не завершено; часть изменений могла сохраниться. ' if writing else
                                   'Запись не начиналась. ') + detail + ' Открой /weekly_preview; не очищай журналы.')

    @staticmethod
    def reviewable(event):
        return (event.state in {PersonalEventState.POSSIBLY_CANCELLED, PersonalEventState.CANCELLED}
                and event.metadata.get('change_reason') in {
                    'missing_from_university_schedule', 'explicit_source_cancellation'})

    @staticmethod
    def matches_attendance_tombstone(remote, row):
        """A durable receipt proves absent fields on Google's sparse tombstones.

        Any ownership field Google does return must still match the exact
        previously published row. The saved provider ID is never rediscovered.
        """
        if (not remote or remote.get('id') != row['event_id']
                or remote.get('status') != 'cancelled' or not remote.get('etag')):
            return False
        data = row['data']
        if 'iCalUID' in remote and remote['iCalUID'] != data['uid']:
            return False
        private = remote.get('extendedProperties', {}).get('private', {})
        return all(key not in private or private[key] == data[attribute]
                   for key, attribute in (
                       ('personal_os_block_id', 'system_block_id'),
                       ('personal_os_source_event_id', 'system_source_event_id'),
                       ('personal_os_operation_id', 'system_operation_id')))

    def attendance_restore_remote(self, operation, uid, row, remote, *, attempted=False, observation=None):
        """Prove a current opt-in and the exact tombstone from a confirmed opt-out."""
        base = operation.published_plan
        receipt = base.get('attendance_deletions', {}).get(uid)
        if receipt is None:
            return None
        old = receipt['row']
        class_id = receipt['class_id']
        identity = receipt['source_identity']
        source = [event for event in self.app.snapshot._load()['source_events'] if event.uid == identity['uid']]
        preference = AttendancePreferenceStore.load(self.app.directory / 'attendance_preferences.json')
        desired = decode(row['data'])
        if (receipt['calendar_id'] != base['calendar_id'] or old['kind'] != row['kind']
                or old['data']['uid'] != uid or old['data']['system_block_id'] != uid
                or desired.uid != uid or desired.system_block_id != uid
                or desired.system_operation_id != old['data']['system_operation_id']
                or desired.system_source_event_id != old['data']['system_source_event_id']
                or len(source) != 1 or source[0].is_cancelled or not source[0].is_group_event
                or self.app.snapshot._source_to_dict(source[0]) != identity
                or preference.preference_for(source[0]) is not True
                or source[0].dtstart <= self.app.now() or desired.dtstart <= self.app.now()
                or base.get('manual_resolutions', {}).get(class_id)):
            raise PlanConflict('Источник, посещаемость или идентичность удалённого события изменились. Нужен новый разбор.')
        if ((row['kind'] == 'class' and (uid != class_id or desired.system_source_event_id != source[0].uid
                                       or desired.dtstart != source[0].dtstart or desired.dtend != source[0].dtend
                                       or desired.summary != source[0].summary
                                       or desired.location != (source[0].location or '')))
                or (row['kind'] == 'preparation' and desired.system_source_event_id != class_id)):
            raise PlanConflict('Связь удалённого события с занятием не подтверждена.')
        by_id = self.app.adapter.get_event_by_id(base['calendar_id'], old['event_id'], strict=True)
        if by_id is None:
            if observation is not None or (remote is not None
                                           and not (attempted and self.matches(remote, row['data']))):
                raise PlanConflict('Удалённое событие больше не подтверждается по сохранённому ID.')
            return None  # Provider has forgotten the confirmed deletion: ordinary new insert.
        if observation and observation['event_id'] != old['event_id']:
            raise PlanConflict('ID восстановления изменился после preview.')
        if by_id.get('status') != 'cancelled':
            if (attempted and observation and self.matches(by_id, row['data'])
                    and self.matches(remote, row['data']) and by_id['id'] == remote['id'] == old['event_id']
                    and by_id.get('etag') and by_id['etag'] == remote.get('etag')):
                return by_id  # Exact completed conditional restore after an interrupted attempt.
            raise PlanConflict('Удалённое событие восстановлено или заменено вне этого подтверждения.')
        if (remote is not None and remote.get('status') != 'cancelled'
                or not self.matches_attendance_tombstone(by_id, old)
                or observation and observation.get('etag') != by_id.get('etag')):
            raise PlanConflict('Удалённое событие изменилось после preview. Восстановление остановлено.')
        return by_id

    def prepare_attendance_restores(self, operation, payload):
        """Pin provider IDs/versions in a fresh, explicit restoration preview."""
        observations = payload.get('attendance_restores', {})
        for uid, row in payload['rows'].items():
            if uid in operation.published_plan['rows'] or uid not in operation.published_plan.get('attendance_deletions', {}):
                continue
            remote = self.app.adapter.get_event_by_uid(operation.published_plan['calendar_id'], uid, strict=True)
            tombstone = self.attendance_restore_remote(operation, uid, row, remote,
                attempted=uid in payload.get('attempted', []), observation=observations.get(uid))
            if tombstone is not None and uid not in observations:
                observations[uid] = {'event_id': tombstone['id'], 'etag': tombstone['etag']}
                payload['attendance_restores'] = observations

    def attendance_deletion_classes(self, operation, events, now):
        """Explicit opt-outs of exact, still-current future published classes.

        A missing row, unknown attendance or a replacement is never evidence.
        Accepted manual Calendar decisions remain outside this new path.
        """
        preferences = AttendancePreferenceStore.load(self.app.directory / 'attendance_preferences.json')
        source = {}
        for event in self.app.snapshot._load()['source_events']:
            source.setdefault(event.uid, []).append(event)
        personal = {event.id: event for event in events}
        decisions = operation.published_plan.get('manual_resolutions', {})
        selected = set()
        color = {EventType.LECTURE: 'ЛК', EventType.PRACTICAL: 'ПР', EventType.LAB: 'ЛБ'}
        for uid, row in operation.published_plan.get('rows', {}).items():
            if row['kind'] != 'class' or uid in decisions or self.phase(row, now) != 'future':
                continue
            data = decode(row['data'])
            choices = source.get(data.system_source_event_id, [])
            event = personal.get(uid)
            if len(choices) != 1 or event is None:
                continue
            current = choices[0]
            if (current.is_cancelled or not current.is_group_event
                    or event.university_event_uid != current.uid
                    or event.state not in {PersonalEventState.EXPECTED, PersonalEventState.CONFIRMED,
                                           PersonalEventState.MOVED}
                    or event.metadata.get('attendance_choice', preferences.preference_for(current)) is not False):
                continue
            if (data.system_block_id == uid and data.system_operation_id == 'university-event'
                    and current.summary == data.summary
                    and color.get(current.event_type) == data.event_type
                    and (current.location or '') == data.location
                    and current.dtstart == data.dtstart and current.dtend == data.dtend
                    and event.start_time == current.dtstart and event.end_time == current.dtend):
                selected.add(uid)
        return selected

    def attendance_source_identities(self, operation, classes):
        source = {event.uid: event for event in self.app.snapshot._load()['source_events']}
        return {uid: self.app.snapshot._source_to_dict(
            source[operation.published_plan['rows'][uid]['data']['system_source_event_id']])
            for uid in classes}

    def deletion_targets(self, operation, events, *, explicit_only=False, now=None):
        """Published classes with source evidence or explicit attendance opt-outs."""
        base = operation.published_plan.get('rows', {})
        source = {event.uid: event for event in self.app.snapshot._load()['source_events']}
        candidates = [event for event in events if self.reviewable(event)
                      and event.id in base and base[event.id]['kind'] == 'class'
                      and operation.published_plan.get('manual_resolutions', {}).get(event.id, {}).get('kind') != 'deleted']
        decisions = operation.published_plan.get('manual_resolutions', {})
        if explicit_only:
            candidates = [event for event in candidates
                          if event.metadata.get('change_reason') == 'explicit_source_cancellation'
                          and event.id not in decisions
                          and self.phase(base[event.id], now) == 'future']
        for event in candidates:
            current = source.get(event.university_event_uid)
            reason = event.metadata.get('change_reason')
            if not ((reason == 'missing_from_university_schedule' and current is None)
                    or (reason == 'explicit_source_cancellation' and current is not None and current.is_cancelled)):
                raise PlanConflict('Источник не подтверждает исчезновение/отмену. Нужен разбор оператором.')
        classes = {event.id for event in candidates}
        attendance = (set() if explicit_only else
                      self.attendance_deletion_classes(operation, events, now or self.app.now()))
        classes.update(attendance)
        return classes, {uid: deepcopy(row) for uid, row in base.items()
                         if (uid in classes or row['kind'] == 'preparation'
                             and row['data']['system_source_event_id'] in classes
                             and decisions.get(uid, {}).get('kind') != 'deleted')
                         and (uid not in attendance and row['data']['system_source_event_id'] not in attendance
                              or self.phase(row, now or self.app.now()) == 'future')
                         and (not explicit_only or uid not in decisions and self.phase(row, now) == 'future')}

    @staticmethod
    def deleted(remote, expected_id):
        # Providers may retain a tombstone. It must still identify the exact
        # approved event; another event with the same UID is never adopted.
        return remote is None or (remote.get('status') == 'cancelled' and remote.get('id') == expected_id)

    def validate_deletion(self, operation, payload, now):
        if not operation.published_plan or payload['base_hash'] != digest(operation.published_plan):
            raise PlanConflict('Версия плана изменилась. Нужен новый /review_missing.')
        base = operation.published_plan
        calendar = base['calendar_id']
        if calendar not in {row['id'] for row in self.app.adapter.list_visible_calendars()}:
            raise PlanConflict('Опубликованный календарь недоступен.')
        decisions = base.get('manual_resolutions', {})
        manual_deletions = {uid for uid in base['rows'] if decisions.get(uid, {}).get('kind') == 'deleted'}
        read_pairs = getattr(self.app.adapter, 'get_event_pairs', None)
        pairs = None
        if callable(read_pairs):
            # Only deletions need both routes. Other published rows still get a fresh exact UID check.
            needs_id = payload['rows'].keys() | manual_deletions
            identities = {uid: row['event_id'] if uid in needs_id else None for uid, row in base['rows'].items()}
            if any(not identities[uid] for uid in needs_id & identities.keys()):
                raise PlanConflict('Нет сохранённого ID удаляемого события Calendar.')
            pairs = read_pairs(calendar, identities)
            if not isinstance(pairs, dict) or pairs.keys() != identities.keys():
                raise PlanConflict('Calendar не подтвердил все записи для проверки удаления.')
        for uid, old in base['rows'].items():
            remote = (pairs[uid][0] if pairs is not None
                      else self.app.adapter.get_event_by_uid(calendar, uid, strict=True))
            if uid in manual_deletions:
                _, by_id = self._remote(calendar, uid, old, pair=pairs[uid] if pairs is not None else None)
                if not self.deleted(remote, old['event_id']) or not self.deleted(by_id, old['event_id']):
                    raise PlanConflict('Принятое удаление изменилось в Calendar; нужен /review_calendar.')
                continue
            removed = uid in payload['rows']
            if removed:
                # Both lookup routes must agree: never delete a replacement ID.
                by_id = pairs[uid][1] if pairs is not None else self.app.adapter.get_event_by_id(
                    calendar, old['event_id'], strict=True)
                absent = self.deleted(by_id, old['event_id'])
                if self.deleted(remote, old['event_id']) and absent and uid in payload['attempted']:
                    continue
                if absent or not remote or by_id.get('id') != remote.get('id'):
                    raise PlanConflict('Событие удалено/заменено вручную. Нужен разбор оператором.')
                if decode(old['data']).dtstart <= now:
                    raise PlanConflict('Время удаляемого события уже наступило. Нужен разбор оператором.')
                if (not self.matches(by_id, old['data']) or by_id.get('etag') != old.get('etag')):
                    raise PlanConflict('Событие изменилось вручную. Удаление остановлено.')
            if (not self.matches(remote, old['data']) or remote['id'] != old['event_id']
                    or not old.get('etag') or remote.get('etag') != old['etag']):
                raise PlanConflict('Ручное изменение или удаление в Calendar. Сохранено; нужен разбор оператором.')

    def _review_stale_deletion(self, operation, pending):
        base = operation.published_plan
        rows = pending['rows']
        attempted, deleted = set(pending['attempted']), set(pending['deleted'])
        if (pending['base_hash'] != digest(base) or not rows
                or not deleted <= attempted <= rows.keys()
                or any(row != base['rows'].get(uid) for uid, row in rows.items())):
            raise PlanConflict('Журнал удаления не совпадает с опубликованным планом. Нужен оператор.')
        calendar = base['calendar_id']
        get_pairs = getattr(self.app.adapter, 'get_event_pairs', None)
        pairs = get_pairs(calendar, {uid: row['event_id'] for uid, row in rows.items()}) if get_pairs else None
        intact = 0
        absent = {}
        for uid, row in rows.items():
            remote, by_id = self._remote(calendar, uid, row, pair=pairs[uid] if pairs is not None else None)
            if (uid in attempted and self.deleted(remote, row['event_id'])
                    and self.deleted(by_id, row['event_id'])):
                if uid in base.get('manual_resolutions', {}):
                    raise PlanConflict('У отсутствующей записи уже есть отдельное решение. Нужен оператор.')
                observed = {
                    route: {key: item.get(key) for key in ('id', 'status', 'etag')} if item else None
                    for route, item in (('by_uid', remote), ('by_id', by_id))
                }
                decision = {'kind': 'deleted', 'observed': observed}
                if row['kind'] == 'class':
                    data = row['data']
                    decision['source_identity'] = {'uid': data['system_source_event_id'],
                                                   'start': data['dtstart'], 'end': data['dtend']}
                absent[uid] = decision
            elif (uid not in deleted and row.get('etag') and self.matches(remote, row['data'])
                  and self.matches(by_id, row['data']) and remote.get('etag') == by_id.get('etag') == row['etag']):
                intact += 1
            else:
                raise PlanConflict('Запись из журнала удаления изменилась или не найдена. Нужен оператор.')
        # Use the existing tombstone rules to recheck all rows against the
        # observed result. Only a journaled, verified absence can become a
        # tombstone. Nothing in this path can send a Calendar write.
        operation = deepcopy(operation)
        base = operation.published_plan
        if absent:
            base.setdefault('manual_resolutions', {}).update(absent)
        self.validate(operation)
        key = 'stale-delete:' + digest(pending)
        base.setdefault('recovery_history', {})[key] = {
            'kind': 'stale-deletion-checkpoint', 'journal': deepcopy(pending), 'verified_absent': sorted(absent),
        }
        operation.pending_plan_update = {}
        operation.projection_pending = False
        operation.content_hash = ''
        self.app.operations.save(operation)
        if absent:
            return self.app.reply(f'Сверка Calendar: уже отсутствуют — {len(absent)}, на месте — {intact}. '
                                  'Локальный журнал обновлён. Новых удалений не было. Открой /update_schedule.')
        return self.app.reply(f'В Calendar все записи из журнала на месте ({intact}). '
                              'Устаревший запрос снят. Открой /update_schedule для нового предпросмотра.')

    def review_missing(self):
        try:
            settings, now, events, signature, busy = self.app._inputs(allow_source_review=True)
            operations = list(self.app.operations.load_all().values())
            if len(operations) != 1 or not operations[0].published_plan:
                current_uids = {event.uid for event in self.app.snapshot._load()['source_events']}
                previously_published = {
                    uid for operation in operations for uid in {
                        *operation.published_plan.get('rows', {}),
                        *operation.published_plan.get('source_resolutions', []),
                        *operation.published_plan.get('manual_resolutions', {}),
                        *operation.published_plan.get('recovery_history', {}),
                    }
                }
                local_missing = [event for event in events
                                 if event.state in {PersonalEventState.POSSIBLY_CANCELLED,
                                                    PersonalEventState.CANCELLED}
                                 and event.metadata.get('change_reason') == 'missing_from_university_schedule'
                                 and event.university_event_uid not in current_uids
                                 and event.id not in previously_published]
                if local_missing:
                    return self.app.reply('Нет опубликованной версии Calendar. Сначала подтверди локальное решение '
                                          'через /review_replacements, затем открой /weekly_preview.')
                return self.app.reply('Нет проверенной опубликованной версии для разбора.')
            operation = operations[0]
            if operation.pending_plan_update and operation.pending_plan_update.get('kind') != 'delete':
                return self.app.reply('Сначала заверши или разбери начатое обновление плана с оператором.')
            previous = operation.pending_plan_update
            if previous and previous['signature'] != signature:
                return self._review_stale_deletion(operation, previous)
            classes, rows = self.deletion_targets(operation, events, now=now)
            attendance = self.attendance_deletion_classes(operation, events, now)
            if previous and set(previous['rows']) != set(rows):
                return self._review_stale_deletion(operation, previous)
            if not rows:
                return self.app.reply('Нет исчезнувших или отменённых опубликованных занятий для удаления.')
            payload = deepcopy(operation.pending_plan_update) or {
                'kind': 'delete', 'base_hash': digest(operation.published_plan), 'signature': signature,
                'classes': sorted(classes), 'rows': rows, 'attempted': [], 'deleted': [],
                'attendance_classes': sorted(attendance),
            }
            if payload['signature'] != signature or set(payload['rows']) != set(rows):
                raise PlanConflict('Источник или настройки изменились. Начатое удаление остановлено; нужен оператор.')
            self.validate_deletion(operation, payload, now)
            lines = [f'Разбор отменённых занятий и посещаемости, план v{operation.version}.',
                     ('Ты отключил посещаемость перечисленных занятий. Это не отмена в расписании.'
                      if attendance else 'Отсутствие в источнике само по себе не доказывает отмену. Можно оставить события.'),
                     'Только после подтверждения будут удалены из Calendar:']
            for row in payload['rows'].values():
                data = decode(row['data'])
                lines.append(f'− {data.summary}: '
                             f'{format_interval(data.dtstart, data.dtend, settings.profile.timezone)}')
            lines.append('Остальные события останутся на месте. Пересчёт подготовок — отдельным preview.')
            if operation.pending_plan_update:
                lines.append('Продолжение частичного удаления: уже отсутствующие события повторно не удаляются.')
            token = uuid4().hex
            self.app.pending = (token, now + timedelta(minutes=10), 'plan-delete', payload, operation.id)
            return self.app.reply('\n'.join(lines), [[
                {'text': 'Подтвердить удаление перечисленных', 'callback_data': 'pilot:apply:' + token},
                {'text': 'Оставить сейчас', 'callback_data': 'pilot:cancel'},
            ]])
        except PlanConflict as error:
            return self.app.reply(str(error))

    def apply_deletion(self, pending, *, raise_on_error=False):
        self._require_access(pending)
        from services.calendar.projection_state import delete_owned_verified
        _, _, _, payload, operation_id = pending
        writing = False
        try:
            operation = self.app.operations.load(operation_id)
            settings, now, events, signature, busy = self.app._inputs(allow_source_review=True)
            classes, rows = self.deletion_targets(operation, events,
                explicit_only=payload.get('automatic_explicit', False), now=now)
            attendance = (set() if payload.get('automatic_explicit') else
                          self.attendance_deletion_classes(operation, events, now))
            if (signature != payload['signature'] or set(rows) != set(payload['rows'])
                    or sorted(classes) != payload['classes']
                    or sorted(attendance) != payload.get('attendance_classes', [])):
                raise PlanConflict('Источник или настройки изменились после preview. Удаление остановлено.')
            if operation.pending_plan_update and operation.pending_plan_update != payload:
                raise PlanConflict('Сохранённая операция изменилась. Нужен новый /review_missing.')
            if attendance:
                identities = self.attendance_source_identities(operation, attendance)
                if payload.get('attendance_sources', identities) != identities:
                    raise PlanConflict('Исходная идентичность занятия изменилась после preview.')
                payload['attendance_sources'] = identities
            self.validate_deletion(operation, payload, now)
            operation.pending_plan_update = payload
            operation.projection_pending = True
            self.app.operations.save(operation)
            writing = True
            calendar = operation.published_plan['calendar_id']

            def before_delete(row):
                if attendance:
                    _, fresh_now, fresh_events, fresh_signature, _ = self.app._inputs(
                        allow_source_review=True, check_calendar=False)
                    fresh_classes, fresh_rows = self.deletion_targets(operation, fresh_events, now=fresh_now)
                    if (fresh_signature != payload['signature'] or set(fresh_rows) != set(payload['rows'])
                            or sorted(fresh_classes) != payload['classes']
                            or sorted(self.attendance_deletion_classes(operation, fresh_events, fresh_now))
                            != payload['attendance_classes']):
                        raise PlanConflict('Источник или посещаемость изменились. Удаление остановлено.')
                self.app._check_write_time([decode(row['data']).dtstart], settings.profile,
                                           settings.profile.planning_horizon_end(now))

            for uid, row in payload['rows'].items():
                self.validate_deletion(operation, payload, self.app.now())
                remote = self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                if not self.deleted(remote, row['event_id']):
                    if uid not in payload['attempted']:
                        payload['attempted'].append(uid)
                    self.app.operations.save(operation)
                    delete_owned_verified(self.app.adapter, calendar, row['event_id'],
                        lambda event: self.matches(event, row['data']) and event['id'] == row['event_id'],
                        expected_etag=row['etag'], before_write=lambda: before_delete(row))
                if uid not in payload['deleted']:
                    payload['deleted'].append(uid)
                self.app.operations.save(operation)
            self.validate_deletion(operation, payload, now)
            for uid, row in payload['rows'].items():
                by_id = self.app.adapter.get_event_by_id(calendar, row['event_id'], strict=True)
                if (not self.deleted(self.app.adapter.get_event_by_uid(calendar, uid, strict=True), row['event_id'])
                        or not self.deleted(by_id, row['event_id'])):
                    raise PlanConflict('Удаление не подтверждено; операция сохранена для проверки.')
            # Deletion did not approve a replan of the retained rows. Invalidate
            # the full-plan signature so reappearance cannot look up-to-date.
            operation.version += 1
            operation.content_hash = ''
            # An already accepted manual deletion has no remote write in this
            # source review, but its linked tombstone must leave the baseline
            # together with the class. Otherwise dropping only its decision
            # makes the next preview expect the absent preparation again.
            removed = set(payload['rows']) | {
                uid for uid, row in operation.published_plan['rows'].items()
                if row['kind'] == 'preparation'
                and row['data']['system_source_event_id'] in payload['classes']
                and operation.published_plan.get('manual_resolutions', {}).get(uid, {}).get('kind') == 'deleted'
                and (row['data']['system_source_event_id'] not in attendance or self.phase(row, now) == 'future')
            }
            receipts = operation.published_plan.setdefault('attendance_deletions', {})
            for uid, row in payload['rows'].items():
                class_id = uid if row['kind'] == 'class' else row['data']['system_source_event_id']
                if class_id in attendance:
                    receipts[uid] = {'calendar_id': calendar, 'class_id': class_id,
                                     'row': deepcopy(row),
                                     'source_identity': deepcopy(payload['attendance_sources'][class_id])}
            operation.blocks = [block for block in operation.blocks
                                if block.id not in removed and (payload.get('automatic_explicit')
                                                              or block.source_event_id not in set(payload['classes']) - attendance)]
            for uid in removed:
                operation.calendar_event_ids.pop(uid, None)
                operation.pending_calendar_writes.pop(uid, None)
            for uid in payload['classes']:
                self.app.classes.projection_state.put(uid, pending=None, event_id=None,
                                                      override=None if uid in attendance else 'cancelled')
            operation.published_plan['rows'] = {
                uid: row for uid, row in operation.published_plan['rows'].items() if uid not in removed}
            operation.published_plan['manual_resolutions'] = {
                uid: decision for uid, decision in operation.published_plan.get('manual_resolutions', {}).items()
                if uid in operation.published_plan['rows'] and
                (payload.get('automatic_explicit') or
                 operation.published_plan['rows'][uid]['data']['system_source_event_id'] not in set(payload['classes']) - attendance)}
            operation.published_plan['version'] = operation.version
            operation.published_plan['source_resolutions'] = sorted(
                set(operation.published_plan.get('source_resolutions', [])) | (set(payload['classes']) - attendance))
            operation.pending_plan_update = {}
            operation.projection_pending = False
            self.app.operations.save(operation)
            return self.app.reply(f'Удаление проверено. План v{operation.version}: удалено событий — {len(payload["rows"])}. '
                                  'Остальные сохранены. /weekly_preview предложит отдельный пересчёт без записи.')
        except Exception as error:
            if raise_on_error:
                raise
            detail = str(error) if isinstance(error, PlanConflict) else 'Проверка провайдера не завершена.'
            return self.app.reply(('Удаление не завершено; часть событий могла быть удалена. ' if writing else
                                   'Запись не начиналась. ') + detail + ' Открой /review_missing; не очищай журналы.')

    def sync_source_cancellations(self):
        """Automatically apply explicit source cancellation to future owned rows.

        Ambiguous disappearance, started history and accepted manual decisions
        remain outside this authorization. The existing conditional deletion
        journal supplies preflight, ownership checks and restart recovery.
        """
        self._require_access(background=True)
        operations = list(self.app.operations.load_all().values())
        if len(operations) != 1 or not operations[0].published_plan:
            return ''
        operation = operations[0]
        previous = operation.pending_plan_update
        if previous and not previous.get('automatic_explicit'):
            return ''
        # The actual deletion revalidates the source outside the discovery wave.
        with shared_tpu_observation(background=True):
            settings, now, events, signature, busy = self.app._inputs(allow_source_review=True)
        classes, rows = self.deletion_targets(operation, events, explicit_only=True, now=now)
        if not rows and not previous:
            return ''
        if not self.app._connected():
            raise PlanConflict('Подключи Google Calendar через /connect_google.')
        payload = deepcopy(previous) or {
            'kind': 'delete', 'automatic_explicit': True,
            'base_hash': digest(operation.published_plan), 'signature': signature,
            'classes': sorted(classes), 'rows': rows, 'attempted': [], 'deleted': [],
        }
        result = self.apply_deletion((None, None, 'plan-delete', payload, operation.id), raise_on_error=True)
        if not result['text'].startswith('Удаление проверено.'):
            raise PlanConflict(result['text'])
        return f"Источник подтвердил отмену: удалены будущие занятия и подготовки — {len(rows)}."

    def _remainder_journal(self, operation, feedback, settings, now, events, lessons, external):
        """Build a targeted learning journal that only adds absent remainder minutes."""
        base = operation.published_plan
        target = next((lesson for lesson in lessons if lesson['id'] == feedback['lesson_id']), None)
        deadline_field = 'due_at' if feedback['homework'] else 'start'
        if (not target or not target['active'] or target.get('attendance_opt_out')
                or not target.get('auto_preparation', True)
                or not self.app.learning.store.feedback_remainder_is_current(feedback, now)
                or not target.get(deadline_field)):
            raise ValueError('Подготовка больше недоступна. Запись в календарь не сделана.')
        source = target.get('source_personal_id') or target['id']
        decisions = base.get('manual_resolutions', {})
        horizon = settings.profile.planning_horizon_end(now)
        deadline = min(datetime.fromisoformat(feedback['deadline']), datetime.fromisoformat(target[deadline_field]))
        planning_start = now + timedelta(minutes=5)
        if deadline <= planning_start:
            raise ValueError(f"{target['course']}: срок продолжения {deadline:%d.%m %H:%M} прошёл "
                             'или до него уже нет допустимого окна.')
        busy = [*CalendarAvailabilityService(self.app.adapter).hard_commitments(external),
                *settings.sleep_commitments(now, horizon),
                *settings.routine_commitments(now, horizon, events),
                *AdaptivePreparationService(settings.profile)._university_commitments(events, now, horizon)]
        deleted = {uid for uid, decision in decisions.items() if decision['kind'] == 'deleted'}
        retained = {uid: decode(row['data']) for uid, row in base['rows'].items()
                    if row['kind'] == 'preparation' and uid not in deleted}
        covered = 0
        for uid, span in retained.items():
            matching_kind = uid.startswith(('learning-prep:', REMAINDER_PREFIX + 'hw:')) if feedback['homework'] else (
                not uid.startswith(('learning-prep:', REMAINDER_PREFIX + 'hw:')))
            if (matching_kind and span.system_source_event_id == source and now < span.dtstart < span.dtend <= deadline
                    and not any(span.dtstart < item.end and span.dtend > item.start for item in busy)):
                covered += int((span.dtend - span.dtstart).total_seconds() // 60)
        missing = feedback['remaining_minutes'] - covered
        if missing <= 0:
            return None
        # A tailored virtual request uses the old occurrence's end as the
        # earliest preparation time, even for generic pre-class preparation.
        request = {**target, 'homework_state': 'assigned', 'completed': False,
                   'end': feedback['block']['end'], 'due_at': deadline.isoformat(),
                   'remaining_minutes': missing, 'remaining_text': feedback['remaining_text']}
        pause = timedelta(minutes=max(0, settings.profile.preparation_break_minutes))
        fixed = [*busy, *(FixedCommitment(id='remainder-busy:' + uid, title=span.summary,
                                         start=span.dtstart - pause, end=span.dtend + pause)
                          for uid, span in retained.items() if span.dtend + pause > planning_start)]
        generated = plan_learning_preparations(SimpleNamespace(lessons=lambda: [request]), settings,
                                               planning_start, events, fixed, exact_minutes=True)
        if sum(block.minutes for block in generated) != missing:
            raise ValueError(f"{target['course']}: не хватает свободного времени для оставшихся {missing} мин.")
        candidate = deepcopy(operation)
        candidate.version += 1
        rows = deepcopy(base['rows'])
        mode = 'hw:' if feedback['homework'] else 'prep:'
        for index, block in enumerate(generated):
            identifier = f"{REMAINDER_PREFIX}{mode}{feedback['token']}:{index}"
            block = replace(block, id=identifier, reason='Продолжение подготовки. ' + feedback['remaining_text'])
            candidate.blocks.append(block)
            data = self.app.projector._event_data(block, candidate)
            rows[identifier] = {'kind': 'preparation', 'data': encode({
                key: getattr(data, key) for key in ('uid', 'system_block_id', 'system_source_event_id',
                    'system_operation_id', 'summary', 'description', 'location', 'dtstart', 'dtend', 'event_type')})}
        self.check_preparation_conflicts(rows, now, deleted)
        return {'kind': 'learning', 'base_hash': digest(base), 'rows': rows, 'removed': {},
                'attempted': [], 'applied': {}, 'operation': DraftOperationStore._serialize(candidate),
                'feedback_token': feedback['token'], 'feedback_deadline': deadline.isoformat()}

    def sync_learning(self, *, preview_only=False, homework_slot=None, homework_edit=None):
        """Project saved learning changes through an immutable, restartable journal.

        Only descriptions of owned classes and future owned preparation blocks
        are changed. Every mutation rechecks the complete baseline and ETags.
        """
        self._require_access(background=not preview_only)
        from services.calendar.projection_state import delete_owned_verified
        from services.telegram_learning_flow import learning_description
        operations = list(self.app.operations.load_all().values())
        if len(operations) != 1 or not operations[0].published_plan:
            if homework_slot:
                raise PlanConflict('Сначала опубликуй учебный план в Google Calendar.')
            return 'Материалы сохранены; Google обновится после первой публикации плана.'
        operation = operations[0]
        if operation.published_plan.get('partial_checkpoint_review_required'):
            raise PlanConflict('Сначала подтверди актуальный план через /update_schedule. '
                               'После этого материалы синхронизируются с Google Calendar.')
        if homework_slot and (operation.projection_pending or operation.pending_plan_update):
            raise PlanConflict('Сначала заверши предыдущее обновление Google Calendar.')
        if operation.pending_plan_update and operation.pending_plan_update.get('kind') != 'learning':
            raise PlanConflict('Сначала нужно завершить предыдущее обновление Calendar.')
        if not self.app._connected():
            raise PlanConflict('Подключи Google Calendar через /connect_google.')
        settings = self.app.profile.load()
        now = self.app.now().astimezone(ZoneInfo(settings.profile.timezone))
        base = operation.published_plan
        orphaned_deleted = {uid: decision for uid, decision in base.get('manual_resolutions', {}).items()
                            if isinstance(decision, dict) and decision.get('kind') == 'deleted'
                            and uid not in base['rows']}
        source_events = self.app.learning.preference_events()
        if source_events:
            self.app.learning.store.reconcile_lessons(source_events)
        events = self.effective_events(base, source_events, published_times=True)
        opted_out = {event.id for event in source_events if event.metadata.get('attendance_choice') is False}
        no_automatic_preparation = {event.id for event in source_events
                                    if event.metadata.get('auto_preparation') is False}
        calendar = base['calendar_id']
        payload = deepcopy(operation.pending_plan_update)
        if preview_only and not payload:
            raise PlanConflict('Сохранённого обновления материалов для проверки нет.')
        if not payload:
            remotes = self.validate(operation)
            lessons = self.learning_lessons(base, events)
            feedback = None
            if not homework_slot:
                queued = self.app.learning.store.pending_feedback_remainders()
                projected = set(base.get('projected_feedback_remainders', []))
                for entry in queued:
                    if entry['token'] in projected:
                        self.app.learning.store.finish_feedback_remainder(entry['token'], 'scheduled')
                    elif feedback is None:
                        feedback = entry
            if feedback:
                owned = {(calendar, remote['id']) for remote in remotes.values() if remote}
                busy = self.app.planning_busy(
                    now, settings.profile.planning_horizon_end(now))
                try:
                    payload = self._remainder_journal(operation, feedback, settings, now, events, lessons, [
                        item for item in busy if (item.calendar_id, item.event_id) not in owned])
                except PlanConflict:
                    raise
                except ValueError as error:
                    self.app.learning.store.finish_feedback_remainder(feedback['token'], 'blocked')
                    raise PlanConflict(str(error)) from error
                if not payload:
                    self.app.learning.store.finish_feedback_remainder(feedback['token'], 'scheduled')
                    return 'В опубликованном плане уже есть достаточно времени для остатка.'
                operation.pending_plan_update = payload
                operation.projection_pending = True
                self.app.operations.save(operation)
        if not payload:
            by_personal = {row.get('source_personal_id', row['id']): row for row in lessons}
            # A new assignment for the following practical/lecture replaces the
            # generic preparation for that same deadline, avoiding double work.
            managed = self.learning_sources(lessons)
            decisions = base.get('manual_resolutions', {})
            protected_sources = {base['rows'][uid]['data']['system_source_event_id']
                                 for uid in decisions if uid in base['rows']
                                 and base['rows'][uid]['kind'] == 'preparation'}
            retained_by_preference = opted_out | no_automatic_preparation
            pinned_start = None
            edited_block = None
            homework_edit_receipt = None
            if homework_slot:
                lesson_id, pinned_start = homework_slot
                target = next((row for row in lessons if row['id'] == lesson_id), None)
                if (not target or not target['active'] or target.get('attendance_opt_out')
                        or target['completed'] or target['homework_state'] != 'assigned'):
                    raise PlanConflict('Это ДЗ больше не доступно для планирования.')
                target_id = target.get('source_personal_id') or target['id']
                retained_by_preference = retained_by_preference - {target_id}
                if target_id in protected_sources or any(
                        block.source_event_id == target_id and block.start <= now < block.end
                        for block in operation.blocks):
                    raise PlanConflict('Эта подготовка уже идёт или была изменена вручную. Её время сохранено.')
                if not target.get('due_at'):
                    raise PlanConflict('Сначала укажи срок сдачи этого ДЗ.')
                managed = {target_id} | {row.get('source_personal_id') or row['id'] for row in lessons
                    if row['course'].casefold() == target['course'].casefold()
                    and row['event_type'] == target['event_type']
                    and row['homework_state'] != 'assigned'
                    and datetime.fromisoformat(row['start']) == datetime.fromisoformat(target['due_at'])}
                if homework_edit is not None:
                    uid, old_start, old_end, revision, minutes = homework_edit
                    blocks = [block for block in operation.blocks if block.source_event_id == target_id
                              and block.id.startswith(('learning-prep:', REMAINDER_PREFIX))]
                    if (len(blocks) != 1 or blocks[0].id != uid or uid not in base['rows']
                            or blocks[0].start != old_start or blocks[0].end != old_end
                            or old_start <= now or target['revision'] != revision):
                        raise PlanConflict('Подготовка изменилась. Создай новый предпросмотр.')
                    edited_block = blocks[0]
                    managed = {target_id}
                    if minutes != edited_block.minutes:
                        if target_id in self.app.learning.store.feedback_covered_sources():
                            raise PlanConflict('По подготовке уже есть отзыв. Сохрани остаток через «Задания и материалы».')
                    elif minutes != (target['remaining_minutes'] or target['duration_minutes']):
                        raise PlanConflict('Длительность ДЗ изменилась. Сначала проверь актуальную подготовку.')
                    homework_edit_receipt = {
                        'lesson_id': lesson_id, 'revision': revision, 'due_at': target['due_at'],
                        'block_id': uid, 'new_minutes': minutes if minutes != edited_block.minutes else None,
                    }
                    target = {**target, 'remaining_minutes': minutes}
                by_personal = {target_id: target}
                lessons = [target]
            owned = {(calendar, remote['id']) for remote in remotes.values() if remote}
            busy = self.app.planning_busy(
                now, settings.profile.planning_horizon_end(now))
            external = [item for item in busy if (item.calendar_id, item.event_id) not in owned]
            stability_busy = [*external, *settings.sleep_commitments(now, settings.profile.planning_horizon_end(now)),
                              *settings.routine_commitments(now, settings.profile.planning_horizon_end(now), events),
                              *AdaptivePreparationService(settings.profile)._university_commitments(
                                  events, now, settings.profile.planning_horizon_end(now))]
            preparation_pause = timedelta(minutes=max(0, settings.profile.preparation_break_minutes))
            preparation_spans = {uid: decode(row['data']) for uid, row in base['rows'].items()
                                 if row['kind'] == 'preparation'
                                 and decisions.get(uid, {}).get('kind') != 'deleted'}
            stable_sources = self.app.learning.store.feedback_covered_sources() if not homework_slot else set()
            for key, lesson in by_personal.items():
                if homework_slot:
                    continue
                future = [block for block in operation.blocks if block.source_event_id == key
                          and block.id.startswith('learning-prep:') and block.end > now]
                if (lesson['homework_state'] == 'assigned' and not lesson['completed'] and future
                        and sum(block.minutes for block in future) == (lesson['remaining_minutes'] or lesson['duration_minutes'])
                        and lesson.get('due_at') and all(block.end <= datetime.fromisoformat(lesson['due_at']) for block in future)
                        and not any(block.start < item.end and block.end > item.start
                                    for block in future for item in stability_busy)
                        and not any(block.start < span.dtend + preparation_pause
                                    and block.end > span.dtstart - preparation_pause
                                    for block in future for uid, span in preparation_spans.items() if uid != block.id)):
                    stable_sources.add(key)
            if edited_block is not None:
                retained = [block for block in operation.blocks if block.id != edited_block.id]
            else:
                retained = [block for block in operation.blocks
                            if block.source_event_id not in managed or block.source_event_id in stable_sources
                            or block.start <= now or block.id in decisions
                            or block.source_event_id in protected_sources | retained_by_preference
                            or block.id.startswith(REMAINDER_PREFIX) and (
                                not block.id.startswith(REMAINDER_PREFIX + 'hw:')
                                or not by_personal.get(block.source_event_id, {}).get('completed'))]
            commitments = [*settings.sleep_commitments(now, settings.profile.planning_horizon_end(now)),
                           *settings.routine_commitments(now, settings.profile.planning_horizon_end(now), events),
                           *CalendarAvailabilityService(self.app.adapter).hard_commitments(external),
                           *(FixedCommitment(id=block.id, title=block.title, start=block.start, end=block.end)
                             for block in retained if block.end > now)]
            remaining_store = SimpleNamespace(lessons=lambda: [row for row in lessons
                if (row.get('source_personal_id') or row['id']) not in stable_sources | protected_sources])
            planning_issue = ''
            try:
                generated = plan_learning_preparations(remaining_store, settings, now + timedelta(minutes=5),
                                                       events, commitments, existing_blocks=retained,
                                                       pinned_slot=pinned_start)
                if homework_slot and not generated:
                    raise ValueError('Подготовка к этому ДЗ не помещается в выбранное время.')
                if edited_block is not None:
                    if len(generated) != 1:
                        raise ValueError('Для изменения нужен один непрерывный блок подготовки.')
                    chosen = generated[0]
                    reason = edited_block.reason
                    if homework_edit_receipt['new_minutes'] is not None and target['materials']:
                        heading = '\n\nУчебные материалы:\n'
                        reason = reason.split(heading)[0] + heading + learning_description(target, preparation=True)
                    generated = [replace(edited_block, start=chosen.start, end=chosen.end,
                                         minutes=chosen.minutes, reason=reason)]
            except ValueError as first_error:
                if homework_slot:
                    raise PlanConflict(str(first_error)) from first_error
                # Try freeing and rebuilding only unstarted, app-owned generic
                # preparations. Classes and personal appointments stay fixed.
                movable = [block for block in retained if block.start > now
                           and block.id not in decisions
                           and block.source_event_id not in stable_sources | protected_sources | retained_by_preference
                           and not block.id.startswith(('learning-prep:', REMAINDER_PREFIX))]
                try:
                    if not movable:
                        raise first_error
                    reduced = [block for block in retained if block not in movable]
                    fixed = [item for item in commitments if item.id not in {block.id for block in movable}]
                    generated = plan_learning_preparations(remaining_store, settings, now + timedelta(minutes=5),
                                                           events, fixed, existing_blocks=reduced)
                    estimated = self.app.learning.store.future_preparation_minutes(events)
                    minutes = {block.source_event_id: block.minutes for block in movable if block.source_event_id in estimated}
                    planner = AdaptivePreparationService(settings.profile, preparation_minutes=minutes) if minutes else AdaptivePreparationService(settings.profile)
                    generic = planner.build_draft(
                        events, completed_source_event_ids={event.id for event in events
                            if event.id not in {block.source_event_id for block in movable}},
                        now=now + timedelta(minutes=5), fixed_commitments=[*fixed,
                            *(FixedCommitment(id=block.id, title=block.title, start=block.start, end=block.end)
                              for block in generated)])
                    if (generic.no_slot_reasons or any(block.manual_conflict for block in generic.blocks)
                            or {block.source_event_id for block in generic.blocks}
                               != {block.source_event_id for block in movable}):
                        raise first_error
                    old_generic = {block.source_event_id: block for block in movable}
                    generated += [replace(block, id=old_generic[block.source_event_id].id, status='confirmed')
                                  for block in generic.blocks]
                    retained = reduced
                except ValueError:
                    # Material descriptions must still reach Google when there
                    # is no feasible preparation plan.
                    planning_issue = str(first_error)
                    retained, generated = list(operation.blocks), []
            self.app._learning_plan_blocked = bool(planning_issue)
            candidate = deepcopy(operation)
            candidate.blocks = retained + [replace(block, status='confirmed') for block in generated
                                            if block.id not in {item.id for item in retained}]
            rows = deepcopy(base['rows'])
            for uid, row in list(rows.items()):
                if row['kind'] == 'preparation' and uid not in {block.id for block in candidate.blocks}:
                    del rows[uid]
            for uid, lesson in by_personal.items():
                if edited_block is not None or uid not in rows or decisions.get(uid, {}).get('kind') == 'deleted':
                    continue
                description = rows[uid]['data']['description'].split('\n\nУчебные материалы:\n')[0]
                if lesson['materials']:
                    rows[uid]['data']['description'] = description + '\n\nУчебные материалы:\n' + learning_description(lesson)
            for block in candidate.blocks:
                if edited_block is not None:
                    if block.id == edited_block.id:
                        rows[block.id]['data'].update(encode({'dtstart': block.start, 'dtend': block.end}))
                        if block.reason != edited_block.reason:
                            rows[block.id]['data']['description'] = self.app.projector._event_data(block, candidate).description
                    continue
                lesson = by_personal.get(block.source_event_id)
                if block.id.startswith(REMAINDER_PREFIX):
                    continue
                if block in retained and (lesson is None or not lesson['materials'] or block.start <= now or block.id in decisions):
                    continue
                if lesson:
                    reason = block.reason.split('\n\nУчебные материалы:\n')[0] + '\n\nУчебные материалы:\n' + learning_description(lesson, preparation=True)
                    if block in retained and reason == block.reason:
                        continue  # A publication version alone is not a material change.
                    block = replace(block, reason=reason)
                    candidate.blocks = [block if item.id == block.id else item for item in candidate.blocks]
                data = self.app.projector._event_data(block, candidate)
                rows[block.id] = {'kind': 'preparation', 'data': encode({
                    key: getattr(data, key) for key in ('uid', 'system_block_id', 'system_source_event_id',
                        'system_operation_id', 'summary', 'description', 'location', 'dtstart', 'dtend', 'event_type')})}
            self.check_preparation_conflicts(rows, now, {uid for uid, decision in decisions.items()
                                                         if decision['kind'] == 'deleted'})
            removed = {uid: row for uid, row in base['rows'].items() if uid not in rows}
            if all(uid in base['rows'] and row['data'] == base['rows'][uid]['data'] for uid, row in rows.items()) and not removed:
                if not planning_issue and not homework_slot:
                    self.app.learning.store.mark_calendar_synced(self.app.learning.store.calendar_revision())
                return ('Подготовка не перепланирована: ' + planning_issue) if planning_issue else ''
            candidate.version += 1
            payload = {'kind': 'learning', 'base_hash': digest(base), 'rows': rows,
                       'removed': removed, 'attempted': [], 'applied': {},
                       'operation': DraftOperationStore._serialize(candidate), 'planning_issue': planning_issue,
                       'learning_revision': 0 if homework_slot else self.app.learning.store.calendar_revision()}
            if homework_slot:
                payload['manual_preparation_source'] = target_id
            if homework_edit_receipt:
                payload['homework_edit'] = homework_edit_receipt
            operation.pending_plan_update = payload
            operation.projection_pending = True
            self.app.operations.save(operation)

        edit_uid = payload.get('homework_edit', {}).get('block_id')
        # A rejection can release this journal only before any uncertain or
        # unrelated mutation. The attempt checkpoint is still saved before sending.
        single_edit = (operation.projection_pending and edit_uid in base['rows']
                       and not (payload['attempted'] or payload['applied'] or payload['removed']
                                or operation.pending_calendar_writes)
                       and base['rows'].keys() == payload['rows'].keys()
                       and base['rows'][edit_uid]['kind'] == payload['rows'][edit_uid]['kind'] == 'preparation'
                       and all(uid == edit_uid or row == base['rows'][uid] for uid, row in payload['rows'].items()))

        def finish_unapplied_homework_edit():
            operation.pending_plan_update, operation.projection_pending = {}, False
            self.app.operations.save(operation)
            raise PlanConflict('Изменение подготовки остановлено. Текущая длительность сохранена. '
                               'Открой /review_calendar для проверки ручной правки.') from None

        def homework_edit_is_current(edit):
            lesson = next((row for row in self.learning_lessons(base, events)
                           if row['id'] == edit['lesson_id']), None)
            return (lesson is not None and lesson['active'] and not lesson['completed']
                    and not lesson.get('attendance_opt_out') and lesson['homework_state'] == 'assigned'
                    and lesson['revision'] == edit['revision'] and lesson['due_at'] == edit['due_at']
                    and (lesson.get('source_personal_id') or lesson['id']) == payload['manual_preparation_source'])

        def require_current_homework_edit(remotes):
            edit = payload.get('homework_edit')
            if not edit:
                return
            block_id = edit['block_id']
            # A matching provider receipt can finish an already applied edit,
            # even if the preparation started or the local assignment changed.
            if (block_id in payload['attempted']
                    and self.matches(remotes[block_id], payload['rows'][block_id]['data'])):
                return
            fresh_now = self.app.now()
            if not homework_edit_is_current(edit) or datetime.fromisoformat(edit['due_at']) <= fresh_now:
                raise PlanConflict('ДЗ или его срок изменились. Незавершённый журнал сохранён для сверки оператором.')
            if decode(base['rows'][block_id]['data']).dtstart <= fresh_now:
                raise PlanConflict('Исходное время подготовки уже наступило. Журнал сохранён для сверки оператором.')

        def validate(*, check_availability=False):
            feedback_token = payload.get('feedback_token')
            if feedback_token and check_availability:
                fresh_now = self.app.now()
                entry = self.app.learning.store.get_feedback(feedback_token)
                if (not entry or entry.get('remainder_status') != 'queued'
                        or datetime.fromisoformat(payload['feedback_deadline']) <= fresh_now
                        or not self.app.learning.store.feedback_remainder_is_current(entry, fresh_now)):
                    raise PlanConflict('Подготовка или её срок изменились. Незавершённый журнал сохранён для проверки.')
            blocked_sources = opted_out | (no_automatic_preparation - {payload.get('manual_preparation_source')})
            if any(row['kind'] == 'preparation' and row['data']['system_source_event_id'] in blocked_sources
                   and (uid not in base['rows']
                        or decode(row['data']).dtstart != decode(base['rows'][uid]['data']).dtstart
                        or decode(row['data']).dtend != decode(base['rows'][uid]['data']).dtend)
                   for uid, row in payload['rows'].items()):
                raise PlanConflict('Настройки подготовки изменились. Начатая запись сохранена для проверки.')
            self.check_preparation_conflicts(payload['rows'], self.app.now(), {uid for uid, decision in
                base.get('manual_resolutions', {}).items() if decision['kind'] == 'deleted'})
            if payload['base_hash'] != digest(operation.published_plan):
                raise PlanConflict('Версия плана изменилась. Журнал сохранён для проверки.')
            if orphaned_deleted.keys() & payload['rows'].keys():
                raise PlanConflict('Удалённая идентичность снова появилась в плане; нужен оператор.')
            results = {}
            rows = {**payload['rows'], **payload['removed']}
            pairs = None
            if callable(getattr(self.app.adapter, 'get_event_pairs', None)):
                identities = {
                    uid: base['rows'][uid]['event_id'] if uid in base['rows'] else None
                    for uid in rows}
                for uid, decision in orphaned_deleted.items():
                    observed = decision['observed']
                    identity = observed['by_uid'] or observed['by_id']
                    identities[uid] = identity['id'] if identity else None
                pairs = self.app.adapter.get_event_pairs(calendar, identities)
            # The initial planning preflight validates each orphan journal.
            # Preserve its exact two-route deletion observation at every write
            # boundary too, even though the retired row has no source marker.
            for uid, decision in orphaned_deleted.items():
                observed = decision['observed']
                if pairs is not None:
                    remote, by_id = pairs[uid]
                else:
                    remote = self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                    identity = observed['by_uid'] or observed['by_id']
                    by_id = (self.app.adapter.get_event_by_id(calendar, identity['id'], strict=True)
                             if identity and callable(getattr(self.app.adapter, 'get_event_by_id', None)) else None)
                for candidate, expected in ((remote, observed['by_uid']), (by_id, observed['by_id'])):
                    if ((candidate is None) != (expected is None)
                            or candidate is not None and (
                                candidate.get('status') != 'cancelled'
                                or candidate.get('id') != expected['id']
                                or candidate.get('etag') != expected['etag'])):
                        raise PlanConflict('Ранее удалённая идентичность снова появилась или изменилась; нужен оператор.')
            for uid, row in rows.items():
                old = base['rows'].get(uid)
                if old:
                    remote, by_id = self._remote(calendar, uid, old,
                        pair=pairs[uid] if pairs is not None else None)
                    decision = base.get('manual_resolutions', {}).get(uid)
                    if decision and decision['kind'] == 'deleted':
                        if not self.deleted(remote, old['event_id']) or not self.deleted(by_id, old['event_id']):
                            raise PlanConflict('Принятое удаление изменилось в Calendar.')
                        results[uid] = None
                        continue
                    if uid in payload['removed'] and uid in payload['attempted'] and self.deleted(remote, old['event_id']) and self.deleted(by_id, old['event_id']):
                        results[uid] = None
                        continue
                    if remote and by_id and (remote.get('etag') != by_id.get('etag')
                                             or by_id.get('iCalUID') != uid):
                        raise PlanConflict('UID и ID Calendar расходятся; нужен оператор.')
                else:
                    remote = pairs[uid][0] if pairs is not None else self.app.adapter.get_event_by_uid(calendar, uid, strict=True)
                if (old and not old.get('etag')) or (remote and not remote.get('etag')):
                    raise PlanConflict('Calendar не предоставил версию события; запись остановлена.')
                desired = payload['rows'].get(uid)
                if uid in payload['attempted'] and desired and self.matches(remote, desired['data']):
                    pass
                elif old:
                    if not self.matches(remote, old['data']) or not old.get('etag') or remote.get('etag') != old['etag']:
                        if payload.get('homework_edit'):
                            if not preview_only and single_edit and uid == edit_uid and not payload['attempted']:
                                finish_unapplied_homework_edit()
                            raise PlanConflict(_HOMEWORK_EDIT_NEEDS_OPERATOR)
                        raise PlanConflict('Ручное изменение Calendar сохранено. Открой /review_calendar.')
                elif remote:
                    raise PlanConflict('Новая подготовка столкнулась с существующим UID.')
                elif uid in payload['attempted']:
                    raise PlanConflict('Результат прежней вставки неоднозначен; нужен оператор.')
                results[uid] = remote
            if not check_availability:
                require_current_homework_edit(results)
                return results
            fresh_now = self.app.now()
            owned = {(calendar, remote['id']) for remote in results.values() if remote}
            busy = self.app.planning_busy(
                fresh_now, settings.profile.planning_horizon_end(fresh_now))
            for uid, row in payload['rows'].items():
                if row['kind'] != 'preparation':
                    continue
                old = base['rows'].get(uid)
                target = decode(row['data'])
                changed_time = old is None or any(row['data'][field] != old['data'][field]
                                                  for field in ('dtstart', 'dtend'))
                if not changed_time or target.dtend <= fresh_now:
                    continue
                conflict = next((item for item in busy
                                 if (item.calendar_id, item.event_id) not in owned
                                 and item.start < target.dtend and item.end > target.dtstart), None)
                if conflict is not None:
                    reason = ('В Calendar появился конфликт с личным событием.' if conflict.calendar_id is not None
                              else 'Появилось пересечение с занятием по репетиторству.')
                    raise PlanConflict(f'{reason} '
                                       'Запись остановлена; сохранённый журнал требует нового свободного окна.')
            require_current_homework_edit(results)
            return results

        candidate = DraftOperationStore._deserialize(payload['operation'])
        # One full preflight also identifies no-op rows. Refresh the complete
        # identity snapshot and availability only before an actual mutation,
        # not once per unchanged class/preparation. Every read remains fresh
        # at each write boundary and final publication verification.
        remotes = validate()
        if preview_only:
            token = uuid4().hex
            self.app.pending = (token, self.app.now() + timedelta(minutes=10), 'learning-resume', digest(payload))
            lines = (['Сохранённое изменение подготовки. Эта проверка не выполняет запись в Calendar.']
                     if edit_uid else ['Сохранённое обновление материалов (Calendar пока не изменён):'])
            for uid, row in payload['rows'].items():
                old = base['rows'].get(uid)
                if old is None or row['data'] != old['data']:
                    data = decode(row['data'])
                    lines.append(f'• {data.dtstart:%d.%m %H:%M} — {data.summary}')
            lines.append(f'Удаляемых подготовок: {len(payload["removed"])}. Прежний журнал сохранён.')
            lines.append('Продолжить проверку и завершить именно это сохранённое обновление?')
            return self.app.reply('\n'.join(lines), [[
                {'text': 'Завершить обновление', 'callback_data': 'pilot:apply:' + token}]])
        for uid, row in payload['removed'].items():
            remote = remotes[uid]
            if remote:
                remotes = validate(check_availability=True)
                remote = remotes[uid]
            if remote:
                if row['kind'] != 'preparation' or decode(row['data']).dtstart <= self.app.now():
                    raise PlanConflict('Разрешено удалять только будущие подготовки бота.')
                if uid not in payload['attempted']:
                    payload['attempted'].append(uid)
                self.app.operations.save(operation)
                self._require_access(background=True)
                delete_owned_verified(self.app.adapter, calendar, row['event_id'],
                                      lambda event: self.matches(event, row['data']), expected_etag=row['etag'])
                remotes[uid] = None
        for uid, row in payload['rows'].items():
            remote = remotes[uid]
            decision = base.get('manual_resolutions', {}).get(uid)
            if decision and (decision['kind'] == 'deleted' or row['kind'] == 'preparation'):
                continue
            if self.matches(remote, row['data']):
                continue
            remotes = validate(check_availability=True)
            remote = remotes[uid]
            if self.matches(remote, row['data']):
                continue
            data = decode(row['data'])
            old = base['rows'].get(uid)
            if row['kind'] == 'preparation' and data.dtstart <= self.app.now():
                raise PlanConflict('Время подготовки уже наступило; данные сохранены.')
            if row['kind'] == 'class' and (not old or any(data.__dict__[field] != decode(old['data']).__dict__[field]
                    for field in ('dtstart', 'dtend', 'summary', 'location'))):
                raise PlanConflict('Изменение пары требует отдельной проверки расписания.')
            if uid not in payload['attempted']:
                payload['attempted'].append(uid)
            self.app.operations.save(operation)
            require_current_homework_edit(remotes)
            action, event_id = ('update', remote['id']) if remote else ('insert', None)
            etag = remote.get('etag') if remote else None
            if row['kind'] == 'class':
                self._require_access(background=True)
                self.app.classes._write_verified(calendar, uid, data, action, event_id,
                                                  expected_etag=etag, allow_insert_retry=False)
            else:
                block = next(item for item in candidate.blocks if item.id == uid)
                self._require_access(background=True)
                result = NotImplemented
                if (single_edit and uid == edit_uid and action == 'update' and etag
                        and callable(getattr(type(self.app.adapter), 'update_event_once', None))):
                    try:
                        result = self.app.adapter.update_event_once(calendar, event_id, data, expected_etag=etag)
                    except CalendarUpdateRejected:
                        finish_unapplied_homework_edit()
                if result is NotImplemented:
                    self.app.projector._write_verified(candidate, block, calendar, data, action, event_id,
                                                      lambda target: None, expected_etag=etag, allow_insert_retry=False)
                elif result != event_id:
                    raise PlanConflict('Google Calendar не подтвердил ID подготовки. Журнал сохранён для сверки оператором.')
        remotes = validate()
        final = deepcopy(payload['rows'])
        for uid, row in final.items():
            remote = remotes[uid]
            if uid not in base.get('manual_resolutions', {}) or remote:
                if not self.matches(remote, row['data']) or not remote.get('etag'):
                    raise PlanConflict('Google не подтвердил сохранённые материалы.')
                row.update(event_id=remote['id'], etag=remote['etag'])
            if row['kind'] == 'preparation' and remote:
                candidate.calendar_event_ids[uid] = remote['id']
        candidate.calendar_event_ids = {key: value for key, value in candidate.calendar_event_ids.items() if key in final}
        candidate.pending_plan_update, candidate.projection_pending = {}, False
        candidate.published_plan = {**deepcopy(base), 'rows': final, 'version': candidate.version}
        feedback_token = payload.get('feedback_token')
        if feedback_token:
            candidate.published_plan.setdefault('projected_feedback_remainders', []).append(feedback_token)
        for uid, decision in candidate.published_plan.get('manual_resolutions', {}).items():
            if decision['kind'] == 'moved' and final[uid]['kind'] == 'class':
                decision['row'] = deepcopy(final[uid])
        edit = payload.get('homework_edit')
        if edit and edit['new_minutes'] is not None and homework_edit_is_current(edit):
            # The provider write is verified before changing the estimate.
            # The journal still exists until the operation save. On restart
            # the revision guard prevents replay and protects newer user edits.
            self.app.learning.store.set_homework_duration(
                edit['lesson_id'], edit['new_minutes'], expected_revision=edit['revision'])
        self.app.operations.save(candidate)
        if feedback_token:
            self.app.learning.store.finish_feedback_remainder(feedback_token, 'scheduled')
        self.app._learning_plan_blocked = bool(payload.get('planning_issue'))
        if not payload.get('planning_issue'):
            self.app.learning.store.mark_calendar_synced(payload.get('learning_revision', 0))
        return 'Google Calendar обновлён.' + (' Подготовка не перепланирована: ' + payload['planning_issue'] if payload.get('planning_issue') else '')
