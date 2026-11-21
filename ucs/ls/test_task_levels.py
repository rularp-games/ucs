"""Повышенная ступень тренировок: пятая ступень каждой из шести моделей (флаг `extra` генераторов).

Проверяется: когда ступень нужна (`engine.extra_step`), что без флага задачи прежние, что каждая
новая задача детерминирована, решаема и проверяется сервером, и что страницы моделей показывают
новое правило, не выдавая ответа. Страницы проверяются через настоящие представления с подложенной
задачей; это тесты Django, а не живой прогон на устройстве.
"""

import itertools
import json
import math
import random
import subprocess
import time
from datetime import timedelta
from unittest import skipUnless

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from . import engine, services
from .models import Player, TaskAttempt
from .tests import MOVE_JS, NODE, solve_move

# Контексты, где ступень включается в игре по `extra_step`, и 50% на «Сбоях» — проверка формы
# полной задачи вместе со сбоями этапа.
CONTEXTS = ((50, 1), (75, 1), (75, 2), (50, 2))
SEEDS = range(60)


def cell_of(label):
    return ord(label[0]) - ord('A'), int(label[1:]) - 1


def without_flag(gen, *args):
    return gen(*args), gen(*args, extra=False)


class PolicyTests(SimpleTestCase):
    def test_extra_step_only_at_stage_ceiling(self):
        expected = {(50, 1), (75, 1), (75, 2)}
        for level in (0, 25, 50, 75, 100):
            for stage in (1, 2, 3):
                self.assertEqual(engine.extra_step(level, stage), (level, stage) in expected, (level, stage))

    def test_flag_ignored_with_instruction_and_on_ready_stage(self):
        for seed in range(6):
            for level, stage in ((0, 1), (25, 2), (50, 3), (75, 3)):
                self.assertEqual(engine.gen_nav(seed, level, stage, extra=True), engine.gen_nav(seed, level, stage))
                self.assertEqual(engine.gen_parts(seed, level, stage, 3, extra=True),
                                 engine.gen_parts(seed, level, stage, 3))
                self.assertEqual(engine.gen_sense(seed, level, stage, extra=True), engine.gen_sense(seed, level, stage))
                self.assertEqual(engine.gen_fire(seed, level, stage, extra=True), engine.gen_fire(seed, level, stage))
                self.assertEqual(engine.gen_move(seed, level, stage, 1.0, 1, extra=True),
                                 engine.gen_move(seed, level, stage, 1.0, 1))
            self.assertEqual(engine.gen_energy(seed, 25, 2, extra=True), engine.gen_energy(seed, 25, 2))

    def test_without_flag_tasks_have_no_extra_fields(self):
        for level in (0, 25, 50, 75):
            for stage in (1, 2, 3):
                tasks = [
                    *without_flag(engine.gen_nav, 4, level, stage),
                    *without_flag(engine.gen_move, 4, level, stage, 0.0, 1),
                    *without_flag(engine.gen_parts, 4, level, stage, 1),
                    *without_flag(engine.gen_sense, 4, level, stage),
                    *without_flag(engine.gen_fire, 4, level, stage),
                ]
                for a, b in zip(tasks[::2], tasks[1::2]):
                    self.assertEqual(a, b)
                    self.assertNotIn('extra', a)
                    self.assertNotIn('extra_text', a)
                    self.assertNotIn('blind', a.get('physics', {}))
                fire = engine.gen_fire(4, level, stage)
                self.assertNotIn('range', fire['criteria'])
                self.assertTrue(all('range' not in t for t in fire['targets']))

    def test_extra_is_deterministic_and_named(self):
        for level, stage in CONTEXTS:
            pairs = [
                (engine.gen_nav(7, level, stage, extra=True), engine.gen_nav(7, level, stage, extra=True)),
                (engine.gen_move(7, level, stage, 2.0, 1, extra=True), engine.gen_move(7, level, stage, 2.0, 1, extra=True)),
                (engine.gen_parts(7, level, stage, 1, extra=True), engine.gen_parts(7, level, stage, 1, extra=True)),
                (engine.gen_sense(7, level, stage, extra=True), engine.gen_sense(7, level, stage, extra=True)),
                (engine.gen_fire(7, level, stage, extra=True), engine.gen_fire(7, level, stage, extra=True)),
                (engine.gen_energy(7, level, stage, extra=True), engine.gen_energy(7, level, stage, extra=True)),
            ]
            for a, b in pairs:
                self.assertEqual(a, b, a['kind'])
                self.assertIs(a['extra'], True)
                self.assertTrue(a['extra_text'])
                json.dumps(a)  # задача ложится в JSON-поле игрока

    def test_summary_marks_extra(self):
        task = engine.gen_nav(2, 50, 1, extra=True)
        summary = engine.attempt_summary(task, {'answer': ''})
        self.assertIs(summary['extra'], True)
        self.assertIn('повышенная ступень', engine.summary_text(summary))
        self.assertNotIn('extra', engine.attempt_summary(engine.gen_nav(2, 50, 1)))


class NavExtraTests(SimpleTestCase):
    def assertCardMatches(self, task, label, card):
        stars = [tuple(s) for s in task['stars']]
        c, r = cell_of(label)
        back = [engine._rotate(x, y, (360 - card['rot']) % 360) for x, y in card['points']]
        found = [s for s in stars if int(s[0]) == c and int(s[1]) == r and all(
            any(abs(o[0] - (s[0] + dx)) < 0.02 and abs(o[1] - (s[1] + dy)) < 0.02 for o in stars)
            for dx, dy in back)]
        self.assertTrue(found, (task['seed'], label))

    def test_full_form_silent_third_beacon(self):
        for seed in SEEDS:
            for level, stage in ((50, 1), (50, 2)):
                task = engine.gen_nav(seed, level, stage, extra=True)
                beacons = task['beacons']
                self.assertEqual(len(task['cards']), 2)
                self.assertEqual(len(beacons), 3)
                (x1, y1), (x2, y2), (x3, y3) = (cell_of(b) for b in beacons)
                self.assertEqual((x3 * 2, y3 * 2), (x1 + x2, y1 + y2))
                self.assertEqual(len(set(beacons + [task['exit']])), 4)        # клик снимает отметку: всё разное
                ex, ey = cell_of(task['exit'])
                self.assertTrue(1 <= abs(ex - x3) <= 3 and 1 <= abs(ey - y3) <= 3)
                self.assertIn(engine.offset_text(ex - x3, ey - y3), task['exit_text'])
                self.assertIn('Маяк 3 молчит', task['exit_text'])
                for label, card in zip(beacons[:2], task['cards']):
                    self.assertCardMatches(task, label, card)
                    self.assertEqual(card['rot'] != 0, stage == 2)
                self.assertTrue(engine.check_nav(task, ','.join(engine.nav_expected(task))))
                self.assertFalse(engine.check_nav(task, beacons[:2] + [task['exit']]))      # прежний ответ
                self.assertFalse(engine.check_nav(task, [beacons[1], beacons[0], beacons[2], task['exit']]))
                self.assertNotIn(task['exit'], task['exit_text'] + task['extra_text'])

    def test_short_form_exit_between_two_cards(self):
        for seed in SEEDS:
            for level, stage in ((75, 1), (75, 2)):
                task = engine.gen_nav(seed, level, stage, extra=True)
                self.assertTrue(task['short'])
                self.assertEqual(task['beacons'], [])
                self.assertEqual(len(task['cards']), 2)
                (x1, y1), (x2, y2) = (cell_of(a) for a in task['anchors'])
                ex, ey = cell_of(task['exit'])
                self.assertEqual((ex * 2, ey * 2), (x1 + x2, y1 + y2))
                self.assertNotIn(task['exit'], task['anchors'])
                for label, card in zip(task['anchors'], task['cards']):
                    self.assertCardMatches(task, label, card)
                self.assertEqual(engine.nav_expected(task), [task['exit']])
                self.assertFalse(engine.check_nav(task, task['anchors'][0]))
                self.assertNotIn(task['exit'], task['exit_text'] + task['extra_text'])


class MoveExtraTests(SimpleTestCase):
    def test_blind_slot_keeps_physics_and_avoids_events(self):
        fps = engine.MOVE_FPS
        for seed in SEEDS:
            for level, stage in CONTEXTS:
                task = engine.gen_move(seed, level, stage, 0.0, seed % 2, extra=True)
                base = engine.gen_move(seed, level, stage, 0.0, seed % 2)
                p, q = task['physics'], base['physics']
                self.assertEqual({k: v for k, v in p.items() if k not in ('pushes', 'blind')},
                                 {k: v for k, v in q.items() if k != 'pushes'})
                self.assertEqual(task['seconds'], base['seconds'])
                self.assertTrue({tuple(x) for x in p['pushes']} <= {tuple(x) for x in q['pushes']})
                start, steps = p['blind']['start'], p['blind']['steps']
                self.assertEqual(steps, engine.MOVE_BLIND_SECONDS * fps)
                self.assertGreaterEqual(start, engine.MOVE_BLIND_FROM * fps)
                self.assertLessEqual(start + steps, (task['seconds'] - 2) * fps)
                for at, _ in p['pushes']:
                    self.assertFalse(start - fps // 2 <= at <= start + steps + fps // 2, (seed, level, stage))
                g = p['glitch']
                if g:
                    self.assertTrue(start + steps <= g['start'] - fps or start >= g['start'] + g['steps'] + fps)

    def test_solvable_and_checked_on_server(self):
        for seed, level, stage in ((1, 50, 1), (2, 75, 1), (3, 75, 2)):
            task = engine.gen_move(seed, level, stage, 1000.0, seed, extra=True)
            inputs = solve_move(task['physics'])
            record = engine.encode_move_record(inputs)
            self.assertTrue(engine.check_move(task, record, 1000.0 + task['seconds']), (seed, level, stage))
            half = engine.encode_move_record(inputs[:len(inputs) // 2])
            self.assertFalse(engine.check_move(task, half, 1000.0 + task['seconds']))   # не весь срок
            self.assertFalse(engine.check_move(task, record, 1000.0 + 2))                # слишком быстро

    @skipUnless(NODE, 'нужен node для сверки JS-физики')
    def test_js_physics_matches_python_with_blind(self):
        cases = []
        for seed in range(8):
            level, stage = CONTEXTS[seed % len(CONTEXTS)]
            p = engine.gen_move(seed * 104729, level, stage, hall=seed, extra=True)['physics']
            rng = random.Random(seed)
            inputs = [rng.choice((-1, 0, 0, 1)) for _ in range(p['steps'])]
            sim = engine.MoveSim(p)
            trace = [[sim.step(u), sim.x] for u in inputs]
            cases.append({'p': p, 'inputs': inputs, 'trace': trace})
        script = (
            "const {LsMoveSim} = require(process.argv[1]);"
            "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            "let bad = 0;"
            "for (const c of cases) { const s = new LsMoveSim(c.p);"
            " c.inputs.forEach((u, i) => { const ok = s.step(u);"
            " if (ok !== c.trace[i][0] || s.x !== c.trace[i][1]) bad++; }); }"
            "console.log(bad);"
        )
        result = subprocess.run([NODE, '-e', script, str(MOVE_JS)], input=json.dumps(cases),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.strip(), '0', result.stderr)


class PartsExtraTests(SimpleTestCase):
    @staticmethod
    def count(task, kind):
        return sum(1 for i in task['items'] if i['type'] == kind)

    def test_group_item_with_exception(self):
        for seed in range(120):
            for level, stage in CONTEXTS:
                task = engine.gen_parts(seed, level, stage, seed % 5, extra=True)
                base = engine.gen_parts(seed, level, stage, seed % 5)
                groups = [i for i in task['items'] if i['type'] == 'group']
                self.assertEqual(len(groups), 1)
                group = groups[0]
                self.assertEqual(len(task['items']), len(base['items']))
                for kind in ('function', 'condition', 'phantom'):
                    self.assertEqual(self.count(task, kind), self.count(base, kind), (seed, level, stage, kind))
                self.assertEqual(self.count(task, 'direct'), self.count(base, 'direct') - 1)
                self.assertRegex(group['label'], r'^все (створки|ориентации), кроме \1 [123]: \w+$')
                kind = engine._kind(task['switches'][group['keep']])
                members = {i for i, s in enumerate(task['switches']) if engine._kind(s) == kind}
                self.assertEqual({s for s, _ in group['sets']} | {group['keep']}, members)
                value = group['sets'][0][1]
                self.assertTrue(all(v == value for _, v in group['sets']))
                self.assertNotEqual(task['initial'][group['keep']], value)          # исключение стоит наоборот
                seen = set()
                for item in task['items']:
                    ids = {s for s, _ in item['sets']} | ({item['cond']} if 'cond' in item else set()) | (
                        {item['keep']} if 'keep' in item else set())
                    self.assertFalse(seen & ids, (seed, level, stage))
                    seen |= ids
                state, marked = engine.parts_target(task), engine.phantom_items(task)
                self.assertTrue(engine.check_parts(task, state, marked))
                sweep = list(state)
                sweep[group['keep']] = value                                         # «махнул всю группу»
                self.assertFalse(engine.check_parts(task, sweep, marked))
                self.assertFalse(engine.check_parts(task, task['initial'], marked))
                if task['short']:
                    real = [i for i in task['items'] if not i['phantom']]
                    done = [i for i in real if all(task['initial'][s] == v for s, v in i['sets'])]
                    self.assertEqual(len(done), 1)
                else:
                    for item in task['items']:
                        if not item['phantom']:
                            self.assertTrue(any(task['initial'][s] != v for s, v in item['sets']), item)


class SenseExtraTests(SimpleTestCase):
    def test_close_pair(self):
        lo, hi = engine.SENSE_PAIR
        for seed in SEEDS:
            for level, stage in CONTEXTS:
                task = engine.gen_sense(seed, level, stage, extra=True)
                row = engine.SENSE_TABLE[engine.tier(level)]
                self.assertEqual(task['need'], 2)
                self.assertIsNone(task['motion'])
                self.assertEqual(task['radius'], row['radius'])
                self.assertEqual(task['flash'], row['flash'])
                self.assertEqual(len(task['holes']), row['false'])
                (ax, ay), (bx, by) = task['targets']
                self.assertTrue(lo - 0.02 <= math.hypot(ax - bx, ay - by) <= hi + 0.02)
                for x, y in task['targets']:
                    self.assertTrue(engine.SENSE_EDGE - 0.01 <= x <= engine.NAV_COLS - engine.SENSE_EDGE + 0.01)
                    self.assertTrue(engine.SENSE_EDGE - 0.01 <= y <= engine.NAV_ROWS - engine.SENSE_EDGE + 0.01)
                    for hx, hy in task['holes']:
                        self.assertGreaterEqual(math.hypot(hx - x, hy - y), engine.SENSE_APART * 0.5 - 0.01)
                self.assertTrue(engine.check_sense(task, f'{ax}:{ay};{bx}:{by}'))
                self.assertTrue(engine.check_sense(task, f'{bx + 0.4}:{by};{ax}:{ay - 0.4}'))
                self.assertFalse(engine.check_sense(task, f'{ax}:{ay}'))
                mx, my = (ax + bx) / 2, (ay + by) / 2
                self.assertFalse(engine.check_sense(task, f'{mx}:{my};{mx}:{my}'))  # центр «восьмёрки» — мимо
                self.assertEqual(engine.attempt_summary(task)['masses'], 2)


class FireExtraTests(SimpleTestCase):
    def test_range_criterion(self):
        full_range_only = short_range_only = 0
        for seed in range(150):
            for level, stage in CONTEXTS:
                task = engine.gen_fire(seed, level, stage, extra=True)
                criteria = task['criteria']
                self.assertIn(criteria['range'], engine.FIRE_RANGES)
                self.assertIn(f'дальность не больше {criteria["range"]} км', engine.criteria_text(criteria))
                for target in task['targets']:
                    self.assertIn(target['range'], range(10, 81, 5))
                if not task['short']:
                    matches = [i for i, t in enumerate(task['targets']) if engine.target_matches(criteria, t)]
                    self.assertEqual(len(matches), 1)
                    self.assertLessEqual(task['targets'][matches[0]]['range'], criteria['range'])
                    self.assertTrue(engine.check_fire(task, str(matches[0])))
                    for i in range(len(task['targets'])):
                        if i != matches[0]:
                            self.assertFalse(engine.check_fire(task, str(i)))
                    full_range_only += sum(engine.violations(criteria, t) == {'range'} for t in task['targets'])
                    self.assertIsNone(task['time_limit'])
                else:
                    bad = engine.violations(criteria, task['targets'][0])
                    self.assertEqual(engine.check_fire(task, 'confirm'), not bad)
                    self.assertEqual(engine.check_fire(task, 'reject:range'), 'range' in bad)
                    for reason in bad:
                        self.assertTrue(engine.check_fire(task, f'reject:{reason}'))
                    short_range_only += bad == {'range'}
                    self.assertEqual(task['time_limit'], engine.FIRE_SHORT_SECONDS)
        self.assertGreater(full_range_only, 0)                 # дальность сама по себе отсекает цели
        self.assertGreater(short_range_only, 0)


class EnergyExtraTests(SimpleTestCase):
    def test_link_constraint(self):
        for seed in range(20):
            for level, stage in CONTEXTS:
                task = engine.gen_energy(seed, level, stage, extra=True)
                self.assertLessEqual(task['attempts'], engine.ENERGY_MAX_ATTEMPTS)
                (a, b), = task['links']
                self.assertIn((a, b), [(x, y) for x, y, _ in engine.ENERGY_LINKS])
                self.assertTrue(any(line.startswith('Связка: ') for line in engine.energy_req_text(task)))
                combos = [list(c) for c in itertools.product(range(engine.ENERGY_MAX_LEVEL + 1),
                                                             repeat=len(task['systems']))]
                valid = [c for c in combos if engine.energy_valid(task, c)]
                self.assertEqual(len(valid), task['solutions'])
                self.assertGreaterEqual(len(valid), 2)
                ia, ib = task['systems'].index(a), task['systems'].index(b)
                self.assertTrue(all(c[ia] >= c[ib] for c in valid))
                only_link = [c for c in combos if engine.energy_eval(task, c)['violations'] == [f'link:{a}:{b}']]
                self.assertTrue(only_link, (seed, level, stage))
                if task.get('options'):
                    self.assertEqual(len(task['options']), engine.ENERGY_OPTIONS)
                    good = [i for i, o in enumerate(task['options']) if engine.energy_valid(task, o)]
                    self.assertEqual(len(good), 2)
                    self.assertTrue(any(engine.energy_eval(task, o)['violations'] == [f'link:{a}:{b}']
                                        for o in task['options']))
                    for i in range(len(task['options'])):
                        self.assertEqual(engine.check_energy(task, f'o{i}'), i in good)
                else:
                    self.assertTrue(engine.check_energy(task, ','.join(map(str, valid[0]))))
                    wrong = ','.join(map(str, only_link[0]))
                    self.assertFalse(engine.check_energy(task, wrong))
                    self.assertTrue(engine.energy_note(task, wrong).startswith('Не выполнена связка: '))


class ExtraPageTests(TestCase):
    """Страницы моделей с задачей повышенной ступени: через настоящие представления, задача подложена
    в `Player.tasks` (представление выдаёт сохранённую задачу, пока уровень не изменился)."""

    def setUp(self):
        self.game = services.create_game('LV', 'levels-test', 'game', 3)
        self.player = Player.objects.filter(game=self.game).order_by('id').first()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})

    def put(self, param, level, minutes, task, issued_at=None):
        self.game.started_at = timezone.now() - timedelta(minutes=minutes)
        self.game.save()
        self.player.refresh_from_db()
        self.player.set_sync(param, level)
        task.update({'level': level, 'stage': engine.stage(minutes), 'issued_at': issued_at or time.time()})
        self.player.tasks = {param: task}
        self.player.save()
        return task

    def page(self, param):
        response = self.client.get(reverse('ls:model', args=[param]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def answer(self, param, data):
        self.client.post(reverse('ls:model', args=[param]), data)
        return TaskAttempt.objects.filter(player=self.player, param=param).order_by('-id').first()

    def assertExtraPage(self, html, task):
        self.assertIn('Повышенная ступень.', html)
        self.assertIn(task['extra_text'], html)
        self.assertIn('.extra-note', html)
        self.assertIn('@media (max-width: 600px) { .extra-note', html)
        # Задача целиком в страницу не попадает: ни ответа, ни служебных полей.
        for key in ('"anchors":', '"targets":', '"masses":', '"keep":', '"criteria":', '"links":', '"exit":'):
            self.assertNotIn(key, html)

    def assertCappedSuccess(self, attempt, param, level):
        self.assertTrue(attempt.success)
        self.assertIs(attempt.summary.get('extra'), True)
        self.player.refresh_from_db()
        self.assertEqual(self.player.get_sync(param), level)       # предел этапа: процент не вырос

    def test_regular_page_has_no_extra_note(self):
        self.game.started_at = timezone.now() - timedelta(minutes=20)
        self.game.save()
        for param in ('nav', 'move', 'parts', 'energy'):
            html = self.page(param)
            self.assertNotIn('Повышенная ступень.', html)
            self.assertNotIn('reject:range', html)
            self.assertNotIn('id="lost"', html)

    def test_nav_full_and_short(self):
        task = self.put('nav', 50, 20, engine.gen_nav(11, 50, 1, extra=True))
        html = self.page('nav')
        self.assertExtraPage(html, task)
        line = html[html.index('class="panel task-line"'):]
        line = line[:line.index('</div>')]
        self.assertIn('Маяки 1 и 2 — на карточках созвездий.', line)
        self.assertNotIn(task['exit'], line)
        self.assertRegex(html, r'id="nav-need"[^>]*>4</script>')                 # маяки 1–3 и выход
        self.assertFalse(self.answer('nav', {'answer': ','.join(task['beacons'][:2] + [task['exit']])}).success)
        task = self.put('nav', 50, 20, engine.gen_nav(11, 50, 1, extra=True))
        self.assertCappedSuccess(self.answer('nav', {'answer': ','.join(engine.nav_expected(task))}), 'nav', 50)
        short = self.put('nav', 75, 50, engine.gen_nav(12, 75, 2, extra=True))
        html = self.page('nav')
        self.assertIn('Маяки 1 и 2 — на карточках созвездий.', html)
        self.assertEqual(html.count('class="ncard"'), 2)
        self.assertCappedSuccess(self.answer('nav', {'answer': short['exit']}), 'nav', 75)

    def test_move_blind_label_and_server_check(self):
        task = engine.gen_move(5, 50, 1, 0.0, 1, extra=True)
        task = self.put('move', 50, 20, task, issued_at=time.time() - task['seconds'] - 1)
        html = self.page('move')
        self.assertExtraPage(html, task)
        self.assertIn('id="lost"', html)
        self.assertIn('"blind": {"start": %d' % task['physics']['blind']['start'], html)
        record = engine.encode_move_record(solve_move(task['physics']))
        self.assertCappedSuccess(self.answer('move', {'record': record}), 'move', 50)

    def test_parts_group_item(self):
        task = self.put('parts', 50, 20, engine.gen_parts(21, 50, 1, 2, extra=True))
        html = self.page('parts')
        self.assertExtraPage(html, task)
        group = next(i for i in task['items'] if i['type'] == 'group')
        self.assertIn(group['label'], html)
        state = ''.join('1' if v else '0' for v in engine.parts_target(task))
        sweep = list(state)
        sweep[group['keep']] = '1' if group['sets'][0][1] else '0'
        self.assertFalse(self.answer('parts', {'answer': ''.join(sweep), 'missing': ''}).success)
        task = self.put('parts', 50, 20, engine.gen_parts(21, 50, 1, 2, extra=True))
        missing = ','.join(str(n) for n in sorted(engine.phantom_items(task)))
        self.assertCappedSuccess(self.answer('parts', {'answer': state, 'missing': missing}), 'parts', 50)

    def test_sense_close_pair(self):
        task = self.put('sense', 75, 50, engine.gen_sense(8, 75, 2, extra=True))
        html = self.page('sense')
        self.assertExtraPage(html, task)
        self.assertIn('Источников давления: 2.', html)
        self.assertIn('var need = 2,', html)
        (ax, ay), (bx, by) = task['targets']
        self.assertCappedSuccess(self.answer('sense', {'answer': f'{ax}:{ay};{bx}:{by}'}), 'sense', 75)

    def test_fire_range_on_short_and_full(self):
        task = self.put('fire', 75, 50, engine.gen_fire(9, 75, 2, extra=True))
        html = self.page('fire')
        self.assertExtraPage(html, task)
        self.assertIn('дальность не больше', html)
        self.assertEqual(html.count('value="reject:range"'), 1)
        self.assertIn(f'{task["targets"][0]["range"]} км', html)
        bad = engine.violations(task['criteria'], task['targets'][0])
        answer = 'confirm' if not bad else f'reject:{sorted(bad)[0]}'
        self.assertCappedSuccess(self.answer('fire', {'answer': answer}), 'fire', 75)
        full = self.put('fire', 50, 20, engine.gen_fire(10, 50, 1, extra=True))
        html = self.page('fire')
        self.assertEqual(html.count('class="range"'), len(full['targets']))
        self.assertNotIn('value="reject:range"', html)
        self.assertCappedSuccess(self.answer('fire', {'answer': engine.fire_expected(full)}), 'fire', 50)

    def test_energy_link_line(self):
        task = self.put('energy', 50, 20, engine.gen_energy(13, 50, 1, extra=True))
        html = self.page('energy')
        self.assertExtraPage(html, task)
        self.assertIn('Связка: ', html)
        combos = itertools.product(range(engine.ENERGY_MAX_LEVEL + 1), repeat=len(task['systems']))
        layout = next(list(c) for c in combos if engine.energy_valid(task, list(c)))
        self.assertCappedSuccess(self.answer('energy', {'answer': ','.join(map(str, layout))}), 'energy', 50)
