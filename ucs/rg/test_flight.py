"""Топливо, метеорный поток, отметки за краем радара, стартовые позиции, служебный раздел станции,
минералы спектрометра и служебные бланки, облегчённый опрос поста."""

import copy
import json
import random

import yaml
from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from . import engine, loader, science, services
from .models import Analysis, Event, Game, Message, Report

CONTENT = loader.load()
POSTS = CONTENT.engine_posts()
FUEL = CONTENT.fuel
SPECTRO = CONTENT.science.spectrometer
G_CODE, L_CODE = CONTENT.consoles['gondwana']['code'], CONTENT.consoles['laurasia']['code']
G_KEY, L_KEY = CONTENT.consoles['gondwana']['deputy_key'], CONTENT.consoles['laurasia']['deputy_key']


def raw_content():
    with (loader.DATA_DIR / 'game.yaml').open(encoding='utf-8') as fh:
        return yaml.safe_load(fh)


def events(game):
    return list(Event.objects.filter(game=game).values_list('text', flat=True))


def put(game, mutate):
    """Поправить мир сеанса напрямую (подготовка положения для теста)."""
    game = Game.objects.get(pk=game.pk)
    world = copy.deepcopy(game.world)
    mutate(world)
    Game.objects.filter(pk=game.pk).update(world=world, version=game.version + 1)


def autopilot(speed, every=5, limit=1200):
    """Пилот без ошибок: раз в `every` шагов курс точно на узел, скорость `speed`. Возвращает (шаг, мир)."""
    world = engine.initial_world(POSTS, FUEL)
    for t in range(limit):
        hub = engine.find(world, 'connector')
        for sid in engine.STATIONS:
            obj = engine.find(world, sid)
            if obj['group'] == hub['group'] or t % every:
                continue
            diff = (engine._bearing(obj['x'], obj['y'], hub['x'], hub['y']) - obj['heading'] + 540) % 360 - 180
            while diff:
                n = min(engine.MAX_TURN, abs(diff))
                world = engine.control(world, sid, 'right' if diff > 0 else 'left', n, fuel=FUEL)
                diff -= n if diff > 0 else -n
            while engine.find(world, sid)['speed'] < speed:
                world = engine.control(world, sid, 'thrust', 1, fuel=FUEL)
        world, _ = engine.tick(world, FUEL)
        if world['assembled']:
            return t + 1, world
    return None, world


class FuelEngineTests(SimpleTestCase):
    def test_full_tank_and_spending_on_thrust_and_turns(self):
        world = engine.initial_world(POSTS, FUEL)
        self.assertEqual(engine.fuel_of(engine.find(world, 'gondwana')), FUEL['start'])
        self.assertIsNone(engine.fuel_of(engine.find(world, 'connector')))
        world = engine.control(world, 'gondwana', 'thrust', 3, fuel=FUEL)
        world = engine.control(world, 'gondwana', 'left', 20, fuel=FUEL)
        self.assertAlmostEqual(engine.fuel_of(engine.find(world, 'gondwana')),
                               FUEL['start'] - 3 * FUEL['thrust'] - 20 * FUEL['turn'])
        self.assertEqual(engine.fuel_of(engine.find(world, 'laurasia')), FUEL['start'])

    def test_speed_limit_costs_nothing_and_master_is_free(self):
        world = engine.initial_world(POSTS, FUEL)
        for _ in range(6):
            world = engine.control(world, 'laurasia', 'thrust', 5, fuel=FUEL)
        before = engine.fuel_of(engine.find(world, 'laurasia'))
        world = engine.control(world, 'laurasia', 'thrust', 5, fuel=FUEL)       # уже 30
        self.assertEqual(engine.fuel_of(engine.find(world, 'laurasia')), before)
        world = engine.control(world, 'laurasia', 'reverse', 5, master=True, fuel=FUEL)
        self.assertEqual(engine.fuel_of(engine.find(world, 'laurasia')), before)

    def test_low_tank_pays_part_and_empty_tank_drifts(self):
        world = engine.set_fuel(engine.initial_world(POSTS, FUEL), 'gondwana', 2.5 * FUEL['thrust'])
        world = engine.control(world, 'gondwana', 'thrust', 5, fuel=FUEL)
        g = engine.find(world, 'gondwana')
        self.assertEqual(g['speed'], 2)
        self.assertLess(engine.fuel_of(g), FUEL['thrust'])               # остатка не хватит на ещё одну единицу
        world = engine.set_fuel(world, 'gondwana', 0)
        with self.assertRaisesRegex(engine.EngineError, 'Топлива нет'):
            engine.control(world, 'gondwana', 'left', 1, fuel=FUEL)
        y = engine.find(world, 'gondwana')['y']
        world, _ = engine.advance(world, 3, FUEL)
        self.assertEqual(engine.find(world, 'gondwana')['y'], y + 3 * 2)  # дрейфует с прежней скоростью (курс 180)

    def test_dock_group_spends_fuel_of_who_steers(self):
        world = engine.docked_world(POSTS, FUEL)
        world = engine.control(world, 'laurasia', 'thrust', 4, fuel=FUEL)
        self.assertEqual(engine.find(world, 'gondwana')['speed'], 4)
        self.assertEqual(engine.fuel_of(engine.find(world, 'gondwana')), FUEL['start'])
        self.assertEqual(engine.fuel_of(engine.find(world, 'laurasia')), FUEL['start'] - 4 * FUEL['thrust'])
        world = engine.set_fuel(world, 'laurasia', 0)
        with self.assertRaises(engine.EngineError):
            engine.control(world, 'laurasia', 'thrust', 1, fuel=FUEL)
        world = engine.control(world, 'gondwana', 'thrust', 1, fuel=FUEL)      # соседи ещё могут
        self.assertEqual(engine.find(world, 'laurasia')['speed'], 5)

    def test_hekata_death_burns_fuel_once(self):
        world = engine.spawn_unknown_rocket(engine.spawn_hekata(engine.docked_world(POSTS, FUEL)))
        world, ev = engine.advance(world, 60, FUEL)
        self.assertIsNone(engine.find(world, 'hekata'))
        self.assertEqual([e['kind'] for e in ev if e['kind'] == 'fuel'], ['fuel'])
        for sid in engine.STATIONS:
            self.assertEqual(engine.fuel_of(engine.find(world, sid)), FUEL['start'] - FUEL['hekata'])

    def test_burn_and_empty_event(self):
        world = engine.set_fuel(engine.initial_world(POSTS, FUEL), 'gondwana', 10)
        world, ev = engine.burn_fuel(world, 25)
        self.assertEqual(engine.fuel_of(engine.find(world, 'gondwana')), 0)
        self.assertEqual(engine.fuel_of(engine.find(world, 'laurasia')), FUEL['start'] - 25)
        self.assertEqual([e['ids'] for e in ev], [['gondwana']])
        _, again = engine.burn_fuel(world, 25)
        self.assertNotIn(['gondwana'], [e['ids'] for e in again])            # на нуле — без повторов

    def test_world_before_fuel_has_full_tank(self):
        world = engine.initial_world(POSTS, FUEL)
        for obj in world['objects']:
            obj.pop('fuel', None)
        self.assertEqual(engine.view(world, 'gondwana')['me']['fuel'], round(FUEL['start']))
        world = engine.control(world, 'gondwana', 'thrust', 1, fuel=FUEL)
        self.assertEqual(engine.fuel_of(engine.find(world, 'gondwana')), FUEL['start'] - FUEL['thrust'])


class MeteorTests(SimpleTestCase):
    def test_stream_sounds_alarm_spends_fuel_and_stops_by_itself(self):
        world = engine.spawn_meteors(engine.docked_world(POSTS, FUEL), random.Random(3))
        self.assertTrue(engine.meteor_alarm(world))
        kinds = []
        for _ in range(900):
            world, ev = engine.tick(world, FUEL)
            kinds += [e['text'] for e in ev if e['kind'] == 'meteor']
            if not engine.meteor_alarm(world):
                break
        self.assertFalse(engine.meteor_alarm(world))
        self.assertEqual(kinds, ['Метеорный поток прошёл'])
        spent = FUEL['start'] - engine.fuel_of(engine.find(world, 'gondwana'))
        self.assertGreater(spent, 0)
        self.assertLess(spent, 10)                      # уклонение — понемногу

    def test_alarm_event_when_stream_arrives(self):
        world = engine.docked_world(POSTS, FUEL)
        hub = engine.find(world, 'connector')
        world['objects'].append(engine.make_object('meteor-x', 'КО', 'meteor', hub['x'] - 400, hub['y'], heading=90,
                                                   speed=10))
        self.assertFalse(engine.meteor_alarm(world))
        world, ev = engine.advance(world, 5, FUEL)
        self.assertIn('Метеорный поток у станций: маневровые двигатели', [e['text'] for e in ev])

    def test_far_objects_are_cleaned_up_from_every_post(self):
        world = engine.initial_world(POSTS, FUEL)
        g = engine.find(world, 'gondwana')
        world['objects'].append(engine.make_object('meteor-y', 'КО', 'meteor', g['x'] - 100, g['y'], speed=0))
        world, _ = engine.tick(world, FUEL)           # далеко от узла, но рядом со станцией — остаётся
        self.assertIsNotNone(engine.find(world, 'meteor-y'))
        engine.find(world, 'meteor-y')['x'] -= engine.METEOR_CLEANUP
        world, _ = engine.tick(world, FUEL)
        self.assertIsNone(engine.find(world, 'meteor-y'))


class EdgeMarkTests(SimpleTestCase):
    def test_far_hub_and_station_are_marks_with_bearing_and_distance(self):
        v = engine.view(engine.initial_world(POSTS, FUEL), 'gondwana')
        self.assertEqual(v['objects'], [])
        far = {o['id']: o for o in v['beyond']}
        self.assertEqual(set(far), {'connector', 'laurasia'})
        hub = far['connector']
        self.assertGreater(hub['dist'], engine.RADAR_RANGE)
        g, c = CONTENT.post('gondwana'), CONTENT.post('connector')
        self.assertEqual(hub['bearing'], engine._bearing(g.x, g.y, c.x, c.y))

    def test_nothing_secret_beyond_the_edge(self):
        world = engine.docked_world(POSTS, FUEL)
        hub = engine.find(world, 'connector')
        far = hub['x'] + 2 * engine.RADAR_RANGE
        world['objects'] += [
            engine.make_object('meteor-1', 'КО', 'meteor', far, hub['y']),
            engine.make_object('rocket-laurasia-1', 'Ракета 1', 'rocket', far, hub['y'] + 5, owner='laurasia'),
            engine.make_object('unknown-2', 'Неизвестный объект', 'rocket', far, hub['y'] + 9),
            {**engine.make_object('veil-a', 'КО-1', 'veil', far, hub['y'] + 15), 'track': ['laurasia']},
            {**engine.make_object('veil-b', 'КО-2', 'veil', far, hub['y'] + 20), 'track': ['gondwana']},
            engine.make_object('hekata', 'Геката-1', 'shuttle', far, hub['y'] + 30),
        ]
        for post in engine.POSTS:
            v = engine.view(world, post)
            self.assertEqual([o['id'] for o in v['beyond']], ['hekata'], post)
            self.assertEqual(v['objects'][:0], [])

    def test_docked_group_is_one_mark_with_names(self):
        v = engine.view(engine.docked_world(POSTS, FUEL), 'connector')
        self.assertEqual(len(v['objects']), 1)
        mark = v['objects'][0]
        self.assertEqual(mark['kind'], 'connector')
        self.assertEqual(mark['names'], ['Стыковочный узел', 'Гондвана-1', 'Лавразия-1'])
        self.assertEqual(set(mark['ids']), set(engine.POSTS))

    def test_console_targets_stay_separate(self):
        world = engine.initial_world(POSTS, FUEL)
        hub, lr, g = (engine.find(world, k) for k in ('connector', 'laurasia', 'gondwana'))
        lr['x'], lr['y'], lr['group'] = hub['x'], hub['y'], hub['group']
        g['x'], g['y'] = hub['x'] - 100, hub['y']
        self.assertEqual(len(engine.view(world, 'gondwana')['objects']), 1)
        self.assertEqual({t['id'] for t in engine.targets(world, 'gondwana')}, {'connector', 'laurasia'})


class StartPositionTests(SimpleTestCase):
    def test_start_is_beyond_radar_and_connector_sees_itself(self):
        world = engine.initial_world(POSTS, FUEL)
        hub = engine.find(world, 'connector')
        for sid in engine.STATIONS:
            st = engine.find(world, sid)
            self.assertGreater(((st['x'] - hub['x']) ** 2 + (st['y'] - hub['y']) ** 2) ** 0.5,
                               3 * engine.RADAR_RANGE)
        self.assertEqual([o['id'] for o in engine.view(world, 'connector')['objects']], ['connector'])
        # отметки узла и соседней станции на радаре станции не в одном направлении
        for sid in engine.STATIONS:
            far = {o['id']: o['bearing'] for o in engine.view(world, sid)['beyond']}
            other = next(k for k in far if k != 'connector')
            self.assertGreaterEqual(abs((far[other] - far['connector'] + 540) % 360 - 180), 5, sid)

    def test_docking_takes_minutes_with_reasonable_speed(self):
        t5, world = autopilot(5)
        self.assertTrue(world['assembled'])
        self.assertGreaterEqual(t5, 200)                # без разворота руками — уже больше трёх минут
        self.assertLessEqual(t5, 360)
        for sid in engine.STATIONS:
            self.assertGreater(engine.fuel_of(engine.find(world, sid)), 80)
        t4, _ = autopilot(4)
        self.assertGreater(t4, 300)
        t30, world = autopilot(30)
        self.assertLess(t30, 60)
        self.assertLess(engine.fuel_of(engine.find(world, 'gondwana')), FUEL['start'] - 30 * FUEL['thrust'] + 1e-9)  # разгон до 30 оплачен


class FuelServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')
        staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        self.master = Client()
        self.master.force_login(staff)
        self.act = reverse('rg:master_action', args=[self.game.pk])

    def test_fuel_on_post_and_master(self):
        services.control(self.game, 'gondwana', 'thrust', 2)
        state = services.post_state(self.game, 'gondwana')
        self.assertEqual(state['radar']['me']['fuel'], round(FUEL['start'] - 2 * FUEL['thrust']))
        self.assertNotIn('fuel', services.post_state(self.game, 'connector')['radar']['me'])
        master = services.master_state(self.game)
        self.assertEqual(master['fuel']['gondwana'], FUEL['start'] - 2 * FUEL['thrust'])

    def test_master_fuel_ops(self):
        for op, value, want in (('fuel:gondwana:set', '50', 50), ('fuel:gondwana:set', '+10', 60),
                                ('fuel:gondwana:set', '-100', 0)):
            res = self.master.post(self.act, {'op': op, 'value': value})
            self.assertEqual(res.status_code, 200, res.content)
            self.assertEqual(res.json()['fuel']['gondwana'], want)
        for value in ('400', 'x', ''):
            self.assertEqual(self.master.post(self.act, {'op': 'fuel:gondwana:set', 'value': value}).status_code, 400)
        self.assertEqual(self.master.post(self.act, {'op': 'fuel:connector:set', 'value': '5'}).status_code, 400)
        res = self.master.post(self.act, {'op': 'fuel:burn'}).json()
        self.assertEqual(res['fuel']['laurasia'], FUEL['start'] - FUEL['burn'])
        self.assertTrue(any('аварийный расход' in t for t in events(self.game)))
        self.assertTrue(any('топливо на нуле' in t for t in events(self.game)) or res['fuel']['gondwana'] == 0)

    def test_no_fuel_no_thrust_from_tablet(self):
        services.set_fuel(self.game, 'gondwana', 0)
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': 'gondwana'})
        r = c.post(reverse('rg:post_control'), {'op': 'thrust', 'n': 1})
        self.assertEqual(r.status_code, 400)
        self.assertIn('Топлива нет', r.json()['error'])

    def test_docked_scene_keeps_fuel_reset_refills(self):
        services.set_fuel(self.game, 'laurasia', 33)
        services.scene(self.game, 'docked')
        self.assertEqual(services.master_state(self.game)['fuel']['laurasia'], 33)
        services.scene(self.game, 'reset')
        self.assertEqual(services.master_state(self.game)['fuel']['laurasia'], FUEL['start'])

    def test_meteor_alarm_on_every_post_while_running(self):
        services.scene(self.game, 'docked')
        services.scene(self.game, 'meteors', random.Random(2))
        self.assertIsNone(services.post_state(self.game, 'gondwana')['alarm'])        # радар на паузе
        services.set_running(self.game, True)
        for post in engine.POSTS:
            alarm = services.post_state(self.game, post)['alarm']
            self.assertEqual(alarm['file'], CONTENT.alarm.file, post)
        self.assertTrue(services.master_state(self.game)['alarm'])
        services.scene(self.game, 'meteors_clear')
        self.assertIsNone(services.post_state(self.game, 'connector')['alarm'])

    def test_steps_and_page(self):
        ops = {a.op: act.title for act in CONTENT.acts for step in act.steps for a in step.actions}
        self.assertTrue(ops['scene:meteors'].startswith('Второй акт'))
        self.assertTrue(ops['fuel:burn'].startswith('Третий акт'))
        page = self.master.get(reverse('rg:master_game', args=[self.game.pk])).content.decode()
        for bit in ('data-op="scene:meteors"', 'data-op="fuel:burn"', 'data-range="1500"', 'id="sp-minerals"',
                    'data-fuel="gondwana"', 'id="papers"'):
            self.assertIn(bit, page)


class FuelLoaderTests(SimpleTestCase):
    def bad(self, change):
        data = raw_content()
        change(data)
        with self.assertRaises(loader.ContentError):
            loader.parse(data, check_files=False)

    def test_bad_fuel_and_alarm_rejected(self):
        self.bad(lambda d: d['fuel'].update(thrust='много'))
        self.bad(lambda d: d['fuel'].update(turn=-1))
        self.bad(lambda d: d['fuel'].update(rocket=5))
        self.bad(lambda d: d['fuel'].update(start=0))
        self.bad(lambda d: d['meteors'].update(alarm='nope'))
        self.bad(lambda d: d['acts'][0]['steps'][0]['do'].append('fuel:fill'))
        self.assertEqual(loader.parse_action('fuel:burn', CONTENT.channels, {}).label, 'Топливо: аварийный расход')


class ServiceAccessTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')
        services.set_strike(self.game, True)

    def client_for(self, post):
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return c

    def unlock(self, c, code):
        return c.post(reverse('rg:console_unlock'), {'code': code})

    def test_button_is_neutral_and_closed_state_says_nothing(self):
        c = self.client_for('gondwana')
        page = c.get(reverse('rg:post')).content.decode()
        self.assertIn('<button id="open-console">Служебный доступ</button>', page)
        self.assertNotIn('Ракетная установка</button>', page)
        self.assertIn('Код доступа', page)
        self.assertNotIn('Код ракетной', page)
        self.assertEqual(c.get(reverse('rg:post_state')).json()['console'], {'open': False})

    def test_opens_with_commander_code_or_deputy_key(self):
        c = self.client_for('gondwana')
        self.assertEqual(self.unlock(c, L_CODE).status_code, 400)            # код чужой станции
        self.assertEqual(self.unlock(c, '0000').status_code, 400)
        r = self.unlock(c, G_KEY).json()
        self.assertEqual((r['console']['open'], r['console']['by']), (True, 'deputy'))
        self.assertEqual(r['console']['strike']['need'], 'commander')
        r = self.unlock(self.client_for('gondwana'), G_CODE).json()
        self.assertEqual((r['console']['by'], r['console']['strike']['need']), ('commander', 'deputy'))
        texts = events(self.game)
        self.assertEqual(sum('Служебный доступ Гондвана: неверный код' in t for t in texts), 2)
        self.assertTrue(any('открыт вторым ключом замкома' in t for t in texts))
        self.assertTrue(any('открыт кодом командира' in t for t in texts))

    def test_ground_strike_needs_the_other_key(self):
        c = self.client_for('gondwana')
        self.unlock(c, G_KEY)                                               # открыл замком
        strike = reverse('rg:console_strike', args=['launch'])
        r = c.post(strike, {'digits': '3129', 'key': G_KEY})
        self.assertEqual(r.status_code, 400)
        self.assertIn('Код командира', r.json()['error'])
        self.assertTrue(any('неверный код командира' in t for t in events(self.game)))
        r = c.post(strike, {'digits': '3129', 'key': G_CODE}).json()
        self.assertTrue(r['console']['strike']['done'])

    def test_commander_opened_still_needs_deputy_key(self):
        c = self.client_for('laurasia')
        self.unlock(c, L_CODE)
        strike = reverse('rg:console_strike', args=['launch'])
        self.assertEqual(c.post(strike, {'digits': '5338', 'key': L_CODE}).status_code, 400)
        self.assertEqual(c.post(strike, {'digits': '5338', 'key': L_KEY}).status_code, 200)

    def test_connector_has_no_section_and_lock_closes_it(self):
        hub = self.client_for('connector')
        for code in (G_CODE, G_KEY):
            self.assertEqual(self.unlock(hub, code).status_code, 403)
        self.assertNotIn('console', hub.get(reverse('rg:post_state')).json())
        c = self.client_for('gondwana')
        self.unlock(c, G_KEY)
        services.lock_consoles(self.game)
        self.assertEqual(c.get(reverse('rg:post_state')).json()['console'], {'open': False})

    def test_old_session_format_still_counts_as_commander(self):
        c = self.client_for('gondwana')
        session = c.session
        session['rg_console'] = {'gondwana': Game.objects.get(pk=self.game.pk).console_lock}
        session.save()
        self.assertEqual(c.get(reverse('rg:post_state')).json()['console']['by'], 'commander')


class MineralTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def client_for(self, post):
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return c

    def analyze(self, c, sample, counts=None):
        counts = counts or SPECTRO.samples[sample]
        data = {'sample': sample, 'shape': 'whole', **{f'c_{k}': v for k, v in counts.items()}}
        return c.post(reverse('rg:post_science', args=['analyze']), data).json()

    def test_players_never_see_unknown_mineral_wording(self):
        for kind in CONTENT.science.kinds.values():
            for _, title in kind.conclusions:
                self.assertNotIn('неизвест', title.lower())
        g, lr = self.client_for('gondwana'), self.client_for('laurasia')
        blob = ''
        for c in (g, lr):
            for sample in SPECTRO.samples:
                blob += json.dumps(self.analyze(c, sample), ensure_ascii=False)
            c.post(reverse('rg:post_science', args=['report']),
                   {'kind': 'minerals', 'key': '03', 'conclusion': 'unknown', 'signer': 'Командир'})
            blob += c.get(reverse('rg:post')).content.decode()
            blob += json.dumps(c.get(reverse('rg:post_state')).json(), ensure_ascii=False)
        cfg = blob.split('id="science-config" type="application/json">')[1].split('</script>')[0]
        blob = (blob + json.dumps(json.loads(cfg), ensure_ascii=False)).lower()      # json_script экранирует кириллицу
        for word in ('неизвест', 'не расшифров', 'ни в одной таблице'):
            self.assertNotIn(word, blob)
        self.assertIn('требует доизучения', blob)

    def test_colour_outside_own_table_is_only_colour_and_count(self):
        r = science.reading(SPECTRO, 'gondwana', '02', SPECTRO.samples['02'], 'whole', matched=True)
        dark_red = next(b for b in r['bars'] if b['color'] == 'dark_red')
        self.assertEqual((dark_red['name'], dark_red['note'], dark_red['count']), ('', '', 3))
        self.assertEqual(r['notes'], [])
        self.assertEqual(r['verdict'], 'Не определено')

    def test_master_edits_minerals_and_tables(self):
        data = loader.minerals_data(SPECTRO)
        data['minerals']['meyite'] = {'name': 'Мейит, ценный', 'valuable': True, 'note': ''}
        data['tables']['gondwana']['glow'] = 'meyite'
        data['tables']['laurasia']['dark_green'] = 'malachite'
        services.set_spectro(self.game, json.dumps(data))
        game = Game.objects.get(pk=self.game.pk)
        sci = services._sci(game)
        self.assertEqual(science.sample_answer(sci.spectrometer, '03'), 'promising')   # светящиеся теперь в таблице
        reading = self.analyze(self.client_for('laurasia'), '06')['result']
        self.assertIn('Малахит, медная руда', [b['name'] for b in reading['bars']])
        state = self.client_for('gondwana').get(reverse('rg:post_state')).json()
        self.assertIn('Мейит, ценный', [t['name'] for t in state['science']['docs']['table']])
        self.assertNotIn('Киноварь', json.dumps(state['science']['docs']['table'], ensure_ascii=False))
        self.assertTrue(services.master_state(game)['spectro']['custom'])
        services.set_spectro(game, None)
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(science.sample_answer(services._sci(game).spectrometer, '03'), 'unknown')
        self.assertFalse(services.master_state(game)['spectro']['custom'])

    def test_bad_edit_rejected(self):
        data = loader.minerals_data(SPECTRO)
        for change in (lambda d: d['tables']['gondwana'].update(dark_green='nope'),
                       lambda d: d['minerals']['basalt'].update(name=''),
                       lambda d: d['tables']['laurasia'].update(purple='basalt'),
                       lambda d: d['tables'].pop('laurasia')):
            bad = copy.deepcopy(data)
            change(bad)
            with self.assertRaises(services.ActionError):
                services.set_spectro(self.game, bad)
        with self.assertRaises(services.ActionError):
            services.set_spectro(self.game, '{oops')
        self.assertEqual(Game.objects.get(pk=self.game.pk).spectro, {})

    def test_master_editor_ops(self):
        staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        m = Client()
        m.force_login(staff)
        act = reverse('rg:master_action', args=[self.game.pk])
        data = loader.minerals_data(SPECTRO)
        data['tables']['gondwana'].pop('dark_green')
        res = m.post(act, {'op': 'spectro:save', 'data': json.dumps(data)})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertNotIn('dark_green', res.json()['spectro']['tables']['gondwana'])
        self.assertEqual(m.post(act, {'op': 'spectro:save', 'data': '[]'}).status_code, 400)
        self.assertEqual(m.post(act, {'op': 'spectro:reset'}).status_code, 200)
        self.assertIn('dark_green', services.master_state(self.game)['spectro']['tables']['gondwana'])


class PaperworkTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def test_numbers_attachments_and_board_time(self):
        counts = SPECTRO.samples['01']
        services.analyze(self.game, 'gondwana', '01', {**counts, 'grey': 0}, 'whole')
        a2 = services.analyze(self.game, 'gondwana', '01', counts, 'whole')
        lr = services.analyze(self.game, 'laurasia', '01', counts, 'whole')
        self.assertEqual(a2['doc']['no'], 'СА-Г-002')
        self.assertEqual(lr['doc']['no'], 'СА-Л-001')
        self.assertTrue(a2['doc']['time'].startswith('Т+0:00:'))
        self.assertIn('Исх. №', a2['doc']['out'])
        services.create_report(self.game, 'gondwana', 'minerals', '01', 'barren', None, 'Инженер', counts=counts)
        r = services.create_report(self.game, 'gondwana', 'seismic', 'G55B36', 'danger', None, 'Командир')
        state = services.post_state(self.game, 'gondwana')['science']['docs']
        docs = {x['id']: x['doc'] for x in state['reports']}
        self.assertEqual(docs[r.pk]['no'], 'Д-Г-002')
        minerals = next(x for x in state['reports'] if x['kind'] == 'minerals')['doc']
        self.assertTrue(minerals['attach'].endswith('СА-Г-002'))           # последний сошедшийся акт
        self.assertEqual(Report.objects.get(pk=r.pk).number, 2)
        self.assertEqual(sorted(Analysis.objects.values_list('number', flat=True)), [1, 1, 2])

    def test_tablet_blank_has_no_key_master_blank_is_full(self):
        services.analyze(self.game, 'gondwana', '03', SPECTRO.samples['03'], 'whole')
        tablet = services.post_state(self.game, 'gondwana')['science']['docs']['analyses'][0]
        self.assertFalse({'truth', 'answer'} & set(tablet))
        paper = services.master_state(self.game)['science']['papers'][0]
        self.assertEqual(paper['doc']['no'], 'СА-Г-001')
        self.assertEqual(paper['truth'], [SPECTRO.samples['03'][c.key] for c in SPECTRO.colors])
        self.assertEqual(paper['answer'], 'Требует доизучения')
        page = Client()
        page.post(reverse('rg:login'), {'game': self.game.pk, 'post': 'gondwana'})
        html = page.get(reverse('rg:post')).content.decode()
        self.assertIn('СА-3', json.dumps(json.loads(html.split('id="science-config" type="application/json">')[1]
                                                    .split('</script>')[0]), ensure_ascii=False))


class LightPollTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')
        for i in range(30):
            services.send_free(self.game, 'all', 'ЦУП', f'Сообщение {i}: ' + 'длинный текст ' * 30)

    def client_for(self, post):
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return c

    def test_feed_and_docs_only_when_changed(self):
        c = self.client_for('gondwana')
        url = reverse('rg:post_state')
        full = c.get(url)
        first = full.json()
        self.assertEqual(len(first['cup']['messages']), 30)
        have = {'cup': first['cup']['rev'], 'docs': first['science']['docs']['rev']}
        light = c.get(url, have)
        self.assertEqual(light.json()['cup'], {'rev': have['cup'], 'same': True})
        self.assertEqual(light.json()['science']['docs'], {'rev': have['docs'], 'same': True})
        self.assertLess(len(light.content), len(full.content) / 5)
        self.assertLess(len(light.content), 4000)
        services.send_free(self.game, 'gondwana', 'ЦУП', 'Новое.')
        again = c.get(url, have).json()['cup']
        self.assertEqual(again['messages'][0]['text'], 'Новое.')
        self.assertNotEqual(again['rev'], have['cup'])

    def test_json_keeps_cyrillic_as_utf8(self):
        body = self.client_for('connector').get(reverse('rg:post_state')).content
        self.assertIn('Сообщение'.encode(), body)
        self.assertNotIn(b'\\u04', body)
        self.assertEqual(Message.objects.filter(game=self.game, post='connector').count(), 30)
