"""Telegram learning dialogue with durable lesson context and private file references."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import os
from uuid import uuid4
from zoneinfo import ZoneInfo

from services.learning_lifecycle import LearningLifecycleStore, PREPARATION_OUTCOMES
from services.attendance_preferences import AttendancePreferenceStore


_FEEDBACK_BUTTON_APPEARANCE = {
    'done': ('✅', 'success'),
    'partial': ('⏳', 'primary'),
    'skipped': ('⏭️', 'danger'),
    'remainder_accept': ('📅', 'success'),
    'remainder_reject': ('↩️', 'danger'),
    'estimate_accept': ('📏', 'success'),
    'estimate_reject': ('✋', 'danger'),
    'homework_accept': ('🏁', 'success'),
}


class TelegramLearningFlow:
    def __init__(self, app):
        self.app = app
        self.store = LearningLifecycleStore(app.directory / 'learning_lifecycle.json', app.account.id)
        self.path = app.directory / 'telegram_learning_context.json'

    def _state(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile('w', dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def refresh(self):
        events = self.preference_events()
        if events:
            self.store.reconcile_lessons(events)
        blocks = [block for operation in self.app.operations.load_all().values() for block in operation.blocks]
        self.store.register_preparation_blocks(blocks)

    def preference_events(self, events=None):
        prefs = AttendancePreferenceStore.load(self.app.directory / 'attendance_preferences.json')
        if events is None:
            events = self.app.snapshot.personal_events()
        return self.app.snapshot.personal_events_with_preferences(prefs, events)

    def enrich_events(self, events):
        from dataclasses import replace
        events = list(events)
        lessons = self.store.lessons_with_materials({event.id for event in events})
        result = []
        for event in events:
            lesson = lessons.get(event.id)
            if lesson:
                description = event.description.split('\n\nУчебные материалы:\n')[0]
                event = replace(event, description=description + '\n\nУчебные материалы:\n' + learning_description(lesson))
            result.append(event)
        return result

    def enrich_blocks(self, blocks):
        from dataclasses import replace
        blocks = list(blocks)
        lessons = self.store.lessons_with_materials({block.source_event_id for block in blocks})
        result = []
        for block in blocks:
            lesson = lessons.get(block.source_event_id)
            if lesson:
                block = replace(block, reason=block.reason.split('\n\nУчебные материалы:\n')[0]
                                + '\n\nУчебные материалы:\n' + learning_description(lesson, preparation=True))
            result.append(block)
        return result

    def _reply(self, text, buttons=None):
        style = getattr(self.app.profile.load(), 'communication_style', 'friendly')
        if style == 'casual' and text.startswith('Сохранено'):
            text = text.replace('Сохранено', 'Готово', 1)
        reply = self.app.reply(text, buttons)
        context = self.store.get_context()
        if context and context.get('lesson_id'):
            reply['_learning_lesson_id'] = context['lesson_id']
            reply['_learning_kind'] = context.get('kind', 'material')
        return reply

    def bind_message(self, message_id, lesson_id, kind='material'):
        if type(message_id) is int:
            if kind.startswith('feedback:'):
                self.store.bind_feedback_prompt(message_id, kind)
                return
            lesson = self.store.get_lesson(lesson_id)
            state = self._state()
            state.setdefault('prompts', {})[str(message_id)] = {'lesson_id': lesson_id, 'kind': kind, 'revision': lesson['revision']}
            self._save(state)

    def reply_context(self, message):
        reply = message.get('reply_to_message')
        if not isinstance(reply, dict):
            return None, False
        feedback = self.store.feedback_prompt(reply.get('message_id'))
        if feedback:
            return feedback, True
        saved = self._state().get('prompts', {}).get(str(reply.get('message_id')))
        if isinstance(saved, str):
            saved = {'lesson_id': saved, 'kind': 'material'}
        if saved:
            saved = {**saved, 'message_id': reply.get('message_id')}
        return saved, True

    def lesson_for_reply(self, message):
        saved, is_reply = self.reply_context(message)
        return saved.get('lesson_id') if saved else None, is_reply

    def _changed(self, text, *, homework_lesson_id=None):
        state = self._state()
        state['sync_pending'] = True
        self._save(state)
        try:
            message = self.app.sync_learning()
        except ValueError as error:
            from services.published_plan_updates import PlanConflict
            detail = str(error)
            actionable = ('не хватает свободного времени', 'срок ДЗ уже прошёл',
                          'не найден непрерывный', 'Максимальный блок подготовки',
                          'В допустимом окне нет времени')
            message = detail if isinstance(error, PlanConflict) or any(part in detail for part in actionable) else 'Данные сохранены. Обновление Google пока не завершено; повторю автоматически.'
        except Exception:
            message = 'Данные сохранены. Обновление Google пока не завершено; повторю автоматически.'
        buttons = None
        if homework_lesson_id:
            receipt, buttons = self._homework_schedule_receipt(homework_lesson_id, message)
            text += '\n' + receipt
        return self._reply(text + ('\n' + message if message else ''), buttons)

    def _homework_estimate(self, lesson):
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        due = datetime.fromisoformat(lesson['due_at']).astimezone(zone) if lesson.get('due_at') else None
        if due:
            due_text = ('Срок сдачи: ' if lesson.get('due_explicit') else 'Предполагаемый срок сдачи: ')
            due_text += due.strftime('%d.%m.%Y %H:%M')
        else:
            due_text = 'Срок сдачи пока не задан.'
        duration = int(lesson.get('duration_minutes') or 0)
        duration_text = ('Время на ДЗ: ' if lesson.get('duration_override') else 'Оценка времени на ДЗ: ')
        duration_text += f'{duration} мин.' if duration else 'пока не задано.'
        return due_text + '\n' + duration_text

    def _homework_controls(self, lesson):
        state = self._state()
        actions = state.setdefault('estimate_actions', {})
        for old_token, saved in list(actions.items()):
            if saved.get('lesson_id') == lesson['id']:
                del actions[old_token]
        tokens = {}
        for field in ('deadline', 'duration'):
            token = uuid4().hex[:12]
            tokens[field] = token
            actions[token] = {'lesson_id': lesson['id'], 'revision': lesson['revision']}
        self._save(state)
        return [[
            {'text': 'Изменить срок', 'callback_data': f'learn:estimate:{tokens["deadline"]}:deadline'},
            {'text': 'Изменить время', 'callback_data': f'learn:estimate:{tokens["duration"]}:duration'},
        ]]

    def cancel_estimate_input(self):
        """Cancel the active estimate editor and invalidate its reply prompts."""
        state = self._state()
        active = state.pop('estimate_input', None)
        state['prompts'] = {
            message_id: prompt for message_id, prompt in state.get('prompts', {}).items()
            if prompt.get('kind') not in {'estimate_deadline', 'estimate_duration'}
        }
        self._save(state)
        context = self.store.get_context()
        if context and context.get('kind') in {'estimate_deadline', 'estimate_duration'}:
            self.store.set_context((active or context).get('lesson_id'))
        return bool(active)

    def _estimate_cancel_button(self):
        active = self._state().get('estimate_input') or {}
        token = active.get('token')
        return [[{'text': 'Отмена', 'callback_data': f'learn:estimate_cancel:{token}'}]] if token else None

    def _estimate_edit_button(self, active, action):
        return f"learn:estimate_edit:{active['token']}:{action}"

    def _estimate_prompt(self, active, *, error=None):
        lesson = self.store.get_lesson(active['lesson_id'])
        if not lesson or lesson.get('revision') != active.get('revision'):
            return self._reply('Занятие изменилось. Используй последние кнопки у сохранённого ДЗ.')
        self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        current_due = datetime.fromisoformat(lesson['due_at']).astimezone(zone) if lesson.get('due_at') else None
        due_line = current_due.strftime('%d.%m.%Y %H:%M %Z') if current_due else 'не задан'
        duration = int(lesson.get('duration_minutes') or 0)
        if active['field'] == 'duration':
            if active['stage'] == 'duration':
                text = f'Оценка сейчас: {duration or "не задана"} мин. Выбери время на ДЗ.'
                values = (15,30,45,60,90,120)
                rows = [[{'text': f'{n} мин', 'callback_data': self._estimate_edit_button(active, f'duration:{n}')}
                         for n in values[:3]],
                        [{'text': f'{n} мин', 'callback_data': self._estimate_edit_button(active, f'duration:{n}')}
                         for n in values[3:]],
                        [{'text':'Ввести своё значение','callback_data':self._estimate_edit_button(active,'duration_custom')}]]
            elif active['stage'] == 'confirm':
                text = f"Время на ДЗ: {active['draft_minutes']} мин. Сохранить?"
                rows = [[{'text':'Сохранить','callback_data':self._estimate_edit_button(active,'confirm')}]]
            else:
                text = 'Введи длительность в минутах, например 45.'
                rows = []
        elif active['stage'] == 'date':
            now = self.app.now().astimezone(zone)
            current_date = now.date()
            text = f'Срок сейчас: {due_line}. Выбери дату ({zone.key}).'
            rows = []
            weekdays = ('пн','вт','ср','чт','пт','сб','вс')
            page = int(active.get('date_page', 0))
            for offset in range(page * 7, page * 7 + 7):
                day = current_date + timedelta(days=offset)
                label = ('Сегодня' if offset == 0 else 'Завтра' if offset == 1 else weekdays[day.weekday()]) + f' {day:%d.%m.%Y}'
                row_index = (offset - page * 7) // 3
                while len(rows) <= row_index: rows.append([])
                rows[row_index].append({'text':label,'callback_data':self._estimate_edit_button(active, 'date:' + day.isoformat())})
            navigation = []
            if page > 0:
                navigation.append({'text':'← Предыдущая неделя','callback_data':self._estimate_edit_button(active, f'page:{page - 1}')})
            if page < 2:
                navigation.append({'text':'Следующая неделя →','callback_data':self._estimate_edit_button(active, f'page:{page + 1}')})
            if navigation: rows.append(navigation)
            rows.append([{'text':'Другая дата','callback_data':self._estimate_edit_button(active,'date_custom')}])
        elif active['stage'] == 'time':
            date_label = datetime.fromisoformat(active['draft_date']).strftime('%d.%m.%Y')
            text = f"Дата: {date_label}. Выбери время ({zone.key})."
            now = self.app.now().astimezone(zone)
            date = datetime.fromisoformat(active['draft_date']).date()
            times = [f'{hour:02d}:00' for hour in (0,9,12,18,23)]
            if date == now.date():
                times = [value for value in times if value > now.strftime('%H:%M')]
            rows = [[{'text':value,'callback_data':self._estimate_edit_button(active,'time:'+value)} for value in times]]
            rows.append([{'text':'Другое время','callback_data':self._estimate_edit_button(active,'time_custom')}])
            rows.append([{'text':'← Дата','callback_data':self._estimate_edit_button(active,'back_date')}])
        elif active['stage'] == 'confirm':
            due = datetime.fromisoformat(active['draft_due_at']).astimezone(zone)
            text = f'Срок сдачи: {due:%d.%m.%Y %H:%M} ({zone.key}). Сохранить?'
            rows = [[{'text':'Сохранить','callback_data':self._estimate_edit_button(active,'confirm')}],
                    [{'text':'← Изменить дату','callback_data':self._estimate_edit_button(active,'back_date')}]]
        else:
            text = error or ('Введи длительность в минутах, например 45.' if active['stage'] == 'duration_custom'
                             else 'Введи дату ДД.ММ.ГГГГ.' if active['stage'] == 'date_custom'
                             else 'Введи время ЧЧ:ММ.')
            rows = []
        if error:
            text = error + '\n' + text
        rows.append([{'text':'Отмена','callback_data':f"learn:estimate_cancel:{active['token']}"}])
        reply = self._reply(text, rows)
        reply['_learning_lesson_id'] = active['lesson_id']
        reply['_learning_kind'] = active['kind']
        reply['edit_message'] = True
        return reply

    def _advance_estimate_draft(self, active):
        active['token'] = uuid4().hex[:12]
        state = self._state()
        state['estimate_input'] = active
        self._save(state)

    def _commit_estimate_draft(self, active):
        if active.get('stage') != 'confirm':
            return self._reply('Сначала выбери значение и проверь его. Сохранённое ДЗ не изменено.')
        try:
            lesson = self.store.get_lesson(active['lesson_id'])
        except KeyError:
            lesson = None
        if not lesson or not lesson.get('active') or lesson['revision'] != active.get('revision'):
            self.cancel_estimate_input()
            return self._reply('Занятие изменилось. Сохранённое ДЗ не изменено; открой последние кнопки.')
        if active['field'] == 'duration':
            minutes = active.get('draft_minutes')
            if type(minutes) is not int or not 1 <= minutes <= 10080:
                return self._estimate_prompt(active, error='Укажи от 1 минуты до 7 дней.')
            self.store.set_homework_duration(lesson['id'], minutes)
            confirmation = f'Время на ДЗ сохранено: {minutes} мин.'
        else:
            due_at = datetime.fromisoformat(active['draft_due_at'])
            if due_at <= self.app.now():
                active['stage'] = 'date'
                active.pop('draft_due_at', None)
                self._advance_estimate_draft(active)
                return self._estimate_prompt(active, error='Срок уже прошёл. Выбери будущие дату и время.')
            self.store.set_deadline(lesson['id'], due_at)
            confirmation = f'Срок сдачи сохранён: {due_at:%d.%m.%Y %H:%M}.'
        state = self._state()
        state.pop('estimate_input', None)
        self._save(state)
        self.store.set_context(lesson['id'])
        return self._changed(confirmation + ' Пересчитаю подготовку.', homework_lesson_id=lesson['id'])

    def _homework_schedule_receipt(self, lesson_id, sync_message):
        """Report only future lesson-owned blocks present in the durable plan."""
        lesson = self.store.get_lesson(lesson_id)
        if lesson.get('attendance_opt_out') or not lesson.get('auto_preparation', True):
            return ('ДЗ сохранено. Автоматический блок подготовки не добавлен.\n' + self._homework_estimate(lesson),
                    self._homework_controls(lesson))
        state = self._state()
        verified_no_change = (sync_message == ''
                              and not self.store.has_pending_calendar_sync())
        if state.get('sync_pending') or (not verified_no_change
                                        and 'Google Calendar обновлён.' not in (sync_message or '')):
            return ('Подготовка пока не подтверждена в Google Calendar. '
                    'Сохранённое ДЗ останется в боте; повторю синхронизацию автоматически.\n'
                    + self._homework_estimate(self.store.get_lesson(lesson_id)),
                    self._homework_controls(self.store.get_lesson(lesson_id)))
        lesson = self.store.get_lesson(lesson_id)
        if not lesson:
            return 'Подготовка пока не подтверждена: не удалось сверить занятие.', None
        if 'Подготовка не перепланирована' in (sync_message or ''):
            return ('Google Calendar обновлён, но план подготовки остался прежним. '
                    'Новый интервал для этого ДЗ не подтверждён.\n' + self._homework_estimate(lesson),
                    self._homework_controls(lesson))
        settings = self.app.profile.load()
        zone = ZoneInfo(settings.profile.timezone)
        now = self.app.now().astimezone(zone)
        source_ids = set(lesson.get('source_aliases', [])) | {lesson.get('source_personal_id'), lesson_id}
        slots = []
        for operation in self.app.operations.load_all().values():
            if operation.projection_pending:
                continue
            plan_rows = (operation.published_plan or {}).get('rows', {})
            for block in operation.blocks:
                row = plan_rows.get(block.id)
                if (row and row.get('kind') == 'preparation'
                        and block.id.startswith('learning-prep:')
                        and not block.manual_conflict
                        and block.source_event_id in source_ids
                        and block.end.astimezone(zone) > now):
                    slots.append((block.start.astimezone(zone), block.end.astimezone(zone)))
        slots.sort()
        lesson_start = datetime.fromisoformat(lesson['start']).astimezone(zone)
        lesson_when = lesson_start.strftime('%d.%m.%Y %H:%M')
        if not slots:
            next_step = ('В расписании пока нет следующего такого занятия, поэтому срок сдачи не определён. '
                         'Укажи срок кнопкой «Изменить срок», чтобы назначить подготовку.\n'
                         if not lesson.get('due_at') else '')
            return (f'ДЗ сохранено по занятию «{lesson["course"]}» ({lesson_when}). '
                    'Время подготовки пока не назначено.\n' + next_step + self._homework_estimate(lesson),
                    self._homework_controls(lesson))
        shown = slots[:3]
        lines = [f'ДЗ сохранено по занятию «{lesson["course"]}» ({lesson_when}). '
                 'Интервалы из подтверждённого плана:']
        for start, end in shown:
            end_format = '%d.%m.%Y %H:%M' if end.date() != start.date() else '%H:%M'
            lines.append(f'• {start:%d.%m.%Y %H:%M}–{end:{end_format}}')
        if len(slots) > len(shown):
            lines.append(f'И ещё интервалов: {len(slots) - len(shown)}.')
        lines.append(self._homework_estimate(lesson))
        return '\n'.join(lines), self._homework_controls(lesson)

    def _lesson(self, text, *, use_context=True):
        self.refresh()
        lessons = [row for row in self.store.lessons() if row.get('active', True)]
        # Russian inflections usually share the first five letters.
        words = re.findall(r'[\w]+', text.casefold())
        matches = []
        for row in lessons:
            tokens = re.findall(r'[\w]+', row['course'].casefold())
            if tokens and all(any(word.startswith(token[:5]) if len(token) > 3 else word == token
                                 for word in words) for token in tokens):
                matches.append(row)
        if matches:
            now = self.app.now()
            past = [row for row in matches if datetime.fromisoformat(row['start']) <= now]
            pool = past or matches
            # Different lesson types on the same day require explicit selection.
            latest_day = max(datetime.fromisoformat(row['start']).date() for row in pool) if past else min(datetime.fromisoformat(row['start']).date() for row in pool)
            pool = [row for row in pool if datetime.fromisoformat(row['start']).date() == latest_day]
            return pool[0] if len(pool) == 1 else None
        context = self.store.get_context() if use_context else None
        # An explicit unknown subject must never inherit another lesson's context.
        if re.search(r'(?i)\bпо\s+[а-яёa-z]{1,}', text):
            return None
        return self.store.get_lesson(context['lesson_id']) if context and context.get('lesson_id') else None

    def _choose(self, pending):
        state = self._state()
        token = uuid4().hex[:12]
        lessons = [row for row in self.store.lessons() if row.get('active', True)]
        now = self.app.now()
        def timestamp(row):
            value = datetime.fromisoformat(row['start'])
            if value.tzinfo is None:
                value = value.replace(tzinfo=now.tzinfo)
            return value
        lessons.sort(key=lambda row: (abs((timestamp(row) - now).total_seconds()),
                                      0 if timestamp(row) <= now else 1,
                                      -timestamp(row).timestamp()))
        if not lessons:
            state.pop('selection', None)
            self._save(state)
            from services.telegram_main_menu import with_menu_button
            return with_menu_button(self.app.reply('Активных занятий пока нет.'))
        state['selection'] = {'token': token, 'pending': pending, 'lessons': [row['id'] for row in lessons], 'page': 0}
        self._save(state)
        return self._selection_page(lessons, token, 0)

    def _selection_page(self, lessons, token, page):
        start = page * 20
        buttons = [[{'text': f"{row['course']} · {datetime.fromisoformat(row['start']):%d.%m %H:%M}",
                     'callback_data': f'learn:select:{token}:{index}'}]
                   for index, row in enumerate(lessons[start:start + 20], start)]
        pages = (len(lessons) + 19) // 20
        if page > 0 or page + 1 < pages:
            navigation = []
            if page > 0:
                navigation.append({'text': 'Назад', 'callback_data': f'learn:page:{token}:{page - 1}'})
            if page + 1 < pages:
                navigation.append({'text': 'Дальше', 'callback_data': f'learn:page:{token}:{page + 1}'})
            buttons.append(navigation)
        return self.app.reply(f'Выбери занятие по предмету, дате и времени · {page + 1}/{pages}.', buttons)

    def material_entry(self):
        """Start an explicit homework/material intake without saving a blank item."""
        self.refresh()
        return self._choose({'entry': 'material'})

    @staticmethod
    def is_schedule_image_caption(caption=''):
        return bool(re.search(r'(?i)(?:расписани|/import_schedule)', caption or ''))

    def wants_schedule_image(self, caption=''):
        explicit = self.is_schedule_image_caption(caption)
        if not self.app.enable_schedule_ocr:
            # An old /import_schedule flag must not consume an unlabelled note.
            return explicit
        state = self._state()
        if state.pop('schedule_image', False):
            self._save(state)
            return True
        self.refresh()
        return explicit

    def handle_attachment(self, message):
        saved, _ = self.reply_context(message)
        if saved and (saved['kind'].startswith('feedback:') or saved['kind'] in {'remaining', 'preparation_end'}):
            return self.app.reply('Для оценки подготовки нужен текст. Ответь на вопрос бота числами по примеру.')
        if not self.app.enable_schedule_ocr and self.is_schedule_image_caption(message.get('caption', '')):
            return self.app.schedule_ocr_deferred()
        self.refresh()
        photo = (message.get('photo') or [{}])[-1]
        file = photo if photo.get('file_id') else message.get('document', {})
        if not file.get('file_id'):
            return self._reply('Пришли фото или файл материала ещё раз.')
        pending = {'attachment': {'file_id': file['file_id'], 'file_unique_id': file.get('file_unique_id'),
                                  'source_message_id': message.get('message_id'), 'file_type': 'photo' if photo.get('file_id') else 'document'},
                   'text': message.get('caption', '')}
        reply_lesson, is_reply = self.lesson_for_reply(message)
        # A bare attachment has no reliable subject signal. Do not inherit the
        # last text-entry context; that can silently put a photo on another class.
        lesson = (self.store.get_lesson(reply_lesson) if reply_lesson else
                  None if is_reply or not pending['text'].strip() else self._lesson(pending['text'], use_context=False))
        if lesson is None:
            return self._choose(pending)
        return self._save_material(lesson, pending)

    def _save_material(self, lesson, pending):
        text = pending.get('text', '')
        kind = 'note' if re.search(r'(?i)(запомн|заметк|конспект|тема)', text) else 'homework'
        metadata = dict(pending.get('attachment', {}))
        if pending.get('source_message_id') is not None:
            metadata['source_message_id'] = pending['source_message_id']
        self.store.add_material(lesson['id'], text=text, kind=kind, **metadata)
        self.store.set_context(lesson['id'])
        return self._changed(
            f"Сохранено к занятию «{lesson['course']}». "
            + ('Заметка и материалы.' if kind == 'note' else 'ДЗ и материалы.')
            + ' Чтобы добавить ещё, ответь на вопрос бота о нужной паре или укажи предмет в сообщении. '
            + 'Фото и файлы, сохранённые к занятию, придут в начале подготовки.',
            homework_lesson_id=lesson['id'] if kind == 'homework' else None,
        )

    @staticmethod
    def _feedback_button(entry, label, action):
        emoji, style = _FEEDBACK_BUTTON_APPEARANCE[action]
        return {'text': f'{emoji} {label}', 'style': style,
                'callback_data': f"learn:feedback:{entry['token']}:{action}"}

    def _feedback_reply(self, entry, text, buttons=None, *, stage=None):
        reply = self.app.reply(text, buttons)
        if stage:
            reply.update(_learning_lesson_id=entry['lesson_id'],
                         _learning_kind=f"feedback:{entry['token']}:{stage}")
        return reply

    def _feedback_form(self, entry, error=''):
        outcome = entry['outcome']
        example = '45 3' if outcome == 'done' else (
            '0 2; 40; номера 18–20' if outcome == 'skipped' else '25 3; 40; номера 18–20')
        text = (f"{entry['course']} · {PREPARATION_OUTCOMES[outcome].lower()}. "
                f'Ответь на это сообщение: минуты и сложность от 1 до 5. Пример: {example}.')
        if outcome != 'done':
            text += ' После сложности можно через точку с запятой указать минуты остатка и что осталось.'
        return self._feedback_reply(entry, (error + '\n' if error else '') + text, stage='facts')

    def _feedback_deadline(self, entry):
        lesson = self.store.get_lesson(entry['lesson_id'])
        source = lesson.get('source_personal_id') or lesson['id']
        deadline = entry['source_deadline']
        if not deadline:
            return None
        # Use already verified Calendar times when a planned class was moved.
        # Opening the feedback form uses local data only.
        for operation in self.app.operations.load_all().values():
            base = operation.published_plan or {}
            if not base:
                continue
            effective = self.app.updates.learning_lessons(base, self.app.updates.effective_events(
                base, self.preference_events(), published_times=True)) if self.app.updates else []
            target = next((row for row in effective if (row.get('source_personal_id') or row['id']) == source), None)
            if target:
                effective_deadline = target['due_at'] if entry['homework'] else target['start']
                if not target['active'] or not effective_deadline:
                    return None
                deadline = min((deadline, effective_deadline), key=datetime.fromisoformat)
        return deadline

    def _feedback_receipt(self, entry, text):
        lines = [text]
        buttons = []
        if entry.get('remainder_status') == 'offered':
            settings = self.app.profile.load()
            zone = ZoneInfo(settings.profile.timezone)
            deadline = datetime.fromisoformat(entry['deadline']).astimezone(zone)
            start = self.app.now().astimezone(zone) + timedelta(minutes=5)
            end = min(deadline, settings.profile.planning_horizon_end(start))
            lines.append(f"Осталось {entry['remaining_minutes']} мин. {entry['remaining_text']}")
            if start < end:
                lines.append(f'Окно поиска {start:%d.%m %H:%M}–{end:%d.%m %H:%M}. Срок {deadline:%d.%m %H:%M}.')
                buttons.extend([
                    [self._feedback_button(entry, 'Запланировать остаток', 'remainder_accept')],
                    [self._feedback_button(entry, 'Оставить без переноса', 'remainder_reject')],
                ])
            else:
                lines.append(f'До срока {deadline:%d.%m %H:%M} уже нет окна для продолжения.')
        elif entry.get('remainder_status') == 'unavailable':
            lines.append(f"Осталось {entry['remaining_minutes']} мин. {entry['remaining_text']} "
                         'Продолжение не предложено: срок прошёл или не определён.')
        if entry.get('estimate_status') == 'offered':
            basis = (f"Фактически {entry['actual_minutes']} мин" if entry['outcome'] == 'done' else
                     f"Фактически {entry['actual_minutes']} мин плюс указанный остаток {entry['remaining_minutes']} мин")
            lines.append(f"{basis} при плане {entry['planned_minutes']} мин. "
                         f"Предлагаю оценку для новых подготовок по этому предмету — {entry['suggested_minutes']} мин.")
            buttons.append([self._feedback_button(entry, 'Принять оценку', 'estimate_accept'),
                            self._feedback_button(entry, 'Оставить оценку', 'estimate_reject')])
        if entry.get('homework_status') == 'offered':
            lines.append('Если ДЗ по этой паре готово целиком, его можно завершить отдельно.')
            buttons.append([self._feedback_button(entry, 'Завершить ДЗ', 'homework_accept')])
        return self._feedback_reply(entry, '\n'.join(lines), buttons)

    def _feedback_text(self, text, kind):
        _, token, stage = kind.split(':')
        entry = self.store.get_feedback(token)
        stale = 'Этот запрос о подготовке уже обработан или устарел.'
        if entry and stage == 'facts' and entry['stage'] == 'saved':
            return self._feedback_receipt(entry, 'Отзыв уже сохранён. '
                                          f"Фактически {entry['actual_minutes']} мин, сложность {entry['difficulty']} из 5.")
        if not entry or entry['stage'] != stage:
            return self.app.reply(stale)
        if stage == 'outcome':
            return self._feedback_reply(entry, 'Выбери результат кнопкой под вопросом о подготовке.')
        fields = [field.strip() for field in re.sub(r'^\s*(\d{1,5})\s+(\d{1,5})(?=\s*(?:;|$))',
                                                   r'\1;\2', text).split(';', 3)]
        number = lambda field: int(field) if re.fullmatch(r'[0-9]{1,5}', field) else None
        actual = number(fields[0])
        difficulty = number(fields[1]) if len(fields) > 1 else None
        remaining = number(fields[2]) if len(fields) > 2 else None
        if len(fields) > 2 and (entry['outcome'] == 'done' or remaining is None):
            return self._feedback_form(entry, 'Проверь формат и число минут остатка.')
        try:
            saved = self.store.save_feedback(token, actual, difficulty, remaining, fields[3] if len(fields) > 3 else '',
                                             self.app.now(), self._feedback_deadline(entry))
        except ValueError as error:
            return self._feedback_form(entry, str(error))
        if not saved:
            return self.app.reply(stale)
        return self._feedback_receipt(saved, f"Отзыв сохранён. Фактически {actual} мин, сложность {difficulty} из 5.")

    def _legacy_remaining(self, text, lesson_id, revision, message_id):
        minutes = self._minutes(text)
        if minutes is None or not 1 <= minutes <= 10080:
            return self._reply('Напиши, что осталось и сколько ещё времени нужно, например: «номера 18–20, 40 минут».')
        lesson = self.store.get_lesson(lesson_id)
        deadline = self._feedback_deadline({'lesson_id': lesson_id, 'source_deadline': lesson['due_at'], 'homework': True})
        saved = self.store.save_legacy_remainder(lesson_id, revision, minutes, text, self.app.now(), deadline, message_id)
        return (self._feedback_receipt(saved, 'Сохранено, что осталось для продолжения.') if saved
                else self.app.reply('Этот запрос о подготовке уже обработан или устарел.'))

    def _feedback_callback(self, data):
        stale = 'Эта кнопка подготовки уже использована или устарела.'
        try:
            _, _, token, action = data.split(':', 3)
        except ValueError:
            return self.app.reply(stale)
        if action in PREPARATION_OUTCOMES:
            entry = self.store.choose_feedback_outcome(token, action, self.app.now())
            return self._feedback_form(entry) if entry else self.app.reply(stale)
        entry = self.store.decide_feedback(token, action, self.app.now())
        if not entry:
            return self.app.reply(stale)
        if action == 'remainder_accept':
            from services.published_plan_updates import PlanConflict
            try:
                message = self.app.sync_learning()
            except PlanConflict as error:
                message = str(error)
            except Exception:
                message = 'Обновление Google пока не завершено. Повторю проверку автоматически.'
            result = self.store.get_feedback(token)['remainder_status']
            receipt = ('Продолжение подтверждено в Google Calendar.' if result == 'scheduled' else
                       'Решение сохранено. Время продолжения пока не подтверждено.')
            return self._feedback_reply(entry, receipt + ('\n' + message if isinstance(message, str) and message else ''))
        if action == 'estimate_accept':
            text = f"Сохранена оценка для новых подготовок: {entry['suggested_minutes']} мин."
        elif action == 'estimate_reject':
            text = 'Прежняя оценка длительности сохранена.'
        elif action == 'homework_accept':
            return self._changed('ДЗ выполнено. Обновлю будущие подготовки.')
        else:
            text = 'Отзыв сохранён. Продолжение не запланировано.'
        return self._feedback_reply(entry, text)

    def handle_text(self, text, *, lesson_id=None, source_message_id=None, unknown_reply=False, prompt_kind=None, prompt_revision=None):
        if prompt_kind and prompt_kind.startswith('feedback:'):
            return self._feedback_text(text, prompt_kind)
        if text.strip().split('@')[0] == '/import_schedule':
            if not self.app.enable_schedule_ocr:
                return self.app.schedule_ocr_deferred()
            state = self._state()
            state['schedule_image'] = True
            self._save(state)
            return self._reply('Пришли фото расписания. Проверю распознанные пары перед добавлением.')
        if text.startswith('/'):
            return None
        if prompt_kind == 'preparation_end':
            lesson = self.store.get_lesson(lesson_id)
            if prompt_revision is not None and prompt_revision != lesson['revision']:
                return self._reply('Ответ по этой подготовке уже изменился. Используй последний вопрос.')
            lowered = text.casefold().strip().strip('.!?')
            action = ('done' if lowered in {'да', 'сделал', 'готово', 'выполнено'} else
                      'incomplete' if lowered in {'нет', 'не сделал', 'не успел'} else None)
            if action:
                return self.handle_callback(self.store.callback_data(lesson_id, action))
            return self.app.reply('Ответь «Да» или «Нет» на этот вопрос о подготовке.')
        if (prompt_kind is None and re.match(r'^\s*\d{1,5}(?:\s*;\s*|\s+)\d{1,5}\s*(?:;|$)', text)):
            return self.app.reply('Чтобы сохранить результат подготовки, ответь на сообщение с вопросом бота.')
        state = self._state()
        context = self.store.get_context()
        if prompt_kind in {None, 'remaining'} and not unknown_reply:
            replay = self.store.legacy_feedback_replay(text, source_message_id, lesson_id)
            if replay:
                return self._feedback_receipt(replay, 'Остаток уже сохранён.')
        if prompt_kind == 'remaining' or (prompt_kind is None and not unknown_reply
                and context and context['kind'] == 'remaining'):
            target = lesson_id or context['lesson_id']
            revision = prompt_revision if prompt_kind == 'remaining' else context.get('revision')
            return self._legacy_remaining(text, target, revision, source_message_id)
        if prompt_kind is None:
            active = state.get('estimate_input')
            context = self.store.get_context()
            if (not unknown_reply and active and context and context.get('lesson_id') == active.get('lesson_id')
                    and context.get('kind') == active.get('kind')):
                prompt_kind, prompt_revision = active['kind'], active['revision']
                lesson_id = lesson_id or active['lesson_id']
        pending = state.get('selection')
        learning_text = bool(re.search(r'(?i)(задал|задани|домаш|\bдз\b|запомн|заметк|конспект|номер|реши|прочита|сделат|подготовк|остал|к пятниц|к понедельник|к сред|к четверг|к вторник|к суббот|к воскрес)', text))
        context = self.store.get_context()
        if lesson_id is None and not unknown_reply and not learning_text and not pending and not (context and context.get('kind') == 'remaining') and text.casefold().strip() not in {'ничего не задали', 'ничего', 'дз нет', 'не задали', 'узнаю позже', 'позже'}:
            return None
        lesson = self.store.get_lesson(lesson_id) if lesson_id else (None if unknown_reply else self._lesson(text))
        if lesson is None:
            return self._choose({'text': text, 'source_message_id': source_message_id}) if learning_text or pending or unknown_reply else None
        if pending:
            self._save({key: value for key, value in state.items() if key != 'selection'})
            original = pending['pending']
            if original.get('attachment'):
                return self._save_material(lesson, original)
            text = original.get('text') or text
            source_message_id = original.get('source_message_id', source_message_id)
        lowered = text.casefold().strip().strip('.!?')
        if prompt_kind in {'estimate_deadline', 'estimate_duration'}:
            active = self._state().get('estimate_input') or {}
            if (active.get('lesson_id') != lesson['id'] or active.get('kind') != prompt_kind
                    or prompt_revision != lesson['revision'] or active.get('revision') != prompt_revision):
                return self._reply('Этот запрос уже изменился. Используй последние кнопки у сохранённого ДЗ.')
            if active.get('button_flow'):
                if prompt_kind == 'estimate_duration':
                    minutes = self._minutes(text) or (int(text.strip()) if text.strip().isdigit() else None)
                    if minutes is None or not 1 <= minutes <= 10080:
                        return self._estimate_prompt(active, error='Укажи длительность от 1 минуты до 7 дней.')
                    active['draft_minutes'] = minutes
                    active['stage'] = 'confirm'
                elif active.get('stage') == 'date_custom':
                    try:
                        date_value = self._deadline(text)
                        if date_value is None:
                            raise ValueError
                        local_date = date_value.astimezone(ZoneInfo(self.app.profile.load().profile.timezone)).date()
                        if local_date < self.app.now().date():
                            raise ValueError
                    except ValueError:
                        return self._estimate_prompt(active, error='Не распознал дату. Введи будущую дату ДД.ММ.ГГГГ.')
                    active['draft_date'] = local_date.isoformat()
                    active['stage'] = 'time'
                elif active.get('stage') == 'time_custom':
                    try:
                        chosen_time = datetime.strptime(text.strip(), '%H:%M').time()
                        zone = ZoneInfo(self.app.profile.load().profile.timezone)
                        due = datetime.fromisoformat(active['draft_date']).replace(
                            hour=chosen_time.hour, minute=chosen_time.minute, tzinfo=zone)
                        if due <= self.app.now():
                            raise ValueError
                    except ValueError:
                        return self._estimate_prompt(active, error='Укажи будущее время в формате ЧЧ:ММ.')
                    active['draft_due_at'] = due.isoformat()
                    active['stage'] = 'confirm'
                else:
                    try:
                        due_value = self._deadline(text)
                        if due_value is None or due_value <= self.app.now():
                            raise ValueError
                    except ValueError:
                        return self._estimate_prompt(active, error='Не распознал будущий срок. Укажи дату и время ещё раз.')
                    active['draft_due_at'] = due_value.isoformat()
                    active['stage'] = 'confirm'
                self._advance_estimate_draft(active)
                return self._estimate_prompt(active)
            if prompt_kind == 'estimate_deadline':
                try:
                    due_at = self._deadline(text)
                except ValueError:
                    due_at = None
                if due_at is None or due_at <= self.app.now():
                    return self._reply('Не распознал будущий срок. Напиши будущую дату в формате ДД.ММ или «к пятнице».',
                                       self._estimate_cancel_button())
                self.store.set_deadline(lesson['id'], due_at)
                confirmation = f'Срок сдачи сохранён: {due_at:%d.%m.%Y %H:%M}.'
            else:
                minutes = self._minutes(text)
                if minutes is None:
                    return self._reply('Не распознал время. Укажи, например, «45 минут» или «2 часа».',
                                       self._estimate_cancel_button())
                try:
                    self.store.set_homework_duration(lesson['id'], minutes)
                except ValueError:
                    return self._reply('Укажи от 1 минуты до 7 дней, например, «45 минут».',
                                       self._estimate_cancel_button())
                confirmation = f'Время на ДЗ сохранено: {minutes} мин.'
            state = self._state()
            state.pop('estimate_input', None)
            self._save(state)
            self.store.set_context(lesson['id'])
            return self._changed(confirmation + ' Пересчитаю подготовку.', homework_lesson_id=lesson['id'])
        if prompt_kind == 'preparation_check' and lowered in {'да', 'нет'}:
            return self.handle_callback(self.store.callback_data(
                lesson['id'], 'prep_yes' if lowered == 'да' else 'prep_no'))
        if prompt_kind == 'attendance' and lesson.get('attendance') is not None and lowered in {'да', 'нет', 'был', 'была', 'не был', 'не была', 'пропустил', 'пропустила'}:
            return self._reply('Посещение этой пары уже сохранено.')
        if prompt_kind in {'attendance', 'evening'} and lesson.get('attendance') is None:
            action = ('attend' if lowered in {'да', 'был', 'была'} else
                      'miss' if lowered in {'нет', 'не был', 'не была', 'пропустил', 'пропустила'} else None)
            if action:
                return self.handle_callback(self.store.callback_data(lesson['id'], action))
        if prompt_kind == 'evening' and lesson.get('attendance') is not None:
            if lowered in {'нет', 'не узнал', 'не узнала', 'пока нет'}:
                self.store.apply_callback(self.store.callback_data(lesson['id'], 'later'))
                return self._reply('Когда узнаешь, пришли материал и ДЗ к этой паре.')
            if lowered in {'да', 'узнал', 'узнала'}:
                self.store.set_context(lesson['id'])
                return self._reply('Пришли ДЗ и материалы текстом или фото либо напиши «ничего не задали».')
        if lowered in {'ничего не задали', 'ничего', 'дз нет', 'не задали'}:
            self.store.apply_callback(self.store.callback_data(lesson['id'], 'nothing'))
            return self._changed(f"{lesson['course']}: ничего не задали.")
        if lowered in {'узнаю позже', 'позже'}:
            self.store.apply_callback(self.store.callback_data(lesson['id'], 'later'))
            return self._reply('Хорошо. Вечером спрошу только недостающую информацию.')
        minutes = self._minutes(text)
        if minutes is not None and re.search(r'(?i)(подготов|врем|надо|нуж|займ)', text):
            if re.search(r'(?i)(обычно|всегда|по предмету)', text):
                self.store.set_course_duration(lesson['course'], minutes)
                homework_lesson_id = None
            else:
                homework_lesson_id = (lesson['id'] if lesson.get('homework_state') == 'assigned'
                                      and not lesson.get('completed') else None)
                self.store.set_homework_duration(lesson['id'], minutes)
            return self._changed(f'Сохранено: на подготовку {minutes} мин.', homework_lesson_id=homework_lesson_id)
        try:
            deadline = self._deadline(text)
        except ValueError:
            return self._reply('Дата не распознана. Укажи существующую дату: например, «к 30.10».')
        if deadline:
            homework_lesson_id = (lesson['id'] if lesson.get('homework_state') == 'assigned'
                                  and not lesson.get('completed') else None)
            self.store.set_deadline(lesson['id'], deadline)
            if not re.search(r'(?i)(задал|номер|упражнен|прочита|реши|сделат)', text):
                return self._changed(f'Сохранено: срок {deadline:%d.%m %H:%M}.', homework_lesson_id=homework_lesson_id)
        if not learning_text and len(text.strip()) < 3:
            return None
        return self._save_material(lesson, {'text': text, 'source_message_id': source_message_id})

    @staticmethod
    def _minutes(text):
        match = re.search(r'(\d+)\s*(мин|час)', text, re.I)
        if match:
            return int(match[1]) * (60 if match[2].casefold() == 'час' else 1)
        for phrase, value in (('два часа', 120), ('две минуты', 2), ('полтора часа', 90), ('час', 60)):
            if phrase in text.casefold():
                return value
        return None

    def _deadline(self, text):
        now = self.app.now()
        prefix = r'(?:к|до|срок(?:\s*сдачи)?|дедлайн)'
        clock = r'(?:\s*(?:в\s*)?(\d{1,2}):(\d{2}))?'
        date_core = r'(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?' + clock
        stripped = text.strip()
        prefixed_date = re.search(r'(?:^|\s)' + prefix + r'\s*:?\s*' + date_core + r'(?=\s|$)', stripped, re.I)
        date_match = prefixed_date or re.fullmatch(date_core, stripped, re.I)
        if date_match:
            groups = date_match.groups()
            day, month, year, hour, minute = groups
            if prefixed_date and hour is None:
                remainder = stripped[date_match.end():]
                if re.match(r'\s+(?:в\s*)?\d{1,2}:\d+(?:\s|$)', remainder, re.I):
                    raise ValueError('Invalid deadline time')
            try:
                return now.replace(year=int(year or now.year), month=int(month), day=int(day),
                                   hour=int(hour) if hour is not None else 9,
                                   minute=int(minute) if minute is not None else 0,
                                   second=0, microsecond=0)
            except ValueError as error:
                raise ValueError('Invalid deadline date or time') from error
        weekdays = ('понедельник', 'вторник', 'сред', 'четверг', 'пятниц', 'суббот', 'воскрес')
        for index, name in enumerate(weekdays):
            match = re.search(r'(?:^|\s)' + prefix + r'\s*:?\s*(?i:' + name + r')[а-яё]*' + clock + r'(?=\s|$)', stripped, re.I)
            if match:
                days = (index - now.weekday()) % 7 or 7
                hour, minute = match.groups()
                try:
                    return (now + timedelta(days=days)).replace(
                        hour=int(hour) if hour is not None else 9,
                        minute=int(minute) if minute is not None else 0, second=0, microsecond=0)
                except ValueError as error:
                    raise ValueError('Invalid deadline time') from error
        match = re.search(r'(?:^|\s)' + prefix + r'\s*:?\s*завтра' + clock + r'(?=\s|$)', stripped, re.I)
        if match:
            hour, minute = match.groups()
            try:
                return (now + timedelta(days=1)).replace(
                    hour=int(hour) if hour is not None else 9,
                    minute=int(minute) if minute is not None else 0, second=0, microsecond=0)
            except ValueError as error:
                raise ValueError('Invalid deadline time') from error
        return None

    def handle_callback(self, data):
        if data.startswith('learn:feedback:'):
            return self._feedback_callback(data)
        if data.startswith('learn:estimate_edit:'):
            try:
                _, _, token, action = data.split(':', 3)
            except ValueError:
                return self._reply('Эта кнопка устарела. Сохранённое ДЗ не изменено.')
            active = self._state().get('estimate_input') or {}
            if not active.get('button_flow') or active.get('token') != token:
                return self._reply('Эта кнопка устарела. Сохранённое ДЗ не изменено.')
            try:
                lesson = self.store.get_lesson(active['lesson_id'])
            except KeyError:
                lesson = None
            if not lesson or not lesson.get('active') or lesson['revision'] != active.get('revision'):
                self.cancel_estimate_input()
                return self._reply('Занятие изменилось. Сохранённое ДЗ не изменено; открой последние кнопки.')
            kind, _, value = action.partition(':')
            if action == 'confirm' and active.get('stage') == 'confirm':
                return self._commit_estimate_draft(active)
            if action == 'confirm':
                return self._reply('Эта кнопка больше не актуальна. Сохранённое ДЗ не изменено.')
            if active['field'] == 'duration' and kind == 'duration' and active['stage'] == 'duration':
                try:
                    minutes = int(value)
                    if not 1 <= minutes <= 10080: raise ValueError
                except ValueError:
                    return self._estimate_prompt(active, error='Укажи длительность от 1 минуты до 7 дней.')
                active['draft_minutes'] = minutes
                active['stage'] = 'confirm'
            elif active['field'] == 'duration' and action == 'duration_custom' and active['stage'] == 'duration':
                active['stage'] = 'duration_custom'
                self._advance_estimate_draft(active)
                self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
                return self._estimate_prompt(active)
            elif active['field'] == 'deadline' and action == 'date_custom' and active['stage'] == 'date':
                active['stage'] = 'date_custom'
                self._advance_estimate_draft(active)
                self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
                return self._estimate_prompt(active)
            elif active['field'] == 'deadline' and kind == 'page' and active['stage'] == 'date':
                try:
                    page = int(value)
                    current_page = int(active.get('date_page', 0))
                    if page not in {current_page - 1, current_page + 1} or not 0 <= page <= 2:
                        raise ValueError
                except ValueError:
                    return self._reply('Эта кнопка больше не актуальна. Выбери страницу дат ещё раз.')
                active['date_page'] = page
                self._advance_estimate_draft(active)
                self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
                return self._estimate_prompt(active)
            elif active['field'] == 'deadline' and kind == 'date' and active['stage'] == 'date':
                try:
                    selected = datetime.fromisoformat(value).date()
                    now = self.app.now().astimezone(ZoneInfo(self.app.profile.load().profile.timezone))
                    page = int(active.get('date_page', 0))
                    start_day = now.date() + timedelta(days=page * 7)
                    end_day = start_day + timedelta(days=6)
                    if selected < start_day or selected > end_day or page > 2: raise ValueError
                except ValueError:
                    return self._estimate_prompt(active, error='Эта дата уже прошла или недоступна. Выбери дату из списка.')
                active['draft_date'] = selected.isoformat()
                active['stage'] = 'time'
            elif active['field'] == 'deadline' and active['stage'] == 'time' and action == 'time_custom':
                active['stage'] = 'time_custom'
                self._advance_estimate_draft(active)
                self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
                return self._estimate_prompt(active)
            elif active['field'] == 'deadline' and active['stage'] == 'time' and kind == 'time':
                try:
                    selected_time = datetime.strptime(value, '%H:%M').time()
                    zone = ZoneInfo(self.app.profile.load().profile.timezone)
                    due = datetime.fromisoformat(active['draft_date']).replace(
                        hour=selected_time.hour, minute=selected_time.minute, tzinfo=zone)
                    if due <= self.app.now(): raise ValueError
                except ValueError:
                    return self._estimate_prompt(active, error='Это время уже прошло. Выбери будущее время.')
                active['draft_due_at'] = due.isoformat()
                active['stage'] = 'confirm'
            elif active['field'] == 'deadline' and action == 'back_date' and active['stage'] in {'time','confirm'}:
                active['stage'] = 'date'
                active.pop('draft_date', None)
                active.pop('draft_due_at', None)
            else:
                return self._reply('Эта кнопка больше не актуальна. Сохранённое ДЗ не изменено.')
            self._advance_estimate_draft(active)
            self.store.set_context(lesson['id'], kind=active['kind'], revision=active['revision'])
            return self._estimate_prompt(active)
        if data.startswith('learn:estimate:'):
            try:
                _, _, token, field = data.split(':')
            except ValueError:
                return self._reply('Эта кнопка устарела. Используй последние кнопки у сохранённого ДЗ.')
            state = self._state()
            saved = state.get('estimate_actions', {}).pop(token, None)
            self._save(state)
            if not saved or field not in {'deadline', 'duration'}:
                return self._reply('Эта кнопка уже использована или устарела. Сохранённое ДЗ не изменено.')
            try:
                lesson = self.store.get_lesson(saved['lesson_id'])
            except KeyError:
                lesson = None
            if not lesson or not lesson.get('active') or lesson['revision'] != saved.get('revision'):
                self._save(state)
                return self._reply('Занятие изменилось. Используй последние кнопки у сохранённого ДЗ.')
            self.cancel_estimate_input()
            kind = 'estimate_deadline' if field == 'deadline' else 'estimate_duration'
            state = self._state()
            state['estimate_input'] = {'lesson_id': lesson['id'], 'revision': lesson['revision'],
                                       'kind': kind, 'token': token, 'button_flow': True,
                                       'field': field, 'stage': 'date' if field == 'deadline' else 'duration'}
            self._save(state)
            self.store.set_context(lesson['id'], kind=kind, revision=lesson['revision'])
            return self._estimate_prompt(state['estimate_input'])
        if data.startswith('learn:estimate_cancel:'):
            try:
                _, _, token = data.split(':')
            except ValueError:
                return self._reply('Эта кнопка устарела. Сохранённое ДЗ не изменено.')
            active = self._state().get('estimate_input') or {}
            if active.get('token') != token:
                return self._reply('Этот редактор уже закрыт или устарел. Сохранённое ДЗ не изменено.')
            try:
                lesson = self.store.get_lesson(active['lesson_id'])
            except KeyError:
                lesson = None
            if not lesson or lesson['revision'] != active.get('revision'):
                self.cancel_estimate_input()
                return self._reply('Занятие изменилось. Сохранённое ДЗ не изменено.')
            self.cancel_estimate_input()
            reply = self._reply('Изменение срока или времени отменено. Сохранённое ДЗ не изменено.',
                                self._homework_controls(lesson))
            reply['_learning_lesson_id'] = lesson['id']
            reply['_learning_kind'] = 'material'
            reply['edit_message'] = True
            return reply
        if data.startswith('learn:page:'):
            parts = data.split(':')
            selection = self._state().get('selection', {})
            try:
                if len(parts) != 4 or parts[2] != selection.get('token'):
                    raise ValueError()
                page = int(parts[3])
                total = len(selection['lessons'])
                if page < 0 or page >= (total + 19) // 20:
                    raise ValueError()
            except (ValueError, KeyError, TypeError):
                return self._reply('Эта кнопка устарела. Пришли сообщение ещё раз.')
            state = self._state()
            state['selection']['page'] = page
            self._save(state)
            try:
                rows = [self.store.get_lesson(lesson_id) for lesson_id in selection['lessons']]
            except KeyError:
                rows = []
            if len(rows) != total or any(not row.get('active', True) for row in rows):
                state = self._state()
                state.pop('selection', None)
                self._save(state)
                return self._reply('Занятия изменились. Пришли сообщение ещё раз.')
            return self._selection_page(rows, selection['token'], page)
        if data.startswith('learn:select:'):
            parts = data.split(':')
            selection = self._state().get('selection', {})
            try:
                if len(parts) != 4 or parts[2] != selection.get('token') or int(parts[3]) < 0:
                    raise ValueError()
                lesson_id = selection['lessons'][int(parts[3])]
            except (ValueError, IndexError, KeyError):
                return self._reply('Эта кнопка устарела. Пришли сообщение ещё раз.')
            try:
                lesson = self.store.get_lesson(lesson_id)
            except KeyError:
                lesson = None
            if not lesson or not lesson.get('active', True):
                state = self._state()
                state.pop('selection', None)
                self._save(state)
                return self._reply('Занятие изменилось. Пришли сообщение ещё раз.')
            state = self._state()
            state.pop('selection', None)
            self._save(state)
            self.store.set_context(lesson_id)
            pending = selection['pending']
            if pending.get('entry') == 'material':
                return self._reply('Теперь отправь ДЗ или заметку текстом либо фото/файл ответом на это сообщение.')
            return self._save_material(lesson, pending) if pending.get('attachment') else self.handle_text(pending['text'], lesson_id=lesson_id, source_message_id=pending.get('source_message_id'))
        if not data.startswith('learn:'):
            return None
        action = data.split(':')[3] if len(data.split(':')) == 5 else None
        if action in {'attend', 'miss', 'prep_yes', 'prep_no'}:
            self.refresh()
        result = self.store.apply_callback(data)
        if result is None:
            return self._reply('Эта кнопка уже использована или устарела. Сохранённые ответы не изменены.')
        if action in {'prep_yes', 'prep_no'}:
            return self.app.reply('Ответ о подготовке сохранён.')
        lesson_id = result.get('lesson_id') or result.get('id')
        lesson = self.store.get_lesson(lesson_id) if lesson_id else result.get('lesson', {})
        if action in {'attend', 'miss'}:
            prefix = '' if action == 'attend' else 'Нужно узнать материал и ДЗ у одногруппников. Не буду придумывать задания. '
            return self._reply(prefix + 'Пришли ДЗ и материалы текстом или фото ответом на это сообщение. '
                               'Если отправляешь отдельно, укажи предмет и пару в подписи.', [[
                {'text': 'Ничего не задали', 'callback_data': self.store.callback_data(lesson['id'], 'nothing')},
                {'text': 'Узнаю позже', 'callback_data': self.store.callback_data(lesson['id'], 'later')} ]])
        if action == 'incomplete':
            return self._reply('Что осталось и сколько ещё времени нужно? Материалы уже сохранены.')
        if action == 'later':
            return self._reply('Хорошо. Напомню вечером только о недостающей информации.')
        return self._changed('ДЗ выполнено. Будущие подготовки обновлены.' if action == 'done' else 'Сохранено: ничего не задали.')

    def deliver_due(self, send_message, send_photo, send_document=None):
        access = getattr(self.app, 'access', None)
        if access and (not access.allowed() or access._state().get('resume_required')):
            return []
        self.refresh()
        settings = self.app.profile.load()
        now = self.app.now()
        sent = []
        for notification in self.store.due_notifications(now, timezone_name=settings.profile.timezone,
                                                         travel_minutes=settings.profile.travel_minutes_each_way):
            identifier = notification['id']
            resumed_at = access._state().get('resumed_at') if access else None
            if resumed_at and datetime.fromisoformat(notification['due_at']) < datetime.fromisoformat(resumed_at):
                self.store.ack_notification(identifier)
                state = self._state()
                if identifier in state.get('delivery_progress', {}):
                    state['delivery_progress'].pop(identifier)
                    self._save(state)
                continue
            if not self.store.claim_notification(identifier, now):
                continue
            lesson = self.store.get_lesson(notification['lesson_id'])
            kind = notification['kind']
            # A queued lesson can outlive the snapshot that supplied its flags.
            preferences = AttendancePreferenceStore.load(self.app.directory / 'attendance_preferences.json')
            if (not lesson['active'] or lesson.get('attendance_opt_out')
                    or preferences.subject_is_excluded(lesson['title'])):
                self.store.release_notification(identifier)
                continue
            buttons = []
            feedback_kind = None
            if kind == 'attendance':
                text = f"{lesson['course']} · {datetime.fromisoformat(lesson['start']):%d.%m %H:%M}: был на паре?"
                buttons = [[{'text': 'Был', 'callback_data': self.store.callback_data(lesson['id'], 'attend')},
                            {'text': 'Пропустил', 'callback_data': self.store.callback_data(lesson['id'], 'miss')}]]
            elif kind == 'evening':
                text = (f"{lesson['course']}: был на паре?" if lesson.get('attendance') is None else
                        f"{lesson['course']}: узнал материал и ДЗ? Пришли только недостающую информацию.")
                actions = ('attend', 'miss') if lesson.get('attendance') is None else ('nothing', 'later')
                labels = ('Был', 'Пропустил') if lesson.get('attendance') is None else ('Ничего не задали', 'Узнаю позже')
                buttons = [[{'text': label, 'callback_data': self.store.callback_data(lesson['id'], action)} for label, action in zip(labels, actions)]]
            elif kind == 'preparation_end':
                entry = self.store.prepare_feedback(notification)
                if entry is None:
                    self.store.release_notification(identifier)
                    continue
                feedback_kind = f"feedback:{entry['token']}:outcome"
                text = f"{lesson['course']}: как прошла подготовка?"
                buttons = [[self._feedback_button(entry, label, outcome)]
                           for outcome, label in PREPARATION_OUTCOMES.items()]
            elif kind == 'preparation_check':
                text = f"{lesson['course']}: удалось подготовиться к занятию?"
                buttons = [[{'text': 'Да', 'callback_data': self.store.callback_data(lesson['id'], 'prep_yes')},
                            {'text': 'Нет', 'callback_data': self.store.callback_data(lesson['id'], 'prep_no')}]]
            else:
                context = self.store.preparation_context(notification['block_id'])
                block = context['block']
                minutes = int((datetime.fromisoformat(block['end']) - datetime.fromisoformat(block['start'])).total_seconds() / 60)
                text = f"Подготовка: {lesson['course']}. Доступно {minutes} мин.\n" + learning_description(lesson, preparation=True)
            style = getattr(settings, 'communication_style', 'friendly')
            if style == 'friendly':
                text = ('Начинаем подготовку. ' if kind == 'preparation_start' else 'Подскажи, ') + text
            elif style == 'casual':
                text = ('Пора за дело. ' if kind == 'preparation_start' else 'Давай сверимся. ') + text
            try:
                state = self._state()
                progress = state.setdefault('delivery_progress', {}).setdefault(identifier, {'materials': []})
                if not progress.get('message_sent'):
                    if access and not access.allowed():
                        raise PermissionError('Access expired before notification delivery')
                    receipt = send_message(self.app.chat_id, text, buttons)
                    message_id = receipt.get('message_id') if isinstance(receipt, dict) else None
                    progress.update(message_sent=True, message_id=message_id)
                    if type(message_id) is int:
                        if feedback_kind:
                            self.store.bind_feedback_prompt(message_id, feedback_kind)
                        else:
                            state.setdefault('prompts', {})[str(message_id)] = {'lesson_id': lesson['id'], 'kind': kind, 'revision': lesson['revision']}
                    self._save(state)
                if kind == 'preparation_start':
                    for material in lesson.get('materials', []):
                        if material.get('file_id') and material['id'] not in progress['materials']:
                            sender = send_document if material.get('file_type') == 'document' and send_document else send_photo
                            if access and not access.allowed():
                                raise PermissionError('Access expired before material delivery')
                            sender(self.app.chat_id, material['file_id'])
                            progress['materials'].append(material['id'])
                            self._save(state)
                self.store.ack_notification(identifier, message_id=progress.get('message_id'))
                state['delivery_progress'].pop(identifier, None)
                self._save(state)
                sent.append(identifier)
            except Exception:
                self.store.release_notification(identifier)
        return sent


def learning_description(lesson, *, preparation=False):
    lines = []
    for material in lesson.get('materials', []):
        if material.get('text'):
            lines.append(('ДЗ: ' if material.get('kind') == 'homework' else 'Заметка: ') + material['text'])
    if preparation and lesson.get('remaining_text'):
        lines.append('Осталось: ' + lesson['remaining_text'])
    if preparation and lesson.get('remaining_minutes'):
        lines.append(f"Оставшееся время: {lesson['remaining_minutes']} мин.")
    if lesson.get('homework_state') == 'assigned' and lesson.get('due_at'):
        due = datetime.fromisoformat(lesson['due_at'])
        lines.append(f'Срок сдачи ДЗ: {due:%d.%m.%Y %H:%M}.')
    if any(material.get('file_id') for material in lesson.get('materials', [])):
        lines.append('Фото и файлы доступны в личном чате с ботом и придут в начале подготовки.')
    return '\n'.join(lines) or 'Материалы пока не добавлены.'
