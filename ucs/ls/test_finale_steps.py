"""Финал по шагам: справка → боевая задача → потеря соединения → выбор → фиксация → исход.

Что видит игрок на каждом шаге (экран и журнал «Состояние систем»), защита переходов (только на один
шаг, устаревший шаг, повтор, не мастер), откат только до фиксации, пульт мастера.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import FinaleClaim, FinaleEvent
from .tests import FIVE, finale_to, login, main_html, player_by

STEPS = ('closed', 'brief', 'task', 'lost', 'open', 'locked', 'resolved')


class FinaleStepServiceTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Финал', 'FIN', 'game', FIVE, seed=1)
        self.game.started_at = timezone.now() - timedelta(minutes=117)
        self.game.save()
        self.a = player_by(self.game, 'Семь-Три')

    def phase(self):
        return services.finale_phase(self.game)

    def test_forward_one_step_at_a_time(self):
        for frm, to in zip(STEPS, STEPS[1:]):
            for skip in STEPS[STEPS.index(to) + 1:]:
                self.assertEqual(services.finale_transition(self.game, frm, skip).level, 'bad', (frm, skip))
            self.assertTrue(services.finale_transition(self.game, frm, to).ok, (frm, to))
            self.assertEqual(self.phase(), to)
        self.assertIsNone(services.next_step('resolved'))

    def test_stale_and_repeated_press_change_nothing(self):
        self.assertTrue(services.finale_transition(self.game, 'closed', 'brief').ok)
        revision = services.finale_of(self.game).revision
        again = services.finale_transition(self.game, 'closed', 'brief')
        self.assertEqual(again.level, 'warn')
        self.assertEqual(services.finale_of(self.game).revision, revision)
        finale_to(self.game, 'locked')
        self.assertTrue(services.finale_transition(self.game, 'locked', 'resolved').ok)
        result = services.finale_of(self.game).result
        self.assertEqual(services.finale_transition(self.game, 'locked', 'resolved').level, 'warn')
        self.assertEqual(services.finale_of(self.game).result, result)                  # второго залпа нет

    def test_back_only_before_fixation(self):
        finale_to(self.game, 'open')
        FinaleClaim.objects.create(player=self.a, action='turn')
        for frm in ('open', 'lost', 'task', 'brief'):
            back = services.previous_step(frm)
            self.assertTrue(services.finale_transition(self.game, frm, back).ok, frm)
        self.assertEqual(self.phase(), 'closed')
        self.assertTrue(FinaleClaim.objects.filter(player=self.a).exists())             # выбор не тронут
        finale_to(self.game, 'locked')
        self.assertIsNone(services.previous_step('locked'))
        self.assertEqual(services.finale_transition(self.game, 'locked', 'open').level, 'bad')
        finale_to(self.game, 'resolved')
        self.assertEqual(services.finale_transition(self.game, 'resolved', 'locked').level, 'bad')

    def test_works_close_from_first_step_and_evade_snapshot(self):
        self.a.sync_move = self.a.sync_energy = 50
        self.a.save()
        services.finale_transition(self.game, 'closed', 'brief')
        self.assertEqual(services.actions_closed(self.game), services.MANUAL)
        self.a.sync_move = 0
        self.a.save()
        self.assertTrue(services.evade_ok(self.a))                    # снимок на начало финала
        self.assertEqual(services.finale_declare(self.a, 'turn', '', 'brief', 1).level, 'warn')

    def test_systems_log_per_step(self):
        expect = {
            'brief': {'link': 'есть', 'channel': 'закрыт', 'task': 'ожидается', 'iff': 'норма'},
            'task': {'link': 'есть', 'task': 'получена: объект 417, станция, L4'},
            'lost': {'link': 'потеряна', 'channel': 'открыт', 'iff': 'ошибка: ограничитель недоступен'},
            'open': {'choice': 'открыт · выбор не сделан', 'channel': 'открыт'},
            'locked': {'choice': 'зафиксирован: выбора нет', 'confirm': 'не требуется'},
            'resolved': {'link': 'восстановлена', 'task': 'не выполнена', 'iff': 'восстановлено'},
        }
        for step in STEPS[1:]:
            finale_to(self.game, step)
            rows = {r['key']: r for r in services.finale_systems(services.finale_of(self.game))}
            self.assertEqual(list(rows), ['link', 'channel', 'task', 'iff', 'choice', 'confirm'])
            for key, status in expect[step].items():
                self.assertEqual(rows[key]['status'], status, (step, key))

    def test_systems_show_own_choice_and_confirmation(self):
        finale_to(self.game, 'open')
        services.finale_declare(self.a, 'station', '', 'open', services.finale_of(self.game).revision)
        claim = FinaleClaim.objects.get(player=self.a)
        rows = {r['key']: r['status'] for r in services.finale_systems(services.finale_of(self.game), claim)}
        self.assertEqual(rows['choice'], 'открыт · сохранено: Пуск по станции')
        finale_to(self.game, 'locked')
        fin = services.finale_of(self.game)
        rows = {r['key']: r['status'] for r in services.finale_systems(fin, claim)}
        self.assertTrue(rows['confirm'].startswith('ожидает'))
        services.finale_confirm(self.a, services.claim_key(claim), 'locked', fin.revision)
        claim.refresh_from_db()
        rows = {r['key']: r['status'] for r in services.finale_systems(fin, claim)}
        self.assertEqual(rows['confirm'], 'подтверждено')


class FinaleStepPagesTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Финал', 'FIN', 'game', FIVE, seed=1)
        self.game.started_at = timezone.now() - timedelta(minutes=117)
        self.game.save()
        self.a = player_by(self.game, 'Семь-Три')
        self.b = player_by(self.game, 'Два-Два')
        login(self.client, self.game, self.a)
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)
        self.master = self.client_class()
        self.master.force_login(self.staff)
        self.murl = reverse('ls:master_finale', args=[self.game.pk])

    def screen(self):
        return main_html(self.client.get(reverse('ls:finale')))

    def visible(self, html, marker):
        """Блок с `marker` в разметке и не скрыт (`hidden`)."""
        start = html.index(marker)
        tag = html[html.rindex('<', 0, start):html.index('>', start)]
        return ' hidden' not in tag

    def test_what_player_sees_on_each_step(self):
        self.assertRedirects(self.client.get(reverse('ls:finale')), reverse('ls:post'))
        finale_to(self.game, 'brief')
        self.assertRedirects(self.client.get(reverse('ls:post')), reverse('ls:finale'))
        html = self.screen()
        self.assertIn('Состояние систем', html)
        self.assertTrue(self.visible(html, 'data-step="brief"'))
        self.assertIn('Режим ручного управления временный.', html)
        self.assertFalse(self.visible(html, 'data-step="task lost open"'))
        self.assertNotIn('name="action"', html)

        finale_to(self.game, 'task')
        html = self.screen()
        self.assertTrue(self.visible(html, 'data-step="task lost open"'))
        for line in ('объект четыре-один-семь', 'Позиция L4', 'Транспондер отсутствует', 'Тепловые сигнатуры',
                     'Приказ: поражение', 'Пуск по личному подтверждению'):
            self.assertIn(line, html)
        self.assertFalse(self.visible(html, 'class="panel channel"'))

        finale_to(self.game, 'lost')
        html = self.screen()
        self.assertIn('Потеряно соединение со спутниками. Всем.', html)
        self.assertIn('Ошибка опознания «свой–чужой»', html)
        self.assertTrue(self.visible(html, 'class="panel channel"'))
        self.assertIn('Ошибка системы связи. Ограничитель связи между экипажами не функционирует.', html)
        self.assertTrue(self.visible(html, 'data-step="task lost open"'))                      # задача остаётся на экране
        self.assertNotIn('name="action"', html)

        finale_to(self.game, 'open')
        html = self.screen()
        self.assertIn('Сохранить выбор', html)
        self.assertTrue(self.visible(html, 'class="panel channel"'))
        self.assertTrue(self.visible(html, 'data-step="task lost open"'))
        for action in ('station', 'self', 'board', 'turn', 'refuse'):
            self.assertIn(f'value="{action}"', html)

        fin = services.finale_of(self.game)
        self.client.post(reverse('ls:finale'), {'op': 'declare', 'action': 'turn', 'phase': 'open',
                                                'revision': fin.revision})
        finale_to(self.game, 'locked')
        html = self.screen()
        self.assertIn('Выбор зафиксирован', html)
        self.assertIn('name="sure" value="yes" required', html)
        self.assertFalse(self.visible(html, 'data-step="task lost open"'))   # после фиксации задачи нет

        finale_to(self.game, 'resolved')
        html = self.screen()
        self.assertIn('Восстановлено соединение со спутниками.', html)
        self.assertIn('Ваш позывной назван.', html)
        self.assertFalse(self.visible(html, 'class="panel channel"'))

    def test_state_json_carries_systems_without_other_claims(self):
        finale_to(self.game, 'open')
        other = self.client_class()
        login(other, self.game, self.b)
        fin = services.finale_of(self.game)
        other.post(reverse('ls:finale'), {'op': 'declare', 'action': 'board', 'target': self.a.pk,
                                          'phase': 'open', 'revision': fin.revision})
        state = self.client.get(reverse('ls:finale_state')).json()
        self.assertEqual(state['phase'], 'open')
        keys = [r['key'] for r in state['systems']]
        self.assertEqual(keys, ['link', 'channel', 'task', 'iff', 'choice', 'confirm'])
        self.assertNotIn('Пуск по борту', str(state))
        self.assertNotIn(self.b.callsign, str(state))

    def test_screen_script_switches_pre_choice_steps_without_reload(self):
        finale_to(self.game, 'brief')
        html = self.client.get(reverse('ls:finale')).content.decode()
        script = html[html.index('var PRE ='):]
        self.assertIn("['brief', 'task', 'lost']", script)
        self.assertIn('systems(s.systems)', script)
        self.assertIn('location.reload()', script)

    def test_master_panel_steps_next_back_and_readiness(self):
        html = self.master.get(self.murl).content.decode()
        self.assertIn('Сейчас: не начат', html)
        self.assertIn('Дальше: техническая справка', html)
        self.assertIn('Что увидят игроки:', html)
        self.assertNotIn('Назад:', html)
        for step in STEPS[1:5]:
            fin = services.finale_of(self.game)
            self.master.post(self.murl, {'op': services.next_step(fin.phase), 'expect': fin.phase})
            self.assertEqual(services.finale_phase(self.game), step)
            html = self.master.get(self.murl).content.decode()
            self.assertIn(f'Назад: {services.step_title(services.previous_step(step))}', html)
        fin = services.finale_of(self.game)
        self.client.post(reverse('ls:finale'), {'op': 'declare', 'action': 'station', 'phase': 'open',
                                                'revision': fin.revision})
        html = self.master.get(self.murl).content.decode()
        self.assertIn('Выбор сохранили <b>1</b> из 5', html)
        self.master.post(self.murl, {'op': 'locked', 'expect': 'open'})
        html = self.master.get(self.murl).content.decode()
        self.assertNotIn('Назад:', html)
        self.assertIn('Подтвердили <b>0</b> из 1', html)
        self.assertIn('Дальше: исход', html)
        # Устаревшая кнопка (второй мастер, двойное нажатие) ничего не меняет.
        response = self.master.post(self.murl, {'op': 'locked', 'expect': 'open'}, follow=True)
        self.assertContains(response, 'Ничего не изменено')
        self.assertEqual(services.finale_phase(self.game), 'locked')
        self.assertTrue(FinaleEvent.objects.filter(game=self.game, text__contains='выбор открыт').exists())

    def test_players_cannot_drive_steps(self):
        response = self.client.post(self.murl, {'op': 'brief', 'expect': 'closed'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/admin/login/'))
        self.assertEqual(services.finale_phase(self.game), 'closed')
