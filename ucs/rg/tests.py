import copy
import random
from datetime import timedelta
from unittest import mock

import yaml
from django.contrib.auth import get_user_model
from django.test import TestCase, SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from . import engine, loader, services
from .models import Channel, Console, Event, Game

POSTS = [
    {'id': 'gondwana', 'name': 'Гондвана-1', 'kind': 'station', 'x': 25, 'y': 400, 'heading': 180},
    {'id': 'laurasia', 'name': 'Лавразия-1', 'kind': 'station', 'x': 375, 'y': 400, 'heading': 180},
    {'id': 'connector', 'name': 'Стыковочный узел', 'kind': 'connector', 'x': 275, 'y': 300, 'heading': 180},
]


def world_with(*objects):
    return {'tick': 0, 'seq': 0, 'assembled': False, 'objects': list(objects)}


class EngineMotionTests(SimpleTestCase):
    def test_heading_zero_is_up_and_clockwise(self):
        up = engine.make_object('a', 'A', 'meteor', 0, 0, heading=0, speed=10)
        right = engine.make_object('b', 'B', 'meteor', 100, 100, heading=90, speed=10)
        world, _ = engine.tick(world_with(up, right))
        a, b = engine.find(world, 'a'), engine.find(world, 'b')
        self.assertAlmostEqual(a['x'], 0)
        self.assertAlmostEqual(a['y'], -10)
        self.assertAlmostEqual(b['x'], 110)
        self.assertAlmostEqual(b['y'], 100)

    def test_control_changes_whole_dock_group_and_clamps(self):
        world = engine.docked_world(POSTS)
        world = engine.control(world, 'gondwana', 'right', 30)
        world = engine.control(world, 'gondwana', 'thrust', 100)
        for oid in engine.POSTS:
            obj = engine.find(world, oid)
            self.assertEqual(obj['heading'], 210)
            self.assertEqual(obj['speed'], 5)       # за одно нажатие не больше 5
        world, _ = engine.tick(world)
        positions = {(round(o['x'], 6), round(o['y'], 6)) for o in world['objects']}
        self.assertEqual(len(positions), 1)

    def test_turn_wraps_and_player_cannot_stop(self):
        world = engine.initial_world(POSTS)
        world = engine.control(world, 'laurasia', 'right', 45)
        world = engine.control(world, 'laurasia', 'right', 45)
        world = engine.control(world, 'laurasia', 'right', 45)
        self.assertEqual(engine.find(world, 'laurasia')['heading'], 315)
        with self.assertRaises(engine.EngineError):
            engine.control(world, 'laurasia', 'stop')
        stopped = engine.control(engine.control(world, 'laurasia', 'thrust'), 'laurasia', 'stop', master=True)
        self.assertEqual(engine.find(stopped, 'laurasia')['speed'], 0)

    def test_speed_is_capped(self):
        world = engine.initial_world(POSTS)
        for _ in range(20):
            world = engine.control(world, 'gondwana', 'thrust', 5)
        self.assertEqual(engine.find(world, 'gondwana')['speed'], engine.MAX_SPEED)

    def test_control_does_not_mutate_input(self):
        world = engine.initial_world(POSTS)
        before = copy.deepcopy(world)
        engine.control(world, 'gondwana', 'thrust')
        engine.tick(world)
        self.assertEqual(world, before)


class EngineMeetTests(SimpleTestCase):
    def test_docking_snaps_and_stops_both(self):
        a = engine.make_object('gondwana', 'Г', 'station', 0, 0, heading=90, speed=3, meet='concat')
        b = engine.make_object('connector', 'У', 'connector', 8, 0, meet='concat')
        world, events = engine.tick(world_with(a, b))
        self.assertEqual([e['kind'] for e in events], ['dock'])
        g, c = engine.find(world, 'gondwana'), engine.find(world, 'connector')
        self.assertEqual(g['group'], c['group'])
        self.assertEqual((g['x'], g['y'], g['speed']), (c['x'], c['y'], 0))

    def test_fast_object_does_not_tunnel_through(self):
        a = engine.make_object('gondwana', 'Г', 'station', 0, 0, heading=90, speed=30, meet='concat')
        b = engine.make_object('connector', 'У', 'connector', 15, 2, meet='concat')
        _, events = engine.tick(world_with(a, b))
        self.assertEqual([e['kind'] for e in events], ['dock'])

    def test_assembled_event_once_when_both_stations_at_connector(self):
        world = engine.initial_world(POSTS)
        hub = engine.find(world, 'connector')
        for sid in engine.STATIONS:
            st = engine.find(world, sid)
            st['x'], st['y'] = hub['x'] + 3, hub['y']
        world, events = engine.tick(world)
        self.assertIn('assembled', [e['kind'] for e in events])
        self.assertTrue(world['assembled'])
        _, again = engine.tick(world)
        self.assertNotIn('assembled', [e['kind'] for e in again])

    def test_miss_passes_through(self):
        m = engine.make_object('meteor-1', 'КО', 'meteor', 0, 0, heading=90, speed=10)
        s = engine.make_object('gondwana', 'Г', 'station', 5, 0, meet='concat')
        world, events = engine.tick(world_with(m, s))
        self.assertEqual(events, [])
        self.assertEqual(len(world['objects']), 2)

    def test_rocket_follows_and_destroys_target(self):
        world = engine.spawn_hekata(engine.initial_world(POSTS))
        world = engine.spawn_unknown_rocket(world)
        destroyed = []
        for _ in range(60):
            world, events = engine.tick(world)
            destroyed += [e for e in events if e['kind'] == 'destroy']
            if destroyed:
                break
        self.assertEqual(len(destroyed), 1)
        self.assertIsNone(engine.find(world, 'hekata'))
        self.assertFalse(any(o['kind'] == 'rocket' for o in world['objects']))

    def test_rocket_without_target_flies_straight(self):
        world = engine.spawn_hekata(engine.initial_world(POSTS))
        world = engine.spawn_unknown_rocket(world)
        world = engine.remove(world, 'hekata')
        rocket = next(o for o in world['objects'] if o['kind'] == 'rocket')
        self.assertIsNone(rocket['follow'])
        world, _ = engine.tick(world)
        self.assertTrue(any(o['kind'] == 'rocket' for o in world['objects']))

    def test_launch_ignores_own_group_and_hits_other_station(self):
        world = engine.initial_world(POSTS)
        world, rid = engine.launch(world, 'gondwana', 'laurasia')
        rocket = engine.find(world, rid)
        self.assertEqual(rocket['owner'], 'gondwana')
        self.assertIn('gondwana', rocket['ignore'])
        world, events = engine.advance(world, 40)
        self.assertIsNotNone(engine.find(world, 'gondwana'))
        self.assertIsNone(engine.find(world, 'laurasia'))
        self.assertIn('destroy', [e['kind'] for e in events])

    def test_cannot_target_own_dock_group(self):
        world = engine.docked_world(POSTS)
        with self.assertRaises(engine.EngineError):
            engine.launch(world, 'gondwana', 'laurasia')

    def test_meteors_are_seeded_and_cleaned_up_far_away(self):
        a = engine.spawn_meteors(engine.initial_world(POSTS), random.Random(5))
        b = engine.spawn_meteors(engine.initial_world(POSTS), random.Random(5))
        self.assertEqual(a, b)
        meteors = [o for o in a['objects'] if o['kind'] == 'meteor']
        self.assertGreaterEqual(len(meteors), 1)
        world, _ = engine.advance(a, 400)
        self.assertFalse(any(o['kind'] == 'meteor' for o in world['objects']))

    def test_undock_splits_groups(self):
        world = engine.undock(engine.docked_world(POSTS))
        self.assertEqual({o['group'] for o in world['objects']}, set(engine.POSTS))
        self.assertFalse(world['assembled'])


class EngineViewTests(SimpleTestCase):
    def test_station_view_is_relative_and_hides_own_group(self):
        world = engine.initial_world(POSTS)
        v = engine.view(world, 'gondwana')
        self.assertEqual(v['me'], {'x': 25, 'y': 400, 'heading': 180, 'speed': 0, 'fuel': 100})
        names = {o['id']: o for o in v['objects']}
        self.assertNotIn('gondwana', names)
        self.assertEqual((names['laurasia']['dx'], names['laurasia']['dy']), (350.0, 0.0))
        self.assertEqual(names['laurasia']['bearing'], 90)

    def test_connector_view_centers_between_stations(self):
        v = engine.view(engine.initial_world(POSTS), 'connector')
        self.assertEqual((v['me']['x'], v['me']['y']), (200, 400))

    def test_out_of_range_hidden(self):
        world = engine.initial_world(POSTS)
        world['objects'].append(engine.make_object('meteor-9', 'КО', 'meteor', 25, 400 - 500))
        ids = [o['id'] for o in engine.view(world, 'gondwana')['objects']]
        self.assertNotIn('meteor-9', ids)

    def test_foreign_rocket_is_unknown_object(self):
        world, rid = engine.launch(engine.initial_world(POSTS), 'gondwana', 'laurasia')
        own = next(o for o in engine.view(world, 'connector')['objects'] if o['id'] == rid)
        self.assertEqual(own['name'], 'Неизвестный объект')
        world = engine.advance(world, 1)[0]
        mine = [o for o in engine.view(world, 'gondwana')['objects'] if o['id'] == rid]
        self.assertTrue(mine[0]['own'])
        self.assertNotIn(rid, [t['id'] for t in engine.targets(world, 'gondwana')])

    def test_destroyed_station_sees_lost(self):
        world = engine.remove(engine.initial_world(POSTS), 'gondwana')
        self.assertTrue(engine.view(world, 'gondwana')['lost'])


class LoaderTests(SimpleTestCase):
    def raw(self):
        with (loader.DATA_DIR / 'game.yaml').open(encoding='utf-8') as fh:
            return yaml.safe_load(fh)

    def test_game_content_loads(self):
        content = loader.load()
        self.assertEqual([p.id for p in content.posts], ['gondwana', 'laurasia', 'connector'])
        self.assertTrue(content.acts)
        for sound in content.sounds:
            self.assertTrue((loader.AUDIO_DIR / sound.file).is_file(), sound.file)

    def test_unknown_sound_in_act_rejected(self):
        raw = self.raw()
        raw['acts'][0]['steps'][0]['do'] = ['sound:nope']
        with self.assertRaises(loader.ContentError):
            loader.parse(raw)

    def test_missing_audio_file_rejected(self):
        raw = self.raw()
        raw['sounds'][0]['file'] = 'missing.mp3'
        with self.assertRaises(loader.ContentError):
            loader.parse(raw)

    def test_bad_console_code_rejected(self):
        raw = self.raw()
        raw['consoles']['gondwana']['code'] = '12ab'
        with self.assertRaises(loader.ContentError):
            loader.parse(raw)

    def test_sound_action_resolves_default_channel(self):
        content = loader.load()
        ops = [a.op for act in content.acts for step in act.steps for a in step.actions]
        self.assertIn('sound:war_gondwana@gondwana', ops)
        self.assertIn('sound:hekata@all', ops)


class ServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def test_create_game_makes_channels_and_consoles(self):
        self.assertEqual(Channel.objects.filter(game=self.game).count(), 4)
        self.assertEqual(set(Console.objects.filter(game=self.game).values_list('station', flat=True)),
                         {'gondwana', 'laurasia'})

    def test_paused_radar_does_not_move(self):
        services.control(self.game, 'gondwana', 'thrust', 3)
        game = Game.objects.get(pk=self.game.pk)
        x = engine.find(game.world, 'gondwana')['x']
        Game.objects.filter(pk=game.pk).update(tick_at=timezone.now() - timedelta(seconds=30))
        game = services.sync(game)
        self.assertEqual(engine.find(game.world, 'gondwana')['x'], x)

    def test_running_radar_catches_up_by_elapsed_seconds(self):
        start = loader.load().post('laurasia')
        self.assertEqual(start.heading, 0)
        services.set_running(self.game, True)
        services.control(self.game, 'laurasia', 'reverse', 2)     # курс 0, скорость −2 → вниз
        Game.objects.filter(pk=self.game.pk).update(tick_at=timezone.now() - timedelta(seconds=5, milliseconds=300))
        game = services.sync(Game.objects.get(pk=self.game.pk))
        st = engine.find(game.world, 'laurasia')
        self.assertAlmostEqual(st['y'], start.y + 10, places=6)
        self.assertEqual(game.world['tick'], 5)
        # остаток в 0,3 с не теряется
        self.assertLess((timezone.now() - game.tick_at).total_seconds(), 1.0)

    def test_catchup_is_capped(self):
        services.set_running(self.game, True)
        Game.objects.filter(pk=self.game.pk).update(tick_at=timezone.now() - timedelta(hours=3))
        game = services.sync(Game.objects.get(pk=self.game.pk))
        self.assertEqual(game.world['tick'], engine.MAX_CATCHUP)

    def test_lost_race_retries_on_fresh_version(self):
        real = services.Game.objects.filter
        calls = {'n': 0}

        def flaky(*args, **kwargs):
            qs = real(*args, **kwargs)
            if 'version' in kwargs and calls['n'] == 0:
                calls['n'] += 1
                Game.objects.filter(pk=self.game.pk).update(version=kwargs['version'] + 1)
            return qs

        with mock.patch.object(services.Game.objects, 'filter', side_effect=flaky):
            services.control(self.game, 'gondwana', 'thrust')
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(engine.find(game.world, 'gondwana')['speed'], 1)
        self.assertEqual(calls['n'], 1)

    def test_connector_cannot_steer(self):
        with self.assertRaises(services.ActionError):
            services.control(self.game, 'connector', 'thrust')

    def test_launch_spends_rocket_and_refunds_on_missing_target(self):
        services.launch(self.game, 'gondwana', 'laurasia')
        self.assertEqual(Console.objects.get(game=self.game, station='gondwana').rockets, 1)
        with self.assertRaises(services.ActionError):
            services.launch(self.game, 'gondwana', 'hekata')
        self.assertEqual(Console.objects.get(game=self.game, station='gondwana').rockets, 1)
        services.launch(self.game, 'gondwana', 'connector')
        with self.assertRaises(services.ActionError):
            services.launch(self.game, 'gondwana', 'laurasia')
        self.assertEqual(Console.objects.get(game=self.game, station='gondwana').rockets, 0)
        self.assertTrue(Event.objects.filter(game=self.game, kind='launch').exists())

    def test_play_and_stop(self):
        row = services.play(self.game, 'war_gondwana')
        self.assertEqual((row.name, row.sound, row.revision), ('gondwana', 'war_gondwana', 1))
        state = services.channel_state(self.game, ['gondwana'])['gondwana']
        self.assertEqual(state['file'], 'gondvana_war.mp3')
        services.stop(self.game, 'all')
        self.assertFalse(Channel.objects.filter(game=self.game).exclude(sound='').exists())

    def test_scene_keeps_counters(self):
        services.scene(self.game, 'meteors', random.Random(1))
        seq = Game.objects.get(pk=self.game.pk).world['seq']
        services.scene(self.game, 'reset')
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(game.world['seq'], seq)
        self.assertEqual(len(game.world['objects']), 3)

    def test_unknown_rocket_needs_hekata(self):
        with self.assertRaises(services.ActionError):
            services.scene(self.game, 'unknown_rocket')
        services.scene(self.game, 'hekata')
        services.scene(self.game, 'unknown_rocket')


class ViewTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def enter(self, post):
        return self.client.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})

    def test_post_requires_login(self):
        self.assertRedirects(self.client.get(reverse('rg:post')), reverse('rg:login'))
        self.assertEqual(self.client.post(reverse('rg:post_control'), {'op': 'thrust'}).status_code, 403)

    def test_station_post_flow(self):
        self.assertRedirects(self.enter('gondwana'), reverse('rg:post'))
        page = self.client.get(reverse('rg:post'))
        self.assertContains(page, 'Гондвана-1')
        self.assertContains(page, '<button id="open-console">Служебный доступ</button>', html=False)
        state = self.client.get(reverse('rg:post_state')).json()
        self.assertEqual(state['radar']['me']['x'], loader.load().post('gondwana').x)
        self.assertEqual(set(state['audio']), {'all', 'gondwana'})
        self.assertFalse(state['console']['open'])
        self.assertNotIn('targets', state['console'])
        r = self.client.post(reverse('rg:post_control'), {'op': 'right', 'n': 7}).json()
        self.assertEqual(r['radar']['me']['heading'], 187)

    def test_connector_has_no_controls(self):
        self.enter('connector')
        page = self.client.get(reverse('rg:post'))
        self.assertNotContains(page, 'Ракетная установка')
        self.assertNotContains(page, 'Служебный доступ')
        self.assertEqual(self.client.post(reverse('rg:post_control'), {'op': 'thrust'}).status_code, 400)
        self.assertEqual(self.client.post(reverse('rg:console_unlock'), {'code': '7341'}).status_code, 403)

    def test_console_code_launch_and_master_lock(self):
        game = Game.objects.get(pk=self.game.pk)                 # Гондвана в обзоре Лавразии
        world = copy.deepcopy(game.world)
        engine.find(world, 'gondwana')['x'] = engine.find(world, 'laurasia')['x'] - 300
        engine.find(world, 'gondwana')['y'] = engine.find(world, 'laurasia')['y']
        Game.objects.filter(pk=game.pk).update(world=world, version=game.version + 1)
        self.enter('laurasia')
        self.assertEqual(self.client.post(reverse('rg:console_launch'), {'target': 'gondwana'}).status_code, 403)
        bad = self.client.post(reverse('rg:console_unlock'), {'code': '0000'})
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post(reverse('rg:console_unlock'), {'code': '5186'}).json()
        self.assertTrue(ok['console']['open'])
        self.assertIn('gondwana', [t['id'] for t in ok['console']['targets']])
        r = self.client.post(reverse('rg:console_launch'), {'target': 'gondwana'}).json()
        self.assertEqual(r['console']['rockets'], 1)
        services.lock_consoles(self.game)
        self.assertFalse(self.client.get(reverse('rg:post_state')).json()['console']['open'])
        self.assertEqual(self.client.post(reverse('rg:console_launch'), {'target': 'gondwana'}).status_code, 403)
        kinds = list(Event.objects.filter(game=self.game).values_list('text', flat=True))
        self.assertTrue(any('Служебный доступ Лавразия: неверный код' in k for k in kinds))

    def test_console_of_one_station_does_not_open_other(self):
        self.enter('gondwana')
        self.client.post(reverse('rg:console_unlock'), {'code': '5186'})       # код Лавразии
        self.assertFalse(self.client.get(reverse('rg:post_state')).json()['console']['open'])


class TabletLoadTests(TestCase):
    """Пост держится часами на слабом планшете (Lenovo TB-8504X, Adreno 308, WebView 127).

    Радар, перерисованный на каждом кадре, перегружал GPU, и браузер замирал на 7–44 секунды;
    fetch без предела времени при обрыве Wi-Fi останавливал опрос навсегда. Подробности — README, «Планшеты».
    """

    def setUp(self):
        self.game = services.create_game('Тест')

    def page(self, post):
        self.client.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return self.client.get(reverse('rg:post')).content.decode()

    def test_post_radar_is_throttled_and_requests_time_out(self):
        for post in ('gondwana', 'connector'):
            page = self.page(post)
            self.assertRegex(page, r"new RgRadar\([^;]*fps: \d+", post)
            self.assertIn('AbortController', page, post)
            self.assertIn('fetchT(URLS.state', page, post)

    def test_radar_draws_by_timer_not_every_frame(self):
        from django.contrib.staticfiles import finders
        with open(finders.find('rg/radar.js'), encoding='utf-8') as f:
            src = f.read()
        frame = src[src.index('RgRadar.prototype.frame'):src.index('RgRadar.prototype.drawBase')]
        self.assertNotIn('requestAnimationFrame', frame)         # следующий кадр планирует только kick() по таймеру
        self.assertIn('this.kick()', frame)
        self.assertIn('offsetParent', src)                        # скрытый радар не рисуется

    def test_post_plays_audio_through_range_view(self):
        page = self.page('gondwana')
        self.assertIn(reverse('rg:audio', args=['__file__']), page)

    def test_audio_answers_range_requests(self):
        url = reverse('rg:audio', args=['eng_success.mp3'])
        data = (loader.AUDIO_DIR / 'eng_success.mp3').read_bytes()
        full = self.client.get(url)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full['Accept-Ranges'], 'bytes')
        self.assertEqual(b''.join(full.streaming_content), data)
        part = self.client.get(url, HTTP_RANGE='bytes=100-199')
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part['Content-Range'], f'bytes 100-199/{len(data)}')
        self.assertEqual(b''.join(part.streaming_content), data[100:200])
        tail = self.client.get(url, HTTP_RANGE='bytes=1000-')
        self.assertEqual(b''.join(tail.streaming_content), data[1000:])
        last = self.client.get(url, HTTP_RANGE='bytes=-10')
        self.assertEqual(b''.join(last.streaming_content), data[-10:])
        self.assertEqual(self.client.get(url, HTTP_RANGE=f'bytes={len(data)}-').status_code, 416)

    def test_audio_serves_only_mp3_from_audio_dir(self):
        for name in ('nope.mp3', '..%2Fviews.py', 'game.yaml'):
            self.assertEqual(self.client.get('/rg/audio/' + name).status_code, 404, name)


class MasterViewTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        self.client.force_login(self.staff)

    def test_master_requires_staff(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('rg:master_index')).status_code, 302)

    def test_create_and_drive_game(self):
        r = self.client.post(reverse('rg:master_index'), {'title': 'Прогон'})
        game = Game.objects.get(title='Прогон')
        self.assertRedirects(r, reverse('rg:master_game', args=[game.pk]))
        page = self.client.get(reverse('rg:master_game', args=[game.pk]))
        self.assertContains(page, 'Третий акт')
        self.assertContains(page, 'data-op="sound:hekata@all"')
        act = reverse('rg:master_action', args=[game.pk])
        for op in ('radar:run', 'scene:docked', 'scene:undock', 'scene:hekata', 'scene:unknown_rocket',
                   'sound:detonation@all', 'scene:meteors', 'scene:meteors_clear', 'stop:all'):
            res = self.client.post(act, {'op': op})
            self.assertEqual(res.status_code, 200, (op, res.content))
        res = self.client.post(act, {'op': 'obj:hekata:thrust', 'n': 2}).json()
        hek = next(o for o in res['objects'] if o['id'] == 'hekata')
        self.assertEqual(hek['speed'], 2)
        res = self.client.post(act, {'op': 'console:gondwana:code', 'code': '9999'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Console.objects.get(game=game, station='gondwana').code, '9999')
        self.assertEqual(self.client.post(act, {'op': 'console:gondwana:code', 'code': 'x'}).status_code, 400)
        self.assertEqual(self.client.post(act, {'op': 'bogus'}).status_code, 400)
        state = self.client.get(reverse('rg:master_state', args=[game.pk])).json()
        self.assertTrue(state['running'])
        self.assertTrue(state['events'])
