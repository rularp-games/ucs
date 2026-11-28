import json
import unicodedata

import yaml
from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from . import cup, loader, services
from .models import Console, Event, Game, Message

CONTENT = loader.load()
G_CODE, L_CODE = CONTENT.consoles['gondwana']['code'], CONTENT.consoles['laurasia']['code']
G_KEY, L_KEY = CONTENT.consoles['gondwana']['deputy_key'], CONTENT.consoles['laurasia']['deputy_key']
P4 = CONTENT.cup.template('p4_anan').text


def raw_content():
    with (loader.DATA_DIR / 'game.yaml').open(encoding='utf-8') as fh:
        return yaml.safe_load(fh)


def digits(code):
    return ''.join(ch for ch in code if ch.isdigit())


def events(game):
    return list(Event.objects.filter(game=game).values_list('text', flat=True))


class CupRuleTests(SimpleTestCase):
    def test_recipients(self):
        self.assertEqual(cup.recipients('all'), ('gondwana', 'laurasia', 'connector'))
        self.assertEqual(cup.recipients('stations'), ('gondwana', 'laurasia'))
        self.assertEqual(cup.recipients('connector'), ('connector',))
        self.assertEqual(cup.recipients('choose', 'laurasia'), ('laurasia',))
        for bad in (('choose', None), ('choose', 'connector'), ('nowhere', None), ('gondwana', 'laurasia')):
            with self.assertRaises(cup.CupError):
                cup.recipients(*bad)

    def test_cipher_only_to_stations(self):
        cup.check('stations', 'commander', False, ('gondwana', 'laurasia'))
        with self.assertRaises(cup.CupError):
            cup.check('all', 'commander', False, cup.POSTS)
        with self.assertRaises(cup.CupError):
            cup.check('connector', 'deputy', False, ('connector',))

    def test_cut_text(self):
        self.assertEqual(cup.cut_text('раз два три четыре пять шесть.'), 'раз два три четыре…')
        already = 'Командиру лично. …установку применить по…'
        self.assertEqual(cup.cut_text(already), already)

    def test_only_cut_passes_without_link(self):
        self.assertTrue(cup.deliverable(False, False))
        self.assertTrue(cup.deliverable(True, True))
        self.assertFalse(cup.deliverable(True, False))

    def test_post_view_hides_cipher_text(self):
        msg = {'id': 1, 'at': '12:00', 'sender': 'ЦУП', 'addressee': 'Командиру', 'text': 'секрет',
               'personal': 'commander', 'receipt': False, 'cut': False, 'answer': '', 'answered_down': False}
        sealed = cup.post_view(msg, opened=False)
        self.assertNotIn('text', sealed)
        self.assertNotIn('секрет', json.dumps(sealed, ensure_ascii=False))
        self.assertEqual(sealed['title'], 'Шифровка. Лично командиру')
        self.assertEqual(cup.post_view(msg, opened=True)['text'], 'секрет')

    def test_answer_rules(self):
        msg = {'receipt': True, 'answer': '', 'personal': ''}
        cup.check_answer(msg, 'accept', False)
        for bad, answer in (({**msg, 'receipt': False}, 'accept'), ({**msg, 'answer': 'refuse'}, 'accept'),
                            (msg, 'maybe'), ({**msg, 'personal': 'commander'}, 'accept')):
            with self.assertRaises(cup.CupError):
                cup.check_answer(bad, answer, False)

    def test_strike_code_and_own_sectors_only(self):
        strike = CONTENT.strike
        self.assertEqual(cup.strike_code(strike.code, '3129'), 'G31B29')
        for bad in ('312', '31290', '31a9', ''):
            with self.assertRaises(cup.CupError):
                cup.strike_code(strike.code, bad)
        self.assertEqual(cup.strike_region(strike, 'gondwana', 'G31B29'), 'Лестри')
        self.assertIsNone(cup.strike_region(strike, 'laurasia', 'G31B29'))       # снимок чужой станции
        self.assertEqual(cup.strike_region(strike, 'laurasia', 'G53B38'), 'Эликири')
        self.assertIsNone(cup.strike_region(strike, 'gondwana', 'G55B36'))      # сектор с научного фото


class CupLoaderTests(SimpleTestCase):
    def test_content(self):
        self.assertEqual((G_KEY, L_KEY), ('2958', '6413'))      # конверты П-8 в handouts/props-social.md
        self.assertEqual({s: len(v) for s, v in CONTENT.strike.sectors.items()}, {'gondwana': 9, 'laurasia': 9})
        for table in CONTENT.strike.sectors.values():
            for code in table:                                   # в подписях снимков командиров обе буквы латинские
                self.assertTrue(all(not ch.isalpha() or 'LATIN' in unicodedata.name(ch) for ch in code), code)
        p8 = CONTENT.cup.template('p8_anan')
        self.assertTrue(p8.cut and p8.personal == 'commander')
        self.assertTrue(CONTENT.cup.template('p2_crew').needs_edit)
        ops = [a.op for act in CONTENT.acts for step in act.steps for a in step.actions]
        for op in ('link:down', 'strike:on', 'cup:p8_anan', 'cup:p4_taylor', 'cup:r_ok@gondwana'):
            self.assertIn(op, ops)
        self.assertLess(ops.index('link:down'), ops.index('cup:p8_anan'))

    def bad(self, change):
        data = raw_content()
        change(data)
        with self.assertRaises(loader.ContentError):
            loader.parse(data, check_files=False)

    def test_bad_content_rejected(self):
        def cipher_to_connector(d):
            d['cup']['messages'][0].update(to='connector', personal='commander')
        self.bad(cipher_to_connector)
        self.bad(lambda d: d['acts'][1]['steps'][0]['do'].append('cup:nope'))
        self.bad(lambda d: d['acts'][1]['steps'][0]['do'].append('cup:r_ok'))              # «на выбор» без станции
        self.bad(lambda d: d['acts'][1]['steps'][0]['do'].append('cup:a1_docked@gondwana'))
        self.bad(lambda d: d['acts'][1]['steps'][0]['do'].append('link:maybe'))
        self.bad(lambda d: d['consoles']['gondwana'].update(deputy_key=d['consoles']['gondwana']['code']))
        self.bad(lambda d: d['consoles']['laurasia'].pop('deputy_key'))
        self.bad(lambda d: d['strike']['sectors']['gondwana'].update({'G3B29': 'Лестри'}))
        self.bad(lambda d: d['cup']['messages'].append(dict(d['cup']['messages'][0])))      # повтор ключа


class CupServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def feed(self, post, opened=frozenset()):
        return services.cup_state(Game.objects.get(pk=self.game.pk), post, opened)

    def test_template_to_all_gives_row_per_post(self):
        rows = services.send_template(self.game, 'a1_docked')
        self.assertEqual(sorted(r.post for r in rows), ['connector', 'gondwana', 'laurasia'])
        self.assertEqual(len({m.batch for m in Message.objects.filter(game=self.game)}), 1)
        for post in ('gondwana', 'laurasia', 'connector'):
            self.assertEqual(self.feed(post)['messages'][0]['to'], 'Всем постам')
        master = services.master_cup(self.game)
        self.assertEqual(len(master['batches']), 1)
        self.assertEqual(master['sent'], {'a1_docked': 1})
        self.assertTrue(any('ЦУП →' in t for t in events(self.game)))

    def test_post_sees_only_own_messages(self):
        services.send_template(self.game, 'p1_anan')
        services.send_template(self.game, 'r_ok', 'laurasia')
        self.assertEqual(len(self.feed('gondwana')['messages']), 1)
        self.assertEqual(self.feed('laurasia')['messages'][0]['text'], 'Принято.')
        self.assertEqual(self.feed('connector')['messages'], [])
        with self.assertRaises(services.ActionError):
            services.send_template(self.game, 'r_ok')

    def test_needs_edit_template_goes_through_form(self):
        with self.assertRaises(services.ActionError):
            services.send_template(self.game, 'p2_crew')
        with self.assertRaises(services.ActionError):
            services.send_free(self.game, 'stations', 'ЦУП', CONTENT.cup.template('p2_crew').text)
        rows = services.send_free(self.game, 'stations', 'ЦУП', 'Экипаж „Гекаты-1“: Орлов, Рейн.',
                                  template='p2_crew')
        self.assertEqual(rows[0].template, 'p2_crew')

    def test_link_down_blocks_all_but_cut(self):
        services.set_link(self.game, True)
        rows = services.send_template(self.game, 'a2_morning')
        self.assertEqual({r.status for r in rows}, {'lost'})
        self.assertEqual(self.feed('gondwana')['messages'], [])
        state = self.feed('gondwana')
        self.assertTrue(state['down'])
        self.assertEqual(state['notice'], 'Канал недоступен')
        services.send_template(self.game, 'p8_anan')
        msgs = self.feed('gondwana')['messages']
        self.assertEqual(len(msgs), 1)
        self.assertTrue(msgs[0]['cut'])
        free = services.send_free(self.game, 'laurasia', 'ЦУП', 'раз два три четыре пять шесть', cut=True)
        self.assertEqual(free[0].text, 'раз два три четыре…')
        self.assertEqual(free[0].status, 'delivered')
        self.assertTrue(any('НЕ ДОСТАВЛЕНО' in t for t in events(self.game)))
        self.assertEqual(services.master_cup(self.game)['sent'], {'p8_anan': 1})

    def test_cipher_opens_with_console_code_or_deputy_key(self):
        services.send_template(self.game, 'p4_anan')
        services.send_free(self.game, 'gondwana', 'Политуправление', 'Замкому лично.', kind='deputy')
        deputy, commander = Message.objects.filter(game=self.game, post='gondwana')
        self.assertFalse(services.open_cipher(self.game, 'gondwana', commander.pk, G_KEY))
        self.assertFalse(services.open_cipher(self.game, 'gondwana', commander.pk, L_CODE))
        self.assertTrue(any('неверный код шифровки' in t for t in events(self.game)))
        self.assertTrue(services.open_cipher(self.game, 'gondwana', commander.pk, G_CODE))
        self.assertFalse(services.open_cipher(self.game, 'gondwana', deputy.pk, G_CODE))
        self.assertTrue(services.open_cipher(self.game, 'gondwana', deputy.pk, G_KEY))
        with self.assertRaises(services.ActionError):                  # чужая станция
            services.open_cipher(self.game, 'laurasia', commander.pk, L_CODE)
        commander.refresh_from_db()
        self.assertIsNotNone(commander.opened_at)

    def test_receipt_once_and_without_link(self):
        services.send_template(self.game, 'p2_gondwana')
        mid = Message.objects.get(game=self.game).pk
        services.answer_message(self.game, 'gondwana', mid, 'accept')
        with self.assertRaises(services.ActionError):
            services.answer_message(self.game, 'gondwana', mid, 'refuse')
        self.assertEqual(self.feed('gondwana')['messages'][0]['answer_title'], 'Принял')
        services.send_template(self.game, 'p6_sheridan')
        services.set_link(self.game, True)
        mid = Message.objects.filter(game=self.game).first().pk
        services.answer_message(self.game, 'gondwana', mid, 'refuse')
        top = self.feed('gondwana')['messages'][0]
        self.assertTrue(top['no_ack'])
        self.assertTrue(any('подтверждения приёма нет' in t for t in events(self.game)))
        with self.assertRaises(services.ActionError):                  # без квитанции
            services.send_template(self.game, 'p8_anan')
            services.answer_message(self.game, 'gondwana', Message.objects.filter(game=self.game).first().pk,
                                    'accept')
        posts = services.master_cup(self.game)['batches'][-1]['posts']
        self.assertEqual(posts[0]['answer'], 'Принял')

    def test_cipher_with_receipt_needs_opening(self):
        services.send_message(self.game, audience='gondwana', sender='ЦУП', text='Лично.', personal='commander',
                              receipt=True)
        mid = Message.objects.get(game=self.game).pk
        with self.assertRaises(services.ActionError):
            services.answer_message(self.game, 'gondwana', mid, 'accept')
        services.answer_message(self.game, 'gondwana', mid, 'accept', opened=frozenset({mid}))

    def test_reports_wait_without_link_and_window_refuses(self):
        services.set_link(self.game, True)
        report = services.create_report(self.game, 'gondwana', 'seismic', 'G55B36', 'danger', None, 'Командир')
        services.post_state(self.game, 'gondwana')
        report.refresh_from_db()
        self.assertEqual(report.status, 'queued')                       # на шаге 0 окно открыто, но связи нет
        self.assertTrue(services.post_state(self.game, 'gondwana')['science']['window']['down'])
        with self.assertRaises(services.ActionError):
            services.window_now(self.game)
        Game.objects.filter(pk=self.game.pk).update(world={**self.game.world, 'tick': 30})
        services.set_link(self.game, False)
        game = Game.objects.get(pk=self.game.pk)
        self.assertEqual(game.link_tick, 30)
        services.post_state(game, 'gondwana')
        report.refresh_from_db()
        self.assertEqual(report.status, 'sent')
        self.assertEqual(report.sent_tick, 30)                          # не «задним числом»

    def test_ground_strike(self):
        with self.assertRaises(services.ActionError):                  # режим выключен
            services.strike_aim(self.game, 'gondwana', '3129')
        services.set_strike(self.game, True)
        with self.assertRaises(services.ActionError):                  # сектор со снимка Лавразии
            services.strike_aim(self.game, 'gondwana', digits('G53B38'))
        self.assertEqual(services.strike_aim(self.game, 'gondwana', '3129'), 'G31B29')
        with self.assertRaises(services.ActionError):
            services.strike_launch(self.game, 'gondwana', '3129', L_KEY)
        self.assertTrue(any('неверный второй ключ' in t for t in events(self.game)))
        services.strike_launch(self.game, 'gondwana', '3129', G_KEY)
        console = Console.objects.get(game=self.game, station='gondwana')
        self.assertEqual(console.strike_sector, 'G31B29')
        self.assertEqual(console.rockets, CONTENT.consoles['gondwana']['rockets'])      # ракеты ПРО не тратятся
        with self.assertRaises(services.ActionError):                  # одна наземная цель на станцию
            services.strike_launch(self.game, 'gondwana', '3633', G_KEY)
        strike = Event.objects.get(game=self.game, kind='strike')
        self.assertIn('Гондвана', strike.text)
        self.assertIn('G31B29', strike.text)
        self.assertIn('Лестри', strike.text)
        master = services.master_state(self.game)['consoles']['gondwana']['strike']
        self.assertEqual((master['sector'], master['region']), ('G31B29', 'Лестри'))
        services.strike_launch(self.game, 'laurasia', digits('G66B25'), L_KEY)
        with self.assertRaises(services.ActionError):
            services.strike_aim(self.game, 'connector', '3129')

    def test_deputy_key_change(self):
        services.set_deputy_key(self.game, 'gondwana', '1111')
        self.assertEqual(Console.objects.get(game=self.game, station='gondwana').deputy_key, '1111')
        with self.assertRaises(services.ActionError):
            services.set_deputy_key(self.game, 'gondwana', G_CODE)
        with self.assertRaises(services.ActionError):
            services.set_code(self.game, 'gondwana', '1111')


class CupPostViewTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест')

    def client_for(self, post):
        c = Client()
        c.post(reverse('rg:login'), {'game': self.game.pk, 'post': post})
        return c

    def op(self, c, op, data=None):
        return c.post(reverse('rg:post_cup', args=[op]), data or {})

    def strike(self, c, op, data=None):
        return c.post(reverse('rg:console_strike', args=[op]), data or {})

    def text(self, c):
        return json.dumps(c.get(reverse('rg:post_state')).json(), ensure_ascii=False)

    def test_cipher_not_leaked_until_code(self):
        services.send_template(self.game, 'p4_anan')
        g = self.client_for('gondwana')
        self.assertNotIn(P4, self.text(g))
        self.assertNotIn(P4, g.get(reverse('rg:post')).content.decode())
        self.assertIn('Шифровка. Лично командиру', self.text(g))
        mid = Message.objects.get(game=self.game).pk
        self.assertEqual(self.op(g, 'open', {'id': mid, 'code': '0000'}).status_code, 400)
        self.assertNotIn(P4, self.text(g))
        r = self.op(g, 'open', {'id': mid, 'code': G_CODE}).json()
        self.assertIn(P4, json.dumps(r, ensure_ascii=False))
        other = self.client_for('gondwana')                              # другой планшет кода не вводил
        self.assertNotIn(P4, self.text(other))
        self.op(g, 'hide', {'id': mid})
        self.assertNotIn(P4, self.text(g))
        self.op(g, 'open', {'id': mid, 'code': G_CODE})
        services.lock_consoles(self.game)                                # «Запереть консоли» закрывает и шифровки
        self.assertNotIn(P4, self.text(g))

    def test_connector_and_neighbour_see_nothing_secret(self):
        services.send_template(self.game, 'p4_anan')
        services.send_template(self.game, 'p8_taylor')
        services.send_template(self.game, 'p7_firdaus')
        c, lr = self.client_for('connector'), self.client_for('laurasia')
        state = c.get(reverse('rg:post_state')).json()
        self.assertEqual([m['from'] for m in state['cup']['messages']], ['Ювелирный дом «Биркин»'])
        self.assertNotIn('console', state)
        self.assertNotIn('Шифровка', json.dumps(state, ensure_ascii=False))
        mid = Message.objects.get(game=self.game, template='p4_anan').pk
        self.assertEqual(self.op(c, 'open', {'id': mid, 'code': G_CODE}).status_code, 403)
        self.assertEqual(self.op(lr, 'open', {'id': mid, 'code': L_CODE}).status_code, 400)
        self.assertEqual(self.strike(c, 'aim', {'digits': '3129'}).status_code, 403)
        self.assertNotIn('Гондвана', [m['from'] for m in lr.get(reverse('rg:post_state')).json()['cup']['messages']])

    def test_no_codes_keys_or_sectors_on_tablet(self):
        services.set_strike(self.game, True)
        for post, code, key in (('gondwana', G_CODE, G_KEY), ('laurasia', L_CODE, L_KEY)):
            c = self.client_for(post)
            c.post(reverse('rg:console_unlock'), {'code': code})
            page = c.get(reverse('rg:post')).content.decode()
            state = c.get(reverse('rg:post_state')).json()
            self.assertTrue(state['console']['strike']['enabled'])
            blob = page + json.dumps(state, ensure_ascii=False)
            self.assertNotIn(key, blob)
            self.assertNotIn(f"'{code}'", blob)
            self.assertNotIn(f'"{code}"', blob)
            for table in CONTENT.strike.sectors.values():
                for sector in table:
                    self.assertNotIn(sector, blob)

    def test_strike_flow_on_tablet(self):
        g = self.client_for('gondwana')
        self.assertEqual(self.strike(g, 'aim', {'digits': '3129'}).status_code, 403)       # консоль заперта
        g.post(reverse('rg:console_unlock'), {'code': G_CODE})
        self.assertFalse(g.get(reverse('rg:post_state')).json()['console']['strike']['enabled'])
        self.assertEqual(self.strike(g, 'aim', {'digits': '3129'}).status_code, 400)       # режим выключен
        services.set_strike(self.game, True)
        self.assertEqual(self.strike(g, 'aim', {'digits': '0000'}).status_code, 400)
        r = self.strike(g, 'aim', {'digits': '3129'}).json()
        self.assertEqual(r['result']['sector'], 'G31B29')
        self.assertEqual(self.strike(g, 'launch', {'digits': '3129', 'key': '0000'}).status_code, 400)
        r = self.strike(g, 'launch', {'digits': '3129', 'key': G_KEY}).json()
        self.assertEqual(r['result']['text'], 'Пуск произведён. Подтверждения нет')
        self.assertTrue(r['console']['strike']['done'])
        self.assertEqual(r['console']['rockets'], 2)
        blob = json.dumps(r, ensure_ascii=False)
        self.assertNotIn('Лестри', blob)                                 # ни области, ни результата
        self.assertEqual(self.strike(g, 'launch', {'digits': '3633', 'key': G_KEY}).status_code, 400)

    def test_receipt_via_view(self):
        services.send_template(self.game, 'p3_laurasia')
        lr = self.client_for('laurasia')
        mid = Message.objects.get(game=self.game).pk
        r = self.op(lr, 'answer', {'id': mid, 'answer': 'refuse'}).json()
        self.assertEqual(r['cup']['messages'][0]['answer_title'], 'Отказываюсь')
        self.assertEqual(self.op(lr, 'answer', {'id': mid, 'answer': 'accept'}).status_code, 400)
        self.assertEqual(self.op(self.client_for('gondwana'), 'answer', {'id': mid, 'answer': 'accept'}).status_code,
                         400)

    def test_feed_tab_on_every_post(self):
        for post in ('gondwana', 'laurasia', 'connector'):
            page = self.client_for(post).get(reverse('rg:post')).content.decode()
            self.assertIn('data-tab="cup"', page)
            self.assertIn('id="ticker"', page)
        self.assertNotIn('Наземная цель', self.client_for('connector').get(reverse('rg:post')).content.decode())


class CupMasterViewTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        self.client.force_login(self.staff)
        self.game = services.create_game('Прогон')
        self.act = reverse('rg:master_action', args=[self.game.pk])

    def test_page_has_feed_block(self):
        page = self.client.get(reverse('rg:master_game', args=[self.game.pk])).content.decode()
        self.assertIn('Лента ЦУП', page)
        self.assertIn('data-op="cup:a1_docked"', page)
        self.assertIn('data-op="cup:r_ok@gondwana"', page)
        self.assertIn('data-op="link:down"', page)
        self.assertIn('data-op="strike:on"', page)
        self.assertIn('data-edit="p2_crew"', page)
        self.assertNotIn('data-op="cup:p2_crew"', page)
        self.assertIn(G_KEY, page)

    def test_master_ops(self):
        for op in ('cup:a1_docked', 'cup:r_ok@laurasia', 'strike:on', 'strike:off', 'link:down', 'link:up'):
            res = self.client.post(self.act, {'op': op})
            self.assertEqual(res.status_code, 200, (op, res.content))
        for op in ('cup:r_ok', 'cup:p2_crew', 'cup:nope', 'link:maybe', 'strike:maybe'):
            self.assertEqual(self.client.post(self.act, {'op': op}).status_code, 400, op)
        res = self.client.post(self.act, {'op': 'cupfree', 'to': 'connector', 'from': 'ЦУП', 'kind': 'open',
                                          'text': 'Узел, проверка связи.'}).json()
        self.assertEqual(res['cup']['batches'][0]['to'], 'Стыковочный узел')
        self.assertEqual(self.client.post(self.act, {'op': 'cupfree', 'to': 'connector', 'kind': 'commander',
                                                     'text': 'x'}).status_code, 400)
        self.client.post(self.act, {'op': 'link:down'})
        res = self.client.post(self.act, {'op': 'cup:a2_morning'}).json()
        self.assertTrue(res['ok'])
        self.assertIn('не доставлено', res['notice'])
        self.assertTrue(res['link_down'])
        self.assertEqual(self.client.post(self.act, {'op': 'science:window'}).status_code, 400)
        res = self.client.post(self.act, {'op': 'console:laurasia:key2', 'code': '4444'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['consoles']['laurasia']['deputy_key'], '4444')

    def test_strike_alert_in_journal(self):
        services.set_strike(self.game, True)
        services.strike_launch(self.game, 'laurasia', '5338', L_KEY)
        state = self.client.get(reverse('rg:master_state', args=[self.game.pk])).json()
        self.assertEqual(state['events'][0]['kind'], 'strike')
        self.assertIn('Эликири', state['events'][0]['text'])
        self.assertTrue(state['strike_enabled'])


class CupDefaultsTests(TestCase):
    def test_new_game_consoles_get_deputy_keys(self):
        game = services.create_game('Ключи')
        self.assertEqual({c.station: c.deputy_key for c in Console.objects.filter(game=game)},
                         {'gondwana': G_KEY, 'laurasia': L_KEY})
