"""Наука на планшетах станций «Родиния и Гагарин»: чистые функции без Django.

Время — шаги радара (`world['tick']`): на паузе окна связи и сеансы стоят вместе с радаром.
Конфигурация — объекты из `loader` (Science и вложенные), здесь они читаются только по атрибутам.

- Окно связи: открыто `length` шагов из каждых `period`, со сдвигом `shift`, который ставит мастер.
- Донесение: сервер сверяет вывод (и число, если есть) с ключом из YAML и ставит вердикт
  ok / partial / wrong / unknown (кода нет в ключе). Вердикт видит только мастер.
- Донесение «Минералы»: номер образца игроки придумывают сами, в донесение входит подсчёт экземпляров
  по цветам; вывод сверяется с этим подсчётом и типами образцов (цвет → тип, правит мастер).
- Спектрометр (на планшетах сейчас скрыт): подсчёт капелек сверяется с составом образца по номеру бирки; вывод считается
  по настоящему составу и таблице расшифровки своей станции, поэтому перебором чисел его не подобрать.
  Цвет вне своей таблицы показывается нейтрально — цвет и число капелек, без пояснений; что в образце
  есть минерал не из таблиц, игроки догадываются сами.
- Совместный сеанс интерферометра: у каждой станции свои числа, их надо продиктовать соседям.
"""

from __future__ import annotations

import re

STATIONS = ('gondwana', 'laurasia')
VERDICTS = {'ok': 'верно', 'partial': 'частично', 'wrong': 'неверно', 'unknown': 'нет в ключе'}
ACTIVE = ('waiting', 'open')


class ScienceError(ValueError):
    """Ввод не принят: текст показывается на планшете."""


def partner(station):
    return STATIONS[1] if station == STATIONS[0] else STATIONS[0]


# --- коды ------------------------------------------------------------------------------------

def code_matches(template, code):
    """Код подходит под шаблон: '#' — цифра, остальные знаки — как в шаблоне."""
    pattern = ''.join('[0-9]' if ch == '#' else re.escape(ch) for ch in template)
    return re.fullmatch(pattern, str(code)) is not None


def code_digits(template):
    return template.count('#')


# --- окно связи ------------------------------------------------------------------------------

def _phase(window, shift, tick):
    return (tick - shift) % window.period


def window_state(window, shift, tick):
    """{'open': bool, 'left': шагов до закрытия (открыто) или до открытия (закрыто)}."""
    phase = _phase(window, shift, tick)
    if phase < window.length:
        return {'open': True, 'left': window.length - phase}
    return {'open': False, 'left': window.period - phase}


def first_open_tick(window, shift, start, end):
    """Первый шаг из [start, end], на котором окно открыто, или None."""
    if end < start:
        return None
    phase = _phase(window, shift, start)
    if phase < window.length:
        return start
    at = start + window.period - phase
    return at if at <= end else None


def shift_to_open(window, tick):
    """Сдвиг, при котором окно открывается ровно на шаге `tick`."""
    return tick % window.period


# --- спектрометр -----------------------------------------------------------------------------

def counts_match(spectro, sample, counts):
    """Подсчёт капелек совпадает с составом образца с допуском по каждому цвету."""
    composition = spectro.samples[sample]
    return all(abs(int(counts.get(c.key, 0)) - composition[c.key]) <= spectro.tolerance for c in spectro.colors)


def _decode(spectro, stations):
    """Что расшифровано по таблицам этих станций: {цвет: Mineral}; первая станция главнее."""
    out = {}
    for station in reversed(stations):
        out.update(spectro.tables[station])
    return out


def _assess(spectro, composition, table):
    """promising / barren / undetermined по доле ценной руды среди всех капелек."""
    total = sum(composition.values())
    valuable = sum(n for c, n in composition.items() if c in table and table[c].valuable)
    unknown = sum(n for c, n in composition.items() if c not in table)
    if valuable / total >= spectro.threshold:
        return 'promising', unknown
    if (valuable + unknown) / total < spectro.threshold:
        return 'barren', unknown
    return 'undetermined', unknown


def sample_answer(spectro, sample):
    """Правильный вывод по образцу для донесения: по обеим таблицам вместе.

    unknown — в образце есть капельки цвета, которого нет ни в одной таблице (минерал не из таблиц);
    иначе promising или barren по доле ценной руды. Вывод unknown видит только мастер.
    """
    composition = spectro.samples[sample]
    table = _decode(spectro, STATIONS)
    if any(n and c not in table for c, n in composition.items()):
        return 'unknown'
    verdict, _ = _assess(spectro, composition, table)
    return verdict


VERDICT_TEXT = {
    'promising': 'Перспективно для разработки',
    'barren': 'Неперспективно',
    'undetermined': 'Не определено',
}


def reading(spectro, station, sample, counts, shape, *, matched, partner_matched=False):
    """Что показывает спектрометр станции после анализа.

    Полоски — по введённому подсчёту; подписи — только из таблицы своей станции, чужая не раскрывается.
    Цвет вне своей таблицы — только цвет и число капелек. Вывод — по настоящему составу образца.
    Если образец прошёл оба спектрометра, добавляется сверка: вывод по обеим таблицам вместе, где цвет,
    которого нет ни в одной, просто не учитывается как ценный (названия чужой таблицы не видны).
    """
    table = spectro.tables[station]
    bars = []
    for c in spectro.colors:
        mineral = table.get(c.key)
        bars.append({'color': c.key, 'title': c.title, 'swatch': c.color, 'count': int(counts.get(c.key, 0)),
                     'name': mineral.name if mineral else '', 'note': mineral.note if mineral else ''})
    shape_obj = spectro.shape(shape)
    out = {'sample': sample, 'matched': matched, 'bars': bars,
           'shape': shape_obj.title if shape_obj else '', 'shape_note': shape_obj.note if shape_obj else '',
           'verdict': '', 'verdict_key': '', 'notes': [], 'joint': None}
    if not matched:
        out['verdict'] = f'Спектр не сходится с образцом №{sample}. Пересчитайте экземпляры.'
        return out
    composition = spectro.samples[sample]
    key, _ = _assess(spectro, composition, table)
    out['verdict_key'] = key
    out['verdict'] = VERDICT_TEXT[key]
    for b in bars:
        if b['note'] and composition.get(b['color']):
            out['notes'].append(f"{b['name']}: {b['note']}")
    if partner_matched:
        joint, _ = _assess(spectro, composition, _decode(spectro, STATIONS))
        out['joint'] = 'Сверка двух спектрометров: ' + VERDICT_TEXT[joint].lower()
    return out


# --- донесение «Минералы»: подсчёт экземпляров -----------------------------------------------

COUNT_MAX = 99


def check_counts(st, counts):
    """Подсчёт экземпляров по цветам: {цвет: число} для всех цветов. Хотя бы один экземпляр."""
    clean = {}
    for c in st.colors:
        try:
            n = int((counts or {}).get(c.key, 0) or 0)
        except (TypeError, ValueError):
            raise ScienceError('Число экземпляров: введите число') from None
        if not 0 <= n <= COUNT_MAX:
            raise ScienceError(f'Число экземпляров: от 0 до {COUNT_MAX}')
        clean[c.key] = n
    if not sum(clean.values()):
        raise ScienceError('Отметьте хотя бы один экземпляр')
    return clean


def counts_answer(st, counts):
    """Правильный вывод по подсчёту: unknown — есть экземпляры цвета без типа; иначе promising или barren
    по доле ценных экземпляров среди всех."""
    total = sum(counts.values())
    if not total:
        return None
    if any(n and c not in st.types for c, n in counts.items()):
        return 'unknown'
    valuable = sum(n for c, n in counts.items() if n and st.types[c].valuable)
    return 'promising' if valuable / total >= st.threshold else 'barren'


def counts_text(st, counts):
    """«Титан — 3, Золото — 2»: по текущим типам; цвет без типа — названием цвета."""
    parts = []
    for c in st.colors:
        n = counts.get(c.key, 0)
        if n:
            t = st.types.get(c.key)
            parts.append(f'{t.name if t else c.title} — {n}')
    return ', '.join(parts)


# --- донесения -------------------------------------------------------------------------------

def object_answer(veil, obj):
    return ('danger' if obj.speed >= veil.danger_speed else 'safe'), obj.speed


def answer(sci, kind, key, counts=None):
    """Ключ к донесению: (вывод, число или None) или None, если кода нет в ключе.

    Минералы сверяются не с номером образца, а с подсчётом экземпляров в самом донесении.
    """
    if kind == 'minerals':
        truth = counts_answer(sci.sample_types, counts) if counts else None
        return (truth, None) if truth else None
    if kind == 'seismic':
        sector = sci.sectors.get(key)
        return (sector.answer, None) if sector else None
    if kind == 'objects':
        obj = sci.veil.object(key)
        return object_answer(sci.veil, obj) if obj else None
    return None


def judge(sci, kind, key, conclusion, value=None, counts=None):
    """Вердикт сервера: ok, partial, wrong или unknown (кода нет в ключе)."""
    spec = sci.kinds[kind]
    truth = answer(sci, kind, key, counts)
    if truth is None:
        return 'unknown'
    right, right_value = truth
    c_ok = conclusion == right
    c_near = frozenset((conclusion, right)) in spec.partial
    if spec.value is None:
        return 'ok' if c_ok else ('partial' if c_near else 'wrong')
    v_ok = value is not None and abs(int(value) - right_value) <= spec.value.tolerance
    if c_ok and v_ok:
        return 'ok'
    if c_ok or v_ok or c_near:
        return 'partial'
    return 'wrong'


def check_report(sci, kind, key, conclusion, value, signer):
    """Проверка формы донесения. Возвращает (key, value) в каноническом виде или бросает ScienceError."""
    spec = sci.kinds.get(kind)
    if spec is None:
        raise ScienceError('Неизвестный тип донесения')
    if not code_matches(spec.code, key):
        raise ScienceError(f'{spec.code_title}: введите все цифры')
    if spec.conclusion(conclusion) is None:
        raise ScienceError('Выберите вывод')
    if spec.value is not None:
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ScienceError(f'{spec.value.title}: введите число') from None
        if not 0 <= value <= spec.value.max:
            raise ScienceError(f'{spec.value.title}: от 0 до {spec.value.max}')
    else:
        value = None
    if signer not in sci.signers:
        raise ScienceError('Выберите подпись')
    return key, value


# --- совместный сеанс интерферометра ---------------------------------------------------------

def new_session(cfg, target, opener, tick, rng):
    """Сеанс предложен станцией `opener`; у каждой станции свои числа. Ждёт соседей `duration` шагов."""
    if cfg.target(target) is None:
        raise ScienceError('Выберите задачу сеанса')
    lo, hi = 10 ** (cfg.digits - 1), 10 ** cfg.digits - 1
    if cfg.digits == 1:
        lo = 1
    numbers = {s: [rng.randint(lo, hi) for _ in range(cfg.numbers)] for s in STATIONS}
    return {
        'target': target, 'opener': opener, 'status': 'waiting', 'numbers': numbers,
        'ok': {s: False for s in STATIONS}, 'tries': {s: 0 for s in STATIONS},
        'deadline': tick + cfg.duration, 'reason': '', 'by': '',
    }


def join_session(session, cfg, station, tick):
    if session['status'] != 'waiting':
        raise ScienceError('Сеанс уже не ждёт')
    if station == session['opener']:
        raise ScienceError('Сеанс предложен этой станцией, ждём соседей')
    session = {**session, 'status': 'open', 'deadline': tick + cfg.duration}
    return session


def enter_numbers(session, station, numbers):
    """Станция вводит числа соседей. Возвращает (сеанс, совпало ли)."""
    if session['status'] != 'open':
        raise ScienceError('Сеанс не идёт')
    if session['ok'][station]:
        raise ScienceError('Числа соседей уже приняты')
    expected = session['numbers'][partner(station)]
    try:
        given = [int(n) for n in numbers]
    except (TypeError, ValueError):
        raise ScienceError('Введите все числа') from None
    if len(given) != len(expected):
        raise ScienceError('Введите все числа')
    ok = given == expected
    session = {**session, 'ok': {**session['ok'], station: ok or session['ok'][station]},
               'tries': {**session['tries'], station: session['tries'][station] + 1}}
    if all(session['ok'].values()):
        session['status'] = 'done'
    return session, ok


def abort_session(session, by, reason='aborted'):
    if session['status'] not in ACTIVE:
        raise ScienceError('Сеанс уже закрыт')
    return {**session, 'status': 'failed', 'reason': reason, 'by': by}


def expire_session(session, tick):
    """Срок вышел — сеанс сорван. Если не вышел — тот же словарь."""
    if session['status'] in ACTIVE and tick > session['deadline']:
        reason = 'no_answer' if session['status'] == 'waiting' else 'timeout'
        return {**session, 'status': 'failed', 'reason': reason, 'by': ''}
    return session


REASONS = {
    'no_answer': 'соседи не присоединились',
    'timeout': 'время сеанса вышло',
    'aborted': 'сеанс прерван',
    'declined': 'соседи отказались',
    'master': 'сеанс сорван',
}


def session_result(sci, target_key):
    """Общий результат сеанса: текст из YAML и, если задача — объект Вуали, его точная скорость."""
    target = sci.interferometer.target(target_key)
    if target is None:
        return ''
    text = target.result
    if target.sector:
        obj = sci.veil.object(target.sector)
        verdict, speed = object_answer(sci.veil, obj)
        text += f' Скорость {obj.name}: {speed} ед./с — {"опасен" if verdict == "danger" else "не опасен"}.'
    return text


def session_view(session, sci, station, tick, titles):
    """Что видит станция: свои числа, состояние соседей, итог. Числа соседей не отдаются никогда."""
    other = partner(station)
    target = sci.interferometer.target(session['target'])
    status = session['status']
    out = {
        'status': status, 'target': session['target'], 'target_title': target.title if target else '',
        'mine': status == 'open' and session['numbers'][station] or None,
        'opener_is_me': session['opener'] == station,
        'partner': titles.get(other, other),
        'we_ok': session['ok'][station], 'they_ok': session['ok'][other],
        'tries': session['tries'][station], 'partner_tries': session['tries'][other],
        'left': max(0, session['deadline'] - tick) if status in ACTIVE else 0,
        'result': session_result(sci, session['target']) if status == 'done' else '',
        'sector': target.sector if target else '',
        'reason': REASONS.get(session['reason'], '') if status == 'failed' else '',
        'by': titles.get(session['by'], '') if session.get('by') in titles else '',
    }
    return out
