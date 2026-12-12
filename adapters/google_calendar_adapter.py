"""
Google Calendar adapter for Personal OS AI Calendar system.
Provides infrastructure for syncing events with Google Calendar.
"""

import os
import json
import datetime
import math
from hashlib import sha256
from time import monotonic
from typing import List, Dict, Any, Optional
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
import google_auth_httplib2
from google_auth_oauthlib.flow import InstalledAppFlow
import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import BatchError, HttpError
from googleapiclient.http import HttpRequest
from services.preview_timing import google_read_phase, measure_google_read, preview_stage, record_google_read
from services.sync_retry import retry_read, transient_error

from .base_adapter import CalendarAdapter
from models import UniversityEvent, PreparationBlock, Task
from ids import IDGenerator


class CalendarReadUnavailable(RuntimeError):
    """Safe context for an inaccessible calendar, without provider payloads."""

    def __init__(self, status):
        super().__init__('Calendar event collection is unavailable')
        self.status = status
        self.calendar_unavailable = True


class CalendarCreationRejected(HttpError):
    """Google explicitly rejected the insert; the journal can allow another user attempt."""


class CalendarUpdateRejected(HttpError):
    """Google rejected one conditional PATCH that was sent without transport replay."""


class CalendarReadRequest(HttpRequest):
    """Reconnect bounded read failures; never blindly repeat a write."""

    def execute(self, http=None, num_retries=0):
        transport = http or self.http
        execute = super().execute
        if self.method not in {'GET', 'HEAD'}:
            return execute(http=http, num_retries=0)
        return retry_read(lambda: execute(http=http, num_retries=0),
                          reconnect=lambda: _reconnect_read(transport, google_read_phase.get()))


def _reconnect_read(transport, phase):
    record_google_read(phase, retries=1)
    transport.close()


def _read_item_count(page):
    items = page.get('items') if isinstance(page, dict) else None
    return len(items) if isinstance(items, list) else 0


class CalendarHttp(httplib2.Http):
    """Count Calendar response bodies after httplib2 decompression."""

    CALENDAR_ENDPOINTS = (
        'https://www.googleapis.com/calendar/', 'https://www.googleapis.com/batch/calendar/',
        'https://calendar.googleapis.com/calendar/', 'https://calendar.googleapis.com/batch/calendar/',
    )

    def request(self, uri, *args, **kwargs):
        phase = google_read_phase.get()
        # OAuth refreshes use this same transport. Only Calendar API calls are measured.
        if phase is None or not uri.startswith(self.CALENDAR_ENDPOINTS):
            return super().request(uri, *args, **kwargs)
        started = monotonic()
        try:
            response, content = super().request(uri, *args, **kwargs)
        finally:
            record_google_read(phase, attempts=1, http_seconds=monotonic() - started)
        record_google_read(phase, responses=1)
        if isinstance(content, bytes):
            record_google_read(phase, body_bytes=len(content))
        return response, content


class PreviewAvailabilityPages(dict):
    """First pages and optional full-collection evidence from the same preview."""

    def __init__(self, calendars, replacement_id, collection_id=None):
        super().__init__()
        self.replacement_id = replacement_id
        self.probe_id = replacement_id or collection_id
        self.probe_role = next((item.get('accessRole') for item in calendars
                                if item.get('id') == self.probe_id), None) if self.probe_id else None
        self.replacement_empty = None
        self.identity_collection = None
        self.versioned_horizon_id = None


class GoogleCalendarAdapter(CalendarAdapter):
    """
    Google Calendar adapter implementation.
    Handles authentication, event synchronization, and calendar management.
    """

    # If modifying these scopes, delete the file token.json.
    SCOPES = ['https://www.googleapis.com/auth/calendar']

    # Color mapping for event types (Google Calendar color IDs)
    DEFAULT_HTTP_TIMEOUT_SECONDS = 20.0
    IDENTITY_BATCH_LIMIT = 100
    PREVIEW_CALENDAR_LIST_FIELDS = 'nextPageToken,items(id,summary,accessRole,primary,timeZone)'
    PREVIEW_COLLECTION_PREFETCH_LIMIT = 100
    PREVIEW_COLLECTION_FIELDS = ('kind,accessRole,nextPageToken,items(id,iCalUID,etag,status,summary,'
                                 'description,location,start,end,recurrence,recurringEventId,extendedProperties(private))')
    _BATCH_PHASES = {
        'calendar_availability_prefetch_http_batch': 'fused',
        'calendar_availability_http_batch': 'availability',
        'calendar_identity_http_batch': 'identity',
    }

    COLOR_MAP = {
        'ЛК': '1',  # blue
        'ЛБ': '2',  # green
        'ПР': '4',  # yellow
        'PREPARATION': '3',  # purple
        'PROJECT_TASK': '11',  # red
        'READING': '7',  # cyan
        'SOCIAL': '5',  # pink
        'SLEEP': '8',  # gray
        'TUTORING': '9',  # blue-gray
        # Keep work separate from university and existing personal colours.
        'WORK_LESSON': '6',  # tangerine
        'WORK_PREPARATION': '7',  # peacock: visually distinct from green labs
        # fallback for unknown types
        'default': '11'  # red
    }

    @staticmethod
    def _log_failure(operation: str, error: Exception | None = None) -> None:
        """Log only a stable operation and numeric HTTP status.

        Google exception text can contain request URLs, event descriptions or
        provider response bodies.  None of those belongs in desktop logs.
        """
        status = getattr(getattr(error, 'resp', None), 'status', None)
        suffix = f' (HTTP {status})' if type(status) is int or str(status).isdigit() else ''
        print(f'Google Calendar {operation} failed{suffix}')

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """
        Initialize Google Calendar adapter.

        Args:
            config: Configuration dictionary with keys:
                - credentials_path: Path to Google OAuth credentials file
                - token_path: Path to store/load token file
                - calendar_name: Name of calendar to use/create
        """
        super().__init__(config)
        # Paths are injected by the product runtime (or environment), rather
        # than being coupled to one developer's home directory.  A desktop,
        # mobile or web host can provide its own secure token store adapter.
        self.credentials_path = os.path.expanduser(
            self.config.get('credentials_path')
            or os.environ.get('GOOGLE_CALENDAR_CREDENTIALS_PATH', '')
        )
        self.token_path = os.path.expanduser(
            self.config.get('token_path')
            or os.environ.get('GOOGLE_CALENDAR_TOKEN_PATH', '')
        )
        self.calendar_name = self.config.get('calendar_name', 'University Schedule')
        timeout = self.config.get(
            'http_timeout_seconds', self.DEFAULT_HTTP_TIMEOUT_SECONDS,
        )
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError('http_timeout_seconds must be a positive finite number')
        self.http_timeout_seconds = float(timeout)
        self.service = None
        self.calendar_id = None
        self.IDGenerator = IDGenerator()

    def _format_datetime(self, dt: datetime.datetime) -> str:
        """Return datetime as ISO 8601 string with Zulu time suffix."""
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.strftime('%Y-%m-%dT%H:%M:%SZ')

    def _parse_datetime(self, dt_str: str) -> datetime.datetime:
        """Parse ISO 8601 string to datetime object.
        Handles strings ending with Z or timezone offset.
        """
        if dt_str.endswith('Z'):
            dt_str = dt_str[:-1] + '+00:00'
        return datetime.datetime.fromisoformat(dt_str)

    async def initialize(self) -> bool:
        """
        Initialize Google Calendar service and get/create calendar.

        Returns:
            bool: True if initialization successful
        """
        try:
            self.service = self._get_calendar_service()
            if self.config.get('initialize_calendar', True):
                self.calendar_id = self._get_or_create_calendar(self.calendar_name)
            self._set_initialized(True)
            return True
        except Exception as error:
            self._log_failure('initialization', error)
            self._set_initialized(False)
            return False

    async def health_check(self) -> bool:
        """
        Check if Google Calendar service is accessible.

        Returns:
            bool: True if healthy, False otherwise
        """
        if not self.service or not self.calendar_id:
            return False

        try:
            # Try to get calendar info as a health check
            self.service.calendars().get(calendarId=self.calendar_id).execute()
            return True
        except Exception:
            return False

    async def shutdown(self) -> bool:
        """
        Shutdown Google Calendar adapter.

        Returns:
            bool: True (no special cleanup needed)
        """
        self.service = None
        self.calendar_id = None
        self._set_initialized(False)
        return True

    def _get_calendar_service(self):
        """
        Authenticate and return Google Calendar service object.

        Returns:
            Google Calendar service object
        """
        creds = None
        # Load existing token if available
        if self.token_path and os.path.exists(self.token_path):
            creds = Credentials.from_authorized_user_file(self.token_path, self.SCOPES)

        # If no valid credentials, initiate OAuth flow
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.config.get('allow_interactive_auth', True):
                    raise RuntimeError('Operator authorization required')
                if not self.credentials_path or not os.path.exists(self.credentials_path):
                    raise FileNotFoundError(
                        f"Credentials file not found at {self.credentials_path}." +
                        " Please get OAuth 2.0 Client IDs from " +
                        "Google Cloud Console."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(
                    self.credentials_path, self.SCOPES
                )
                creds = flow.run_local_server(port=0)

            # Save credentials for next run
            if not self.token_path:
                raise ValueError(
                    'GOOGLE_CALENDAR_TOKEN_PATH or calendar.token_path is required.'
                )
            token_parent = os.path.dirname(self.token_path)
            if token_parent:
                os.makedirs(token_parent, exist_ok=True)
            with open(self.token_path, 'w') as token:
                token.write(creds.to_json())

        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=CalendarHttp(timeout=self.http_timeout_seconds),
        )
        return build('calendar', 'v3', http=http,
                     requestBuilder=CalendarReadRequest)

    def preview_calendar_hint_scope(self, owner):
        """Bind saved request hints to this owner's initialized OAuth grant."""
        if (not self.is_initialized or getattr(self.prefetch_preview_availability, '__func__', None)
                is not GoogleCalendarAdapter.prefetch_preview_availability):
            return None
        http = getattr(self.service, '_http', None)
        credentials = getattr(http, 'credentials', None)
        if (not isinstance(http, google_auth_httplib2.AuthorizedHttp)
                or not isinstance(credentials, Credentials)
                or not credentials.client_id or not credentials.refresh_token):
            return None
        scope = ('calendar-preview-hints-v1', owner, credentials.client_id, credentials.refresh_token)
        return sha256(json.dumps(scope, separators=(',', ':')).encode()).hexdigest()

    def _get_or_create_calendar(self, calendar_summary: str) -> str:
        """
        Get existing calendar by summary or create a new one.
        Returns calendar ID.
        """
        matches = [calendar for calendar in self.list_visible_calendars()
                   if calendar.get('summary') == calendar_summary]
        if len(matches) > 1:
            raise RuntimeError('Calendar: несколько календарей с одинаковым названием; создание остановлено.')
        if matches:
            self.calendar_id = matches[0]['id']
            return self.calendar_id

        # Create new calendar
        calendar_body = {
            'summary': calendar_summary,
            'timeZone': 'UTC'  # We'll store events in UTC as per ICS
        }
        created = self.service.calendars().insert(body=calendar_body).execute()
        self.calendar_id = created['id']
        return self.calendar_id

    def _get_events_in_range(self, time_min: str, time_max: str) -> List[Dict]:
        """
        Fetch events in the given time range.

        Args:
            time_min: Start time in ISO format with Z
            time_max: End time in ISO format with Z

        Returns:
            List of event objects
        """
        try:
            events_result = self.service.events().list(
                calendarId=self.calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy='startTime'
            ).execute()
            return events_result.get('items', [])
        except HttpError as error:
            self._log_failure('read', error)
            return []

    def list_visible_calendars(self) -> List[Dict[str, Any]]:
        """Return calendars the authenticated user can read.

        This is intentionally read-only.  Planning uses the result to reserve
        genuine external commitments; it does not infer permission to change
        them.
        """
        if self.service is None:
            raise RuntimeError('Adapter not initialized')
        return self._calendar_list_pages(self._execute_preview_read(self._calendar_list_request(None), 'list'))

    def _calendar_list_request(self, page_token, *, preview=False):
        fields = {'fields': self.PREVIEW_CALENDAR_LIST_FIELDS} if preview else {}
        return self.service.calendarList().list(pageToken=page_token, maxResults=250, **fields)

    def _calendar_list_pages(self, response, *, preview=False):
        calendars: List[Dict[str, Any]] = []
        while True:
            calendars.extend(response.get('items', []))
            page_token = response.get('nextPageToken')
            if not page_token:
                return calendars
            response = self._execute_preview_read(self._calendar_list_request(page_token, preview=preview), 'list')

    def preview_collection_limit(self):
        """Advertise the extension only when both preview methods support it."""
        if (getattr(self.prefetch_preview_availability, '__func__', None)
                is GoogleCalendarAdapter.prefetch_preview_availability
                and getattr(self.get_preview_event_pairs, '__func__', None) is GoogleCalendarAdapter.get_preview_event_pairs):
            return self.PREVIEW_COLLECTION_PREFETCH_LIMIT
        return 0

    def prefetch_preview_availability(self, calendar_hints, start, end, *, replacement_id=None, collection_id=None,
                                      saved_hints=False):
        """Read the calendar list, fusing event pages only for previously listed IDs."""
        if self.service is None:
            raise RuntimeError('Adapter not initialized')
        calendar_ids = list(dict.fromkeys(calendar_hints))
        if not calendar_ids:
            return self._list_preview_calendars(replacement_id, collection_id)
        # Keep the optional full-collection probe within the availability batch limit.
        probe_id = replacement_id or collection_id
        probe_key = ('full', probe_id)
        include_probe = len(calendar_ids) <= 8 and probe_id in calendar_ids
        versioned_id = probe_id if include_probe and not replacement_id else None
        calendar_ids = calendar_ids[:9]
        entries = [(None, self._calendar_list_request(None, preview=True))]
        entries.extend((calendar_id, self._availability_request(
            calendar_id, None, start, end, **({'include_etag': True} if calendar_id == versioned_id else {})))
                       for calendar_id in calendar_ids)
        if include_probe:
            entries.append((probe_key, self._preview_probe_request(probe_id, replacement_id)))
        try:
            observed = self._execute_read_batch(
                entries, 'calendar_availability_prefetch_http_batch', defer_errors=True)
        except Exception as error:
            status = getattr(getattr(error, 'resp', None), 'status', None)
            if saved_hints and (isinstance(error, KeyError) or status in {401, 403}):
                # The SDK can raise before delivering the CalendarList member
                # if a hinted member is missing or the envelope is rejected.
                # A direct CalendarList verifies any real authorization failure.
                return self._list_preview_calendars(replacement_id, collection_id)
            unsupported_batch = status in {400, 404, 405, 413, 415, 501}
            if not transient_error(error) and (
                    status in {401, 403} or not (isinstance(error, BatchError) or unsupported_batch)):
                raise
            return self._list_preview_calendars(replacement_id, None)
        if saved_hints and None not in observed:
            return self._list_preview_calendars(replacement_id, collection_id)
        first_page, error = observed[None]
        if error is not None:
            if transient_error(error):
                return self._list_preview_calendars(replacement_id, collection_id)
            raise error
        calendars = self._calendar_list_pages(first_page, preview=True)
        pages = PreviewAvailabilityPages(calendars, replacement_id, collection_id)
        for calendar in calendars:
            calendar_id = calendar.get('id')
            if not calendar_id or calendar_id not in observed:
                continue
            page, error = observed[calendar_id]
            if error is not None and (saved_hints or transient_error(error)):
                continue
            # Batch members may run in either order. If the role changed
            # between the event read and the list, read the events again.
            if page is not None and page.get('accessRole') != calendar.get('accessRole'):
                continue
            pages[calendar_id] = (page, error)
            if calendar_id == versioned_id:
                pages.versioned_horizon_id = versioned_id
        if include_probe:
            self._accept_preview_probe(pages, pages.get(probe_id, (None, None))[0], observed.get(probe_key), start, end)
        record_google_read('discovery', fused=1, visible=len(calendars), reused=len(pages))
        return calendars, pages

    def _list_preview_calendars(self, replacement_id, collection_id):
        page = self._execute_preview_read(self._calendar_list_request(None, preview=True), 'list')
        calendars = self._calendar_list_pages(page, preview=True)
        record_google_read('discovery', visible=len(calendars))
        return calendars, PreviewAvailabilityPages(calendars, replacement_id, collection_id)

    def _preview_probe_request(self, probe_id, replacement_id):
        if replacement_id:
            return self._empty_calendar_request(probe_id, include_role=True)
        return self._preview_collection_request(probe_id, None, projected=True)

    def _accept_preview_probe(self, pages, horizon_page, proof_response, start, end):
        if not proof_response or not isinstance(horizon_page, dict):
            return
        proof, error = proof_response
        role = pages.probe_role
        if (error is not None or not isinstance(proof, dict) or proof.get('kind') != 'calendar#events'
                or role not in {'owner', 'writer'} or proof.get('accessRole') != role
                or horizon_page.get('accessRole') != role):
            return
        if pages.replacement_id:
            empty = self._is_empty_calendar_page(proof)
            if not empty or not (horizon_page.get('items') or horizon_page.get('nextPageToken')):
                pages.replacement_empty = empty
            return
        if self._same_identity_versions_in_horizon(proof, horizon_page, start, end):
            pages.identity_collection = (pages.probe_id, proof)

    def _same_identity_versions_in_horizon(self, collection, horizon, start, end):
        # Both views must be complete. Google can execute batch members in
        # either order, so a change in horizon membership or ETag needs a new read.
        if collection.get('nextPageToken') or horizon.get('nextPageToken'):
            return False
        start = self._parse_datetime(self._format_datetime(start))
        end = self._parse_datetime(self._format_datetime(end))
        try:
            expected = {}
            for event in collection.get('items', []):
                if event.get('status') == 'cancelled':
                    continue
                if 'recurrence' in event or 'recurringEventId' in event:
                    return False
                left = self._parse_datetime(event['start']['dateTime'])
                right = self._parse_datetime(event['end']['dateTime'])
                if left < end and start < right:
                    if not event['id'] or not event['etag'] or event['id'] in expected:
                        return False
                    expected[event['id']] = event['etag']
            observed = {}
            for event in horizon.get('items', []):
                if event.get('status') == 'cancelled':
                    continue
                if not event['id'] or not event['etag'] or event['id'] in observed:
                    return False
                observed[event['id']] = event['etag']
        except (AttributeError, KeyError, TypeError, ValueError):
            # All-day, recurring, or malformed rows are left to ordinary validation.
            return False
        return bool(expected) and expected == observed

    def calendar_is_accessible(self, calendar_id: str) -> bool:
        """Only collection 404 means this saved binding is unavailable."""
        try:
            request = self.service.events().list(calendarId=calendar_id, maxResults=1, fields='items(id)')
            self._execute_preview_read(request, 'bound_probe')
            return True
        except HttpError as error:
            if getattr(error.resp, 'status', None) == 404:
                return False
            raise

    def calendar_is_empty_for_preview(self, calendar_id: str) -> bool:
        """Prove the full collection, including tombstones, is empty for this preview."""
        page = self._execute_preview_read(self._empty_calendar_request(calendar_id), 'empty_probe')
        return self._is_empty_calendar_page(page)

    def _empty_calendar_request(self, calendar_id, *, include_role=False):
        fields = 'kind,nextPageToken,items(id)' + (',accessRole' if include_role else '')
        return self.service.events().list(calendarId=calendar_id, maxResults=1, showDeleted=True, fields=fields)

    @staticmethod
    def _is_empty_calendar_page(page):
        return (isinstance(page, dict) and page.get('kind') == 'calendar#events'
                and 'nextPageToken' not in page and page.get('items', []) == [])

    def create_replacement_calendar(self, name: str, marker: str, *, allow_create: bool, before_create=None) -> str:
        """Recover this operation's secondary calendar, or spend its journaled creation attempt."""
        if not isinstance(marker, str) or not marker.strip():
            raise ValueError('A calendar recovery marker is required')
        description = f'PersonalOS plan recovery: {marker}'
        found = None
        page_token = None
        while True:
            page = self.service.calendarList().list(
                pageToken=page_token, showHidden=True, maxResults=250,
                fields='nextPageToken,items(id,description,accessRole,primary)',
            ).execute()
            for item in page.get('items', []):
                if item.get('description') != description:
                    continue
                identifier = item.get('id')
                if (item.get('accessRole') != 'owner' or item.get('primary')
                        or not isinstance(identifier, str) or not identifier.strip()
                        or (found is not None and identifier != found)):
                    raise RuntimeError('The marked calendar is ambiguous or not an owned secondary calendar')
                found = identifier
            page_token = page.get('nextPageToken')
            if not page_token:
                break
        if found is not None:
            return found
        if not allow_create:
            raise RuntimeError('Calendar creation outcome is unknown; no marked calendar found')

        request = self.service.calendars().insert(body={
            'summary': name, 'description': description, 'timeZone': 'UTC',
        })
        if before_create is not None:
            before_create()
        try:
            created = self._insert_replacement_once(request)
        except HttpError as error:
            if error.resp.status in {400, 401, 403, 429}:
                raise CalendarCreationRejected(error.resp, error.content, uri=error.uri) from error
            raise
        identifier = created.get('id')
        if not isinstance(identifier, str) or not identifier.strip() or created.get('description') != description:
            raise RuntimeError('Marked calendar creation was not confirmed')
        return identifier

    def _insert_replacement_once(self, request):
        if isinstance(request, HttpRequest) and isinstance(request.http, google_auth_httplib2.AuthorizedHttp):
            # httplib2 can resend a POST on a stale connection, even with num_retries=0.
            # This calendar has no client-assigned ID; a lost response must go back to lookup.
            return self._send_calendar_write_once(request)
        return request.execute(num_retries=0)

    def _send_calendar_write_once(self, request):
        with AuthorizedSession(request.http.credentials, max_refresh_attempts=0) as session:
            response = session.request(request.method, request.uri, data=request.body, headers=request.headers,
                                       timeout=self.http_timeout_seconds, allow_redirects=False)
            if not 200 <= response.status_code < 300:
                rejected = (request.method == 'PATCH' and request.headers.get('If-Match')
                            and response.status_code == 412)
                error = CalendarUpdateRejected if rejected else HttpError
                raise error(httplib2.Response({'status': str(response.status_code)}), response.content)
            return response.json()

    def replacement_calendar(self, old_id: str, name: str, *, allow_create: bool, before_create=None) -> str:
        """Resolve a missing app calendar without a first-page/name ambiguity."""
        calendars = self.list_visible_calendars()
        if any(item.get('id') == old_id for item in calendars):
            raise RuntimeError('Calendar is listed but unreadable; restore access first')
        matches = [item for item in calendars if item.get('summary') == name]
        if len(matches) > 1 or (matches and matches[0].get('accessRole') not in {'owner', 'writer'}):
            raise RuntimeError('Replacement calendar is ambiguous or not writable')
        if matches:
            identifier = matches[0]['id']
            if not self.calendar_is_accessible(identifier):
                raise RuntimeError('Replacement calendar is unavailable')
            return identifier
        if not allow_create:
            raise RuntimeError('Calendar creation outcome is unknown; check calendars before retrying')
        if before_create is not None:
            before_create()
        created = self.service.calendars().insert(body={
            'summary': name, 'timeZone': 'UTC',
            'description': 'PersonalOS: восстановление календаря подготовок',
        }).execute()
        identifier = created.get('id')
        if not isinstance(identifier, str) or not identifier or identifier == old_id:
            raise RuntimeError('Replacement calendar creation was not confirmed')
        return identifier

    def list_events_in_calendar(
        self,
        calendar_id: str,
        start: datetime.datetime,
        end: datetime.datetime,
    ) -> List[Dict[str, Any]]:
        """Read one calendar over a horizon, including recurring instances."""
        if self.service is None:
            raise RuntimeError('Adapter not initialized')
        events: List[Dict[str, Any]] = []
        page_token = None
        while True:
            response = self.service.events().list(
                calendarId=calendar_id,
                timeMin=self._format_datetime(start),
                timeMax=self._format_datetime(end),
                singleEvents=True,
                orderBy='startTime',
                pageToken=page_token,
            ).execute()
            events.extend(response.get('items', []))
            page_token = response.get('nextPageToken')
            if not page_token:
                return events

    def _availability_request(self, calendar_id, page_token, start, end, *, include_etag=False):
        version = ',etag' if include_etag else ''
        return self.service.events().list(
            calendarId=calendar_id, pageToken=page_token,
            timeMin=self._format_datetime(start), timeMax=self._format_datetime(end),
            singleEvents=True, orderBy='startTime', maxResults=2500,
            fields=f'accessRole,nextPageToken,items(id{version},status,summary,description,start(dateTime),end(dateTime))',
        )

    def list_availability_events(self, calendar_ids, start, end, *, first_pages=None):
        """Read fresh event intervals across calendars, following each calendar's own pages."""
        if self.service is None:
            raise RuntimeError('Adapter not initialized')
        events = {calendar_id: [] for calendar_id in calendar_ids}
        first_pages = first_pages if first_pages is not None else {}
        versioned_id = (first_pages.versioned_horizon_id
                        if isinstance(first_pages, PreviewAvailabilityPages) else None)
        pending = []
        for calendar_id in events:
            page, error = first_pages.get(calendar_id, (None, None))
            if error is not None:
                raise error
            if page is None:
                pending.append((calendar_id, None))
            else:
                events[calendar_id].extend(page.get('items', []))
                if page.get('nextPageToken'):
                    pending.append((calendar_id, page['nextPageToken']))
        while pending:
            next_pages = []
            # A single calendar page may contain thousands of events. Bound each response batch.
            for offset in range(0, len(pending), 10):
                members = pending[offset:offset + 10]
                probe_id = None
                if (1 < len(members) < 10 and isinstance(first_pages, PreviewAvailabilityPages)
                        and first_pages.probe_role in {'owner', 'writer'} and (first_pages.probe_id, None) in members):
                    probe_id = first_pages.probe_id
                    if not first_pages.replacement_id:
                        versioned_id = probe_id
                requests = [(calendar_id, self._availability_request(
                    calendar_id, token, start, end, **({'include_etag': True} if calendar_id == versioned_id else {})))
                            for calendar_id, token in members]
                if len(requests) == 1:
                    calendar_id, request = requests[0]
                    pages = {calendar_id: self._execute_preview_read(request, 'availability')}
                else:
                    optional = ()
                    probe_key = None
                    if probe_id is not None:
                        probe_key = ('full', probe_id)
                        requests.append((probe_key, self._preview_probe_request(probe_id, first_pages.replacement_id)))
                        optional = (probe_key,)
                    def read_batch():
                        return retry_read(
                            lambda: self._execute_read_batch(requests, 'calendar_availability_http_batch',
                                                             optional=optional),
                            reconnect=lambda: _reconnect_read(self.service._http, 'availability'))

                    try:
                        observed = read_batch()
                    except HttpError as error:
                        if probe_key is None or first_pages.replacement_id or error.resp.status != 413:
                            raise
                        # The collection member can make a previously viable batch too large.
                        requests.pop()
                        probe_key = None
                        optional = ()
                        observed = read_batch()
                    pages = {calendar_id: observed[calendar_id][0] for calendar_id, _ in members}
                    if probe_key is not None:
                        self._accept_preview_probe(first_pages, pages[probe_id], observed.get(probe_key), start, end)
                for calendar_id, page in pages.items():
                    events[calendar_id].extend(page.get('items', []))
                    if page.get('nextPageToken'):
                        next_pages.append((calendar_id, page['nextPageToken']))
            pending = next_pages
        return events

    def move_external_event(
        self,
        calendar_id: str,
        event_id: str,
        start: datetime.datetime,
        end: datetime.datetime,
    ) -> Optional[str]:
        """Move an external event only after an application-level approval."""
        if self.service is None:
            raise RuntimeError('Adapter not initialized')
        event = self.service.events().get(
            calendarId=calendar_id, eventId=event_id,
        ).execute()
        event['start'] = {'dateTime': self._format_datetime(start)}
        event['end'] = {'dateTime': self._format_datetime(end)}
        updated = self.service.events().update(
            calendarId=calendar_id, eventId=event_id, body=event,
        ).execute()
        return updated.get('id')

    async def sync_events_to_calendar(self, events: List[Any]) -> Dict[str, Any]:
        """
        Sync events from planning system to Google Calendar.

        Args:
            events: List of events (UniversityEvent, PreparationBlock, Task, etc.)

        Returns:
            Dict with sync results
        """
        if not self._is_initialized:
            raise RuntimeError("Adapter not initialized. Call initialize() first.")

        result = {
            'success': True,
            'events_processed': len(events),
            'events_created': 0,
            'events_updated': 0,
            'events_skipped': 0,
            'errors': [],
            'warnings': []
        }

        try:
            # Parse ICS-style events to sync
            group_events = []
            for event in events:
                if hasattr(event, 'is_group_event') and event.is_group_event:
                    group_events.append(event)
                elif isinstance(event, UniversityEvent) and event.is_group_event:
                    group_events.append(event)

            if not group_events:
                result['warnings'].append("No group events to sync")
                return result

            # Determine time range for fetching existing events
            times = [ev.dtstart for ev in group_events] + [ev.dtend for ev in group_events]
            min_time = min(times)
            max_time = max(times)
            buffer_before = datetime.timedelta(days=1)
            buffer_after = datetime.timedelta(days=1)
            time_min = self._format_datetime(min_time - buffer_before)
            time_max = self._format_datetime(max_time + buffer_after)

            existing_events = self._get_events_in_range(time_min, time_max)

            # Build sets for deduplication
            existing_uids = set()
            existing_summary_time = set()
            for ev in existing_events:
                uid = ev.get('iCalUID')
                if uid:
                    existing_uids.add(uid)

                summary = ev.get('summary', '')
                summary_normalized = ' '.join(summary.split())
                start_str = ev.get('start', {}).get('dateTime')
                end_str = ev.get('end', {}).get('dateTime')
                if start_str and end_str:
                    try:
                        start_dt = self._parse_datetime(start_str)
                        end_dt = self._parse_datetime(end_str)
                        existing_summary_time.add(
                            (summary_normalized, start_dt, end_dt))
                    except Exception as error:
                        self._log_failure('event-time validation', error)
                        result['warnings'].append(
                            'Could not parse an existing event time for dedup.'
                        )

            # Sync each event
            for ev in group_events:
                uid = ev.uid
                summary_normalized = ev.summary_normalized
                dtstart = ev.dtstart
                dtend = ev.dtend
                is_duplicate = False

                if uid in existing_uids:
                    result['warnings'].append(
                        f"Event already exists (UID: {uid}), skipping."
                    )
                    is_duplicate = True
                    result['events_skipped'] += 1
                elif (summary_normalized, dtstart, dtend) in existing_summary_time:
                    result['warnings'].append(
                        f"Event already exists (summary+time: {ev.summary} at {dtstart}), skipping."
                    )
                    is_duplicate = True
                    result['events_skipped'] += 1

                if not is_duplicate:
                    event_id = self._insert_event(ev)
                    if event_id:
                        result['events_created'] += 1
                    else:
                        result['errors'].append(
                            f"Failed to insert event: {ev.summary}"
                        )
                        result['success'] = False

        except Exception as error:
            self._log_failure('sync', error)
            result['success'] = False
            result['errors'].append('Unexpected Google Calendar sync failure.')

        return result

    def insert_personal_plan(self, event_id, title, start, end):
        """Insert into the user's primary calendar with a stable retry ID."""
        event = self.service.events().insert(calendarId='primary', body={
            'id': event_id,
            'summary': title,
            'start': {'dateTime': self._format_datetime(start)},
            'end': {'dateTime': self._format_datetime(end)},
        }).execute()
        if event.get('id') != event_id:
            raise RuntimeError('Personal calendar write was not confirmed')
        return event_id

    def _insert_event(
        self, event_data: Any, calendar_id: Optional[str] = None,
        *, strict: bool = False,
    ) -> Optional[str]:
        """
        Insert a new event into Google Calendar.

        Args:
            event_data: Event object (UniversityEvent, PreparationBlock, etc.)

        Returns:
            Event ID if successful, None otherwise
        """
        try:
            start_str = self._format_datetime(event_data.dtstart)
            end_str = self._format_datetime(event_data.dtend)

            event_body = {
                'summary': event_data.summary,
                'location': getattr(event_data, 'location', ''),
                'description': getattr(event_data, 'description', ''),
                'start': {
                    'dateTime': start_str,
                },
                'end': {
                    'dateTime': end_str,
                },
                'iCalUID': event_data.uid,
                'reminders': {
                    'useDefault': True,
                },
            }
            system_block_id = getattr(event_data, 'system_block_id', None)
            if system_block_id:
                event_body['extendedProperties'] = {'private': {
                    'personal_os_block_id': system_block_id,
                    'personal_os_source_event_id': str(
                        getattr(event_data, 'system_source_event_id', ''),
                    ),
                    'personal_os_operation_id': str(
                        getattr(event_data, 'system_operation_id', ''),
                    ),
                }}

            # Set color based on event type if available
            event_type = getattr(event_data, 'event_type', None)
            if event_type:
                event_type_key = getattr(event_type, 'value', event_type)
                event_body['colorId'] = self.COLOR_MAP.get(
                    event_type_key, self.COLOR_MAP['default']
                )

            event = self.service.events().insert(
                calendarId=calendar_id or self.calendar_id, body=event_body
            ).execute()

            return event.get('id')

        except HttpError as error:
            # A strict insert conflict is never authorization to update.
            # Projection journals may reread and accept an exact completed
            # write, but must preserve any differing/manual event.
            target_calendar_id = calendar_id or self.calendar_id
            if self._is_duplicate_error(error):
                uid = str(getattr(event_data, 'uid', ''))
                if strict:
                    self.get_event_by_uid(target_calendar_id, uid, strict=True)
                    raise
                existing_id = self.event_exists_by_uid(target_calendar_id, uid)
                if existing_id:
                    return self._update_event(target_calendar_id, existing_id, event_data)
            if strict:
                raise
            self._log_failure('insert', error)
            return None
        except Exception as error:
            if strict:
                raise
            self._log_failure('insert', error)
            return None

    def _update_event(
        self,
        calendar_id: str,
        event_id: str,
        event_data: Any,
        *, strict: bool = False, expected_etag: Optional[str] = None,
        restore_cancelled: bool = False, single_request: bool = False,
    ) -> Optional[str]:
        """Update a Google event by its Google event ID."""
        try:
            if restore_cancelled and not expected_etag:
                raise ValueError('Restoration requires an exact Calendar version')
            event_body = {
                'summary': event_data.summary,
                'location': getattr(event_data, 'location', ''),
                'description': getattr(event_data, 'description', ''),
                'start': {'dateTime': self._format_datetime(event_data.dtstart)},
                'end': {'dateTime': self._format_datetime(event_data.dtend)},
                'iCalUID': event_data.uid,
                'reminders': {'useDefault': True},
            }
            system_block_id = getattr(event_data, 'system_block_id', None)
            if system_block_id:
                event_body['extendedProperties'] = {'private': {
                    'personal_os_block_id': system_block_id,
                    'personal_os_source_event_id': str(
                        getattr(event_data, 'system_source_event_id', ''),
                    ),
                    'personal_os_operation_id': str(
                        getattr(event_data, 'system_operation_id', ''),
                    ),
                }}
            event_type = getattr(event_data, 'event_type', None)
            if event_type:
                event_type_key = getattr(event_type, 'value', event_type)
                event_body['colorId'] = self.COLOR_MAP.get(
                    event_type_key, self.COLOR_MAP['default']
                )
            if expected_etag:
                # Guarded beta updates preserve user reminders and unrelated fields.
                event_body.pop('reminders', None)
            if restore_cancelled:
                event_body['status'] = 'confirmed'
            method = self.service.events().patch if expected_etag else self.service.events().update
            request = method(
                calendarId=calendar_id or self.calendar_id,
                eventId=event_id,
                body=event_body,
            )
            if expected_etag:
                request.headers['If-Match'] = expected_etag
            if single_request:
                if not (isinstance(request, HttpRequest) and isinstance(request.http, google_auth_httplib2.AuthorizedHttp)):
                    return NotImplemented
                updated = self._send_calendar_write_once(request)
            else:
                updated = request.execute()
            return updated.get('id')
        except HttpError as error:
            if strict:
                raise
            self._log_failure('update', error)
            return None

        except Exception as error:
            if strict:
                raise
            self._log_failure('update', error)
            return None

    def update_event_once(self, calendar_id, event_id, event_data, *, expected_etag):
        """Return NotImplemented before writing if single-send PATCH is unavailable."""
        if not expected_etag or getattr(self._update_event, '__func__', None) is not GoogleCalendarAdapter._update_event:
            return NotImplemented
        return self._update_event(calendar_id, event_id, event_data, strict=True,
                                  expected_etag=expected_etag, single_request=True)

    def restore_cancelled_event(self, calendar_id, event_id, event_data, *, expected_etag):
        """Restore one journal-authorized tombstone with a conditional PATCH."""
        return self._update_event(calendar_id, event_id, event_data, strict=True,
                                  expected_etag=expected_etag, restore_cancelled=True)

    async def sync_events_from_calendar(self, start_time: datetime.datetime,
                                      end_time: datetime.datetime) -> List[Any]:
        """
        Sync events from Google Calendar to planning system.

        Args:
            start_time: Start of time range to sync
            end_time: End of time range to sync

        Returns:
            List of events converted to planning system format
        """
        if not self._is_initialized:
            raise RuntimeError("Adapter not initialized. Call initialize() first.")

        time_min = self._format_datetime(start_time)
        time_max = self._format_datetime(end_time)

        google_events = self._get_events_in_range(time_min, time_max)
        events = []

        for gevent in google_events:
            try:
                # Convert Google Calendar event to UniversityEvent
                uid = gevent.get('iCalUID', '')
                if not uid:
                    continue

                start_dt = self._parse_datetime(gevent['start']['dateTime'])
                end_dt = self._parse_datetime(gevent['end']['dateTime'])

                # Determine event type from colorId or description
                event_type = EventType.UNKNOWN
                color_id = gevent.get('colorId')
                if color_id:
                    # Reverse lookup color ID to event type
                    for etype, color in self.COLOR_MAP.items():
                        if color == color_id and etype != 'default':
                            event_type = EventType(etype)
                            break

                event = UniversityEvent(
                    uid=uid,
                    summary=gevent.get('summary', ''),
                    description=gevent.get('description', ''),
                    location=gevent.get('location', ''),
                    dtstart=start_dt,
                    dtend=end_dt,
                    event_type=event_type,
                    is_group_event=True  # Assuming synced events are group events
                )
                events.append(event)

            except Exception as error:
                self._log_failure('event conversion', error)
                continue

        return events

    async def delete_event(self, event_id: str) -> bool:
        """
        Delete an event from Google Calendar.

        Args:
            event_id: ID of event to delete

        Returns:
            bool: True if deletion successful
        """
        if not self._is_initialized:
            raise RuntimeError("Adapter not initialized. Call initialize() first.")

        try:
            self.service.events().delete(
                calendarId=self.calendar_id,
                eventId=event_id
            ).execute()
            return True
        except HttpError as error:
            if self._was_already_deleted(error):
                # DELETE is deliberately idempotent: a previous rollback or a
                # user deletion has already achieved the desired state.
                return True
            self._log_failure('delete', error)
            return False
        except Exception as error:
            self._log_failure('delete', error)
            return False

    def get_event_by_uid(
        self, calendar_id: str, uid: str, *, strict: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return an event by UID, with legacy ownership discovery on request.

        ``strict=True`` is intentionally an indexed exact-iCalUID lookup only.
        Personal sync uses it so a missing new event never becomes a 1970--2100
        calendar scan.  The default retains legacy marker discovery for callers
        that still rely on it.
        """
        if not uid:
            return None
        # Prefer Google's indexed exact filter. This is the normal path for
        # personal university projections and avoids a full calendar scan.
        try:
            result = self.service.events().list(
                calendarId=calendar_id, iCalUID=uid,
            ).execute()
        except HttpError as error:
            if getattr(error.resp, 'status', None) == 404:
                raise CalendarReadUnavailable(404) from error
            raise
        if strict and (result.get('nextPageToken') or len(result.get('items', [])) > 1):
            raise RuntimeError('Calendar: неоднозначный UID; запись остановлена.')
        for event in result.get('items', []):
            if event.get('iCalUID') == uid:
                return event

        if strict:
            return None

        # Legacy projections may predate the normalized iCal UID. Preserve
        # their private-property and description ownership markers on miss.
        time_min = self._format_datetime(datetime.datetime(1970, 1, 1))
        time_max = self._format_datetime(datetime.datetime(2100, 1, 1))
        page_token = None
        while True:
            request = {
                'calendarId': calendar_id,
                'timeMin': time_min,
                'timeMax': time_max,
                'singleEvents': True,
                'orderBy': 'startTime',
            }
            if page_token:
                request['pageToken'] = page_token
            events_result = self.service.events().list(**request).execute()
            for event in events_result.get('items', []):
                if event.get('iCalUID') == uid:
                    return event
                properties = event.get('extendedProperties', {}).get('private', {})
                if properties.get('personal_os_block_id') == uid:
                    return event
                if f'AI Calendar Block: {uid}' in event.get('description', ''):
                    return event
            page_token = events_result.get('nextPageToken')
            if not page_token:
                return None

    def _preview_collection_request(self, calendar_id, page_token, *, projected=False):
        fields = {'fields': self.PREVIEW_COLLECTION_FIELDS} if projected else {}
        page_size = self.PREVIEW_COLLECTION_PREFETCH_LIMIT if projected else 250
        return self.service.events().list(calendarId=calendar_id, pageToken=page_token,
                                          maxResults=page_size, **fields)

    def get_preview_event_pairs(self, calendar_id: str, identities: Dict[str, Optional[str]], *, exact_uids=(),
                                first_page=None):
        """Index a fresh collection for ordinary previews; verify exceptions by exact reads."""
        if first_page is not None and first_page.get('nextPageToken'):
            first_page = None
        forced = {uid: event_id for uid, event_id in identities.items() if not event_id or uid in exact_uids}
        if len(forced) == len(identities):
            with preview_stage('calendar_preview_exact_fallback'):
                return self.get_event_pairs(calendar_id, forced)

        # One UID query plus an ID query for each known provider ID.
        forced_requests = len(forced) + sum(bool(event_id) for event_id in forced.values())
        pairs = {}
        by_uid = {}
        by_id = {}
        page_token = None
        with preview_stage('calendar_preview_collection'):
            # Bound the scan for unexpectedly large calendars. Exact reads
            # remain available if we cannot index the complete collection.
            for page_index in range(4):
                with preview_stage('calendar_preview_events_list'):
                    combine_exact = page_index == 0 and 0 < forced_requests < self.IDENTITY_BATCH_LIMIT
                    if page_index == 0 and first_page is not None:
                        page = first_page
                        if combine_exact:
                            pairs = self.get_event_pairs(calendar_id, forced)
                    else:
                        request = self._preview_collection_request(calendar_id, page_token)
                        if combine_exact:
                            responses = self._read_event_pair_responses(calendar_id, forced, first_page=request)
                            page = responses[None][0]
                            pairs = self._decode_event_pairs(forced, responses)
                        elif isinstance(request, CalendarReadRequest):
                            page = self._execute_preview_read(request, 'collection')
                        else:
                            page = retry_read(request.execute, reconnect=lambda: self.service._http.close())
                for item in page.get('items', []):
                    uid = item.get('iCalUID')
                    event_id = item.get('id')
                    if uid in identities:
                        by_uid.setdefault(uid, []).append(item)
                    if event_id:
                        by_id.setdefault(event_id, []).append(item)
                page_token = page.get('nextPageToken')
                if not page_token:
                    break

        exact = {}
        for uid, saved_id in identities.items():
            if uid in pairs:
                continue
            matches = by_uid.get(uid, [])
            saved_matches = by_id.get(saved_id, [])
            if (uid not in forced and not page_token and len(matches) == len(saved_matches) == 1
                    and matches[0] is saved_matches[0] and matches[0].get('status') == 'confirmed'
                    and not any(field in matches[0] for field in ('recurrence', 'recurringEventId'))):
                pairs[uid] = (matches[0], saved_matches[0])
            else:
                # Preserve exact semantics for missing, new, cancelled,
                # recurring, or ambiguous identities.
                exact[uid] = saved_id
        if exact:
            with preview_stage('calendar_preview_exact_fallback'):
                pairs.update(self.get_event_pairs(calendar_id, exact))
        return pairs

    @staticmethod
    def _execute_preview_read(request, phase):
        with measure_google_read(phase, 1):
            try:
                result = request.execute()
            except Exception:
                record_google_read(phase, errors=1)
                raise
            record_google_read(phase, items=_read_item_count(result))
        return result

    def _execute_read_batch(self, entries, stage, *, allow_missing=(), defer_errors=False, optional=()):
        observed = {}
        batch = self.service.new_batch_http_request()
        for index, (key, request) in enumerate(entries):
            def received(request_id, response, exception, key=key):
                observed[key] = (response, exception)
            batch.add(request, request_id=str(index), callback=received)
        phase = self._BATCH_PHASES[stage]
        with preview_stage(stage), measure_google_read(phase, len(entries)):
            try:
                batch.execute()
            except Exception:
                record_google_read(phase, errors=1)
                raise
        record_google_read(phase, errors=len(entries) - len(observed) + sum(
            error is not None for _, error in observed.values()), items=sum(
            _read_item_count(page) for page, _ in observed.values()))
        if defer_errors:
            return observed
        errors = [(key, error) for key, (_, error) in observed.items() if error is not None and key not in optional]
        # A permission or other permanent failure takes precedence over a transient error.
        for key, error in errors:
            if not transient_error(error) and not (key in allow_missing and self._was_already_deleted(error)):
                raise error
        for _, error in errors:
            if transient_error(error):
                raise error
        return observed

    def get_event_pairs(self, calendar_id: str, identities: Dict[str, Optional[str]], *,
                        require_matching_uid: bool = False, retry_transient: bool = True):
        """Fresh exact UID/ID reads in bounded HTTP batches; no writes or cache.

        A successful UID collection read must accompany an absent saved ID.
        Any partial/error/ambiguous result invalidates the entire read. An
        archival reconciliation also rejects a contradictory exact UID result.
        """
        responses = self._read_event_pair_responses(calendar_id, identities, retry_transient=retry_transient)
        return self._decode_event_pairs(identities, responses, require_matching_uid=require_matching_uid)

    def _read_event_pair_responses(self, calendar_id, identities, *, first_page=None, retry_transient=True):
        requests_to_send = []
        if first_page is not None:
            requests_to_send.append((None, first_page))
        for uid, event_id in identities.items():
            requests_to_send.append(((uid, 'uid'), self.service.events().list(
                calendarId=calendar_id, iCalUID=uid)))
            if event_id:
                requests_to_send.append(((uid, 'id'), self.service.events().get(
                    calendarId=calendar_id, eventId=event_id)))
        responses = {}
        for offset in range(0, len(requests_to_send), self.IDENTITY_BATCH_LIMIT):
            entries = requests_to_send[offset:offset + self.IDENTITY_BATCH_LIMIT]
            # A missing collection page is a calendar error. Only exact reads
            # may return a tombstone or missing ID for the caller to reconcile.
            identity_keys = {key for key, _ in entries if key is not None}

            def read_batch():
                return self._execute_read_batch(entries, 'calendar_identity_http_batch', allow_missing=identity_keys)

            with preview_stage('calendar_identity_batch_with_retries'):
                observed = (retry_read(read_batch, reconnect=lambda: _reconnect_read(self.service._http, 'identity'))
                            if retry_transient else read_batch())
                responses.update(observed)
        return responses

    def _decode_event_pairs(self, identities, responses, *, require_matching_uid=False):
        result = {}
        for uid, event_id in identities.items():
            collection, error = responses[(uid, 'uid')]
            if error is not None:
                if isinstance(error, HttpError) and getattr(error.resp, 'status', None) == 404:
                    raise CalendarReadUnavailable(404) from error
                raise error
            items = collection.get('items', [])
            if collection.get('nextPageToken') or len(items) > 1:
                raise RuntimeError('Calendar: неоднозначный UID; запись остановлена.')
            if require_matching_uid and items and items[0].get('iCalUID') != uid:
                raise RuntimeError('Calendar вернул несовпадающий UID в точном поиске.')
            remote = next((item for item in items if item.get('iCalUID') == uid), None)
            by_id = None
            if event_id:
                by_id, error = responses[(uid, 'id')]
                if error is not None:
                    if not isinstance(error, HttpError) or not self._was_already_deleted(error):
                        raise error
                    by_id = None  # Collection above proved access to this calendar.
            result[uid] = (remote, by_id)
        return result

    def get_event_by_id(self, calendar_id: str, event_id: str, *, strict: bool = True):
        """Read the exact event before reusing a saved provider ID."""
        try:
            return self.service.events().get(
                calendarId=calendar_id, eventId=event_id,
            ).execute()
        except HttpError as error:
            if self._was_already_deleted(error):
                # Event GET uses 404 both for a missing event and an inaccessible
                # calendar. Only a successful collection read proves the former.
                try:
                    self.service.events().list(
                        calendarId=calendar_id, maxResults=1, fields='items(id)',
                    ).execute()
                except HttpError as probe_error:
                    if getattr(probe_error.resp, 'status', None) == 404:
                        raise CalendarReadUnavailable(404) from probe_error
                    raise
                return None
            if strict:
                raise
            self._log_failure('event lookup', error)
            return None

    def event_exists_by_uid(self, calendar_id: str, uid: str) -> Optional[str]:
        """Compatibility lookup returning an ID and swallowing read errors."""
        try:
            event = self.get_event_by_uid(calendar_id, uid, strict=False)
            return event.get('id') if event else None
        except Exception as error:
            self._log_failure('event lookup', error)
            return None

    @staticmethod
    def _is_duplicate_error(error: HttpError) -> bool:
        """Return whether Google rejected an insert because it already exists."""
        return getattr(getattr(error, 'resp', None), 'status', None) == 409

    def _delete_event(self, calendar_id: str, event_id: str, *, strict: bool = False,
                      expected_etag: Optional[str] = None) -> bool:
        """
        Delete an event from Google Calendar by its ID.
        This is a private method to match the expected interface in PersonalEventSyncService.
        """
        # Draft projection and rollback are synchronous transactions. Calling
        # the public async facade here used to create an un-awaited coroutine,
        # so the UI reported a rollback without actually deleting the event.
        if not self._is_initialized or self.service is None:
            return False
        try:
            request = self.service.events().delete(
                calendarId=calendar_id,
                eventId=event_id,
            )
            if expected_etag:
                request.headers['If-Match'] = expected_etag
            request.execute()
            return True
        except HttpError as error:
            if self._was_already_deleted(error):
                # Google returns 410 for a tombstone and 404 when the tombstone
                # has expired. Neither is an error for a sync/rollback delete.
                return True
            if strict:
                raise
            self._log_failure('delete', error)
            return False
        except Exception as error:
            if strict:
                raise
            self._log_failure('delete', error)
            return False

    @staticmethod
    def _was_already_deleted(error: HttpError) -> bool:
        """Whether Google reports that a DELETE target is already absent."""
        return getattr(getattr(error, 'resp', None), 'status', None) in {404, 410}
