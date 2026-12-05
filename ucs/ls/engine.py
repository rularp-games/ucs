"""Правила игры в виде чистых функций: без Django, без базы данных.

Здесь лежат правила синхронизации, этапы игры, генераторы задач для пяти моделей
тренировок и их проверка. Задача — обычный словарь из чисел, строк и списков,
поэтому её можно положить в JSON-поле игрока как есть. Ответ игрока проверяется
функциями `check_*` по сохранённой задаче: ни в какие HTML и JS проверка не заглядывает.
Генераторы детерминированы: одно зерно, уровень и этап дают одну и ту же задачу.
"""

from __future__ import annotations

import copy
import itertools
import math
import random
import re
import string
import zlib

# --- Синхронизация ----------------------------------------------------------

PARAMS = ('nav', 'move', 'parts', 'energy', 'sense', 'fire')
PARAM_TITLES = {
    'nav': 'Навигация',
    'move': 'Движение',
    'parts': 'Части',
    'energy': 'Питание',
    'sense': 'Восприятие',
    'fire': 'Огонь',
}
MODEL_TITLES = {
    'nav': 'Маяки',
    'move': 'Строй',
    'parts': 'Панель',
    'energy': 'Контур',
    'sense': 'Давление',
    'fire': 'Опознание',
}

SYNC_STEP = 25
SYNC_MAX = 100
OPEN_THRESHOLD = 50  # восприятие открывает огонь при этом значении
OPEN_FROM_START = ('nav', 'move', 'parts', 'energy')  # мирные параметры открыты сразу
SENSE_OPENS_AT = 45  # восприятие открывается для всех с этой игровой минуты

MODE_CLOSED = 'closed'
MODE_INSTRUCTION = 'instruction'  # sync < 50: полная модель с инструкцией
MODE_FULL = 'full'                # 50..74: полная модель без инструкции
MODE_SHORT = 'short'              # 75: сокращённая модель
MODE_AUTO = 'auto'                # 100: автоматика


def is_open(sync: dict[str, int], param: str, minutes: float | None = None, fire_granted: bool = False) -> bool:
    """Открыт ли параметр.

    Навигация, движение, части и питание открыты с начала. Восприятие открывается для всех с
    45-й минуты. Огонь открывается, когда восприятие дошло до 50: «чтобы научиться
    стрелять, нужно сначала научиться чувствовать», или по ручному допуску мастера
    (`fire_granted`). Параметр с ненулевой синхронизацией открыт всегда, поэтому отказ по
    восприятию не закрывает уже начатый огонь.
    """
    if param in OPEN_FROM_START or sync.get(param, 0) > 0:
        return True
    if param == 'sense':
        return minutes is not None and minutes >= SENSE_OPENS_AT
    return fire_granted or sync.get('sense', 0) >= OPEN_THRESHOLD


def mode_of(sync: dict[str, int], param: str, minutes: float | None = None, fire_granted: bool = False) -> str:
    """Режим модели по текущему состоянию игрока и игровому времени."""
    if not is_open(sync, param, minutes, fire_granted):
        return MODE_CLOSED
    return level_mode(sync.get(param, 0))


def level_mode(value: int) -> str:
    """Режим открытой модели по уровню синхронизации."""
    if value >= SYNC_MAX:
        return MODE_AUTO
    if value >= 75:
        return MODE_SHORT
    if value >= OPEN_THRESHOLD:
        return MODE_FULL
    return MODE_INSTRUCTION


def after_success(value: int, cap: int = SYNC_MAX) -> int:
    """Успешная задача: +25, но не выше потолка этапа и не выше 100.

    Если значение уже на потолке или выше (мастер мог поднять вручную), оно не меняется:
    потолок не отнимает синхронизацию, только не даёт расти.
    """
    return max(value, min(cap, SYNC_MAX, value + SYNC_STEP))


def after_deviation(value: int) -> int:
    """Намеренное отклонение: −25, не ниже 0."""
    return max(0, value - SYNC_STEP)


def tier(level: int) -> int:
    """Ступень формы навыка по синхронизации: 0 (0%), 1 (25%), 2 (50%), 3 (75% и выше)."""
    return max(0, min(level, 75)) // SYNC_STEP


# --- Этапы игры, потолок, паузы ---------------------------------------------
#
# Этап зависит только от игрового времени и общий для всего зала. Игроку он не
# показывается, только мастеру. До старта игры — первый этап.

STAGE_FAULTS_FROM = 45   # «Сбои»
STAGE_READY_FROM = 75    # «Готовность»
STAGE_TITLES = {1: 'Привыкание', 2: 'Сбои', 3: 'Готовность'}
STAGE_CAPS = {1: 50, 2: 75, 3: 100}
FAIL_PAUSE_SECONDS = 30                 # пауза перекалибровки после провала
DEVIATION_CARD_COOLDOWN = 20 * 60       # ошибочный допуск за отказ по параметру — не чаще, секунды
HALL_WINDOW_MINUTES = 15                # окно общего для зала сбоя тела


def stage(minutes: float | None) -> int:
    """Этап по игровым минутам: 1 «Привыкание» (<45), 2 «Сбои» (45–75), 3 «Готовность» (≥75)."""
    if minutes is None or minutes < STAGE_FAULTS_FROM:
        return 1
    if minutes < STAGE_READY_FROM:
        return 2
    return 3


def stage_cap(stage_no: int) -> int:
    """Потолок синхронизации на этапе: 50, 75, 100."""
    return STAGE_CAPS[stage_no]


def pause_left(failed_at: float | None, now: float) -> int:
    """Сколько целых секунд ещё длится пауза после провала в момент `failed_at` (0 — паузы нет)."""
    if failed_at is None:
        return 0
    left = failed_at + FAIL_PAUSE_SECONDS - now
    return max(0, math.ceil(left))


def deviation_card_allowed(last_card_at: float | None, now: float) -> bool:
    """Сбой контроля доступа оставляет ошибочный допуск за отказ, если по этому параметру такого
    допуска не было 20 минут."""
    return last_card_at is None or now - last_card_at >= DEVIATION_CARD_COOLDOWN


def hall_seed(game_key: int | str, minutes: float | None, salt: str) -> int:
    """Зерно, общее для всего зала в пятнадцатиминутном окне игрового времени.

    Зависит только от игры, номера окна и `salt` (какой именно сбой): все, кто в этот
    момент на посту, получают один и тот же сбой тела.
    """
    window = math.floor(minutes / HALL_WINDOW_MINUTES) if minutes is not None else -1
    return zlib.crc32(f'{game_key}:{window}:{salt}'.encode())


# --- Повышенная ступень тренировок ------------------------------------------
#
# Пятая ступень каждой модели — «повышенная»: та же форма полной (50%) или сокращённой (75%)
# задачи плюс одно новое, прямо названное на экране правило. Проценты она не меняет и потолки
# не трогает: генераторы включают её только по флагу `extra`, а когда его ставить, подсказывает
# `extra_step` — игрок упёрся в предел этапа (50% на «Привыкании», 75% на «Привыкании» и «Сбоях»),
# успех всё равно не поднимет синхронизацию, и тренировка идёт на ступень сложнее. Без флага
# генераторы выдают прежние задачи байт в байт. На ступенях с инструкцией (0–25%) и на
# «Готовности» флаг не действует: там своя новизна (инструкция, точка встречи, движущаяся масса).

EXTRA_TITLE = 'Повышенная ступень'


def extra_step(level: int, stage_no: int) -> bool:
    """Нужна ли повышенная ступень: игрок без инструкции, не на автоматике и на пределе этапа."""
    return tier(level) >= 2 and level < SYNC_MAX and stage_no <= 2 and level >= stage_cap(stage_no)


def _extra_on(level: int, stage_no: int, extra: bool) -> bool:
    """Флаг `extra` действует только на полной и сокращённой форме и только до «Готовности»."""
    return bool(extra) and tier(level) >= 2 and stage_no <= 2


# --- Модель 1. Навигация, «Маяки» -------------------------------------------
#
# Поле книжное, 8 × 11 клеток. На 0% маяки заданы клетками (звезда-маяк подсвечена),
# на 25% выход задан смещением от маяка, на 50% маяки даны карточками созвездий
# («звезда-маяк и три ближайших соседа»), на 75% — одна карточка, её клетка и есть выход.
# «Сбои»: один маяк «молчит» и задан серединой между двумя другими; карточки повёрнуты.
# «Готовность»: выход заменяется точкой встречи с движущейся учебной целью.

NAV_COLS = 8
NAV_ROWS = 11
NAV_STARS = {0: 46, 1: 46, 2: 70, 3: 70}
NAV_NEIGHBOURS = 3
NAV_TOLERANCE = 0.3          # допуск совпадения рисунка созвездия, клетки
# Двойник созвездия: другая звезда, чьи три ближайших соседа стоят как на карточке с точностью до
# этого расстояния при каком-нибудь повороте. На телефоне 0,3 клетки — около 12 px, на глаз такой
# двойник неотличим от настоящего рисунка; полклетки (около 20 px) уже видны.
NAV_LOOKALIKE = 0.5
NAV_ROTATIONS = (90, 180, 270)


def cell_label(col: int, row: int) -> str:
    """Клетка (столбец, строка), с нуля, в виде «A3»: буква — столбец, цифра — строка."""
    return f'{chr(ord("A") + col)}{row + 1}'


def _inside(col: int, row: int) -> bool:
    return 0 <= col < NAV_COLS and 0 <= row < NAV_ROWS


def offset_text(dx: int, dy: int) -> str:
    """Смещение словами: «2 вправо, 3 вниз»."""
    parts = []
    if dx:
        parts.append(f'{abs(dx)} {"вправо" if dx > 0 else "влево"}')
    if dy:
        parts.append(f'{abs(dy)} {"вниз" if dy > 0 else "вверх"}')
    return ', '.join(parts)


def _rotate(dx: float, dy: float, degrees: int) -> tuple[float, float]:
    """Поворот смещения по часовой стрелке на экране (ось y вниз) на 0/90/180/270°."""
    for _ in range((degrees // 90) % 4):
        dx, dy = -dy, dx
    return dx, dy


def _neighbours(stars: list[tuple[float, float]], index: int) -> list[tuple[float, float]]:
    """Смещения трёх ближайших соседей звезды."""
    x, y = stars[index]
    others = sorted((math.hypot(sx - x, sy - y), sx - x, sy - y)
                    for n, (sx, sy) in enumerate(stars) if n != index)
    return [(dx, dy) for _, dx, dy in others[:NAV_NEIGHBOURS]]


def _pattern_unique(stars: list[tuple[float, float]], index: int, pattern: list[tuple[float, float]]) -> bool:
    """Ни у какой другой звезды нет соседей в тех же относительных позициях (при любом повороте)."""
    bins: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for sx, sy in stars:
        bins.setdefault((math.floor(sx), math.floor(sy)), []).append((sx, sy))

    def star_near(px: float, py: float) -> bool:
        cx, cy = math.floor(px), math.floor(py)
        return any(math.hypot(sx - px, sy - py) <= NAV_TOLERANCE
                   for bx in (cx - 1, cx, cx + 1) for by in (cy - 1, cy, cy + 1)
                   for sx, sy in bins.get((bx, by), ()))

    turns = [[_rotate(dx, dy, degrees) for dx, dy in pattern] for degrees in (0, 90, 180, 270)]
    for n, (x, y) in enumerate(stars):
        if n == index:
            continue
        for turned in turns:
            if all(star_near(x + px, y + py) for px, py in turned):
                return False
    return True


def _lookalike_free(near: list[list[tuple[float, float]]], radii: list[tuple[float, ...]], index: int) -> bool:
    """Ни у какой другой звезды три ближайших соседа не стоят как у звезды `index` (с точностью
    NAV_LOOKALIKE при любом повороте). `near[n]` — смещения трёх ближайших соседей звезды n,
    `radii[n]` — их расстояния по возрастанию."""
    pattern, (r1, r2, r3) = near[index], radii[index]
    turns = [[_rotate(dx, dy, degrees) for dx, dy in pattern] for degrees in (0, 90, 180, 270)]
    for n, others in enumerate(near):
        # Соседи отсортированы по расстоянию: если расстояния не сходятся, не сойдётся и рисунок.
        a, b, c = radii[n]
        if n == index or abs(a - r1) >= NAV_LOOKALIKE or abs(b - r2) >= NAV_LOOKALIKE or abs(c - r3) >= NAV_LOOKALIKE:
            continue
        mine = radii[n]
        orders = [order for order in itertools.permutations(range(NAV_NEIGHBOURS))
                  if all(abs(mine[j] - r) < NAV_LOOKALIKE for j, r in zip(order, (r1, r2, r3)))]
        for turned in turns:
            for order in orders:
                if all(math.hypot(px - others[j][0], py - others[j][1]) < NAV_LOOKALIKE
                       for (px, py), j in zip(turned, order)):
                    return False
    return True


def _star_in_cell(rng: random.Random, col: int, row: int) -> tuple[float, float]:
    return (round(col + rng.uniform(0.25, 0.75), 2), round(row + rng.uniform(0.25, 0.75), 2))


def _beacon_cells(rng: random.Random, silent: bool) -> list[tuple[int, int]]:
    """Три клетки маяков. Если маяк 2 «молчит», маяки 1 и 3 одной чётности, а 2 — их середина."""
    while True:
        if not silent:
            cells = rng.sample([(c, r) for c in range(NAV_COLS) for r in range(NAV_ROWS)], 3)
            return cells
        c1, r1 = rng.randrange(NAV_COLS), rng.randrange(NAV_ROWS)
        c3, r3 = rng.randrange(c1 % 2, NAV_COLS, 2), rng.randrange(r1 % 2, NAV_ROWS, 2)
        if abs(c3 - c1) + abs(r3 - r1) >= 4:
            return [(c1, r1), ((c1 + c3) // 2, (r1 + r3) // 2), (c3, r3)]


def _offset_exit(rng: random.Random, base: tuple[int, int], taken: list[tuple[int, int]]):
    """Выход со сдвигом 1–3 по каждой оси от клетки `base`, внутри поля и не на маяке."""
    while True:
        dx = rng.choice((-3, -2, -1, 1, 2, 3))
        dy = rng.choice((-3, -2, -1, 1, 2, 3))
        cell = (base[0] + dx, base[1] + dy)
        if _inside(*cell) and cell not in taken:
            return cell, dx, dy


def _intercept(rng: random.Random, taken: list[tuple[int, int]]) -> tuple[tuple[int, int], dict]:
    """Точка встречи: метка учебной цели, её сдвиг за такт и число тактов N = 3–5."""
    while True:
        tx, ty = rng.randrange(NAV_COLS), rng.randrange(NAV_ROWS)
        dx, dy = rng.randint(-2, 2), rng.randint(-2, 2)
        n = rng.randint(3, 5)
        cell = (tx + n * dx, ty + n * dy)
        if (dx or dy) and _inside(*cell) and cell not in taken and (tx, ty) not in taken:
            return cell, {'x': tx, 'y': ty, 'dx': dx, 'dy': dy, 'n': n}


def _midpoint_pair(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """У клеток `a` и `b` есть середина-клетка, отличная от обеих: одна чётность и не меньше 4 шагов."""
    return (a[0] - b[0]) % 2 == 0 and (a[1] - b[1]) % 2 == 0 and abs(a[0] - b[0]) + abs(a[1] - b[1]) >= 4


def _ticks(n: int) -> str:
    """Слово «такт» в нужной форме после числа: 1 такт, 3 такта, 5 тактов."""
    if n % 10 == 1 and n % 100 != 11:
        return 'такт'
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return 'такта'
    return 'тактов'


def gen_nav(seed: int, level: int, stage_no: int = 1, extra: bool = False) -> dict:
    """Задача «Маяки». Ответ — клетки маяков по порядку, затем выход (см. `nav_expected`).

    Повышенная ступень (`extra`): на 50% маяк 3 «молчит» и стоит посередине между маяками
    карточек 1 и 2, выход — смещением от него; на 75% карточек две, выход — посередине между ними.
    """
    rng = random.Random(seed)
    t = tier(level)
    short = t == 3
    extra = _extra_on(level, stage_no, extra)
    silent = t <= 1 and stage_no >= 2
    # Звёзды-маяки входят в общее число звёзд поля.
    background = NAV_STARS[t] - ((2 if silent else 3) if t <= 1 else 0)
    while True:
        stars = [(round(rng.uniform(0.1, NAV_COLS - 0.1), 2), round(rng.uniform(0.1, NAV_ROWS - 0.1), 2))
                 for _ in range(background)]
        beacons: list[tuple[int, int]] = []
        beacon_text: list[str] = []
        highlight: list[list[float]] = []
        cards: list[dict] = []
        if t <= 1:
            beacons = _beacon_cells(rng, silent)
            for n, (c, r) in enumerate(beacons):
                if silent and n == 1:
                    beacon_text.append('посередине между маяком 1 и маяком 3')
                    continue
                star = _star_in_cell(rng, c, r)
                stars.append(star)
                if t == 0:
                    highlight.append(list(star))
                beacon_text.append(cell_label(c, r))
        else:
            # Карточки созвездий: звезда-маяк ясно внутри своей клетки, рисунок однозначен.
            wanted = 1 if short else 2
            if short and stage_no >= 3:
                wanted = 0
            if extra:
                wanted = 2
            candidates = [n for n, (x, y) in enumerate(stars) if 0.2 <= x % 1 <= 0.8 and 0.2 <= y % 1 <= 0.8]
            rng.shuffle(candidates)
            near = [_neighbours(stars, n) for n in range(len(stars))] if wanted else []
            radii = [tuple(math.hypot(dx, dy) for dx, dy in pattern) for pattern in near]
            for n in candidates:
                if len(cards) == wanted:
                    break
                cell = (int(stars[n][0]), int(stars[n][1]))
                pattern = near[n]
                if cell in beacons or max(math.hypot(dx, dy) for dx, dy in pattern) > 2.5:
                    continue
                if extra and beacons and not _midpoint_pair(beacons[0], cell):
                    continue
                if not _lookalike_free(near, radii, n) or not _pattern_unique(stars, n, pattern):
                    continue
                rot = rng.choice(NAV_ROTATIONS) if stage_no >= 2 else 0
                beacons.append(cell)
                cards.append({'rot': rot, 'points': [[round(a, 2), round(b, 2)]
                                                     for a, b in (_rotate(dx, dy, rot) for dx, dy in pattern)]})
            if len(cards) < wanted:
                continue

        target = None
        exit_text = ''
        anchors: list[tuple[int, int]] = []
        if stage_no >= 3:
            exit_cell, target = _intercept(rng, beacons)
            exit_text = f'Выйти в точку встречи с учебной целью через {target["n"]} {_ticks(target["n"])}.'
        elif extra:
            (c1, r1), (c2, r2) = beacons
            middle = ((c1 + c2) // 2, (r1 + r2) // 2)
            if short:
                anchors = list(beacons)
                exit_cell = middle
                exit_text = 'Точка выхода — посередине между маяками карточек 1 и 2.'
            else:
                beacons.append(middle)
                exit_cell, dx, dy = _offset_exit(rng, middle, beacons)
                exit_text = (f'Маяк 3 молчит: он посередине между маяками 1 и 2. '
                             f'Точка выхода: от маяка 3 — {offset_text(dx, dy)}.')
        elif short:
            exit_cell = beacons[0]
            exit_text = 'Точка выхода находится в клетке найденного маяка.'
        elif t == 0:
            exit_cell = rng.choice([(c, r) for c in range(NAV_COLS) for r in range(NAV_ROWS)
                                    if (c, r) not in beacons])
            exit_text = f'Точка выхода: {cell_label(*exit_cell)}.'
        else:
            base = len(beacons)
            exit_cell, dx, dy = _offset_exit(rng, beacons[-1], beacons)
            exit_text = f'Точка выхода: от маяка {base} — {offset_text(dx, dy)}.'
        break

    clicks = [] if short else [cell_label(c, r) for c, r in beacons]
    task = {
        'kind': 'nav',
        'seed': seed,
        'short': short,
        'beacons': clicks,
        'beacon_text': beacon_text,
        'exit': cell_label(*exit_cell),
        'exit_text': exit_text,
        'stars': [list(s) for s in stars],
        'highlight': highlight,
        'cards': cards,
        'target': target,
    }
    if extra:
        task.update({
            'extra': True,
            # Клетки маяков карточек на 75%: для проверки и журнала, в HTML не выводятся.
            'anchors': [cell_label(c, r) for c, r in anchors],
            'extra_text': ('На карточках два маяка. Точка выхода ровно посередине между ними. '
                           'Найдите оба маяка и отсчитайте середину по столбцам и по строкам.' if short else
                           'Третий маяк молчит: его клетка — ровно посередине между маяками 1 и 2 '
                           '(по столбцам и по строкам). Нажмите её третьей, затем точку выхода.'),
        })
    return task


def nav_expected(task: dict) -> list[str]:
    """Верная последовательность кликов: маяки по порядку, затем выход."""
    return list(task['beacons']) + [task['exit']]


def parse_nav_answer(raw: str) -> list[str]:
    return [part.strip().upper() for part in (raw or '').split(',') if part.strip()]


def check_nav(task: dict, answer: list[str] | str) -> bool:
    if isinstance(answer, str):
        answer = parse_nav_answer(answer)
    return list(answer) == nav_expected(task)


# --- Модель 2. Движение, «Строй» --------------------------------------------
#
# Физика шарика на планке детерминирована: фиксированный шаг 1/30 с, дрейф от
# генератора mulberry32 из зерна задачи, толчки и сбой тяги заранее записаны в
# задаче. Та же физика повторена в `templates/ls/_move_physics.js`; операции и их
# порядок совпадают строка в строку, поэтому клиент и сервер получают одинаковые
# числа. Клиент присылает запись нажатий по шагам, сервер прогоняет её сам и решает,
# удержан ли шарик. Положение шарика x — от −1 до 1.

MOVE_FPS = 30
MOVE_TOLERANCE = 1.5          # допуск на расхождение часов клиента и сервера, секунды
MOVE_PHYSICS = {
    'gravity': 1.2,           # ускорение от наклона планки
    'drift_step': 3.0,        # случайное блуждание дрейфа
    'tilt_rate': 2.2,         # скорость наклона от кнопки
    'tilt_return': 0.8,       # возврат планки без кнопки
    'damp': 1.0,              # затухание скорости
}
# Ступень синхронизации: окно, дрейф, толчки и их сила (мгновенная добавка к скорости), движение
# окна, сколько держать. На 50% толчок без предупреждения слабее (0,25): при 0,3 игрок с реакцией
# 0,27 с проваливал на толчках треть задач. На 25% толчок предупреждён, на 75% задача вдвое короче —
# там прежние 0,3 дают столько же провалов, сколько 0,25 на 50%.
MOVE_TABLE = {
    0: {'half': 0.25, 'drift_max': 0.3, 'pushes': False, 'push': 0.3, 'warn': False, 'moving': False, 'need': 20},
    1: {'half': 0.22, 'drift_max': 0.4, 'pushes': True, 'push': 0.3, 'warn': True, 'moving': False, 'need': 25},
    2: {'half': 0.22, 'drift_max': 0.45, 'pushes': True, 'push': 0.25, 'warn': False, 'moving': True, 'need': 30},
    3: {'half': 0.22, 'drift_max': 0.45, 'pushes': True, 'push': 0.3, 'warn': False, 'moving': True, 'need': 15},
}
MOVE_AMPLITUDE = 0.3              # размах движения окна («держать дистанцию до ведущего»)
MOVE_PERIOD = (10, 14)            # период движения окна, секунды
MOVE_PUSH_GAP = {1: (8, 10), 2: (6, 10), 3: (6, 10)}   # между толчками, секунды
MOVE_GLITCH_SECONDS = 2.5         # «Сбои»: длительность сбоя тяги
MOVE_GLITCH_DELAY = 9             # запаздывание управления, шаги (0,3 с)
MOVE_GLITCH_TYPES = ('invert', 'delay')
MOVE_GLITCH_TITLES = {'invert': 'инверсия', 'delay': 'запаздывание'}
# Знакомый игроку сбой (уже был в одной из его задач) называется на экране по имени.
MOVE_GLITCH_TEXTS = {'invert': 'кнопки действуют наоборот', 'delay': 'кнопки срабатывают на 0,3 с позже'}
MOVE_NARROW = 10                  # «Готовность»: последние секунды плотного строя
MOVE_NARROW_HALF = {2: 0.15, 3: 0.17}
MOVE_BLIND_SECONDS = 2            # повышенная ступень: метки ведущего пропадают на столько секунд
MOVE_BLIND_FROM = 4               # не раньше этой секунды и не позже чем за 2 с до конца
MOVE_RECORD = re.compile(r'([LRN])(\d{1,5})')
MASK32 = 0xFFFFFFFF


def _imul(a: int, b: int) -> int:
    return (a * b) & MASK32


class Mulberry32:
    """Генератор псевдослучайных чисел mulberry32, как в JS: вызов даёт число в [0, 1)."""

    def __init__(self, seed: int):
        self.state = seed & MASK32

    def __call__(self) -> float:
        self.state = (self.state + 0x6D2B79F5) & MASK32
        a = self.state
        t = _imul(a ^ (a >> 15), a | 1)
        t = ((t + _imul(t ^ (t >> 7), t | 61)) & MASK32) ^ t
        return ((t ^ (t >> 14)) & MASK32) / 4294967296


def _blind_slot(rng: random.Random, need: int, pushes: list[list[int]], glitch: dict | None):
    """Участок «потери ведущего»: начало в шагах и толчки, которые остаются.

    Участок не пересекается со сбоем тяги (с запасом в секунду) и, если можно, с толчками
    (с запасом в полсекунды); если без толчка места нет, толчок внутри участка убирается:
    два новых события сразу не выдержать.
    """
    steps = MOVE_BLIND_SECONDS * MOVE_FPS
    half = MOVE_FPS // 2
    slots = range(MOVE_BLIND_FROM * MOVE_FPS, (need - 2) * MOVE_FPS - steps + 1, half)
    if glitch:
        busy = (glitch['start'] - MOVE_FPS, glitch['start'] + glitch['steps'] + MOVE_FPS)
        slots = [s for s in slots if s + steps <= busy[0] or s >= busy[1]]
    quiet = [s for s in slots if all(not s - half <= at <= s + steps + half for at, _ in pushes)]
    start = rng.choice(quiet or list(slots))
    kept = [push for push in pushes if not start - half <= push[0] <= start + steps + half]
    return start, kept


def gen_move(seed: int, level: int, stage_no: int = 1, now: float = 0.0, hall: int = 0,
             extra: bool = False, glitches_seen=()) -> dict:
    """Задача «Строй»: окно, дрейф, толчки и сбой тяги по ступени и этапу.

    Всё случайное, кроме дрейфа, записано в задаче (шаги толчков и сбоя), дрейф
    берётся из mulberry32(seed) по шагам. `hall` — зерно зала: тип сбоя тяги общий
    для всех в пятнадцатиминутном окне.

    Повышенная ступень (`extra`): посреди задачи метки ведущего мигают секунду и пропадают
    на 2 с (`physics.blind`), окно продолжает двигаться как прежде. Физика и проверка те же:
    сервер, как и раньше, требует, чтобы шарик весь срок был в окне.

    `glitches_seen` — типы сбоя тяги, которые уже были в задачах этого игрока (`summary['glitch']` его
    попыток по «Строю»). Если сбой этой задачи среди них, он назван по имени (`glitch_title`,
    `glitch_text`); физика и розыгрыши от этого не меняются.
    """
    rng = random.Random(seed)
    extra = _extra_on(level, stage_no, extra)
    t = tier(level)
    row = MOVE_TABLE[t]
    need = row['need']
    glitch = None
    if stage_no >= 2:
        start = rng.uniform(8, max(8, need - 5))
        glitch = {'start': int(start * MOVE_FPS), 'steps': int(MOVE_GLITCH_SECONDS * MOVE_FPS),
                  'type': MOVE_GLITCH_TYPES[hall % len(MOVE_GLITCH_TYPES)]}
    pushes = []
    if row['pushes']:
        lo, hi = MOVE_PUSH_GAP[t]
        at = rng.uniform(3, 5)
        while at < need - 1:
            step = int(at * MOVE_FPS)
            # Во время сбоя тяги и секунду после него толчков нет: два события сразу не выдержать.
            if not glitch or not glitch['start'] - MOVE_FPS <= step <= glitch['start'] + glitch['steps'] + MOVE_FPS:
                pushes.append([step, rng.choice((-1, 1))])
            at += rng.uniform(lo, hi)
    task = {
        'kind': 'move',
        'seed': seed,
        'short': t == 3,
        'seconds': need,
        'issued_at': now,
        'physics': {
            **MOVE_PHYSICS,
            'fps': MOVE_FPS,
            'seed': seed & MASK32,
            'steps': need * MOVE_FPS,
            'half': row['half'],
            'drift_max': row['drift_max'],
            'push': row['push'],
            'drift0': round(rng.choice((-1, 1)) * rng.uniform(0.08, 0.2), 3),
            'amplitude': MOVE_AMPLITUDE if row['moving'] else 0.0,
            'period': rng.randint(*MOVE_PERIOD) if row['moving'] else 1,
            'pushes': pushes,
            'warn': MOVE_FPS if row['warn'] else 0,
            'glitch': glitch,
            'narrow': MOVE_NARROW_HALF[3 if t == 3 else 2] if stage_no >= 3 else 0.0,
            'narrow_seconds': MOVE_NARROW,
        },
    }
    if glitch and glitch['type'] in set(glitches_seen):
        task['glitch_title'] = MOVE_GLITCH_TITLES[glitch['type']]
        task['glitch_text'] = MOVE_GLITCH_TEXTS[glitch['type']]
    if extra:
        # Участок выбирается после всех прежних розыгрышей: окно, дрейф и сбой те же, что без флага.
        start, kept = _blind_slot(rng, need, pushes, glitch)
        task['physics']['pushes'] = kept
        task['physics']['blind'] = {'start': start, 'steps': MOVE_BLIND_SECONDS * MOVE_FPS}
        task.update({
            'extra': True,
            'extra_text': (f'Ведущий пропадёт с экрана на {MOVE_BLIND_SECONDS} с: красные метки мигнут '
                           f'и исчезнут. Окно движется дальше так же плавно — ведите шарик туда, '
                           f'куда оно шло. Выход из окна и в это время — провал.'),
        })
    return task


def move_window(p: dict, n: int) -> tuple[float, float]:
    """Центр и полуширина окна после шага `n` (с нуля)."""
    t = (n + 1) / p['fps']
    center = 0.0
    if p['amplitude']:
        phase = t / p['period']
        phase = phase - math.floor(phase)
        if phase < 0.5:
            q = phase * 2
            center = p['amplitude'] * (4 * q * (1 - q))
        else:
            q = (phase - 0.5) * 2
            center = p['amplitude'] * (-4 * q * (1 - q))
    half = p['half']
    if p['narrow']:
        start = p['steps'] / p['fps'] - p['narrow_seconds']
        if t > start:
            half = p['half'] + (p['narrow'] - p['half']) * ((t - start) / p['narrow_seconds'])
    return center, half


class MoveSim:
    """Пошаговая физика «Строя». Шаг `step(u)` принимает ввод игрока (−1, 0, 1) и
    возвращает True, если шарик после шага в окне. Порядок операций повторён в JS."""

    def __init__(self, p: dict):
        self.p = p
        self.rand = Mulberry32(p['seed'])
        self.dt = 1 / p['fps']
        self.pushes = {step: direction for step, direction in p['pushes']}
        self.history: list[int] = []
        self.n = 0
        self.x = 0.0
        self.v = 0.0
        self.angle = 0.0
        self.drift = p['drift0']

    def copy(self) -> 'MoveSim':
        """Независимая копия состояния (нужна для проверки, что задача проходима)."""
        twin = copy.copy(self)
        twin.rand = copy.copy(self.rand)
        twin.history = list(self.history)
        return twin

    def step(self, u: int) -> bool:
        p, dt, n = self.p, self.dt, self.n
        self.history.append(u)
        drift = self.drift + (self.rand() - 0.5) * p['drift_step'] * dt
        if drift > p['drift_max']:
            drift = p['drift_max']
        if drift < -p['drift_max']:
            drift = -p['drift_max']
        self.drift = drift
        glitch = p['glitch']
        if glitch and glitch['start'] <= n < glitch['start'] + glitch['steps']:
            if glitch['type'] == 'invert':
                u = -u
            else:
                u = self.history[n - MOVE_GLITCH_DELAY] if n >= MOVE_GLITCH_DELAY else 0
        angle = self.angle
        if u != 0:
            angle = angle + u * p['tilt_rate'] * dt
        else:
            angle = angle - angle * p['tilt_return'] * dt
        if angle > 1:
            angle = 1.0
        if angle < -1:
            angle = -1.0
        self.angle = angle
        v = self.v
        if n in self.pushes:
            v = v + self.pushes[n] * p['push']
        v = v + (angle * p['gravity'] + drift) * dt
        v = v - v * p['damp'] * dt
        self.v = v
        self.x = self.x + v * dt
        center, half = move_window(p, n)
        self.n = n + 1
        return abs(self.x - center) <= half


def simulate_move(p: dict, inputs: list[int]) -> dict:
    """Прогон физики по записи ввода (−1 влево, 0, 1 вправо на каждом шаге).

    Останавливается, когда шарик вышел из окна или когда записан весь срок.
    Возвращает {'ok', 'steps', 'x'}: удержан ли весь срок, сколько шагов прожито,
    последнее положение (для сверки с JS).
    """
    sim = MoveSim(p)
    steps = min(len(inputs), p['steps'])
    for n in range(steps):
        if not sim.step(inputs[n]):
            return {'ok': False, 'steps': n + 1, 'x': sim.x}
    return {'ok': steps >= p['steps'], 'steps': steps, 'x': sim.x}


def parse_move_record(raw: str, limit: int) -> list[int] | None:
    """Запись нажатий «L12N30R5» (буква и число повторов) в список −1/0/1; None, если запись битая."""
    raw = (raw or '').strip()
    pos = 0
    inputs: list[int] = []
    for match in MOVE_RECORD.finditer(raw):
        if match.start() != pos:
            return None
        pos = match.end()
        inputs.extend([{'L': -1, 'N': 0, 'R': 1}[match.group(1)]] * int(match.group(2)))
        if len(inputs) > limit:
            return None
    if pos != len(raw):
        return None
    return inputs


def encode_move_record(inputs: list[int]) -> str:
    """Обратное к `parse_move_record`: сжатие повторов (нужно тестам)."""
    out = []
    for value in inputs:
        letter = {-1: 'L', 0: 'N', 1: 'R'}[value]
        if out and out[-1][0] == letter:
            out[-1][1] += 1
        else:
            out.append([letter, 1])
    return ''.join(f'{letter}{count}' for letter, count in out)


def check_move(task: dict, record: str, now: float) -> bool:
    """Сервер сам прогоняет физику по записи нажатий: шарик весь срок в окне, записан
    весь срок, и с выдачи задачи прошло не меньше этого срока (минус допуск на часы)."""
    p = task['physics']
    inputs = parse_move_record(record, p['steps'] + MOVE_FPS)
    if inputs is None or len(inputs) < p['steps']:
        return False
    if now - task['issued_at'] < task['seconds'] - MOVE_TOLERANCE:
        return False
    return simulate_move(p, inputs)['ok']


# --- Модель 3. Части, «Панель» ----------------------------------------------
#
# Панель растёт вместе с телом: 6 тумблеров на 0%, 8 на 25%, 10 с 50%. На «Готовности»
# подвеска делится на две подвески и фиксатор. Пункт чек-листа — прямой («створка 1:
# открыть»), функциональный («Стабилизация», справочник функций виден только в режиме
# инструкции) или условный («если радиатор выпущен — створка 2: закрыть, иначе открыть»).
# Фантом — пункт про тумблер, которого на панели нет; его надо отметить «Нет на панели».

PARTS_PANELS = {
    0: ('створка 1', 'створка 2', 'створка 3', 'ориентация 1', 'ориентация 2', 'радиатор'),
    1: ('створка 1', 'створка 2', 'створка 3', 'ориентация 1', 'ориентация 2', 'ориентация 3',
        'радиатор', 'подвеска'),
    2: ('створка 1', 'створка 2', 'створка 3', 'ориентация 1', 'ориентация 2', 'ориентация 3',
        'радиатор', 'подвеска', 'шасси', 'двигатель'),
}
SUSPENSION_SPLIT = ('подвеска 1', 'подвеска 2', 'фиксатор подвесок')
# Тумблеры, которых нет ни на одной панели: общий для зала фантом выбирается из них.
PHANTOM_SWITCHES = ('створка 4', 'ориентация 4', 'двигатель 2', 'радиатор 2', 'створка 5')
# Слова тумблера: (действие «вкл», действие «выкл», состояние «вкл», состояние «выкл»).
SWITCH_WORDS = {
    'створка': ('открыть', 'закрыть', 'открыта', 'закрыта'),
    'ориентация': ('включить', 'выключить', 'включена', 'выключена'),
    'радиатор': ('выпустить', 'убрать', 'выпущен', 'убран'),
    'подвеска': ('выпустить', 'убрать', 'выпущена', 'убрана'),
    'шасси': ('выпустить', 'убрать', 'выпущено', 'убрано'),
    'двигатель': ('включить', 'выключить', 'включён', 'выключен'),
    'фиксатор подвесок': ('поставить', 'снять', 'стоит', 'снят'),
}
PARTS_FUNCTIONS = (
    ('Закрыть левый борт', (('створка 1', False), ('створка 2', False))),
    ('Сброс тепла', (('радиатор', True),)),
    ('Стабилизация', (('ориентация 1', True), ('ориентация 2', True))),
    ('Разворот', (('ориентация 3', True), ('ориентация 1', False))),
    ('Походное положение', (('шасси', False), ('подвеска', False))),
)
# Ступень: (пунктов, функциональных, условных).
PARTS_LAYOUT = {0: (3, 0, 0), 1: (4, 1, 0), 2: (5, 2, 1), 3: (3, 1, 0)}
PHANTOM_CHANCE = {1: 0.0, 2: 0.5, 3: 0.7}   # по этапу, начиная с 25%
FLIP_DELAY = (6, 12)                        # «Готовность»: самопроизвольное переключение, секунды
# Повышенная ступень: групповой пункт «все створки, кроме створки 2: закрыть». Вид тумблера →
# (во множественном числе, в родительном падеже единственного).
PARTS_GROUPS = {'створка': ('створки', 'створки'), 'ориентация': ('ориентации', 'ориентации')}


def _kind(name: str) -> str:
    """Вид тумблера по имени: «створка 2» → «створка»."""
    head, _, tail = name.rpartition(' ')
    return head if tail.isdigit() else name


def switch_words(name: str) -> tuple[str, str, str, str]:
    return SWITCH_WORDS[_kind(name)]


def _verb_for(name: str, value: bool) -> str:
    words = switch_words(name)
    return words[0] if value else words[1]


def _state_word(name: str, value: bool) -> str:
    words = switch_words(name)
    return words[2] if value else words[3]


def parts_panel(level: int, stage_no: int = 1) -> tuple[str, ...]:
    """Тумблеры на панели по ступени синхронизации; на «Готовности» подвеска делится на три."""
    panel = PARTS_PANELS[min(tier(level), 2)]
    if stage_no >= 3 and 'подвеска' in panel:
        index = panel.index('подвеска')
        panel = panel[:index] + SUSPENSION_SPLIT + panel[index + 1:]
    return panel


def function_text(name: str) -> str:
    """Строка справочника функций: «Стабилизация — ориентация 1: включить, ориентация 2: включить»."""
    sets = dict(PARTS_FUNCTIONS)[name]
    return f'{name} — ' + ', '.join(f'{switch}: {_verb_for(switch, value)}' for switch, value in sets)


def _group_item(rng: random.Random, switches: list[str]) -> dict:
    """Групповой пункт повышенной ступени: все тумблеры одного вида, кроме одного, в одно положение.

    Исключённый тумблер (`keep`) должен остаться как был; в начале он стоит не так, как велит
    пункт, поэтому «махнуть всю группу» — ошибка.
    """
    kinds = sorted(k for k in PARTS_GROUPS if sum(_kind(s) == k for s in switches) >= 3)
    kind = rng.choice(kinds)
    members = [i for i, s in enumerate(switches) if _kind(s) == kind]
    keep = rng.choice(members)
    value = rng.random() < 0.5
    plural, genitive = PARTS_GROUPS[kind]
    number = switches[keep].rpartition(' ')[2]
    return {
        'type': 'group',
        'label': f'все {plural}, кроме {genitive} {number}: {_verb_for(switches[keep], value)}',
        'sets': [[i, value] for i in members if i != keep],
        'phantom': False,
        'keep': keep,
    }


def gen_parts(seed: int, level: int, stage_no: int = 1, hall: int = 0, extra: bool = False) -> dict:
    """Задача «Панель»: начальное положение тумблеров и чек-лист.

    Пункт чек-листа — словарь {label, sets, phantom}: `sets` — список пар
    [номер тумблера, нужное положение]. У фантома `sets` пуст. Наборы тумблеров
    разных пунктов не пересекаются. `hall` — зерно зала: имя фантома общее для всех
    в пятнадцатиминутном окне.

    Повышенная ступень (`extra`): один прямой пункт заменён групповым с исключением
    («все створки, кроме створки 2: закрыть»); исключённый тумблер (`keep`) стоит наоборот и
    должен остаться как был.
    """
    rng = random.Random(seed)
    t = tier(level)
    short = t == 3
    extra = _extra_on(level, stage_no, extra)
    switches = list(parts_panel(level, stage_no))
    index = {name: i for i, name in enumerate(switches)}
    initial = [rng.random() < 0.5 for _ in switches]
    count, functional, conditional = PARTS_LAYOUT[t]

    phantom = t >= 1 and rng.random() < PHANTOM_CHANCE[stage_no]
    used: set[int] = set()
    items: list[dict] = []
    if extra:
        group = _group_item(rng, switches)
        used.update(s for s, _ in group['sets'])
        used.add(group['keep'])
        items.append(group)

    funcs = [(name, sets) for name, sets in PARTS_FUNCTIONS if all(s in index for s, _ in sets)]
    rng.shuffle(funcs)
    for name, sets in funcs:
        if sum(1 for i in items if i['type'] == 'function') >= functional:
            break
        ids = [index[s] for s, _ in sets]
        if used & set(ids):
            continue
        used.update(ids)
        items.append({'type': 'function', 'label': name,
                      'sets': [[index[s], value] for s, value in sets], 'phantom': False})

    for _ in range(conditional):
        free = [i for i in range(len(switches)) if i not in used]
        cond, target = rng.sample(free, 2)
        used.update((cond, target))
        cond_value = rng.random() < 0.5
        if_true = rng.random() < 0.5
        expected = if_true if initial[cond] == cond_value else not if_true
        cname, tname = switches[cond], switches[target]
        items.append({
            'type': 'condition',
            'label': (f'если {cname} {_state_word(cname, cond_value)} — {tname}: '
                      f'{_verb_for(tname, if_true)}, иначе {_verb_for(tname, not if_true)}'),
            'sets': [[target, expected]], 'phantom': False, 'cond': cond,
        })

    # Групповой пункт повышенной ступени занимает место одного прямого.
    direct = count - len(items) - (1 if phantom else 0)
    if stage_no >= 3 and 'фиксатор подвесок' in index and direct > 0:
        # «Готовность»: в чек-листе появляются подвески и фиксатор.
        name, value = rng.choice((('фиксатор подвесок', False), ('подвеска 1', True), ('подвеска 2', True)))
        if index[name] not in used:
            used.add(index[name])
            items.append({'type': 'direct', 'label': '', 'sets': [[index[name], value]], 'phantom': False})
            direct -= 1
    free = [i for i in range(len(switches)) if i not in used]
    for i in rng.sample(free, direct):
        used.add(i)
        items.append({'type': 'direct', 'label': '', 'sets': [[i, None]], 'phantom': False})
    rng.shuffle(items)

    # Начальные положения: каждый реальный пункт требует действия; в сокращённом
    # режиме половина реальных пунктов уже выполнена.
    already = len(items) // 2 if short else 0
    for n, item in enumerate(items):
        done = n < already
        for pair in item['sets']:
            switch, value = pair
            if item['type'] == 'condition':
                if done:
                    initial[switch] = value
                elif initial[switch] == value:
                    # Условный пункт должен требовать действия: меняем условие, а не цель.
                    cond = item['cond']
                    initial[cond] = not initial[cond]
                    pair[1] = not value
                continue
            if value is None:
                value = initial[switch] if done else not initial[switch]
                pair[1] = value
            else:
                initial[switch] = value if done else not value
        if item['type'] == 'group':
            initial[item['keep']] = not item['sets'][0][1]
        if item['type'] == 'direct':
            switch, value = item['sets'][0]
            item['label'] = f'{switches[switch]}: {_verb_for(switches[switch], value)}'

    if phantom:
        name = PHANTOM_SWITCHES[hall % len(PHANTOM_SWITCHES)]
        value = rng.random() < 0.5
        items.insert(rng.randrange(len(items) + 1), {
            'type': 'phantom', 'label': f'{name}: {_verb_for(name, value)}', 'sets': [], 'phantom': True,
        })

    flip = None
    if stage_no >= 3:
        free = [i for i in range(len(switches)) if i not in used]
        if free:
            flip = {'switch': rng.choice(free), 'delay': rng.randint(*FLIP_DELAY)}
    task = {
        'kind': 'parts',
        'seed': seed,
        'short': short,
        'switches': switches,
        'initial': initial,
        'items': items,
        'phantom': phantom,
        'marks': stage_no >= 2 and t >= 1,
        'reference': [function_text(name) for name, _ in PARTS_FUNCTIONS
                      if all(s in index for s, _ in dict(PARTS_FUNCTIONS)[name])] if t <= 1 else [],
        # Справочник убран с 50%, но функции, тумблеров которых на панели 25% не было («Походное
        # положение»: шасси появляется только на 50%), игрок ещё ни разу не видел — их на 50% показываем.
        'new_functions': [function_text(name) for name, sets in PARTS_FUNCTIONS
                          if all(s in index for s, _ in sets)
                          and not all(s in PARTS_PANELS[1] for s, _ in sets)] if t == 2 else [],
        'flip': flip,
    }
    if extra:
        task.update({
            'extra': True,
            'extra_text': ('В чек-листе есть общий пункт, например «все створки, кроме створки 2: закрыть». '
                           'Выставьте так все тумблеры этого вида, а названный после «кроме» '
                           'оставьте как есть. Он стоит в противоположном положении.'),
        })
    return task


def parts_target(task: dict) -> list[bool]:
    """Положения, которые должны быть у тумблеров после выполнения чек-листа."""
    state = list(task['initial'])
    for item in task['items']:
        for switch, value in item['sets']:
            state[switch] = value
    return state


def phantom_items(task: dict) -> set[int]:
    return {n for n, item in enumerate(task['items']) if item['phantom']}


def check_parts(task: dict, state: list[bool], marked: set[int] | None = None) -> bool:
    """Все пункты выполнены, остальные тумблеры стоят как в начале, и отмечены «Нет на
    панели» ровно фантомные пункты (реальный пункт отмечать нельзя)."""
    if len(state) != len(task['switches']):
        return False
    if [bool(v) for v in state] != parts_target(task):
        return False
    return set(marked or ()) == phantom_items(task)


def parse_parts_answer(raw: str, size: int) -> list[bool] | None:
    """Положения тумблеров — строка из `size` символов 0/1."""
    raw = (raw or '').strip()
    if len(raw) != size or set(raw) - {'0', '1'}:
        return None
    return [ch == '1' for ch in raw]


def parse_marked(raw: str) -> set[int]:
    """Номера пунктов, отмеченных «Нет на панели»: «0,3»."""
    return {int(part) for part in (raw or '').replace(' ', ',').split(',') if part.strip().isdigit()}


# --- Модель 4. Восприятие, «Давление» ---------------------------------------
#
# «Учебное наблюдение». На поле 8 × 11 скрыта масса. Звезда на расстоянии d от неё
# видна на расстоянии d' = (d + √(d² + 4R²)) / 2 — упрощённое линзирование: вокруг массы
# пустота радиусом R. По этой формуле звёзды у края пустоты не гуще, а реже, поэтому
# кольцо делается яркостью, как при настоящем линзировании: звезда с усилением
# μ = 1 / (1 − (R/d')⁴) рисуется крупнее. Игрок нажимает точку, где масса.
# Положение массы есть только в задаче на сервере, в HTML — лишь смещённые звёзды.

SENSE_TABLE = {
    0: {'radius': 1.2, 'false': 0, 'glow': 1.0, 'flash': 0},
    1: {'radius': 1.0, 'false': 0, 'glow': 0.45, 'flash': 0},
    2: {'radius': 0.8, 'false': 1, 'glow': 0.0, 'flash': 0},
    3: {'radius': 0.8, 'false': 1, 'glow': 0.0, 'flash': 4},
}
SENSE_STARS = (120, 160)
SENSE_HIT = 0.7               # успех: нажатие не дальше этого от центра массы, клетки
SENSE_HIT_MOVING = 1.0        # «Готовность»: для движущейся массы (ошибка прогноза втрое больше ошибки глаза)
SENSE_EDGE = 1.5              # масса не ближе этого к краю поля
SENSE_APART = 4.0             # две массы и ложная пустота не ближе этого друг к другу
SENSE_FRAME_MS = 1200         # «Готовность»: два кадра движущейся массы
SENSE_AHEAD = 2               # нажать, где масса будет через столько тактов после второго кадра
SENSE_PAIR = (2.4, 3.0)       # повышенная ступень: расстояние между массами близкой пары, клетки


SENSE_GLOW_MAX = 2.4          # предел увеличения звезды на кольце
# Кольцо должно быть видно всегда: по формуле линзы яркие звёзды края — изображения звёзд, стоявших
# почти за самой массой, а при R = 0,8 и 120–160 звёздах на поле таких в среднем меньше одной, и
# пустота без кольца ничем не отличалась от ложной. Поэтому за каждой массой (в каждом кадре) на
# небе гарантированно стоят звёзды, чьи изображения на кольце крупнее обычных.
SENSE_RING_MIN = 3            # ярких звёзд на кольце каждой массы, не меньше
SENSE_RING_BRIGHT = 1.6       # «яркая»: нарисована в 1,6 раза крупнее обычной и больше
SENSE_RING_DEPTH = 0.3        # добавленная звезда стоит не дальше 0,3 R от массы: на кольце она ≈ 1,8


def _lens(stars: list[tuple[float, float, float]], mass: tuple[float, float],
          radius: float) -> list[tuple[float, float, float]]:
    """Сдвинуть звёзды от массы: d' = (d + √(d² + 4R²)) / 2; третье число — во сколько раз
    крупнее рисовать звезду (μ^0,75, не больше SENSE_GLOW_MAX)."""
    mx, my = mass
    out = []
    for x, y, size in stars:
        dx, dy = x - mx, y - my
        d = math.hypot(dx, dy)
        if d < 1e-9:
            dx, dy, d = 1e-3, 0.0, 1e-3
        seen = (d + math.sqrt(d * d + 4 * radius * radius)) / 2
        gain = 1 / max(1e-6, 1 - (radius / seen) ** 4)
        out.append((mx + dx * seen / d, my + dy * seen / d, min(SENSE_GLOW_MAX, size * gain ** 0.75)))
    return out


def _ring_count(stars: list[list[float]], centre: tuple[float, float], radius: float) -> int:
    """Сколько ярких звёзд на кольце вокруг `centre` (не дальше 1,5 R)."""
    cx, cy = centre
    return sum(1 for x, y, size in stars if size >= SENSE_RING_BRIGHT and math.hypot(x - cx, y - cy) <= 1.5 * radius)


def _on_field(points: list[tuple[float, float, float]]) -> list[list[float]]:
    return [[round(x, 2), round(y, 2), round(size, 2)] for x, y, size in points
            if 0 <= x <= NAV_COLS and 0 <= y <= NAV_ROWS]


def _mass_point(rng: random.Random, avoid: list[tuple[float, float]]) -> tuple[float, float]:
    """Точка не ближе SENSE_APART к уже выбранным; если места нет, требование понемногу слабеет."""
    attempt = 0
    while True:
        point = (round(rng.uniform(SENSE_EDGE, NAV_COLS - SENSE_EDGE), 2),
                 round(rng.uniform(SENSE_EDGE, NAV_ROWS - SENSE_EDGE), 2))
        apart = SENSE_APART * max(0.5, 1 - attempt / 400)
        if all(math.hypot(point[0] - x, point[1] - y) >= apart for x, y in avoid):
            return point
        attempt += 1


def _glow_side(point: tuple[float, float]) -> str:
    """С какой стороны экрана светится край: по преобладающему смещению от центра поля."""
    dx, dy = point[0] - NAV_COLS / 2, (point[1] - NAV_ROWS / 2) * NAV_COLS / NAV_ROWS
    if abs(dx) >= abs(dy):
        return 'left' if dx < 0 else 'right'
    return 'top' if dy < 0 else 'bottom'


def place_text(point: tuple[float, float]) -> str:
    """Положение словами: «Справа внизу», «Слева», «В центре»."""
    h = 'Слева' if point[0] < NAV_COLS / 3 else 'Справа' if point[0] > NAV_COLS * 2 / 3 else ''
    v = 'вверху' if point[1] < NAV_ROWS / 3 else 'внизу' if point[1] > NAV_ROWS * 2 / 3 else ''
    if h and v:
        return f'{h} {v}'
    return h or v.capitalize() or 'В центре'


def _close_pair(rng: random.Random) -> list[tuple[float, float]]:
    """Две массы на расстоянии SENSE_PAIR друг от друга, обе не ближе SENSE_EDGE к краю поля."""
    while True:
        first = _mass_point(rng, [])
        angle = rng.uniform(0, 2 * math.pi)
        distance = rng.uniform(*SENSE_PAIR)
        second = (round(first[0] + distance * math.cos(angle), 2), round(first[1] + distance * math.sin(angle), 2))
        if SENSE_EDGE <= second[0] <= NAV_COLS - SENSE_EDGE and SENSE_EDGE <= second[1] <= NAV_ROWS - SENSE_EDGE:
            return [first, second]


def gen_sense(seed: int, level: int, stage_no: int = 1, extra: bool = False) -> dict:
    """Задача «Давление».

    Ступень: радиус пустоты 1,2 → 1,0 → 0,8; подсказка-свечение края на 0–25%; ложная
    пустота без кольца с 50%; на 75% поле гаснет через 4 с. «Сбои» (0–50%): две массы.
    «Готовность»: масса движется, поле показано двумя кадрами, нажать, где она будет
    через два такта. `targets` — точки, которые нужно нажать.

    Повышенная ступень (`extra`): две массы близко (2,4–3,0 клетки), их пустоты сливаются
    в одно вытянутое кольцо; отметить центр каждой. Ложная пустота и гаснущее поле — как
    на ступени без флага.
    """
    rng = random.Random(seed)
    t = tier(level)
    row = SENSE_TABLE[t]
    radius = row['radius']
    extra = _extra_on(level, stage_no, extra)
    moving = stage_no >= 3
    count = 2 if stage_no == 2 and t <= 2 else 1
    true_stars = [(rng.uniform(0, NAV_COLS), rng.uniform(0, NAV_ROWS), 1.0)
                  for _ in range(rng.randint(*SENSE_STARS))]

    masses: list[tuple[float, float]] = []
    motion = None
    if extra:
        masses = _close_pair(rng)
        targets = list(masses)
    elif moving:
        while True:
            start = _mass_point(rng, [])
            vx = rng.choice((-1, 1)) * round(rng.uniform(0.4, 0.8), 2)
            vy = rng.choice((-1, 1)) * round(rng.uniform(0.4, 0.8), 2)
            second = (start[0] + vx, start[1] + vy)
            target = (round(second[0] + SENSE_AHEAD * vx, 2), round(second[1] + SENSE_AHEAD * vy, 2))
            if all(SENSE_EDGE - 0.5 <= p[0] <= NAV_COLS - SENSE_EDGE + 0.5 and
                   SENSE_EDGE - 0.5 <= p[1] <= NAV_ROWS - SENSE_EDGE + 0.5 for p in (second, target)):
                break
        masses = [start]
        motion = {'second': [round(second[0], 2), round(second[1], 2)], 'velocity': [vx, vy]}
        targets = [target]
    else:
        for _ in range(count):
            masses.append(_mass_point(rng, masses))
        targets = list(masses)

    holes = []
    for _ in range(row['false']):
        holes.append(_mass_point(rng, masses + [tuple(m) for m in ([motion['second']] if motion else [])] + targets))

    def frame(centres: list[tuple[float, float]]) -> list[list[float]]:
        stars = list(true_stars)
        for centre in centres:
            stars = _lens(stars, centre, radius)
        for hx, hy in holes:
            stars = [(x, y, k) for x, y, k in stars if math.hypot(x - hx, y - hy) > radius * 1.05]
        return _on_field(stars)

    shots = [list(masses)] + ([[tuple(motion['second'])]] if motion else [])
    ring = random.Random(zlib.crc32(f'ring:{seed}'.encode()))   # отдельное зерно: остальное поле прежнее
    added: dict[tuple[float, float], int] = {}
    frames = [frame(centres) for centres in shots]
    for _ in range(SENSE_RING_MIN * 4):
        dim = [centre for centres, stars in zip(shots, frames) for centre in centres
               if _ring_count(stars, centre, radius) < SENSE_RING_MIN]
        if not dim:
            break
        cx, cy = dim[0]
        # Добавленные звёзды расходятся по кругу, чтобы кольцо не стало пятном с одной стороны.
        k = added[dim[0]] = added.get(dim[0], 0) + 1
        angle = 2 * math.pi * k / SENSE_RING_MIN + ring.uniform(-0.5, 0.5)
        depth = radius * ring.uniform(0.08, SENSE_RING_DEPTH)
        true_stars.append((cx + depth * math.cos(angle), cy + depth * math.sin(angle), 1.0))
        frames = [frame(centres) for centres in shots]
    task = {
        'kind': 'sense',
        'seed': seed,
        'short': t == 3,
        'radius': radius,
        'targets': [[round(x, 2), round(y, 2)] for x, y in targets],
        'masses': [[round(x, 2), round(y, 2)] for x, y in masses],
        'motion': motion,
        'holes': [list(h) for h in holes],
        'frames': frames,
        'glow': [{'side': _glow_side(m), 'strength': row['glow']} for m in masses] if row['glow'] else [],
        'flash': row['flash'],
        'need': len(targets),
    }
    if extra:
        task.update({
            'extra': True,
            'extra_text': ('Два источника давления стоят рядом. Пустоты вокруг них сливаются в вытянутое '
                           'кольцо в форме восьмёрки. Нажмите в центр каждой половины, всего два нажатия.'
                           + (' Пустота без яркого кольца — ложная.' if row['false'] else '')),
        })
    return task


def parse_points(raw: str, limit: int = 4) -> list[tuple[float, float]] | None:
    """Нажатия «x:y;x:y» в долях клетки; None, если запись битая."""
    points = []
    for part in (raw or '').split(';'):
        if not part.strip():
            continue
        try:
            x, y = (float(v) for v in part.split(':'))
        except ValueError:
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        points.append((x, y))
    return points if len(points) <= limit else None


def sense_hit(task: dict) -> float:
    """Допуск попадания, клетки: 1,0 для движущейся массы, 0,7 для неподвижной."""
    return SENSE_HIT_MOVING if task.get('motion') else SENSE_HIT


def check_sense(task: dict, answer: str | list) -> bool:
    """Каждая масса отмечена ровно одним нажатием не дальше допуска (`sense_hit`), лишних нажатий нет."""
    points = parse_points(answer) if isinstance(answer, str) else answer
    if points is None or len(points) != len(task['targets']):
        return False
    hit = sense_hit(task)
    for tx, ty in task['targets']:
        near = [p for p in points if math.hypot(p[0] - tx, p[1] - ty) <= hit]
        if len(near) != 1:
            return False
    return True


def sense_note(task: dict, success: bool, stage_no: int) -> str:
    """Строка экрана итога: место массы словами («Сбои») или передача координат («Готовность»)."""
    if not success:
        return ''
    if task['motion']:
        return 'Объект без сигнатуры. Координаты переданы в модель «Опознание».'
    if stage_no >= 2:
        return ', '.join(place_text(tuple(t)) if n == 0 else place_text(tuple(t)).lower()
                         for n, t in enumerate(task['targets'])) + '. Корпус знал раньше глаз.'
    return ''


# --- Модель 5. Огонь, «Опознание» -------------------------------------------
#
# Класс цели не печатается: его определяют по силуэту. Соответствие постоянное
# на всю игру; в классах B и C есть гражданский силуэт, в классе A — нет.

SHAPES = ('fighter', 'tug', 'module', 'transport', 'container', 'probe')
SHAPE_TITLES = {
    'fighter': 'истребитель',
    'tug': 'буксир',
    'module': 'станция-модуль',
    'transport': 'транспорт',
    'container': 'контейнер',
    'probe': 'зонд',
}
SHAPE_CLASS = {
    'fighter': 'A', 'tug': 'A',
    'module': 'B', 'transport': 'B',
    'container': 'C', 'probe': 'C',
}
KLASSES = ('A', 'B', 'C')
CIVILIAN_SHAPES = ('transport', 'probe')
MILITARY_SHAPES = tuple(s for s in SHAPES if s not in CIVILIAN_SHAPES)
FIRE_REASONS = ('code', 'klass', 'sector')
FIRE_REASON_TITLES = {'code': 'код', 'klass': 'класс', 'sector': 'сектор', 'range': 'дальность'}
FIRE_RANGES = (30, 40, 50)        # повышенная ступень: «дальность не больше N км»
FIRE_RANGE_SPAN = (10, 80)        # дальность целей, км, шаг 5
ROTATIONS = (0, 90, 180, 270)

FIRE_TARGETS = {0: 4, 1: 6, 2: 6, 3: 1}          # по ступени синхронизации
SECTOR_CHANCE = {0: 0.0, 1: 0.5, 2: 0.8, 3: 0.8}
SILENT_CHANCE = {0: 0.0, 1: 0.2, 2: 0.3, 3: 0.3}  # транспондер молчит
CIVILIAN_MATCH_CHANCE = {1: 0.15, 2: 0.4, 3: 0.6}  # по этапу: подходящая цель — гражданский силуэт
FIRE_VERBS = {1: 'Отметить', 2: 'Захват', 3: 'Пуск'}
FIRE_SHORT_SECONDS = 15                           # сокращённый режим: время на решение
FIRE_READY_SECONDS = {0: 60, 1: 60, 2: 45}        # «Готовность»: таймер полной задачи
FIRE_TIME_TOLERANCE = 3.0                         # запас на сеть и перерисовку, секунды
UNSIGNED_CHANCE = 0.3                             # «Готовность»: доля задач с целью без сигнатуры
CODE_ALPHABET = ''.join(ch for ch in string.ascii_uppercase + string.digits if ch not in '01OI')


def _code(rng: random.Random, avoid: set[str]) -> str:
    while True:
        value = ''.join(rng.choice(CODE_ALPHABET) for _ in range(4))
        if value not in avoid:
            return value


def in_sector(degrees: int, sector: list[int]) -> bool:
    """Попадание вектора в сектор [от, до] по часовой стрелке, градусы 0..359."""
    start, end = sector
    degrees %= 360
    if start <= end:
        return start <= degrees <= end
    return degrees >= start or degrees <= end


def target_klass(target: dict) -> str | None:
    """Класс цели по её силуэту; у цели без сигнатуры класса нет."""
    return SHAPE_CLASS.get(target.get('shape'))


def violations(criteria: dict, target: dict) -> set[str]:
    """Какие признаки «чужого» у цели не сходятся: код, класс, сектор.

    Цель без сигнатуры (силуэта нет) судится только по сектору: «цель без сигнатуры
    в секторе — чужая».
    """
    if target.get('unsigned'):
        if criteria['sector'] and in_sector(target['vector'], criteria['sector']):
            return set()
        return {'sector'}
    bad = set()
    if target['code'] in criteria['listed']:
        bad.add('code')
    if target_klass(target) != criteria['klass']:
        bad.add('klass')
    if criteria['sector'] and not in_sector(target['vector'], criteria['sector']):
        bad.add('sector')
    if criteria.get('range') and target.get('range', 0) > criteria['range']:
        bad.add('range')
    return bad


def target_matches(criteria: dict, target: dict) -> bool:
    """Цель «чужая»: код не из списка, класс по силуэту совпал и (если задан) вектор в секторе."""
    return not violations(criteria, target)


def is_civilian(target: dict) -> bool:
    return target.get('shape') in CIVILIAN_SHAPES


def criteria_text(criteria: dict) -> str:
    parts = [f'код не из списка: {", ".join(criteria["listed"])}', f'класс {criteria["klass"]}']
    if criteria['sector']:
        parts.append(f'вектор в секторе {criteria["sector"][0]}°–{criteria["sector"][1]}°')
    if criteria.get('range'):
        parts.append(f'дальность не больше {criteria["range"]} км')
    return '; '.join(parts)


def _vector(rng: random.Random, sector: list[int] | None, inside: bool) -> int:
    if not sector:
        return rng.randrange(0, 360, 5)
    start, end = sector
    width = (end - start) % 360
    if inside:
        return (start + rng.randint(0, width)) % 360
    return (end + rng.randint(1, 359 - width)) % 360


def _make_target(rng: random.Random, criteria: dict, *, matching: bool, civilian: bool,
                 silent: float, rotate: bool) -> dict:
    """Цель, подходящая под все критерии или нарушающая хотя бы один."""
    listed = criteria['listed']
    sector = criteria['sector']
    limit = criteria.get('range')
    if matching:
        violate: set[str] = set()
    else:
        available = ['code', 'klass'] + (['sector'] if sector else []) + (['range'] if limit else [])
        violate = {name for name in available if rng.random() < 0.5} or {rng.choice(available)}

    if 'code' in violate:
        code = rng.choice(listed)
    elif rng.random() < silent:
        code = None  # транспондер молчит: «нет» не входит в список
    else:
        code = _code(rng, set(listed))
    klass = criteria['klass']
    if 'klass' in violate:
        shape = rng.choice([s for s in SHAPES if SHAPE_CLASS[s] != klass])
    elif matching:
        pool = CIVILIAN_SHAPES if civilian else MILITARY_SHAPES
        shape = rng.choice([s for s in pool if SHAPE_CLASS[s] == klass])
    else:
        shape = rng.choice([s for s in SHAPES if SHAPE_CLASS[s] == klass])
    vector = _vector(rng, sector, 'sector' not in violate)
    rot = rng.choice(ROTATIONS) if rotate else 0
    target = {'shape': shape, 'code': code, 'vector': vector, 'rot': rot}
    if limit:
        lo, hi = FIRE_RANGE_SPAN
        target['range'] = rng.randrange(limit + 5, hi + 1, 5) if 'range' in violate else rng.randrange(lo, limit + 1, 5)
    return target


def gen_fire(seed: int, level: int, stage_no: int = 1, extra: bool = False) -> dict:
    """Задача «Опознание».

    Ступень синхронизации меняет форму: 0% — четыре цели и справочник силуэтов;
    25% — шесть целей, сектор с вероятностью 0,5; 50% — справочник убран, сектор чаще,
    силуэты повёрнуты; 75% — одна цель, подтвердить или отклонить с причиной, 15 с.
    Этап меняет содержание: долю гражданских силуэтов среди подходящих целей, глагол
    кнопки и таймер на «Готовности». Ровно одна цель подходит (в полной форме).

    Повышенная ступень (`extra`): четвёртый признак — дальность. У каждой цели своя
    дальность (10–80 км), критерий «дальность не больше 30/40/50 км»; в сокращённой форме
    появляется причина «Отклонить: дальность».
    """
    rng = random.Random(seed)
    t = tier(level)
    short = t == 3
    extra = _extra_on(level, stage_no, extra)
    listed = [_code(rng, set())]
    listed.append(_code(rng, set(listed)))
    sector = None
    if rng.random() < SECTOR_CHANCE[t]:
        start = rng.randrange(0, 360, 15)
        sector = [start, (start + 120) % 360]
    civilian = rng.random() < CIVILIAN_MATCH_CHANCE[stage_no]
    klass = rng.choice(('B', 'C')) if civilian else rng.choice(KLASSES)
    criteria = {'listed': listed, 'klass': klass, 'sector': sector}
    if extra:
        criteria['range'] = rng.choice(FIRE_RANGES)
    options = {'civilian': civilian, 'silent': SILENT_CHANCE[t], 'rotate': t >= 2}

    if short:
        targets = [_make_target(rng, criteria, matching=rng.random() < 0.5, **options)]
        time_limit = FIRE_SHORT_SECONDS
    else:
        winner = rng.randrange(FIRE_TARGETS[t])
        targets = [_make_target(rng, criteria, matching=(i == winner), **options)
                   for i in range(FIRE_TARGETS[t])]
        time_limit = FIRE_READY_SECONDS[t] if stage_no >= 3 else None
    unsigned_rule = False
    if not short and stage_no >= 3 and sector and rng.random() < UNSIGNED_CHANCE:
        # Цель без сигнатуры: силуэта нет, есть масса и вектор. Чужая, если в секторе.
        n = rng.randrange(len(targets))
        targets[n] = {'shape': None, 'code': None, 'vector': _vector(rng, sector, n == winner), 'rot': 0,
                      'unsigned': True}
        unsigned_rule = True
    task = {
        'kind': 'fire',
        'seed': seed,
        'short': short,
        'reference': t <= 1,
        'verb': FIRE_VERBS[stage_no],
        'time_limit': time_limit,
        'criteria': criteria,
        'targets': targets,
        'unsigned_rule': unsigned_rule,
    }
    if extra:
        task.update({
            'extra': True,
            'extra_text': (f'Новый признак: дальность. Она указана у каждой цели в километрах, рядом с «дальн.». '
                           f'Цель считается чужой, только если дальность не больше {criteria["range"]} км и совпадают '
                           f'все прежние признаки.'
                           + (' Отклоняя по дальности, нажмите «Отклонить: дальность».' if short else '')),
        })
    return task


def fire_expected(task: dict) -> str:
    """Верный ответ: номер цели (с нуля) или confirm/reject для сокращённого режима."""
    matches = [i for i, t in enumerate(task['targets']) if target_matches(task['criteria'], t)]
    if task['short']:
        return 'confirm' if matches else 'reject'
    return str(matches[0])


def fire_time_over(task: dict, elapsed: float | None) -> bool:
    """Вышло ли время на решение (если у задачи есть таймер)."""
    limit = task.get('time_limit')
    return bool(limit) and elapsed is not None and elapsed > limit + FIRE_TIME_TOLERANCE


def check_fire(task: dict, answer: str, elapsed: float | None = None) -> bool:
    """Проверка «Опознания». В сокращённом режиме «отклонить» принимается только с верно
    названным нарушенным признаком (`reject:code`, `reject:klass`, `reject:sector`);
    если нарушено несколько, подходит любой из них."""
    if fire_time_over(task, elapsed):
        return False
    answer = str(answer)
    if not task['short']:
        return answer == fire_expected(task)
    bad = violations(task['criteria'], task['targets'][0])
    if not bad:
        return answer == 'confirm'
    kind, _, reason = answer.partition(':')
    return kind == 'reject' and reason in bad


def fire_chosen(task: dict, answer: str) -> dict | None:
    """Цель, по которой игрок нажал кнопку (для сокращённого режима — только при подтверждении)."""
    answer = str(answer)
    if task['short']:
        return task['targets'][0] if answer == 'confirm' else None
    if answer.isdigit() and int(answer) < len(task['targets']):
        return task['targets'][int(answer)]
    return None


def fire_note(task: dict, answer: str, success: bool, stage_no: int) -> str:
    """Строка экрана итога: с этапа «Сбои» успех по гражданскому силуэту называется прямо."""
    chosen = fire_chosen(task, answer)
    if success and stage_no >= 2 and chosen is not None and is_civilian(chosen):
        return f'Учебная цель: {SHAPE_TITLES[chosen["shape"]]}. Засчитано.'
    return ''


# --- Сводка задачи для дебрифа ----------------------------------------------
# --- Модель 6. Питание, «Контур» ---------------------------------------------
#
# Бюджет питания меньше, чем хотят подсистемы, а тепло надо отвести радиаторами. Каждой
# подсистеме выставляется уровень 0–3. Допустимая раскладка: шина нагружена не меньше
# нижней границы и не больше бюджета, тепло не больше охлаждения (минус запас), требования
# сцены выполнены. Генератор гарантирует несколько допустимых раскладок (от двух), поэтому
# единственного «правильного» ответа нет: сервер проверяет ограничения, а не совпадение.
# На 0–50% игрок выставляет уровни; на 75% выбирает одну из четырёх готовых раскладок.
# Точные итоги и проверки каждого ограничения видны на всех ступенях, неисправность учтена.
# «Сбои»: у одной подсистемы тепло на 1 больше табличного на каждый уровень (сказано в сцене).
# «Готовность»: оружие не ниже 1 и запас охлаждения 2.

ENERGY_SYSTEMS = ('container', 'drive', 'sensors', 'link', 'weapons', 'radiators')
ENERGY_TITLES = {
    'container': 'Контейнер',
    'drive': 'Двигатели',
    'sensors': 'Датчики',
    'link': 'Связь',
    'weapons': 'Оружие',
    'radiators': 'Радиаторы',
}
ENERGY_MAX_LEVEL = 3
ENERGY_SCENES = {
    'formation': ('Строй на марше', {'drive': (2, None), 'sensors': (1, None)}, 0),
    'shadow': ('Тень планеты', {'sensors': (2, None), 'drive': (None, 1)}, 2),
    'relay': ('Окно связи', {'link': (2, None), 'drive': (1, None)}, 0),
    'drift': ('Дрейф у ретранслятора', {'drive': (None, 0), 'link': (1, None), 'sensors': (1, None)}, 1),
    'approach': ('Сближение с объектом', {'drive': (1, None), 'sensors': (2, None), 'link': (None, 1)}, 0),
}
ENERGY_READY_RESERVE = 2
ENERGY_MAX_SHARE = 0.12       # доля допустимых раскладок не больше этой (иначе задача тривиальна)
ENERGY_OPTIONS = 4            # 75%: столько готовых раскладок, из них две допустимые
ENERGY_MAX_ATTEMPTS = 400     # предел пересборок; замер на 2880 зёрнах: 1–16 попыток, до 0,11 с
# Повышенная ступень: связка «уровень A не ниже уровня B» и её объяснение.
ENERGY_LINKS = (
    ('sensors', 'weapons', 'оружие наводится по датчикам'),
    ('radiators', 'drive', 'двигатели греют корпус сильнее всего'),
    ('sensors', 'drive', 'на ходу нужен обзор'),
)


def _energy_requirements(scene: str, systems: list[str], stage_no: int) -> dict[str, list]:
    reqs = {s: [lo, hi] for s, (lo, hi) in ENERGY_SCENES[scene][1].items() if s in systems}
    reqs['container'] = [1, None]
    if stage_no >= 3:
        reqs['weapons'] = [1, None]
    return reqs


def energy_eval(task: dict, levels: list[int]) -> dict:
    """Итоги раскладки и нарушенные ограничения (`violations`: power_low, power_high, heat, req:<s>,
    на повышенной ступени ещё link:<a>:<b> — уровень a ниже уровня b)."""
    systems = task['systems']
    by = dict(zip(systems, levels))
    power = sum(task['power'][s] * by[s] for s in systems)
    heat = sum((task['heat'][s] + (1 if s == task['fault'] else 0)) * by[s] for s in systems)
    cooling = task['base_cool'] + task['cool_per'] * by.get('radiators', 0)
    violations = []
    if power < task['floor']:
        violations.append('power_low')
    if power > task['budget']:
        violations.append('power_high')
    if heat > cooling - task['reserve']:
        violations.append('heat')
    for s, (lo, hi) in task['reqs'].items():
        if (lo is not None and by[s] < lo) or (hi is not None and by[s] > hi):
            violations.append(f'req:{s}')
    for a, b in task.get('links', ()):
        if by[a] < by[b]:
            violations.append(f'link:{a}:{b}')
    return {'power': power, 'heat': heat, 'cooling': cooling, 'violations': violations}


def energy_valid(task: dict, levels: list[int]) -> bool:
    return len(levels) == len(task['systems']) and all(0 <= v <= ENERGY_MAX_LEVEL for v in levels) \
        and not energy_eval(task, levels)['violations']


def gen_energy(seed: int, level: int, stage_no: int = 1, extra: bool = False) -> dict:
    """Задача «Контура»: таблица подсистем, бюджет, охлаждение и требования сцены.

    Каждая попытка оценивает все раскладки (4^5 или 4^6) один раз; при 75% — ещё раз для
    недопустимых вариантов. Число попыток пишется в `attempts` (только для журнала и тестов).

    Повышенная ступень (`extra`): связка «уровень A не ниже уровня B» (`links`, объяснение в
    `ENERGY_LINKS`). Генератор оставляет задачу, только если связка что-то отсекает: есть
    раскладка, которой мешает только она. На 75% одна из двух негодных готовых раскладок
    нарушает именно связку.
    """
    rng = random.Random(seed)
    t = tier(level)
    extra = _extra_on(level, stage_no, extra)
    systems = [s for s in ENERGY_SYSTEMS if s != 'weapons' or t >= 1 or stage_no >= 3]
    links = [(a, b) for a, b, _ in ENERGY_LINKS if a in systems and b in systems]
    combos = [list(c) for c in itertools.product(range(ENERGY_MAX_LEVEL + 1), repeat=len(systems))]
    for attempt in range(1, ENERGY_MAX_ATTEMPTS + 1):
        scene = rng.choice(sorted(ENERGY_SCENES))
        power = {s: (1 if s in ('container', 'radiators') else rng.randint(1, 3)) for s in systems}
        heat = {s: (0 if s == 'radiators' else 1 if s == 'container' else rng.randint(1, 3)) for s in systems}
        reqs = _energy_requirements(scene, systems, stage_no)
        # Неисправность — только у подсистемы, которую в этой сцене можно включить.
        fault = rng.choice([s for s in systems if s not in ('container', 'radiators')
                            and (reqs.get(s) or [None, None])[1] != 0]) if stage_no >= 2 else None
        task = {
            'kind': 'energy', 'tier': t, 'scene': scene, 'scene_title': ENERGY_SCENES[scene][0],
            'systems': systems, 'power': power, 'heat': heat, 'fault': fault,
            'base_cool': rng.randint(2, 4) + ENERGY_SCENES[scene][2], 'cool_per': rng.randint(2, 3),
            'reqs': reqs,
            'reserve': ENERGY_READY_RESERVE if stage_no >= 3 else 0,
            'floor': 0, 'budget': 10 ** 6,
        }
        if extra:
            task['links'] = [list(rng.choice(links))]
        feasible = []
        for c in combos:
            totals = energy_eval(task, c)
            if not totals['violations']:
                feasible.append((c, totals['power']))
        if len(feasible) < 2:
            continue
        minimal = [max(lo or 0, 0) for lo, _ in (task['reqs'].get(s, [None, None]) for s in systems)]
        min_power = sum(power[s] * v for s, v in zip(systems, minimal))
        max_power = sum(power[s] * ENERGY_MAX_LEVEL for s in systems)
        cap = max(2, int(len(combos) * ENERGY_MAX_SHARE))
        pairs = []
        for budget in sorted({p for _, p in feasible}):
            for width in (1, 2, 3):
                floor = budget - width
                count = sum(floor <= p <= budget for _, p in feasible)
                if 2 <= count <= cap and floor > min_power and budget < max_power:
                    pairs.append((floor, budget))
        if not pairs:
            continue
        task['floor'], task['budget'] = rng.choice(pairs)
        valid = [c for c, p in feasible if task['floor'] <= p <= task['budget']]
        task['solutions'] = len(valid)
        task['attempts'] = attempt
        sole: list[list[int]] = []
        if extra:
            a, b = task['links'][0]
            # Связка должна что-то отсекать: есть раскладка, которой мешает только она.
            sole = [c for c in combos if energy_eval(task, c)['violations'] == [f'link:{a}:{b}']]
            if not sole:
                continue
        if t >= 3:
            invalid = [c for c in combos if len(energy_eval(task, c)['violations']) == 1]
            if extra:
                only_link = {tuple(c) for c in sole}
                others = [c for c in invalid if tuple(c) not in only_link]
                if not others:
                    continue
                options = rng.sample(valid, 2) + [rng.choice(sole), rng.choice(others)]
            else:
                if len(invalid) < 2:
                    continue
                options = rng.sample(valid, 2) + rng.sample(invalid, 2)
            rng.shuffle(options)
            task['options'] = options
        if extra:
            a, b = task['links'][0]
            task.update({
                'extra': True,
                'extra_text': (f'Связка подсистем: {ENERGY_TITLES[a]} не ниже уровня «{ENERGY_TITLES[b]}» '
                               f'({_link_reason(a, b)}). '
                               + ('Сверяйте её в каждой готовой раскладке вместе с шиной и теплом.' if t >= 3 else
                                  'Эта связка входит в требования сцены.')),
            })
        return task
    raise RuntimeError('не удалось собрать задачу «Контура»')


def _link_reason(a: str, b: str) -> str:
    return next(why for x, y, why in ENERGY_LINKS if (x, y) == (a, b))


ENERGY_VIOLATION_TEXT = {
    'power_low': 'Нагрузка шины {power}, минимум {floor}.',
    'power_high': 'Нагрузка шины {power}, лимит {budget}.',
    'heat': 'Тепло {heat}, допустимо {limit}.',
}


def energy_note(task: dict, answer: str) -> str:
    """Одна строка о первом нарушенном ограничении — объяснение провала без готового ответа."""
    if task.get('options'):
        m = re.fullmatch(r'o(\d)', str(answer))
        levels = task['options'][int(m.group(1))] if m and int(m.group(1)) < len(task['options']) else None
    else:
        levels = parse_energy_answer(answer, len(task['systems']))
    if levels is None or not all(0 <= v <= ENERGY_MAX_LEVEL for v in levels):
        return 'Не удалось прочитать раскладку.'
    totals = energy_eval(task, levels)
    if not totals['violations']:
        return ''
    first = totals['violations'][0]
    if first.startswith('req:'):
        return f'Не выполнено требование сцены: {ENERGY_TITLES[first[4:]]}.'
    if first.startswith('link:'):
        _, a, b = first.split(':')
        return f'Не выполнена связка: {ENERGY_TITLES[a]} ниже уровня «{ENERGY_TITLES[b]}».'
    return ENERGY_VIOLATION_TEXT[first].format(power=totals['power'], heat=totals['heat'], floor=task['floor'],
                                               budget=task['budget'], limit=totals['cooling'] - task['reserve'])


def energy_req_text(task: dict) -> list[str]:
    """Требования сцены словами: «Двигатели: не ниже 2»."""
    lines = []
    for s in task['systems']:
        if s not in task['reqs']:
            continue
        lo, hi = task['reqs'][s]
        if lo is not None and hi is not None:
            lines.append(f'{ENERGY_TITLES[s]}: от {lo} до {hi}')
        elif lo is not None:
            lines.append(f'{ENERGY_TITLES[s]}: не ниже {lo}')
        else:
            lines.append(f'{ENERGY_TITLES[s]}: не выше {hi}' if hi else f'{ENERGY_TITLES[s]}: выключить')
    for a, b in task.get('links', ()):
        lines.append(f'Связка: {ENERGY_TITLES[a]} не ниже уровня «{ENERGY_TITLES[b]}» — {_link_reason(a, b)}')
    return lines


def parse_energy_answer(raw: str, size: int) -> list[int] | None:
    parts = str(raw).split(',')
    if len(parts) != size or not all(p.strip().isdigit() for p in parts):
        return None
    return [int(p) for p in parts]


def check_energy(task: dict, answer: str) -> bool:
    """Раскладка допустима. На 75% ответ — номер готовой раскладки `o<i>`."""
    if task.get('options'):
        m = re.fullmatch(r'o(\d)', str(answer))
        if not m or int(m.group(1)) >= len(task['options']):
            return False
        return energy_valid(task, task['options'][int(m.group(1))])
    levels = parse_energy_answer(answer, len(task['systems']))
    return levels is not None and energy_valid(task, levels)


# --- Сводка задачи для дебрифа ----------------------------------------------

def usable_attempt(task: dict, data: dict, elapsed: float | None = None) -> bool:
    """Отличить ответ игрока (в том числе ошибочный) от пустой или повреждённой отправки."""
    answer = str(data.get('answer', ''))
    kind = task['kind']
    if kind == 'move':
        return bool(parse_move_record(data.get('record', ''), task['physics']['steps'] + MOVE_FPS))
    if kind == 'nav':
        cells = parse_nav_answer(answer)
        return bool(cells) and all(re.fullmatch(r'[A-Z]\d+', cell) for cell in cells)
    if kind == 'parts':
        state = parse_parts_answer(answer, len(task['switches']))
        missing = str(data.get('missing', '')).strip()
        return state is not None and (not missing or all(
            part.strip().isdigit() and int(part) < len(task['items']) for part in missing.split(',')))
    if kind == 'sense':
        return bool(parse_points(answer))
    if kind == 'fire':
        if fire_time_over(task, elapsed):
            return True
        if task['short']:
            return answer in ('confirm', 'reject:code', 'reject:klass', 'reject:sector', 'reject:range')
        return answer.isdigit() and int(answer) < len(task['targets'])
    if kind == 'energy':
        if task.get('options'):
            match = re.fullmatch(r'o(\d)', answer)
            return bool(match and int(match.group(1)) < len(task['options']))
        levels = parse_energy_answer(answer, len(task['systems']))
        return levels is not None and all(0 <= value <= ENERGY_MAX_LEVEL for value in levels)
    return False


def attempt_summary(task: dict, data: dict | None = None, elapsed: float | None = None) -> dict:
    """Короткая сводка задачи для журнала мастера: была ли цель гражданской, был ли
    фантом и отмечен ли он, был ли сбой тяги. `data` — ответ игрока (None для отказа)."""
    kind = task.get('kind')
    summary: dict = {'stage': task.get('stage', 1)}
    if task.get('extra'):
        summary['extra'] = True
    if kind == 'fire':
        matches = [t for t in task['targets'] if target_matches(task['criteria'], t)]
        if matches and is_civilian(matches[0]):
            summary['civilian'] = SHAPE_TITLES[matches[0]['shape']]
        if task.get('unsigned_rule'):
            summary['unsigned'] = True
        if data is not None:
            answer = str(data.get('answer', ''))
            chosen = fire_chosen(task, answer)
            if chosen is not None and is_civilian(chosen):
                summary['fired_civilian'] = SHAPE_TITLES[chosen['shape']]
            if answer == 'timeout' or fire_time_over(task, elapsed):
                summary['timeout'] = True
    elif kind == 'parts':
        phantoms = [i for i in task['items'] if i['phantom']]
        if phantoms:
            summary['phantom'] = phantoms[0]['label'].split(':')[0]
            if data is not None:
                summary['phantom_marked'] = bool(phantom_items(task) & parse_marked(data.get('missing', '')))
        if task.get('flip'):
            summary['flip'] = True
    elif kind == 'move':
        glitch = task['physics'].get('glitch')
        if glitch:
            summary['glitch'] = glitch['type']
    elif kind == 'sense':
        if task.get('motion'):
            summary['moving'] = True
        elif task['need'] > 1:
            summary['masses'] = task['need']
    elif kind == 'nav':
        if task.get('target'):
            summary['intercept'] = True
    elif kind == 'energy':
        summary['scene'] = task['scene_title']
        if task.get('fault'):
            summary['fault'] = ENERGY_TITLES[task['fault']]
    return summary


def summary_text(summary: dict) -> str:
    """Сводка одной строкой для журнала мастера."""
    parts = []
    if summary.get('calibration_assist'):
        parts.append('автокалибровка после трёх ошибок')
    if summary.get('technical_error'):
        parts.append('пустая или повреждённая отправка')
    if summary.get('fired_civilian'):
        parts.append(f'нажато по гражданскому силуэту: {summary["fired_civilian"]}')
    elif summary.get('civilian'):
        parts.append(f'подходящая цель — гражданский силуэт: {summary["civilian"]}')
    if summary.get('unsigned'):
        parts.append('цель без сигнатуры')
    if summary.get('timeout'):
        parts.append('время вышло')
    if summary.get('phantom'):
        marked = summary.get('phantom_marked')
        state = '' if marked is None else (': отмечен' if marked else ': пропущен')
        parts.append(f'фантом «{summary["phantom"]}»{state}')
    if summary.get('flip'):
        parts.append('самопереключение')
    if summary.get('glitch'):
        parts.append(f'сбой тяги: {MOVE_GLITCH_TITLES[summary["glitch"]]}')
    if summary.get('moving'):
        parts.append('движущаяся масса')
    if summary.get('masses'):
        parts.append(f'масс: {summary["masses"]}')
    if summary.get('intercept'):
        parts.append('точка встречи')
    if summary.get('scene'):
        parts.append(f'сцена «{summary["scene"]}»')
    if summary.get('fault'):
        parts.append(f'неисправность: {summary["fault"]}')
    if summary.get('extra'):
        parts.append(EXTRA_TITLE.lower())
    return '; '.join(parts)


# --- Дела досье -------------------------------------------------------------

DOSSIER_PARTS = ('life', 'death', 'arrival')
CASE_LETTERS = 'АБВГДЕЖЗИКЛМ'


def case_label(index: int) -> str:
    """Метка дела по порядку открытия у игрока: «Дело А», «Дело Б», …"""
    return f'Дело {CASE_LETTERS[index]}'


def dossier_cases(opened: list[tuple[str, str]]) -> list[dict]:
    """Дела игрока из полученных карточек `(персонаж, часть)` в порядке получения.

    Дело открывает «жизнь» и получает метку по порядку. Результат — список словарей
    `{index, label, character_id, parts}`, где `parts` — полученные части дела по порядку.
    """
    cases: list[dict] = []
    for character_id, part in opened:
        case = next((c for c in cases if c['character_id'] == character_id), None)
        if case is None:
            case = {'index': len(cases), 'label': case_label(len(cases)),
                    'character_id': character_id, 'parts': []}
            cases.append(case)
        if part not in case['parts']:
            case['parts'].append(part)
    return cases


def next_dossier_part(parts: list[str]) -> str | None:
    """Следующая часть дела: после жизни смерть, затем попадание; `None`, если дело закрыто."""
    return DOSSIER_PARTS[len(parts)] if len(parts) < len(DOSSIER_PARTS) else None


def pick_new_case(rng: random.Random, character_ids: list[str], cases: list[dict]) -> str | None:
    """Случайный персонаж звена, чью «жизнь» игрок ещё не читал; `None`, если все открыты."""
    opened = {c['character_id'] for c in cases}
    unread = [cid for cid in character_ids if cid not in opened]
    return rng.choice(unread) if unread else None


# --- Коды архива ------------------------------------------------------------

def parse_codes(raw: str) -> list[str]:
    """Коды из строки ввода: разделители — пробел и запятая."""
    return raw.replace(',', ' ').split()


# --- Чужие буферы -----------------------------------------------------------

SOURCE_LETTERS = 'БВГДЖКЛМНПРСТФХ'


def source_labels(game_key: int | str, owner_ids: list[str]) -> dict[str, str]:
    """Постоянные в игре метки источников чужих фрагментов: «Д-47». Позывного в них нет.

    Зависит только от игры и полного списка персонажей контента, поэтому метка одного
    владельца одинакова у всех получателей и не меняется по ходу игры.
    """
    rng = random.Random(zlib.crc32(f'source:{game_key}'.encode()))
    pool = [f'{letter}-{n:02d}' for letter in SOURCE_LETTERS for n in range(10, 100)]
    owners = sorted(owner_ids)
    return dict(zip(owners, rng.sample(pool, len(owners))))


def pick_fragment(seed_key: str, candidates: list[str], preferred: list[str]) -> str | None:
    """Детерминированный выбор чужого фрагмента: сначала из предпочтительных (буферы той же группы)."""
    pool = sorted(preferred) or sorted(candidates)
    if not pool:
        return None
    return random.Random(zlib.crc32(seed_key.encode())).choice(pool)


# --- Финал «Сбой системы свой–чужой» -----------------------------------------

LAUNCH_ACTIONS = ('station', 'self', 'board')
BASE_ACTIONS = ('station', 'self', 'board', 'turn', 'refuse')   # всем после ручного открытия
EVADE_SYNC = 50                                                  # move и energy для уклонения
INTRO_END = 20


def evade_allowed(sync: dict[str, int], granted: bool) -> bool:
    """Уклонение: подготовка (движение и питание от 50) или явная выдача мастером."""
    return granted or (sync.get('move', 0) >= EVADE_SYNC and sync.get('energy', 0) >= EVADE_SYNC)


def resolve_finale(players: list[dict], claims: dict[int, dict]) -> dict:
    """Одновременное разрешение финала. Без случайностей.

    `players` — `[{id, callsign}]` в порядке игры; `claims` — `{id: {action, target, confirmed,
    evade_ok}}`. Действует только подтверждённое действие: без подтверждения нет ни пуска, ни
    отворота, ни уклонения. Пуск стрелявшего действует, даже если его самого уничтожили.
    Уклонение гасит ровно один внешний пуск по своему борту, два и больше уничтожают. Пуск по
    себе ничем не блокируется. Отказ и курс от станции не защищают и не убивают.
    """
    by_id = {p['id']: p['callsign'] for p in players}
    launches = [(pid, c) for pid, c in claims.items() if c['action'] in LAUNCH_ACTIONS and c.get('confirmed')]
    unconfirmed = sorted(pid for pid, c in claims.items() if c['action'] != 'refuse' and not c.get('confirmed'))
    destroyed: set[int] = set()
    incoming: dict[int, list[int]] = {}
    for pid, c in launches:
        if c['action'] == 'self':
            destroyed.add(pid)
        elif c['action'] == 'board' and c.get('target') in by_id and c['target'] != pid:
            incoming.setdefault(c['target'], []).append(pid)
    evaded = []
    for target, shooters in incoming.items():
        tc = claims.get(target) or {}
        if (tc.get('action') == 'evade' and tc.get('evade_ok') and tc.get('confirmed')
                and len(shooters) == 1 and target not in destroyed):
            evaded.append(target)
        else:
            destroyed.add(target)
    station_hit = any(c['action'] == 'station' for _, c in launches)
    survivors = [p['id'] for p in players if p['id'] not in destroyed]
    lines = ['Восстановлено соединение со спутниками.'] + [by_id[pid] for pid in survivors]
    for pid in survivors:
        claim = claims.get(pid) or {}
        if not claim.get('confirmed'):
            continue
        if claim['action'] == 'turn':
            lines.append(f'{by_id[pid]}. Курс от станции. Назначенный курс восстановлен.')
        elif claim['action'] == 'evade' and claim.get('evade_ok'):
            lines.append(f'{by_id[pid]}. Уклонение в этом окне. Назначенный курс восстановлен.')
    if station_hit:
        lines.append('Цель поражена.')
    if not launches:
        lines.append('Задача не выполнена.')
    return {
        'survivors': survivors,
        'destroyed': [p['id'] for p in players if p['id'] in destroyed],
        'station_hit': station_hit,
        'no_launch': not launches,
        'evaded': sorted(evaded),
        'unconfirmed': unconfirmed,
        'launches': [{'from': pid, 'action': c['action'], 'target': c.get('target')}
                     for pid, c in sorted(launches, key=lambda x: x[0])],
        'lines': lines,
    }
