"""Операции над сеансом: мир радара и топливо, звук, служебный раздел (консоль ракет), наука на планшетах,
лента ЦУП, журнал.

Любая запись мира идёт через `_commit`: прочитать игру, досчитать прошедшие шаги, применить
действие, записать с проверкой `version`. Проигравший гонку перечитывает и повторяет.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import random
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import cup, engine, loader, science
from .models import Analysis, Channel, Console, Event, Game, Message, Report, Session

COMMIT_RETRIES = 12
TICK = timedelta(seconds=1)
EVENT_LIMIT = 40


class ActionError(ValueError):
    """Действие отклонено: текст показывается мастеру или на планшете."""


def content_of(game: Game) -> loader.Content:
    return loader.load(game.content_name)


def log(game: Game, kind: str, text: str) -> None:
    Event.objects.create(game=game, kind=kind, text=text[:300])


# --- сеанс ------------------------------------------------------------------------------------

@transaction.atomic
def create_game(title: str, content_name: str = loader.DEFAULT_CONTENT) -> Game:
    content = loader.load(content_name)
    game = Game.objects.create(title=title, content_name=content_name,
                               world=engine.initial_world(content.engine_posts(), content.fuel))
    for name in content.channels:
        Channel.objects.create(game=game, name=name)
    for station, cfg in content.consoles.items():
        Console.objects.create(game=game, station=station, code=cfg['code'], rockets=cfg['rockets'],
                               deputy_key=cfg['deputy_key'])
    log(game, 'game', 'Сеанс создан, стартовое положение')
    return game


def _pending_steps(game: Game, now):
    if not game.running or game.tick_at is None:
        return 0, game.tick_at
    steps = int((now - game.tick_at) / TICK)
    if steps <= 0:
        return 0, game.tick_at
    if steps > engine.MAX_CATCHUP:
        return engine.MAX_CATCHUP, now
    return steps, game.tick_at + steps * TICK


def _commit(game_id: int, action=None, *, running=None):
    """Досчитать шаги и применить `action(world) -> (world, events, result)`.

    `running` (True/False) заодно запускает или останавливает радар. Возвращает (game, result).
    """
    for _ in range(COMMIT_RETRIES):
        game = Game.objects.get(pk=game_id)
        now = timezone.now()
        steps, tick_at = _pending_steps(game, now)
        world, events = engine.advance(game.world, steps, content_of(game).fuel)
        result = None
        if action is not None:
            world, more, result = action(world)
            events = [*events, *more]
        fields = {'world': world, 'version': game.version + 1, 'tick_at': tick_at}
        if running is not None:
            fields['running'] = running
            fields['tick_at'] = now if running else None
        if steps == 0 and action is None and running is None:
            return game, None
        updated = Game.objects.filter(pk=game.pk, version=game.version).update(**fields)
        if updated:
            for name, value in fields.items():
                setattr(game, name, value)
            for ev in events:
                log(game, ev['kind'], ev['text'])
            return game, result
    raise ActionError('Сервер занят, повторите')


def sync(game: Game) -> Game:
    """Досчитать мир до текущего момента (опрос планшета или пульта)."""
    game, _ = _commit(game.pk)
    return game


# --- управление и консоли ---------------------------------------------------------------------

def control(game: Game, post: str, op: str, n: int = 1, *, master: bool = False) -> Game:
    """Тяга и повороты. С поста тратится топливо этой станции (в связке — того, кто управляет)."""
    if not master and post not in engine.STATIONS:
        raise ActionError('С этого поста не управляют')
    fuel = content_of(game).fuel

    def act(world):
        try:
            new = engine.control(world, post, op, n, master=master, fuel=fuel)
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        return new, engine._fuel_events(new, engine._fuel_levels(world)), None

    game, _ = _commit(game.pk, act)
    return game


def console_for(game: Game, station: str) -> Console:
    return Console.objects.get(game=game, station=station)


ACCESS = {'commander': 'кодом командира', 'deputy': 'вторым ключом замкома'}


def check_access(game: Game, station: str, code: str) -> str | None:
    """Служебный раздел станции открывается кодом консоли (командир) или вторым ключом (замком).

    Возвращает 'commander', 'deputy' или None. Каждая попытка — в журнал пульта.
    """
    console = console_for(game, station)
    code = str(code or '').strip()
    by = 'commander' if code == console.code else ('deputy' if code == console.deputy_key else None)
    name = content_of(game).post(station).title
    if by:
        log(game, 'console', f'Служебный доступ {name}: открыт {ACCESS[by]}')
    else:
        log(game, 'console', f'Служебный доступ {name}: неверный код')
    return by


def check_code(game: Game, station: str, code: str) -> bool:
    return check_access(game, station, code) is not None


def launch(game: Game, station: str, target: str) -> Game:
    """Пуск с консоли: списать ракету и выпустить её. Цели нет — ракета возвращается."""
    console = console_for(game, station)
    if not Console.objects.filter(pk=console.pk, rockets__gt=0).update(rockets=F('rockets') - 1):
        raise ActionError('Ракет нет')
    name = content_of(game).post(station).title

    def act(world):
        goal = engine.find(world, target)
        try:
            new, rid = engine.launch(world, station, target)
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        return new, [{'kind': 'launch', 'text': f'ПУСК с консоли {name} по цели «{goal["name"]}»'}], rid

    try:
        game, _ = _commit(game.pk, act)
    except ActionError:
        Console.objects.filter(pk=console.pk).update(rockets=F('rockets') + 1)
        raise
    return game


def set_rockets(game: Game, station: str, delta: int) -> None:
    console = console_for(game, station)
    console.rockets = max(0, console.rockets + delta)
    console.save(update_fields=['rockets'])
    log(game, 'master', f'Ракет на консоли {content_of(game).post(station).title}: {console.rockets}')


def set_code(game: Game, station: str, code: str) -> None:
    code = code.strip()
    if not loader.CODE.match(code):
        raise ActionError('Код — от 3 до 8 цифр')
    if code == console_for(game, station).deputy_key:
        raise ActionError('Код консоли не должен совпадать со вторым ключом')
    Console.objects.filter(game=game, station=station).update(code=code)
    log(game, 'master', f'Код консоли {content_of(game).post(station).title} изменён')


def set_deputy_key(game: Game, station: str, key: str) -> None:
    key = key.strip()
    if not loader.CODE.match(key):
        raise ActionError('Второй ключ — от 3 до 8 цифр')
    if key == console_for(game, station).code:
        raise ActionError('Второй ключ не должен совпадать с кодом консоли')
    Console.objects.filter(game=game, station=station).update(deputy_key=key)
    log(game, 'master', f'Второй ключ консоли {content_of(game).post(station).title} изменён')


def lock_consoles(game: Game) -> None:
    Game.objects.filter(pk=game.pk).update(console_lock=F('console_lock') + 1)
    game.refresh_from_db(fields=['console_lock'])
    log(game, 'master', 'Консоли заперты')


# --- сцены мастера ----------------------------------------------------------------------------

def scene(game: Game, name: str, rng: random.Random | None = None) -> Game:
    content = content_of(game)
    rng = rng or random.Random()
    builders = {
        'reset': lambda w: engine.initial_world(content.engine_posts(), content.fuel),
        'docked': lambda w: _keep_fuel(engine.docked_world(content.engine_posts(), content.fuel), w),
        'hekata': engine.spawn_hekata,
        'unknown_rocket': engine.spawn_unknown_rocket,
        'meteors': lambda w: engine.spawn_meteors(w, rng),
        'meteors_clear': lambda w: engine.clear_kind(w, 'meteor'),
        'veil_clear': lambda w: engine.clear_kind(w, engine.VEIL),
        'undock': engine.undock,
    }
    if name not in builders:
        raise ActionError('Неизвестная сцена')

    def act(world):
        try:
            new = builders[name](world)
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        if name in ('reset', 'docked'):
            new['seq'] = world.get('seq', 0)
            new['tick'] = world.get('tick', 0)
        return new, [{'kind': 'scene', 'text': f'Сцена: {loader.SCENE_LABELS[name]}'}], None

    game, _ = _commit(game.pk, act)
    return game


def _keep_fuel(new, old):
    """Состыкованное положение ставится по ходу игры: топливо станций остаётся каким было."""
    for obj in new['objects']:
        prev = engine.find(old, obj['id'])
        if obj['kind'] == 'station' and prev is not None:
            obj['fuel'] = engine.fuel_of(prev)
    return new


# --- топливо ----------------------------------------------------------------------------------

def burn_fuel(game: Game, amount: float | None = None) -> Game:
    """Аварийный расход топлива обеих станций разом (кнопка пульта; по умолчанию fuel.burn из YAML)."""
    amount = content_of(game).fuel['burn'] if amount is None else float(amount)

    def act(world):
        new, events = engine.burn_fuel(world, amount)
        return new, [{'kind': 'fuel', 'text': f'Топливо: аварийный расход {amount:g}% на станциях'}, *events], None

    game, _ = _commit(game.pk, act)
    return game


def set_fuel(game: Game, station: str, value) -> Game:
    """Мастер ставит уровень топлива станции. Значение — проценты, можно со знаком: «+10», «-10»."""
    raw = ('' if value is None else str(value)).strip().replace(',', '.')
    relative = raw[:1] in ('+', '-')
    try:
        number = float(raw)
    except ValueError:
        raise ActionError('Топливо — число от 0 до 100') from None
    if not relative and not 0 <= number <= 100:
        raise ActionError('Топливо — число от 0 до 100')
    if station not in engine.STATIONS:
        raise ActionError('Топливо есть только у станций')
    name = content_of(game).post(station).title

    def act(world):
        obj = engine.find(world, station)
        if obj is None:
            raise ActionError('Станции нет на радаре')
        level = engine.fuel_of(obj) + number if relative else number
        new = engine.set_fuel(world, station, level)
        text = f'Топливо {name}: {engine.fuel_of(engine.find(new, station)):g}%'
        return new, [{'kind': 'master', 'text': text}], None

    game, _ = _commit(game.pk, act)
    return game


def remove_object(game: Game, oid: str) -> Game:
    def act(world):
        obj = engine.find(world, oid)
        try:
            new = engine.remove(world, oid)
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        return new, [{'kind': 'master', 'text': f'Убран с радара: {obj["name"]}'}], None

    game, _ = _commit(game.pk, act)
    return game


def set_running(game: Game, running: bool) -> Game:
    game, _ = _commit(game.pk, running=running)
    log(game, 'master', 'Радар идёт' if running else 'Радар на паузе')
    return game


# --- звук -------------------------------------------------------------------------------------

def play(game: Game, key: str, channel: str | None = None) -> Channel:
    sound = content_of(game).sound(key)
    if sound is None:
        raise ActionError('Неизвестный звук')
    channel = channel or sound.channel
    row = Channel.objects.filter(game=game, name=channel).first()
    if row is None:
        raise ActionError('Неизвестный канал')
    Channel.objects.filter(pk=row.pk).update(sound=key, started_at=timezone.now(), revision=F('revision') + 1)
    row.refresh_from_db()
    log(game, 'sound', f'▶ {sound.title} — {content_of(game).channels[channel]}')
    return row


def stop(game: Game, channel: str) -> None:
    rows = Channel.objects.filter(game=game)
    if channel != 'all':
        rows = rows.filter(name=channel)
        if not rows.exists():
            raise ActionError('Неизвестный канал')
    rows.update(sound='', started_at=None, revision=F('revision') + 1)
    label = 'все каналы' if channel == 'all' else content_of(game).channels[channel]
    log(game, 'sound', f'■ Тишина — {label}')


def channel_state(game: Game, names) -> dict:
    content = content_of(game)
    out = {}
    for row in Channel.objects.filter(game=game, name__in=names):
        sound = content.sound(row.sound) if row.sound else None
        out[row.name] = {
            'revision': row.revision,
            'sound': row.sound,
            'title': sound.title if sound else '',
            'file': sound.file if sound else '',
            'loop': bool(sound and sound.loop),
            'started_ms': int(row.started_at.timestamp() * 1000) if row.started_at and sound else None,
        }
    return out


def set_radio(game: Game, key: str) -> None:
    """Фоновое радио: программа с начала (тот же ключ — перезапуск) или off — выключить."""
    radio = content_of(game).radio
    if key in ('', 'off'):
        fields = {'radio': '', 'radio_at': None}
        text = 'Радио выключено'
    else:
        program = radio.program(key) if radio else None
        if program is None:
            raise ActionError('Неизвестная программа радио')
        fields = {'radio': key, 'radio_at': timezone.now()}
        text = f'Радио: {program.title} — с начала'
    Game.objects.filter(pk=game.pk).update(**fields)
    for name, value in fields.items():
        setattr(game, name, value)
    log(game, 'sound', text)


def radio_state(game: Game, post: str) -> dict:
    """Что играет фоном на посту: файл и момент включения. Названия программы планшет не получает."""
    radio = content_of(game).radio
    program = radio.program(game.radio) if radio and game.radio else None
    file = program.files.get(post, '') if program else ''
    return {
        'file': file,
        'started_ms': int(game.radio_at.timestamp() * 1000) if file and game.radio_at else None,
        'volume': radio.volume if radio else 1,
        'duck': radio.duck if radio else 1,
    }


def radio_master(game: Game) -> dict:
    radio = content_of(game).radio
    program = radio.program(game.radio) if radio and game.radio else None
    titles = content_of(game).titles()
    return {
        'key': program.key if program else '',
        'title': program.title if program else '',
        'started_ms': int(game.radio_at.timestamp() * 1000) if program and game.radio_at else None,
        'posts': [titles[p] for p in titles if program and p in program.files],
    }


# --- состояние для страниц --------------------------------------------------------------------

def now_ms() -> int:
    return int(timezone.now().timestamp() * 1000)


def _rev(data) -> str:
    """Короткая подпись содержимого: планшет присылает её обратно, и неизменное не передаётся заново."""
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _unless_same(data: dict, have: str | None) -> dict:
    """Тяжёлая часть ответа (лента ЦУП, бланки) уходит, только если у планшета другая её версия."""
    rev = _rev(data)
    if have and have == rev:
        return {'rev': rev, 'same': True}
    return {**data, 'rev': rev}


def alarm_state(game: Game) -> dict | None:
    """Метеорный поток в обзоре станций при идущем радаре: всем постам — звук «маневровые двигатели»."""
    if not game.running or not engine.meteor_alarm(game.world):
        return None
    sound = content_of(game).alarm
    return {'sound': sound.key, 'title': sound.title, 'file': sound.file}


def post_state(game: Game, post: str, *, console_open=None, opened=frozenset(), have=None) -> dict:
    """Состояние планшета.

    `console_open` — служебный раздел открыт на этом планшете: 'commander' (кодом консоли), 'deputy'
    (вторым ключом) или None; True — как 'commander'. `opened` — шифровки, открытые на этом планшете.
    `have` — версии ленты и бланков, которые у планшета уже есть ({'cup': rev, 'docs': rev}).
    """
    have = have or {}
    if console_open is True:
        console_open = 'commander'
    game = sync(game)
    if post in engine.STATIONS:
        science_tick(game)
    radar = engine.view(game.world, post)
    state = {
        'now_ms': now_ms(),
        'running': game.running,
        'version': game.version,
        'radar': radar,
        'range': engine.RADAR_RANGE,
        'audio': channel_state(game, ('all', post)),
        'alarm': alarm_state(game),
        'radio': radio_state(game, post),
    }
    if post in engine.STATIONS:
        # Закрытый раздел — без единого поля о ракетах: снаружи он «Служебный доступ».
        state['console'] = {'open': bool(console_open)}
        if console_open:
            console = console_for(game, post)
            state['console'].update(rockets=console.rockets, by=console_open,
                                    targets=engine.targets(game.world, post))
            # Режим «Наземная цель» — только при открытом разделе, без списка секторов и без ключей.
            # need — какой ключ подтверждает пуск: другой, не тот, которым открыли раздел.
            state['console']['strike'] = {'enabled': game.strike_enabled, 'done': console.strike_at is not None,
                                          'code': content_of(game).strike.code,
                                          'need': 'deputy' if console_open == 'commander' else 'commander'}
        state['science'] = science_state(game, post, radar, have=have.get('docs'))
    state['cup'] = _unless_same(cup_state(game, post, opened), have.get('cup'))
    return state


def master_state(game: Game) -> dict:
    game = sync(game)
    science_tick(game)
    content = content_of(game)
    objects = []
    fuel = {}
    for obj in game.world.get('objects', []):
        objects.append({
            'id': obj['id'], 'name': obj['name'], 'kind': obj['kind'],
            'x': round(obj['x']), 'y': round(obj['y']), 'heading': obj['heading'], 'speed': obj['speed'],
            'follow': obj['follow'], 'group': obj['group'], 'owner': obj.get('owner'),
        })
        if obj['kind'] == 'station':
            objects[-1]['fuel'] = round(engine.fuel_of(obj), 1)
            fuel[obj['id']] = objects[-1]['fuel']
    hub = engine.find(game.world, engine.CONNECTOR)
    consoles = {}
    for c in Console.objects.filter(game=game):
        region = cup.strike_region(content.strike, c.station, c.strike_sector) if c.strike_sector else None
        consoles[c.station] = {
            'rockets': c.rockets, 'code': c.code, 'deputy_key': c.deputy_key,
            'strike': {'sector': c.strike_sector, 'region': region or '',
                       'at': c.strike_at.isoformat()} if c.strike_at else None}
    events = [{'at': e.at.isoformat(), 'kind': e.kind, 'text': e.text}
              for e in Event.objects.filter(game=game)[:EVENT_LIMIT]]
    return {
        'now_ms': now_ms(),
        'running': game.running,
        'assembled': game.world.get('assembled', False),
        'tick': game.world.get('tick', 0),
        'center': {'x': round(hub['x']), 'y': round(hub['y'])} if hub else None,
        'range': engine.RADAR_RANGE,
        'objects': objects,
        'audio': channel_state(game, content.channels.keys()),
        'radio': radio_master(game),
        'consoles': consoles,
        'events': events,
        'science': master_science(game),
        'cup': master_cup(game),
        'link_down': game.link_down,
        'strike_enabled': game.strike_enabled,
        'fuel': fuel,
        'alarm': alarm_state(game),
        'meteors': sum(1 for o in game.world.get('objects', []) if o['kind'] == 'meteor'),
        'spectro': spectro_edit(game),
        'sample_types': sample_types_edit(game),
    }


# --- наука: общее -----------------------------------------------------------------------------

def _sci(game: Game) -> loader.Science:
    """Наука сеанса: из YAML, а спектрометр и типы образцов — с правкой мастера, если она есть."""
    sci = content_of(game).science
    if game.spectro:
        try:
            sci = dataclasses.replace(sci, spectrometer=loader.with_minerals(sci.spectrometer, game.spectro))
        except loader.ContentError:
            pass
    if game.sample_types:
        try:
            sci = dataclasses.replace(sci, sample_types=loader.with_sample_types(sci.sample_types, game.sample_types))
        except loader.ContentError:
            pass
    return sci


def sample_types_edit(game: Game) -> dict:
    """Для правки на пульте: все цвета с текущим типом (пустое название — цвет без типа), правлено ли."""
    st = _sci(game).sample_types
    return {'custom': bool(game.sample_types), 'threshold': st.threshold,
            'rows': [{'color': c.key, 'title': c.title, 'swatch': c.color,
                      'name': st.types[c.key].name if c.key in st.types else '',
                      'valuable': c.key in st.types and st.types[c.key].valuable} for c in st.colors]}


def set_sample_types(game: Game, data) -> None:
    """Мастер задаёт типы экземпляров (цвет → тип) на этот сеанс; None — вернуть YAML.

    Меняет форму донесения на планшетах и сверку новых донесений; вердикты поданных остаются.
    """
    if data is not None:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                raise ActionError('Неверные данные') from None
        try:
            st = loader.with_sample_types(content_of(game).science.sample_types, data)
        except loader.ContentError as exc:
            raise ActionError(str(exc)) from exc
        data = loader.sample_types_data(st)
    Game.objects.filter(pk=game.pk).update(sample_types=data or {})
    game.sample_types = data or {}
    if data:
        names = ', '.join(f'{c.title.lower()} — {st.types[c.key].name}' for c in st.colors if c.key in st.types)
        log(game, 'master', f'Типы образцов изменены на сеанс: {names}')
    else:
        log(game, 'master', 'Типы образцов — как в YAML')


def spectro_edit(game: Game) -> dict:
    """Для правки на пульте: цвета, станции, текущий список минералов и таблицы, правлено ли."""
    spectro = _sci(game).spectrometer
    return {'colors': [{'key': c.key, 'title': c.title, 'color': c.color} for c in spectro.colors],
            'stations': _titles(game), 'custom': bool(game.spectro), **loader.minerals_data(spectro)}


def set_spectro(game: Game, data) -> None:
    """Мастер меняет список минералов и таблицы станций на этот сеанс; None — вернуть YAML.

    Меняются анализы и сверка с ключом с этого момента: вердикты уже поданных донесений остаются.
    """
    if data is not None:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                raise ActionError('Неверные данные') from None
        try:
            spectro = loader.with_minerals(content_of(game).science.spectrometer, data)
        except loader.ContentError as exc:
            raise ActionError(str(exc)) from exc
        data = loader.minerals_data(spectro)
    Game.objects.filter(pk=game.pk).update(spectro=data or {})
    game.spectro = data or {}
    log(game, 'master', 'Спектрометр: минералы и таблицы изменены на сеанс' if data
        else 'Спектрометр: минералы и таблицы — как в YAML')


def _title(game: Game, station: str) -> str:
    return content_of(game).post(station).title


def _titles(game: Game) -> dict:
    return {s: _title(game, s) for s in engine.STATIONS}


def _tick(game: Game) -> int:
    return int(game.world.get('tick', 0))


def _station(game: Game, station: str) -> None:
    if station not in engine.STATIONS:
        raise ActionError('Научные приборы есть только на станциях')


def science_tick(game: Game) -> None:
    """Ленивые переходы по шагам радара: донесения уходят в окно связи, просроченный сеанс срывается."""
    flush_reports(game)
    _expire_session(game)


def _window(game: Game, sci, tick: int) -> dict:
    """Окно связи; при обрыве — закрыто и помечено `down`."""
    if game.link_down:
        return {'open': False, 'left': 0, 'down': True}
    return {**science.window_state(sci.window, game.comm_shift, tick), 'down': False}


def _clock(ticks: int) -> str:
    return f'{ticks // 60}:{ticks % 60:02d}'


def board_time(ticks) -> str:
    """Бортовое время бланка: Т+ч:мм:сс хода радара."""
    if ticks is None:
        return ''
    ticks = int(ticks)
    return f'Т+{ticks // 3600}:{ticks // 60 % 60:02d}:{ticks % 60:02d}'


def _lock_game(game: Game) -> None:
    """Очередь на запись в игру до конца транзакции: проверка и создание строки идут без соседей.

    Вызывается первым запросом внутри `transaction.atomic()`. Пустой UPDATE, а не `select_for_update`:
    он блокирует и в PostgreSQL, и в SQLite, где `select_for_update` ничего не делает.
    """
    Game.objects.filter(pk=game.pk).update(version=F('version'))


def _next_number(model, game: Game, station: str) -> int:
    """Следующий номер бланка. Только под `_lock_game`, иначе два бланка получат один номер."""
    return (model.objects.filter(game=game, station=station).order_by('-number').values_list('number', flat=True)
            .first() or 0) + 1


def analysis_no(sci, station: str, number: int) -> str:
    return f'СА-{sci.paperwork.prefix[station]}-{number:03d}'


def report_no(sci, station: str, number: int) -> str:
    return f'Д-{sci.paperwork.prefix[station]}-{number:03d}'


def outgoing_no(sci, station: str, number: int, kind: str) -> str:
    """Исходящий номер бланка: свой счёт у актов и донесений станции."""
    base = 1400 if kind == 'report' else 700
    return f'Исх. № {base + number}/{sci.paperwork.prefix[station]}'


# --- донесения --------------------------------------------------------------------------------

def _report_label(game: Game, r: Report) -> str:
    spec = _sci(game).kinds[r.kind]
    text = f'{spec.title}, {r.key}, {spec.conclusion(r.conclusion)}'
    if r.value is not None and spec.value:
        text += f', {spec.value.title.lower()} {r.value}'
    if r.counts:
        text += f' ({science.counts_text(_sci(game).sample_types, r.counts)})'
    return text


def _report(game: Game, rid, **filters) -> Report:
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        raise ActionError('Донесения нет') from None
    report = Report.objects.filter(pk=rid, game=game, **filters).first()
    if report is None:
        raise ActionError('Донесения нет')
    return report


def flush_reports(game: Game) -> int:
    """Донесения в очереди, дождавшиеся окна связи, уходят. Возвращает, сколько ушло.

    Без связи с поверхностью очередь ждёт. После восстановления окно ищется не раньше шага восстановления.
    """
    if game.link_down:
        return 0
    sci = _sci(game)
    tick = _tick(game)
    sent = 0
    for r in Report.objects.filter(game=game, status='queued'):
        at = science.first_open_tick(sci.window, game.comm_shift, max(r.queued_tick, game.link_tick), tick)
        if at is None:
            continue
        if Report.objects.filter(pk=r.pk, status='queued').update(status='sent', sent_tick=at,
                                                                     sent_at=timezone.now()):
            sent += 1
            log(game, 'report', f'{_title(game, r.station)}: донесение ушло на поверхность — '
                                f'{_report_label(game, r)} ({r.signer})')
    return sent


def create_report(game: Game, station: str, kind: str, key: str, conclusion: str, value, signer: str,
                  replaces: int | None = None, counts: dict | None = None) -> Report:
    """Донесение в очередь. Для минералов `counts` — подсчёт экземпляров по цветам {цвет: число}."""
    _station(game, station)
    game = sync(game)
    sci = _sci(game)
    try:
        key, value = science.check_report(sci, kind, key, conclusion, value, signer)
        counts = science.check_counts(sci.sample_types, counts) if kind == 'minerals' else {}
    except science.ScienceError as exc:
        raise ActionError(str(exc)) from exc
    with transaction.atomic():
        _lock_game(game)
        if replaces:
            old = _report(game, replaces, station=station)
            if not Report.objects.filter(pk=old.pk, status='queued').update(status='withdrawn'):
                raise ActionError('Прежнее донесение уже ушло, заменить нельзя')
        report = Report.objects.create(
            game=game, station=station, kind=kind, key=key, conclusion=conclusion, value=value, counts=counts,
            signer=signer, verdict=science.judge(sci, kind, key, conclusion, value, counts), queued_tick=_tick(game),
            number=_next_number(Report, game, station))
    verb = 'заменено' if replaces else 'в очереди'
    log(game, 'report', f'{_title(game, station)}: донесение {verb} — {_report_label(game, report)} ({signer})')
    return report


def withdraw_report(game: Game, station: str, rid) -> None:
    _station(game, station)
    report = _report(game, rid, station=station)
    if not Report.objects.filter(pk=report.pk, status='queued').update(status='withdrawn'):
        raise ActionError('Донесение уже ушло, отозвать нельзя')
    log(game, 'report', f'{_title(game, station)}: донесение отозвано — {_report_label(game, report)}')


def set_verdict(game: Game, rid, verdict: str) -> None:
    if verdict not in science.VERDICTS:
        raise ActionError('Неизвестный вердикт')
    report = _report(game, rid)
    report.master_verdict = '' if verdict == report.verdict else verdict
    report.save(update_fields=['master_verdict'])
    log(game, 'master', f'Вердикт мастера: {science.VERDICTS[verdict]} — {_title(game, report.station)}, '
                        f'{_report_label(game, report)}')


def report_news(game: Game, rid, sound: str = '') -> None:
    """Новость по донесению: звук на все посты (по умолчанию — новость типа донесения)."""
    report = _report(game, rid)
    sound = sound or _sci(game).kinds[report.kind].news
    play(game, sound, 'all')
    report.news, report.news_at = sound, timezone.now()
    report.save(update_fields=['news', 'news_at'])
    log(game, 'report', f'{_title(game, report.station)}: новость по донесению — {content_of(game).sound(sound).title}')


def window_now(game: Game) -> None:
    """Мастер открывает окно связи на текущем шаге радара. Без связи с поверхностью окна нет."""
    game = sync(game)
    if game.link_down:
        raise ActionError('Нет связи с поверхностью: окно связи не открыть. Сначала восстановите связь')
    shift = science.shift_to_open(_sci(game).window, _tick(game))
    Game.objects.filter(pk=game.pk).update(comm_shift=shift)
    game.comm_shift = shift
    log(game, 'master', 'Окно связи открыто сейчас')
    flush_reports(game)


# --- спектрометр ------------------------------------------------------------------------------

def _reading(game: Game, a: Analysis, sci=None) -> dict:
    """Акт анализа: показания спектрометра и реквизиты бланка (номер, борт-время, исходящий)."""
    sci = sci or _sci(game)
    partner = a.matched and Analysis.objects.filter(game=game, sample=a.sample, matched=True).exclude(
        station=a.station).exists()
    out = science.reading(sci.spectrometer, a.station, a.sample, a.counts, a.shape, matched=a.matched,
                          partner_matched=partner)
    out['id'] = a.pk
    out['doc'] = {'no': analysis_no(sci, a.station, a.number), 'time': board_time(a.tick),
                  'out': outgoing_no(sci, a.station, a.number, 'analysis')}
    return out


def analyze(game: Game, station: str, sample: str, counts: dict, shape: str) -> dict:
    _station(game, station)
    game = sync(game)
    sci = _sci(game)
    spectro = sci.spectrometer
    if not science.code_matches(sci.kinds['minerals'].code, sample):
        raise ActionError('Введите номер образца')
    if spectro.shape(shape) is None:
        raise ActionError('Отметьте форму образца')
    clean = {}
    for c in spectro.colors:
        try:
            n = int(counts.get(c.key, 0) or 0)
        except (TypeError, ValueError):
            n = -1
        if not 0 <= n <= 99:
            raise ActionError(f'{c.title}: от 0 до 99')
        clean[c.key] = n
    name = _title(game, station)
    if sample not in spectro.samples:
        log(game, 'science', f'{name}, спектрометр: образец №{sample} не зарегистрирован')
        raise ActionError(f'Образец №{sample} не зарегистрирован: проверьте бирку')
    matched = science.counts_match(spectro, sample, clean)
    with transaction.atomic():
        _lock_game(game)
        a = Analysis.objects.create(game=game, station=station, sample=sample, counts=clean, shape=shape,
                                    matched=matched, tick=_tick(game), number=_next_number(Analysis, game, station))
    log(game, 'science', f'{name}, спектрометр: {analysis_no(sci, station, a.number)}, образец №{sample}, '
                         f'{spectro.shape(shape).title.lower()} — ' + ('спектр сошёлся' if matched else 'спектр не сошёлся'))
    return _reading(game, a, sci)


# --- объекты Вуали ----------------------------------------------------------------------------

def track(game: Game, station: str, sector: str) -> dict:
    """Навести прибор на сектор неба. Объект Вуали появляется на радаре станции."""
    _station(game, station)
    sci = _sci(game)
    if not science.code_matches(sci.kinds['objects'].code, sector):
        raise ActionError('Введите все цифры сектора')
    spec = sci.veil.object(sector)
    name = _title(game, station)

    def act(world):
        if spec is None or station in spec.hidden_for:
            why = ' (объект скрыт для этой станции)' if spec else ''
            return world, [{'kind': 'science', 'text': f'{name}: наведение на {sector} — пусто{why}'}], \
                {'found': False}
        already = [o['id'] for o in engine.tracked(world, station)]
        if spec.id not in already and len(already) >= sci.veil.max_tracked:
            raise ActionError(f'Сопровождается не больше {sci.veil.max_tracked}: снимите один объект')
        try:
            new, fresh = engine.track_veil(world, station, spec.as_engine())
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        return new, [{'kind': 'science', 'text': f'{name}: сопровождение {spec.name} ({sector})'}], \
            {'found': True, 'name': spec.name}

    _, result = _commit(game.pk, act)
    return result


def untrack(game: Game, station: str, oid: str) -> None:
    _station(game, station)
    name = _title(game, station)

    def act(world):
        obj = engine.find(world, oid)
        try:
            new = engine.untrack_veil(world, station, oid)
        except engine.EngineError as exc:
            raise ActionError(str(exc)) from exc
        return new, [{'kind': 'science', 'text': f'{name}: снято сопровождение {obj["name"]}'}], None

    _commit(game.pk, act)


# --- интерферометр ----------------------------------------------------------------------------

def _active_session(game: Game):
    return Session.objects.filter(game=game, status__in=science.ACTIVE).first()


def _save_session(game: Game, row: Session, change, *, retries=COMMIT_RETRIES):
    """Применить `change(data) -> (data, result)` со сравнением версии сеанса."""
    for _ in range(retries):
        try:
            data, result = change(row.data)
        except science.ScienceError as exc:
            raise ActionError(str(exc)) from exc
        if Session.objects.filter(pk=row.pk, version=row.version).update(
                data=data, status=data['status'], version=row.version + 1, updated_at=timezone.now()):
            row.data, row.status, row.version = data, data['status'], row.version + 1
            return row, result
        row.refresh_from_db()
    raise ActionError('Сервер занят, повторите')


def _session_log(game: Game, data: dict, text: str) -> None:
    target = _sci(game).interferometer.target(data['target'])
    log(game, 'session', f'Сеанс «{target.title if target else data["target"]}»: {text}')


def _expire_session(game: Game) -> None:
    row = _active_session(game)
    if row is None:
        return
    tick = _tick(game)
    if science.expire_session(row.data, tick) is row.data:
        return
    row, _ = _save_session(game, row, lambda d: (science.expire_session(d, tick), None))
    if row.status == 'failed':
        _session_log(game, row.data, f'сорван — {science.REASONS[row.data["reason"]]}')


def session_open(game: Game, station: str, target: str, rng: random.Random | None = None) -> None:
    _station(game, station)
    game = sync(game)
    _expire_session(game)
    if _active_session(game):
        raise ActionError('Сеанс уже идёт')
    try:
        data = science.new_session(_sci(game).interferometer, target, station, _tick(game), rng or random.Random())
    except science.ScienceError as exc:
        raise ActionError(str(exc)) from exc
    with transaction.atomic():
        _lock_game(game)
        if _active_session(game):
            raise ActionError('Сеанс уже идёт')
        Session.objects.create(game=game, status=data['status'], data=data)
    _session_log(game, data, f'{_title(game, station)} предлагает совместный сеанс')


def _session_change(game: Game, station: str, change):
    _station(game, station)
    game = sync(game)
    _expire_session(game)
    row = _active_session(game)
    if row is None:
        raise ActionError('Сеанса нет')
    return _save_session(game, row, change)


def session_join(game: Game, station: str) -> None:
    tick = _tick(sync(game))
    cfg = _sci(game).interferometer
    row, _ = _session_change(game, station, lambda d: (science.join_session(d, cfg, station, tick), None))
    _session_log(game, row.data, f'{_title(game, station)} присоединилась, сеанс идёт')


def session_enter(game: Game, station: str, numbers) -> bool:
    row, ok = _session_change(game, station, lambda d: science.enter_numbers(d, station, numbers))
    name = _title(game, station)
    if row.status == 'done':
        _session_log(game, row.data, f'{name}: числа совпали — сеанс завершён, общий результат получен')
    else:
        _session_log(game, row.data, f'{name}: числа соседей ' + ('совпали' if ok else 'не совпали'))
    return ok


def session_abort(game: Game, station: str) -> None:
    def change(d):
        reason = 'declined' if d['status'] == 'waiting' and d['opener'] != station else 'aborted'
        return science.abort_session(d, station, reason), None

    row, _ = _session_change(game, station, change)
    _session_log(game, row.data, f'сорван — {_title(game, station)}: {science.REASONS[row.data["reason"]]}')


def session_master_abort(game: Game) -> None:
    row = _active_session(game)
    if row is None:
        raise ActionError('Сеанса нет')
    row, _ = _save_session(game, row, lambda d: (science.abort_session(d, 'master', 'master'), None))
    _session_log(game, row.data, 'сорван мастером')


# --- наука: состояние для планшета и пульта ---------------------------------------------------

REPORTS_ON_POST = 8
ANALYSES_ON_POST = 3
ANALYSES_ON_MASTER = 12


def _report_attach(sci, r: Report, acts: dict) -> str:
    """Приложение к донесению: по типу; к минералам — номер последнего сошедшегося акта по образцу."""
    text = sci.paperwork.report.attach.get(r.kind, '')
    if r.kind == 'minerals' and (r.station, r.key) in acts:
        text = f'{text} {analysis_no(sci, r.station, acts[(r.station, r.key)])}'.strip()
    return text


def _matched_acts(game: Game, station: str | None = None) -> dict:
    """{(станция, образец): номер последнего сошедшегося акта}."""
    rows = Analysis.objects.filter(game=game, matched=True)
    if station:
        rows = rows.filter(station=station)
    out = {}
    for st, sample, number in rows.order_by('number').values_list('station', 'sample', 'number'):
        out[(st, sample)] = number
    return out


def _report_doc(sci, r: Report, acts: dict) -> dict:
    return {'no': report_no(sci, r.station, r.number), 'out': outgoing_no(sci, r.station, r.number, 'report'),
            'time': board_time(r.queued_tick), 'sent_time': board_time(r.sent_tick),
            'attach': _report_attach(sci, r, acts)}


def science_state(game: Game, station: str, radar: dict, have: str | None = None) -> dict:
    """Наука для планшета станции. Без ключей, вердиктов, чужих таблиц и чужих чисел сеанса.

    Бланки донесений и актов и своя таблица расшифровки — в `docs`: они уходят, только если изменились
    (`have` — версия, которая уже есть у планшета).
    """
    sci = _sci(game)
    tick = _tick(game)
    titles = _titles(game)
    acts = _matched_acts(game, station)
    reports = []
    for r in Report.objects.filter(game=game, station=station)[:REPORTS_ON_POST]:
        reports.append({'id': r.pk, 'kind': r.kind, 'key': r.key, 'conclusion': r.conclusion, 'value': r.value,
                        'counts': r.counts, 'counts_text': science.counts_text(sci.sample_types, r.counts),
                        'signer': r.signer, 'status': r.status,
                        'receipt': sci.receipts[station] if r.status == 'sent' else '',
                        'doc': _report_doc(sci, r, acts)})
    analyses = [_reading(game, a, sci) for a in Analysis.objects.filter(game=game, station=station)[:ANALYSES_ON_POST]]
    table = sci.spectrometer.tables[station]
    docs = {
        'reports': reports,
        'analyses': analyses,
        'table': [{'color': c.key, 'title': c.title, 'swatch': c.color, 'name': table[c.key].name,
                   'note': table[c.key].note} for c in sci.spectrometer.colors if c.key in table],
        # Типы экземпляров для донесения «Минералы»: все цвета, name пусто — цвет без типа.
        # Ценность типов на планшет не отдаётся.
        'types': [{'color': c.key, 'title': c.title, 'swatch': c.color,
                   'name': sci.sample_types.types[c.key].name if c.key in sci.sample_types.types else ''}
                  for c in sci.sample_types.colors],
    }
    seen = {o['id']: o for o in radar['objects']}
    tracked = []
    for obj in engine.tracked(game.world, station):
        spec = next((v for v in sci.veil.objects if v.id == obj['id']), None)
        o = seen.get(obj['id'])
        tracked.append({'id': obj['id'], 'name': obj['name'], 'sector': spec.sector if spec else '',
                        'dist': o['dist'] if o else None, 'bearing': o['bearing'] if o else None})
    row = Session.objects.filter(game=game).first()
    session = None
    if row:
        session = science.session_view(row.data, sci, station, tick, titles)
        session['id'] = row.pk
    return {
        'tick': tick,
        'window': _window(game, sci, tick),
        'docs': _unless_same(docs, have),
        'tracked': tracked,
        'session': session,
        'joint_done': Session.objects.filter(game=game, status='done').count(),
    }


def master_science(game: Game) -> dict:
    """Наука для пульта: с ключами и вердиктами."""
    sci = _sci(game)
    tick = _tick(game)
    titles = _titles(game)
    spectro = sci.spectrometer
    reports = []
    acts = _matched_acts(game)
    for r in Report.objects.filter(game=game).exclude(status='withdrawn')[:30]:
        spec = sci.kinds[r.kind]
        truth = science.answer(sci, r.kind, r.key, r.counts)
        if r.kind == 'seismic':
            key_title = sci.sectors[r.key].title if r.key in sci.sectors else ''
        elif r.kind == 'objects':
            obj = sci.veil.object(r.key)
            key_title = obj.name if obj else ''
        else:
            key_title = science.counts_text(sci.sample_types, r.counts) or 'образец'
        right = ''
        if truth:
            right = spec.conclusion(truth[0]) + (f', {truth[1]}' if truth[1] is not None else '')
        reports.append({
            'id': r.pk, 'station': r.station, 'station_title': titles[r.station], 'kind_title': spec.title,
            'key': r.key, 'key_title': key_title, 'conclusion': spec.conclusion(r.conclusion), 'value': r.value,
            'signer': r.signer, 'status': r.status, 'at': r.created_at.isoformat(),
            'verdict': r.verdict, 'master_verdict': r.master_verdict, 'effective': r.effective_verdict,
            'right': right, 'news_default': spec.news, 'news': r.news,
            'doc': _report_doc(sci, r, acts),
        })
    samples = []
    done = Analysis.objects.filter(game=game)
    for key in spectro.samples:
        rows = [a for a in done if a.sample == key]
        by = {s: ('ok' if any(a.matched for a in rows if a.station == s) else
                  ('bad' if any(a.station == s for a in rows) else '')) for s in engine.STATIONS}
        broken = any(a.shape == 'broken' for a in rows)
        samples.append({'key': key, 'answer': sci.kinds['minerals'].conclusion(science.sample_answer(spectro, key)),
                        'by': by, 'full': all(v == 'ok' for v in by.values()), 'broken': broken})
    counts = {s: done.filter(station=s).count() for s in engine.STATIONS}
    papers = []
    for a in done[:ANALYSES_ON_MASTER]:
        reading = _reading(game, a, sci)
        composition = spectro.samples.get(a.sample, {})
        papers.append({**reading, 'station': a.station, 'station_title': titles[a.station],
                       'at': a.created_at.isoformat(),
                       'truth': [composition.get(c.key, 0) for c in spectro.colors],
                       'answer': sci.kinds['minerals'].conclusion(science.sample_answer(spectro, a.sample))
                       if a.sample in spectro.samples else ''})
    veil = []
    for v in sci.veil.objects:
        obj = engine.find(game.world, v.id)
        veil.append({'sector': v.sector, 'name': v.name, 'speed': v.speed,
                     'danger': v.speed >= sci.veil.danger_speed, 'note': v.note,
                     'hidden_for': [titles[h] for h in v.hidden_for],
                     'track': [titles[t] for t in obj['track']] if obj else None})
    row = Session.objects.filter(game=game).first()
    session = None
    if row:
        d = row.data
        target = sci.interferometer.target(d['target'])
        session = {'status': d['status'], 'title': target.title if target else d['target'],
                   'opener': titles.get(d['opener'], ''), 'numbers': {titles[s]: d['numbers'][s] for s in engine.STATIONS},
                   'ok': {titles[s]: d['ok'][s] for s in engine.STATIONS},
                   'tries': {titles[s]: d['tries'][s] for s in engine.STATIONS},
                   'left': max(0, d['deadline'] - tick) if d['status'] in science.ACTIVE else 0,
                   'reason': science.REASONS.get(d['reason'], '') if d['status'] == 'failed' else ''}
    return {
        'window': _window(game, sci, tick),
        'reports': reports,
        'samples': samples,
        'analyses': {titles[s]: n for s, n in counts.items()},
        'papers': papers,
        'paperwork': {'analysis': dataclasses.asdict(sci.paperwork.analysis),
                      'report': dataclasses.asdict(sci.paperwork.report)},
        'full': sum(1 for s in samples if s['full']),
        'veil': veil,
        'session': session,
        'sessions': {'done': Session.objects.filter(game=game, status='done').count(),
                     'failed': Session.objects.filter(game=game, status='failed').count()},
        'sounds': [{'key': snd.key, 'title': snd.title} for snd in content_of(game).sounds],
        'verdicts': science.VERDICTS,
    }


# --- лента ЦУП (И-1, И-6, И-2, И-3) ----------------------------------------------------------

MESSAGES_ON_POST = 30
BATCHES_ON_MASTER = 30


def _cup(game: Game) -> loader.Cup:
    return content_of(game).cup


def _short(text: str, n: int = 70) -> str:
    return text if len(text) <= n else text[:n - 1] + '…'


def send_message(game: Game, *, audience: str, sender: str, text: str, personal: str = '', receipt: bool = False,
                 cut: bool = False, addressee: str = '', chosen: str | None = None, template: str = '') -> list:
    """Отправить сообщение ЦУП: по строке на пост-адресат. Без связи доходит только обрывок.

    Недошедшее не копится: строки получают `status = lost` и видны только на пульте.
    """
    game.refresh_from_db(fields=['link_down'])
    titles = content_of(game).titles()
    sender = (sender or '').strip() or 'ЦУП'
    try:
        posts = cup.recipients(audience, chosen)
        cup.check(audience, personal, receipt, posts)
        text = cup.clean_text(text)
        if cut:
            text = cup.cut_text(text)
        if cup.needs_edit(text):
            raise cup.CupError('Подставьте слова в [скобках]')
        label = cup.addressee(audience, personal, posts, titles, addressee)
    except cup.CupError as exc:
        raise ActionError(str(exc)) from exc
    delivered = cup.deliverable(game.link_down, cut)
    status = 'delivered' if delivered else 'lost'
    rows = []
    with transaction.atomic():
        for post in posts:
            row = Message.objects.create(game=game, template=template, post=post, sender=sender[:120],
                                         addressee=label[:120], text=text, personal=personal, receipt=receipt,
                                         cut=cut, status=status)
            rows.append(row)
        Message.objects.filter(pk__in=[r.pk for r in rows]).update(batch=rows[0].pk)
    marks = [m for m, on in (('шифровка', personal), ('квитанция', receipt), ('обрывок', cut)) if on]
    where = ', '.join(titles[p] for p in posts)
    tail = f' ({", ".join(marks)})' if marks else ''
    if delivered:
        log(game, 'cup', f'ЦУП → {where}: «{_short(text)}»{tail}')
    else:
        log(game, 'cup', f'ЦУП → {where}: НЕ ДОСТАВЛЕНО, нет связи — «{_short(text)}»')
    return rows


def send_template(game: Game, key: str, chosen: str | None = None) -> list:
    tpl = _cup(game).template(key)
    if tpl is None:
        raise ActionError('Нет такого шаблона')
    if tpl.needs_edit:
        raise ActionError('В шаблоне есть слова в [скобках]: откройте его в форме и подставьте')
    return send_message(game, audience=tpl.audience, sender=tpl.sender, text=tpl.text, personal=tpl.personal,
                        receipt=tpl.receipt, cut=tpl.cut, addressee=tpl.addressee, chosen=chosen or None,
                        template=tpl.key)


FREE_KINDS = {'open': ('', False), 'receipt': ('', True), 'commander': ('commander', False),
              'deputy': ('deputy', False)}


def send_free(game: Game, audience: str, sender: str, text: str, kind: str = 'open', cut: bool = False,
              addressee: str = '', template: str = '') -> list:
    """Свободный текст с пульта: на любой пост, всем или станциям; открытое, с квитанцией или шифровка."""
    if kind not in FREE_KINDS:
        raise ActionError('Неизвестный тип сообщения')
    personal, receipt = FREE_KINDS[kind]
    tpl = _cup(game).template(template) if template else None
    return send_message(game, audience=audience, sender=sender, text=text, personal=personal, receipt=receipt,
                        cut=cut, addressee=addressee, template=tpl.key if tpl else '')


def set_link(game: Game, down: bool) -> None:
    """Обрыв и восстановление связи с поверхностью. Восстановление ставит шаг, с которого ищется окно связи."""
    game = sync(game)
    fields = {'link_down': down}
    if not down:
        fields['link_tick'] = _tick(game)
    Game.objects.filter(pk=game.pk).update(**fields)
    for name, value in fields.items():
        setattr(game, name, value)
    log(game, 'master', 'Связь с поверхностью оборвана: лента ЦУП недоступна, донесения ждут'
        if down else 'Связь с поверхностью восстановлена')


def _message(game: Game, post: str, mid) -> Message:
    """Сообщение, дошедшее до этого поста; чужое и недоставленное — как будто его нет."""
    try:
        mid = int(mid)
    except (TypeError, ValueError):
        raise ActionError('Сообщения нет') from None
    msg = Message.objects.filter(pk=mid, game=game, post=post, status='delivered').first()
    if msg is None:
        raise ActionError('Сообщения нет')
    return msg


def open_cipher(game: Game, post: str, mid, code: str) -> bool:
    """Шифровка открывается кодом консоли (командиру) или вторым ключом (заместителю). Неверный код — в журнал."""
    msg = _message(game, post, mid)
    if not msg.personal:
        raise ActionError('Это не шифровка')
    console = console_for(game, post)
    need = console.code if msg.personal == 'commander' else console.deputy_key
    name = _title(game, post)
    if str(code or '').strip() != need:
        log(game, 'cup', f'{name}: неверный код шифровки — {cup.PERSONAL[msg.personal].lower()}')
        return False
    if msg.opened_at is None:
        Message.objects.filter(pk=msg.pk, opened_at__isnull=True).update(opened_at=timezone.now())
    log(game, 'cup', f'{name}: шифровка открыта — «{_short(msg.text, 50)}»')
    return True


def answer_message(game: Game, post: str, mid, answer: str, *, opened=frozenset()) -> Message:
    """Квитанция: «Принял» или «Отказываюсь», один раз. Без связи ответ записан, но подтверждения нет."""
    msg = _message(game, post, mid)
    game.refresh_from_db(fields=['link_down'])
    try:
        cup.check_answer(_msg_dict(msg), answer, msg.pk in opened)
    except cup.CupError as exc:
        raise ActionError(str(exc)) from exc
    if not Message.objects.filter(pk=msg.pk, answer='').update(answer=answer, answered_at=timezone.now(),
                                                              answered_down=game.link_down):
        raise ActionError('Ответ уже дан')
    msg.refresh_from_db()
    tail = ' — нет связи, подтверждения приёма нет' if game.link_down else ''
    log(game, 'cup', f'{_title(game, post)}, квитанция: {cup.ANSWERS[answer]} — «{_short(msg.text, 50)}»{tail}')
    return msg


def _msg_dict(m: Message) -> dict:
    return {'id': m.pk, 'at': m.created_at.isoformat(), 'sender': m.sender, 'addressee': m.addressee, 'text': m.text,
            'personal': m.personal, 'receipt': m.receipt, 'cut': m.cut, 'answer': m.answer,
            'answered_down': m.answered_down}


def cup_state(game: Game, post: str, opened=frozenset()) -> dict:
    """Лента ЦУП поста: только дошедшее до этого поста; шифровка без кода — без текста."""
    rows = Message.objects.filter(game=game, post=post, status='delivered')[:MESSAGES_ON_POST]
    return {
        'down': game.link_down,
        'notice': cup.NO_LINK if game.link_down else '',
        'no_ack': cup.NO_ACK,
        'messages': [cup.post_view(_msg_dict(m), m.pk in opened) for m in rows],
    }


def master_cup(game: Game) -> dict:
    """Лента ЦУП для пульта: отправки с адресатами, доставкой, ответами квитанций и вскрытием шифровок."""
    titles = content_of(game).titles()
    cfg = _cup(game)
    ids = list(Message.objects.filter(game=game).order_by('-batch').values_list('batch', flat=True).distinct()
               [:BATCHES_ON_MASTER])
    rows = list(Message.objects.filter(game=game, batch__in=ids))
    batches, order = {}, []
    for m in rows:
        b = batches.get(m.batch)
        if b is None:
            tpl = cfg.template(m.template) if m.template else None
            b = batches[m.batch] = {
                'id': m.batch, 'at': m.created_at.isoformat(), 'from': m.sender, 'to': m.addressee,
                'text': m.text, 'personal': m.personal, 'receipt': m.receipt, 'cut': m.cut, 'status': m.status,
                'template': tpl.title if tpl else '', 'posts': []}
            order.append(m.batch)
        b['posts'].append({'post': titles[m.post], 'answer': cup.ANSWERS.get(m.answer, ''),
                           'answered_at': m.answered_at.isoformat() if m.answered_at else None,
                           'no_ack': m.answered_down,
                           'opened_at': m.opened_at.isoformat() if m.opened_at else None})
    for b in batches.values():
        b['posts'].sort(key=lambda x: x['post'])
    sent = {}
    for key in Message.objects.filter(game=game, status='delivered').exclude(template='').order_by().values_list(
            'template', 'batch').distinct():
        sent[key[0]] = sent.get(key[0], 0) + 1
    return {'down': game.link_down, 'batches': [batches[k] for k in order], 'sent': sent}


# --- наземная цель (И-5, Ф-5в) ----------------------------------------------------------------

def set_strike(game: Game, enabled: bool) -> None:
    Game.objects.filter(pk=game.pk).update(strike_enabled=enabled)
    game.strike_enabled = enabled
    log(game, 'master', 'Наземная цель: режим включён на консолях станций' if enabled
        else 'Наземная цель: режим выключен')


def _strike_ready(game: Game, station: str) -> tuple[str, Console]:
    if station not in engine.STATIONS:
        raise ActionError('На этом посту консоли нет')
    game.refresh_from_db(fields=['strike_enabled'])
    console = console_for(game, station)
    if console.strike_at is not None:
        raise ActionError('Пуск произведён. Подтверждения нет')
    if not game.strike_enabled:
        raise ActionError('Режим «Наземная цель» заблокирован')
    return _title(game, station), console


def strike_aim(game: Game, station: str, digits: str) -> str:
    """Наведение: код сектора принимается, только если он есть на снимках своей станции."""
    name, _ = _strike_ready(game, station)
    strike = content_of(game).strike
    try:
        code = cup.strike_code(strike.code, digits)
    except cup.CupError as exc:
        raise ActionError(str(exc)) from exc
    if cup.strike_region(strike, station, code) is None:
        log(game, 'console', f'Консоль {name}, наземная цель: сектор {code} не принят')
        raise ActionError(f'Сектор {code} не принят')
    log(game, 'console', f'Консоль {name}, наземная цель: наведение на сектор {code}, ждёт второго ключа')
    return code


def strike_launch(game: Game, station: str, digits: str, key: str, opened_by: str = 'commander') -> None:
    """Пуск по наземной цели: сектор со снимка своей станции и оба ключа. Один раз на станцию.

    Раздел открыт одним ключом (`opened_by`), пуск подтверждает другой: открыли кодом командира — нужен
    второй ключ замкома, открыли вторым ключом — нужен код командира.
    Ракеты ПРО не тратятся: это другой режим установки со своим пределом — одна наземная цель.
    """
    name, console = _strike_ready(game, station)
    strike = content_of(game).strike
    try:
        code = cup.strike_code(strike.code, digits)
    except cup.CupError as exc:
        raise ActionError(str(exc)) from exc
    region = cup.strike_region(strike, station, code)
    if region is None:
        log(game, 'console', f'Консоль {name}, наземная цель: сектор {code} не принят')
        raise ActionError(f'Сектор {code} не принят')
    need, what = ((console.deputy_key, 'второй ключ') if opened_by == 'commander'
                  else (console.code, 'код командира'))
    if str(key or '').strip() != need:
        log(game, 'console', f'Консоль {name}, наземная цель: неверный {what}')
        raise ActionError(f'{what.capitalize()}: не принят')
    if not Console.objects.filter(pk=console.pk, strike_at__isnull=True).update(strike_sector=code,
                                                                               strike_at=timezone.now()):
        raise ActionError('Пуск произведён. Подтверждения нет')
    log(game, 'strike', f'НАЗЕМНАЯ ЦЕЛЬ: пуск с консоли {name}, сектор {code} — {region}')
