"""Invite-gated transport reusing the isolated pilot domain application."""
from collections import deque
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
from uuid import uuid4

import requests

from services.preview_timing import measure_preview, preview_stage, preview_buttons, record_transport, transport_route
from services.closed_beta_runtime import ClosedBetaApplication
from services.telegram_schedule_bot import TelegramScheduleBot, message_transport
from services.tpu_preview_cache import tpu_background_wave
from services.telegram_voice_transcription import (
    DAILY_LIMIT, VoiceFailure, VoiceQuotaExhausted, groq_free_api_key, transcribe_voice, valid_voice,
)
from services.user_registry import UserRegistryStore
from services.access_billing import AccessBillingError, AccessBillingStore
from services.image_schedule import download_telegram_image, ImageScheduleError
from services.telegram_natural_text_proposals import normalized_request, TEXT_PREVIEW_REQUESTS


logger = logging.getLogger(__name__)
timing_logger = logging.getLogger('services.preview_timing')


def atomic_json(path, value):
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex)
    output = temporary.open('x')
    try:
        with output:
            os.chmod(temporary, 0o600)
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Invitations:
    def __init__(self, root):
        self.root = Path(root)
        self.locks = {}
        self.guard = threading.Lock()

    def directory(self, chat):
        chat = str(chat)
        if not re.fullmatch(r'[1-9][0-9]{0,19}', chat):
            raise ValueError('Expected private Telegram user ID')
        return self.root / UserRegistryStore._user_id(chat)

    @contextmanager
    def locked(self, chat, *, blocking=True):
        directory = self.directory(chat)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.guard:
            lock = self.locks.setdefault(str(chat), threading.RLock())
        if not lock.acquire(blocking=blocking):
            yield None
            return
        try:
            fd = os.open(directory / '.access.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as handle:
                flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                try:
                    fcntl.flock(handle, flags)
                except BlockingIOError:
                    if blocking:
                        raise
                    yield None
                    return
                yield directory
        finally:
            lock.release()

    def read(self, chat):
        path = self.directory(chat) / 'access.json'
        return json.loads(path.read_text()) if path.exists() else None

    def set_access(self, chat, enabled, on_revoke=None):
        # Same lock as execution: return from revoke means no writes remain in flight.
        with self.locked(chat) as directory:
            atomic_json(directory / 'access.json', {'enabled': enabled, 'generation': uuid4().hex})
            if not enabled and on_revoke is not None:
                on_revoke(chat)


def _invited_application(directory, chat_id, adapter, *, access_store=None):
    return ClosedBetaApplication(directory, chat_id, adapter, enable_plan_updates=True,
                                 access_store=access_store)


class InvitedBot(TelegramScheduleBot):
    def __init__(self, token, root, adapter_factory, application_factory=None, google_oauth=None,
                 *, open_registration=False, bot_identity_provider=None):
        super().__init__(token, 'invite-only', '', Path(root) / 'unused')
        self.invites = Invitations(root)
        self.open_registration = open_registration
        self._bot_identity_provider = bot_identity_provider
        self._bot_username = None
        self._identity_loaded = False
        self._identity_lock = threading.Lock()
        self._preview_adapter = None
        self.adapter_factory = adapter_factory
        self.application_factory = application_factory or _invited_application
        self.google_oauth = google_oauth
        self.applications = {}
        self._access_store_lock = threading.Lock()
        self.access_store = None
        self.release_delivery = None
        self.release_delivery_stopped = False
        self._maintenance_stop = threading.Event()
        self._maintenance_thread = None

    def invalidate_google_connection(self, chat_id):
        """Drop the cached Calendar client after OAuth saves a token under the account lock."""
        self.applications.pop(str(chat_id), None)

    @contextmanager
    def _preview_session(self):
        # Only the HTTPS pool belongs to the bot. Each update owns its own
        # cookies, headers and request state, including the progress send.
        with requests.Session() as session:
            prefix = self.base_url + '/'
            if self._preview_adapter is not None:
                session.mount(prefix, self._preview_adapter)
            try:
                yield session
            finally:
                # Session.close() must not close another worker's connection.
                session.adapters.pop(prefix, None)

    def _fetch_bot_identity(self):
        if self._preview_adapter is None:
            response = requests.get(self.base_url + '/getMe', timeout=5)
        else:
            with self._preview_session() as session:
                response = session.get(self.base_url + '/getMe', timeout=5)
        response.raise_for_status()
        payload = response.json()
        return payload.get('result') if payload.get('ok') else None

    def bot_username(self):
        # Production resolves getMe at startup; direct application use stays
        # offline unless an identity provider was explicitly injected.
        with self._identity_lock:
            if self._bot_identity_provider is None:
                return self._bot_username
            if not self._identity_loaded:
                try:
                    identity = self._bot_identity_provider()
                    name = identity.get('username') if isinstance(identity, dict) else None
                    if isinstance(name, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', name):
                        self._bot_username = name
                except (requests.RequestException, ValueError, TypeError):
                    pass
                self._identity_loaded = True
            return self._bot_username

    def _shared_access_store(self, *, setup_timeout=30):
        with self._access_store_lock:
            if self.access_store is None:
                self.access_store = AccessBillingStore(self.invites.root / 'access_billing.sqlite3',
                                                       setup_timeout=setup_timeout)
            return self.access_store

    def _prepare_access_store(self):
        # Open only the existing common schema. The first admitted account
        # still provisions a new installation, and every request checks access.
        if self.application_factory is not _invited_application:
            return
        try:
            if (self.invites.root / 'access_billing.sqlite3').is_file():
                # Do not delay polling behind a concurrent SQLite writer.
                self._shared_access_store(setup_timeout=0)
        except (AccessBillingError, OSError, sqlite3.Error):
            logger.warning('Shared ledger initialization deferred until first use.')

    def _create_application(self, directory, chat_id):
        adapter = self.adapter_factory(chat_id)
        if self.application_factory is _invited_application:
            app = self.application_factory(directory / 'state', chat_id, adapter,
                                           access_store=self._shared_access_store())
        else:
            app = self.application_factory(directory / 'state', chat_id, adapter)
            if isinstance(app, ClosedBetaApplication):
                app.configure_access(self._shared_access_store())
        if isinstance(app, ClosedBetaApplication):
            app.access.bot_username_provider = self.bot_username
        return app

    @staticmethod
    def identity(update):
        if not isinstance(update, dict):
            return None
        callback = update.get('callback_query') or {}
        if not isinstance(callback, dict):
            return None
        message = callback.get('message') if callback else update.get('message')
        if not isinstance(message, dict):
            return None
        chat = message.get('chat') or {}
        if not isinstance(chat, dict):
            return None
        sender = callback.get('from') if callback else message.get('from')
        chat_id = str(chat.get('id'))
        if (chat.get('type') != 'private' or not isinstance(sender, dict)
                or str(sender.get('id')) != chat_id
                or not re.fullmatch(r'[1-9][0-9]{0,19}', chat_id)
                or type(update.get('update_id')) is not int or update['update_id'] < 0):
            return None
        return chat_id

    FAILURE = ('Действие не завершено. Повтори /weekly_preview; часть записи могла сохраниться. '
               'При повторной ошибке обратись к оператору.')
    RECOVERY = ('Предыдущий запрос был прерван или его ответ не доставлен. '
                'Часть записи могла сохраниться. Выполни новый /weekly_preview '
                'и проверь план перед новым подтверждением.')
    PREVIEW_COMMANDS = {'/weekly_preview', '/preparations', '/update_all', '/update_schedule'}
    PREVIEW_ACK = ('Проверяю расписание и Google Calendar. Это может занять несколько минут. '
                   'Запись начнётся только после отдельного подтверждения.')

    def _send_preview_ack(self, chat_id, route, accepted_at):
        try:
            self.send_message(chat_id, self.PREVIEW_ACK)
            record_transport(route, 'preview_message', accepted_at)
        except (requests.RequestException, RuntimeError):
            logger.debug('Telegram preview progress unavailable.')
            return False
        return True

    def _start_preview_ack(self, progress, delivery, chat_id, accepted_at, route):
        session = delivery.enter_context(self._preview_session())
        delivered = False

        def send():
            nonlocal delivered
            token = message_transport.set(session)
            try:
                delivered = self._send_preview_ack(chat_id, route, accepted_at)
            finally:
                message_transport.reset(token)

        def finish(thread=None):
            if thread is not None:
                with preview_stage('ack'):
                    thread.join()
            if delivered:
                # The progress thread has finished using this chat's connection.
                token = message_transport.set(session)
                delivery.callback(message_transport.reset, token)

        thread = threading.Thread(target=send, name='telegram-preview-progress')
        try:
            thread.start()
        except RuntimeError:
            with preview_stage('ack'):
                send()
            progress.callback(finish)
        else:
            progress.callback(finish, thread)

    def _handle_locked(self, update, chat_id, directory, access, *, accepted_at=None, start_ack=None):
        cursor = directory / 'last_update.json'
        if cursor.exists() and update['update_id'] <= json.loads(cursor.read_text()):
            return None
        # At-most-once dispatch; after a crash use a NEW preview to resume journals.
        atomic_json(cursor, update['update_id'])
        preview_requested = False
        if not update.get('callback_query'):
            text = update.get('message', {}).get('text', '')
            command = text.split()[0].split('@')[0] if isinstance(text, str) and text.split() else ''
            # Keep an interrupted-operation notice as the first reply; the
            # worker will attach it to the result of this fresh preview.
            preview_requested = ((command in self.PREVIEW_COMMANDS or normalized_request(text) in TEXT_PREVIEW_REQUESTS)
                                 and not (directory / 'interrupted_update.json').exists())
            if command == '/bot_stats':
                from services.telegram_access_flow import has_free_telegram_access
                if not has_free_telegram_access(chat_id):
                    return {'text': 'Команда недоступна.', 'buttons': []}
                cutoff = time.time() - 7 * 24 * 60 * 60
                accounts = list(self.invites.root.glob('user-*/access.json'))
                used = recent = 0
                for account in accounts:
                    try:
                        last_update = (account.parent / 'last_update.json').stat().st_mtime
                    except FileNotFoundError:
                        continue
                    used += 1
                    recent += last_update >= cutoff
                return {'text': f'Статистика MyAiCalendar\nАккаунтов с сохранённым доступом: {len(accounts)}'
                                f'\nВзаимодействовали с ботом: {used}\nЗа последние 7 дней: {recent}',
                        'buttons': []}
            if command == '/privacy':
                if self.google_oauth and self.google_oauth.redirect_uri:
                    base = self.google_oauth.redirect_uri.rsplit('/google/oauth/callback', 1)[0]
                    return {'text': 'Политика конфиденциальности MyAiCalendar: ' + base + '/privacy', 'buttons': []}
                return {'text': 'Политику конфиденциальности можно запросить: artemii.borisov22@gmail.com', 'buttons': []}
            if command == '/connect_google':
                if self.google_oauth is None:
                    return {'text': 'Подключение Google пока не настроено оператором.', 'buttons': []}
                return self.google_oauth.create_link(chat_id, access['generation'])
        if (update.get('callback_query') or {}).get('data') == 'main:connect_google':
            cached = self.applications.get(chat_id)
            if cached:
                cached[1].pending = None
                personal_plans = getattr(cached[1], 'personal_plans', None)
                if personal_plans:
                    personal_plans.clear()
                plan_ui = getattr(cached[1], 'plan_ui', None)
                if plan_ui:
                    plan_ui.clear()
                handler = getattr(cached[1], 'handler', None)
                if handler:
                    handler.cancel_profile_preferences()
            if self.google_oauth is None:
                return {'text': 'Подключение Google пока не настроено оператором.', 'buttons': []}
            return self.google_oauth.create_link(chat_id, access['generation'])
        cached = self.applications.get(chat_id)
        if not cached or cached[0] != access['generation']:
            app = self._create_application(directory, chat_id)
            self.applications[chat_id] = (access['generation'], app)
        app = self.applications[chat_id][1]
        callback = update.get('callback_query')
        with preview_stage('dispatch_access'):
            can_preview = not isinstance(app, ClosedBetaApplication) or app.access.allowed()
        if callback:
            preview_requested = (transport_route(update) in preview_buttons
                                 and not (directory / 'interrupted_update.json').exists())
        if preview_requested and can_preview:
            route = transport_route(update)
            if start_ack is None:
                with preview_stage('ack'):
                    self._send_preview_ack(chat_id, route, accepted_at)
            else:
                start_ack(route)
        if callback:
            return app.handle_callback(chat_id, callback.get('data'))
        message = update['message']
        if 'voice' in message and isinstance(app, ClosedBetaApplication):
            return self._voice_plan(app, message['voice'])
        if message.get('photo') or message.get('document'):
            if isinstance(app, ClosedBetaApplication):
                denied = app.access.guard()
                if denied:
                    return denied
            if hasattr(app, 'learning') and not app.learning.wants_schedule_image(message.get('caption', '')):
                return app.handle_attachment(chat_id, message)
            if isinstance(app, ClosedBetaApplication) and not app.enable_schedule_ocr:
                return app.schedule_ocr_deferred()
            app.pending = app.image_pending = None
            try:
                self.send_message(chat_id, 'Распознаю расписание… Проверю все занятия перед добавлением.')
            except requests.RequestException:
                pass
            try:
                content = download_telegram_image(self.base_url, message)
            except ImageScheduleError as error:
                return {'text': str(error), 'buttons': []}
            except Exception:
                return {'text': 'Не удалось загрузить изображение. Отправь его ещё раз.', 'buttons': []}
            return app.handle_image(chat_id, content, message.get('caption', ''))
        if isinstance(app, ClosedBetaApplication):
            return app.handle_text(chat_id, message.get('text'), message=message)
        return app.handle_text(chat_id, message.get('text'))

    def _voice_plan(self, app, voice):
        denied = app.access.guard()
        if denied:
            return denied
        key = groq_free_api_key()
        if not key:
            return app.reply('Голосовой ввод пока недоступен. Напиши план текстом.')
        if not app.personal_plans.voice:
            return app.reply('Чтобы добавить событие голосом, открой «Добавить личный план» → «Ввести голосом».',
                             [[{'text': 'Добавить личный план', 'callback_data': 'personal:new'}]])
        if not valid_voice(voice):
            return app.reply('Отправь одно голосовое до 60 секунд и до 2 МБ или напиши план текстом.')
        today = datetime.now(timezone.utc).date().isoformat()
        quota_file = app.directory / 'personal_plan_voice_quota.json'
        quota = json.loads(quota_file.read_text()) if quota_file.exists() else {}
        used = quota.get('count', 0) if quota.get('date') == today else 0
        if used >= DAILY_LIMIT:
            return app.reply('На сегодня лимит голосовых исчерпан. Можно добавить план текстом.')
        try:
            transcript = transcribe_voice(self.base_url, voice, key)
        except VoiceQuotaExhausted:
            logger.warning('Voice processing failed at groq_response; HTTP 429.')
            return app.reply('Лимит голосового распознавания исчерпан. Можно добавить план текстом.')
        except VoiceFailure as error:
            suffix = f'; HTTP {error.status}' if type(error.status) is int else ''
            if error.reason:
                suffix += f'; reason {error.reason}'
            logger.warning('Voice processing failed at %s%s.', error.stage, suffix)
            if error.reason == 'network_access':
                return app.reply('Groq отклонил подключение с сервера. Можно ввести время текстом.')
            if error.category == 'invalid':
                return app.reply('Не удалось распознать аудио. Отправь голосовое ещё раз или напиши план текстом.')
            return app.reply('Сервис распознавания временно недоступен. Попробуй ещё раз или напиши план текстом.')
        except Exception:
            logger.warning('Voice processing failed at unexpected fallback.')
            return app.reply('Не удалось расшифровать голосовое. Попробуй ещё раз или напиши план текстом.')
        atomic_json(quota_file, {'date': today, 'count': used + 1})
        response = app.personal_plans.propose(transcript, voice=True)
        response['text'] = f'Распознано: «{transcript}»\n\n' + response['text']
        return response

    def access_for_update(self, update, chat_id):
        """Admit only a new private /start; explicit revocations remain final.

        Call outside the polling condition: workers hold this account lock
        before acquiring that condition to persist their progress.
        """
        access = self.invites.read(chat_id)
        if access is not None or not self.open_registration:
            return access
        message = update.get('message')
        text = message.get('text') if isinstance(message, dict) else None
        if update.get('callback_query') or not isinstance(text, str):
            return None
        command = text.split()[0].split('@')[0] if text.split() else ''
        if command != '/start':
            return None
        with self.invites.locked(chat_id) as directory:
            access = self.invites.read(chat_id)
            if access is None:
                access = {'enabled': True, 'generation': uuid4().hex}
                atomic_json(directory / 'access.json', access)
            return access

    def process_update(self, update):
        chat_id = self.identity(update)
        if chat_id is None:
            return None
        try:
            access = self.access_for_update(update, chat_id)
            if not access or access.get('enabled') is not True:
                return None
            with self.invites.locked(chat_id) as directory:
                access = self.invites.read(chat_id)
                if not access or access.get('enabled') is not True:
                    return None
                return self._handle_locked(update, chat_id, directory, access)
        except Exception:
            return {'text': self.FAILURE, 'buttons': []}

    @tpu_background_wave()
    def run_learning_tick(self, foreground_pending=None):
        # Discover persisted applications too: notifications survive a bot restart
        # before that user sends another message.
        for access_path in self.invites.root.glob('user-*/access.json'):
            directory = access_path.parent
            registry_path = directory / 'state' / 'users_registry.json'
            if not registry_path.exists():
                continue
            try:
                accounts = UserRegistryStore(registry_path).accounts()
                for account in accounts:
                    chat_id = account.telegram_chat_id
                    with self.invites.locked(chat_id, blocking=False) as locked_directory:
                        if locked_directory is None or (foreground_pending and foreground_pending(chat_id)):
                            continue  # Leave due work persisted for the next tick.
                        access = self.invites.read(chat_id)
                        if not access or access.get('enabled') is not True:
                            continue
                        cached = self.applications.get(chat_id)
                        if not cached or cached[0] != access['generation']:
                            app = self._create_application(directory, chat_id)
                            self.applications[chat_id] = (access['generation'], app)
                        app = self.applications[chat_id][1]
                        if hasattr(app, 'background_tick'):
                            app.background_tick(self.send_message, self.send_photo, self.send_document)
            except Exception:
                logger.warning('Learning maintenance deferred for one account.')

    def _learning_worker(self, foreground_pending):
        while not self._maintenance_stop.is_set():
            self.run_learning_tick(foreground_pending)
            self._maintenance_stop.wait(30)

    def run_forever(self, *, workers=4, max_pending=64):
        # Reuse the startup getMe connection for previews. Long polling keeps
        # its separate transport. Never retry a possibly delivered POST.
        adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=workers, max_retries=0)
        try:
            self._preview_adapter = adapter
            self._run_polling(workers=workers, max_pending=max_pending)
        finally:
            self._preview_adapter = None
            adapter.close()

    def _run_polling(self, *, workers, max_pending):
        if self._bot_identity_provider is None:
            self._bot_identity_provider = self._fetch_bot_identity
        self.bot_username()
        self._prepare_access_store()
        polling = DurablePolling(self, workers=workers, max_pending=max_pending, answer_callback=self.answer_callback)
        transport = requests.Session()
        try:
            polling.start()
            self._maintenance_stop.clear()
            self._maintenance_thread = threading.Thread(target=self._learning_worker,
                args=(polling.has_pending,), name="learning-maintenance")
            self._maintenance_thread.start()
            while True:
                try:
                    capacity = polling.wait_capacity()
                    response = transport.get(f'{self.base_url}/getUpdates', params={
                        'timeout': 2, 'offset': polling.offset, 'limit': min(100, capacity),
                        'allowed_updates': ['message', 'callback_query'],
                    }, timeout=(3, 5))
                    response.raise_for_status()
                    payload = response.json()
                    if (not isinstance(payload, dict) or payload.get('ok') is not True
                            or not isinstance(payload.get('result'), list)):
                        raise ValueError('Polling unavailable')
                    received = time.time()
                    batch_at = time.monotonic()
                    for update in payload['result']:
                        if self.identity(update) is not None:
                            route = transport_route(update)
                            sent = (update.get('message') or {}).get('date')
                            if route in self.PREVIEW_COMMANDS and type(sent) is int:
                                timing_logger.info(
                                    'Telegram ingress route=%s sent_to_poll_ms=%d batch_wait_ms=%d',
                                    route, round(1000 * (received - sent)), round(1000 * (time.monotonic() - batch_at)))
                        polling.accept(update)
                    if not self.release_delivery_stopped:
                        try:
                            if self.release_delivery is None:
                                from services.release_delivery import delivery_from_environment
                                self.release_delivery = delivery_from_environment()
                            delivery_result = self.release_delivery.check_once()
                            status = delivery_result.get('status')
                            diagnostics = {
                                'sent': (logger.info, 'Release announcement sent.'),
                                'already_sent': (logger.info, 'Release announcement was already sent.'),
                                'rejected': (logger.warning, 'Release announcement stopped: rejected.'),
                                'uncertain': (logger.warning, 'Release announcement stopped: uncertain outcome.'),
                                'blocked': (logger.warning, 'Release announcement stopped: blocked.'),
                                'error': (logger.warning, 'Release announcement stopped: error.'),
                                'invalid': (logger.warning, 'Release announcement stopped: invalid configuration.'),
                                'disabled': (logger.info, 'Release announcement delivery is disabled.'),
                            }
                            if status in diagnostics:
                                log, message = diagnostics[status]
                                log(message)
                                self.release_delivery_stopped = True
                        except Exception:
                            # Release delivery is isolated from ordinary bot polling.
                            logger.warning('Release announcement stopped: error.')
                            self.release_delivery_stopped = True
                except (requests.RequestException, ValueError, KeyError):
                    time.sleep(1)
        finally:
            # No timeout/cancellation claim: the enclosing instance lock remains
            # held until ALL workers and their external calls have returned.
            transport.close()
            self._maintenance_stop.set()
            if self._maintenance_thread is not None:
                self._maintenance_thread.join()
            polling.close()


class DurablePolling:
    """Bounded local inbox. Single polling owner; fixed workers, FIFO per user.

    The snapshot commits acceptance and offset together. queued entries replay;
    started/completed entries recover with a notice, never by replaying domain work.
    A saturated inbox backpressures Telegram polling, including other users.
    """
    def __init__(self, bot, *, workers=4, max_pending=64, answer_callback=None):
        if type(workers) is not int or type(max_pending) is not int or not 1 <= workers <= max_pending:
            raise ValueError('Require 1 <= workers <= max_pending')
        self.bot = bot
        self.worker_count, self.max_pending = workers, max_pending
        self.answer_callback = answer_callback
        # UI receipts expire quickly. Prefer recent clicks when Telegram is slow.
        self.callback_acks = deque(maxlen=min(64, max_pending))
        self.callback_retry_at = 0
        # Monotonic timestamps are valid only in the accepting process.
        self.accepted_times = {}
        self.condition = threading.Condition()
        self.active = set()
        self.threads = []
        self.finished = []
        self.stopping = False
        self.failure = None
        bot.invites.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = bot.invites.root / 'polling_inbox.json'
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
        else:
            legacy = bot.invites.root / 'polling_offset.json'
            self.state = {'offset': json.loads(legacy.read_text()) if legacy.exists() else None,
                          'entries': []}
        for entry in self.state['entries']:
            if entry['status'] in {'started', 'completed'}:
                entry['status'] = 'interrupted'
                entry.pop('reply', None)
        self._save()

    @property
    def offset(self):
        with self.condition:
            return self.state['offset']

    def _save(self):
        atomic_json(self.path, self.state)

    def has_pending(self, chat):
        with self.condition:
            return any(entry['chat'] == chat for entry in self.state['entries'])

    def check_failure(self):
        if self.failure is not None:
            raise RuntimeError('Durable polling worker failed') from self.failure

    def wait_capacity(self):
        with self.condition:
            while len(self.state['entries']) >= self.max_pending:
                self.check_failure()
                self.condition.wait()
            self.check_failure()
            return self.max_pending - len(self.state['entries'])

    def start(self):
        workers = [(f'invited-beta-{index}', self._worker) for index in range(self.worker_count)]
        if self.answer_callback is not None:
            workers.append(('telegram-callback-ack', self._answer_callbacks))
        for name, target in workers:
            done = threading.Event()
            thread = threading.Thread(target=self._run_worker, args=(target, done), name=name)
            # This runtime already requires POSIX flock. Defer termination
            # signals across Thread.start's native-spawn/started-event gap so
            # a live worker can never be omitted from shutdown accounting.
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
            try:
                self.threads.append(thread)
                self.finished.append(done)
                try:
                    thread.start()
                except BaseException:
                    # A synchronous failure before native startup has no worker
                    # to await. After startup (including an injected interrupt),
                    # retain its completion event until the worker exits.
                    if thread.ident is None:
                        self.threads.remove(thread)
                        self.finished.remove(done)
                    raise
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous)

    def accept(self, update):
        if not isinstance(update, dict):
            return False
        identifier = update.get('update_id')
        if type(identifier) is not int or identifier < 0:
            return False
        # Reject acknowledged replays before a public /start can create state.
        # Do not take an account lock while holding the polling condition.
        with self.condition:
            self.check_failure()
            if self.stopping:
                raise RuntimeError('Polling is stopping')
            if self.state['offset'] is not None and identifier < self.state['offset']:
                return False
        chat = self.bot.identity(update)
        if chat is not None:
            self.bot.access_for_update(update, chat)
        with self.condition:
            while True:
                self.check_failure()
                if self.stopping:
                    raise RuntimeError('Polling is stopping')
                if self.state['offset'] is not None and identifier < self.state['offset']:
                    return False
                chat = self.bot.identity(update)
                access = self.bot.invites.read(chat) if chat else None
                allowed = access and access.get('enabled') is True
                if not allowed or len(self.state['entries']) < self.max_pending:
                    break
                # Only fixed workers execute. Queued work for an active user
                # never takes a worker slot away from an independent user.
                self.condition.wait()
            entries = list(self.state['entries'])
            if allowed:
                entries.append({'update': update, 'chat': chat,
                                'generation': access['generation'], 'status': 'queued'})
            accepted = {'offset': identifier + 1, 'entries': entries}
            atomic_json(self.path, accepted)
            self.state = accepted
            if allowed:
                accepted_at = time.monotonic()
                self.accepted_times[identifier] = accepted_at
                if self.answer_callback is not None and accepted_at >= self.callback_retry_at:
                    query_id = (update.get('callback_query') or {}).get('id')
                    if isinstance(query_id, str) and query_id:
                        self.callback_acks.append((accepted_at, chat, access['generation'], query_id,
                                                   transport_route(update)))
            self.condition.notify_all()
            return bool(allowed)

    def _answer_callbacks(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.callback_acks or self.stopping or self.failure)
                if self.stopping or self.failure:
                    return
                accepted_at, chat, generation, query_id, route = self.callback_acks.popleft()
            if time.monotonic() - accepted_at >= 8:
                continue
            try:
                access = self.bot.invites.read(chat)
                if access and access.get('enabled') is True and access['generation'] == generation:
                    retry_after = self.answer_callback(query_id)
                    if retry_after is None:
                        record_transport(route, 'callback_ack', accepted_at)
                    else:
                        with self.condition:
                            self.callback_retry_at = time.monotonic() + retry_after
                            self.callback_acks.clear()
                            self.condition.notify_all()
            except Exception:
                # A transport-only receipt never retries or changes an accepted command.
                logger.debug('Telegram callback receipt unavailable.')

    def _run_worker(self, target, done):
        try:
            target()
        finally:
            done.set()

    def _worker(self):
        with requests.Session() as session:
            token = message_transport.set(session)
            try:
                self._consume_entries()
            finally:
                message_transport.reset(token)

    def _consume_entries(self):
        while True:
            with self.condition:
                while True:
                    if self.failure is not None:
                        return
                    entry = next((row for row in self.state['entries']
                                  if row['chat'] not in self.active), None)
                    if entry is not None:
                        self.active.add(entry['chat'])
                        accepted_at = self.accepted_times.pop(entry['update']['update_id'], None)
                        break
                    if self.stopping and not self.state['entries']:
                        return
                    self.condition.wait()
            try:
                self._execute(entry, accepted_at)
                with self.condition:
                    self.state['entries'].remove(entry)
                    self._save()
            except BaseException as error:
                # Fail closed on persistence errors. Keep durable work for restart.
                with self.condition:
                    self.failure = error
            finally:
                with self.condition:
                    self.active.discard(entry['chat'])
                    self.condition.notify_all()

    def _execute(self, entry, accepted_at):
        bot, chat = self.bot, entry['chat']
        update = entry['update']
        with bot.invites.locked(chat) as directory, ExitStack() as delivery:
            notice = directory / 'interrupted_update.json'
            if entry['status'] == 'interrupted':
                atomic_json(notice, {'update_id': entry['update']['update_id']})
            access = bot.invites.read(chat)
            if not access or access.get('enabled') is not True:
                return
            same_generation = access['generation'] == entry['generation']
            if entry['status'] == 'queued' and not same_generation:
                return
            if entry['status'] == 'queued':
                route = transport_route(update)
                log_load = timing_logger.isEnabledFor(logging.INFO) and (
                    route in bot.PREVIEW_COMMANDS or route in preview_buttons)
                with self.condition:
                    entry['status'] = 'started'
                    self._save()
                    if log_load:
                        queued_entries = sum(row['status'] == 'queued' for row in self.state['entries'])
                        other_active_workers = len(self.active) - 1
                if log_load:
                    timing_logger.info(
                        'Telegram preview load route=%s queued_entries=%d other_active_workers=%d',
                        route, queued_entries, other_active_workers,
                    )
                try:
                    if route in bot.PREVIEW_COMMANDS:
                        record_transport(route, 'handler_start', accepted_at)
                    # Join at most one progress send per active worker before
                    # releasing the chat lock or delivering the final reply.
                    with measure_preview(update), ExitStack() as progress:
                        start_ack = partial(bot._start_preview_ack, progress, delivery, chat, accepted_at)
                        reply = bot._handle_locked(update, chat, directory, access,
                                                   accepted_at=accepted_at, start_ack=start_ack)
                except Exception:
                    reply = {'text': bot.FAILURE, 'buttons': []}
                message = update.get('message') or {}
                # A plain preview can keep its durable started entry through
                # delivery: either status would recover with the same notice.
                plain_preview = (route in bot.PREVIEW_COMMANDS and message['text'].startswith('/')
                                 and len(message['text'].split()) == 1
                                 and not {'reply_to_message', 'voice', 'photo', 'document'}.intersection(message))
                if not plain_preview:
                    with self.condition:
                        entry['status'], entry['reply'] = 'completed', reply
                        self._save()
            else:
                # Never send an old generation's interactive approval buttons.
                reply = None
                if not same_generation:
                    atomic_json(notice, {'update_id': entry['update']['update_id']})
            if notice.exists():
                reply = dict(reply or {'text': '', 'buttons': []})
                reply['text'] = bot.RECOVERY + ('\n\n' + reply['text'] if reply['text'] else '')
            if reply:
                route = transport_route(entry['update'])
                try:
                    record_transport(route, 'reply_send', accepted_at)
                    receipt = bot.deliver_reply(chat, reply, (entry['update'].get('callback_query') or {}).get('message'))
                    record_transport(route, 'reply_delivered', accepted_at)
                    lesson_id = reply.get('_learning_lesson_id')
                    cached = bot.applications.get(chat)
                    if lesson_id and cached and isinstance(receipt, dict):
                        cached[1].learning.bind_message(receipt.get('message_id'), lesson_id, reply.get('_learning_kind', 'material'))
                    elif cached and isinstance(receipt, dict) and reply.get('edit_message'):
                        learning = cached[1].learning
                        state = learning._state()
                        if state.get('prompts', {}).pop(str(receipt.get('message_id')), None) is not None:
                            learning._save(state)
                except Exception:
                    # No domain retry on transport errors. Retain visible recovery
                    # across restarts, failed deliveries and invitation generations.
                    atomic_json(notice, {'update_id': entry['update']['update_id']})
                else:
                    if notice.exists():
                        notice.unlink()
                        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)

    def close(self):
        while True:
            try:
                with self.condition:
                    self.stopping = True
                    self.condition.notify_all()
                # Explicit completion events remain reliable even when a second
                # interrupt disrupts Python's Thread.join bookkeeping.
                for done in self.finished:
                    done.wait()
                break
            except KeyboardInterrupt:
                continue
        self.check_failure()
