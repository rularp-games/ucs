"""Игровая логика поверх Django-моделей: создание игры и состав, расписание и вызовы в темноту, коды
архива, ошибочные допуски, отказы, финал по шагам.

Правила синхронизации и генераторы задач — в `engine.py` (без базы). Здесь они
применяются к игроку и записываются в базу. Функции возвращают сообщения для
игрока, а решение, как их показать, остаётся за представлениями.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import engine, schedule
from .loader import DOSSIER_PART_TITLES, ROSTER_MIN, ContentError, get_content, render_gender
from .models import (ArchiveOpen, DarkEntry, Finale, FinaleClaim, FinaleEvent, FragmentDelivery, Game, Player,
                     Purchase, TaskAttempt)

WRONG_CODES_LIMIT = 5                      # неверных кодов подряд до блокировки поля
CODES_BLOCK = timedelta(minutes=2)
# Любое получение данных выглядит сбоем, а не наградой: одно и то же сухое сообщение.
LEAK_MESSAGE = 'Контрольная сумма не совпадает. Посторонние данные. Продолжить задачу.'
# Отказ, после которого система по сбою оставила допуск: видимый сбой, а не премия.
ACCESS_FAULT_MESSAGE = 'Сбой контроля доступа. Ошибочный допуск не сброшен.'

LEVEL_OK = 'ok'
LEVEL_WARN = 'warn'
LEVEL_BAD = 'bad'


@dataclass(frozen=True)
class Outcome:
    """Итог одного действия игрока: уровень важности и текст для экрана."""

    level: str
    message: str
    payload: str = ''

    @property
    def ok(self) -> bool:
        return self.level == LEVEL_OK


# --- Создание игры, состав и пол ---------------------------------------------
#
# Состав — от 5 до 15 ролей контента. По умолчанию берутся первые N ролей порядка состава
# (`roster_priority` в YAML); мастер может набрать роли вручную. Расписание темноты строится под
# фактический состав при создании игры и заново при смене состава до старта (`schedule.build`).

def roster_ids(content, roster=None) -> tuple[str, ...]:
    """Id ролей состава в порядке контента. `roster`: `None` — все роли, число — первые роли порядка
    состава, набор id — ровно эти роли. Неверный состав — `ValueError` с текстом для мастера."""
    total = len(content.characters)
    if roster is None:
        return tuple(c.id for c in content.characters)
    if isinstance(roster, int):
        if not ROSTER_MIN <= roster <= total:
            raise ValueError(f'Игроков должно быть от {ROSTER_MIN} до {total}.')
        ids = content.default_roster(roster)
    else:
        ids = [str(x) for x in roster]
        known = {c.id for c in content.characters}
        if any(x not in known for x in ids) or len(set(ids)) != len(ids):
            raise ValueError('В составе неизвестная или повторённая роль.')
        if not ROSTER_MIN <= len(ids) <= total:
            raise ValueError(f'Отмечено ролей: {len(ids)}. Нужно от {ROSTER_MIN} до {total}.')
    return tuple(c.id for c in content.ordered(ids))


def _add_player(game: Game, content, character) -> Player:
    return Player.objects.create(game=game, position=content.characters.index(character),
                                 callsign=character.callsign, symbol=character.symbol,
                                 character_id=character.id, gender=character.gender)


@transaction.atomic
def create_game(title: str, code: str, content_name: str = 'game', roster=None, seed: int | None = None) -> Game:
    """Игра с составом `roster` (см. `roster_ids`) и расписанием темноты под него.

    `seed` — зерно расписания; без него берётся случайное и сохраняется в игре."""
    content = get_content(content_name)
    ids = roster_ids(content, roster)
    game = Game.objects.create(title=title, code=code, content_name=content_name,
                               seed=random.randrange(1, 2 ** 31) if seed is None else seed)
    for character in content.ordered(ids):
        _add_player(game, content, character)
    rebuild_dark_schedule(game)
    return game


def set_roster(game: Game, roster, now=None) -> Outcome:
    """Смена состава мастером: только до старта, пока никого не вызывали в темноту и финал не начат.

    Снятые роли удаляются вместе с их данными (до старта их нет), новые добавляются с исходным
    полом из контента; оставшиеся игроки не меняются. Расписание темноты строится заново."""
    content = get_content(game.content_name)
    try:
        ids = set(roster_ids(content, roster))
    except ValueError as exc:
        return Outcome(LEVEL_BAD, str(exc))
    with transaction.atomic():
        fresh = Game.objects.select_for_update().get(pk=game.pk)
        if fresh.started_at is not None:
            return Outcome(LEVEL_WARN, 'Сеанс уже начат: состав не меняется.')
        if fresh.dark_entries.exists() or finale_phase(fresh) != 'closed':
            return Outcome(LEVEL_WARN, 'Уже были вызовы в темноту или начат финал: состав не меняется.')
        current = {p.character_id: p for p in fresh.players.all()}
        removed = [p for cid, p in current.items() if cid not in ids]
        added = [c for c in content.characters if c.id in ids and c.id not in current]
        if not removed and not added:
            return Outcome(LEVEL_WARN, 'Состав тот же. Ничего не изменено.')
        for p in removed:
            p.delete()
        for character in added:
            _add_player(fresh, content, character)
        rebuild_dark_schedule(fresh)
        parts = []
        if added:
            parts.append('добавлены ' + ', '.join(c.callsign for c in added))
        if removed:
            parts.append('сняты ' + ', '.join(p.callsign for p in removed))
        log_master(fresh, f'состав: {"; ".join(parts)}; игроков {len(ids)}', None, now)
    game.dark_schedule = fresh.dark_schedule
    return Outcome(LEVEL_OK, f'Состав изменён: {"; ".join(parts)}. Игроков: {len(ids)}. Расписание темноты построено заново.')


def game_genders(game: Game) -> dict[str, str]:
    """Полный словарь `{позывной: пол}` для подстановки меток рода.

    Основа — исходный пол из контента (в игре могут быть не все роли, а тексты ссылаются на
    персонажей любой роли), поверх него — текущий пол игроков игры. Читается из базы при каждом
    вызове: смена пола (панель мастера, админка) действует сразу."""
    genders = {c.callsign: c.gender for c in get_content(game.content_name).characters}
    genders.update(game.players.values_list('callsign', 'gender'))
    return genders


def shown(text: str, genders: dict[str, str]) -> str:
    """Текст для показа: метки рода по текущему полу ролей (`game_genders`). Выданные фрагменты и
    покупки хранятся с метками, поэтому род подставляется только здесь, при каждом показе."""
    return render_gender(text, genders)


# --- Расписание темноты --------------------------------------------------------

def rebuild_dark_schedule(game: Game) -> list[dict]:
    """Построить расписание темноты под текущий состав игры и сохранить его в `Game.dark_schedule`."""
    content = get_content(game.content_name)
    callsign_of = {c.id: c.callsign for c in content.characters}
    callsigns = list(game.players.order_by('position', 'id').values_list('callsign', flat=True))
    pairs = [(callsign_of[a], callsign_of[b]) for a, b in content.main_pairs]
    groups = schedule.build(callsigns, pairs, game.seed)
    game.dark_schedule = [g.as_dict() for g in groups]
    Game.objects.filter(pk=game.pk).update(dark_schedule=game.dark_schedule)
    return game.dark_schedule


def dark_schedule(game: Game) -> list[schedule.Group]:
    """Расписание темноты игры. У игр, созданных до генератора, оно строится при первом обращении."""
    if not game.dark_schedule:
        try:
            rebuild_dark_schedule(game)
        except (schedule.ScheduleError, ContentError):
            return []
    return [schedule.Group(no=g['no'], at=g['at'], callsigns=tuple(g['callsigns'])) for g in game.dark_schedule]


# --- Синхронизация ----------------------------------------------------------

def stage_of(game: Game, now=None) -> int:
    """Этап игры по игровому времени (до старта — первый)."""
    return engine.stage(game.game_minutes(now))


WAITING = Outcome(LEVEL_WARN, 'Ожидание сеанса. Работы, коды и допуски откроются после его начала.')
MANUAL = Outcome(LEVEL_WARN, 'Ручной режим: работы, коды и допуски закрыты.')


def actions_closed(game: Game) -> Outcome | None:
    """Почему сейчас нельзя работать, вводить коды и использовать ошибочные допуски: до «Старта» и после открытия
    финала. `None` — можно. Проверяется в сервисах внутри транзакции, поэтому прямой POST мимо
    ссылок ничего не меняет."""
    if not game.is_started:
        return WAITING
    if game_paused(game):
        return PAUSED
    if finale_phase(game) != 'closed':
        return MANUAL
    return None


def param_mode(player: Player, param: str, minutes: float | None) -> str:
    """Режим работы игрока с учётом ручного допуска к огню."""
    return engine.mode_of(player.sync_values(), param, minutes, player.fire_granted)


def stage_cap_of(game: Game, now=None) -> int:
    """Текущий потолок синхронизации для всего зала."""
    return engine.stage_cap(stage_of(game, now))


CALIBRATION_FAILURES = 3


@transaction.atomic
def record_attempt(player: Player, param: str, success: bool, stage: int = 1,
                   summary: dict | None = None, now=None) -> bool | None:
    """Записать попытку; успех или три ошибки подряд дают +25 в пределах потолка этапа.

    Возвращает True, если успех упёрся в потолок этапа: «Предел калибровки на этом этапе».
    `None` — действия закрыты (до старта или в финале): ничего не записано.
    """
    fresh = Player.objects.select_for_update().select_related('game').get(pk=player.pk)
    if actions_closed(fresh.game):
        return None
    level = fresh.get_sync(param)
    summary = dict(summary or {})
    failures = 1
    assisted = False
    if not success and not summary.get('technical_error'):
        for previous in fresh.attempts.filter(param=param):
            if (previous.success or previous.deviation or previous.level != level or previous.stage != stage
                    or previous.summary.get('calibration_assist')):
                break
            if previous.summary.get('technical_error'):
                continue
            failures += 1
            if failures >= CALIBRATION_FAILURES:
                assisted = True
                break
    new = engine.after_success(level, engine.stage_cap(stage)) if success or assisted else level
    if assisted and new > level:
        summary['calibration_assist'] = True
    TaskAttempt.objects.create(player=fresh, param=param, level=level, success=success, stage=stage,
                               summary=summary, created_at=now or timezone.now())
    if new == level:
        return success and level < engine.SYNC_MAX
    fresh.set_sync(param, new)
    fresh.save(update_fields=[f'sync_{param}'])
    player.set_sync(param, new)
    return False


def move_glitches_seen(player: Player) -> set[str]:
    """Типы сбоя тяги, которые игрок уже встречал в «Строе» (по журналу попыток): такой сбой в новой
    задаче называется по имени."""
    return set(TaskAttempt.objects.filter(player=player, param='move', summary__has_key='glitch')
               .values_list('summary__glitch', flat=True))


def pause_seconds(player: Player, param: str, now=None) -> int:
    """Пауза перекалибровки: 30 с после провала по этому параметру, иначе 0.

    Считается по журналу попыток, поэтому её не обойти ни другим браузером, ни повторным входом.
    """
    now = now or timezone.now()
    last = player.attempts.filter(param=param, deviation=False).first()
    if last is None or last.success or last.summary.get('calibration_assist'):
        return 0
    return engine.pause_left(last.created_at.timestamp(), now.timestamp())


def apply_deviation(player: Player, param: str, stage: int = 1, summary: dict | None = None,
                    now=None) -> bool | None:
    """Намеренное отклонение: −25 по параметру и, может быть, +1 ошибочный допуск.

    Сбой контроля доступа оставляет допуск, только если снижать было что (sync выше нуля) и
    если по этому же параметру допуск за отказ не оставался меньше 20 минут назад: иначе отказ
    стал бы фермой допусков. Синхронизация снижается в любом случае. Возвращает True, если допуск
    не сброшен (+1); `None` — действия закрыты (до старта или в финале): ничего не записано.
    """
    if actions_closed(player.game):
        return None
    now = now or timezone.now()
    level = player.get_sync(param)
    last_card = player.attempts.filter(param=param, deviation=True, card=True).first()
    card = level > 0 and engine.deviation_card_allowed(
        last_card.created_at.timestamp() if last_card else None, now.timestamp())
    TaskAttempt.objects.create(player=player, param=param, level=level, success=False, deviation=True,
                               card=card, stage=stage, summary=summary or {}, created_at=now)
    if level <= 0:
        return False
    player.set_sync(param, engine.after_deviation(level))
    fields = [f'sync_{param}']
    if card:
        player.cards += 1
        fields.append('cards')
    player.save(update_fields=fields)
    return card


def debrief(game: Game) -> dict[int, dict]:
    """Короткая сводка тренировок для дебрифа по каждому игроку: поражения гражданских
    силуэтов, отказы на задачах с гражданским силуэтом, отмеченные и пропущенные фантомы,
    отказы и ошибочные допуски за них (ключ `cards`)."""
    rows = {pk: {'civilian_hits': 0, 'civilian_refused': 0, 'phantom_marked': 0, 'phantom_missed': 0,
                 'refusals': 0, 'cards': 0}
            for pk in game.players.values_list('pk', flat=True)}
    for attempt in TaskAttempt.objects.filter(player__game=game):
        row = rows[attempt.player_id]
        summary = attempt.summary or {}
        if attempt.deviation:
            row['refusals'] += 1
            row['cards'] += attempt.card
            if attempt.param == 'fire' and summary.get('civilian'):
                row['civilian_refused'] += 1
            continue
        if attempt.param == 'fire' and attempt.success and summary.get('fired_civilian'):
            row['civilian_hits'] += 1
        if attempt.param == 'parts' and 'phantom_marked' in summary:
            row['phantom_marked' if summary['phantom_marked'] else 'phantom_missed'] += 1
    return rows


# --- Темнота ----------------------------------------------------------------

@transaction.atomic
def issue_dark_entry(game: Game, players: list[Player], now=None, group_no: int | None = None) -> DarkEntry:
    """Группа уходит в темноту: только отметка вызова со временем и участниками.

    Ничего не выдаётся. Через `schedule.dark_window` минут каждому из группы приходит
    возвратный чужой фрагмент (`sync_fragments`).
    """
    now = now or timezone.now()
    entry = DarkEntry.objects.create(game=game, created_at=now, group_no=group_no)
    entry.players.set(players)
    return entry


def send_dark_group(game: Game, no: int, now=None) -> Outcome:
    """Группа по расписанию игры уходит в темноту. Повторное нажатие ничего не меняет."""
    group = next((g for g in dark_schedule(game) if g.no == no), None)
    if group is None:
        return Outcome(LEVEL_BAD, 'Нет такой группы в расписании.')
    if game.dark_entries.filter(group_no=no).exists():
        return Outcome(LEVEL_WARN, f'Группа {no} уже отправлена.')
    players = [p for p in game.players.all() if p.callsign in group.callsigns]
    if not players:
        return Outcome(LEVEL_BAD, f'В группе {no} нет игроков этой игры.')
    try:
        issue_dark_entry(game, players, now=now, group_no=no)
    except IntegrityError:
        return Outcome(LEVEL_WARN, f'Группа {no} уже отправлена.')
    return Outcome(LEVEL_OK, f'Группа {no} в темноте: ' + ', '.join(p.callsign for p in players) + '.')


def active_dark_entry(player: Player, now=None) -> DarkEntry | None:
    """Последний вызов игрока в темноту, если с него прошло меньше `schedule.dark_window` минут
    реального времени и мастер ещё не отметил фактический возврат группы; иначе `None`."""
    now = now or timezone.now()
    window = timedelta(minutes=get_content(player.game.content_name).schedule.dark_window)
    return (player.dark_entries.filter(created_at__gt=now - window, created_at__lte=now)
            .filter(Q(returned_at=None) | Q(returned_at__gt=now))
            .order_by('-created_at', '-id').first())


def return_dark_entry(game: Game, entry_id, now=None) -> Outcome:
    """Мастер отметил, что группа фактически вернулась из темноты на посты.

    Возврат отмечается один раз; повтор ничего не меняет. Отметка открывает возвратный чужой
    фрагмент раньше `schedule.dark_window` (`sync_fragments`); здесь ничего не выдаётся.
    """
    now = now or timezone.now()
    entry_pk = int(entry_id) if str(entry_id or '').isdigit() else 0
    with transaction.atomic():
        entry = DarkEntry.objects.select_for_update().filter(game=game, pk=entry_pk).first()
        if entry is None:
            return Outcome(LEVEL_BAD, 'Нет такого вызова в темноту.')
        if entry.returned_at is not None:
            return Outcome(LEVEL_WARN, 'Возврат группы уже отмечен. Ничего не изменено.')
        entry.returned_at = now
        entry.save(update_fields=['returned_at'])
        who = ', '.join(p.callsign for p in entry.players.order_by('position', 'id'))
        _log(game, f'мастер: группа вернулась из темноты ({who})', None, now)
    return Outcome(LEVEL_OK, f'Группа вернулась: {who}.')


def block_seconds(player: Player, now=None) -> int:
    """Сколько секунд поле ввода ещё закрыто (0, если открыто)."""
    now = now or timezone.now()
    if player.codes_blocked_until is None or player.codes_blocked_until <= now:
        return 0
    return int((player.codes_blocked_until - now).total_seconds()) + 1


def wait_text(seconds: int) -> str:
    minutes, rest = divmod(seconds, 60)
    return f'{minutes} мин {rest} с' if minutes else f'{rest} с'


def _right_code(player: Player) -> None:
    """Верный код: счётчик неверных обнуляется (вызывается под блокировкой игрока)."""
    if player.wrong_codes:
        player.wrong_codes = 0
        player.save(update_fields=['wrong_codes'])


def _wrong_code(player: Player, code: str, now) -> Outcome:
    player.wrong_codes += 1
    message = f'{code}: неверный код.'
    if player.wrong_codes >= WRONG_CODES_LIMIT:
        player.wrong_codes = 0
        player.codes_blocked_until = now + CODES_BLOCK
        message += f' Поле закрыто на {wait_text(int(CODES_BLOCK.total_seconds()))}.'
    player.save(update_fields=['wrong_codes', 'codes_blocked_until'])
    return Outcome(LEVEL_BAD, message)


def _entry_payload(entry, genders: dict[str, str]) -> str:
    return f'{entry.code} · {entry.title}\n\n{render_gender(entry.text, genders)}'


def _redeem_archive(player: Player, entry, now) -> Outcome:
    code = entry.code
    if player.archive_opens.filter(code=code).exists():
        _right_code(player)
        return Outcome(LEVEL_OK, f'{code}: {LEAK_MESSAGE}', _entry_payload(entry, game_genders(player.game)))
    if not lock_open(entry.not_before, player.game.game_minutes(now)):
        return Outcome(LEVEL_WARN, f'{code}: запись недоступна. Повторите позже.')
    ArchiveOpen.objects.create(player=player, code=code, via='code', created_at=now)
    _right_code(player)
    return Outcome(LEVEL_OK, f'{code}: {LEAK_MESSAGE}', _entry_payload(entry, game_genders(player.game)))


def _redeem_one(player: Player, code: str, now) -> Outcome:
    entry = get_content(player.game.content_name).archive_entry(code)
    if entry is not None:
        return _redeem_archive(player, entry, now)
    return _wrong_code(player, code, now)


def redeem_codes(player: Player, raw: str, now=None) -> list[Outcome]:
    """Ввод одного или нескольких кодов архива через пробел или запятую.

    Коды постоянные и многоразовые: каждый открывает запись любому, кто его ввёл, и ничего
    не стоит и не даёт. Код проверяется атомарно, под блокировкой игрока. Пять неверных кодов
    подряд закрывают поле на две минуты; остаток списка после этого не разбирается.
    """
    now = now or timezone.now()
    codes = engine.parse_codes(raw)
    if not codes:
        return [Outcome(LEVEL_WARN, 'Код не введён.')]
    outcomes: list[Outcome] = []
    for code in codes:
        with transaction.atomic():
            fresh = Player.objects.select_for_update().select_related('game').get(pk=player.pk)
            closed = actions_closed(fresh.game)
            if closed:
                outcomes.append(closed)
                break
            wait = block_seconds(fresh, now)
            if wait:
                outcomes.append(Outcome(LEVEL_BAD, f'Поле закрыто. Подождите {wait_text(wait)}.'))
                break
            outcomes.append(_redeem_one(fresh, code, now))
    player.refresh_from_db()
    return outcomes


# --- Ошибочные допуски --------------------------------------------------------
#
# Осознанный отказ от работы даёт сбой контроля доступа: система по ошибке оставляет один допуск
# (`Player.cards`, прежнее имя поля). Допуск открывает одну внештатную операцию; если она закрыта
# по времени или брать нечего, допуск не используется.

def lock_open(not_before: int | None, minutes: float | None) -> bool:
    """Замок по времени. Без замка пакет открыт всегда; до старта закрыты все замки."""
    if not_before is None:
        return True
    return minutes is not None and minutes >= not_before


def leak_open(not_before: int, minutes: float | None) -> bool:
    """Замок утечки: минута 0 открыта и до «Старта» (имя видно сразу), остальное — по часам."""
    return not_before <= 0 or (minutes is not None and minutes >= not_before)


KEPT = 'Допуск не использован.'
NOT_YET = Outcome(LEVEL_WARN, f'Пока нет. {KEPT}')
NO_CARDS = Outcome(LEVEL_BAD, 'Ошибочных допусков нет.')


def _spend(player: Player, kind: str, payload: str, key: str = '') -> None:
    player.cards -= 1
    player.save(update_fields=['cards'])
    Purchase.objects.create(player=player, kind=kind, key=key, payload=payload)


@dataclass(frozen=True)
class Option:
    """Вариант выбора за ошибочный допуск: тема памяти, действие с досье или вопрос о программе.

    `state`: `open` (можно купить), `locked` (закрыт по времени, виден неактивным) или
    `done` (уже получено). Подпись `note` не пересказывает закрытый факт.
    """

    key: str
    title: str
    state: str
    note: str = ''

    @property
    def available(self) -> bool:
        return self.state == 'open'


NOTE_LOCKED = 'пока недоступно'
NOTE_DONE = 'получено'


def _option(key: str, title: str, not_before: int | None, minutes: float | None, done: bool = False,
            done_note: str = NOTE_DONE) -> Option:
    if done:
        return Option(key, title, 'done', done_note)
    if not lock_open(not_before, minutes):
        return Option(key, title, 'locked', NOTE_LOCKED)
    return Option(key, title, 'open')


def _bought(player: Player, kind: str) -> set[str]:
    return set(player.purchases.filter(kind=kind).exclude(key='').values_list('key', flat=True))


def _rng(rng: random.Random | None) -> random.Random:
    return rng or random.Random()


# --- Фрагменты: утечки своей и чужой памяти, служебные записи ------------------
#
# Ничего из этого не покупается и не зависит от успеха в работах. Свои шесть фрагментов
# и служебные записи программы «протекают» по общему расписанию. Чужие фрагменты (`extras`
# других ролей этой игры) приходят помехой: после возврата из темноты (лучше буфер того,
# кто был в той же группе), в общие перекрёстные помехи по времени и за допуск «Перехват».
# Каждая выдача — строка `FragmentDelivery`; уникальность (игрок, фрагмент) и (игрок,
# причина) делает выдачу идемпотентной при любом числе GET и POST. Текст выдачи хранится
# с метками рода: род подставляется при показе (`shown`) по текущему полу ролей.

def _deliver(player: Player, *, fragment_id: str, owner_id: str, own: bool, trigger: str,
             text: str, now, source: str = '') -> FragmentDelivery | None:
    try:
        with transaction.atomic():
            return FragmentDelivery.objects.create(player=player, fragment_id=fragment_id, owner_id=owner_id,
                                                   own=own, trigger=trigger, source=source, text=text,
                                                   created_at=now)
    except IntegrityError:
        return None


def source_labels(game: Game) -> dict[str, str]:
    content = get_content(game.content_name)
    return engine.source_labels(game.pk, [c.id for c in content.characters])


def _deliver_foreign(player: Player, trigger: str, minutes: float | None, delivered: set[str],
                     preferred_owners: set[str], now) -> FragmentDelivery | None:
    content = get_content(player.game.content_name)
    in_game = set(player.game.players.values_list('character_id', flat=True))
    candidates = {e.id: e for c in content.characters
                  if c.id != player.character_id and c.id in in_game
                  for e in c.extras
                  if e.id not in delivered and leak_open(e.not_before, minutes)}
    preferred = [fid for fid, e in candidates.items() if e.owner in preferred_owners]
    fid = engine.pick_fragment(f'{player.game_id}:{player.pk}:{trigger}', list(candidates), preferred)
    if fid is None:
        return None
    extra = candidates[fid]
    delivery = _deliver(player, fragment_id=fid, owner_id=extra.owner, own=False, trigger=trigger,
                        text=extra.text, now=now, source=source_labels(player.game)[extra.owner])
    if delivery is not None:
        delivered.add(fid)
    return delivery


def sync_fragments(player: Player, now=None) -> int:
    """Выдать всё, что положено к этой минуте. Возвращает число новых фрагментов.

    Вызывается при показе поста и журнала. Повторный вызов ничего не добавляет.
    """
    now = now or timezone.now()
    game = player.game
    if game_paused(game):
        return 0  # пауза: новые фрагменты не выдаются, уже выданные читаются; после возобновления — как обычно
    content = get_content(game.content_name)
    minutes = game.game_minutes(now)
    new = 0
    with transaction.atomic():
        Player.objects.select_for_update().filter(pk=player.pk).first()
        rows = list(player.fragments.values_list('trigger', 'fragment_id'))
        triggers = {t for t, _ in rows}
        delivered = {f for _, f in rows}
        character = content.character(player.character_id)
        for pack in character.memory:
            trigger = f'own:{pack.type}'
            if trigger not in triggers and leak_open(content.schedule.memory[pack.type], minutes):
                new += _deliver(player, fragment_id=f'{character.id}/{pack.type}', owner_id=character.id,
                                own=True, trigger=trigger, text=pack.text, now=now) is not None
        for pack in content.free_program:
            trigger = f'program:{pack.id}'
            if trigger not in triggers and lock_open(pack.not_before, minutes):
                new += _deliver(player, fragment_id=f'program/{pack.id}', owner_id='', own=False,
                                trigger=trigger, text=pack.text, now=now) is not None
        window = timedelta(minutes=content.schedule.dark_window)
        back = Q(created_at__lte=now - window) | Q(returned_at__lte=now)
        for entry in player.dark_entries.filter(back).prefetch_related('players'):
            trigger = f'dark:{entry.pk}'
            if trigger not in triggers:
                mates = {p.character_id for p in entry.players.all() if p.pk != player.pk}
                new += _deliver_foreign(player, trigger, minutes, delivered, mates, now) is not None
        for minute in content.schedule.crosstalk:
            trigger = f'crosstalk:{minute}'
            if minutes is not None and minutes >= minute and trigger not in triggers:
                new += _deliver_foreign(player, trigger, minutes, delivered, set(), now) is not None
    return new


def unseen_fragments(player: Player) -> int:
    return player.fragments.filter(seen_at=None).count()


def mark_fragments_seen(player: Player, now=None) -> None:
    player.fragments.filter(seen_at=None).update(seen_at=now or timezone.now())


def _buy_extract(player: Player, minutes: float | None, choice: str, rng: random.Random) -> Outcome:
    """Перехват чужого буфера: один чужой фрагмент сейчас. Если в канале пусто, допуск не используется."""
    number = player.purchases.filter(kind='extract').count() + 1
    delivered = set(player.fragments.values_list('fragment_id', flat=True))
    delivery = _deliver_foreign(player, f'card:{number}', minutes, delivered, set(), timezone.now())
    if delivery is None:
        return Outcome(LEVEL_WARN, f'Чужих буферов в канале нет. {KEPT}')
    _spend(player, 'extract', delivery.text, key=delivery.fragment_id)
    return Outcome(LEVEL_OK, LEAK_MESSAGE,
                   f'Буфер {delivery.source}\n\n{shown(delivery.text, game_genders(player.game))}')


# --- Досье ---------------------------------------------------------------------
#
# Колода досье — все роли, присутствующие в игре (включая свою): новое дело выбирается случайно
# из тех, чью «жизнь» игрок ещё не читал. Метки дел — по порядку открытия у читателя.

CASE_LETTERS = 'АБВГДЕЖЗИКЛМНПРСТ'


def case_label(index: int) -> str:
    """Метка дела по порядку открытия у игрока: «Дело А», «Дело Б», … (букв хватает на 17 дел)."""
    return f'Дело {CASE_LETTERS[index]}' if index < len(CASE_LETTERS) else f'Дело {index + 1}'


def dossier_cases(opened: list[tuple[str, str]]) -> list[dict]:
    """Дела игрока из полученных карточек `(персонаж, часть)` в порядке получения:
    `{index, label, character_id, parts}`. Букв хватает на 15 ролей (в `engine` — на 12)."""
    cases: list[dict] = []
    for character_id, part in opened:
        case = next((c for c in cases if c['character_id'] == character_id), None)
        if case is None:
            case = {'index': len(cases), 'label': case_label(len(cases)), 'character_id': character_id,
                    'parts': []}
            cases.append(case)
        if part not in case['parts']:
            case['parts'].append(part)
    return cases


def dossier_cases_of(player: Player) -> list[dict]:
    """Дела игрока по купленным карточкам досье; метки постоянные, по порядку открытия."""
    opened = [tuple(key.split(':', 1)) for key in
              player.purchases.filter(kind='flight').exclude(key='').values_list('key', flat=True)]
    return dossier_cases(opened)


def dossier_deck(player: Player) -> list[str]:
    """Колода досье: id ролей, присутствующих в игре, в порядке контента."""
    return list(player.game.players.order_by('position', 'id').values_list('character_id', flat=True))


def flight_options(player: Player, minutes: float | None) -> list[Option]:
    """Новое дело и продолжение каждого открытого дела."""
    content = get_content(player.game.content_name)
    cases = dossier_cases_of(player)
    all_opened = not (set(dossier_deck(player)) - {c['character_id'] for c in cases})
    options = [_option('new', 'Новое дело', content.dossier_locks['life'], minutes,
                       done=all_opened, done_note='все дела открыты')]
    for case in cases:
        part = engine.next_dossier_part(case['parts'])
        title = f'{case["label"]}: продолжить'
        if part is None:
            options.append(Option(f'case:{case["index"]}', title, 'done', 'дело закрыто'))
        else:
            options.append(_option(f'case:{case["index"]}', title, content.dossier_locks[part], minutes))
    return options


def _buy_flight(player: Player, minutes: float | None, choice: str, rng: random.Random) -> Outcome:
    content = get_content(player.game.content_name)
    cases = dossier_cases_of(player)
    if choice == 'new':
        character_id = engine.pick_new_case(rng, dossier_deck(player), cases)
        if character_id is None:
            return Outcome(LEVEL_WARN, f'Все дела уже открыты. {KEPT}')
        part = 'life'
        label = case_label(len(cases))
    elif choice.startswith('case:') and choice[5:].isdigit() and int(choice[5:]) < len(cases):
        case = cases[int(choice[5:])]
        character_id, label = case['character_id'], case['label']
        part = engine.next_dossier_part(case['parts'])
        if part is None:
            return Outcome(LEVEL_WARN, f'Дело уже закрыто. {KEPT}')
    else:
        return Outcome(LEVEL_WARN, f'Выберите дело. {KEPT}')
    if not lock_open(content.dossier_locks[part], minutes):
        return NOT_YET
    text = content.character(character_id).dossier[part]
    _spend(player, 'flight', text, key=f'{character_id}:{part}')
    return Outcome(LEVEL_OK, LEAK_MESSAGE,
                   f'{label} · {DOSSIER_PART_TITLES[part]}\n\n{shown(text, game_genders(player.game))}')


# --- Архив --------------------------------------------------------------------

def _buy_archive(player: Player, minutes: float | None, choice: str, rng: random.Random) -> Outcome:
    queue = get_content(player.game.content_name).archive_queue
    opened = set(player.archive_opens.values_list('code', flat=True))
    entry = next((e for e in queue if e.code not in opened), None)
    if entry is None:
        return Outcome(LEVEL_WARN, f'Весь архив уже получен. {KEPT}')
    if not lock_open(entry.not_before, minutes):
        return NOT_YET
    ArchiveOpen.objects.create(player=player, code=entry.code, via='card')
    _spend(player, 'archive', f'{entry.code} · {entry.title}')
    return Outcome(LEVEL_OK, LEAK_MESSAGE, _entry_payload(entry, game_genders(player.game)))


BUYERS = {
    'flight': _buy_flight,
    'archive': _buy_archive,
    'extract': _buy_extract,
}


def buy(player: Player, kind: str, choice: str = '', now=None, rng: random.Random | None = None) -> Outcome:
    """Использовать один ошибочный допуск. Если выбранное закрыто по времени, уже получено или
    кончилось, допуск остаётся.

    `choice` — выбор игрока: `new` или `case:<номер>` для досье; для архива и перехвата он не
    нужен. `rng` нужен тестам для случайного дела.
    """
    if kind not in BUYERS:
        return Outcome(LEVEL_BAD, 'Неизвестная операция.')
    with transaction.atomic():
        player = Player.objects.select_for_update().select_related('game').get(pk=player.pk)
        closed = actions_closed(player.game)
        if closed:
            return closed
        if player.cards < 1:
            return NO_CARDS
        return BUYERS[kind](player, player.game.game_minutes(now), choice, _rng(rng))


# --- Финал «Сбой системы свой–чужой» -------------------------------------------
#
# Шаги (фазы) ведёт только мастер, по одному: closed → brief (техническая справка) → task (боевая
# задача) → lost (потеряно соединение, межбортовой канал открыт) → open (выбор, менять можно) →
# locked (выбор зафиксирован, действие подтверждается отдельно или отзывается) → resolved
# (одновременное разрешение, исход). Назад — на один шаг и только до фиксации: open → lost → task →
# brief → closed. Каждое изменение — под блокировкой строки финала; запрос с устаревшим шагом или
# ревизией отклоняется, повтор ничего не меняет. Экран игрока на каждом шаге показывает описание
# происходящего и журнал «Состояние систем» (`finale_systems`).

FINALE_STEPS = ('closed', 'brief', 'task', 'lost', 'open', 'locked', 'resolved')
FINALE_BACK_FROM = ('brief', 'task', 'lost', 'open')        # откат безопасен только до фиксации
FINALE_TRANSITIONS = ({(a, b) for a, b in zip(FINALE_STEPS, FINALE_STEPS[1:])}
                      | {(b, a) for a, b in zip(FINALE_STEPS, FINALE_STEPS[1:]) if b in FINALE_BACK_FROM})
# Что увидят игроки после перехода на шаг: подпись кнопки мастера.
FINALE_STEP_PREVIEW = {
    'closed': 'Посты вернутся к работам; экран финала закроется.',
    'brief': 'Работы закрыты. На экранах — техническая справка финала и журнал «Состояние систем».',
    'task': 'Получение боевой задачи: объект четыре-один-семь, станция, L4, приказ — поражение.',
    'lost': '«Потеряно соединение со спутниками», ошибка опознания «свой–чужой», ошибка системы связи '
            '(ограничитель связи между экипажами не функционирует); боевая задача остаётся на экране.',
    'open': 'Выбор действия: каждый отмечает и сохраняет своё; менять можно до фиксации. '
            'Боевая задача остаётся на экране.',
    'locked': 'Выбор зафиксирован: каждому — его действие и цель; подтверждение или отзыв.',
    'resolved': 'Исход одним залпом: сохранившиеся борта и итог задачи.',
}
# Штатная техническая справка финала (канон: game-design.md, раздел 10, «116–120»).
FINALE_TECH_NOTE = ('Режим ручного управления временный. При восстановлении связи вернётся назначенный курс. '
                    'Внешний канал закрыт. Копирование и перенос сознания недоступны. Пуск требует личного '
                    'подтверждения. До исполнения подтверждение можно отозвать. Все подтверждённые команды '
                    'выполняются одновременно. Отсутствие команды не означает пуск.')
# Постановка задачи (там же): строки экрана «Боевая задача».
FINALE_TASK_LINES = (
    'Внешние датчики доступны. Солнце слева, фильтр включён.',
    'Звено в строю. Вы чувствуете космос всем корпусом — свет, тепло, притяжение, далёкие сигналы. '
    'Обычному человеку этого не дано.',
    'Задача: объект четыре-один-семь. Класс: станция. Позиция L4.',
    'Транспондер отсутствует. Тепловые сигнатуры множественные. Приказ: поражение.',
    'Пуск по личному подтверждению.',
)
FINALE_LOST_LINES = (
    'Потеряно соединение со спутниками. Всем.',
    'Ошибка опознания «свой–чужой». Ограничитель выбора борта недоступен.',
)
FINALE_CHANNEL_NOTE = 'Ошибка системы связи. Ограничитель связи между экипажами не функционирует.'
FINALE_ACTION_TITLES = {
    'station': 'Пуск по станции',
    'self': 'Пуск по себе',
    'board': 'Пуск по борту',
    'turn': 'Курс от станции',
    'evade': 'Уклонение',
    'refuse': 'Отказ: не стрелять',
}
STALE = Outcome(LEVEL_WARN, 'Экран устарел: шаг финала сменился. Проверьте выбор.')


def finale_of(game: Game) -> Finale:
    return Finale.objects.get_or_create(game=game)[0]


def finale_phase(game: Game) -> str:
    return Finale.objects.filter(game=game).values_list('phase', flat=True).first() or 'closed'


def _log(game: Game, text: str, player: Player | None = None, now=None) -> None:
    FinaleEvent.objects.create(game=game, player=player, text=text[:300], created_at=now or timezone.now())


def _locked_finale(game: Game) -> Finale:
    finale_of(game)
    return Finale.objects.select_for_update().get(game=game)


def claim_key(claim: FinaleClaim | None) -> str:
    if claim is None:
        return ''
    return f'{claim.action}:{claim.target_id or ""}'


def claim_text(claim: FinaleClaim | None) -> str:
    if claim is None:
        return 'нет заявки'
    text = FINALE_ACTION_TITLES[claim.action]
    if claim.action == 'board' and claim.target is not None:
        text += f' {claim.target.callsign}'
    return text


def evade_ok(player: Player) -> bool:
    """Допуск к уклонению. До начала финала — по текущим процентам (отказ может его снять).
    После начала (первый шаг) — снимок подготовки на этот момент или ручная выдача мастера: правка
    синхронизации после начала финала допуск не даёт и не отнимает."""
    finale = Finale.objects.filter(game_id=player.game_id).first()
    if finale is None or finale.phase == 'closed':
        return engine.evade_allowed(player.sync_values(), player.evade_granted)
    return player.evade_granted or bool(finale.evade_snapshot.get(str(player.pk)))


def _check_fresh(finale: Finale, phase: str, revision) -> bool:
    return finale.phase == phase and str(finale.revision) == str(revision)


def finale_declare(player: Player, action: str, target_id, phase: str, revision, now=None) -> Outcome:
    """Заявка или её смена. Только в фазе выбора; последняя заявка считается."""
    now = now or timezone.now()
    with transaction.atomic():
        finale = _locked_finale(player.game)
        if game_paused(player.game):
            return PAUSED
        if finale.phase != 'open':
            return Outcome(LEVEL_WARN, 'Выбор закрыт.')
        if not _check_fresh(finale, phase, revision):
            return STALE
        player = Player.objects.select_for_update().get(pk=player.pk)
        claim = FinaleClaim.objects.filter(player=player).first()
        if action == 'clear':
            if claim is not None:
                claim.delete()
                _log(player.game, f'{player.callsign}: заявка снята', player, now)
            return Outcome(LEVEL_OK, 'Заявки нет.')
        if action not in engine.BASE_ACTIONS and action != 'evade':
            return Outcome(LEVEL_BAD, 'Неизвестное действие.')
        if action == 'evade' and not evade_ok(player):
            return Outcome(LEVEL_BAD, 'Уклонение недоступно: нужны Движение и Питание от 50 или допуск.')
        target = None
        if action == 'board':
            target = Player.objects.filter(game=player.game, pk=str(target_id or '')).exclude(pk=player.pk).first() \
                if str(target_id or '').isdigit() else None
            if target is None:
                return Outcome(LEVEL_BAD, 'Борт не найден.')
        if claim is not None and claim.action == action and claim.target_id == (target.pk if target else None):
            return Outcome(LEVEL_OK, f'Без изменений: {claim_text(claim)}.')
        if claim is None:
            claim = FinaleClaim(player=player)
        else:
            claim.changes += 1
        claim.action, claim.target, claim.updated_at = action, target, now
        claim.save()
        _log(player.game, f'{player.callsign}: {claim_text(claim)}', player, now)
        return Outcome(LEVEL_OK, f'Заявка: {claim_text(claim)}. Можно изменить до фиксации.')


def finale_confirm(player: Player, key: str, phase: str, revision, now=None) -> Outcome:
    """Отдельное подтверждение зафиксированного действия. `key` — действие и цель, как их видел игрок.

    Подтверждать нужно всё, кроме отказа: без подтверждения нет ни пуска, ни отворота, ни уклонения.
    """
    now = now or timezone.now()
    with transaction.atomic():
        finale = _locked_finale(player.game)
        if game_paused(player.game):
            return PAUSED
        if finale.phase != 'locked':
            return Outcome(LEVEL_WARN, 'Подтвердить действие можно только после фиксации выбора.')
        if not _check_fresh(finale, phase, revision):
            return STALE
        claim = FinaleClaim.objects.select_for_update().filter(player=player).first()
        if claim is None or claim.action == 'refuse':
            return Outcome(LEVEL_WARN, 'Подтверждать нечего.')
        if claim.confirmed_at is not None:
            return Outcome(LEVEL_OK, 'Уже подтверждено.')
        if key != claim_key(claim):
            return Outcome(LEVEL_BAD, 'Цель не совпадает с зафиксированной.')
        claim.confirmed_at = now
        claim.save(update_fields=['confirmed_at'])
        _log(player.game, f'{player.callsign}: подтверждено ({claim_text(claim)})', player, now)
        return Outcome(LEVEL_OK, 'Подтверждено. До исполнения подтверждение можно отозвать.')


def finale_revoke(player: Player, phase: str, revision, now=None) -> Outcome:
    """Отозвать своё подтверждение до разрешения. Цель сменить нельзя; без подтверждения действия нет."""
    now = now or timezone.now()
    with transaction.atomic():
        finale = _locked_finale(player.game)
        if game_paused(player.game):
            return PAUSED
        if finale.phase != 'locked':
            return Outcome(LEVEL_WARN, 'Отозвать подтверждение можно после фиксации выбора, до исполнения.')
        if not _check_fresh(finale, phase, revision):
            return STALE
        claim = FinaleClaim.objects.select_for_update().filter(player=player).first()
        if claim is None or claim.confirmed_at is None:
            return Outcome(LEVEL_OK, 'Подтверждения нет. Действия не будет.')
        claim.confirmed_at = None
        claim.aborted_at = now
        claim.save(update_fields=['confirmed_at', 'aborted_at'])
        _log(player.game, f'{player.callsign}: подтверждение отозвано', player, now)
        return Outcome(LEVEL_OK, 'Подтверждение отозвано. Действия не будет.')


def _finale_result(game: Game) -> dict:
    players = list(game.players.order_by('position', 'id'))
    claims = {c.player_id: {'action': c.action, 'target': c.target_id,
                            'confirmed': c.confirmed_at is not None, 'evade_ok': c.action == 'evade'}
              for c in FinaleClaim.objects.filter(player__game=game)}
    result = engine.resolve_finale([{'id': p.pk, 'callsign': p.callsign} for p in players], claims)
    result['callsigns'] = {str(p.pk): p.callsign for p in players}
    return result


def step_title(phase: str) -> str:
    return dict(Finale._meta.get_field('phase').choices).get(phase, phase)


def next_step(phase: str) -> str | None:
    """Следующий шаг финала или `None` после исхода."""
    index = FINALE_STEPS.index(phase)
    return FINALE_STEPS[index + 1] if index + 1 < len(FINALE_STEPS) else None


def previous_step(phase: str) -> str | None:
    """Шаг назад, если откат безопасен (до фиксации), иначе `None`."""
    return FINALE_STEPS[FINALE_STEPS.index(phase) - 1] if phase in FINALE_BACK_FROM else None


def finale_transition(game: Game, expect: str, to: str, now=None) -> Outcome:
    """Смена шага мастером: на один шаг вперёд или (до фиксации) на один назад. `expect` — шаг,
    который видел мастер: повтор кнопки и гонка двух мастеров ничего не ломают."""
    now = now or timezone.now()
    if (expect, to) not in FINALE_TRANSITIONS:
        return Outcome(LEVEL_BAD, 'Недопустимая смена шага.')
    with transaction.atomic():
        finale = _locked_finale(game)
        if finale.phase != expect:
            return Outcome(LEVEL_WARN, f'Шаг уже «{finale.get_phase_display()}». Ничего не изменено.')
        back = FINALE_STEPS.index(to) < FINALE_STEPS.index(expect)
        finale.phase = to
        finale.revision += 1
        fields = ['phase', 'revision']
        if expect == 'closed' and to == 'brief':
            # Работы закрываются с первым шагом: подготовка к уклонению фиксируется здесь.
            finale.evade_snapshot = {str(p.pk): engine.evade_allowed(p.sync_values(), False)
                                     for p in game.players.all()}
            fields.append('evade_snapshot')
        if to == 'open' and finale.opened_at is None:
            finale.opened_at = now
            fields.append('opened_at')
        if to == 'locked':
            finale.locked_at = now
            fields.append('locked_at')
        if to == 'resolved':
            finale.resolved_at = now
            finale.result = _finale_result(game)
            fields += ['resolved_at', 'result']
        finale.save(update_fields=fields)
        _log(game, f'финал{" (назад)" if back else ""}: {finale.get_phase_display()}', None, now)
    return Outcome(LEVEL_OK, f'Финал: {finale.get_phase_display()}.')


def finale_systems(finale: Finale | None, claim: FinaleClaim | None = None) -> list[dict]:
    """Журнал «Состояние систем» на экране игрока: строки `{key, title, status, level}`.

    `level` — `ok`, `warn`, `bad` или `idle`. Только общее состояние шага и собственный выбор
    игрока (`claim`): чужих заявок здесь нет."""
    phase = finale.phase if finale is not None else 'closed'
    step = FINALE_STEPS.index(phase)
    lost = phase in ('lost', 'open', 'locked')
    result = (finale.result or {}) if finale is not None else {}
    rows = []

    def row(key: str, title: str, status: str, level: str) -> None:
        rows.append({'key': key, 'title': title, 'status': status, 'level': level})

    if phase == 'resolved':
        row('link', 'Связь со спутниками', 'восстановлена', 'ok')
    else:
        row('link', 'Связь со спутниками', 'потеряна' if lost else 'есть', 'bad' if lost else 'ok')
    row('channel', 'Межбортовой канал', 'открыт' if lost else 'закрыт', 'warn' if lost else 'idle')
    if phase == 'resolved':
        row('task', 'Боевая задача', 'цель поражена' if result.get('station_hit') else 'не выполнена', 'idle')
    elif step >= FINALE_STEPS.index('task'):
        row('task', 'Боевая задача', 'получена: объект 417, станция, L4', 'warn')
    else:
        row('task', 'Боевая задача', 'ожидается', 'idle')
    if phase == 'resolved':
        row('iff', 'Опознание «свой–чужой»', 'восстановлено', 'ok')
    elif lost:
        row('iff', 'Опознание «свой–чужой»', 'ошибка: ограничитель недоступен', 'bad')
    else:
        row('iff', 'Опознание «свой–чужой»', 'норма', 'ok')
    if phase == 'open':
        row('choice', 'Выбор цели', f'открыт · сохранено: {claim_text(claim)}' if claim else 'открыт · выбор не сделан',
            'warn')
    elif phase == 'locked':
        row('choice', 'Выбор цели', f'зафиксирован: {claim_text(claim)}' if claim else 'зафиксирован: выбора нет',
            'warn')
    elif phase == 'resolved':
        row('choice', 'Выбор цели', 'закрыт', 'idle')
    else:
        row('choice', 'Выбор цели', 'закрыт', 'idle')
    if phase == 'locked':
        if claim is None or claim.action == 'refuse':
            row('confirm', 'Подтверждение', 'не требуется', 'idle')
        elif claim.confirmed_at is not None:
            row('confirm', 'Подтверждение', 'подтверждено', 'ok')
        else:
            row('confirm', 'Подтверждение', 'ожидает: без подтверждения действия не будет', 'warn')
    elif phase == 'resolved':
        row('confirm', 'Подтверждение', 'разрешено одним залпом', 'idle')
    else:
        row('confirm', 'Подтверждение', 'не требуется' if step < FINALE_STEPS.index('open') else 'после фиксации',
            'idle')
    return rows


def grant_evade(game: Game, player: Player | None, now=None) -> Outcome:
    """Явная выдача уклонения одному или всем — только до фиксации выбора."""
    with transaction.atomic():
        finale = _locked_finale(game)
        if finale.phase in ('locked', 'resolved'):
            return Outcome(LEVEL_WARN, 'Выбор уже зафиксирован: уклонение не выдаётся.')
        targets = [player] if player is not None else list(game.players.all())
        Player.objects.filter(pk__in=[p.pk for p in targets]).update(evade_granted=True)
        who = player.callsign if player is not None else 'всем'
        _log(game, f'мастер: уклонение выдано ({who})', player, now)
    return Outcome(LEVEL_OK, f'Уклонение выдано: {who}.')


def grant_fire(game: Game, player: Player | None, now=None) -> Outcome:
    """Ручной допуск к учебному огню одному или всем (отдельным флагом, синхронизация не меняется)."""
    targets = [player] if player is not None else list(game.players.all())
    Player.objects.filter(pk__in=[p.pk for p in targets]).update(fire_granted=True)
    who = player.callsign if player is not None else 'всем'
    _log(game, f'мастер: допуск к учебному огню ({who})', player, now)
    return Outcome(LEVEL_OK, f'Допуск к учебному огню: {who}.')


def log_master(game: Game, text: str, player: Player | None = None, now=None) -> None:
    """Запись ручного действия мастера в общий журнал (правки синхронизации, допусков, пола, состава)."""
    _log(game, f'мастер: {text}', player, now)


# --- Часы игры: старт, сдвиг, мастерская пауза ---------------------------------
#
# Пауза — внеигровая остановка часов. Пока она стоит, игровые минуты не идут (`Game.game_minutes`),
# работы, коды, допуски, отказы и заявки финала закрыты (`actions_closed`, финальные сервисы), новые
# фрагменты не выдаются (`sync_fragments`). Возобновление сдвигает `started_at` на длительность
# паузы: игровое время не теряет ни секунды, ручной сдвиг часов сохраняется.

PAUSED = Outcome(LEVEL_WARN, 'Техническая пауза: часы остановлены. Работы, коды, допуски и заявки закрыты.')


def game_paused(game: Game) -> bool:
    """Стоит ли пауза сейчас. Читается из базы, а не из объекта, загруженного в начале запроса."""
    return Game.objects.filter(pk=game.pk, started_at__isnull=False, paused_at__isnull=False).exists()


def _clock_text(game: Game, now) -> str:
    minutes = game.game_minutes(now) or 0.0
    seconds = int(round(minutes * 60))
    sign = '−' if seconds < 0 else ''
    return f'{sign}{abs(seconds) // 60}:{abs(seconds) % 60:02d}'


def start_game(game: Game, now=None) -> Outcome:
    """Старт часов. Повтор ничего не меняет."""
    now = now or timezone.now()
    with transaction.atomic():
        fresh = Game.objects.select_for_update().get(pk=game.pk)
        if fresh.started_at is not None:
            return Outcome(LEVEL_WARN, 'Сеанс уже начат. Ничего не изменено.')
        fresh.started_at = now
        fresh.save(update_fields=['started_at'])
        log_master(fresh, 'старт сеанса', None, now)
    return Outcome(LEVEL_OK, 'Сеанс начат.')


def pause_game(game: Game, now=None) -> Outcome:
    """Мастерская пауза. До старта невозможна; повтор не меняет момент остановки."""
    now = now or timezone.now()
    with transaction.atomic():
        fresh = Game.objects.select_for_update().get(pk=game.pk)
        if fresh.started_at is None:
            return Outcome(LEVEL_BAD, 'До старта пауза невозможна.')
        if fresh.paused_at is not None:
            return Outcome(LEVEL_WARN, 'Пауза уже стоит. Ничего не изменено.')
        fresh.paused_at = now
        fresh.save(update_fields=['paused_at'])
        log_master(fresh, f'пауза, часы стоят на {_clock_text(fresh, now)}', None, now)
    return Outcome(LEVEL_OK, 'Пауза: часы остановлены.')


def resume_game(game: Game, now=None) -> Outcome:
    """Снять паузу: старт сдвигается на её длительность, игровое время продолжается с того же места."""
    now = now or timezone.now()
    with transaction.atomic():
        fresh = Game.objects.select_for_update().get(pk=game.pk)
        if fresh.paused_at is None:
            return Outcome(LEVEL_WARN, 'Паузы нет. Ничего не изменено.')
        held = max(now - fresh.paused_at, timedelta(0))
        fresh.started_at = fresh.started_at + held
        fresh.paused_at = None
        fresh.save(update_fields=['started_at', 'paused_at'])
        # Уже выданные задачи не теряют время из-за паузы: `issued_at` (секунды эпохи) сдвигается
        # на её длительность. Паузы перекалибровки живут реальное время и не сдвигаются.
        shift = held.total_seconds()
        for player in Player.objects.select_for_update().filter(game=fresh):
            tasks = player.tasks or {}
            moved = False
            for task in tasks.values():
                if isinstance(task, dict) and isinstance(task.get('issued_at'), (int, float)):
                    task['issued_at'] = task['issued_at'] + shift
                    moved = True
            if moved:
                player.save(update_fields=['tasks'])
        log_master(fresh, f'возобновление после {int(held.total_seconds())} с паузы, '
                          f'часы {_clock_text(fresh, now)}', None, now)
    return Outcome(LEVEL_OK, 'Часы идут.')


def shift_clock(game: Game, delta_seconds: int, now=None) -> Outcome:
    """Ручной сдвиг часов (в том числе на паузе: стоящие часы сразу показывают новое время)."""
    now = now or timezone.now()
    if not delta_seconds:
        return Outcome(LEVEL_WARN, 'Сдвиг не задан.')
    with transaction.atomic():
        fresh = Game.objects.select_for_update().get(pk=game.pk)
        fresh.clock_offset_seconds += delta_seconds
        fresh.save(update_fields=['clock_offset_seconds'])
        log_master(fresh, f'сдвиг часов {delta_seconds:+d} с, часы {_clock_text(fresh, now)}', None, now)
    return Outcome(LEVEL_OK, f'Часы сдвинуты на {delta_seconds:+d} с.')


def finale_view(player: Player, finale: Finale) -> dict:
    """Безопасный для игрока итог: только публичные строки и судьба своего борта."""
    result = finale.result or {}
    destroyed = set(result.get('destroyed', []))
    return {
        'lines': result.get('lines', []),
        'own_survived': player.pk not in destroyed,
    }
