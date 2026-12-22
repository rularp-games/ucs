import dataclasses
import json
import random
import re
from unittest import mock

import yaml
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import engine, loader, science, services
from .models import Analysis, Channel, Event, Game, Report, Session

POSTS = [
    {'id': 'gondwana', 'name': 'Гондвана-1', 'kind': 'station', 'x': 25, 'y': 400, 'heading': 180},
    {'id': 'laurasia', 'name': 'Лавразия-1', 'kind': 'station', 'x': 375, 'y': 400, 'heading': 180},
    {'id': 'connector', 'name': 'Стыковочный узел', 'kind': 'connector', 'x': 275, 'y': 300, 'heading': 180},
]
SCI = loader.load().science
SKY = 'А28R90'          # первая буква — русская «А», как в подписи фото
HIDDEN = 'А90R62'       # спутник, скрытый для Лавразии
SPEC = {'id': 'veil-x', 'name': 'КО-1', 'bearing': 90, 'distance': 100, 'heading': 90, 'speed': 2}


def raw_content():
    with (loader.DATA_DIR / 'game.yaml').open(encoding='utf-8') as fh:
        return yaml.safe_load(fh)


def untyped_data(st, color='glow'):
    """Типы экземпляров, как их сохраняет мастер на сеанс, но у цвета `color` пустое название."""
    data = loader.sample_types_data(st)
    data['types'][color] = {'name': ''}
    return data


class WindowTests(SimpleTestCase):
    W = loader.Window(period=100, length=20)

    def test_state_open_and_closed(self):
        self.assertEqual(science.window_state(self.W, 0, 5), {'open': True, 'left': 15})
        self.assertEqual(science.window_state(self.W, 0, 30), {'open': False, 'left': 70})
        self.assertEqual(science.window_state(self.W, 30, 30), {'open': True, 'left': 20})

    def test_first_open_tick(self):
        self.assertEqual(science.first_open_tick(self.W, 0, 5, 5), 5)
        self.assertIsNone(science.first_open_tick(self.W, 0, 30, 99))
        self.assertEqual(science.first_open_tick(self.W, 0, 30, 150), 100)
        self.assertEqual(science.first_open_tick(self.W, 0, 30, 100), 100)
        self.assertIsNone(science.first_open_tick(self.W, 0, 30, 20))

    def test_shift_opens_window_now(self):
        shift = science.shift_to_open(self.W, 357)
        self.assertTrue(science.window_state(self.W, shift, 357)['open'])
        self.assertEqual(science.window_state(self.W, shift, 357)['left'], 20)


class ReportRuleTests(SimpleTestCase):
    def test_code_templates(self):
        self.assertTrue(science.code_matches('G##B##', 'G55B36'))
        self.assertFalse(science.code_matches('G##B##', 'G55B3'))
        self.assertTrue(science.code_matches(SCI.kinds['objects'].code, SKY))
        self.assertFalse(science.code_matches(SCI.kinds['objects'].code, 'A28R90'))     # латинская A

    def test_seismic_judge(self):
        self.assertEqual(science.judge(SCI, 'seismic', 'G55B36', 'danger'), 'ok')
        self.assertEqual(science.judge(SCI, 'seismic', 'G55B36', 'anomaly'), 'partial')
        self.assertEqual(science.judge(SCI, 'seismic', 'G55B36', 'calm'), 'wrong')
        self.assertEqual(science.judge(SCI, 'seismic', 'G99B99', 'calm'), 'unknown')

    def test_objects_judge_by_speed_and_danger(self):
        obj = SCI.veil.object(SKY)
        danger = 'danger' if obj.speed >= SCI.veil.danger_speed else 'safe'
        other = 'safe' if danger == 'danger' else 'danger'
        self.assertIsNone(SCI.kinds['objects'].value)                   # скорость в донесение не входит
        self.assertEqual(science.judge(SCI, 'objects', SKY, danger), 'ok')
        self.assertEqual(science.judge(SCI, 'objects', SKY, other), 'wrong')

    def test_minerals_answer_uses_both_tables(self):
        sp = SCI.spectrometer
        self.assertEqual(science.sample_answer(sp, '01'), 'barren')
        self.assertEqual(science.sample_answer(sp, '02'), 'promising')
        self.assertEqual(science.sample_answer(sp, '03'), 'unknown')

    def test_minerals_judged_by_counts_not_by_number(self):
        st = SCI.sample_types
        self.assertEqual(science.counts_answer(st, {'grey': 6, 'dark_green': 3, 'light_green': 2}), 'barren')
        self.assertEqual(science.counts_answer(st, {'grey': 3, 'dark_green': 4, 'dark_red': 3}), 'promising')
        unknown = {'grey': 2, 'light_green': 5, 'glow': 2}
        self.assertEqual(science.counts_answer(st, unknown), 'promising')         # у всех цветов в YAML есть тип
        # Мастер снял тип со светящихся на сеанс — цвет без типа, правильный вывод unknown.
        sci = dataclasses.replace(SCI, sample_types=loader.with_sample_types(st, untyped_data(st)))
        st = sci.sample_types
        self.assertEqual(science.counts_answer(st, unknown), 'unknown')
        self.assertEqual(science.judge(sci, 'minerals', '77', 'unknown', counts=unknown), 'ok')
        self.assertEqual(science.judge(sci, 'minerals', '77', 'promising', counts=unknown), 'partial')
        self.assertEqual(science.judge(sci, 'minerals', '77', 'barren', counts=unknown), 'wrong')
        self.assertEqual(science.judge(sci, 'minerals', '77', 'barren'), 'unknown')     # без подсчёта ключа нет
        self.assertEqual(science.counts_text(st, unknown), 'Гарниерит, никелевая руда — 5, Базальт, пустая порода — 2, '
                                                           'Прозрачные светящиеся — 2')

    def test_check_counts(self):
        st = SCI.sample_types
        self.assertEqual(science.check_counts(st, {'dark_red': '3'}),
                         {'light_green': 0, 'grey': 0, 'dark_green': 0, 'dark_red': 3, 'yellow': 0, 'glow': 0})
        for bad in ({}, {'dark_red': 0}, {'dark_red': 'x'}, {'dark_red': 100}, {'dark_red': -1}):
            with self.assertRaises(science.ScienceError, msg=bad):
                science.check_counts(st, bad)

    def test_check_report(self):
        self.assertEqual(science.check_report(SCI, 'objects', SKY, 'danger', '3', 'Командир'), (SKY, None))
        self.assertEqual(science.check_report(SCI, 'seismic', 'G55B36', 'calm', '7', 'Инженер'), ('G55B36', None))
        for args in (('nope', 'G55B36', 'calm', None, 'Инженер'), ('seismic', 'G5', 'calm', None, 'Инженер'),
                     ('seismic', 'G55B36', 'boom', None, 'Инженер'), ('objects', SKY, 'boom', None, 'Инженер'),
                     ('seismic', 'G55B36', 'calm', None, 'Кто-то')):
            with self.assertRaises(science.ScienceError, msg=args):
                science.check_report(SCI, *args)


class SpectrometerRuleTests(SimpleTestCase):
    sp = SCI.spectrometer

    def counts(self, sample):
        return dict(self.sp.samples[sample])

    def test_reading_names_only_from_own_table(self):
        g = science.reading(self.sp, 'gondwana', '02', self.counts('02'), 'whole', matched=True)
        names = {b['color']: b['name'] for b in g['bars']}
        self.assertTrue(names['dark_green'])
        self.assertEqual(names['dark_red'], '')                 # киноварь расшифрована только у Лавразии
        self.assertEqual(g['verdict_key'], 'undetermined')
        self.assertNotIn('Киноварь', json.dumps(g, ensure_ascii=False))
        lr = science.reading(self.sp, 'laurasia', '02', self.counts('02'), 'whole', matched=True)
        self.assertEqual({b['color']: b['name'] for b in lr['bars']}['dark_green'], '')
        self.assertTrue(any('двойного назначения' in n for n in lr['notes']))
        self.assertNotIn('Малахит', json.dumps(lr, ensure_ascii=False))

    def test_counts_tolerance_and_mismatch(self):
        c = self.counts('01')
        c['grey'] += self.sp.tolerance
        self.assertTrue(science.counts_match(self.sp, '01', c))
        c['grey'] += 1
        self.assertFalse(science.counts_match(self.sp, '01', c))
        r = science.reading(self.sp, 'gondwana', '01', c, 'broken', matched=False)
        self.assertEqual(r['verdict_key'], '')
        self.assertIn('не сходится', r['verdict'])
        self.assertTrue(r['shape_note'])

    def test_verdict_depends_on_sample_not_on_typed_numbers(self):
        # Набрали «богатый» подсчёт, но спектр не сошёлся — вывода нет.
        rich = {c.key: 0 for c in self.sp.colors}
        rich['dark_green'] = 9
        r = science.reading(self.sp, 'gondwana', '01', rich, 'whole', matched=False)
        self.assertNotEqual(r['verdict_key'], 'promising')

    def test_joint_check_by_both_tables_without_names(self):
        alone = science.reading(self.sp, 'gondwana', '03', self.counts('03'), 'whole', matched=True)
        self.assertIsNone(alone['joint'])
        both = science.reading(self.sp, 'gondwana', '03', self.counts('03'), 'whole', matched=True,
                               partner_matched=True)
        # Светящихся нет ни в одной таблице, но об этом сверка молчит: вывод по обеим таблицам — и только.
        self.assertEqual(both['joint'], 'Сверка двух спектрометров: перспективно для разработки')
        self.assertNotIn('Киноварь', json.dumps(both, ensure_ascii=False))
        both = science.reading(self.sp, 'laurasia', '02', self.counts('02'), 'whole', matched=True,
                               partner_matched=True)
        self.assertEqual(both['joint'], 'Сверка двух спектрометров: перспективно для разработки')
        self.assertNotIn('Малахит', json.dumps(both, ensure_ascii=False))


class SessionRuleTests(SimpleTestCase):
    cfg = SCI.interferometer

    def opened(self):
        s = science.new_session(self.cfg, 'density', 'gondwana', 10, random.Random(3))
        return science.join_session(s, self.cfg, 'laurasia', 20)

    def test_numbers_and_digits(self):
        s = self.opened()
        for st in science.STATIONS:
            self.assertEqual(len(s['numbers'][st]), self.cfg.numbers)
            self.assertTrue(all(10 ** (self.cfg.digits - 1) <= n < 10 ** self.cfg.digits for n in s['numbers'][st]))
        self.assertEqual(s['deadline'], 20 + self.cfg.duration)

    def test_both_must_enter_partner_numbers(self):
        s = self.opened()
        s, ok = science.enter_numbers(s, 'gondwana', [0] * self.cfg.numbers)
        self.assertFalse(ok)
        self.assertEqual(s['tries']['gondwana'], 1)
        s, ok = science.enter_numbers(s, 'gondwana', s['numbers']['laurasia'])
        self.assertTrue(ok)
        self.assertEqual(s['status'], 'open')
        s, ok = science.enter_numbers(s, 'laurasia', s['numbers']['gondwana'])
        self.assertEqual(s['status'], 'done')

    def test_opener_cannot_join_and_waiting_expires(self):
        s = science.new_session(self.cfg, 'density', 'gondwana', 0, random.Random(1))
        with self.assertRaises(science.ScienceError):
            science.join_session(s, self.cfg, 'gondwana', 1)
        self.assertIs(science.expire_session(s, self.cfg.duration), s)
        late = science.expire_session(s, self.cfg.duration + 1)
        self.assertEqual((late['status'], late['reason']), ('failed', 'no_answer'))
        with self.assertRaises(science.ScienceError):
            science.enter_numbers(late, 'gondwana', [1, 2, 3])

    def test_view_hides_partner_numbers_and_result_until_done(self):
        s = self.opened()
        titles = {'gondwana': 'Гондвана', 'laurasia': 'Лавразия'}
        v = science.session_view(s, SCI, 'gondwana', 30, titles)
        self.assertEqual(v['mine'], s['numbers']['gondwana'])
        self.assertNotIn('numbers', v)
        self.assertNotIn(s['numbers']['laurasia'], list(v.values()))
        self.assertEqual(v['result'], '')
        s, _ = science.enter_numbers(s, 'gondwana', s['numbers']['laurasia'])
        s, _ = science.enter_numbers(s, 'laurasia', s['numbers']['gondwana'])
        done = science.session_view(s, SCI, 'laurasia', 40, titles)
        self.assertIsNone(done['mine'])
        self.assertIn('Плотность', done['result'])

    def test_result_adds_exact_speed_of_linked_object(self):
        text = science.session_result(SCI, 'orbit_4471')
        self.assertIn(f'{SCI.veil.object(SKY).speed} ед./с', text)


class EngineVeilTests(SimpleTestCase):
    def test_track_spawns_near_station_and_only_tracker_sees(self):
        world, fresh = engine.track_veil(engine.docked_world(POSTS), 'gondwana', SPEC)
        self.assertTrue(fresh)
        obj = engine.find(world, 'veil-x')
        hub = engine.find(world, 'connector')
        self.assertAlmostEqual(obj['x'], hub['x'] + 100)
        self.assertIn('veil-x', [o['id'] for o in engine.view(world, 'gondwana')['objects']])
        self.assertNotIn('veil-x', [o['id'] for o in engine.view(world, 'laurasia')['objects']])
        self.assertNotIn('veil-x', [o['id'] for o in engine.view(world, 'connector')['objects']])
        world, fresh = engine.track_veil(world, 'laurasia', SPEC)
        self.assertFalse(fresh)
        self.assertEqual(engine.find(world, 'veil-x')['track'], ['gondwana', 'laurasia'])

    def test_moves_and_respawns_when_out_of_range(self):
        world, _ = engine.track_veil(engine.docked_world(POSTS), 'gondwana', SPEC)
        world, _ = engine.advance(world, 10)
        d0 = next(o for o in engine.view(world, 'gondwana')['objects'] if o['id'] == 'veil-x')['dist']
        self.assertEqual(d0, 100 + 2 * 10)
        world, _ = engine.advance(world, 200)
        self.assertNotIn('veil-x', [o['id'] for o in engine.view(world, 'gondwana')['objects']])
        world, fresh = engine.track_veil(world, 'laurasia', SPEC)
        self.assertTrue(fresh)
        self.assertEqual(engine.find(world, 'veil-x')['track'], ['laurasia'])

    def test_untrack_removes_object_without_trackers(self):
        world, _ = engine.track_veil(engine.docked_world(POSTS), 'gondwana', SPEC)
        world = engine.untrack_veil(world, 'gondwana', 'veil-x')
        self.assertIsNone(engine.find(world, 'veil-x'))
        with self.assertRaises(engine.EngineError):
            engine.untrack_veil(world, 'gondwana', 'veil-x')

    def test_not_a_target_and_never_collides(self):
        world, _ = engine.track_veil(engine.initial_world(POSTS), 'gondwana', SPEC)
        self.assertNotIn('veil-x', [t['id'] for t in engine.targets(world, 'gondwana')])
        with self.assertRaises(engine.EngineError):
            engine.launch(world, 'gondwana', 'veil-x')
        rocket = engine.make_object('r', 'Р', 'rocket', engine.find(world, 'veil-x')['x'] - 5,
                                    engine.find(world, 'veil-x')['y'], heading=90, speed=10, meet='destroy')
        world['objects'].append(rocket)
        world, events = engine.tick(world)
        self.assertEqual(events, [])
        self.assertIsNotNone(engine.find(world, 'veil-x'))

    def test_far_veil_is_cleaned_up(self):
        world, _ = engine.track_veil(engine.docked_world(POSTS), 'gondwana', {**SPEC, 'speed': 30})
        world, _ = engine.advance(world, 40)
        self.assertIsNone(engine.find(world, 'veil-x'))


class ScienceLoaderTests(SimpleTestCase):
    def broken(self, mutate):
        raw = raw_content()
        mutate(raw['science'])
        with self.assertRaises(loader.ContentError):
            loader.parse(raw)

    def test_content_has_science(self):
        self.assertEqual(sorted(SCI.kinds), sorted(loader.REPORT_KINDS))
        self.assertIn('G55B36', SCI.sectors)
        self.assertEqual(SCI.sectors['G55B36'].title, 'Эликари')
        self.assertEqual(len(SCI.veil.objects), 6)

    def test_bad_science_rejected(self):
        self.broken(lambda s: s['reports']['seismic']['sectors'].update({'X55B36': {'title': 'x', 'answer': 'calm'}}))
        self.broken(lambda s: s['reports']['seismic']['sectors'].update({'G11B11': {'title': 'x', 'answer': 'boom'}}))
        self.broken(lambda s: s['reports']['minerals'].update({'news': 'nope'}))
        self.broken(lambda s: s['reports']['objects']['conclusions'].pop('safe'))
        self.broken(lambda s: s['spectrometer']['tables']['gondwana'].update({'purple': {'name': 'x'}}))
        self.broken(lambda s: s['spectrometer']['samples'].update({'7': {'grey': 1}}))
        self.broken(lambda s: s['spectrometer']['samples'].update({'77': {'purple': 1}}))
        self.broken(lambda s: s['veil']['objects'][0].update({'sector': 'A28R90'}))
        self.broken(lambda s: s['veil']['objects'][0].update({'hidden_for': ['connector']}))
        self.broken(lambda s: s['interferometer']['targets'][0].update({'sector': 'А00R00'}))
        self.broken(lambda s: s['window'].update({'length': s['window']['period']}))
        self.broken(lambda s: s['receipts'].pop('laurasia'))

    def test_science_action(self):
        content = loader.load()
        self.assertEqual(loader.parse_action('science:window', content.channels, {}).label, 'Окно связи сейчас')
        with self.assertRaises(loader.ContentError):
            loader.parse_action('science:boom', content.channels, {})
        ops = [a.op for act in content.acts for step in act.steps for a in step.actions]
        self.assertIn('science:window', ops)
        self.assertIn('scene:veil_clear', ops)


class ScienceServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def game_now(self):
        return Game.objects.get(pk=self.game.pk)

    def set_tick(self, tick):
        game = self.game_now()
        world = dict(game.world, tick=tick)
        Game.objects.filter(pk=game.pk).update(world=world, version=game.version + 1)

    def close_window(self):
        """Окно закрыто на шаге 0 и откроется на шаге 100."""
        Game.objects.filter(pk=self.game.pk).update(comm_shift=100)

    def test_report_waits_for_window(self):
        self.close_window()
        r = services.create_report(self.game, 'gondwana', 'seismic', 'G55B36', 'danger', None, 'Командир')
        self.assertEqual((r.status, r.verdict, r.queued_tick), ('queued', 'ok', 0))
        self.assertEqual(services.flush_reports(self.game_now()), 0)
        self.set_tick(150)
        self.assertEqual(services.flush_reports(self.game_now()), 1)
        r.refresh_from_db()
        self.assertEqual((r.status, r.sent_tick), ('sent', 100))
        self.assertTrue(Event.objects.filter(game=self.game, kind='report', text__contains='ушло').exists())

    def test_withdraw_and_replace(self):
        self.close_window()
        a = services.create_report(self.game, 'laurasia', 'seismic', 'G35B36', 'calm', None, 'Инженер')
        b = services.create_report(self.game, 'laurasia', 'seismic', 'G35B36', 'anomaly', None, 'Инженер',
                                   replaces=a.pk)
        a.refresh_from_db()
        self.assertEqual(a.status, 'withdrawn')
        services.withdraw_report(self.game, 'laurasia', b.pk)
        with self.assertRaises(services.ActionError):
            services.withdraw_report(self.game, 'laurasia', b.pk)
        c = services.create_report(self.game, 'laurasia', 'seismic', 'G35B36', 'anomaly', None, 'Инженер')
        with self.assertRaises(services.ActionError):          # чужое донесение не отозвать
            services.withdraw_report(self.game, 'gondwana', c.pk)
        services.window_now(self.game)
        c.refresh_from_db()
        self.assertEqual(c.status, 'sent')
        with self.assertRaises(services.ActionError):
            services.create_report(self.game, 'laurasia', 'seismic', 'G35B36', 'calm', None, 'Инженер',
                                   replaces=c.pk)

    def test_connector_has_no_science(self):
        with self.assertRaises(services.ActionError):
            services.create_report(self.game, 'connector', 'seismic', 'G55B36', 'danger', None, 'Командир')
        with self.assertRaises(services.ActionError):
            services.track(self.game, 'connector', SKY)
        with self.assertRaises(services.ActionError):
            services.session_open(self.game, 'connector', 'density')

    def test_master_verdict_and_news(self):
        r = services.create_report(self.game, 'gondwana', 'objects', SKY, 'safe', 3, 'Командир')
        self.assertEqual((r.verdict, r.value), ('wrong', None))   # скорость не принимается и не сверяется
        services.set_verdict(self.game, r.pk, 'ok')
        r.refresh_from_db()
        self.assertEqual(r.effective_verdict, 'ok')
        services.set_verdict(self.game, r.pk, 'wrong')          # вернуть вердикт сервера
        r.refresh_from_db()
        self.assertEqual(r.master_verdict, '')
        with self.assertRaises(services.ActionError):
            services.set_verdict(self.game, r.pk, 'great')
        services.report_news(self.game, r.pk)
        row = Channel.objects.get(game=self.game, name='all')
        self.assertEqual(row.sound, 'success_satellite')
        services.report_news(self.game, r.pk, 'success_minerals')
        r.refresh_from_db()
        self.assertEqual(r.news, 'success_minerals')
        with self.assertRaises(services.ActionError):
            services.report_news(self.game, 'x')

    def test_analysis_and_full_check(self):
        counts = dict(SCI.spectrometer.samples['03'])
        g = services.analyze(self.game, 'gondwana', '03', counts, 'whole')
        self.assertTrue(g['matched'])
        self.assertIsNone(g['joint'])
        bad = services.analyze(self.game, 'laurasia', '03', {**counts, 'grey': 0}, 'chipped')
        self.assertFalse(bad['matched'])
        lr = services.analyze(self.game, 'laurasia', '03', counts, 'chipped')
        self.assertTrue(lr['joint'].startswith('Сверка двух спектрометров'))
        with self.assertRaises(services.ActionError):
            services.analyze(self.game, 'gondwana', '99', counts, 'whole')
        with self.assertRaises(services.ActionError):
            services.analyze(self.game, 'gondwana', '03', counts, 'melted')
        ms = services.master_science(self.game_now())
        sample = next(s for s in ms['samples'] if s['key'] == '03')
        self.assertTrue(sample['full'])
        self.assertEqual(ms['full'], 1)
        self.assertEqual(Analysis.objects.filter(game=self.game).count(), 3)

    def test_track_hidden_and_limit(self):
        services.scene(self.game, 'docked')
        self.assertTrue(services.track(self.game, 'gondwana', SKY)['found'])
        self.assertTrue(engine.find(self.game_now().world, f'veil-{SKY}'))
        self.assertFalse(services.track(self.game, 'laurasia', HIDDEN)['found'])
        self.assertTrue(Event.objects.filter(game=self.game, text__contains='скрыт').exists())
        self.assertFalse(services.track(self.game, 'gondwana', 'А00R00')['found'])
        self.assertTrue(services.track(self.game, 'gondwana', HIDDEN)['found'])
        with self.assertRaises(services.ActionError):
            services.track(self.game, 'gondwana', 'А25R56')
        services.untrack(self.game, 'gondwana', f'veil-{SKY}')
        self.assertTrue(services.track(self.game, 'gondwana', 'А25R56')['found'])
        services.scene(self.game, 'veil_clear')
        self.assertFalse(engine.tracked(self.game_now().world, 'gondwana'))

    def test_session_flow(self):
        services.session_open(self.game, 'gondwana', 'orbit_4471', random.Random(2))
        with self.assertRaises(services.ActionError):
            services.session_open(self.game, 'laurasia', 'density')
        with self.assertRaises(services.ActionError):
            services.session_join(self.game, 'gondwana')
        services.session_join(self.game, 'laurasia')
        data = Session.objects.get(game=self.game).data
        self.assertFalse(services.session_enter(self.game, 'laurasia', [1, 2, 3]))
        self.assertTrue(services.session_enter(self.game, 'laurasia', data['numbers']['gondwana']))
        self.assertTrue(services.session_enter(self.game, 'gondwana', data['numbers']['laurasia']))
        row = Session.objects.get(game=self.game)
        self.assertEqual(row.status, 'done')
        self.assertEqual(services.master_science(self.game_now())['sessions']['done'], 1)
        # следующий сеанс можно открыть
        services.session_open(self.game, 'laurasia', 'density', random.Random(5))

    def test_rows_are_created_under_game_lock(self):
        """Проверка и вставка идут под блокировкой игры: первый запрос транзакции — UPDATE строки игры."""
        sample = next(iter(SCI.spectrometer.samples))
        shape = SCI.spectrometer.shapes[0].key
        actions = {
            'rg_session': lambda: services.session_open(self.game, 'gondwana', 'density'),
            'rg_analysis': lambda: services.analyze(self.game, 'gondwana', sample, {}, shape),
            'rg_report': lambda: services.create_report(self.game, 'gondwana', 'seismic', 'G55B36', 'danger', None,
                                                        'Командир'),
        }
        for table, action in actions.items():
            with self.subTest(table=table):
                with CaptureQueriesContext(connection) as ctx:
                    action()
                sql = [q['sql'] for q in ctx.captured_queries]
                insert = next(i for i, q in enumerate(sql) if q.startswith(f'INSERT INTO "{table}"'))
                begin = max(i for i, q in enumerate(sql[:insert]) if q.startswith('SAVEPOINT'))
                self.assertTrue(sql[begin + 1].startswith('UPDATE "rg_game"'), sql[begin + 1])

    def test_session_open_loses_race(self):
        """Соседи открыли сеанс, пока эта станция ждала блокировку: второго активного сеанса нет."""
        def rival(game):
            Session.objects.create(game=game, status='waiting', data={'opener': 'laurasia'})

        with mock.patch.object(services, '_lock_game', side_effect=rival):
            with self.assertRaises(services.ActionError):
                services.session_open(self.game, 'gondwana', 'density')
        self.assertFalse(Session.objects.filter(game=self.game, data__opener='gondwana').exists())

    def test_session_expires_by_radar_steps(self):
        services.session_open(self.game, 'gondwana', 'density')
        self.set_tick(SCI.interferometer.duration + 1)
        services.post_state(self.game_now(), 'gondwana')
        row = Session.objects.get(game=self.game)
        self.assertEqual((row.status, row.data['reason']), ('failed', 'no_answer'))

    def test_master_aborts_session(self):
        services.session_open(self.game, 'gondwana', 'density')
        services.session_master_abort(self.game)
        self.assertEqual(Session.objects.get(game=self.game).status, 'failed')
        with self.assertRaises(services.ActionError):
            services.session_master_abort(self.game)


class SciencePostViewTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def client_for(self, post):
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return c

    def sci(self, c, op, data=None):
        return c.post(reverse('rg:post_science', args=[op]), data or {})

    def test_connector_gets_no_science(self):
        c = self.client_for('connector')
        page = c.get(reverse('rg:post')).content.decode()
        self.assertNotIn('Донесения', page)
        self.assertNotIn('science-config', page)
        self.assertNotIn('science', c.get(reverse('rg:post_state')).json())
        self.assertEqual(self.sci(c, 'report', {'kind': 'seismic'}).status_code, 403)
        self.assertEqual(self.sci(c, 'track', {'sector': SKY}).status_code, 403)

    def page(self, post):
        """Страница поста вместе с раскрытым JSON настроек науки (json_script экранирует кириллицу)."""
        html = self.client_for(post).get(reverse('rg:post')).content.decode()
        m = re.search(r'<script id="science-config" type="application/json">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
        return html + json.dumps(json.loads(m.group(1)), ensure_ascii=False)

    def test_station_page_has_only_own_table_and_no_keys(self):
        def full(post):
            c = self.client_for(post)
            state = c.get(reverse('rg:post_state')).json()
            return self.page(post) + json.dumps(state, ensure_ascii=False)
        g, lr = full('gondwana'), full('laurasia')
        for page in (g, lr):                                    # вкладок приборов на планшете нет
            for tab in ('spectro', 'track', 'joint'):
                self.assertNotIn(f'data-tab="{tab}"', page)
            self.assertIn('Киноварь', page)                     # типы образцов общие для станций
            self.assertNotIn('valuable', page)                  # ценность типов не отдаётся
            self.assertNotIn('{#', page)                        # комментарии шаблонов не видны
        tables = {post: [t['name'] for t in self.client_for(post).get(reverse('rg:post_state')).json()
                         ['science']['docs']['table']] for post in ('gondwana', 'laurasia')}
        self.assertIn('Малахит, медная руда', tables['gondwana'])
        self.assertNotIn('Киноварь, ртутная руда', tables['gondwana'])      # таблица спектрометра — только своя
        self.assertNotIn('Малахит, медная руда', tables['laurasia'])
        for page in (g, lr):
            for target in SCI.interferometer.targets:
                self.assertNotIn(target.result, page)
            self.assertNotIn('Эликари', page)                   # ключ по секторам планеты
            self.assertNotIn(SKY, page)                         # секторы объектов Вуали не перечислены заранее
            self.assertNotIn('samples', page)
            self.assertNotIn('Военный спутник', page)

    def test_report_flow_and_state_without_verdict(self):
        c = self.client_for('gondwana')
        r = self.sci(c, 'report', {'kind': 'seismic', 'key': 'G55B36', 'conclusion': 'danger',
                                   'signer': 'Командир'}).json()
        self.assertTrue(r['ok'])
        reports = r['science']['docs']['reports']
        self.assertEqual(reports[0]['status'], 'sent')              # на шаге 0 окно открыто
        self.assertEqual(reports[0]['receipt'], SCI.receipts['gondwana'])
        text = json.dumps(r['science'], ensure_ascii=False)
        self.assertNotIn('verdict', text)
        self.assertEqual(self.sci(c, 'report', {'kind': 'seismic', 'key': 'G5'}).status_code, 400)
        other = self.client_for('laurasia').get(reverse('rg:post_state')).json()
        self.assertEqual(other['science']['docs']['reports'], [])  # чужие донесения не видны

    def test_analyze_and_track_views(self):
        c = self.client_for('gondwana')
        data = {'sample': '02', 'shape': 'whole', **{f'c_{k}': v for k, v in SCI.spectrometer.samples['02'].items()}}
        r = self.sci(c, 'analyze', data).json()
        self.assertTrue(r['result']['matched'])
        self.assertEqual(r['science']['docs']['analyses'][0]['sample'], '02')
        self.assertNotIn('Киноварь', json.dumps(r['result'], ensure_ascii=False))
        r = self.sci(c, 'track', {'sector': SKY}).json()
        self.assertTrue(r['result']['found'])
        self.assertIn(f'veil-{SKY}', [o['id'] for o in r['radar']['objects']])
        tracked = r['science']['tracked'][0]
        self.assertEqual(set(tracked), {'id', 'name', 'sector', 'dist', 'bearing'})   # без скорости
        other = self.client_for('laurasia').get(reverse('rg:post_state')).json()
        self.assertNotIn(f'veil-{SKY}', [o['id'] for o in other['radar']['objects']])
        hub = self.client_for('connector').get(reverse('rg:post_state')).json()
        self.assertNotIn(f'veil-{SKY}', [o['id'] for o in hub['radar']['objects']])
        self.assertTrue(self.sci(c, 'untrack', {'id': f'veil-{SKY}'}).json()['ok'])

    def test_session_between_two_tablets(self):
        g, lr = self.client_for('gondwana'), self.client_for('laurasia')
        self.assertTrue(self.sci(g, 'session_open', {'target': 'orbit_4471'}).json()['ok'])
        invite = lr.get(reverse('rg:post_state')).json()['science']['session']
        self.assertEqual(invite['status'], 'waiting')
        self.assertFalse(invite['opener_is_me'])
        self.sci(lr, 'session_join')
        numbers = Session.objects.get(game=self.game).data['numbers']
        gs = g.get(reverse('rg:post_state')).json()['science']['session']
        self.assertEqual(gs['mine'], numbers['gondwana'])
        self.assertNotIn(json.dumps(numbers['laurasia']), json.dumps(gs))
        self.assertEqual(gs['result'], '')
        self.assertFalse(self.sci(g, 'session_enter', {'n': ['1', '2', '3']}).json()['result']['ok'])
        self.assertTrue(self.sci(g, 'session_enter', {'n': numbers['laurasia']}).json()['result']['ok'])
        done = self.sci(lr, 'session_enter', {'n': numbers['gondwana']}).json()['science']
        self.assertEqual(done['session']['status'], 'done')
        self.assertIn('Орбита КО-4471 уточнена', done['session']['result'])
        self.assertEqual(done['joint_done'], 1)

    def test_minerals_report_with_counts(self):
        c = self.client_for('gondwana')
        types = c.get(reverse('rg:post_state')).json()['science']['docs']['types']
        self.assertEqual([t['color'] for t in types], [x.key for x in SCI.sample_types.colors])
        self.assertTrue(all(t['name'] for t in types))                                   # в YAML у всех цветов тип
        services.set_sample_types(self.game, untyped_data(SCI.sample_types))
        types = c.get(reverse('rg:post_state')).json()['science']['docs']['types']
        self.assertEqual(next(t for t in types if t['color'] == 'glow')['name'], '')       # цвет без типа
        base = {'kind': 'minerals', 'key': '42', 'conclusion': 'promising', 'signer': 'Командир'}
        self.assertEqual(self.sci(c, 'report', base).status_code, 400)                    # без подсчёта нельзя
        r = self.sci(c, 'report', {**base, 'c_dark_green': '4', 'c_grey': '2'}).json()
        self.assertTrue(r['ok'])
        row = r['science']['docs']['reports'][0]
        self.assertEqual((row['key'], row['counts']['dark_green'], row['counts']['grey']), ('42', 4, 2))
        self.assertEqual(row['counts_text'], 'Базальт, пустая порода — 2, Малахит, медная руда — 4')
        self.assertEqual(Report.objects.get(pk=row['id']).verdict, 'ok')


class ScienceMasterViewTests(TestCase):
    def setUp(self):
        staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        self.client.force_login(staff)
        self.game = services.create_game('Тест')
        self.act = reverse('rg:master_action', args=[self.game.pk])

    def test_master_blocks_and_actions(self):
        page = self.client.get(reverse('rg:master_game', args=[self.game.pk]))
        self.assertContains(page, 'Донесения')
        self.assertContains(page, 'Объекты Вуали')
        self.assertContains(page, 'data-op="science:window"')
        self.assertContains(page, 'Типы образцов')
        services.set_sample_types(self.game, untyped_data(SCI.sample_types))     # светящиеся без типа на сеанс
        r = services.create_report(self.game, 'laurasia', 'minerals', '03', 'unknown', None, 'Инженер',
                                   counts={'grey': 2, 'light_green': 5, 'glow': 2})
        state = self.client.get(reverse('rg:master_state', args=[self.game.pk])).json()['science']
        row = state['reports'][0]
        self.assertEqual((row['verdict'], row['right'], row['news_default']), ('ok', 'Требует доизучения',
                                                                             'success_minerals'))
        for op in ('science:window', f'science:verdict:{r.pk}:wrong', f'science:news:{r.pk}'):
            self.assertEqual(self.client.post(self.act, {'op': op}).status_code, 200, op)
        self.assertEqual(Report.objects.get(pk=r.pk).master_verdict, 'wrong')
        self.assertEqual(self.client.post(self.act, {'op': f'science:verdict:{r.pk}:maybe'}).status_code, 400)
        self.assertEqual(self.client.post(self.act, {'op': 'science:session_abort'}).status_code, 400)
        services.session_open(self.game, 'gondwana', 'density')
        self.assertEqual(self.client.post(self.act, {'op': 'science:session_abort'}).status_code, 200)
        self.assertEqual(self.client.post(self.act, {'op': 'scene:veil_clear'}).status_code, 200)
        veil = self.client.get(reverse('rg:master_state', args=[self.game.pk])).json()['science']['veil']
        self.assertTrue(any(v['hidden_for'] for v in veil))

    def test_sample_types_edit(self):
        r = self.client.post(self.act, {'op': 'types:save', 'data': json.dumps(
            {'types': {'glow': {'name': 'Титан', 'valuable': True}, 'yellow': {'name': 'Золото', 'valuable': True},
                       'grey': {'name': '  '}}})})
        self.assertEqual(r.status_code, 200)
        rows = {x['color']: x for x in r.json()['sample_types']['rows']}
        self.assertEqual((rows['glow']['name'], rows['yellow']['name'], rows['grey']['name']), ('Титан', 'Золото', ''))
        self.assertTrue(r.json()['sample_types']['custom'])
        self.game.refresh_from_db()
        report = services.create_report(self.game, 'gondwana', 'minerals', '05', 'promising', None, 'Командир',
                                        counts={'glow': 3, 'yellow': 1})
        self.assertEqual(report.verdict, 'ok')
        report = services.create_report(self.game, 'gondwana', 'minerals', '06', 'promising', None, 'Командир',
                                        counts={'glow': 3, 'dark_green': 1})          # тёмно-зелёные теперь без типа
        self.assertEqual(report.verdict, 'partial')
        state = self.client.get(reverse('rg:master_state', args=[self.game.pk])).json()['science']
        self.assertIn('Титан — 3', state['reports'][0]['key_title'])
        for bad in ('nope', json.dumps({'types': {}}), json.dumps({'types': {'purple': {'name': 'x'}}})):
            self.assertEqual(self.client.post(self.act, {'op': 'types:save', 'data': bad}).status_code, 400, bad)
        self.assertEqual(self.client.post(self.act, {'op': 'types:reset'}).status_code, 200)
        self.game.refresh_from_db()
        self.assertEqual(self.game.sample_types, {})
