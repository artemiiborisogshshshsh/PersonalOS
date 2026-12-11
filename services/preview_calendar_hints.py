"""Persist only the calendar IDs that can seed a fresh read batch."""

import json
import os
from stat import S_ISREG
from tempfile import NamedTemporaryFile


class CalendarPreviewHints:
    MAX_IDS = 9  # The Calendar adapter reserves one batch member for CalendarList.
    MAX_ID_LENGTH = 1024
    MAX_FILE_BYTES = 64 * 1024
    # Allow a missed weekly visit. Only the request targets survive a restart.
    # CalendarList, roles and events must still be read from Google every time.
    RENEW_AFTER_SECONDS = 24 * 60 * 60
    MAX_AGE_SECONDS = 14 * RENEW_AFTER_SECONDS

    def __init__(self, path):
        self.path = path
        self._stored = None

    @classmethod
    def _valid_id(cls, calendar_id):
        return (isinstance(calendar_id, str) and 0 < len(calendar_id) <= cls.MAX_ID_LENGTH
                and calendar_id.isprintable())

    def load(self, scope, now):
        if scope is None:
            return ()
        value = self._stored
        if value is None:
            value = self._read()
        if not isinstance(value, dict) or value.get('scope') != scope:
            return ()
        observed_at = value.get('observed_at')
        ids = value.get('ids')
        current = int(now.timestamp())
        if (type(observed_at) is not int or not current - self.MAX_AGE_SECONDS < observed_at <= current
                or not isinstance(ids, list) or len(ids) > self.MAX_IDS
                or not all(self._valid_id(item) for item in ids) or len(set(ids)) != len(ids)):
            return ()
        self._stored = value
        return tuple(ids)

    def _read(self):
        try:
            # Treat unsafe or corrupt files the same as a missing hint.
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stored:
                mode = os.fstat(stored.fileno()).st_mode
                if not S_ISREG(mode) or mode & 0o077:
                    return None
                content = stored.read(self.MAX_FILE_BYTES + 1)
            return json.loads(content) if len(content) <= self.MAX_FILE_BYTES else None
        except (OSError, RecursionError, ValueError):
            return None

    def remember(self, scope, calendars, bound_id, now):
        if scope is None:
            return
        ids = dict.fromkeys(item['id'] for item in calendars if self._valid_id(item.get('id')))
        if bound_id in ids:
            ids = dict.fromkeys((bound_id, *ids))
        selected = list(ids)[:self.MAX_IDS]
        observed_at = int(now.timestamp())
        if tuple(selected) == self.load(scope, now):
            # An unchanged list still has a new observation after a successful
            # preview. Avoid rewriting the file on closely spaced requests.
            if not selected or observed_at - self._stored['observed_at'] < self.RENEW_AFTER_SECONDS:
                return
        value = {'scope': scope, 'ids': selected, 'observed_at': observed_at}
        staged = None
        try:
            # Cache loss after a failed write or abrupt stop just falls back to
            # CalendarList followed by availability on the next request.
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                    prefix=f'.{self.path.name}.', delete=False) as output:
                staged = output.name
                json.dump(value, output, ensure_ascii=False)
            os.replace(staged, self.path)
            self._stored = value
        except OSError:
            pass
        finally:
            if staged is not None:
                try:
                    os.unlink(staged)
                except OSError:
                    pass
