"""Расписание выходов в темноту под фактический состав игры (5–15 игроков).

Модуль автономный: Django не импортируется. Расписание строится при создании игры (и заново, если
мастер меняет состав до старта), детерминированно по зерну игры, и хранится в `Game.dark_schedule`.

Правило (канон: game-design.md, «Расписание окон»):

- окна по `WINDOW` минут; первый вызов в `FIRST_CALL`, последний возврат не позже `LAST_RETURN`;
  вызовы равномерно по этому отрезку, соседние не ближе `MIN_STEP` минут друг к другу — значит,
  одновременно в темноте не больше двух групп;
- группа от `GROUP_MIN` до `GROUP_MAX` человек (при пяти игроках — ровно `GROUP_MIN`);
- у одного человека окна не пересекаются, а между возвратом и следующим вызовом не меньше `REST`
  минут: в окно, которое начинается сразу после возврата, он не идёт;
- каждому `MAX_EXITS` выходов, если это достижимо; иначе всем поровну с разницей не больше одного;
- выходы каждого распределены по всему отрезку: самый длинный промежуток между соседними
  выходами не больше `MAX_GAP_RATIO` × среднего, в каждой трети отрезка хотя бы один выход;
- основные пары (обе роли в игре) встречаются не меньше двух раз — в первой и во второй половине;
- остальное — как можно больше разных собеседников и ровнее число встреч каждой пары.

Поиск простой: перебор допустимых раскладок (число окон, размеры групп), для каждой — случайные
перезапуски и улучшение по одному игроку с оценкой; побеждает лучшая оценка без нарушений.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import dataclass

WINDOW = 6              # окно темноты вместе с сопровождением, минуты
FIRST_CALL = 25         # первый вызов
LAST_RETURN = 116       # последний возврат не позже (1:56): дальше техническая справка финала
MIN_STEP = 5            # соседние окна перекрываются не больше чем на минуту
REST = 6                # отдых на посту между возвратом и следующим вызовом того же человека
MAX_EXITS = 6           # выходов каждому, если это достижимо
GROUP_MIN, GROUP_MAX = 3, 5
ROSTER_MIN, ROSTER_MAX = 5, 15
MAX_GAP_RATIO = 1.5     # самый длинный промежуток между выходами одного человека / средний
QUICK_KICKS = 2         # пробный поиск по каждой раскладке уровня: один запуск и две встряски
RESTARTS = 2            # поиск по лучшей раскладке уровня
KICKS = 4               # встрясок после каждого перезапуска
RETRIES = 3             # повторов поиска по лучшей раскладке, пока не найдено допустимое
SAMPLE = 16             # наборов окон на один шаг улучшения
SWAP_SHARE = 0.3        # доля шагов-обменов наборами между двумя игроками
MIN_COVERAGE = 0.75     # доля пар, которые хотя бы раз встречаются

LAST_CALL = LAST_RETURN - WINDOW
SPAN = LAST_RETURN - FIRST_CALL
THIRDS = (FIRST_CALL + SPAN / 3, FIRST_CALL + 2 * SPAN / 3)
MIDDLE = FIRST_CALL + SPAN / 2

HARD = 10_000           # вес нарушения жёсткого правила (размер группы, основная пара)


class ScheduleError(Exception):
    """Для этого состава расписание по правилам не строится."""


@dataclass(frozen=True)
class Group:
    """Группа темноты: номер с 1, минута вызова и позывные."""

    no: int
    at: int
    callsigns: tuple[str, ...]

    @property
    def back(self) -> int:
        return self.at + WINDOW

    def as_dict(self) -> dict:
        return {'no': self.no, 'at': self.at, 'callsigns': list(self.callsigns)}


def slot_times(count: int) -> list[int]:
    """Минуты вызовов: `count` окон равномерно от первого вызова до последнего, целыми минутами."""
    if count == 1:
        return [FIRST_CALL]
    step = (LAST_CALL - FIRST_CALL) / (count - 1)
    return [int(FIRST_CALL + i * step + 0.5) for i in range(count)]


def third_of(at: float) -> int:
    """Треть отрезка темноты, в которую попадает окно (по его середине)."""
    middle = at + WINDOW / 2
    return 0 if middle < THIRDS[0] else 1 if middle < THIRDS[1] else 2


def exits_ok(times: list[int]) -> bool:
    """Выходы одного человека по правилу: отдых между окнами, равномерность, все трети."""
    if any(b - a < WINDOW + REST for a, b in zip(times, times[1:])):
        return False
    if len(times) >= 3:
        gaps = [b - a for a, b in zip(times, times[1:])]
        if max(gaps) > MAX_GAP_RATIO * (sum(gaps) / len(gaps)) + 1e-9:
            return False
    return len(times) < 3 or {third_of(t) for t in times} == {0, 1, 2}


def _patterns(times: list[int], exits: int) -> list[tuple[int, ...]]:
    """Все допустимые наборы окон одного человека (индексы окон по порядку)."""
    found = []

    def walk(start: int, chosen: list[int]) -> None:
        if len(chosen) == exits:
            if exits_ok([times[i] for i in chosen]):
                found.append(tuple(chosen))
            return
        need = exits - len(chosen)
        for i in range(start, len(times) - need + 1):
            if chosen and times[i] - times[chosen[-1]] < WINDOW + REST:
                continue
            walk(i + 1, chosen + [i])

    walk(0, [])
    return found


def _pattern_cost(times: list[int], pattern: tuple[int, ...]) -> float:
    """Мягкая оценка набора одного человека: трети поровну, промежутки ровные."""
    exits = len(pattern)
    counts = [0, 0, 0]
    for i in pattern:
        counts[third_of(times[i])] += 1
    cost = sum(abs(c - exits / 3) for c in counts) * 8
    gaps = [times[b] - times[a] for a, b in zip(pattern, pattern[1:])]
    if gaps:
        mean = sum(gaps) / len(gaps)
        cost += sum((g - mean) ** 2 for g in gaps) / (mean * mean) * 4
    return cost


@dataclass
class _Layout:
    """Раскладка: минуты вызовов, сколько выходов у каждого игрока, границы размера группы."""

    times: list[int]
    exits: list[int]
    low: int
    high: int


def _levels(n: int) -> list[list[_Layout]]:
    """Допустимые раскладки для `n` игроков по уровням, лучший уровень — первым.

    Уровни: всем по `MAX_EXITS`; всем по 5; 5 и 6 (разница в один выход); всем по 4; 4 и 5; …
    Внутри уровня — разное число окон. Если на уровне есть раскладки, где соседние вызовы не
    ближе окна (окна не пересекаются), раскладки с пересечением на этом уровне не берутся: в них
    правило отдыха оставляет слишком жёсткую сетку."""
    high = GROUP_MIN if n == ROSTER_MIN else GROUP_MAX
    levels = []
    for base in range(MAX_EXITS, 1, -1):
        for mixed in (False, True):
            if mixed and base + 1 > MAX_EXITS:
                continue
            level = []
            for count in range(2, (LAST_CALL - FIRST_CALL) // MIN_STEP + 2):
                times = slot_times(count)
                if min(b - a for a, b in zip(times, times[1:])) < MIN_STEP:
                    continue
                # при разнице в один выход — как можно больше игроков с лишним выходом
                for extra in (range(n - 1, 0, -1) if mixed else (0,)):
                    if GROUP_MIN * count <= n * base + extra <= high * count:
                        level.append(_Layout(times, [base + 1] * extra + [base] * (n - extra), GROUP_MIN, high))
                        break
            wide = [x for x in level if min(b - a for a, b in zip(x.times, x.times[1:])) >= WINDOW]
            if wide or level:
                levels.append(wide or level)
    return levels


class _Search:
    """Локальный поиск для одной раскладки: у каждого игрока — один из допустимых наборов окон."""

    def __init__(self, layout: _Layout, n: int, pairs: list[tuple[int, int]], rng: random.Random):
        self.n, self.rng = n, rng
        self.times, self.low, self.high = layout.times, layout.low, layout.high
        self.g = len(self.times)
        self.exits = layout.exits[:]
        rng.shuffle(self.exits)
        self.options = {e: [frozenset(p) for p in _patterns(self.times, e)] for e in set(self.exits)}
        self.cost_of = {e: [_pattern_cost(self.times, tuple(sorted(p))) for p in opts]
                        for e, opts in self.options.items()}
        self.partner: dict[int, int] = {}
        for a, b in pairs:
            self.partner[a], self.partner[b] = b, a
        self.mean_size = sum(self.exits) / self.g
        self.mean_meet = self.g * self.mean_size * (self.mean_size - 1) / max(1, n * (n - 1))
        self.early = {i for i, t in enumerate(self.times) if t + WINDOW / 2 < MIDDLE}

    @property
    def possible(self) -> bool:
        return all(len(opts) >= 1 for opts in self.options.values())

    # --- оценка ---------------------------------------------------------------

    def size_cost(self, size: int) -> float:
        bad = max(0, self.low - size) + max(0, size - self.high)
        return bad * HARD + (size - self.mean_size) ** 2 * 3

    def meet_cost(self, count: int) -> float:
        return (40 if count == 0 else 0) + (count - self.mean_meet) ** 2 * 2

    def pair_cost(self, shared: frozenset) -> float:
        """Основная пара: не меньше двух встреч, в первой и во второй половине отрезка."""
        early = bool(shared & self.early)
        late = bool(shared - self.early)
        return HARD * ((len(shared) < 2) + (not early) + (not late))

    def total(self) -> float:
        cost = sum(self.size_cost(len(m)) for m in self.members)
        for p in range(self.n):
            for q in range(p + 1, self.n):
                cost += self.meet_cost(self.meet[p][q])
                if self.partner.get(p) == q:
                    cost += self.pair_cost(self.slots[p] & self.slots[q])
        return cost + sum(self.cost_of[self.exits[p]][self.choice[p]] for p in range(self.n))

    def quality(self) -> tuple:
        """Сравнение раскладок между собой: нарушения, пары без встреч, самая частая пара."""
        hard = sum(max(0, self.low - len(m)) + max(0, len(m) - self.high) for m in self.members)
        hard += sum(self.pair_cost(self.slots[a] & self.slots[b]) > 0
                    for a, b in self.partner.items() if a < b)
        unmet = sum(1 for p in range(self.n) for q in range(p + 1, self.n) if not self.meet[p][q])
        top = max((self.meet[p][q] for p in range(self.n) for q in range(p + 1, self.n)), default=0)
        return hard, unmet, top, self.total()

    # --- состояние ------------------------------------------------------------

    def reset(self) -> None:
        """Новый старт: игроки по одному в случайном порядке берут набор, лучший для размеров групп."""
        self.members: list[set[int]] = [set() for _ in range(self.g)]
        self.meet = [[0] * self.n for _ in range(self.n)]
        self.choice = [0] * self.n
        self.slots: list[frozenset] = [frozenset()] * self.n
        order = list(range(self.n))
        self.rng.shuffle(order)
        for p in order:
            options = self.options[self.exits[p]]
            sample = self.rng.sample(range(len(options)), min(SAMPLE, len(options)))
            best = min(sample, key=lambda i: sum(self.size_cost(len(self.members[j]) + 1)
                                                 - self.size_cost(len(self.members[j])) for j in options[i]))
            self.move(p, best)

    def delta(self, p: int, new: frozenset) -> float:
        """Изменение оценки (без мягкой оценки набора), если игрок `p` перейдёт на окна `new`."""
        old = self.slots[p]
        removed, added = old - new, new - old
        d = 0.0
        change: dict[int, int] = {}
        for i in removed:
            members = self.members[i]
            size = len(members)
            d += self.size_cost(size - 1) - self.size_cost(size)
            for q in members:
                change[q] = change.get(q, 0) - 1
        for i in added:
            members = self.members[i]
            size = len(members)
            d += self.size_cost(size + 1) - self.size_cost(size)
            for q in members:
                change[q] = change.get(q, 0) + 1
        mate = self.partner.get(p)
        row = self.meet[p]
        for q, c in change.items():
            if c and q != p:
                d += self.meet_cost(row[q] + c) - self.meet_cost(row[q])
        if mate is not None:
            d += self.pair_cost(new & self.slots[mate]) - self.pair_cost(old & self.slots[mate])
        return d

    def move(self, p: int, index: int) -> None:
        new = self.options[self.exits[p]][index]
        old = self.slots[p]
        for i in old - new:
            self.members[i].discard(p)
            for q in self.members[i]:
                self.meet[p][q] -= 1
                self.meet[q][p] -= 1
        for i in new - old:
            for q in self.members[i]:
                self.meet[p][q] += 1
                self.meet[q][p] += 1
            self.members[i].add(p)
        self.slots[p] = new
        self.choice[p] = index

    def improve(self) -> None:
        """Улучшение по одному игроку: из случайной выборки наборов — лучший; иногда обмен наборами
        двух игроков (размеры групп при этом не меняются). Пока есть улучшения."""
        stale = 0
        while stale < self.n * 3:
            p = self.rng.randrange(self.n)
            if self.rng.random() < SWAP_SHARE:
                q = self.rng.randrange(self.n)
                if q == p or self.exits[q] != self.exits[p] or self.choice[q] == self.choice[p]:
                    stale += 1
                    continue
                a, b = self.choice[p], self.choice[q]
                options = self.options[self.exits[p]]
                d = self.delta(p, options[b])
                self.move(p, b)
                d += self.delta(q, options[a])
                if d < -1e-9:
                    self.move(q, a)
                    stale = 0
                else:
                    self.move(p, a)
                    stale += 1
                continue
            options = self.options[self.exits[p]]
            costs = self.cost_of[self.exits[p]]
            here = costs[self.choice[p]]
            sample = range(len(options)) if len(options) <= SAMPLE else self.rng.sample(range(len(options)), SAMPLE)
            best, best_d = None, -1e-9
            for index in sample:
                if index == self.choice[p]:
                    continue
                d = self.delta(p, options[index]) + costs[index] - here
                if d < best_d:
                    best, best_d = index, d
            if best is None:
                stale += 1
            else:
                self.move(p, best)
                stale = 0

    def kick(self) -> None:
        """Встряска: несколько случайных игроков получают случайные наборы."""
        for p in self.rng.sample(range(self.n), max(2, self.n // 4)):
            self.move(p, self.rng.randrange(len(self.options[self.exits[p]])))

    def run(self, restarts: int, kicks: int) -> tuple[tuple, list[frozenset]]:
        """Лучшее найденное: оценка `quality` и окна каждого игрока."""
        best = None
        for _ in range(restarts):
            self.reset()
            self.improve()
            for _ in range(kicks):
                current = (self.quality(), self.choice[:])
                if best is None or current[0] < best[0]:
                    best = (current[0], self.slots[:])
                self.kick()
                self.improve()
                if self.quality() > current[0]:
                    for p, index in enumerate(current[1]):
                        self.move(p, index)
            if self.quality() < best[0]:
                best = (self.quality(), self.slots[:])
        return best


def build(callsigns: list[str], pairs: list[tuple[str, str]], seed: int) -> list[Group]:
    """Расписание для состава `callsigns` (в порядке игры) и основных пар `pairs`.

    Детерминировано: одно зерно, состав и пары дают одно расписание. Пары, у которых нет обеих
    ролей, не учитываются. Уровни раскладок перебираются от лучшего; на уровне каждая раскладка
    сначала пробуется коротким поиском, лучшая затем ищется дольше. Уровень принимается, если
    нет нарушений и встречается не меньше `MIN_COVERAGE` всех пар."""
    n = len(callsigns)
    if not ROSTER_MIN <= n <= ROSTER_MAX:
        raise ScheduleError(f'игроков должно быть от {ROSTER_MIN} до {ROSTER_MAX}')
    index = {cs: i for i, cs in enumerate(callsigns)}
    present = [(index[a], index[b]) for a, b in pairs if a in index and b in index]
    limit = (1 - MIN_COVERAGE) * n * (n - 1) / 2

    def accepted(quality: tuple) -> bool:
        return quality[0] == 0 and quality[1] <= limit

    for level_no, level in enumerate(_levels(n)):
        tried = []
        for number, layout in enumerate(level):
            search = _Search(layout, n, present, random.Random(f'{seed}:{n}:{level_no}:{number}'))
            if search.possible:
                tried.append((search.run(1, QUICK_KICKS), number, search))
        tried.sort(key=lambda t: (t[0][0], t[1]))
        for quick, number, search in tried[:2]:
            if quick[0][1] > 1.5 * limit:
                continue        # жёсткая сетка: встречи с разными людьми не набрать, поиск не поможет
            best = quick
            for _ in range(RETRIES):
                best = min(best, search.run(RESTARTS, KICKS), key=lambda r: r[0])
                if accepted(best[0]):
                    break
            if accepted(best[0]):
                _, slots = best
                return [Group(no=i + 1, at=at, callsigns=tuple(callsigns[p] for p in range(n) if i in slots[p]))
                        for i, at in enumerate(search.times)]
    raise ScheduleError('расписание по правилам не построено')
