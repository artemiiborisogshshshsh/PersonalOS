"""Preview and confirm a personal Google Calendar event from text or speech."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from services.calendar_availability_service import CalendarAvailabilityService
from services.telegram_main_menu import with_menu_button


EXAMPLE = 'Тренировка завтра в 18:30 на 45 минут'
MONTHS = ('января февраля марта апреля мая июня июля августа сентября октября ноября декабря').split()
DATE = r'сегодня|завтра|послезавтра|\d{1,2}\.\d{1,2}(?:\.\d{4})?|\d{1,2} (?:' + '|'.join(MONTHS) + ')'
UNITS = 'ноль один два три четыре пять шесть семь восемь девять'.split()
TEENS = 'десять одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать'.split()
NUMBER_WORDS = {word: n for n, word in enumerate(UNITS + TEENS)}
for tens, word in enumerate(('двадцать', 'тридцать', 'сорок', 'пятьдесят'), 2):
    NUMBER_WORDS[word] = tens * 10
    NUMBER_WORDS.update({f'{word} {unit}': tens * 10 + n for n, unit in enumerate(UNITS[1:], 1)})
NUMBER_WORDS['час'] = 1
WORD_NUMBER = '|'.join(sorted(NUMBER_WORDS, key=len, reverse=True))
WHEN = re.compile(
    rf'\b(?P<day>{DATE})\s*,?\s+в\s+(?P<hour>\d{{1,2}}|{WORD_NUMBER})'
    rf'(?::(?P<minute>\d{{2}})|\s+(?P<spoken_minute>{WORD_NUMBER}))?'
    r'(?:\s+(?P<period>утра|дня|вечера|ночи))?(?![\w:])', re.I,
)
VOICE_DOT_TIME = re.compile(
    rf'\b(?:{DATE})\s*,?\s+в\s+\d{{1,2}}\.(?=\d)', re.I,
)
DURATION = re.compile(
    rf'\s*,?\s+на\s+(?:(?P<minutes>\d{{1,3}}|{WORD_NUMBER})\s*(?:минут(?:у|ы)?|мин\.?)'
    rf'|(?P<hours>\d{{1,2}}|{WORD_NUMBER})\s*час(?:а|ов)?|час|полчаса)\s*[.!]?$', re.I,
)
PREFIX = re.compile(r'^(?:добавь|добавить|создай|создать|запланируй|запиши)\s+(?:личный план|личное событие|план|событие|встречу)\b[\s,:—-]*', re.I)
HOMEWORK_ACTION = re.compile(
    r'^\s*(?:я\s+)?(?:буду\s+(?:делать|выполнять|решать)|собираюсь\s+делать|запланируй|поставь)\s+'
    r'(?:дз|домашнее задание|домашку)\b', re.I)
PREPARATION_ACTION = re.compile(
    r'^\s*(?:(?P<move>перенеси|перенести)\s+подготовку|'
    r'(?:измени|изменить)\s+длительность\s+подготовки)\b[\s,:—-]*', re.I)
UNSUPPORTED_ACTION = re.compile(
    r'^\s*(?:/|(?:удали|отмени|перенеси|измени|покажи|открой|закрой|отправь|подтверди)\b)', re.I)
HOMEWORK_WORD = re.compile(r'\b(?:дз|домашнее задание|домашку|домашка)\b', re.I)


@dataclass(frozen=True)
class PersonalPlan:
    title: str
    start: datetime
    end: datetime


def _number(value):
    return int(value) if value.isdigit() else NUMBER_WORDS[value.casefold()]


def _duration_minutes(match):
    if match and match['minutes']:
        return _number(match['minutes'])
    if match and match['hours']:
        return 60 * _number(match['hours'])
    return 30 if match and 'полчаса' in match[0].casefold() else 60


def parse_personal_plan(text, now, zone):
    if not isinstance(text, str) or len(text) > 1000:
        raise ValueError('Запиши одно короткое событие.')
    text = PREFIX.sub('', ' '.join(text.split()))
    matches = list(WHEN.finditer(text))
    if len(matches) != 1:
        raise ValueError('Укажи одну дату и одно время начала.')
    match = matches[0]
    day = match['day'].casefold()
    today = now.astimezone(zone).date()
    relative = {'сегодня': 0, 'завтра': 1, 'послезавтра': 2}
    try:
        if day in relative:
            date = today + timedelta(days=relative[day])
        elif ' ' in day:
            number, month = day.split()
            date = today.replace(month=MONTHS.index(month) + 1, day=int(number))
        else:
            number, month, *year = map(int, day.split('.'))
            date = today.replace(day=number, month=month, year=year[0] if year else today.year)
        hour = _number(match['hour'])
        minute = _number(match['minute'] or match['spoken_minute'] or '0')
        if match['period']:
            if not 1 <= hour <= 12:
                raise ValueError
            period = match['period'].casefold()
            hour = hour % 12 + (12 if period in {'дня', 'вечера'} else 0)
        local = datetime(date.year, date.month, date.day, hour, minute)
        start = local.replace(tzinfo=zone)
        if (start.utcoffset() != local.replace(tzinfo=zone, fold=1).utcoffset()
                or start.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != local):
            raise ValueError
    except (ValueError, OverflowError):
        raise ValueError('Проверь дату и время.') from None
    if not now < start <= now + timedelta(days=366):
        raise ValueError('Выбери будущую дату в пределах года.')
    duration = DURATION.search(text)
    minutes = _duration_minutes(duration)
    if not 1 <= minutes <= 720 or (duration is None and re.search(r'\bна (?:\d|полтор)', text, re.I)):
        raise ValueError('Укажи длительность числом от 1 до 720 минут.')
    tail_end = duration.start() if duration and duration.start() >= match.end() else len(text)
    title = (text[:match.start()] + ' ' + text[match.end():tail_end]).strip(' ,:;—-.!?')
    if not 1 <= len(title) <= 160 or (duration and duration.start() < match.end()):
        raise ValueError('Укажи название события и поставь длительность в конец.')
    end = (start.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(zone)
    return PersonalPlan(title, start, end)


def _preparation_correction(text, now, zone, start, minutes):
    text = ' '.join(text.split())
    text = re.sub(r'^подготовка\s+', '', text, flags=re.I)
    duration = DURATION.fullmatch(' ' + text) or DURATION.fullmatch(' на ' + text)
    if duration:
        return start, _duration_minutes(duration)
    text = re.sub(r'^на\s+', '', text, flags=re.I)
    when = WHEN.match(text)
    if when:
        duration = DURATION.search(text, when.end())
        tail_end = duration.start() if duration else len(text)
        if not text[when.end():tail_end].strip(' ,.!?'):
            plan = parse_personal_plan('Подготовка ' + text, now, zone)
            return plan.start, _duration_minutes(duration) if duration else minutes
    raise ValueError('Укажи новое время или длительность. Например: «Завтра в 19:30» или «45 минут».')


class TelegramPersonalPlans:
    def __init__(self, app):
        self.app = app
        self.clear()

    def clear(self):
        self.awaiting = False
        self.voice_until = None
        self.pending = None
        self.homework_choices = None
        self.homework_selected = None
        self.homework_pending = None
        self.homework_correction = None
        self.transcript = None

    @property
    def voice(self):
        return self.voice_until is not None and self.app.now() < self.voice_until

    def entry(self, voice=False):
        self.clear()
        self.awaiting = True
        if voice:
            self.voice_until = self.app.now() + timedelta(minutes=10)
        extra = ('Отправь одно голосовое до 60 секунд. Для расшифровки аудио будет передано Groq. '
                 'Можно также отправить текст.\n' if voice else
                 'Напиши название, дату, время и длительность одним сообщением.\n')
        return with_menu_button(self.app.reply(extra + f'Например: «{EXAMPLE}».\n'
            'Для уже сохранённого ДЗ: «Буду делать ДЗ по математике завтра в 18:30».\n'
            'Для существующей подготовки: «Перенеси подготовку по математике завтра в 18:30» '
            'или «Измени длительность подготовки по математике на 45 минут».', [
            [{'text': 'Ввести голосом', 'callback_data': 'personal:voice'}]
        ] if not voice and self.app.voice_plans_enabled else []))

    def _buttons(self, token):
        return [[{'text': 'Записать в Google Calendar', 'callback_data': 'personal:save:' + token}],
                [{'text': 'Исправить', 'callback_data': 'personal:new'},
                 {'text': 'Отмена', 'callback_data': 'personal:cancel:' + token}]]

    def offer_transcript(self, text):
        self.pending = self.homework_pending = self.homework_choices = None
        token = uuid4().hex
        self.transcript = (token, text, self.app.now() + timedelta(minutes=10))
        return with_menu_button(self.app.reply(
            f'Распознано: «{text}»\nПроверь текст. Использовать его для предпросмотра?', [
                [{'text': 'Использовать текст', 'callback_data': 'personal:transcript_accept:' + token}],
                [{'text': 'Исправить текст', 'callback_data': 'personal:transcript_edit:' + token}],
            ]))

    def _transcript_callback(self, data):
        if self.transcript:
            token, text, expiry = self.transcript
            action, _, supplied = data.rpartition(':')
            if supplied == token and self.app.now() < expiry:
                self.transcript = None
                if action == 'personal:transcript_accept':
                    return self.propose(text, voice=True)
                if action == 'personal:transcript_edit':
                    self.awaiting = True
                    self.voice_until = None
                    return with_menu_button(self.app.reply('Пришли исправленный текст одним сообщением.'))
        return with_menu_button(self.app.reply('Расшифровка устарела. Отправь новое голосовое.'))

    def propose(self, text, *, voice=False):
        self.pending = self.homework_pending = self.homework_choices = self.transcript = None
        if self.homework_correction is not None:
            return self._correct_homework_edit(text)
        if PREPARATION_ACTION.match(text):
            if voice:
                text = VOICE_DOT_TIME.sub(lambda match: match[0][:-1] + ':', text)
                when = WHEN.search(text)
                if (when and not when['period'] and _number(when['hour']) < 12
                        and not re.fullmatch(r'0\d', when['hour'])):
                    return with_menu_button(self.app.reply(
                        'Уточни утро или вечер. Пришли полную команду с точным временем, например 06:30 или 18:30.'))
            return self._choose_homework(text, edit=True)
        if UNSUPPORTED_ACTION.match(text):
            return with_menu_button(self.app.reply(
                'Эту команду здесь выполнить нельзя. Опиши личное событие, запланируй сохранённое ДЗ '
                'или укажи перенос или новую длительность подготовки.'))
        names_homework = HOMEWORK_WORD.search(text)
        if self.homework_selected is not None and (voice or not names_homework):
            lesson_id, revision = self.homework_selected
            return self._homework_time(self.app.learning.store.get_lesson(lesson_id), revision, text,
                                       voice=voice)
        if names_homework:
            return self._choose_homework(text)
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        now = self.app.now()
        try:
            plan = parse_personal_plan(text, now, zone)
        except ValueError as error:
            return with_menu_button(self.app.reply(f'{error} Например: «{EXAMPLE}».'))
        self.awaiting = False
        self.voice_until = None
        token = uuid4().hex
        self.pending = (token, plan, now + timedelta(minutes=10), zone.key)
        end = plan.end.strftime('%H:%M') if plan.start.date() == plan.end.date() else plan.end.strftime('%d.%m %H:%M')
        return with_menu_button(self.app.reply(
            f'Личный план: {plan.title}\n{plan.start:%d.%m.%Y %H:%M}–{end} ({zone.key})\n'
            'Проверь детали. Перед записью проверю пересечения в Google Calendar.',
            self._buttons(token)))

    @staticmethod
    def _eligible(lesson):
        return (lesson and lesson['active'] and not lesson['completed']
                and lesson['homework_state'] == 'assigned')

    def _choose_homework(self, text, *, edit=False):
        self.homework_selected = self.homework_choices = None
        self.app.learning.refresh()
        cleaned = DURATION.sub('', WHEN.sub(' ', text)).strip(' ,.!?')
        if edit:
            cleaned = re.sub(r'(?:^|\s+)на$', '', PREPARATION_ACTION.sub('', cleaned), flags=re.I)
        subject = re.search(r'\b(?:по|к|для)\s+(.+)', cleaned, re.I)
        query_text = subject[1] if subject else cleaned if edit else ''
        query = re.findall(r'[а-яёa-z0-9]+', query_text.casefold())
        lessons = [row for row in self.app.learning.store.lessons() if self._eligible(row)]
        if edit:
            operations = list(self.app.operations.load_all().values())
            if len(operations) != 1 or not operations[0].published_plan:
                return with_menu_button(self.app.reply('Сначала опубликуй учебный план.'))
            operation = operations[0]
            now = self.app.now()
            sources = {block.source_event_id for block in operation.blocks
                       if block.id.startswith('learning-prep:') and block.start > now
                       and block.id in operation.published_plan['rows']}
            lessons = [row for row in lessons if (row.get('source_personal_id') or row['id']) in sources]

        def match(course):
            words = re.findall(r'[а-яёa-z0-9]+', course.casefold())
            return all(any(w == q or min(len(w), len(q)) >= 5 and w[:5] == q[:5]
                           for w in words) for q in query)

        lessons = sorted((row for row in lessons if match(row['course'])), key=lambda row: row['start'])
        if not lessons:
            if edit:
                return with_menu_button(self.app.reply('Не нашёл будущую опубликованную подготовку к этому ДЗ.'))
            return with_menu_button(self.app.reply(
                'Не нашёл сохранённого незавершённого ДЗ по этому предмету. Выбери пару и добавь задание.',
                [[{'text': 'Открыть задания и материалы', 'callback_data': 'main:learning'}]]))
        if len(lessons) == 1:
            return self._chosen_homework(lessons[0], lessons[0]['revision'], text, edit)
        token = uuid4().hex[:16]
        self.homework_choices = (token, lessons, text, self.app.now() + timedelta(minutes=10), edit)
        return self._homework_choice_page(0)

    def _homework_choice_page(self, page):
        token, lessons, _, _, edit = self.homework_choices
        pages = (len(lessons) + 7) // 8
        if not 0 <= page < pages:
            return with_menu_button(self.app.reply('Такой страницы нет.'))
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        buttons = [[{'text': f"{row['course'][:40]} · {datetime.fromisoformat(row['start']).astimezone(zone):%d.%m %H:%M}",
                     'callback_data': f'personal:hw_pick:{token}:{index}'}]
                   for index, row in enumerate(lessons[page * 8:(page + 1) * 8], page * 8)]
        if pages > 1:
            buttons.append([{'text': label, 'callback_data': f'personal:hw_page:{token}:{target}'}
                            for label, target in [('← Назад', page - 1), ('Далее →', page + 1)]
                            if 0 <= target < pages])
        question = 'Подготовку к какому ДЗ изменить?' if edit else 'Какое сохранённое ДЗ запланировать?'
        return with_menu_button(self.app.reply(f'{question} {page + 1}/{pages}', buttons))

    def _chosen_homework(self, lesson, revision, text, edit):
        if edit:
            return self._prepare_homework_edit(lesson, revision, text)
        return self._homework_time(lesson, revision, text)

    def _correct_homework_edit(self, text=None):
        token, lesson_id, revision, start, expiry, zone, edit = self.homework_correction
        try:
            lesson = self.app.learning.store.get_lesson(lesson_id)
        except KeyError:
            lesson = None
        if (self.app.now() >= expiry or self.app.profile.load().profile.timezone != zone
                or not self._eligible(lesson) or lesson['revision'] != revision):
            self.clear()
            return with_menu_button(self.app.reply('Подготовка изменилась или черновик устарел. Начни заново.'))
        if text is None:
            lesson_start = datetime.fromisoformat(lesson['start']).astimezone(ZoneInfo(zone))
            return with_menu_button(self.app.reply(
                f'Исправь подготовку к ДЗ по предмету «{lesson["course"]}». Занятие {lesson_start:%d.%m %H:%M}.\n'
                'Укажи новое время, длительность или оба параметра. Например: «Завтра в 19:30» или «45 минут».',
                [[{'text': 'Отмена', 'callback_data': 'personal:hw_cancel:' + token}]]))
        return self._prepare_homework_edit(lesson, revision, text, correction=(start, edit))

    def _prepare_homework_edit(self, lesson, revision, text, *, correction=None):
        from services.learning_lifecycle import REMAINDER_PREFIX

        if not self._eligible(lesson) or lesson['revision'] != revision:
            return with_menu_button(self.app.reply('ДЗ изменилось. Выбери его заново.'))
        operations = list(self.app.operations.load_all().values())
        if len(operations) != 1 or not operations[0].published_plan:
            if correction is not None:
                self.clear()
            return with_menu_button(self.app.reply('Сначала опубликуй учебный план.'))
        operation = operations[0]
        now = self.app.now()
        source = lesson.get('source_personal_id') or lesson['id']
        blocks = [block for block in operation.blocks if block.source_event_id == source
                  and block.id.startswith(('learning-prep:', REMAINDER_PREFIX))]
        if (len(blocks) != 1 or blocks[0].start <= now
                or not blocks[0].id.startswith('learning-prep:')
                or blocks[0].id not in operation.published_plan['rows']
                or blocks[0].id in operation.published_plan.get('manual_resolutions', {})):
            if correction is not None:
                self.clear()
            return with_menu_button(self.app.reply(
                'Можно изменить только один будущий блок подготовки без ручных правок и остатка.'))
        block = blocks[0]
        profile = self.app.profile.load().profile
        zone = ZoneInfo(profile.timezone)
        action = PREPARATION_ACTION.match(text) if correction is None else None
        duration = DURATION.search(text) if correction is None else None
        if correction is not None:
            prior_start, prior_edit = correction
            block_id, old_start, old_end, _, prior_minutes = prior_edit
            if (block.id, block.start, block.end) != (block_id, old_start, old_end):
                self.clear()
                return with_menu_button(self.app.reply('Подготовка изменилась. Создай новый предпросмотр.'))
            try:
                start, minutes = _preparation_correction(text, now, zone, prior_start, prior_minutes)
            except ValueError as error:
                return with_menu_button(self.app.reply(str(error)))
        elif action['move']:
            moments = list(WHEN.finditer(text))
            if len(moments) != 1:
                return with_menu_button(self.app.reply(
                    'Укажи новую дату и время, например «Перенеси подготовку по математике завтра в 18:30».'))
            try:
                when = moments[0]
                date_prefix = re.sub(r'\bна\s+$', '', text[action.end():when.start()], flags=re.I)
                plan = parse_personal_plan('Подготовка ' + date_prefix + text[when.start():], now, zone)
            except ValueError as error:
                return with_menu_button(self.app.reply(str(error)))
            start = plan.start
            minutes = _duration_minutes(duration) if duration else block.minutes
        else:
            if not duration or WHEN.search(text):
                return with_menu_button(self.app.reply(
                    'Укажи только новую длительность: «Измени длительность подготовки по математике на 45 минут».'))
            start = block.start.astimezone(zone)
            minutes = _duration_minutes(duration)
        maximum = min(profile.max_single_block_minutes, profile.max_continuous_deep_work_minutes, 720)
        if not 1 <= minutes <= maximum or (start != block.start and start.minute % 5):
            return with_menu_button(self.app.reply(
                f'Выбери время с шагом 5 минут и длительность от 1 до {maximum} минут.'))
        if start == block.start and minutes == block.minutes:
            return with_menu_button(self.app.reply('У подготовки уже такое время и длительность.'))
        self.awaiting = False
        self.voice_until = None
        self.homework_correction = None
        token = uuid4().hex
        edit = (block.id, block.start, block.end, revision, minutes)
        self.homework_pending = (token, lesson['id'], revision, start, now + timedelta(minutes=10), zone.key, edit)
        finish = (start.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(zone)
        end = finish.strftime('%H:%M' if start.date() == finish.date() else '%d.%m %H:%M')
        lesson_start = datetime.fromisoformat(lesson['start']).astimezone(zone)
        return with_menu_button(self.app.reply(
            f'Подготовка к ДЗ: {lesson["course"]}\n'
            f'Занятие {lesson_start:%d.%m %H:%M} ({zone.key})\n'
            f'Было: {block.start.astimezone(zone):%d.%m %H:%M} · {block.minutes} мин.\n'
            f'Станет: {start:%d.%m %H:%M}–{end} · {minutes} мин.\n'
            'Записать изменение в Google Calendar?', [
                [{'text': 'Записать изменение', 'callback_data': 'personal:hw_save:' + token}],
                [{'text': 'Исправить', 'callback_data': 'personal:hw_edit:' + token},
                 {'text': 'Отмена', 'callback_data': 'personal:hw_cancel:' + token}],
            ]))

    def _homework_time(self, lesson, revision, text, *, voice=False):
        if not self._eligible(lesson) or lesson['revision'] != revision:
            self.clear()
            return with_menu_button(self.app.reply('ДЗ изменилось. Выбери его заново.'))
        self.homework_selected = (lesson['id'], revision)
        self.awaiting = True
        minutes = lesson['remaining_minutes'] or lesson['duration_minutes']
        if voice:
            text = VOICE_DOT_TIME.sub(lambda match: match[0][:-1] + ':', text)
        when = WHEN.search(text)
        if not when:
            return with_menu_button(self.app.reply(
                f'Нашёл ДЗ: {lesson["course"]}. На подготовку — {minutes} мин. '
                'Когда начать? Например: «Завтра в 18:30».',
                [[{'text': 'Ввести голосом', 'callback_data': 'personal:hw_voice'}]]
                if self.app.voice_plans_enabled and not self.voice else []))
        if (voice and len(when['hour']) == 1 and when['hour'] in '123456789' and when['minute']
                and int(when['minute']) < 60 and not when['period']
                and not WHEN.search(text, when.end())):
            hour = int(when['hour'])
            first = f"{hour:02d}:{when['minute']}"
            second = f"{hour + 12:02d}:{when['minute']}"
            day = when['day'].capitalize()
            return with_menu_button(self.app.reply(
                f'Уточни время: {first} или {second}? Например: «{day} в {first}» '
                f'или «{day} в {second}». Можно ответить текстом или отправить голосовое ещё раз.',
                [[{'text': 'Ввести голосом', 'callback_data': 'personal:hw_voice'}]]
                if self.app.voice_plans_enabled else []))
        zone = ZoneInfo(self.app.profile.load().profile.timezone)
        now = self.app.now()
        try:
            schedule_text = 'Подготовка ' + text
            plan = parse_personal_plan(schedule_text, now, zone)
            if plan.start.minute % 5:
                raise ValueError('Для подготовки выбери минуты, кратные 5, например 18:30.')
            duration = DURATION.search(text)
            if duration and _duration_minutes(duration) != minutes:
                return with_menu_button(self.app.reply(
                    f'Для этого ДЗ сохранено {minutes} мин. Укажи только время начала или измени оценку времени.',
                    self.app.learning._homework_controls(lesson)))
            finish = (plan.start.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(zone)
        except ValueError as error:
            return with_menu_button(self.app.reply(str(error) + ' Например: «Завтра в 18:30».'))
        self.awaiting = False
        self.voice_until = None
        token = uuid4().hex
        self.homework_pending = (token, lesson['id'], revision, plan.start, now + timedelta(minutes=10), zone.key, None)
        return with_menu_button(self.app.reply(
            f'Подготовка к сохранённому ДЗ: {lesson["course"]}\n'
            f'{plan.start:%d.%m.%Y %H:%M} — {finish:%d.%m %H:%M} ({zone.key})\n'
            'Задание и материалы останутся привязаны к этой паре. Записать время?', [
                [{'text': 'Записать подготовку', 'callback_data': 'personal:hw_save:' + token}],
                [{'text': 'Отмена', 'callback_data': 'personal:hw_cancel:' + token}],
            ]))

    def _homework_callback(self, data):
        if data == 'personal:hw_voice' and self.homework_selected and self.app.voice_plans_enabled:
            self.voice_until = self.app.now() + timedelta(minutes=10)
            return with_menu_button(self.app.reply(
                'Отправь голосовое до 60 секунд. Аудио будет передано Groq для расшифровки. '
                'Назови дату и время, например «завтра в 18:30».'))
        pick = re.fullmatch(r'personal:hw_(pick|page):([0-9a-f]{16}):([0-9]{1,5})', data)
        if pick and self.homework_choices:
            token, lessons, text, expiry, edit = self.homework_choices
            if pick[2] == token and self.app.now() < expiry:
                index = int(pick[3])
                if pick[1] == 'page':
                    return self._homework_choice_page(index)
                if index < len(lessons):
                    self.homework_choices = None
                    selected = lessons[index]
                    return self._chosen_homework(self.app.learning.store.get_lesson(selected['id']),
                                                 selected['revision'], text, edit)
        if self.homework_correction and data == 'personal:hw_cancel:' + self.homework_correction[0]:
            self.clear()
            return with_menu_button(self.app.reply('Изменение подготовки отменено.'))
        if self.homework_pending:
            token, lesson_id, revision, start, expiry, zone, edit = self.homework_pending
            if data == 'personal:hw_cancel:' + token:
                self.clear()
                return with_menu_button(self.app.reply('Запись подготовки отменена.'))
            if data == 'personal:hw_edit:' + token and edit and self.app.now() < expiry:
                self.homework_correction, self.homework_pending = self.homework_pending, None
                self.awaiting = True
                self.voice_until = None
                return self._correct_homework_edit()
            if data == 'personal:hw_save:' + token and self.app.now() < min(expiry, start):
                lesson = self.app.learning.store.get_lesson(lesson_id)
                if (self._eligible(lesson) and lesson['revision'] == revision
                        and self.app.profile.load().profile.timezone == zone):
                    return self._save_homework_slot(lesson, start, edit)
        return with_menu_button(self.app.reply('Этот выбор ДЗ устарел. Начни заново.'))

    def _save_homework_slot(self, lesson, start, edit):
        from services.published_plan_updates import PlanConflict
        self.homework_pending = None
        self.awaiting = True
        if not self.app.updates:
            return with_menu_button(self.app.reply('Сначала опубликуй учебный план.'))
        try:
            result = self.app.updates.sync_learning(
                homework_slot=(lesson['id'], start), homework_edit=edit)
        except PlanConflict as error:
            if any(op.projection_pending for op in self.app.operations.load_all().values()):
                return with_menu_button(self.app.reply(str(error) + ' Проверь сохранённое обновление.', [
                    [{'text': 'Проверить план', 'callback_data': 'main:plan'}]
                ]))
            return with_menu_button(self.app.reply(str(error), self.app.learning._homework_controls(lesson)))
        except Exception:
            return with_menu_button(self.app.reply(
                'Запись подготовки не подтверждена. Проверь план перед повтором.',
                [[{'text': 'Проверить план', 'callback_data': 'main:plan'}]]))
        if result and 'Google Calendar обновлён.' not in result:
            return with_menu_button(self.app.reply(result))
        self.clear()
        self.app.learning.refresh()
        duration = f' Длительность — {edit[-1]} мин.' if edit else ''
        return with_menu_button(self.app.reply(
            f'Подготовка к ДЗ «{lesson["course"]}» стоит в Google Calendar на {start:%d.%m.%Y в %H:%M}.' + duration))

    def callback(self, data):
        if data.startswith('personal:transcript_'):
            return self._transcript_callback(data)
        if data.startswith('personal:hw_'):
            return self._homework_callback(data)
        if data == 'personal:new':
            return self.entry()
        if data == 'personal:voice' and self.app.voice_plans_enabled:
            return self.entry(voice=True)
        if not self.pending:
            return with_menu_button(self.app.reply('Черновик устарел. Открой «Добавить личный план».'))
        token, plan, expiry, zone = self.pending
        if data == 'personal:cancel:' + token:
            self.clear()
            return with_menu_button(self.app.reply('Личный план отменён.'))
        if data != 'personal:save:' + token:
            return with_menu_button(self.app.reply('Кнопка устарела. Открой актуальный черновик.'))
        now = self.app.now()
        if now >= expiry or now >= plan.start or self.app.profile.load().profile.timezone != zone:
            self.clear()
            return with_menu_button(self.app.reply('Время или настройки изменились. Создай новый черновик.'))
        try:
            if not self.app._connected():
                return with_menu_button(self.app.reply('Подключи Google Calendar и повтори подтверждение.', [
                    [{'text': 'Подключить Google Calendar', 'callback_data': 'main:connect_google'}],
                    *self._buttons(token),
                ]))
            adapter = self.app.adapter
            existing = adapter.get_event_by_id('primary', token, strict=True)
            if existing is not None:
                interval = CalendarAvailabilityService._interval(existing)
                if (existing.get('status') == 'cancelled' or interval != (plan.start, plan.end)
                        or existing.get('summary') != plan.title):
                    self.clear()
                    return with_menu_button(self.app.reply('Событие уже изменилось в Google Calendar. Проверь календарь.'))
            else:
                busy = CalendarAvailabilityService(adapter, excluded_calendar_names=()).load(plan.start, plan.end)
                overlaps = [item for item in busy if item.start < plan.end and item.end > plan.start]
                if overlaps:
                    titles = ', '.join(item.title[:65] for item in overlaps[:3])
                    return with_menu_button(self.app.reply(f'В это время уже есть события: {titles}. Выбери другое время.', [
                        [{'text': 'Исправить', 'callback_data': 'personal:new'},
                         {'text': 'Отмена', 'callback_data': 'personal:cancel:' + token}]
                    ]))
                if self.app.now() >= min(expiry, plan.start):
                    self.clear()
                    return with_menu_button(self.app.reply('Время уже изменилось. Создай новый черновик.'))
                adapter.insert_personal_plan(token, plan.title, plan.start, plan.end)
        except Exception:
            return with_menu_button(self.app.reply(
                'Google Calendar не подтвердил запись. Можно повторить подтверждение: бот проверит тот же ID.',
                self._buttons(token)))
        self.clear()
        return with_menu_button(self.app.reply(f'«{plan.title}» записано в основной Google Calendar.', [
            [{'text': 'Добавить ещё', 'callback_data': 'personal:new'}]
        ]))
