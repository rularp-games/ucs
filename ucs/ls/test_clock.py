"""Мастерская пауза часов: остановка, возобновление без потерь, заморозка действий игрока."""

from __future__ import annotations

import time
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from . import engine, services
from .loader import get_content
from .models import FinaleClaim, FinaleEvent, FragmentDelivery, Game, Player, RadioMessage, TaskAttempt


def new_game(code: str = 'CLOCK', started_minutes_ago: float | None = 10) -> Game:
    game = services.create_game('Часы', code, 'game', 1)
    if started_minutes_ago is not None:
        game.started_at = timezone.now() - timedelta(minutes=started_minutes_ago)
        game.save()
    return game


def fresh(game: Game) -> Game:
    return Game.objects.get(pk=game.pk)


class ClockServiceTests(TestCase):
    def setUp(self):
        self.t0 = timezone.now().replace(microsecond=123456)
        self.game = new_game(started_minutes_ago=None)

    def test_before_start_no_pause_and_no_minutes(self):
        outcome = services.pause_game(self.game, now=self.t0)
        self.assertEqual(outcome.level, services.LEVEL_BAD)
        game = fresh(self.game)
        self.assertIsNone(game.paused_at)
        self.assertFalse(game.is_paused)
        self.assertIsNone(game.game_minutes(self.t0))

    def test_freeze_and_resume_to_the_microsecond(self):
        services.start_game(self.game, now=self.t0)
        services.pause_game(self.game, now=self.t0 + timedelta(minutes=10, seconds=7, microseconds=5))
        game = fresh(self.game)
        self.assertTrue(game.is_paused)
        frozen = game.game_minutes(self.t0 + timedelta(minutes=10, seconds=7, microseconds=5))
        for later in (timedelta(minutes=11), timedelta(hours=2)):
            self.assertEqual(game.game_minutes(self.t0 + later), frozen)
        resume_at = self.t0 + timedelta(minutes=47, seconds=31, microseconds=999)
        services.resume_game(self.game, now=resume_at)
        game = fresh(self.game)
        self.assertFalse(game.is_paused)
        self.assertEqual(game.game_minutes(resume_at), frozen)
        self.assertAlmostEqual(game.game_minutes(resume_at + timedelta(seconds=90)) - frozen, 1.5, places=9)

    def test_repeated_requests_change_nothing(self):
        services.start_game(self.game, now=self.t0)
        self.assertEqual(services.start_game(self.game, now=self.t0 + timedelta(minutes=1)).level,
                         services.LEVEL_WARN)
        self.assertEqual(fresh(self.game).started_at, self.t0)
        paused = self.t0 + timedelta(minutes=5)
        self.assertEqual(services.pause_game(self.game, now=paused).level, services.LEVEL_OK)
        self.assertEqual(services.pause_game(self.game, now=paused + timedelta(minutes=3)).level,
                         services.LEVEL_WARN)
        self.assertEqual(fresh(self.game).paused_at, paused)
        resumed = paused + timedelta(minutes=4)
        self.assertEqual(services.resume_game(self.game, now=resumed).level, services.LEVEL_OK)
        started = fresh(self.game).started_at
        self.assertEqual(started, self.t0 + timedelta(minutes=4))
        self.assertEqual(services.resume_game(self.game, now=resumed + timedelta(minutes=1)).level,
                         services.LEVEL_WARN)
        self.assertEqual(fresh(self.game).started_at, started)

    def test_manual_offset_while_paused_is_kept(self):
        services.start_game(self.game, now=self.t0)
        paused = self.t0 + timedelta(minutes=20)
        services.pause_game(self.game, now=paused)
        services.shift_clock(self.game, 300, now=paused + timedelta(minutes=1))
        game = fresh(self.game)
        self.assertAlmostEqual(game.game_minutes(paused + timedelta(minutes=2)), 25.0, places=9)
        resumed = paused + timedelta(minutes=9)
        services.resume_game(self.game, now=resumed)
        game = fresh(self.game)
        self.assertEqual(game.clock_offset_seconds, 300)
        self.assertAlmostEqual(game.game_minutes(resumed), 25.0, places=9)
        self.assertAlmostEqual(game.game_minutes(resumed + timedelta(minutes=1)), 26.0, places=9)

    def test_events_are_logged(self):
        services.start_game(self.game, now=self.t0)
        services.pause_game(self.game, now=self.t0 + timedelta(minutes=1))
        services.shift_clock(self.game, -60, now=self.t0 + timedelta(minutes=2))
        services.resume_game(self.game, now=self.t0 + timedelta(minutes=3))
        texts = list(FinaleEvent.objects.filter(game=self.game).values_list('text', flat=True))
        self.assertTrue(any('старт' in t for t in texts))
        self.assertTrue(any('пауза' in t for t in texts))
        self.assertTrue(any('сдвиг часов -60' in t for t in texts))
        self.assertTrue(any('возобновление после 120 с' in t for t in texts))

    def test_dark_call_is_real_time(self):
        """Вызов в темноту отмечен реальным временем: пауза его не сдвигает, окно вызова идёт по реальным часам."""
        services.start_game(self.game, now=self.t0)
        player = self.game.players.first()
        window = get_content(self.game.content_name).schedule.dark_window
        entry = services.issue_dark_entry(self.game, [player], now=self.t0)
        services.pause_game(self.game, now=self.t0 + timedelta(minutes=1))
        entry.refresh_from_db()
        self.assertEqual(entry.created_at, self.t0)
        self.assertEqual(services.active_dark_entry(player, self.t0 + timedelta(minutes=window - 0.5)), entry)
        services.resume_game(self.game, now=self.t0 + timedelta(minutes=30))
        entry.refresh_from_db()
        self.assertEqual(entry.created_at, self.t0)
        self.assertIsNone(services.active_dark_entry(player, self.t0 + timedelta(minutes=window)))
        self.assertIsNone(services.active_dark_entry(player, self.t0 + timedelta(minutes=30)))


class TaskTimeAcrossPauseTests(TestCase):
    """Выданные задачи не теряют время из-за технической паузы: `issued_at` сдвигается при возобновлении."""

    def setUp(self):
        self.game = new_game(started_minutes_ago=100)          # «Готовность»: у «Опознания» есть таймер
        self.other = new_game('OTHER', started_minutes_ago=100)
        self.player = self.game.players.get(callsign='Семь-Три')
        self.player.fire_granted = True
        self.player.save()

    def fire_task(self, issued_at: float) -> dict:
        task = engine.gen_fire(4242, 0, 3)
        task.update({'level': 0, 'stage': 3, 'issued_at': issued_at})
        self.assertEqual(task['time_limit'], 60)
        return task

    def test_fire_timer_survives_technical_pause(self):
        pause = 600
        issued = time.time() - pause - 20                     # выдана за 20 с до паузы длиной 10 минут
        task = self.fire_task(issued)
        self.assertTrue(engine.fire_time_over(task, time.time() - issued))  # без сдвига время бы вышло
        self.player.tasks = {'fire': task, 'nav': {'level': 0, 'issued_at': issued}, 'broken': 'x'}
        self.player.save()
        other = self.other.players.get(callsign='Семь-Три')
        other.tasks = {'fire': self.fire_task(issued)}
        other.save()

        services.pause_game(self.game, now=timezone.now() - timedelta(seconds=pause))
        services.resume_game(self.game)

        self.player.refresh_from_db()
        for param in ('fire', 'nav'):
            self.assertAlmostEqual(self.player.tasks[param]['issued_at'], issued + pause, delta=2)
        self.assertEqual(self.player.tasks['broken'], 'x')
        other.refresh_from_db()
        self.assertEqual(other.tasks['fire']['issued_at'], issued)

        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        self.client.post(reverse('ls:model', args=['fire']), {'answer': engine.fire_expected(task)})
        attempt = TaskAttempt.objects.filter(player=self.player, param='fire').latest('id')
        self.assertTrue(attempt.success)
        self.assertNotIn('timeout', attempt.summary)

    def test_repeat_resume_does_not_shift_twice(self):
        issued = time.time() - 30
        self.player.tasks = {'fire': self.fire_task(issued)}
        self.player.save()
        services.pause_game(self.game, now=timezone.now() - timedelta(seconds=100))
        services.resume_game(self.game)
        services.resume_game(self.game)
        self.player.refresh_from_db()
        self.assertAlmostEqual(self.player.tasks['fire']['issued_at'], issued + 100, delta=2)


class PausedRadioTests(TestCase):
    def setUp(self):
        self.game = new_game()
        self.player = self.game.players.get(callsign='Семь-Три')
        self.player.cards = 1
        self.player.save()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})

    def test_radio_request_and_cancel_frozen_while_paused(self):
        self.assertTrue(services.buy(self.player, 'radio').ok)
        services.pause_game(self.game)
        self.client.post(reverse('ls:radio'), {'op': 'cancel'})
        self.client.post(reverse('ls:radio'), {'text': 'приём'})
        self.player.refresh_from_db()
        self.assertEqual((self.player.cards, self.player.radio_loans.get().status), (0, 'pending'))
        self.assertFalse(RadioMessage.objects.exists())
        self.assertEqual(self.client.get(reverse('ls:radio')).status_code, 200)
        services.resume_game(self.game)
        self.client.post(reverse('ls:radio'), {'op': 'cancel'})
        self.client.post(reverse('ls:radio'), {'text': 'приём'})
        self.player.refresh_from_db()
        self.assertEqual((self.player.cards, self.player.radio_loans.get().status), (1, 'cancelled'))
        self.assertFalse(RadioMessage.objects.exists())

    def test_master_radio_buttons_work_while_paused(self):
        self.assertTrue(services.buy(self.player, 'radio').ok)
        services.pause_game(self.game)
        self.assertTrue(services.issue_radio(self.game, self.player).ok)
        self.assertTrue(services.return_radio(self.game, self.player).ok)
        self.assertEqual(self.player.radio_loans.get().status, 'returned')


class PausedPlayerTests(TestCase):
    def setUp(self):
        self.game = new_game()
        self.player = self.game.players.get(callsign='Семь-Три')
        self.player.sync_nav = 50
        self.player.cards = 2
        self.player.save()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        services.pause_game(self.game)

    def test_no_sync_or_income_while_paused(self):
        self.assertIsNone(services.record_attempt(self.player, 'nav', True))
        self.assertIsNone(services.apply_deviation(self.player, 'nav'))
        self.assertEqual(services.buy(self.player, 'radio'), services.PAUSED)
        self.assertEqual(services.redeem_codes(self.player, '6060'), [services.PAUSED])
        self.player.refresh_from_db()
        self.assertEqual((self.player.sync_nav, self.player.cards, self.player.radio_level), (50, 2, 0))
        self.assertFalse(self.player.radio_loans.exists())
        self.assertFalse(TaskAttempt.objects.filter(player=self.player).exists())
        self.assertFalse(self.player.archive_opens.exists())

    def test_model_views_issue_nothing(self):
        url = reverse('ls:model', args=['nav'])
        self.assertRedirects(self.client.get(url), reverse('ls:post'), fetch_redirect_response=False)
        self.client.post(url, {'action': 'refuse'})
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 50)
        self.assertEqual(self.player.tasks, {})

    def test_reading_pages_stay_open(self):
        for name in ('ls:post', 'ls:known', 'ls:help'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_after_resume_actions_work_again(self):
        services.resume_game(self.game)
        self.assertIs(services.record_attempt(self.player, 'move', True), False)
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_move, 25)


class PausedFragmentTests(TestCase):
    def test_no_new_fragments_while_paused_and_none_lost_after(self):
        game = new_game(started_minutes_ago=0)
        player = game.players.get(callsign='Семь-Три')
        services.sync_fragments(player)
        before = FragmentDelivery.objects.filter(player=player).count()
        services.pause_game(game)
        services.shift_clock(game, 120 * 60)  # на паузе часы показывают 120-ю минуту: всё личное открыто
        services.issue_dark_entry(game, [player], now=timezone.now() - timedelta(minutes=30))
        player = Player.objects.select_related('game').get(pk=player.pk)
        self.assertEqual(services.sync_fragments(player), 0)
        self.assertEqual(FragmentDelivery.objects.filter(player=player).count(), before)
        services.resume_game(game)
        player = Player.objects.select_related('game').get(pk=player.pk)
        self.assertGreater(services.sync_fragments(player), 0)
        triggers = set(FragmentDelivery.objects.filter(player=player).values_list('trigger', flat=True))
        self.assertIn('own:arrival', triggers)
        self.assertTrue(any(t.startswith('dark:') for t in triggers), triggers)


class PausedFinaleTests(TestCase):
    def setUp(self):
        self.game = new_game()
        self.player = self.game.players.get(callsign='Семь-Три')

    def rev(self) -> tuple[str, str]:
        fin = services.finale_of(self.game)
        return fin.phase, str(fin.revision)

    def test_finale_accepts_nothing_while_paused(self):
        services.finale_transition(self.game, 'closed', 'open')
        services.finale_declare(self.player, 'station', None, *self.rev())
        services.pause_game(self.game)
        self.assertEqual(services.finale_declare(self.player, 'refuse', None, *self.rev()), services.PAUSED)
        self.assertEqual(FinaleClaim.objects.get(player=self.player).action, 'station')
        services.resume_game(self.game)
        services.finale_transition(self.game, 'open', 'locked')
        services.pause_game(self.game)
        self.assertEqual(services.finale_confirm(self.player, 'station:', *self.rev()), services.PAUSED)
        self.assertIsNone(FinaleClaim.objects.get(player=self.player).confirmed_at)
        services.resume_game(self.game)
        self.assertEqual(services.finale_confirm(self.player, 'station:', *self.rev()).level, services.LEVEL_OK)
        services.pause_game(self.game)
        self.assertEqual(services.finale_revoke(self.player, *self.rev()), services.PAUSED)
        self.assertIsNotNone(FinaleClaim.objects.get(player=self.player).confirmed_at)
        self.assertEqual(services.resume_game(self.game).level, services.LEVEL_OK)


class MasterPauseViewTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)
        self.game = new_game()
        self.other = new_game('OTHER')
        self.url = reverse('ls:master_action', args=[self.game.pk])

    def test_pause_and_resume_buttons(self):
        self.client.force_login(self.staff)
        self.client.post(self.url, {'op': 'pause'})
        game = fresh(self.game)
        self.assertTrue(game.is_paused)
        paused_at = game.paused_at
        self.client.post(self.url, {'op': 'pause'})
        self.assertEqual(fresh(self.game).paused_at, paused_at)
        self.assertFalse(fresh(self.other).is_paused)
        self.client.post(self.url, {'op': 'clock', 'delta': '60'})
        self.assertEqual(fresh(self.game).clock_offset_seconds, 60)
        self.client.post(self.url, {'op': 'resume'})
        self.assertFalse(fresh(self.game).is_paused)

    def test_pause_before_start_refused(self):
        game = new_game('LATE', started_minutes_ago=None)
        self.client.force_login(self.staff)
        self.client.post(reverse('ls:master_action', args=[game.pk]), {'op': 'pause'})
        self.assertIsNone(fresh(game).paused_at)

    def test_non_staff_cannot_pause(self):
        user = get_user_model().objects.create_user('player', password='x')
        self.client.force_login(user)
        response = self.client.post(self.url, {'op': 'pause'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response['Location'])
        self.assertFalse(fresh(self.game).is_paused)

    def test_csrf_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(self.url, {'op': 'pause'}).status_code, 403)
        self.assertFalse(fresh(self.game).is_paused)

    def test_resume_possible_with_finale_open(self):
        self.client.force_login(self.staff)
        self.client.post(self.url, {'op': 'pause'})
        services.finale_transition(self.game, 'closed', 'open')
        self.client.post(self.url, {'op': 'resume'})
        self.assertFalse(fresh(self.game).is_paused)
