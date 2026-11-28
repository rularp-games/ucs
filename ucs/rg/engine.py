"""Радар орбиты «Родиния и Гагарин»: чистые функции без Django.

Мир — словарь, который целиком хранится в JSON одной строки игры:

    {"tick": 12, "seq": 3, "assembled": false, "objects": [ {...}, ... ]}

Объект:

    id       — постоянный ключ ("gondwana", "hekata", "meteor-17", "rocket-gondwana-1")
    name     — подпись на радаре
    kind     — station | connector | shuttle | rocket | meteor | veil
    x, y     — координаты; ось y направлена вниз, как на экране
    heading  — курс в градусах: 0 — вверх, по часовой стрелке
    speed    — единиц за шаг (шаг — секунда), может быть отрицательной (реверс)
    follow   — id цели: объект идёт на неё по прямой, не проскакивая
    meet     — что при сближении: concat (стыковка), destroy (уничтожение), miss (проходит мимо)
    group    — стыковочная группа: состыкованные объекты делят положение, курс и скорость
    owner    — станция, запустившая ракету (у остальных объектов None)
    ignore   — id, с которыми объект не сталкивается (ракета не бьёт свою станцию на старте)
    track    — только у объектов Вуали (kind=veil): посты, которые их сопровождают и видят на радаре
    fuel     — только у станций: топливо в процентах; тратится на тягу и повороты (`control`),
               на уклонение от метеоров и разом при гибели «Гекаты» (`tick`); при нуле тяги нет

Правила взяты из прежнего dashboard (`update_base.py`): объект без цели идёт по курсу,
объект с целью — к цели; сближение ближе MEET_DISTANCE даёт уничтожение, если у одного
из пары meet=destroy, ничего — если miss, и стыковку, если у обоих concat. Отличия:
сближение проверяется по отрезку пути за шаг (быстрый объект не проскакивает цель),
скорость ограничена MAX_SPEED, а метеоры убираются по удалению от стыковочного узла.

Объекты Вуали — научные: появляются, когда станция навела на сектор неба прибор, видны только
сопровождающим постам, ни с чем не сталкиваются и не бывают целью ракеты.

Топливо: расход задаёт словарь `fuel` (по умолчанию FUEL, из контента — раздел `fuel` YAML). В связке
тратится топливо той станции, с которой управляют. Мастер управляет без расхода.
"""

from __future__ import annotations

import copy
import math
import random

MEET_DISTANCE = 10          # ближе — объекты встретились
RADAR_RANGE = 380           # радиус обзора поста
MAX_SPEED = 30
MAX_TURN = 45               # градусов за одно нажатие с удержанием
MAX_CATCHUP = 900           # больше шагов за раз не досчитываем (15 минут простоя)
ROCKET_SPEED = 15
METEOR_CLEANUP = 900        # метеор или объект Вуали дальше этого от всех постов убирается
VEIL = 'veil'
EDGE_KINDS = ('station', 'connector', 'shuttle')   # что пост видит отметкой на краю радара, если дальше обзора
# Расход топлива в процентах: thrust — за единицу изменения скорости, turn — за градус поворота,
# meteor — за шаг, пока метеор в обзоре станции (уклонение), hekata — разом при гибели «Гекаты»,
# burn — разом по кнопке пульта «Аварийный расход».
FUEL = {'start': 100.0, 'thrust': 1.0, 'turn': 0.05, 'meteor': 0.04, 'hekata': 40.0, 'burn': 25.0}
NO_FUEL = 'Топлива нет: тяга недоступна, станция дрейфует'

STATIONS = ('gondwana', 'laurasia')
CONNECTOR = 'connector'
POSTS = (*STATIONS, CONNECTOR)
CONTROL_OPS = ('thrust', 'reverse', 'left', 'right')
MASTER_OPS = (*CONTROL_OPS, 'stop')


class EngineError(ValueError):
    """Действие невозможно в текущем мире (цели нет, объект уничтожен и т. п.)."""


# --- построение мира -------------------------------------------------------------------------

def make_object(oid, name, kind, x, y, *, heading=0, speed=0, follow=None, meet='miss',
                owner=None, ignore=()):
    return {
        'id': oid, 'name': name, 'kind': kind,
        'x': float(x), 'y': float(y), 'heading': int(heading) % 360, 'speed': int(speed),
        'follow': follow, 'meet': meet, 'group': oid, 'owner': owner, 'ignore': list(ignore),
    }


def rates(fuel=None):
    return {**FUEL, **(fuel or {})}


def fuel_of(obj, fuel=None):
    """Топливо станции в процентах; у мира, созданного до учёта топлива, — полный бак."""
    if obj is None or obj['kind'] != 'station':
        return None
    return float(obj.get('fuel', rates(fuel)['start']))


def initial_world(posts, fuel=None):
    """Стартовое положение: станции и узел на исходных точках, каждый сам по себе, баки полны.

    `posts` — список словарей {id, name, kind, x, y, heading} из контента.
    """
    objects = [make_object(p['id'], p['name'], p['kind'], p['x'], p['y'], heading=p.get('heading', 0),
                           meet='concat') for p in posts]
    for obj in objects:
        if obj['kind'] == 'station':
            obj['fuel'] = float(rates(fuel)['start'])
    return {'tick': 0, 'seq': 0, 'assembled': False, 'objects': objects}


def docked_world(posts, fuel=None):
    """Состыкованное положение: станции и узел в одной точке узла, одной группой."""
    world = initial_world(posts, fuel)
    hub = find(world, CONNECTOR) or world['objects'][0]
    for obj in world['objects']:
        if obj['kind'] in ('station', 'connector'):
            obj['x'], obj['y'], obj['heading'], obj['speed'] = hub['x'], hub['y'], hub['heading'], 0
            obj['group'] = hub['id']
    world['assembled'] = _assembled(world)
    return world


def find(world, oid):
    for obj in world['objects']:
        if obj['id'] == oid:
            return obj
    return None


def group_of(world, oid):
    obj = find(world, oid)
    if obj is None:
        return []
    return [o for o in world['objects'] if o['group'] == obj['group']]


def _anchor(world):
    """Точка отсчёта для появления объектов: узел, а если его нет — первая станция или начало координат."""
    for oid in (CONNECTOR, *STATIONS):
        obj = find(world, oid)
        if obj:
            return obj['x'], obj['y']
    return 0.0, 0.0


def _next_id(world, prefix):
    world['seq'] = world.get('seq', 0) + 1
    return f"{prefix}-{world['seq']}"


def spawn_hekata(world, name='Геката-1'):
    """Челнок Геката в стороне от узла, как в прежнем пульте: (-200, -180) от узла, неподвижен."""
    world = copy.deepcopy(world)
    if find(world, 'hekata'):
        raise EngineError('Геката уже на радаре')
    ax, ay = _anchor(world)
    world['objects'].append(make_object('hekata', name, 'shuttle', ax - 200, ay - 180, meet='miss'))
    return world


def spawn_unknown_rocket(world, target='hekata', name='Неизвестный объект'):
    """Ракета «ниоткуда» (мастерская): (-300, -200) от узла, идёт на цель со скоростью ROCKET_SPEED."""
    world = copy.deepcopy(world)
    if find(world, target) is None:
        raise EngineError('Цели нет на радаре')
    ax, ay = _anchor(world)
    rid = _next_id(world, 'unknown')
    world['objects'].append(make_object(rid, name, 'rocket', ax - 300, ay - 200, speed=ROCKET_SPEED,
                                        follow=target, meet='destroy'))
    return world


def spawn_meteors(world, rng: random.Random):
    """Поток космических объектов слева сверху от узла: один ведущий и до девяти случайных."""
    world = copy.deepcopy(world)
    ax, ay = _anchor(world)

    def add(x, y, heading, speed):
        mid = _next_id(world, 'meteor')
        world['objects'].append(make_object(mid, f'КО-{rng.randrange(1000, 10000)}', 'meteor', x, y,
                                            heading=heading, speed=speed, meet='miss'))

    # В dashboard курс 60 и 0–90 считались от «вниз» против часовой; здесь это 120 и 90–180.
    add(ax - 300, ay - 200, 120, rng.randrange(10) + 5)
    for _ in range(rng.randrange(10)):
        add(ax - 300 - rng.randrange(250), ay - 200 - rng.randrange(250), 90 + rng.randrange(91),
            rng.randrange(10) + 5)
    return world


def clear_kind(world, kind):
    world = copy.deepcopy(world)
    world['objects'] = [o for o in world['objects'] if o['kind'] != kind]
    return world


def remove(world, oid):
    world = copy.deepcopy(world)
    if find(world, oid) is None:
        raise EngineError('Объекта нет на радаре')
    world['objects'] = [o for o in world['objects'] if o['id'] != oid]
    for obj in world['objects']:
        if obj['follow'] == oid:
            obj['follow'] = None
    return world


def track_veil(world, post, spec, radius=RADAR_RANGE):
    """Пост берёт объект Вуали на сопровождение. Возвращает (мир, появился ли объект заново).

    `spec` — {id, name, bearing, distance, heading, speed}: где объект появляется относительно поста.
    Если объект уже в обзоре поста, пост добавляется к сопровождающим. Если его нет или он ушёл
    из обзора, объект ставится на исходную точку заново (и прежние сопровождающие его теряют).
    """
    world = copy.deepcopy(world)
    origin = find(world, post)
    if origin is None:
        raise EngineError('Станция уничтожена')
    obj = find(world, spec['id'])
    if obj is not None and math.hypot(obj['x'] - origin['x'], obj['y'] - origin['y']) <= radius:
        if post not in obj['track']:
            obj['track'].append(post)
        return world, False
    world['objects'] = [o for o in world['objects'] if o['id'] != spec['id']]
    rad = math.radians(spec['bearing'])
    x = origin['x'] + spec['distance'] * math.sin(rad)
    y = origin['y'] - spec['distance'] * math.cos(rad)
    new = make_object(spec['id'], spec['name'], VEIL, x, y, heading=spec['heading'], speed=spec['speed'],
                      meet='miss')
    new['track'] = [post]
    world['objects'].append(new)
    return world, True


def untrack_veil(world, post, oid):
    """Пост снимает объект с сопровождения; объект без сопровождающих убирается с радара."""
    world = copy.deepcopy(world)
    obj = find(world, oid)
    if obj is None or obj['kind'] != VEIL or post not in obj.get('track', []):
        raise EngineError('Объект не сопровождается')
    obj['track'].remove(post)
    if not obj['track']:
        world['objects'] = [o for o in world['objects'] if o['id'] != oid]
    return world


def tracked(world, post):
    return [o for o in world['objects'] if o['kind'] == VEIL and post in o.get('track', [])]


def undock(world):
    """Расстыковка: каждый объект снова сам по себе, скорости обнуляются."""
    world = copy.deepcopy(world)
    for obj in world['objects']:
        if obj['group'] != obj['id']:
            obj['speed'] = 0
        obj['group'] = obj['id']
    world['assembled'] = False
    return world


# --- управление -------------------------------------------------------------------------------

def control(world, oid, op, n=1, *, master=False, fuel=None):
    """Тяга, реверс, поворот (и «стоп» для мастера). Действует на всю стыковочную группу.

    С поста тратится топливо станции `oid` (в связке — той, с которой управляют): за каждую единицу
    изменения скорости и за каждый градус поворота. Не хватает на всё нажатие — выполняется сколько
    хватило; топлива нет — EngineError, станция дрейфует как шла. Мастер управляет без расхода.
    """
    allowed = MASTER_OPS if master else CONTROL_OPS
    if op not in allowed:
        raise EngineError('Неизвестная команда')
    n = max(1, min(int(n), MAX_TURN if op in ('left', 'right') else 5))
    world = copy.deepcopy(world)
    members = group_of(world, oid)
    if not members:
        raise EngineError('Объекта нет на радаре')
    lead = find(world, oid)
    heading, speed = lead['heading'], lead['speed']
    if op in ('thrust', 'reverse'):
        target = min(MAX_SPEED, speed + n) if op == 'thrust' else max(-MAX_SPEED, speed - n)
        n = abs(target - speed)
    if not master and lead['kind'] == 'station' and n:
        n = _spend(lead, op, n, rates(fuel))
    if op == 'thrust':
        speed = speed + n
    elif op == 'reverse':
        speed = speed - n
    elif op == 'left':
        heading = (heading - n) % 360
    elif op == 'right':
        heading = (heading + n) % 360
    elif op == 'stop':
        speed = 0
    for obj in members:
        obj['heading'], obj['speed'] = heading, speed
        if obj['follow'] and op != 'stop':
            obj['follow'] = None        # мастер взял объект в ручное управление
    return world


def _spend(station, op, n, r):
    """Списать топливо за `n` единиц команды; вернуть, сколько единиц оплачено."""
    unit = r['thrust'] if op in ('thrust', 'reverse') else r['turn']
    if unit <= 0:
        return n
    have = fuel_of(station)
    paid = min(n, int(math.floor(have / unit + 1e-9)))
    if paid <= 0:
        raise EngineError(NO_FUEL)
    station['fuel'] = round(max(0.0, have - paid * unit), 3)
    return paid


def burn_fuel(world, amount, stations=STATIONS):
    """Разовый расход топлива станций (гибель «Гекаты», кнопка пульта). Возвращает мир и события."""
    world = copy.deepcopy(world)
    before = _fuel_levels(world)
    for sid in stations:
        obj = find(world, sid)
        if obj is not None:
            obj['fuel'] = round(max(0.0, fuel_of(obj) - float(amount)), 3)
    return world, _fuel_events(world, before)


def set_fuel(world, station, value):
    """Мастер ставит уровень топлива станции (0–100)."""
    world = copy.deepcopy(world)
    obj = find(world, station)
    if obj is None or obj['kind'] != 'station':
        raise EngineError('Станции нет на радаре')
    obj['fuel'] = float(max(0, min(100, round(float(value), 1))))
    return world


def _fuel_levels(world):
    return {o['id']: fuel_of(o) for o in world['objects'] if o['kind'] == 'station'}


def _fuel_events(world, before):
    """События «топливо на нуле» для станций, у которых оно кончилось с момента `before`."""
    out = []
    for obj in world['objects']:
        if obj['kind'] == 'station' and before.get(obj['id'], 0) > 0 and fuel_of(obj) <= 0:
            out.append({'kind': 'fuel', 'text': f"{obj['name']}: топливо на нуле, тяга недоступна", 'ids': [obj['id']]})
    return out


def meteors_near(world, radius=RADAR_RANGE):
    """Станции, в обзоре которых есть метеор: им нужно уклоняться."""
    meteors = [o for o in world['objects'] if o['kind'] == 'meteor']
    near = set()
    for st in world['objects']:
        if st['kind'] != 'station':
            continue
        if any(math.hypot(m['x'] - st['x'], m['y'] - st['y']) <= radius for m in meteors):
            near.add(st['id'])
    return near


def meteor_alarm(world, radius=RADAR_RANGE):
    """Поток метеоров проходит мимо станций: на всех постах — «маневровые двигатели»."""
    return bool(meteors_near(world, radius))


def launch(world, station, target, *, speed=ROCKET_SPEED):
    """Пуск ракеты с консоли станции по цели на радаре."""
    world = copy.deepcopy(world)
    origin = find(world, station)
    if origin is None:
        raise EngineError('Станция уничтожена')
    goal = find(world, target)
    if goal is None:
        raise EngineError('Цели нет на радаре')
    if goal['kind'] == VEIL:
        raise EngineError('Объект Вуали не может быть целью')
    own = {o['id'] for o in group_of(world, station)}
    if target in own:
        raise EngineError('Это своя группа')
    rid = _next_id(world, f'rocket-{station}')
    number = sum(1 for o in world['objects'] if o.get('owner') == station) + 1
    rocket = make_object(rid, f'Ракета {number}', 'rocket', origin['x'], origin['y'], speed=speed,
                         follow=target, meet='destroy', owner=station, ignore=sorted(own))
    rocket['heading'] = _bearing(origin['x'], origin['y'], goal['x'], goal['y'])
    world['objects'].append(rocket)
    return world, rid


# --- шаг мира ---------------------------------------------------------------------------------

def _bearing(x0, y0, x1, y1):
    if x0 == x1 and y0 == y1:
        return 0
    return round(math.degrees(math.atan2(x1 - x0, -(y1 - y0)))) % 360


def _step_vector(heading, speed):
    rad = math.radians(heading)
    return speed * math.sin(rad), -speed * math.cos(rad)


def _min_distance(a0, a1, b0, b1):
    """Наименьшее расстояние между двумя точками, равномерно идущими a0→a1 и b0→b1 за шаг."""
    px, py = a0[0] - b0[0], a0[1] - b0[1]
    vx = (a1[0] - a0[0]) - (b1[0] - b0[0])
    vy = (a1[1] - a0[1]) - (b1[1] - b0[1])
    vv = vx * vx + vy * vy
    t = 0.0 if vv == 0 else max(0.0, min(1.0, -(px * vx + py * vy) / vv))
    return math.hypot(px + vx * t, py + vy * t)


def _assembled(world):
    hub = find(world, CONNECTOR)
    if hub is None:
        return False
    stations = [find(world, s) for s in STATIONS]
    return all(s is not None and s['group'] == hub['group'] for s in stations)


def tick(world, fuel=None):
    """Один шаг (секунда). Возвращает новый мир и список событий [{kind, text}]."""
    world = copy.deepcopy(world)
    r = rates(fuel)
    objects = world['objects']
    start = {o['id']: (o['x'], o['y']) for o in objects}
    levels = _fuel_levels(world)
    was_alarm = meteor_alarm(world)
    events = []

    # 1. Свободные объекты: группа движется как одно целое по курсу и скорости ведущего.
    moved_groups = set()
    for obj in objects:
        if obj['follow'] or obj['group'] in moved_groups:
            continue
        members = [o for o in objects if o['group'] == obj['group']]
        dx, dy = _step_vector(obj['heading'], obj['speed'])
        nx, ny, heading, speed = obj['x'] + dx, obj['y'] + dy, obj['heading'], obj['speed']
        for m in members:
            m['x'], m['y'], m['heading'], m['speed'] = nx, ny, heading, speed
        moved_groups.add(obj['group'])

    # 2. Объекты с целью идут к её новому положению, не проскакивая.
    by_id = {o['id']: o for o in objects}
    for obj in objects:
        if not obj['follow']:
            continue
        goal = by_id.get(obj['follow'])
        if goal is None:
            obj['follow'] = None
            dx, dy = _step_vector(obj['heading'], obj['speed'])
            obj['x'] += dx
            obj['y'] += dy
            continue
        gx, gy = goal['x'] - obj['x'], goal['y'] - obj['y']
        dist = math.hypot(gx, gy)
        step = abs(obj['speed'])
        obj['heading'] = _bearing(obj['x'], obj['y'], goal['x'], goal['y'])
        if dist <= step or dist == 0:
            obj['x'], obj['y'] = goal['x'], goal['y']
        else:
            obj['x'] += gx / dist * step
            obj['y'] += gy / dist * step

    # 3. Встречи по отрезкам пути.
    gone = set()
    for i, a in enumerate(objects):
        for b in objects[i + 1:]:
            if a['id'] in gone or b['id'] in gone or a['group'] == b['group']:
                continue
            if VEIL in (a['kind'], b['kind']):
                continue
            if b['id'] in a['ignore'] or a['id'] in b['ignore']:
                continue
            d = _min_distance(start[a['id']], (a['x'], a['y']), start[b['id']], (b['x'], b['y']))
            if d >= MEET_DISTANCE:
                continue
            if 'destroy' in (a['meet'], b['meet']):
                gone.update((a['id'], b['id']))
                events.append({'kind': 'destroy', 'text': f"{a['name']} и {b['name']}: уничтожены",
                               'ids': [a['id'], b['id']]})
            elif 'miss' in (a['meet'], b['meet']):
                continue
            else:
                _dock(objects, a, b)
                events.append({'kind': 'dock', 'text': f"{a['name']} и {b['name']}: стыковка",
                               'ids': [a['id'], b['id']]})
    if gone:
        objects[:] = [o for o in objects if o['id'] not in gone]
        for obj in objects:
            if obj['follow'] in gone:
                obj['follow'] = None
    if 'hekata' in gone and r['hekata'] > 0:
        # Обломки челнока: станции уходят аварийным манёвром, топлива уходит много.
        for obj in objects:
            if obj['kind'] == 'station':
                obj['fuel'] = round(max(0.0, fuel_of(obj, fuel) - r['hekata']), 3)
        events.append({'kind': 'fuel', 'text': f"Аварийный манёвр после гибели «Гекаты»: станции потратили "
                                               f"{r['hekata']:g}% топлива", 'ids': []})

    # 4. Метеоры и объекты Вуали, ушедшие далеко от всех постов, убираются.
    posts = [o for o in objects if o['kind'] in ('station', 'connector')]
    if not posts:
        ax, ay = _anchor(world)
        posts = [{'x': ax, 'y': ay}]
    objects[:] = [o for o in objects if o['kind'] not in ('meteor', VEIL)
                  or min(math.hypot(o['x'] - p['x'], o['y'] - p['y']) for p in posts) <= METEOR_CLEANUP]

    # 5. Уклонение от метеоров: пока метеор в обзоре станции, она понемногу тратит топливо.
    near = meteors_near(world)
    if r['meteor'] > 0:
        for obj in objects:
            if obj['id'] in near:
                obj['fuel'] = round(max(0.0, fuel_of(obj, fuel) - r['meteor']), 3)
    alarm = bool(near)
    if alarm != was_alarm:
        events.append({'kind': 'meteor', 'text': 'Метеорный поток у станций: маневровые двигатели' if alarm
                       else 'Метеорный поток прошёл', 'ids': []})
    events.extend(_fuel_events(world, levels))

    was = world.get('assembled', False)
    world['assembled'] = _assembled(world)
    if world['assembled'] and not was:
        events.append({'kind': 'assembled', 'text': 'Родиния-1 собрана: обе станции у узла', 'ids': []})
    world['tick'] = world.get('tick', 0) + 1
    return world, events


def _dock(objects, a, b):
    """Группа b присоединяется к группе a: встаёт в её точку, все останавливаются."""
    old = b['group']
    for o in objects:
        if o['group'] == a['group']:
            o['speed'] = 0
    for o in objects:
        if o['group'] == old:
            o['group'] = a['group']
            o['x'], o['y'], o['heading'], o['speed'] = a['x'], a['y'], a['heading'], 0


def advance(world, steps, fuel=None):
    """Несколько шагов подряд (не больше MAX_CATCHUP). Возвращает мир и все события."""
    events = []
    for _ in range(max(0, min(int(steps), MAX_CATCHUP))):
        world, ev = tick(world, fuel)
        events.extend(ev)
    return world, events


# --- что видит пост ---------------------------------------------------------------------------

def view_center(world, post):
    """Центр обзора: своя станция; у узла — середина между станциями, как в прежнем радаре."""
    if post in STATIONS:
        own = find(world, post)
        if own:
            return own['x'], own['y'], own['heading'], own['speed']
        return None
    present = [find(world, s) for s in STATIONS]
    present = [s for s in present if s]
    if len(present) == 2:
        return ((present[0]['x'] + present[1]['x']) / 2, (present[0]['y'] + present[1]['y']) / 2, 0, 0)
    hub = find(world, CONNECTOR) or (present[0] if present else None)
    if hub:
        return hub['x'], hub['y'], 0, 0
    return None


def display_name(obj, post):
    """Чужая ракета — «Неизвестный объект», своя — «Ракета N»."""
    if obj['kind'] == 'rocket' and obj.get('owner') and obj['owner'] != post:
        return 'Неизвестный объект'
    return obj['name']


def _visible(world, post):
    """Что вообще может видеть пост (без учёта дальности): центр, своя группа и кандидаты [(obj, dx, dy, dist)].

    Своя стыковочная группа станции на радар не выводится. Объект Вуали — только сопровождающим постам.
    """
    center = view_center(world, post)
    if center is None:
        return None, None, []
    cx, cy = center[0], center[1]
    own_group = find(world, post)['group'] if post in STATIONS else None
    out = []
    for obj in world['objects']:
        if own_group and obj['group'] == own_group:
            continue
        if obj['kind'] == VEIL and post not in obj.get('track', []):
            continue
        dx, dy = obj['x'] - cx, obj['y'] - cy
        out.append((obj, dx, dy, math.hypot(dx, dy)))
    return center, own_group, out


KIND_ORDER = {'connector': 0, 'station': 1}


def view(world, post, radius=RADAR_RANGE):
    """Обзор поста: свои координаты (у станции — и топливо), объекты в радиусе и отметки за краем.

    Объекты своей стыковочной группы на радар не выводятся — они перечислены в `docked`.
    Чужая состыкованная группа — одна отметка с `names` (подписи не накладываются друг на друга).
    Объект Вуали виден только постам, которые его сопровождают.
    `beyond` — станции, узел и челнок дальше радиуса: пост видит, в какую сторону и как далеко лететь.
    Метеоры, ракеты и объекты Вуали за краем не показываются.
    """
    center, own_group, seen = _visible(world, post)
    if center is None:
        return {'lost': True, 'me': None, 'docked': [], 'objects': [], 'beyond': []}
    cx, cy, heading, speed = center
    docked = [o['name'] for o in world['objects']
              if own_group and o['group'] == own_group and o['id'] != post]
    objects, beyond, groups = [], [], {}
    seen = sorted(seen, key=lambda t: KIND_ORDER.get(t[0]['kind'], 2))
    for obj, dx, dy, dist in seen:
        far = dist > radius
        if far and obj['kind'] not in EDGE_KINDS:
            continue
        name = display_name(obj, post)
        entry = groups.get(obj['group'])
        if entry is not None:                       # тот же модуль связки: одна отметка на всю связку
            entry.setdefault('names', [entry['name']]).append(name)
            entry.setdefault('ids', [entry['id']]).append(obj['id'])
            continue
        entry = {
            'id': obj['id'], 'name': name, 'kind': obj['kind'],
            'dx': round(dx, 1), 'dy': round(dy, 1), 'dist': round(dist),
            'bearing': _bearing(0, 0, dx, dy), 'own': obj.get('owner') == post,
        }
        groups[obj['group']] = entry
        (beyond if far else objects).append(entry)
    for entry in groups.values():
        if 'names' in entry:
            entry['name'] = ' + '.join(entry['names'])
    objects.sort(key=lambda o: o['dist'])
    beyond.sort(key=lambda o: o['dist'])
    me = {'x': round(cx), 'y': round(cy), 'heading': heading, 'speed': speed}
    if post in STATIONS:
        me['fuel'] = round(fuel_of(find(world, post)))
    return {'lost': False, 'me': me, 'docked': docked, 'objects': objects, 'beyond': beyond}


def targets(world, station, radius=RADAR_RANGE):
    """Цели для консоли: каждый объект в обзоре станции отдельно, кроме своих ракет и объектов Вуали."""
    _, _, seen = _visible(world, station)
    out = []
    for obj, dx, dy, dist in seen:
        if dist > radius or obj['kind'] == VEIL or obj.get('owner') == station:
            continue
        out.append({'id': obj['id'], 'name': display_name(obj, station), 'kind': obj['kind'],
                    'dx': round(dx, 1), 'dy': round(dy, 1), 'dist': round(dist),
                    'bearing': _bearing(0, 0, dx, dy), 'own': False})
    out.sort(key=lambda o: o['dist'])
    return out
