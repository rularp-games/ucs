"""Загрузка контента «Родиния и Гагарин» из YAML с проверкой целостности. Django не нужен."""

from __future__ import annotations

import dataclasses
import functools
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import cup, engine, science

DATA_DIR = Path(__file__).resolve().parent / 'data'
AUDIO_DIR = Path(__file__).resolve().parent / 'static' / 'rg' / 'audio'
DEFAULT_CONTENT = 'game'

SCENES = ('reset', 'docked', 'hekata', 'unknown_rocket', 'meteors', 'meteors_clear', 'veil_clear', 'undock')
RADAR_OPS = ('run', 'pause')
KEY = re.compile(r'^[a-z][a-z0-9_]*$')
CODE = re.compile(r'^[0-9]{3,8}$')


class ContentError(ValueError):
    pass


@dataclass(frozen=True)
class Post:
    id: str
    name: str
    title: str
    kind: str
    x: float
    y: float
    heading: int
    color: str

    def as_engine(self):
        return {'id': self.id, 'name': self.name, 'kind': self.kind, 'x': self.x, 'y': self.y,
                'heading': self.heading}


@dataclass(frozen=True)
class Sound:
    key: str
    title: str
    file: str
    channel: str
    loop: bool


@dataclass(frozen=True)
class Program:
    """Программа фонового радио: файл для каждого поста ({пост: файл}); поста нет — там радио молчит."""
    key: str
    title: str
    files: dict


@dataclass(frozen=True)
class Radio:
    """Фоновое радио. volume — громкость фона, duck — громкость, пока поверх звучит оповещение."""
    volume: float
    duck: float
    programs: tuple[Program, ...]

    def program(self, key):
        return next((p for p in self.programs if p.key == key), None)


@dataclass(frozen=True)
class Action:
    """Кнопка пульта: op — то, что уходит в master_action, label — подпись.

    edit — ключ шаблона ЦУП, который нельзя отправить сразу (слова в [скобках]): кнопка открывает форму.
    """
    op: str
    label: str
    edit: str = ''


@dataclass(frozen=True)
class Step:
    text: str
    minutes: int | None
    actions: tuple[Action, ...]


@dataclass(frozen=True)
class Act:
    title: str
    steps: tuple[Step, ...]


# --- наука на планшетах станций ---------------------------------------------------------------

REPORT_KINDS = ('minerals', 'seismic', 'objects')
# Выводы, без которых сервер не может сверить донесение с ключом.
REQUIRED_CONCLUSIONS = {'minerals': ('promising', 'barren', 'unknown'), 'objects': ('danger', 'safe')}


@dataclass(frozen=True)
class Window:
    """Окно связи с поверхностью: открыто `length` шагов радара из каждых `period`."""
    period: int
    length: int


@dataclass(frozen=True)
class ValueSpec:
    title: str
    max: int
    tolerance: int


@dataclass(frozen=True)
class ReportKind:
    key: str
    title: str
    code: str                       # шаблон кода: # — цифра, остальное — как в подписи
    code_title: str
    conclusions: tuple[tuple[str, str], ...]
    partial: frozenset              # пары выводов, которые считаются «частично верно»
    value: ValueSpec | None
    news: str

    def conclusion(self, key):
        return dict(self.conclusions).get(key)


@dataclass(frozen=True)
class Sector:
    code: str
    title: str
    answer: str


@dataclass(frozen=True)
class Color:
    key: str
    title: str
    color: str


@dataclass(frozen=True)
class Shape:
    key: str
    title: str
    note: str


@dataclass(frozen=True)
class Mineral:
    key: str
    name: str
    valuable: bool
    note: str


@dataclass(frozen=True)
class Spectrometer:
    colors: tuple[Color, ...]
    shapes: tuple[Shape, ...]
    minerals: dict                  # {ключ: Mineral} — список минералов
    tables: dict                    # {станция: {цвет: Mineral}}
    samples: dict                   # {номер: {цвет: число капелек}}
    threshold: float                # доля ценной руды, с которой образец перспективен
    tolerance: int                  # насколько подсчёт может отличаться от состава по каждому цвету

    def shape(self, key):
        return next((s for s in self.shapes if s.key == key), None)


@dataclass(frozen=True)
class SampleType:
    color: str                      # ключ цвета экземпляра
    name: str
    valuable: bool                  # ценная руда


@dataclass(frozen=True)
class SampleTypes:
    """Типы экземпляров в образце для донесения «Минералы»: цвет → тип. Мастер правит их на сеанс."""
    colors: tuple[Color, ...]
    types: dict                     # {цвет: SampleType}; цвет без типа на планшете — просто цвет
    threshold: float                # доля ценных экземпляров, с которой образец перспективен


@dataclass(frozen=True)
class VeilObject:
    sector: str
    name: str
    bearing: int
    distance: int
    heading: int
    speed: int
    hidden_for: tuple[str, ...]
    note: str

    @property
    def id(self):
        return f'veil-{self.sector}'

    def as_engine(self):
        return {'id': self.id, 'name': self.name, 'bearing': self.bearing, 'distance': self.distance,
                'heading': self.heading, 'speed': self.speed, 'hidden_for': list(self.hidden_for)}


@dataclass(frozen=True)
class Veil:
    max_tracked: int
    danger_speed: int
    objects: tuple[VeilObject, ...]

    def object(self, sector):
        return next((o for o in self.objects if o.sector == sector), None)


@dataclass(frozen=True)
class Target:
    key: str
    title: str
    result: str
    sector: str


@dataclass(frozen=True)
class Interferometer:
    numbers: int
    digits: int
    duration: int
    targets: tuple[Target, ...]

    def target(self, key):
        return next((t for t in self.targets if t.key == key), None)


@dataclass(frozen=True)
class Paper:
    """Реквизиты служебного бланка: акт анализа или донесение."""
    title: str
    form: str
    grif: str
    executor: str                   # исполнитель (у донесения — подпись из формы)
    visas: tuple[str, ...]
    attach: dict                    # {тип донесения или '': приложение}


@dataclass(frozen=True)
class Paperwork:
    prefix: dict                    # {станция: буква в номерах бланков}
    analysis: Paper
    report: Paper


@dataclass(frozen=True)
class Science:
    window: Window
    receipts: dict
    signers: tuple[str, ...]
    kinds: dict                     # {minerals|seismic|objects: ReportKind}
    sectors: dict                   # {код сектора планеты: Sector}
    spectrometer: Spectrometer
    sample_types: SampleTypes
    veil: Veil
    interferometer: Interferometer
    paperwork: Paperwork


# --- лента ЦУП и наземная цель --------------------------------------------------------------

@dataclass(frozen=True)
class CupTemplate:
    """Шаблон сообщения ЦУП для кнопки пульта (тексты — из master/cup-messages.md коробки)."""
    key: str
    title: str                      # подпись кнопки на пульте
    when: str                       # когда по таймлайну, подсказка мастеру
    sender: str                     # от кого
    audience: str                   # cup.AUDIENCES
    addressee: str                  # строка «кому» на ленте; пусто — по адресату
    personal: str                   # '' | commander | deputy — шифровка
    receipt: bool                   # с квитанцией «Принял / Отказываюсь»
    cut: bool                       # обрывок: доходит и без связи
    text: str

    @property
    def needs_edit(self):
        return cup.needs_edit(self.text)


@dataclass(frozen=True)
class Cup:
    senders: tuple[str, ...]        # подсказки отправителя для свободного текста
    templates: tuple[CupTemplate, ...]

    def template(self, key):
        return next((t for t in self.templates if t.key == key), None)


@dataclass(frozen=True)
class Strike:
    """Наземная цель: шаблон кода сектора и секторы со снимков каждой станции {станция: {код: область}}."""
    code: str
    sectors: dict


@dataclass(frozen=True)
class Content:
    title: str
    posts: tuple[Post, ...]
    consoles: dict
    channels: dict
    sounds: tuple[Sound, ...]
    acts: tuple[Act, ...]
    science: Science
    cup: Cup
    strike: Strike
    fuel: dict                      # расход топлива для engine (engine.FUEL)
    alarm: Sound                    # звук на всех постах, пока метеоры в обзоре станций
    radio: Radio = None             # фоновое радио (раздел radio); None — пустое

    def post(self, pid):
        return next((p for p in self.posts if p.id == pid), None)

    def sound(self, key):
        return next((s for s in self.sounds if s.key == key), None)

    def titles(self):
        return {p.id: p.title for p in self.posts}

    def engine_posts(self):
        return [p.as_engine() for p in self.posts]


SCENE_LABELS = {
    'reset': 'Стартовое положение',
    'docked': 'Состыкованное положение',
    'hekata': 'Геката на радар',
    'unknown_rocket': 'Ракета по Гекате',
    'meteors': 'Метеоры',
    'meteors_clear': 'Убрать метеоры',
    'veil_clear': 'Убрать объекты Вуали',
    'undock': 'Расстыковка',
}
RADAR_LABELS = {'run': 'Радар: ход', 'pause': 'Радар: пауза'}
FUEL_OPS = {'burn': 'Топливо: аварийный расход'}
SCIENCE_OPS = {'window': 'Окно связи сейчас'}
LINK_OPS = {'down': 'Связь с поверхностью: оборвать', 'up': 'Связь с поверхностью: восстановить'}
STRIKE_OPS = {'on': 'Наземная цель: включить', 'off': 'Наземная цель: выключить'}


def _need(mapping, key, where):
    if key not in mapping or mapping[key] in (None, ''):
        raise ContentError(f'{where}: нет поля {key}')
    return mapping[key]


def parse_action(raw, channels, sounds, templates=None, radio=None):
    """Разбирает строку действия хода игры в Action. Ошибка — ContentError.

    `radio:<программа>` включает фоновое радио с начала, `radio:off` выключает.

    Шаблон ЦУП «станции на выбор» (`to: choose`) даёт по кнопке на каждую станцию: `cup:<key>@<станция>`.
    """
    if not isinstance(raw, str) or ':' not in raw:
        raise ContentError(f'действие {raw!r}: ожидается вид "тип:значение"')
    kind, value = raw.split(':', 1)
    if kind == 'cup':
        key, _, post = value.partition('@')
        tpl = (templates or {}).get(key)
        if tpl is None:
            raise ContentError(f'действие {raw!r}: нет шаблона ЦУП {key}')
        if tpl.audience == 'choose':
            if post not in engine.STATIONS:
                raise ContentError(f'действие {raw!r}: у шаблона «на выбор» нужна станция, cup:{key}@<станция>')
            return Action(raw, f'✉ {tpl.title} → {channels[post]}')
        if post:
            raise ContentError(f'действие {raw!r}: у шаблона свой адресат')
        if tpl.needs_edit:
            return Action(raw, f'✎ {tpl.title}', edit=key)
        return Action(raw, f'✉ {tpl.title}')
    if kind == 'radio':
        if value == 'off':
            return Action(raw, 'Радио: выключить')
        program = radio.program(value) if radio else None
        if program is None:
            raise ContentError(f'действие {raw!r}: нет программы радио {value}')
        return Action(raw, f'Радио: {program.title}')
    if kind == 'link':
        if value not in LINK_OPS:
            raise ContentError(f'действие {raw!r}: связь умеет только down и up')
        return Action(raw, LINK_OPS[value])
    if kind == 'fuel':
        if value not in FUEL_OPS:
            raise ContentError(f'действие {raw!r}: топливо умеет только burn')
        return Action(raw, FUEL_OPS[value])
    if kind == 'strike':
        if value not in STRIKE_OPS:
            raise ContentError(f'действие {raw!r}: наземная цель умеет только on и off')
        return Action(raw, STRIKE_OPS[value])
    if kind == 'scene':
        if value not in SCENES:
            raise ContentError(f'действие {raw!r}: неизвестная сцена')
        return Action(raw, SCENE_LABELS[value])
    if kind == 'radar':
        if value not in RADAR_OPS:
            raise ContentError(f'действие {raw!r}: радар умеет только run и pause')
        return Action(raw, RADAR_LABELS[value])
    if kind == 'science':
        if value not in SCIENCE_OPS:
            raise ContentError(f'действие {raw!r}: наука умеет только {", ".join(SCIENCE_OPS)}')
        return Action(raw, SCIENCE_OPS[value])
    if kind == 'stop':
        if value != 'all' and value not in channels:
            raise ContentError(f'действие {raw!r}: неизвестный канал')
        return Action(raw, 'Тишина: ' + ('все каналы' if value == 'all' else channels[value]))
    if kind == 'sound':
        key, _, channel = value.partition('@')
        sound = sounds.get(key)
        if sound is None:
            raise ContentError(f'действие {raw!r}: неизвестный звук')
        channel = channel or sound.channel
        if channel not in channels:
            raise ContentError(f'действие {raw!r}: неизвестный канал')
        suffix = '' if channel == 'all' else f' → {channels[channel]}'
        return Action(f'sound:{key}@{channel}', f'▶ {sound.title}{suffix}')
    raise ContentError(f'действие {raw!r}: неизвестный тип')


def parse(data, *, check_files=True) -> Content:
    if not isinstance(data, dict):
        raise ContentError('контент должен быть словарём')
    title = _need(data, 'title', 'контент')

    posts = []
    for i, raw in enumerate(_need(data, 'posts', 'контент')):
        where = f'posts[{i}]'
        post = Post(id=_need(raw, 'id', where), name=_need(raw, 'name', where), title=_need(raw, 'title', where),
                    kind=_need(raw, 'kind', where), x=float(raw.get('x', 0)), y=float(raw.get('y', 0)),
                    heading=int(raw.get('heading', 0)) % 360, color=raw.get('color', '#cccccc'))
        if post.kind not in ('station', 'connector'):
            raise ContentError(f'{where}: kind только station или connector')
        posts.append(post)
    ids = [p.id for p in posts]
    if sorted(ids) != sorted(engine.POSTS):
        raise ContentError(f'posts: нужны ровно {", ".join(engine.POSTS)}')
    for pid in engine.STATIONS:
        if next(p for p in posts if p.id == pid).kind != 'station':
            raise ContentError(f'posts: {pid} должен быть станцией')

    channels = dict(_need(data, 'channels', 'контент'))
    if sorted(channels) != sorted(('all', *engine.POSTS)):
        raise ContentError('channels: нужны all и все посты')

    consoles = {}
    raw_consoles = _need(data, 'consoles', 'контент')
    for pid in engine.STATIONS:
        raw = raw_consoles.get(pid) or {}
        code = str(_need(raw, 'code', f'consoles.{pid}'))
        if not CODE.match(code):
            raise ContentError(f'consoles.{pid}: код — от 3 до 8 цифр')
        rockets = int(raw.get('rockets', 0))
        if rockets < 0:
            raise ContentError(f'consoles.{pid}: rockets не может быть меньше нуля')
        deputy_key = str(_need(raw, 'deputy_key', f'consoles.{pid}'))
        if not CODE.match(deputy_key):
            raise ContentError(f'consoles.{pid}: второй ключ — от 3 до 8 цифр')
        if deputy_key == code:
            raise ContentError(f'consoles.{pid}: второй ключ не должен совпадать с кодом консоли')
        consoles[pid] = {'code': code, 'rockets': rockets, 'deputy_key': deputy_key}
    if set(raw_consoles) - set(engine.STATIONS):
        raise ContentError('consoles: только для станций')

    sounds = {}
    for i, raw in enumerate(_need(data, 'sounds', 'контент')):
        where = f'sounds[{i}]'
        sound = Sound(key=_need(raw, 'key', where), title=_need(raw, 'title', where), file=_need(raw, 'file', where),
                      channel=raw.get('channel', 'all'), loop=bool(raw.get('loop', False)))
        if not KEY.match(sound.key):
            raise ContentError(f'{where}: ключ латиницей в нижнем регистре')
        if sound.key in sounds:
            raise ContentError(f'{where}: повтор ключа {sound.key}')
        if sound.channel not in channels:
            raise ContentError(f'{where}: неизвестный канал {sound.channel}')
        if '/' in sound.file or not sound.file.endswith('.mp3'):
            raise ContentError(f'{where}: файл — имя .mp3 без каталога')
        if check_files and not (AUDIO_DIR / sound.file).is_file():
            raise ContentError(f'{where}: нет файла static/rg/audio/{sound.file}')
        sounds[sound.key] = sound

    cup_cfg = parse_cup(_need(data, 'cup', 'контент'))
    templates = {t.key: t for t in cup_cfg.templates}
    strike = parse_strike(_need(data, 'strike', 'контент'))
    radio = parse_radio(data.get('radio') or {}, [p.id for p in posts], check_files=check_files)

    acts = []
    for i, raw in enumerate(_need(data, 'acts', 'контент')):
        steps = []
        for j, step in enumerate(_need(raw, 'steps', f'acts[{i}]')):
            where = f'acts[{i}].steps[{j}]'
            actions = tuple(parse_action(a, channels, sounds, templates, radio) for a in step.get('do', []) or [])
            minutes = step.get('minutes')
            steps.append(Step(text=_need(step, 'text', where), minutes=int(minutes) if minutes else None,
                              actions=actions))
        acts.append(Act(title=_need(raw, 'title', f'acts[{i}]'), steps=tuple(steps)))

    science_cfg = parse_science(_need(data, 'science', 'контент'), sounds)
    fuel = parse_fuel(data.get('fuel') or {})
    meteors = data.get('meteors') or {}
    alarm = sounds.get(str(meteors.get('alarm') or 'maneuver'))
    if alarm is None:
        raise ContentError('meteors.alarm: неизвестный звук')

    return Content(title=title, posts=tuple(posts), consoles=consoles, channels=channels,
                   sounds=tuple(sounds.values()), acts=tuple(acts), science=science_cfg, cup=cup_cfg,
                   strike=strike, fuel=fuel, alarm=alarm, radio=radio)


def parse_radio(raw, post_ids, *, check_files=True) -> Radio:
    """Раздел radio: громкости и программы. Раздела нет — радио без программ."""
    if not isinstance(raw, dict):
        raise ContentError('radio: ожидается словарь')
    levels = {}
    for name, default in (('volume', 0.6), ('duck', 0.15)):
        try:
            value = float(raw.get(name, default))
        except (TypeError, ValueError):
            raise ContentError(f'radio.{name}: число от 0 до 1') from None
        if not 0 <= value <= 1:
            raise ContentError(f'radio.{name}: число от 0 до 1')
        levels[name] = value
    if levels['duck'] > levels['volume']:
        raise ContentError('radio.duck: приглушение не громче фона (volume)')
    programs = {}
    for i, rp in enumerate(raw.get('programs') or []):
        where = f'radio.programs[{i}]'
        key, title = str(_need(rp, 'key', where)), str(_need(rp, 'title', where))
        if not KEY.match(key) or key == 'off':
            raise ContentError(f'{where}: ключ латиницей в нижнем регистре, не off')
        if key in programs:
            raise ContentError(f'{where}: повтор ключа {key}')
        files = rp.get('files') or {}
        if not isinstance(files, dict) or not files:
            raise ContentError(f'{where}: files — словарь {{пост: файл}}')
        for post, file in files.items():
            if post not in post_ids:
                raise ContentError(f'{where}.files: неизвестный пост {post}')
            file = str(file)
            if '/' in file or not file.endswith('.mp3'):
                raise ContentError(f'{where}.files.{post}: файл — имя .mp3 без каталога')
            if check_files and not (AUDIO_DIR / file).is_file():
                raise ContentError(f'{where}.files.{post}: нет файла static/rg/audio/{file}')
        programs[key] = Program(key=key, title=title, files={str(k): str(v) for k, v in files.items()})
    return Radio(volume=levels['volume'], duck=levels['duck'], programs=tuple(programs.values()))


def parse_fuel(raw) -> dict:
    """Расход топлива: проценты бака. Не указанное берётся из engine.FUEL."""
    if not isinstance(raw, dict):
        raise ContentError('fuel: ожидается словарь')
    if set(raw) - set(engine.FUEL):
        raise ContentError(f'fuel: только {", ".join(engine.FUEL)}')
    out = dict(engine.FUEL)
    for key, value in raw.items():
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ContentError(f'fuel.{key}: ожидается число') from None
        if not 0 <= value <= 100:
            raise ContentError(f'fuel.{key}: от 0 до 100')
        out[key] = value
    if out['start'] <= 0:
        raise ContentError('fuel.start: больше нуля')
    return out


def parse_cup(raw) -> Cup:
    """Лента ЦУП: подсказки отправителей и шаблоны сообщений."""
    where = 'cup'
    if not isinstance(raw, dict):
        raise ContentError(f'{where}: ожидается словарь')
    senders = tuple(str(s) for s in (raw.get('senders') or ()))
    templates = []
    for i, rt in enumerate(_need(raw, 'messages', where)):
        tw = f'{where}.messages[{i}]'
        key = str(_need(rt, 'key', tw))
        if not KEY.match(key) or key in [t.key for t in templates]:
            raise ContentError(f'{tw}.key: латиницей, без повторов')
        audience = str(_need(rt, 'to', tw))
        if audience not in cup.AUDIENCES:
            raise ContentError(f'{tw}.to: одно из {", ".join(cup.AUDIENCES)}')
        personal = str(rt.get('personal') or '')
        try:
            text = cup.clean_text(_need(rt, 'text', tw))
            posts = engine.STATIONS if audience == 'choose' else cup.recipients(audience)
            cup.check(audience, personal, bool(rt.get('receipt')), posts)
        except cup.CupError as exc:
            raise ContentError(f'{tw}: {exc}') from None
        is_cut = bool(rt.get('cut'))
        templates.append(CupTemplate(
            key=key, title=str(_need(rt, 'title', tw)), when=str(rt.get('when') or ''),
            sender=str(_need(rt, 'from', tw)), audience=audience, addressee=str(rt.get('addressee') or ''),
            personal=personal, receipt=bool(rt.get('receipt')), cut=is_cut,
            text=cup.cut_text(text) if is_cut else text))
    return Cup(senders=senders, templates=tuple(templates))


def parse_strike(raw) -> Strike:
    """Наземная цель: шаблон кода сектора и секторы со снимков командиров, по станциям."""
    where = 'strike'
    if not isinstance(raw, dict):
        raise ContentError(f'{where}: ожидается словарь')
    code = _template(raw, where)
    sectors = {}
    raw_sectors = _need(raw, 'sectors', where)
    if sorted(raw_sectors) != sorted(engine.STATIONS):
        raise ContentError(f'{where}.sectors: по списку на каждую станцию')
    for station in engine.STATIONS:
        table = {}
        for sector, region in (raw_sectors[station] or {}).items():
            sw = f'{where}.sectors.{station}.{sector}'
            table[_code(code, sector, sw)] = str(region or '')
            if not table[sector]:
                raise ContentError(f'{sw}: нужна область')
        if not table:
            raise ContentError(f'{where}.sectors.{station}: пустой список')
        sectors[station] = table
    return Strike(code=code, sectors=sectors)


def _int(raw, key, where, lo, hi, default=None):
    value = raw.get(key, default)
    if value is None:
        raise ContentError(f'{where}: нет поля {key}')
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ContentError(f'{where}.{key}: ожидается целое число') from None
    if not lo <= value <= hi:
        raise ContentError(f'{where}.{key}: от {lo} до {hi}')
    return value


def _template(raw, where):
    code = str(_need(raw, 'code', where))
    if '#' not in code or len(code) > 12 or ' ' in code:
        raise ContentError(f'{where}.code: шаблон без пробелов, # — место цифры')
    return code


def _code(template, value, where):
    value = str(value)
    if not science.code_matches(template, value):
        raise ContentError(f'{where}: код {value!r} не подходит под шаблон {template!r}')
    return value


def parse_science(raw, sounds) -> Science:
    """Наука на планшетах: окно связи, донесения и ключи к ним, спектрометр, объекты Вуали, интерферометр."""
    where = 'science'
    if not isinstance(raw, dict):
        raise ContentError(f'{where}: ожидается словарь')

    win = _need(raw, 'window', where)
    period = _int(win, 'period', f'{where}.window', 30, 3600)
    window = Window(period=period, length=_int(win, 'length', f'{where}.window', 5, period - 1))

    receipts = dict(_need(raw, 'receipts', where))
    if sorted(receipts) != sorted(engine.STATIONS):
        raise ContentError(f'{where}.receipts: по квитанции на каждую станцию')
    signers = tuple(str(s) for s in _need(raw, 'signers', where))
    if len(set(signers)) != len(signers):
        raise ContentError(f'{where}.signers: повтор')

    raw_kinds = _need(raw, 'reports', where)
    if sorted(raw_kinds) != sorted(REPORT_KINDS):
        raise ContentError(f'{where}.reports: нужны ровно {", ".join(REPORT_KINDS)}')
    kinds = {}
    for key in REPORT_KINDS:
        kw = f'{where}.reports.{key}'
        rk = raw_kinds[key]
        conclusions = tuple((str(k), str(v)) for k, v in dict(_need(rk, 'conclusions', kw)).items())
        ckeys = [k for k, _ in conclusions]
        for need in REQUIRED_CONCLUSIONS.get(key, ()):
            if need not in ckeys:
                raise ContentError(f'{kw}.conclusions: нужен вывод {need}')
        partial = set()
        for pair in rk.get('partial') or []:
            if not isinstance(pair, list) or len(pair) != 2 or any(p not in ckeys for p in pair):
                raise ContentError(f'{kw}.partial: пары выводов из conclusions')
            partial.add(frozenset(pair))
        value = None
        if rk.get('value'):
            vw = f'{kw}.value'
            value = ValueSpec(title=_need(rk['value'], 'title', vw), max=_int(rk['value'], 'max', vw, 1, 9999),
                              tolerance=_int(rk['value'], 'tolerance', vw, 0, 9999, default=0))
        news = _need(rk, 'news', kw)
        if news not in sounds:
            raise ContentError(f'{kw}.news: неизвестный звук {news}')
        kinds[key] = ReportKind(key=key, title=_need(rk, 'title', kw), code=_template(rk, kw),
                                code_title=_need(rk, 'code_title', kw), conclusions=conclusions,
                                partial=frozenset(partial), value=value, news=news)

    sectors = {}
    seismic = kinds['seismic']
    for code, rs in (_need(raw_kinds['seismic'], 'sectors', f'{where}.reports.seismic') or {}).items():
        sw = f'{where}.reports.seismic.sectors.{code}'
        code = _code(seismic.code, code, sw)
        answer = _need(rs, 'answer', sw)
        if seismic.conclusion(answer) is None:
            raise ContentError(f'{sw}.answer: нет такого вывода')
        sectors[code] = Sector(code=code, title=_need(rs, 'title', sw), answer=answer)

    # спектрометр
    sp = _need(raw, 'spectrometer', where)
    spw = f'{where}.spectrometer'
    colors = []
    for i, rc in enumerate(_need(sp, 'colors', spw)):
        cw = f'{spw}.colors[{i}]'
        color = Color(key=_need(rc, 'key', cw), title=_need(rc, 'title', cw), color=_need(rc, 'color', cw))
        if not KEY.match(color.key) or color.key in [c.key for c in colors]:
            raise ContentError(f'{cw}: ключ латиницей, без повторов')
        colors.append(color)
    if not 2 <= len(colors) <= 6:
        raise ContentError(f'{spw}.colors: от 2 до 6 цветов')
    color_keys = {c.key for c in colors}
    shapes = []
    for i, rs in enumerate(_need(sp, 'shapes', spw)):
        shw = f'{spw}.shapes[{i}]'
        shapes.append(Shape(key=_need(rs, 'key', shw), title=_need(rs, 'title', shw), note=str(rs.get('note') or '')))
    if len({s.key for s in shapes}) != len(shapes):
        raise ContentError(f'{spw}.shapes: повтор ключа')
    catalog, tables = parse_minerals(_need(sp, 'minerals', spw), _need(sp, 'tables', spw), color_keys, spw)
    minerals = kinds['minerals']
    samples = {}
    for num, comp in (_need(sp, 'samples', spw) or {}).items():
        smw = f'{spw}.samples.{num}'
        num = _code(minerals.code, num, smw)
        if not isinstance(comp, dict) or set(comp) - color_keys:
            raise ContentError(f'{smw}: состав — капельки известных цветов')
        counts = {c.key: int(comp.get(c.key, 0) or 0) for c in colors}
        if any(v < 0 for v in counts.values()) or not sum(counts.values()):
            raise ContentError(f'{smw}: число капелек от нуля, хотя бы одна')
        samples[num] = counts
    threshold = float(sp.get('threshold', 0.5))
    if not 0 < threshold <= 1:
        raise ContentError(f'{spw}.threshold: доля от 0 до 1')
    spectro = Spectrometer(colors=tuple(colors), shapes=tuple(shapes), minerals=catalog, tables=tables,
                           samples=samples, threshold=threshold,
                           tolerance=_int(sp, 'tolerance', spw, 0, 10, default=1))

    # типы экземпляров для донесения «Минералы»
    stw = f'{where}.sample_types'
    st_raw = _need(raw, 'sample_types', where)
    if not isinstance(st_raw, dict):
        raise ContentError(f'{stw}: ожидается словарь')
    st_threshold = float(st_raw.get('threshold', 0.5))
    if not 0 < st_threshold <= 1:
        raise ContentError(f'{stw}.threshold: доля от 0 до 1')
    sample_types = SampleTypes(colors=tuple(colors), threshold=st_threshold,
                               types=parse_sample_types(_need(st_raw, 'types', stw), color_keys, stw))

    # объекты Вуали
    vr = _need(raw, 'veil', where)
    vw = f'{where}.veil'
    objects = []
    for i, ro in enumerate(_need(vr, 'objects', vw)):
        ow = f'{vw}.objects[{i}]'
        sector = _code(kinds['objects'].code, _need(ro, 'sector', ow), f'{ow}.sector')
        bearing = _int(ro, 'bearing', ow, 0, 359)
        hidden = tuple(ro.get('hidden_for') or ())
        if set(hidden) - set(engine.STATIONS):
            raise ContentError(f'{ow}.hidden_for: только станции')
        objects.append(VeilObject(
            sector=sector, name=_need(ro, 'name', ow), bearing=bearing,
            distance=_int(ro, 'distance', ow, 0, engine.RADAR_RANGE),
            heading=_int(ro, 'heading', ow, 0, 359, default=bearing),
            speed=_int(ro, 'speed', ow, 1, engine.MAX_SPEED), hidden_for=hidden, note=str(ro.get('note') or '')))
    if len({o.sector for o in objects}) != len(objects):
        raise ContentError(f'{vw}.objects: повтор сектора')
    veil = Veil(max_tracked=_int(vr, 'max_tracked', vw, 1, 5, default=2),
                danger_speed=_int(vr, 'danger_speed', vw, 1, engine.MAX_SPEED), objects=tuple(objects))

    # интерферометр
    ir = _need(raw, 'interferometer', where)
    iw = f'{where}.interferometer'
    targets = []
    for i, rt in enumerate(_need(ir, 'targets', iw)):
        tw = f'{iw}.targets[{i}]'
        target = Target(key=_need(rt, 'key', tw), title=_need(rt, 'title', tw), result=_need(rt, 'result', tw),
                        sector=str(rt.get('sector') or ''))
        if not KEY.match(target.key) or target.key in [t.key for t in targets]:
            raise ContentError(f'{tw}.key: латиницей, без повторов')
        if target.sector and veil.object(target.sector) is None:
            raise ContentError(f'{tw}.sector: нет такого объекта Вуали')
        targets.append(target)
    interferometer = Interferometer(numbers=_int(ir, 'numbers', iw, 1, 6), digits=_int(ir, 'digits', iw, 1, 3),
                                    duration=_int(ir, 'duration', iw, 10, 1800), targets=tuple(targets))

    paperwork = parse_paperwork(_need(raw, 'paperwork', where), f'{where}.paperwork')

    return Science(window=window, receipts=receipts, signers=signers, kinds=kinds, sectors=sectors,
                   spectrometer=spectro, sample_types=sample_types, veil=veil, interferometer=interferometer,
                   paperwork=paperwork)


MINERALS_MAX = 12
NAME_LIMIT = 60
NOTE_LIMIT = 160


def parse_minerals(raw_minerals, raw_tables, color_keys, where='minerals'):
    """Список минералов {ключ: {name, valuable, note}} и таблицы станций {станция: {цвет: ключ}}.

    Возвращает ({ключ: Mineral}, {станция: {цвет: Mineral}}). Тот же разбор — для правки на пульте.
    """
    if not isinstance(raw_minerals, dict) or not raw_minerals:
        raise ContentError(f'{where}.minerals: непустой словарь')
    if len(raw_minerals) > MINERALS_MAX:
        raise ContentError(f'{where}.minerals: не больше {MINERALS_MAX}')
    minerals = {}
    for key, rm in raw_minerals.items():
        mw = f'{where}.minerals.{key}'
        key = str(key)
        if not KEY.match(key) or not isinstance(rm, dict):
            raise ContentError(f'{mw}: ключ латиницей')
        name = re.sub(r'\s+', ' ', str(rm.get('name') or '')).strip()
        note = re.sub(r'\s+', ' ', str(rm.get('note') or '')).strip()
        if not name or len(name) > NAME_LIMIT:
            raise ContentError(f'{mw}: название от 1 до {NAME_LIMIT} знаков')
        if len(note) > NOTE_LIMIT:
            raise ContentError(f'{mw}: пометка не длиннее {NOTE_LIMIT} знаков')
        minerals[key] = Mineral(key=key, name=name, valuable=bool(rm.get('valuable', False)), note=note)
    if not isinstance(raw_tables, dict) or sorted(raw_tables) != sorted(engine.STATIONS):
        raise ContentError(f'{where}.tables: по таблице на каждую станцию')
    tables = {}
    for station in engine.STATIONS:
        table = {}
        for ck, mk in (raw_tables[station] or {}).items():
            tw = f'{where}.tables.{station}.{ck}'
            if ck not in color_keys:
                raise ContentError(f'{tw}: неизвестный цвет')
            if mk in (None, ''):
                continue
            if mk not in minerals:
                raise ContentError(f'{tw}: нет минерала {mk}')
            table[ck] = minerals[mk]
        tables[station] = table
    return minerals, tables


def minerals_data(spectro) -> dict:
    """Список минералов и таблицы станций в виде для JSON (правка на пульте)."""
    return {
        'minerals': {k: {'name': m.name, 'valuable': m.valuable, 'note': m.note} for k, m in spectro.minerals.items()},
        'tables': {s: {c: m.key for c, m in t.items()} for s, t in spectro.tables.items()},
    }


def with_minerals(spectro, data):
    """Спектрометр с другим списком минералов и таблицами (правка мастера на сеанс)."""
    if not isinstance(data, dict):
        raise ContentError('ожидается словарь')
    minerals, tables = parse_minerals(data.get('minerals'), data.get('tables'), {c.key for c in spectro.colors},
                                      'спектрометр')
    return dataclasses.replace(spectro, minerals=minerals, tables=tables)


def parse_sample_types(raw, color_keys, where='типы образцов'):
    """Типы экземпляров {цвет: {name, valuable}} → {цвет: SampleType}. Тот же разбор — для правки на пульте.

    Цвет без названия типа пропускается: на планшете он остаётся просто цветом.
    """
    if not isinstance(raw, dict):
        raise ContentError(f'{where}.types: ожидается словарь')
    types = {}
    for color, rt in raw.items():
        tw = f'{where}.types.{color}'
        if color not in color_keys:
            raise ContentError(f'{tw}: неизвестный цвет')
        if rt in (None, ''):
            continue
        if not isinstance(rt, dict):
            raise ContentError(f'{tw}: ожидается словарь')
        name = re.sub(r'\s+', ' ', str(rt.get('name') or '')).strip()
        if len(name) > NAME_LIMIT:
            raise ContentError(f'{tw}: название не длиннее {NAME_LIMIT} знаков')
        if name:
            types[color] = SampleType(color=color, name=name, valuable=bool(rt.get('valuable', False)))
    if not types:
        raise ContentError(f'{where}: задайте тип хотя бы для одного цвета')
    return types


def sample_types_data(st) -> dict:
    """Типы экземпляров в виде для JSON (правка на пульте)."""
    return {'types': {c: {'name': t.name, 'valuable': t.valuable} for c, t in st.types.items()}}


def with_sample_types(st, data):
    """Типы экземпляров с правкой мастера на сеанс."""
    if not isinstance(data, dict):
        raise ContentError('ожидается словарь')
    return dataclasses.replace(st, types=parse_sample_types(data.get('types'), {c.key for c in st.colors}))


def parse_paperwork(raw, where) -> Paperwork:
    """Реквизиты бланков: буквы станций в номерах, акт анализа, донесение."""
    if not isinstance(raw, dict):
        raise ContentError(f'{where}: ожидается словарь')
    prefix = {str(k): str(v) for k, v in dict(_need(raw, 'prefix', where)).items()}
    if sorted(prefix) != sorted(engine.STATIONS) or not all(prefix.values()):
        raise ContentError(f'{where}.prefix: буква на каждую станцию')

    def paper(key):
        pw = f'{where}.{key}'
        rp = _need(raw, key, where)
        attach = rp.get('attach') or {}
        if isinstance(attach, str):
            attach = {'': attach}
        if not isinstance(attach, dict):
            raise ContentError(f'{pw}.attach: строка или словарь')
        if key == 'report' and set(attach) - set(REPORT_KINDS):
            raise ContentError(f'{pw}.attach: по типам донесений {", ".join(REPORT_KINDS)}')
        return Paper(title=str(_need(rp, 'title', pw)), form=str(_need(rp, 'form', pw)),
                     grif=str(_need(rp, 'grif', pw)), executor=str(rp.get('executor') or ''),
                     visas=tuple(str(v) for v in (rp.get('visas') or ())),
                     attach={str(k): str(v) for k, v in attach.items()})

    return Paperwork(prefix=prefix, analysis=paper('analysis'), report=paper('report'))


@functools.lru_cache(maxsize=8)
def load(name: str = DEFAULT_CONTENT) -> Content:
    if not KEY.match(name):
        raise ContentError('имя контента — латиница')
    path = DATA_DIR / f'{name}.yaml'
    with path.open(encoding='utf-8') as fh:
        return parse(yaml.safe_load(fh))
