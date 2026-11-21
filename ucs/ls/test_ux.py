"""Тесты интерфейса поста: шаблоны, лёгкое состояние для опроса, справки. Отдельно от tests.py."""

import re
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import FinaleClaim, Player, RadioLoan

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
COMMA_NUMBER = re.compile(r'(?:\b(?:cx|cy|x|y|x1|y1|x2|y2|r|width|height)="|viewBox="[^"]*?)-?\d+,\d')


class UxBase(TestCase):
    def setUp(self):
        self.game = services.create_game('UX', 'ux-test', 'game', 3)
        self.player = Player.objects.filter(game=self.game).order_by('id').first()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})

    def start(self, minutes=20):
        self.game.started_at = timezone.now() - timedelta(minutes=minutes)
        self.game.save()

    def set_sync(self, param, value):
        self.player.refresh_from_db()
        self.player.tasks = {}
        self.player.set_sync(param, value)
        self.player.save()


class LiveStateTests(UxBase):
    def test_state_requires_session(self):
        self.client.post(reverse('ls:logout'))
        response = self.client.get(reverse('ls:live_state'))
        self.assertEqual(response.status_code, 302)

    def test_state_has_only_markers(self):
        self.start()
        entry = services.issue_dark_entry(self.game, [self.player])
        data = self.client.get(reverse('ls:live_state')).json()
        self.assertEqual(set(data), {'started', 'paused', 'phase', 'revision', 'unseen', 'in_dark', 'dark_id',
                                     'radio', 'radio_id', 'post'})
        self.assertTrue(data['in_dark'])
        self.assertEqual(data['dark_id'], entry.pk)
        raw = self.client.get(reverse('ls:live_state')).content.decode()
        self.assertNotIn('token', raw)
        self.assertNotIn(self.player.callsign, raw)

    def test_dark_id_changes_on_new_call(self):
        self.start()
        now = timezone.now()
        services.issue_dark_entry(self.game, [self.player], now=now - timedelta(minutes=1))
        first = self.client.get(reverse('ls:live_state')).json()['dark_id']
        services.issue_dark_entry(self.game, [self.player], now=now)
        second = self.client.get(reverse('ls:live_state')).json()['dark_id']
        self.assertNotEqual(first, second)

    def test_dark_call_not_reported_after_window(self):
        self.start()
        services.issue_dark_entry(self.game, [self.player], now=timezone.now() - timedelta(minutes=7))
        data = self.client.get(reverse('ls:live_state')).json()
        self.assertFalse(data['in_dark'])
        self.assertEqual(data['dark_id'], 0)
        self.assertNotIn('class="panel dark"', self.client.get(reverse('ls:post')).content.decode())

    def test_other_player_call_not_reported(self):
        self.start()
        other = Player.objects.filter(game=self.game).exclude(pk=self.player.pk).first()
        services.issue_dark_entry(self.game, [other])
        data = self.client.get(reverse('ls:live_state')).json()
        self.assertFalse(data['in_dark'])
        self.assertEqual(data['dark_id'], 0)

    def test_shared_script_tracks_dark_call_not_tokens(self):
        self.start()
        html = self.client.get(reverse('ls:known')).content.decode()
        self.assertIn("'ls-seen-dark-call'", html)
        self.assertIn('s.dark_id', html)
        self.assertIn('Вызван ваш позывной', html)
        self.assertNotIn('tokens', html)
        self.assertNotIn('Коды — на посту', html)

    def test_phase_and_start_reported(self):
        before = self.client.get(reverse('ls:live_state')).json()
        self.assertFalse(before['started'])
        self.start()
        services.finale_transition(self.game, 'closed', 'open')
        after = self.client.get(reverse('ls:live_state')).json()
        self.assertTrue(after['started'])
        self.assertEqual(after['phase'], 'open')
        self.assertNotEqual(before['post'], after['post'])

    def test_pause_reported_and_changes_post_mark(self):
        self.start()
        before = self.client.get(reverse('ls:live_state')).json()
        self.assertFalse(before['paused'])
        services.pause_game(self.game)
        after = self.client.get(reverse('ls:live_state')).json()
        self.assertTrue(after['paused'])
        self.assertNotEqual(before['post'], after['post'])

    def test_shared_script_names_no_future_mode(self):
        self.start()
        html = self.client.get(reverse('ls:post')).content.decode()
        self.assertNotIn('Свой–чужой', html)
        self.assertNotIn(reverse('ls:finale'), html)
        self.assertIn('Режим работы изменён', html)

    def test_post_has_no_blind_reload(self):
        self.assertNotIn('location.reload', (TEMPLATES / 'post.html').read_text())

    def test_player_pages_carry_live_bar_master_pages_do_not(self):
        self.start()
        for name in ('ls:post', 'ls:codes', 'ls:known'):
            self.assertContains(self.client.get(reverse(name)), 'id="live-bar"')
        staff = User.objects.create_superuser('m', 'm@example.invalid', 'x')
        self.client.force_login(staff)
        page = self.client.get(reverse('ls:master_player', args=[self.game.pk, self.player.pk]))
        self.assertNotContains(page, 'id="live-bar"')


class DarkCallTests(UxBase):
    OLD = ('жетон', 'два кода', 'двух кодов', 'четырёхзнач', 'запомните коды', 'ваш символ', 'не ваш символ',
           'с вашим символом', 'совпавший символ', 'сжигает', 'свой код себе', 'коды — на посту')

    def assert_no_old_mechanics(self, html, where):
        low = html.lower()
        for word in self.OLD:
            self.assertNotIn(word, low, f'{where}: {word}')
        self.assertNotRegex(low, r'(?<![a-z0-9_])ttl(?:_minutes)?(?![a-z0-9_])', where)
        self.assertNotIn('class="dtoken', html, where)

    def test_random_csrf_token_is_not_a_ttl_control(self):
        self.assert_no_old_mechanics(
            '<input type="hidden" name="csrfmiddlewaretoken" value="abcTTLdef123">', 'csrf')

    def test_post_shows_call_without_numbers(self):
        self.start()
        services.issue_dark_entry(self.game, [self.player])
        html = self.client.get(reverse('ls:post')).content.decode()
        panel = html[html.index('class="panel dark"'):]
        panel = panel[:panel.index('</div>')]
        self.assertIn('Потеряно соединение со спутниками', panel)
        self.assertIn('Вызван ваш позывной. Поднимите руку и дождитесь мастера.', panel)
        self.assertIsNone(re.search(r'\d{4}', panel))
        self.assert_no_old_mechanics(html, 'post')

    def test_codes_page_explains_reusable_archive_code(self):
        self.start()
        services.issue_dark_entry(self.game, [self.player])
        html = self.client.get(reverse('ls:codes')).content.decode()
        self.assertIn('Вызван ваш позывной', html)
        self.assertIn('Код архива', html)
        self.assertIn('многоразовый', html)
        self.assertIn('любому числу людей', html)
        self.assertIn('помните сами', html)
        self.assert_no_old_mechanics(html, 'codes')

    def test_player_pages_have_no_old_mechanics(self):
        self.start(50)
        services.issue_dark_entry(self.game, [self.player])
        for name in ('ls:post', 'ls:codes', 'ls:known', 'ls:help', 'ls:cards'):
            self.assert_no_old_mechanics(self.client.get(reverse(name)).content.decode(), name)

    def test_master_pages_have_no_old_mechanics(self):
        self.start(26)
        services.issue_dark_entry(self.game, [self.player])
        self.client.force_login(User.objects.create_superuser('m', 'm@example.invalid', 'x'))
        pages = {
            'master_game': reverse('ls:master_game', args=[self.game.pk]),
            'master_player': reverse('ls:master_player', args=[self.game.pk, self.player.pk]),
            'master_help': reverse('ls:master_help'),
            'master_index': reverse('ls:master_index'),
        }
        for where, url in pages.items():
            self.assert_no_old_mechanics(self.client.get(url).content.decode(), where)

    def test_old_template_removed(self):
        self.assertFalse((TEMPLATES / '_dark_tokens.html').exists())
        for path in TEMPLATES.glob('*.html'):
            text = path.read_text()
            self.assertNotIn('dark_tokens', text, path.name)
            self.assertNotIn('ttl_minutes', text, path.name)


class NavigationTests(UxBase):
    def test_logout_is_not_in_header_and_needs_two_steps(self):
        self.start()
        html = self.client.get(reverse('ls:post')).content.decode()
        header = html[html.index('<header'):html.index('</header>')]
        self.assertNotIn('logout', header)
        footer = html[html.index('<footer'):html.index('</footer>')]
        self.assertIn('<details>', footer)
        self.assertIn(reverse('ls:logout'), footer)

    def test_help_link_and_touch_size(self):
        self.start()
        html = self.client.get(reverse('ls:post')).content.decode()
        self.assertIn(f'href="{reverse("ls:help")}"', html)
        self.assertIn('min-height: var(--touch)', html)
        self.assertIn('--touch: 44px', html)


class PostTests(UxBase):
    def test_waiting_has_no_next_action(self):
        html = self.client.get(reverse('ls:post')).content.decode()
        self.assertIn('Ожидание сеанса', html)
        self.assertNotIn('Следующая операция', html)

    def test_one_recommended_action_and_closed_line(self):
        self.start()
        html = self.client.get(reverse('ls:post')).content.decode()
        self.assertEqual(html.count('class="btn primary go"'), 1)
        self.assertIn('Откроются позже:', html)
        self.assertNotIn(reverse('ls:model', args=['fire']), html)

    def test_capped_work_is_marked(self):
        self.start()
        self.set_sync('nav', 50)
        html = self.client.get(reverse('ls:post')).content.decode()
        self.assertIn('предел этапа', html)


@override_settings(LANGUAGE_CODE='ru', USE_I18N=True)
class RussianNumbersTests(UxBase):
    def test_svg_numbers_use_dot(self):
        self.start(50)
        for param in ('nav', 'sense', 'move', 'parts', 'fire', 'energy'):
            if param == 'fire':
                self.set_sync('sense', 50)
            response = self.client.get(reverse('ls:model', args=[param]), HTTP_ACCEPT_LANGUAGE='ru')
            self.assertEqual(response.status_code, 200, param)
            html = response.content.decode()
            self.assertIsNone(COMMA_NUMBER.search(html), f'{param}: {COMMA_NUMBER.search(html)}')

    def test_nav_card_width_uses_dot(self):
        self.start(80)
        self.set_sync('nav', 50)
        html = self.client.get(reverse('ls:model', args=['nav'])).content.decode()
        self.assertIsNone(re.search(r'width:\d+,\d+%', html))


class EnergyTests(UxBase):
    def test_rows_are_cards_with_relative_controls(self):
        self.start()
        html = self.client.get(reverse('ls:model', args=['energy'])).content.decode()
        self.assertNotIn('<table class="etable"', html)
        self.assertIn('class="erow', html)
        self.assertRegex(html, r'\.lv label \{ position: relative;')
        self.assertIn('id="totals"', html)

    def test_totals_present_on_every_table_tier(self):
        self.start(80)
        for level in (25, 50):
            self.set_sync('energy', level)
            html = self.client.get(reverse('ls:model', args=['energy'])).content.decode()
            self.assertIn('id="t-heat"', html, level)
            self.assertIn('id="t-limit"', html, level)

    def test_fault_heat_is_in_row_data(self):
        self.start(50)
        self.set_sync('energy', 25)
        html = self.client.get(reverse('ls:model', args=['energy'])).content.decode()
        self.player.refresh_from_db()
        task = self.player.tasks['energy']
        if task['fault']:
            real = task['heat'][task['fault']] + 1
            self.assertRegex(html, rf'data-key="{task["fault"]}"[^>]*data-heat="{real}"')

    def test_options_need_choice_then_confirm(self):
        self.start(80)
        self.set_sync('energy', 75)
        html = self.client.get(reverse('ls:model', args=['energy'])).content.decode()
        self.assertEqual(html.count('name="answer" value="o'), 4)
        self.assertIn('id="submit-opt" disabled', html)
        self.assertEqual(html.count('id="answer-form"'), 1)


class ModelPageTests(UxBase):
    def test_refuse_is_two_step(self):
        self.start()
        html = self.client.get(reverse('ls:model', args=['nav'])).content.decode()
        box = html[html.index('class="refuse-box'):]
        self.assertLess(box.index('<summary'), box.index('name="action" value="refuse"'))
        self.assertIn('−25%', box)

    def test_sense_text_has_no_contradiction(self):
        self.start(50)
        html = self.client.get(reverse('ls:model', args=['sense'])).content.decode()
        self.assertNotIn('не по изображению', html)

    def test_move_has_countdown(self):
        self.start()
        html = self.client.get(reverse('ls:model', args=['move'])).content.decode()
        self.assertIn('3-2-1', html)
        self.assertIn('id="count"', html)


class FinaleTemplateTests(UxBase):
    def setUp(self):
        super().setUp()
        self.start(118)
        services.finale_transition(self.game, 'closed', 'open')

    def test_open_order_and_save(self):
        html = self.client.get(reverse('ls:finale')).content.decode()
        self.assertLess(html.index('value="refuse"'), html.index('value="turn"'))
        self.assertLess(html.index('value="evade"'), html.index('value="station"'))
        self.assertIn('Сохранить выбор', html)
        self.assertIn('id="save-status"', html)
        self.assertIn('id="target"', html)

    def test_locked_confirm_is_separate_and_revocable(self):
        FinaleClaim.objects.create(player=self.player, action='turn')
        services.finale_transition(self.game, 'open', 'locked')
        html = self.client.get(reverse('ls:finale')).content.decode()
        self.assertIn('class="sure"', html)
        self.assertIn('name="sure" value="yes" required', html)
        fin = services.finale_of(self.game)
        self.client.post(reverse('ls:finale'), {'op': 'confirm', 'sure': 'yes', 'key': 'turn:',
                                                'phase': 'locked', 'revision': fin.revision})
        html = self.client.get(reverse('ls:finale')).content.decode()
        self.assertIn('Отозвать подтверждение', html)


class JournalTests(UxBase):
    def test_new_items_marked_and_empty_sections_hidden(self):
        self.start(30)
        self.client.get(reverse('ls:post'))
        html = self.client.get(reverse('ls:known')).content.decode()
        self.assertIn('is-new', html)
        self.assertIn('id="new"', html)
        self.assertNotIn('Пока ничего.</p>\n', html.split('id="empty-all"')[0])
        html = self.client.get(reverse('ls:known')).content.decode()
        self.assertNotIn('class="entry is-new"', html)


class HelpTests(UxBase):
    SPOILERS = ('уничтож', 'станци', 'Сохранить выбор')

    def test_anonymous_help(self):
        self.client.post(reverse('ls:logout'))
        response = self.client.get(reverse('ls:help'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Стоп-игра')
        self.assertContains(response, reverse('ls:login'))

    def test_no_future_sections_before_open(self):
        self.start(20)
        html = self.client.get(reverse('ls:help')).content.decode()
        for word in self.SPOILERS:
            self.assertNotIn(word, html)
        self.assertNotIn('Давление · Восприятие</summary>', html)
        self.assertNotIn('Опознание · Огонь</summary>', html)

    def test_sections_appear_after_open(self):
        self.start(50)
        self.set_sync('sense', 50)
        html = self.client.get(reverse('ls:help')).content.decode()
        self.assertIn('Давление · Восприятие</summary>', html)
        self.assertIn('Опознание · Огонь</summary>', html)
        services.finale_transition(self.game, 'closed', 'open')
        html = self.client.get(reverse('ls:help')).content.decode()
        self.assertIn('Сохранить выбор', html)

    def test_quick_help_call_is_talk_and_return(self):
        self.start(20)
        html = self.client.get(reverse('ls:help')).content.decode()
        quick = html[html.index('class="panel quick"'):]
        quick = quick[:quick.index('</ol>')]
        self.assertIn('Поднимите руку и дождитесь мастера', quick)
        self.assertIn('свободно говорить', quick)
        self.assertIn('вернётесь на свой пост', quick)
        self.assertNotIn('Запомните', quick)
        self.assertIn('визуальная метка', html)
        self.assertIn('любому числу людей', html)

    def test_master_help_call_has_no_numbers_to_hand_out(self):
        self.client.force_login(User.objects.create_superuser('m', 'm@example.invalid', 'x'))
        html = self.client.get(reverse('ls:master_help')).content.decode()
        self.assertIn('Вызвать группу', html)
        self.assertIn('Отправить в темноту', html)
        self.assertIn('многоразовый', html)
        self.assertNotIn('Выдать', html.split('3. Группы темноты')[1].split('</details>')[0])

    def test_master_help_staff_only(self):
        response = self.client.get(reverse('ls:master_help'))
        self.assertEqual(response.status_code, 302)
        staff = User.objects.create_superuser('m', 'm@example.invalid', 'x')
        self.client.force_login(staff)
        response = self.client.get(reverse('ls:master_help'))
        self.assertEqual(response.status_code, 200)
        for phase in ('Закрыт.', 'Открыт</strong>', 'Зафиксирован</strong>', 'Разрешён</strong>'):
            self.assertContains(response, phase)
        self.assertContains(response, 'Пауза часов')


class MasterTemplateTests(UxBase):
    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_superuser('m', 'm@example.invalid', 'x')
        self.client.force_login(self.staff)

    def test_game_page_has_pause_next_group_and_fire_grant(self):
        self.start(26)
        html = self.client.get(reverse('ls:master_game', args=[self.game.pk])).content.decode()
        self.assertIn('value="pause"', html)
        self.assertIn('Следующая группа', html)
        self.assertIn('value="fire:grant"', html)
        self.assertIn('value="fire_all"', html)
        self.assertIn('Вызвать группу №', html)
        self.assertIn('Отправить в темноту', html)
        self.assertIn('value="dark_group"', html)
        self.assertIn('name="op" value="dark"', html)

    def test_player_card_shows_dark_calls(self):
        self.start(26)
        services.issue_dark_entry(self.game, [self.player], group_no=None)
        html = self.client.get(reverse('ls:master_player', args=[self.game.pk, self.player.pk])).content.decode()
        self.assertIn('Вызовы в темноту', html)
        self.assertIn('ручная', html)
        self.assertNotIn('В темноту не вызывали.', html)

    def test_finale_phase_buttons_confirmed(self):
        html = self.client.get(reverse('ls:master_finale', args=[self.game.pk])).content.decode()
        self.assertIn("return confirm('Открыть", html)


class AccessFailureWordingTests(UxBase):
    """Ресурс — ошибочные допуски (отказавшая проверка доступа), а не карты сопротивления и не валюта."""
    OLD = ('карты сопротивления', 'карта сопротивления', 'карт сопротивления', 'потратить 1', 'в руке',
           'карта не потрачена', 'карта осталась', 'купить', 'продать')

    def assert_no_cards(self, html, where):
        low = html.lower()
        for word in self.OLD:
            self.assertNotIn(word, low, f'{where}: {word}')

    def test_player_pages_use_access_failures(self):
        self.start(50)
        self.player.cards = 2
        self.player.save()
        cards = self.client.get(reverse('ls:cards')).content.decode()
        self.assertIn('Сбои доступа', cards)
        self.assertIn('Ошибочные допуски', cards)
        self.assertIn('Не сброшено:', cards)
        self.assertIn('Использовать допуск', cards)
        self.assertIn('Сбой контроля доступа', cards)
        post = self.client.get(reverse('ls:post')).content.decode()
        self.assertIn('Не сброшено:', post)
        self.assertIn('>Сбои доступа</a>', post)
        for name in ('ls:post', 'ls:cards', 'ls:codes', 'ls:known', 'ls:help'):
            self.assert_no_cards(self.client.get(reverse(name)).content.decode(), name)

    def test_refusal_result_is_access_failure(self):
        text = (TEMPLATES / 'model_result.html').read_text()
        self.assertIn('Сбой контроля доступа. Допуск не сброшен.', text)
        self.assertNotIn('карт', text.lower())

    def test_star_cards_and_dossier_cards_keep_their_names(self):
        self.start(50)
        html = self.client.get(reverse('ls:help')).content.decode()
        self.assertIn('карточке созвездия', html)

    def test_master_pages_use_access_failures(self):
        self.start(26)
        self.client.force_login(User.objects.create_superuser('m', 'm@example.invalid', 'x'))
        game = self.client.get(reverse('ls:master_game', args=[self.game.pk])).content.decode()
        self.assertIn('<th>Ошибочные допуски</th>', game)
        self.assertIn(f'aria-label="ошибочные допуски {self.player.callsign} +1"', game)
        self.assertNotIn('aria-label="карты', game)
        self.assertNotIn('Карт за отказ', game)
        for url in (reverse('ls:master_game', args=[self.game.pk]),
                    reverse('ls:master_player', args=[self.game.pk, self.player.pk]),
                    reverse('ls:master_help'), reverse('ls:master_finale', args=[self.game.pk])):
            self.assert_no_cards(self.client.get(url).content.decode(), url)


class PhysicalRadioPlayerTests(UxBase):
    """Рация — один физический предмет: запрос за допуск, ожидание мастера, выдача руками. Веб-чата нет."""
    WAIT = 'Поднимите руку. Дождитесь, пока мастер выдаст рацию.'

    def setUp(self):
        super().setUp()
        self.start(30)
        self.player.cards = 1
        self.player.save()

    def header(self, html):
        return html[html.index('<header'):html.index('</header>')]

    def test_no_web_chat_anywhere(self):
        self.client.post(reverse('ls:cards'), {'kind': 'radio'})
        for name in ('ls:post', 'ls:cards', 'ls:codes', 'ls:known', 'ls:help', 'ls:radio'):
            html = self.client.get(reverse(name)).content.decode()
            self.assertNotIn('<textarea', html, name)
            self.assertNotIn('name="text"', html, name)
            self.assertNotIn('>Эфир<', html, name)
            self.assertNotIn('Отправить</button>', html, name)
        radio = (TEMPLATES / 'radio.html').read_text()
        self.assertNotIn('location.reload', radio)
        self.assertNotIn('{% for m in items', radio)

    def test_no_radio_link_without_request(self):
        for name in ('ls:post', 'ls:cards', 'ls:known'):
            html = self.client.get(reverse(name)).content.decode()
            self.assertNotIn(reverse('ls:radio'), html, name)
            self.assertNotIn('Эфир', html, name)

    def test_request_shows_pending_not_received(self):
        self.client.post(reverse('ls:cards'), {'kind': 'radio'})
        self.player.refresh_from_db()
        self.assertEqual(self.player.cards, 0)
        self.player.cards = 1
        self.player.save()
        cards = self.client.get(reverse('ls:cards')).content.decode()
        block = cards[cards.index('id="radio-op"'):]
        block = block[:block.index('</form>')]
        self.assertIn('<button disabled>Запрос отправлен</button>', block)
        self.assertNotIn('Использовать допуск', block)
        for name in ('ls:cards', 'ls:radio', 'ls:post'):
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn(self.WAIT, html, name)
            self.assertNotIn('Рация получена', html, name)
            self.assertNotIn('>Рация у вас<', html, name)
            self.assertIn(f'href="{reverse("ls:radio")}"', self.header(html), name)
        radio = self.client.get(reverse('ls:radio')).content.decode()
        self.assertIn('name="op" value="cancel"', radio)
        self.assertIn('Ошибочный допуск вернётся.', radio)

    def test_issued_has_no_cancel_and_explains_return(self):
        self.client.post(reverse('ls:cards'), {'kind': 'radio'})
        services.issue_radio(self.game, self.player)
        radio = self.client.get(reverse('ls:radio')).content.decode()
        self.assertIn('Рация у вас', radio)
        self.assertNotIn('value="cancel"', radio)
        self.assertNotIn(self.WAIT, radio)
        self.assertIn('следующем фактическом возвращении из темноты', radio)
        self.assertIn('в том числе из текущего ухода', radio)
        self.assertIn('в конце игры', radio)
        cards = self.client.get(reverse('ls:cards')).content.decode()
        self.assertIn('<button disabled>Рация у вас</button>', cards)

    def test_one_physical_voice_channel_rules(self):
        for name in ('ls:help', 'ls:radio'):
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn('Сначала позывной', html, name)
            self.assertIn('Не перекрикивайте голос программы', html, name)
            self.assertIn('рация для него не нужна', html, name)
            low = html.lower()
            for word in ('второго уровня', 'устойчивый канал', 'уровень рации', 'веб-чат', 'текстовый канал'):
                self.assertNotIn(word, low, f'{name}: {word}')

    def test_free_master_request_shows_no_refund(self):
        services.grant_radio_request(self.game, self.player)
        radio = self.client.get(reverse('ls:radio')).content.decode()
        self.assertIn(self.WAIT, radio)
        self.assertIn('отмена допуск не возвращает', radio)

    def test_live_state_reports_only_radio_status(self):
        before = self.client.get(reverse('ls:live_state')).json()
        self.assertEqual((before['radio'], before['radio_id']), ('none', 0))
        self.client.post(reverse('ls:cards'), {'kind': 'radio'})
        pending = self.client.get(reverse('ls:live_state')).json()
        loan = RadioLoan.objects.get(player=self.player)
        self.assertEqual((pending['radio'], pending['radio_id']), ('pending', loan.pk))
        self.assertNotEqual(before['post'], pending['post'])
        services.issue_radio(self.game, self.player)
        issued = self.client.get(reverse('ls:live_state')).json()
        self.assertEqual(issued['radio'], 'issued')
        self.assertNotEqual(pending['post'], issued['post'])
        raw = self.client.get(reverse('ls:live_state')).content.decode()
        self.assertNotIn('text', raw)
        self.assertNotIn('level', raw)

    def test_shared_script_notifies_radio_without_reloading_forms(self):
        html = self.client.get(reverse('ls:cards')).content.decode()
        self.assertIn('s.radio_id', html)
        self.assertIn('Мастер выдал рацию.', html)
        script = html[html.index('var RADIO_TEXT'):]
        script = script[:script.index('function poll')]
        self.assertIn("if (page === 'radio')", script)
        self.assertIn('if (!busy()) { location.reload(); return; }', script)


class PhysicalRadioMasterTests(UxBase):
    def setUp(self):
        super().setUp()
        self.start(30)
        self.others = list(Player.objects.filter(game=self.game).exclude(pk=self.player.pk).order_by('id'))
        self.client.force_login(User.objects.create_superuser('m', 'm@example.invalid', 'x'))
        self.url = reverse('ls:master_game', args=[self.game.pk])

    def page(self):
        return self.client.get(self.url).content.decode()

    def test_queue_has_clear_buttons(self):
        services.grant_radio_request(self.game, self.player)
        html = self.page()
        queue = html[html.index('id="radio"'):]
        queue = queue[:queue.index('</table>')]
        self.assertIn(self.player.callsign, queue)
        self.assertIn('ждёт выдачи', queue)
        self.assertIn('value="radio_issue">Выдана</button>', queue)
        self.assertIn('value="radio_cancel">Отменить запрос</button>', queue)
        self.assertIn('бесплатно', queue)
        services.issue_radio(self.game, self.player)
        queue = self.page()
        queue = queue[queue.index('id="radio"'):]
        queue = queue[:queue.index('</table>')]
        self.assertIn('value="radio_return">Возвращена</button>', queue)
        self.assertNotIn('radio_issue', queue)

    def test_group_return_highlights_radios_to_collect(self):
        services.grant_radio_request(self.game, self.player)
        services.issue_radio(self.game, self.player)
        entry = services.issue_dark_entry(self.game, [self.player, self.others[0]])
        html = self.page()
        row = html[html.index(f'id="dark-{entry.pk}"'):]
        row = row[:row.index('</tr>')]
        self.assertIn('class="away', row)
        self.assertIn(f'<span class="collect">{self.player.callsign}</span>', row)
        self.assertNotIn(f'<span class="collect">{self.others[0].callsign}</span>', row)
        self.assertIn(f'name="entry" value="{entry.pk}"', row)
        self.assertIn('Группа вернулась, рации собраны', row)
        self.client.post(reverse('ls:master_action', args=[self.game.pk]), {'op': 'dark_return', 'entry': entry.pk})
        row = self.page()
        row = row[row.index(f'id="dark-{entry.pk}"'):]
        row = row[:row.index('</tr>')]
        self.assertIn('вернулась', row)
        self.assertNotIn('dark_return', row)
        self.assertNotIn('class="collect"', row)

    def test_free_grant_all_is_request_only(self):
        html = self.page()
        self.assertIn('value="radio_grant_all"', html)
        self.assertIn('Это только очередь', html)
        self.client.post(reverse('ls:master_action', args=[self.game.pk]), {'op': 'radio_grant_all'})
        self.assertFalse(RadioLoan.objects.filter(player__game=self.game, status='issued').exists())
        html = self.page()
        queue = html[html.index('id="radio"'):]
        queue = queue[:queue.index('</table>')]
        self.assertNotIn('Возвращена', queue)
        self.assertEqual(queue.count('value="radio_issue"'), self.game.players.count())

    def test_finale_desk_has_no_channel_levels(self):
        html = self.client.get(reverse('ls:master_finale', args=[self.game.pk])).content.decode()
        self.assertNotIn('grant_channel', html)
        self.assertNotIn('Устойчивый канал', html)
        self.assertIn('value="radio_grant_all"', html)
        self.assertIn('говорить вслух можно всем', html)
        services.grant_radio_request(self.game, self.player)
        html = self.client.get(reverse('ls:master_finale', args=[self.game.pk])).content.decode()
        self.assertIn('ждёт выдачи', html)

    def test_master_help_describes_physical_radio(self):
        html = self.client.get(reverse('ls:master_help')).content.decode()
        self.assertIn('5. Физические рации', html)
        self.assertIn('Веб-чата нет', html)
        self.assertNotIn('второго уровня', html)
        self.assertNotIn('рация ±1', html)

    def test_finale_choice_open_without_radio(self):
        self.start(118)
        services.finale_transition(self.game, 'closed', 'open')
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        html = self.client.get(reverse('ls:finale')).content.decode()
        self.assertIn('Сохранить выбор', html)
        self.assertIn('Говорить вслух можно всем', html)
