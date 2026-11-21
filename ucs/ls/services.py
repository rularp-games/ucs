"""Игровая логика поверх Django-моделей: создание игры, жетоны, коды, траты карт, отказы.

Правила синхронизации и генераторы задач — в `engine.py` (без базы). Здесь они
применяются к игроку и записываются в базу. Функции возвращают сообщения для
игрока, а решение, как их показать, остаётся за представлениями.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import engine
from .loader import DOSSIER_PART_TITLES, get_content, render_gender
from .models import (TOKEN_TTL, ArchiveOpen, DarkEntry, Finale, FinaleClaim, FinaleEvent, Flight,
                     FragmentDelivery, Game, Player, Purchase, TaskAttempt, Token)

TOKENS_PER_ENTRY = 2
WRONG_CODES_LIMIT = 5                      # неверных кодов подряд до блокировки поля
CODES_BLOCK = timedelta(minutes=2)
RADIO_MAX = 2
# Любое получение данных выглядит сбоем, а не наградой: одно и то же сухое сообщение.
LEAK_MESSAGE = 'Контрольная сумма не совпадает. Посторонние данные. Продолжить задачу.'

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


# --- Создание игры ----------------------------------------------------------

@transaction.atomic
def create_game(title: str, code: str, content_name: str, flights_count: int) -> Game:
    """Игра со звеньями и игроками из контента: первые `flights_count` звеньев."""
    content = get_content(content_name)
    if not 1 <= flights_count <= len(content.flights):
        raise ValueError(f'звеньев должно быть от 1 до {len(content.flights)}')
    game = Game.objects.create(title=title, code=code, content_name=content_name)
    for flight_def in content.flights[:flights_count]:
        flight = Flight.objects.create(game=game, name=flight_def.name)
        for character in flight_def.characters:
            Player.objects.create(
                game=game,
                flight=flight,
                callsign=character.callsign,
                symbol=character.symbol,
                character_id=character.id,
                gender=character.gender,
            )
    return game


def game_genders(game: Game) -> dict[str, str]:
    """Полный словарь `{позывной: пол}` для подстановки меток рода.

    Основа — исходный пол из контента (в игре могут быть не все звенья, а записи архива
    ссылаются на персонажей любого), поверх него — пол, выставленный игрокам игры.
    """
    genders = {c.callsign: c.gender for c in get_content(game.content_name).characters}
    genders.update(game.players.values_list('callsign', 'gender'))
    return genders


# --- Синхронизация ----------------------------------------------------------

def stage_of(game: Game, now=None) -> int:
    """Этап игры по игровому времени (до старта — первый)."""
    return engine.stage(game.game_minutes(now))


WAITING = Outcome(LEVEL_WARN, 'Ожидание сеанса. Работы, коды и траты — после начала сеанса.')
MANUAL = Outcome(LEVEL_WARN, 'Ручной режим: работы, коды и траты закрыты.')


def actions_closed(game: Game) -> Outcome | None:
    """Почему сейчас нельзя работать, вводить коды и тратить карты: до «Старта» и после открытия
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


def record_attempt(player: Player, param: str, success: bool, stage: int = 1,
                   summary: dict | None = None, now=None) -> bool | None:
    """Записать попытку; успех даёт +25 в пределах потолка этапа, провал ничего не меняет.

    Возвращает True, если успех упёрся в потолок этапа: «Предел калибровки на этом этапе».
    `None` — действия закрыты (до старта или в финале): ничего не записано.
    """
    if actions_closed(player.game):
        return None
    level = player.get_sync(param)
    TaskAttempt.objects.create(player=player, param=param, level=level, success=success, stage=stage,
                               summary=summary or {}, created_at=now or timezone.now())
    if not success:
        return False
    new = engine.after_success(level, engine.stage_cap(stage))
    if new == level:
        return level < engine.SYNC_MAX
    player.set_sync(param, new)
    player.save(update_fields=[f'sync_{param}'])
    return False


def pause_seconds(player: Player, param: str, now=None) -> int:
    """Пауза перекалибровки: 30 с после провала по этому параметру, иначе 0.

    Считается по журналу попыток, поэтому её не обойти ни другим браузером, ни повторным входом.
    """
    now = now or timezone.now()
    last = player.attempts.filter(param=param, deviation=False).first()
    if last is None or last.success:
        return 0
    return engine.pause_left(last.created_at.timestamp(), now.timestamp())


def apply_deviation(player: Player, param: str, stage: int = 1, summary: dict | None = None,
                    now=None) -> bool | None:
    """Намеренное отклонение: −25 по параметру и, может быть, +1 карта.

    Карта не выдаётся, если снижать уже нечего (sync равен нулю) и если по этому же
    параметру карта за отказ уже была меньше 20 минут назад: иначе отказ стал бы фермой
    карт. Синхронизация снижается в любом случае. Возвращает True, если карта выдана;
    `None` — действия закрыты (до старта или в финале): ничего не записано.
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
    отказы и карты за них."""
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


# --- Жетоны -----------------------------------------------------------------

@transaction.atomic
def issue_tokens(game: Game, players: list[Player], rng: random.Random | None = None, now=None,
                 group_no: int | None = None) -> DarkEntry:
    """Группа уходит в темноту: каждому выдаются два жетона со случайными символами.

    Код жетона — четыре цифры, уникален в игре и не совпадает с кодом архива.
    """
    rng = rng or random.Random()
    now = now or timezone.now()
    content = get_content(game.content_name)
    entry = DarkEntry.objects.create(game=game, created_at=now, group_no=group_no)
    entry.players.set(players)
    taken = set(game.tokens.values_list('code', flat=True)) | {e.code for e in content.archive}
    codes = engine.generate_codes(rng, TOKENS_PER_ENTRY * len(players), taken)
    symbols = list(content.symbols)
    Token.objects.bulk_create(
        Token(game=game, code=codes[i * TOKENS_PER_ENTRY + n], symbol=rng.choice(symbols),
              issued_to=player, issued_at=now, dark_entry=entry)
        for i, player in enumerate(players)
        for n in range(TOKENS_PER_ENTRY)
    )
    return entry


def send_dark_group(game: Game, no: int, now=None) -> Outcome:
    """Группа по расписанию уходит в темноту. Повторное нажатие ничего не выдаёт."""
    group = get_content(game.content_name).dark_group(no)
    if group is None:
        return Outcome(LEVEL_BAD, 'Нет такой группы в расписании.')
    if game.dark_entries.filter(group_no=no).exists():
        return Outcome(LEVEL_WARN, f'Группа {no} уже отправлена.')
    players = [p for p in game.players.all() if p.callsign in group.callsigns]
    if not players:
        return Outcome(LEVEL_BAD, f'В группе {no} нет игроков этой игры.')
    try:
        entry = issue_tokens(game, players, now=now, group_no=no)
    except IntegrityError:
        return Outcome(LEVEL_WARN, f'Группа {no} уже отправлена.')
    return Outcome(LEVEL_OK, f'Группа {no} в темноте: ' + ', '.join(p.callsign for p in players)
                   + f'. Выдано жетонов: {entry.tokens.count()}.')


def active_tokens(player: Player, now=None) -> list[Token]:
    """Жетоны, выданные игроку, которые ещё никто не ввёл и срок которых не вышел."""
    now = now or timezone.now()
    return list(player.tokens_issued.filter(used_by=None, burned=False, issued_at__gt=now - TOKEN_TTL)
                .order_by('issued_at', 'id'))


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


def _redeem_token(player: Player, token: Token, now) -> Outcome:
    code = token.code
    if token.issued_to_id == player.pk:
        return Outcome(LEVEL_WARN, f'{code}: это ваш жетон. Его надо отдать.')
    if not token.is_valid(now):
        return Outcome(LEVEL_BAD, f'{code}: уже недействителен.')
    token.used_by = player
    token.used_at = now
    _right_code(player)
    if token.symbol == player.symbol:
        token.save(update_fields=['used_by', 'used_at'])
        player.cards += 1
        player.save(update_fields=['cards'])
        return Outcome(LEVEL_OK, f'{code}: совпадение. Получена карта сопротивления.')
    token.burned = True
    token.save(update_fields=['used_by', 'used_at', 'burned'])
    return Outcome(LEVEL_WARN, f'{code}: не ваш символ. Жетон сгорел.')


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
    token = Token.objects.select_for_update().filter(game_id=player.game_id, code=code).first()
    if token is not None:
        return _redeem_token(player, token, now)
    entry = get_content(player.game.content_name).archive_entry(code)
    if entry is not None:
        return _redeem_archive(player, entry, now)
    return _wrong_code(player, code, now)


def redeem_codes(player: Player, raw: str, now=None) -> list[Outcome]:
    """Ввод одного или нескольких кодов через пробел или запятую.

    Код проверяется атомарно, под блокировкой игрока и жетона. Пять неверных кодов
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


# --- Траты карт -------------------------------------------------------------

def lock_open(not_before: int | None, minutes: float | None) -> bool:
    """Замок по времени. Без замка пакет открыт всегда; до старта закрыты все замки."""
    if not_before is None:
        return True
    return minutes is not None and minutes >= not_before


def leak_open(not_before: int, minutes: float | None) -> bool:
    """Замок утечки: минута 0 открыта и до «Старта» (имя видно сразу), остальное — по часам."""
    return not_before <= 0 or (minutes is not None and minutes >= not_before)


NOT_YET = Outcome(LEVEL_WARN, 'Пока нет. Карта не потрачена.')
NO_CARDS = Outcome(LEVEL_BAD, 'Нет карт сопротивления.')


def _spend(player: Player, kind: str, payload: str, key: str = '') -> None:
    player.cards -= 1
    player.save(update_fields=['cards'])
    Purchase.objects.create(player=player, kind=kind, key=key, payload=payload)


@dataclass(frozen=True)
class Option:
    """Вариант выбора за карту: тема памяти, действие с досье или вопрос о программе.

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
# кто был в той же группе), в общие перекрёстные помехи по времени и за карту «Перехват».
# Каждая выдача — строка `FragmentDelivery`; уникальность (игрок, фрагмент) и (игрок,
# причина) делает выдачу идемпотентной при любом числе GET и POST.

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
                        text=render_gender(extra.text, game_genders(player.game)), now=now,
                        source=source_labels(player.game)[extra.owner])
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
        genders = game_genders(game)
        character = content.character(player.character_id)
        for pack in character.memory:
            trigger = f'own:{pack.type}'
            if trigger not in triggers and leak_open(content.schedule.memory[pack.type], minutes):
                new += _deliver(player, fragment_id=f'{character.id}/{pack.type}', owner_id=character.id,
                                own=True, trigger=trigger, text=render_gender(pack.text, genders),
                                now=now) is not None
        for pack in content.free_program:
            trigger = f'program:{pack.id}'
            if trigger not in triggers and lock_open(pack.not_before, minutes):
                new += _deliver(player, fragment_id=f'program/{pack.id}', owner_id='', own=False,
                                trigger=trigger, text=render_gender(pack.text, genders), now=now) is not None
        window = timedelta(minutes=content.schedule.dark_window)
        for entry in player.dark_entries.filter(created_at__lte=now - window).prefetch_related('players'):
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
    """Перехват чужого буфера: один чужой фрагмент сейчас. Если в канале пусто, карта остаётся."""
    number = player.purchases.filter(kind='extract').count() + 1
    delivered = set(player.fragments.values_list('fragment_id', flat=True))
    delivery = _deliver_foreign(player, f'card:{number}', minutes, delivered, set(), timezone.now())
    if delivery is None:
        return Outcome(LEVEL_WARN, 'Чужих буферов в канале нет. Карта не потрачена.')
    _spend(player, 'extract', delivery.text, key=delivery.fragment_id)
    return Outcome(LEVEL_OK, LEAK_MESSAGE, f'Буфер {delivery.source}\n\n{delivery.text}')


# --- Досье: «О звене» --------------------------------------------------------

def dossier_cases_of(player: Player) -> list[dict]:
    """Дела игрока по купленным карточкам досье; метки постоянные, по порядку открытия."""
    opened = [tuple(key.split(':', 1)) for key in
              player.purchases.filter(kind='flight').exclude(key='').values_list('key', flat=True)]
    return engine.dossier_cases(opened)


def flight_options(player: Player, minutes: float | None) -> list[Option]:
    """Новое дело и продолжение каждого открытого дела."""
    content = get_content(player.game.content_name)
    cases = dossier_cases_of(player)
    all_opened = len(cases) >= len(content.flight_characters(player.character_id))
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
        character_id = engine.pick_new_case(
            rng, [c.id for c in content.flight_characters(player.character_id)], cases)
        if character_id is None:
            return Outcome(LEVEL_WARN, 'Все дела уже открыты. Карта не потрачена.')
        part = 'life'
        label = engine.case_label(len(cases))
    elif choice.startswith('case:') and choice[5:].isdigit() and int(choice[5:]) < len(cases):
        case = cases[int(choice[5:])]
        character_id, label = case['character_id'], case['label']
        part = engine.next_dossier_part(case['parts'])
        if part is None:
            return Outcome(LEVEL_WARN, 'Дело уже закрыто. Карта не потрачена.')
    else:
        return Outcome(LEVEL_WARN, 'Выберите дело. Карта не потрачена.')
    if not lock_open(content.dossier_locks[part], minutes):
        return NOT_YET
    text = render_gender(content.character(character_id).dossier[part], game_genders(player.game))
    _spend(player, 'flight', text, key=f'{character_id}:{part}')
    return Outcome(LEVEL_OK, LEAK_MESSAGE, f'{label} · {DOSSIER_PART_TITLES[part]}\n\n{text}')


# --- Архив, рация ------------------------------------------------------------

def _buy_archive(player: Player, minutes: float | None, choice: str, rng: random.Random) -> Outcome:
    queue = get_content(player.game.content_name).archive_queue
    opened = set(player.archive_opens.values_list('code', flat=True))
    entry = next((e for e in queue if e.code not in opened), None)
    if entry is None:
        return Outcome(LEVEL_WARN, 'Весь архив уже получен. Карта не потрачена.')
    if not lock_open(entry.not_before, minutes):
        return NOT_YET
    ArchiveOpen.objects.create(player=player, code=entry.code, via='card')
    _spend(player, 'archive', f'{entry.code} · {entry.title}')
    return Outcome(LEVEL_OK, LEAK_MESSAGE, _entry_payload(entry, game_genders(player.game)))


def _buy_radio(player: Player, minutes: float | None, choice: str, rng: random.Random) -> Outcome:
    if player.radio_level >= RADIO_MAX:
        return Outcome(LEVEL_WARN, 'Рация уже работает и на посту. Карта не потрачена.')
    player.radio_level += 1
    player.save(update_fields=['radio_level'])
    text = ('Рация получена. Открыт «Эфир».' if player.radio_level == 1
            else 'Рация работает и на посту.')
    _spend(player, 'radio', text)
    return Outcome(LEVEL_OK, text, text)


BUYERS = {
    'flight': _buy_flight,
    'archive': _buy_archive,
    'radio': _buy_radio,
    'extract': _buy_extract,
}


def buy(player: Player, kind: str, choice: str = '', now=None, rng: random.Random | None = None) -> Outcome:
    """Потратить одну карту. Если выбранное закрыто по времени, уже получено или кончилось, карта остаётся.

    `choice` — выбор игрока: `new` или `case:<номер>` для досье; для архива, рации и перехвата
    он не нужен. `rng` нужен тестам для случайного дела.
    """
    if kind not in BUYERS:
        return Outcome(LEVEL_BAD, 'Неизвестная трата.')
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
# Фазы меняет только мастер: closed → open (выбор, менять можно) → locked (выбор
# зафиксирован, пуск подтверждается отдельно или отменяется) → resolved (одновременное
# разрешение). Из open можно вернуться в closed. Каждое изменение — под блокировкой строки
# финала; запрос с устаревшей фазой или ревизией отклоняется, повтор ничего не меняет.

FINALE_TRANSITIONS = {('closed', 'open'), ('open', 'locked'), ('locked', 'resolved'), ('open', 'closed')}
FINALE_ACTION_TITLES = {
    'station': 'Пуск по станции',
    'self': 'Пуск по себе',
    'board': 'Пуск по борту',
    'turn': 'Курс от станции',
    'evade': 'Уклонение',
    'refuse': 'Отказ: не стрелять',
}
STALE = Outcome(LEVEL_WARN, 'Экран устарел: фаза сменилась. Проверьте выбор.')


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
    """Допуск к уклонению. До открытия финала — по текущим процентам (отказ может его снять).
    После открытия — снимок подготовки на момент открытия или ручная выдача мастера: правка
    синхронизации после открытия допуск не даёт и не отнимает."""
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
            return Outcome(LEVEL_WARN, 'Подтверждение возможно только после фиксации выбора.')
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
        return Outcome(LEVEL_OK, 'Подтверждено. До разрешения подтверждение можно отозвать.')


def finale_revoke(player: Player, phase: str, revision, now=None) -> Outcome:
    """Отозвать своё подтверждение до разрешения. Цель сменить нельзя; без подтверждения действия нет."""
    now = now or timezone.now()
    with transaction.atomic():
        finale = _locked_finale(player.game)
        if game_paused(player.game):
            return PAUSED
        if finale.phase != 'locked':
            return Outcome(LEVEL_WARN, 'Отозвать можно только до разрешения, после фиксации выбора.')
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
    players = list(game.players.order_by('flight_id', 'id'))
    claims = {c.player_id: {'action': c.action, 'target': c.target_id,
                            'confirmed': c.confirmed_at is not None, 'evade_ok': c.action == 'evade'}
              for c in FinaleClaim.objects.filter(player__game=game)}
    result = engine.resolve_finale([{'id': p.pk, 'callsign': p.callsign} for p in players], claims)
    result['callsigns'] = {str(p.pk): p.callsign for p in players}
    return result


def finale_transition(game: Game, expect: str, to: str, now=None) -> Outcome:
    """Смена фазы мастером. `expect` — фаза, которую видел мастер: повтор и гонка ничего не ломают."""
    now = now or timezone.now()
    if (expect, to) not in FINALE_TRANSITIONS:
        return Outcome(LEVEL_BAD, 'Недопустимая смена фазы.')
    with transaction.atomic():
        finale = _locked_finale(game)
        if finale.phase != expect:
            return Outcome(LEVEL_WARN, f'Фаза уже «{finale.get_phase_display()}». Ничего не изменено.')
        finale.phase = to
        finale.revision += 1
        fields = ['phase', 'revision']
        if to == 'open' and finale.opened_at is None:
            finale.opened_at = now
            fields.append('opened_at')
        if to == 'open':
            finale.evade_snapshot = {str(p.pk): engine.evade_allowed(p.sync_values(), False)
                                     for p in game.players.all()}
            fields.append('evade_snapshot')
        if to == 'locked':
            finale.locked_at = now
            fields.append('locked_at')
        if to == 'resolved':
            finale.resolved_at = now
            finale.result = _finale_result(game)
            fields += ['resolved_at', 'result']
        finale.save(update_fields=fields)
        _log(game, f'фаза: {finale.get_phase_display()}', None, now)
    return Outcome(LEVEL_OK, f'Финал: {finale.get_phase_display()}.')


def grant_evade(game: Game, player: Player | None, now=None) -> Outcome:
    """Явная выдача уклонения одному или всем — только до фиксации выбора."""
    with transaction.atomic():
        finale = _locked_finale(game)
        if finale.phase not in ('closed', 'open'):
            return Outcome(LEVEL_WARN, 'Выбор уже зафиксирован: уклонение не выдаётся.')
        targets = [player] if player is not None else list(game.players.all())
        Player.objects.filter(pk__in=[p.pk for p in targets]).update(evade_granted=True)
        who = player.callsign if player is not None else 'всем'
        _log(game, f'мастер: уклонение выдано ({who})', player, now)
    return Outcome(LEVEL_OK, f'Уклонение выдано: {who}.')


def grant_channel(game: Game, player: Player | None, now=None) -> Outcome:
    """Устойчивый канал (рация второго уровня) одному или всем: финальная ручная выдача."""
    if finale_phase(game) == 'resolved':
        return Outcome(LEVEL_WARN, 'Финал разрешён.')
    targets = [player] if player is not None else list(game.players.all())
    Player.objects.filter(pk__in=[p.pk for p in targets]).update(radio_level=RADIO_MAX)
    who = player.callsign if player is not None else 'всем'
    _log(game, f'мастер: устойчивый канал ({who})', player, now)
    return Outcome(LEVEL_OK, f'Устойчивый канал: {who}.')


def grant_fire(game: Game, player: Player | None, now=None) -> Outcome:
    """Ручной допуск к учебному огню одному или всем (отдельным флагом, синхронизация не меняется)."""
    targets = [player] if player is not None else list(game.players.all())
    Player.objects.filter(pk__in=[p.pk for p in targets]).update(fire_granted=True)
    who = player.callsign if player is not None else 'всем'
    _log(game, f'мастер: допуск к учебному огню ({who})', player, now)
    return Outcome(LEVEL_OK, f'Допуск к учебному огню: {who}.')


def log_master(game: Game, text: str, player: Player | None = None, now=None) -> None:
    """Запись ручного действия мастера в общий журнал (правки синхронизации, карт, рации, пола)."""
    _log(game, f'мастер: {text}', player, now)


# --- Часы игры: старт, сдвиг, мастерская пауза ---------------------------------
#
# Пауза — внеигровая остановка часов. Пока она стоит, игровые минуты не идут (`Game.game_minutes`),
# работы, коды, траты, отказы и заявки финала закрыты (`actions_closed`, финальные сервисы), новые
# фрагменты не выдаются (`sync_fragments`). Возобновление сдвигает `started_at` на длительность
# паузы: игровое время не теряет ни секунды, ручной сдвиг часов сохраняется. Жетоны живут
# TOKEN_TTL реального времени: пауза их срок не продлевает.

PAUSED = Outcome(LEVEL_WARN, 'Техническая пауза: часы остановлены. Работы, коды, траты и заявки закрыты.')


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
        # на её длительность. Жетоны и паузы перекалибровки живут реальное время и не сдвигаются.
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
