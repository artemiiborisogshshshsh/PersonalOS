"""Cold invited dispatch with local SQLite and synthetic accounts only."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from services.access_billing import AccessBillingStore, TRIAL_DAYS
from services.closed_beta_runtime import ClosedBetaApplication
from services.invited_beta_runtime import InvitedBot, atomic_json
from services.telegram_access_flow import TelegramAccessFlow
from services.user_registry import UserRegistryStore
from tests.test_closed_beta_runtime import Calendar
from tests.test_invited_beta import envelope


def _bot(root):
    bot = InvitedBot('synthetic', root, lambda chat: Calendar(),
                     bot_identity_provider=lambda: {'username': 'SyntheticBot'})
    bot.send_message = lambda *args, **kwargs: None
    return bot


def test_existing_registry_must_contain_a_valid_chat_owned_by_caller(tmp_path):
    path = tmp_path / 'users_registry.json'
    UserRegistryStore(path).get_or_create('101')
    with pytest.raises(ValueError, match='another account'):
        ClosedBetaApplication(tmp_path, '202', Calendar())
    state = json.loads(path.read_text())
    state['accounts'][0]['telegram_chat_id'] = 'invalid'
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match='Invalid Telegram chat ID'):
        ClosedBetaApplication(tmp_path, 'invalid', Calendar())


def test_polling_prepares_only_shared_schema_and_checks_live_access(tmp_path, monkeypatch):
    monkeypatch.delenv('TELEGRAM_FREE_ACCESS_IDS', raising=False)
    bot = _bot(tmp_path)
    bot._prepare_access_store()
    assert bot.access_store is None
    assert not (tmp_path / 'access_billing.sqlite3').exists()
    bot.invites.set_access('101', True)
    bot.process_update(envelope(1, text='/update_schedule'))
    legacy = bot.invites.directory('101') / 'state' / 'access_billing.sqlite3'
    assert not legacy.exists()
    legacy.write_bytes(b'local file must stay untouched')

    restarted = _bot(tmp_path)

    def stop_before_polling(*args, **kwargs):
        assert restarted.access_store is not None
        assert not restarted.applications
        raise KeyboardInterrupt

    with monkeypatch.context() as startup:
        startup.setattr(AccessBillingStore, 'status', lambda *a, **kw: pytest.fail('account prefetch'))
        startup.setattr('services.invited_beta_runtime.DurablePolling', stop_before_polling)
        with pytest.raises(KeyboardInterrupt):
            restarted.run_forever()

    monkeypatch.setattr(AccessBillingStore, '__init__', lambda *a, **kw: pytest.fail('extra ledger setup'))
    reply = restarted.process_update(envelope(2, text='/update_schedule'))
    assert 'заверши /start' in reply['text']
    app = restarted.applications['101'][1]
    assert app.access.store is restarted.access_store
    assert legacy.read_bytes() == b'local file must stay untouched'
    expired = datetime.now(timezone.utc) - timedelta(days=TRIAL_DAYS + 1)
    restarted.access_store.start_trial(app.account.id, now=expired)
    assert TelegramAccessFlow.DENIED in restarted.process_update(envelope(3, text='/update_schedule'))['text']


def test_busy_shared_ledger_defers_setup_then_retries_with_normal_timeout(tmp_path, monkeypatch):
    path = tmp_path / 'access_billing.sqlite3'
    AccessBillingStore(path)
    bot = _bot(tmp_path)
    bot.invites.set_access('101', True)
    connect = sqlite3.connect
    timeouts = []

    def observe(*args, **kwargs):
        timeouts.append(kwargs['timeout'])
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', observe)
    with closing(connect(path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        bot._prepare_access_store()
        assert timeouts == [0]
        assert bot.access_store is None
    reply = bot.process_update(envelope(1, text='/update_schedule'))
    assert 'заверши /start' in reply['text']
    assert bot.applications['101'][1].access.store is bot.access_store
    assert timeouts[1:] and set(timeouts[1:]) == {30}


def test_atomic_json_syncs_both_and_only_cleans_up_own_failed_writes(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    temporary = path.with_name('.state.json.fixed')
    monkeypatch.setattr('services.invited_beta_runtime.uuid4', lambda: SimpleNamespace(hex='fixed'))
    sync = os.fsync
    synced = []

    def observe(fd):
        synced.append(stat.S_IFMT(os.fstat(fd).st_mode))
        sync(fd)

    with monkeypatch.context() as success:
        success.setattr(os, 'fsync', observe)
        success.setattr(Path, 'unlink', lambda *a, **kw: pytest.fail('unlink after rename'))
        atomic_json(path, 1)
    assert synced == [stat.S_IFREG, stat.S_IFDIR]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(TypeError):
        atomic_json(path, object())
    assert not temporary.exists()
    temporary.write_text('other writer')
    with pytest.raises(FileExistsError):
        atomic_json(path, 2)
    assert temporary.read_text() == 'other writer'
    assert path.read_text() == '1'
