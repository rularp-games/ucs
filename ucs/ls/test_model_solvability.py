"""Проходимость тренировочных моделей: у каждой задачи есть принимаемый ответ, и всё нужное для него видно.

Массовые проверки по зёрнам идут по всем ступеням синхронизации (0/25/50/75), этапам (1–3) и повышенной
ступени (`extra` там, где флаг действует). Быстрый прогон берёт несколько зёрен на сочетание; тяжёлый —
сотни (`LS_MODEL_HEAVY=1`). Шаблоны моделей проверяются рендером их блоков без базового шаблона, поэтому
тесты не зависят от поста, входа и представлений.
"""

import itertools
import json
import math
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.template import Context, Template
from django.test import SimpleTestCase

from . import engine

HEAVY = bool(os.environ.get('LS_MODEL_HEAVY'))
heavy = skipUnless(HEAVY, 'тяжёлый прогон: LS_MODEL_HEAVY=1')
TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
NODE = shutil.which('node')
MOVE_JS = TEMPLATES / '_move_physics.js'

LEVELS = (0, 25, 50, 75)
STAGES = (1, 2, 3)
PHONE_CONTENT_PX = 336      # телефон 360 px: поле 20 px с каждой стороны, обёртка поля −8 px
TOUCH_PX = 22               # половина касания пальцем (≈ 44 px)


def configs():
    """Все сочетания (уровень, этап, extra), где флаг повышенной ступени действует — и с ним, и без."""
    for level in LEVELS:
        for stage in STAGES:
            yield level, stage, False
            if engine._extra_on(level, stage, True):
                yield level, stage, True


def seeds(quick: int, full: int):
    return range(full if HEAVY else quick)


def render_blocks(name: str, context: dict) -> str:
    """Блоки шаблона модели без `extends`: инструкция, стиль, задача и скрипт подряд."""
    source = (TEMPLATES / name).read_text(encoding='utf-8')
    source = re.sub(r'\{%\s*extends\s+[^%]*%\}', '', source, count=1)
    return Template(source).render(Context(context))


def cell_of(label: str) -> tuple[int, int]:
    return ord(label[0]) - ord('A'), int(label[1:]) - 1


# --- Маяки -------------------------------------------------------------------

def nav_beacon_star(task: dict, card: dict) -> int:
    """Номер звезды поля, вокруг которой стоит рисунок карточки (с обратным поворотом)."""
    stars = [tuple(s) for s in task['stars']]
    back = [engine._rotate(x, y, (360 - card['rot']) % 360) for x, y in card['points']]
    found = [i for i, s in enumerate(stars) if all(
        any(abs(o[0] - (s[0] + dx)) < 0.02 and abs(o[1] - (s[1] + dy)) < 0.02 for o in stars) for dx, dy in back)]
    assert len(found) == 1, (task['seed'], found)
    return found[0]


def nav_lookalike_error(stars: list[tuple[float, float]], index: int) -> float:
    """Насколько близок самый похожий двойник: другая звезда, чьи три ближайших соседа при каком-нибудь
    повороте стоят как у звезды `index`. Число — наибольшее расхождение соседей, клетки (перебор)."""
    def near(i):
        x, y = stars[i]
        rest = sorted((math.hypot(sx - x, sy - y), sx - x, sy - y) for n, (sx, sy) in enumerate(stars) if n != i)
        return [(dx, dy) for _, dx, dy in rest[:3]]
    pattern = near(index)
    best = math.inf
    for n in range(len(stars)):
        if n == index:
            continue
        others = near(n)
        for degrees in (0, 90, 180, 270):
            turned = [engine._rotate(dx, dy, degrees) for dx, dy in pattern]
            for order in itertools.permutations(others):
                best = min(best, max(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(turned, order)))
    return best


class NavSolvabilityTests(SimpleTestCase):
    def test_click_sequence_exists_and_is_accepted(self):
        for level, stage, extra in configs():
            for seed in seeds(12, 300):
                task = engine.gen_nav(seed, level, stage, extra=extra)
                expected = engine.nav_expected(task)
                where = (level, stage, extra, seed)
                # Повторное касание снимает отметку: клетки ответа все разные, иначе ответ не набрать.
                self.assertEqual(len(set(expected)), len(expected), where)
                for label in expected:
                    c, r = cell_of(label)
                    self.assertTrue(0 <= c < engine.NAV_COLS and 0 <= r < engine.NAV_ROWS, where)
                self.assertTrue(engine.check_nav(task, ','.join(expected)), where)
                if task['target']:
                    t = task['target']
                    # Метка цели и конец стрелки её сдвига за такт — на поле.
                    self.assertTrue(engine._inside(t['x'], t['y']) and engine._inside(t['x'] + t['dx'], t['y'] + t['dy']))
                    self.assertEqual(cell_of(task['exit']), (t['x'] + t['n'] * t['dx'], t['y'] + t['n'] * t['dy']))

    def test_constellation_cards_are_unique_by_eye(self):
        """У карточки нет двойника ближе полклетки (≈ 20 px на телефоне); раньше допуск 0,3 клетки
        оставлял двойников в 0,30–0,35 клетки почти в каждой задаче."""
        for level, stage, extra in configs():
            if engine.tier(level) < 2:
                continue
            for seed in seeds(4, 60):
                task = engine.gen_nav(seed, level, stage, extra=extra)
                stars = [tuple(s) for s in task['stars']]
                for card in task['cards']:
                    index = nav_beacon_star(task, card)
                    x, y = stars[index]
                    self.assertTrue(0.2 <= x % 1 <= 0.8 and 0.2 <= y % 1 <= 0.8)
                    self.assertGreaterEqual(nav_lookalike_error(stars, index), engine.NAV_LOOKALIKE,
                                            (level, stage, extra, seed))
                    self.assertEqual(card['rot'] != 0, stage >= 2)

    def test_cell_is_big_enough_on_phone(self):
        view_w = engine.NAV_COLS * 50 + 34 + 6           # как в views._field_context
        self.assertGreaterEqual(PHONE_CONTENT_PX * 50 / view_w, 36)

    def test_page_explains_rotation_and_intercept(self):
        rotated = engine.gen_nav(5, 50, 2)
        html = render_blocks('model_nav.html', {'task': rotated, 'nav_cards': [{}], 'instruction': False})
        self.assertIn('Корпус развернулся', html)
        plain = engine.gen_nav(5, 50, 1)
        self.assertNotIn('Корпус развернулся', render_blocks('model_nav.html', {'task': plain, 'nav_cards': [{}]}))
        intercept = engine.gen_nav(5, 75, 3)
        html = render_blocks('model_nav.html', {'task': intercept, 'target_mark': {'x': 1}})
        self.assertIn('сдвиг за один такт', html)


# --- Строй -------------------------------------------------------------------

def move_oracle(physics: dict) -> list[int]:
    """Перебор трёх нажатий с прогнозом на 0,8 с по точной физике задачи (знает дрейф и толчки):
    доказывает, что удерживающая запись существует."""
    def cost(sim, u):
        twin = sim.copy()
        worst = 0.0
        for k in range(24):
            if not twin.step(u if k < 6 else 0):
                return 10 + 24 - k
            center, half = engine.move_window(physics, twin.n - 1)
            worst = max(worst, abs(twin.x - center) / half)
        return worst + abs(twin.v) * 0.5

    sim = engine.MoveSim(physics)
    inputs = []
    for _ in range(physics['steps']):
        u = min((-1, 0, 1), key=lambda u: cost(sim, u))
        inputs.append(u)
        sim.step(u)
    return inputs


def move_player(p: dict, latency: int = 6, react: int = 12, aware: bool = True) -> bool:
    """Регулятор, похожий на игрока: видит шарик и метки с запаздыванием 0,2 с, дрейф оценивает по
    наблюдаемому ускорению, о толчках заранее не знает, метки во время «потери ведущего» продолжает по
    последней видимой скорости. О сбое тяги узнаёт по мерцанию через 0,4 с (`aware`: учитывает тип
    сбоя; иначе жмёт как обычно)."""
    dt = 1 / p['fps']
    glitch, blind = p['glitch'], p.get('blind')

    def window(n):
        if blind and blind['start'] <= n < blind['start'] + blind['steps']:
            m = blind['start'] - 1
            c0, h = engine.move_window(p, m)
            c1, _ = engine.move_window(p, m - 15)
            return c0 + (c0 - c1) / 15 * (n - m), engine.move_window(p, n)[1]
        return engine.move_window(p, n)

    def plan(x, v, angle, drift, inputs, start, invert, delayed):
        worst = 0.0
        history = list(delayed) if delayed is not None else None
        for k, u in enumerate(inputs):
            if invert:
                u = -u
            if history is not None:
                history.append(u)
                u = history[-1 - engine.MOVE_GLITCH_DELAY] if len(history) > engine.MOVE_GLITCH_DELAY else 0
            angle = angle + u * p['tilt_rate'] * dt if u else angle - angle * p['tilt_return'] * dt
            angle = max(-1.0, min(1.0, angle))
            v = v + (angle * p['gravity'] + drift) * dt
            v = v - v * p['damp'] * dt
            x = x + v * dt
            center, half = window(start + k)
            if abs(x - center) > half:
                return 10 + len(inputs) - k
            worst = max(worst, abs(x - center) / half)
        return worst + abs(v) * 0.5

    sim = engine.MoveSim(p)
    seen, pressed, drift = [], [], 0.0
    for n in range(p['steps']):
        k = n - latency
        x, v, angle = seen[k] if k >= 0 else (0.0, 0.0, 0.0)
        if k >= 1:
            raw = (seen[k][1] - seen[k - 1][1]) / dt + seen[k][1] * p['damp'] - seen[k - 1][2] * p['gravity']
            drift += (max(-0.6, min(0.6, raw)) - drift) * 0.08
        known = pressed[max(0, k + 1):n]
        on = glitch and aware and glitch['start'] + react <= n < glitch['start'] + glitch['steps'] + react
        invert = bool(on and glitch['type'] == 'invert')
        delayed = pressed[:max(0, k + 1)] if on and glitch['type'] == 'delay' else None
        u = min((-1, 0, 1), key=lambda u: plan(x, v, angle, drift, known + [u] * 6 + [0] * 18, max(0, k + 1),
                                               invert, delayed))
        pressed.append(u)
        if not sim.step(u):
            return False
        seen.append((sim.x, sim.v, sim.angle))
    return True


def move_configs():
    for level, stage, extra in configs():
        for hall in ((0, 1) if stage >= 2 else (0,)):
            yield level, stage, extra, hall


class MoveSolvabilityTests(SimpleTestCase):
    def test_holding_record_exists_for_every_glitch(self):
        for level, stage, extra, hall in move_configs():
            for seed in seeds(1, 40):
                task = engine.gen_move(seed, level, stage, 1000.0, hall, extra=extra)
                p = task['physics']
                if stage >= 2:
                    self.assertEqual(p['glitch']['type'], engine.MOVE_GLITCH_TYPES[hall])
                record = engine.encode_move_record(move_oracle(p))
                self.assertTrue(engine.check_move(task, record, 1000.0 + task['seconds']),
                                (level, stage, extra, hall, seed))

    def test_no_push_during_glitch_or_blind(self):
        fps = engine.MOVE_FPS
        for level, stage, extra, hall in move_configs():
            for seed in seeds(20, 300):
                p = engine.gen_move(seed, level, stage, 0.0, hall, extra=extra)['physics']
                g, b = p['glitch'], p.get('blind')
                for at, _ in p['pushes']:
                    if g:
                        self.assertFalse(g['start'] - fps <= at <= g['start'] + g['steps'] + fps)
                    if b:
                        self.assertFalse(b['start'] - fps // 2 <= at <= b['start'] + b['steps'] + fps // 2)
                if g:
                    self.assertLessEqual(g['start'] + g['steps'], p['steps'])

    def test_page_names_thrust_glitch(self):
        task = engine.gen_move(3, 50, 2, 0.0, 1)
        html = render_blocks('model_move.html', {'task': task, 'instruction': False})
        self.assertIn('Сбой тяги: пока планка мерцает', html)
        self.assertNotIn('Сбой тяги', render_blocks('model_move.html', {'task': engine.gen_move(3, 50, 1)}))

    def test_known_glitch_named_on_screen(self):
        for hall, glitch in enumerate(engine.MOVE_GLITCH_TYPES):
            fresh = engine.gen_move(3, 50, 2, 0.0, hall)
            seen = engine.gen_move(3, 50, 2, 0.0, hall, glitches_seen=[glitch])
            other = engine.gen_move(3, 50, 2, 0.0, hall, glitches_seen=[t for t in engine.MOVE_GLITCH_TYPES if t != glitch])
            self.assertNotIn('glitch_title', fresh)
            self.assertNotIn('glitch_title', other)                          # знаком другой тип — не назван
            self.assertEqual(seen['glitch_title'], engine.MOVE_GLITCH_TITLES[glitch])
            self.assertEqual(seen['physics'], fresh['physics'])                # физика та же
            html = render_blocks('model_move.html', {'task': seen})
            self.assertIn(f'Сбой тяги: <b>{engine.MOVE_GLITCH_TITLES[glitch]}</b>', html)
            self.assertIn(engine.MOVE_GLITCH_TEXTS[glitch], html)
            self.assertNotIn('наоборот или с запаздыванием', html)
            self.assertIn('наоборот или с запаздыванием', render_blocks('model_move.html', {'task': fresh}))
        self.assertNotIn('glitch_title', engine.gen_move(3, 50, 1, glitches_seen=engine.MOVE_GLITCH_TYPES))

    def test_push_strength_and_blind_length(self):
        pushes = {level: engine.gen_move(1, level)['physics']['push'] for level in LEVELS}
        self.assertEqual(pushes, {0: 0.3, 25: 0.3, 50: 0.25, 75: 0.3})
        self.assertEqual(engine.MOVE_BLIND_SECONDS, 2)
        task = engine.gen_move(1, 50, 1, extra=True)
        self.assertEqual(task['physics']['blind']['steps'], 2 * engine.MOVE_FPS)
        self.assertIn('на 2 с', task['extra_text'])

    @skipUnless(NODE, 'нужен node для сверки JS-физики')
    def test_js_physics_and_window_match_python(self):
        cases = []
        for n, (level, stage, extra, hall) in enumerate(move_configs()):
            p = engine.gen_move(n * 7919 + 1, level, stage, hall=hall, extra=extra)['physics']
            rng = random.Random(n)
            inputs = [rng.choice((-1, 0, 0, 1)) for _ in range(p['steps'])]
            sim = engine.MoveSim(p)
            trace = [[sim.step(u), sim.x] for u in inputs]
            windows = [list(engine.move_window(p, k)) for k in range(p['steps'])]
            cases.append({'p': p, 'inputs': inputs, 'trace': trace, 'windows': windows})
        script = (
            "const {LsMoveSim, lsMoveWindow} = require(process.argv[1]);"
            "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            "let bad = 0;"
            "for (const c of cases) { const s = new LsMoveSim(c.p);"
            " c.inputs.forEach((u, i) => { const ok = s.step(u);"
            " if (ok !== c.trace[i][0] || s.x !== c.trace[i][1]) bad++;"
            " const w = lsMoveWindow(c.p, i); if (w[0] !== c.windows[i][0] || w[1] !== c.windows[i][1]) bad++; }); }"
            "console.log(bad);"
        )
        result = subprocess.run([NODE, '-e', script, str(MOVE_JS)], input=json.dumps(cases),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.stdout.strip(), '0', result.stderr)

    @heavy
    def test_player_like_controller_mostly_holds(self):
        """Без знания будущего, с запаздыванием 0,2 с и узнавая сбой по мерцанию, регулятор проходит
        большинство обычных задач. Цифры по сочетаниям — в отчёте проверки; здесь только граница."""
        for level, stage, extra, hall in move_configs():
            if extra:
                continue
            fails = sum(not move_player(engine.gen_move(seed, level, stage, 0.0, hall)['physics'])
                        for seed in range(60))
            self.assertLess(fails / 60, 0.5, (level, stage, hall))


# --- Панель ------------------------------------------------------------------

def shown_functions(level: int, stage: int) -> set[str]:
    """Функции, расшифровку которых игрок видел до этой ступени: справочник на 0–25% и новые функции на 50%."""
    names = set()
    for lower in (0, 25):
        if lower <= level:
            names |= {line.split(' — ')[0] for line in engine.gen_parts(0, lower, stage)['reference']}
    if level >= 50:
        names |= {line.split(' — ')[0] for line in engine.gen_parts(0, 50, 1)['new_functions']}
    return names


class PartsSolvabilityTests(SimpleTestCase):
    def test_answer_exists_and_every_item_is_readable(self):
        panels = {name for level in LEVELS for stage in STAGES for name in engine.parts_panel(level, stage)}
        for level, stage, extra in configs():
            known = shown_functions(level, stage)
            for seed in seeds(30, 600):
                for hall in range(len(engine.PHANTOM_SWITCHES)):
                    task = engine.gen_parts(seed, level, stage, hall, extra=extra)
                    where = (level, stage, extra, seed, hall)
                    state = ''.join('1' if v else '0' for v in engine.parts_target(task))
                    missing = engine.phantom_items(task)
                    parsed = engine.parse_parts_answer(state, len(task['switches']))
                    self.assertTrue(engine.check_parts(task, parsed, engine.parse_marked(','.join(map(str, missing)))),
                                    where)
                    if missing:
                        self.assertTrue(task['marks'], where)              # фантом можно отметить
                    for item in task['items']:
                        if item['type'] == 'function':
                            # Функция расшифрована на экране или была расшифрована на прежней ступени.
                            self.assertTrue(item['label'] in known or any(
                                line.startswith(item['label'] + ' — ') for line in task['reference']), where)
                        if item['phantom']:
                            self.assertNotIn(item['label'].split(':')[0], panels)
                    if task['flip']:
                        touched = {s for i in task['items'] for s, _ in i['sets']} | {
                            i[key] for i in task['items'] for key in ('cond', 'keep') if key in i}
                        self.assertNotIn(task['flip']['switch'], touched, where)

    def test_new_functions_shown_at_fifty(self):
        task = engine.gen_parts(1, 50, 1)
        self.assertEqual(task['new_functions'], ['Походное положение — шасси: убрать, подвеска: убрать'])
        self.assertEqual(engine.gen_parts(1, 25, 1)['new_functions'], [])
        self.assertEqual(engine.gen_parts(1, 75, 1)['new_functions'], [])
        self.assertEqual(engine.gen_parts(1, 50, 3)['new_functions'], [])      # подвеска разделена
        html = render_blocks('model_parts.html', {'task': task, 'instruction': False, 'checklist': [], 'switches': []})
        self.assertIn('Походное положение — шасси: убрать, подвеска: убрать', html)

    def test_rules_visible_without_instruction(self):
        for seed in range(200):
            task = engine.gen_parts(seed, 50, 3, 1)
            if task['phantom']:
                break
        context = {'task': task, 'instruction': False, 'checklist': [], 'switches': []}
        html = render_blocks('model_parts.html', context)
        rules = html[html.index('id="parts-rules"'):]
        rules = rules[:rules.index('</p>')]
        self.assertIn('Нет на панели', rules)
        self.assertIn('сам сменить положение', rules)
        self.assertNotIn('id="parts-rules"', render_blocks('model_parts.html', {**context, 'instruction': True}))


# --- Давление ----------------------------------------------------------------

class SenseSolvabilityTests(SimpleTestCase):
    def test_every_void_has_a_ring_and_false_holes_do_not(self):
        for level, stage, extra in configs():
            for seed in seeds(25, 400):
                task = engine.gen_sense(seed, level, stage, extra=extra)
                where = (level, stage, extra, seed)
                radius = task['radius']
                shots = [task['masses']] + ([[task['motion']['second']]] if task['motion'] else [])
                for centres, stars in zip(shots, task['frames']):
                    for cx, cy in centres:
                        self.assertGreaterEqual(engine._ring_count(stars, (cx, cy), radius), engine.SENSE_RING_MIN, where)
                    # Яркие звёзды есть только у настоящих масс: у ложной пустоты кольца нет.
                    for x, y, size in stars:
                        if size >= engine.SENSE_RING_BRIGHT:
                            self.assertTrue(any(math.hypot(x - cx, y - cy) <= 1.5 * radius for cx, cy in centres), where)
                    for hx, hy in task['holes']:
                        self.assertFalse(any(math.hypot(x - hx, y - hy) <= radius for x, y, _ in stars), where)

    def test_answer_accepted_and_targets_apart(self):
        for level, stage, extra in configs():
            for seed in seeds(25, 400):
                task = engine.gen_sense(seed, level, stage, extra=extra)
                targets = [tuple(t) for t in task['targets']]
                self.assertTrue(engine.check_sense(task, ';'.join(f'{x}:{y}' for x, y in targets)))
                for x, y in targets:
                    self.assertTrue(0 < x < engine.NAV_COLS and 0 < y < engine.NAV_ROWS)
                for a, b in itertools.combinations(targets, 2):
                    self.assertGreater(math.dist(a, b), 2 * engine.SENSE_HIT)   # одно касание — одна масса

    def test_moving_mass_has_wider_hit(self):
        moving = engine.gen_sense(4, 25, 3)
        (tx, ty), = moving['targets']
        self.assertEqual(engine.sense_hit(moving), 1.0)
        self.assertTrue(engine.check_sense(moving, f'{tx + 0.95}:{ty}'))
        self.assertFalse(engine.check_sense(moving, f'{tx + 1.05}:{ty}'))
        still = engine.gen_sense(4, 25, 1)
        (sx, sy), = still['targets']
        self.assertEqual(engine.sense_hit(still), 0.7)
        self.assertFalse(engine.check_sense(still, f'{sx + 0.8}:{sy}'))

    def test_hit_radius_not_smaller_than_touch(self):
        self.assertGreaterEqual(engine.SENSE_HIT * 50 * PHONE_CONTENT_PX / (engine.NAV_COLS * 50), TOUCH_PX)

    def test_moving_frames_are_numbered(self):
        task = engine.gen_sense(4, 25, 3)
        frames = [[{'x': 1, 'y': 1, 'r': 2}], [{'x': 2, 'y': 2, 'r': 2}]]
        html = render_blocks('model_sense.html', {'task': task, 'frames': frames, 'need': 1, 'cell': 50,
                                                   'width': 400, 'height': 550, 'frame_ms': 1200})
        self.assertIn('кадр 1', html)
        self.assertIn('кадр 2', html)
        self.assertIn('Два кадра', html)


# --- Опознание ---------------------------------------------------------------

class FireSolvabilityTests(SimpleTestCase):
    def test_answer_exists_and_reason_button_shown(self):
        for level, stage, extra in configs():
            for seed in seeds(60, 1000):
                task = engine.gen_fire(seed, level, stage, extra=extra)
                where = (level, stage, extra, seed)
                criteria = task['criteria']
                if not task['short']:
                    matches = [i for i, t in enumerate(task['targets']) if engine.target_matches(criteria, t)]
                    self.assertEqual(len(matches), 1, where)
                    self.assertTrue(engine.check_fire(task, str(matches[0])))
                    continue
                bad = engine.violations(criteria, task['targets'][0])
                buttons = {r for r in engine.FIRE_REASONS if r != 'sector' or criteria['sector']}
                buttons |= {'range'} if criteria.get('range') else set()
                if bad:
                    self.assertTrue(bad <= buttons, where)                       # каждую причину можно назвать
                    self.assertTrue(engine.check_fire(task, f'reject:{sorted(bad)[0]}'))
                else:
                    self.assertTrue(engine.check_fire(task, 'confirm'))

    def test_timer_leaves_reading_time(self):
        for level, stage, extra in configs():
            task = engine.gen_fire(1, level, stage, extra=extra)
            limit = task['time_limit']
            if limit:
                per_target = limit / len(task['targets'])
                self.assertGreaterEqual(per_target, 7, (level, stage))
                self.assertTrue(engine.check_fire(task, engine.fire_expected(task) if not task['short'] else
                                                  ('confirm' if not engine.violations(task['criteria'], task['targets'][0])
                                                   else 'reject:' + sorted(engine.violations(task['criteria'],
                                                                                              task['targets'][0]))[0]),
                                                  elapsed=limit + engine.FIRE_TIME_TOLERANCE - 0.1))


# --- Питание -----------------------------------------------------------------

class EnergySolvabilityTests(SimpleTestCase):
    def test_valid_layout_reachable_with_level_buttons(self):
        for level, stage, extra in configs():
            for seed in seeds(3, 60):
                task = engine.gen_energy(seed, level, stage, extra=extra)
                where = (level, stage, extra, seed)
                combos = itertools.product(range(engine.ENERGY_MAX_LEVEL + 1), repeat=len(task['systems']))
                valid = [c for c in combos if engine.energy_valid(task, list(c))]
                self.assertGreaterEqual(len(valid), 2, where)
                if task.get('options'):
                    good = [i for i in range(len(task['options'])) if engine.check_energy(task, f'o{i}')]
                    self.assertEqual(len(good), 2, where)
                else:
                    self.assertTrue(engine.check_energy(task, ','.join(map(str, valid[0]))), where)

    def test_extra_text_matches_live_checks(self):
        task = engine.gen_energy(2, 50, 1, extra=True)
        self.assertNotIn('не проверяют', task['extra_text'])
        self.assertTrue(any(line.startswith('Связка: ') for line in engine.energy_req_text(task)))


# --- Инструкция --------------------------------------------------------------

class InstructionTests(SimpleTestCase):
    def test_collapsed_instruction_reopens_on_new_stage_or_level(self):
        source = (TEMPLATES / 'model_base.html').read_text(encoding='utf-8')
        self.assertIn('data-key="{{ param }}:{{ task.stage }}:{{ value }}"', source)
        self.assertIn("'ls-instr-' + d.dataset.key", source)
