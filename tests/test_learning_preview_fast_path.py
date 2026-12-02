from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from models import PersonalUniversityEvent
from services.adaptive_preparation_service import DraftPreparationBlock
from services.learning_lifecycle import LearningLifecycleStore
from services.telegram_learning_flow import TelegramLearningFlow


START = datetime(2026, 9, 24, 10, tzinfo=timezone.utc)


def lesson(uid, source_id, day):
    start = START + timedelta(days=day)
    return {'uid': uid, 'id': source_id, 'title': 'Физика (ПР)', 'event_type': 'practical',
            'start': start, 'end': start + timedelta(hours=1)}


def test_source_merge_keeps_no_op_document_and_commits_deadline_only_change(tmp_path):
    store = LearningLifecycleStore(tmp_path / 'learning.json', '42')
    events = [lesson('first', 'personal-1', 0), lesson('next', 'personal-2', 7)]
    first, _ = store.reconcile_lessons(events)
    revision = store.calendar_revision()
    identity = store.path.stat().st_ino

    assert store.reconcile_lessons(events) == []
    assert store.path.stat().st_ino == identity
    assert store.calendar_revision() == revision

    legacy = json.loads(store.path.read_bytes())
    legacy['lessons'][first['id']]['due_at'] = None
    store.path.write_text(json.dumps(legacy))
    changed, = store.reconcile_lessons(events)
    assert changed['id'] == first['id']
    assert changed['revision'] == first['revision']
    assert changed['due_at'] == events[1]['start'].isoformat()
    assert store.get_lesson(first['id']) == changed
    assert store.calendar_revision() == revision + 1


def test_material_projection_keeps_chronological_precedence_and_copy_isolation(tmp_path):
    store = LearningLifecycleStore(tmp_path / 'learning.json', '42')
    older, newer, other = store.reconcile_lessons([
        lesson('older', 'shared', 0), lesson('newer', 'shared', 7), lesson('other', 'other', 14),
    ])
    store.add_material(older['id'], 'Архивная заметка', kind='note')
    store.add_material(other['id'], 'Заметка к другому занятию', kind='note')
    assert store.lessons_with_materials({'shared'}) == {}

    store.add_material(newer['id'], 'Свежая заметка', kind='note')
    selected = store.lessons_with_materials({'shared'})
    assert set(selected) == {'shared'}
    assert selected['shared']['id'] == newer['id']
    selected['shared']['materials'][0]['text'] = 'Локальная копия'
    assert store.lessons_with_materials({'shared'})['shared']['materials'][0]['text'] == 'Свежая заметка'


def test_preview_enrichment_observes_new_material_without_disclosing_file_id(tmp_path):
    flow = TelegramLearningFlow(SimpleNamespace(directory=tmp_path, account=SimpleNamespace(id='42')))
    source = lesson('source', 'personal', 0)
    saved, = flow.store.reconcile_lessons([source])
    event = PersonalUniversityEvent('personal', 'Физика (ПР)', 'Описание', source['start'], source['end'])
    block = DraftPreparationBlock('block', 'personal', 'Подготовка', START - timedelta(minutes=30), START, 30, 'Причина')
    assert flow.enrich_events(iter([event])) == [event]
    assert flow.enrich_blocks(iter([block])) == [block]

    reopened = LearningLifecycleStore(flow.store.path, '42')
    reopened.add_material(saved['id'], 'Номера 15–20', file_id='private-telegram-file')
    enriched_event, = flow.enrich_events(iter([event]))
    enriched_block, = flow.enrich_blocks(iter([block]))
    for text in (enriched_event.description, enriched_block.reason):
        assert 'ДЗ: Номера 15–20' in text
        assert 'Фото и файлы доступны в личном чате' in text
        assert 'private-telegram-file' not in text
