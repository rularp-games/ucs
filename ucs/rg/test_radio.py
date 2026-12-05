"""Фоновое радио: часовые плейлисты на планшетах, поверх — оповещения каналов."""

import yaml
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import loader, services
from .models import Event, Game


def raw_content():
    with (loader.DATA_DIR / 'game.yaml').open(encoding='utf-8') as fh:
        return yaml.safe_load(fh)


class RadioLoaderTests(SimpleTestCase):
    def test_programs_load_and_files_exist(self):
        radio = loader.load().radio
        self.assertEqual([p.key for p in radio.programs], ['peace', 'transition'])
        self.assertLess(radio.duck, radio.volume)
        for program in radio.programs:
            for file in program.files.values():
                self.assertTrue((loader.AUDIO_DIR / file).is_file(), file)
        self.assertNotIn('connector', radio.program('peace').files)
        self.assertEqual(radio.program('transition').files['connector'], 'radio_transition_common.mp3')

    def test_acts_switch_radio(self):
        ops = [a.op for act in loader.load().acts for step in act.steps for a in step.actions]
        self.assertIn('radio:peace', ops)
        self.assertIn('radio:transition', ops)
        self.assertIn('radio:off', ops)

    def test_no_section_means_no_programs(self):
        raw = raw_content()
        raw.pop('radio')
        for act in raw['acts']:
            for step in act['steps']:
                step['do'] = [a for a in step.get('do') or [] if not a.startswith('radio:')]
        self.assertEqual(loader.parse(raw).radio.programs, ())

    def test_bad_radio_rejected(self):
        cases = [
            lambda r: r['radio']['programs'][0]['files'].update(mars='x.mp3'),
            lambda r: r['radio']['programs'][0]['files'].update(gondwana='missing.mp3'),
            lambda r: r['radio']['programs'][0]['files'].update(gondwana='a/b.mp3'),
            lambda r: r['radio'].update(duck=0.9),
            lambda r: r['radio'].update(volume=2),
            lambda r: r['radio']['programs'][1].update(key='peace'),
            lambda r: r['radio']['programs'][0].update(key='off'),
            lambda r: r['acts'][0]['steps'][0].update(do=['radio:jazz']),
        ]
        for i, change in enumerate(cases):
            raw = raw_content()
            change(raw)
            with self.subTest(i=i), self.assertRaises(loader.ContentError):
                loader.parse(raw)


class RadioServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def test_off_by_default(self):
        state = services.radio_state(self.game, 'gondwana')
        self.assertEqual((state['file'], state['started_ms']), ('', None))
        self.assertEqual(services.radio_master(self.game)['key'], '')

    def test_each_post_gets_own_file(self):
        services.set_radio(self.game, 'peace')
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(services.radio_state(game, 'gondwana')['file'], 'radio_peace_gondwana.mp3')
        self.assertEqual(services.radio_state(game, 'laurasia')['file'], 'radio_peace_laurasia.mp3')
        conn = services.radio_state(game, 'connector')
        self.assertEqual((conn['file'], conn['started_ms']), ('', None))       # в мирное время узел молчит
        self.assertIsNotNone(services.radio_state(game, 'gondwana')['started_ms'])
        master = services.radio_master(game)
        self.assertEqual((master['key'], master['title']), ('peace', 'Мирное время'))
        self.assertEqual(master['posts'], ['Гондвана', 'Лавразия'])

    def test_stop_all_keeps_radio_and_off_stops_it(self):
        services.set_radio(self.game, 'transition')
        services.play(self.game, 'detonation')
        services.stop(self.game, 'all')
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(game.radio, 'transition')
        self.assertEqual(services.radio_state(game, 'connector')['file'], 'radio_transition_common.mp3')
        services.set_radio(game, 'off')
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual((game.radio, game.radio_at), ('', None))
        texts = list(Event.objects.filter(game=game).values_list('text', flat=True))
        self.assertIn('Радио выключено', texts)
        self.assertIn('Радио: Переходный период — с начала', texts)

    def test_unknown_program(self):
        with self.assertRaises(services.ActionError):
            services.set_radio(self.game, 'jazz')


class RadioViewTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')
        self.staff = get_user_model().objects.create_user('m', password='x', is_staff=True)

    def test_master_switches_radio_tablet_hears_it(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse('rg:master_game', args=[self.game.pk]))
        self.assertContains(page, 'data-op="radio:peace"')
        self.assertContains(page, 'data-op="radio:off"')
        act = reverse('rg:master_action', args=[self.game.pk])
        self.assertEqual(self.client.post(act, {'op': 'radio:peace'}).status_code, 200)
        self.assertEqual(self.client.post(act, {'op': 'radio:jazz'}).status_code, 400)
        state = self.client.get(reverse('rg:master_state', args=[self.game.pk])).json()
        self.assertEqual(state['radio']['key'], 'peace')

        self.client.logout()
        self.client.post(reverse('rg:login'), {'game': self.game.pk, 'post': 'laurasia'})
        page = self.client.get(reverse('rg:post'))
        self.assertContains(page, '<audio id="audio-radio"')
        self.assertNotContains(page, 'Мирное время')                  # планшет не показывает, что за программа
        radio = self.client.get(reverse('rg:post_state')).json()['radio']
        self.assertEqual(radio['file'], 'radio_peace_laurasia.mp3')
        self.assertNotIn('title', radio)
        audio = self.client.get(reverse('rg:audio', args=[radio['file']]), HTTP_RANGE='bytes=1000-1999')
        self.assertEqual(audio.status_code, 206)
