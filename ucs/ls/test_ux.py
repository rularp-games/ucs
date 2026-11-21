"""Тесты интерфейса поста: шаблоны, лёгкое состояние для опроса, справки. Отдельно от tests.py."""

import re
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import FinaleClaim, Player

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
COMMA_NUMBER = re.compile(r'(?:\b(?:cx|cy|x|y|x1|y1|x2|y2|r|width|height)="|viewBox="[^"]*?)-?\d+,\d')


class UxBase(TestCase):
    def setUp(self):
        self.game = services.create_game('UX', 'ux-test', 'game', 3)
        self.player = Player.objects.filter(game=self.game).order_by('id').first()
        self.client.post(reverse('ls:login'), {'code': 'ux-test', 'callsign': self.player.callsign})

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
        services.issue_tokens(self.game, [self.player])
        data = self.client.get(reverse('ls:live_state')).json()
        self.assertEqual(set(data), {'started', 'paused', 'phase', 'revision', 'unseen', 'has_tokens', 'tokens', 'post'})
        self.assertTrue(data['has_tokens'])
        raw = self.client.get(reverse('ls:live_state')).content.decode()
        for token in services.active_tokens(self.player):
            self.assertNotIn(token.code, raw)
        self.assertNotIn(self.player.callsign, raw)

    def test_token_marker_changes_on_new_issue(self):
        self.start()
        services.issue_tokens(self.game, [self.player])
        first = self.client.get(reverse('ls:live_state')).json()['tokens']
        services.issue_tokens(self.game, [self.player])
        second = self.client.get(reverse('ls:live_state')).json()['tokens']
        self.assertNotEqual(first, second)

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

    def test_finale_phase_buttons_confirmed(self):
        html = self.client.get(reverse('ls:master_finale', args=[self.game.pk])).content.decode()
        self.assertIn("return confirm('Открыть", html)
