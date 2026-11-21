"""Скрытая страховка от застревания: три ошибки одной ветки, а не три отправки формы."""

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from . import engine, services
from .models import Player
from .test_ux import UxBase


class CalibrationAssistTests(UxBase):
    def setUp(self):
        super().setUp()
        self.start()

    def fail(self, param='nav', stage=1, **kwargs):
        return services.record_attempt(self.player, param, False, stage, **kwargs)

    def value(self, param='nav'):
        self.player.refresh_from_db()
        return self.player.get_sync(param)

    def test_third_failure_advances_each_branch_and_keeps_failure_in_log(self):
        for param in engine.PARAMS:
            with self.subTest(param=param):
                self.fail(param)
                self.fail(param)
                self.assertEqual(self.value(param), 0)
                self.fail(param)
                self.assertEqual(self.value(param), 25)
                last = self.player.attempts.filter(param=param).first()
                self.assertFalse(last.success)
                self.assertTrue(last.summary['calibration_assist'])
                self.assertEqual(services.pause_seconds(self.player, param), 0)
        self.assertEqual(self.player.cards, 0)
        self.assertFalse(self.player.fragments.exists())

    def test_restarts_after_assist_without_carrying_old_failures(self):
        for expected in (0, 0, 25, 25, 25, 50):
            self.fail()
            self.assertEqual(self.value(), expected)

    def test_success_and_refusal_reset_the_streak(self):
        self.fail()
        self.fail()
        services.record_attempt(self.player, 'nav', True)
        self.fail()
        self.fail()
        self.assertEqual(self.value(), 25)
        services.apply_deviation(self.player, 'nav')
        self.fail()
        self.fail()
        self.assertEqual(self.value(), 0)
        self.fail()
        self.assertEqual(self.value(), 25)

    def test_branches_are_independent(self):
        for _ in range(2):
            self.fail('nav')
            self.fail('energy')
        self.fail('nav')
        self.assertEqual(self.value('nav'), 25)
        self.assertEqual(self.value('energy'), 0)

    def test_players_are_independent(self):
        other = self.game.players.exclude(pk=self.player.pk).first()
        self.fail()
        services.record_attempt(other, 'nav', False)
        services.record_attempt(other, 'nav', False)
        self.fail()
        self.assertEqual(self.value(), 0)

    def test_cap_and_new_stage(self):
        self.player.sync_nav = 50
        self.player.save(update_fields=['sync_nav'])
        for _ in range(5):
            self.fail()
        self.assertEqual(self.value(), 50)
        self.assertFalse(self.player.attempts.filter(summary__calibration_assist=True).exists())
        self.fail(stage=2)
        self.fail(stage=2)
        self.assertEqual(self.value(), 50)
        self.fail(stage=2)
        self.assertEqual(self.value(), 75)

    def test_never_exceeds_100_or_reduces_manually_raised_level(self):
        self.player.sync_nav = 75
        self.player.save(update_fields=['sync_nav'])
        for _ in range(3):
            self.fail(stage=1)
        self.assertEqual(self.value(), 75)
        for _ in range(6):
            self.fail(stage=3)
        self.assertEqual(self.value(), 100)

    def test_bad_submissions_do_not_count_or_erase_real_failures(self):
        for _ in range(3):
            self.fail(summary={'technical_error': True})
        self.assertEqual(self.value(), 0)
        self.fail()
        self.fail()
        self.fail(summary={'technical_error': True})
        self.assertEqual(self.value(), 0)
        self.fail()
        self.assertEqual(self.value(), 25)

    def test_stale_player_instances_use_persisted_level(self):
        stale = Player.objects.get(pk=self.player.pk)
        self.fail()
        self.fail()
        self.fail()
        services.record_attempt(stale, 'nav', False)
        self.assertEqual(self.value(), 25)
        self.assertEqual(self.player.attempts.first().level, 25)

    def test_pause_and_prestart_do_not_record_or_advance(self):
        self.fail()
        self.fail()
        services.pause_game(self.game)
        self.assertIsNone(self.fail())
        self.assertEqual(self.value(), 0)
        self.assertEqual(self.player.attempts.count(), 2)
        self.game.started_at = self.game.paused_at = None
        self.game.save(update_fields=['started_at', 'paused_at'])
        self.assertIsNone(self.fail())

    def test_three_submitted_failures_show_calibration_not_success(self):
        url = reverse('ls:model', args=['nav'])
        for _ in range(3):
            self.client.get(url)
            self.player.refresh_from_db()
            task = self.player.tasks['nav']
            wrong = 'A1' if engine.nav_expected(task) != ['A1'] else 'A2'
            response = self.client.post(url, {'answer': wrong})
            self.player.attempts.update(created_at=timezone.now() - timedelta(seconds=31))
        self.assertEqual(self.value(), 25)
        self.assertEqual(response.context['kind'], 'calibration')
        self.assertContains(response, 'Калибровка скорректирована')
        self.assertNotContains(response, 'автокалибровка после трёх')
        self.assertEqual(response.context['pause'], 0)
        count = self.player.attempts.count()
        self.client.post(url, {'answer': wrong})
        self.assertEqual(self.player.attempts.count(), count)

    def test_empty_submissions_never_advance(self):
        url = reverse('ls:model', args=['energy'])
        for _ in range(3):
            self.client.get(url)
            self.client.post(url, {})
            self.player.attempts.update(created_at=timezone.now() - timedelta(seconds=31))
        self.assertEqual(self.value('energy'), 0)
        self.assertEqual(self.player.attempts.filter(summary__technical_error=True).count(), 3)

    def test_usable_submissions_across_all_six_models(self):
        tasks = {
            'nav': engine.gen_nav(1, 0), 'move': engine.gen_move(1, 0),
            'parts': engine.gen_parts(1, 0), 'sense': engine.gen_sense(1, 0),
            'fire': engine.gen_fire(1, 0), 'energy': engine.gen_energy(1, 0),
        }
        valid = {
            'nav': {'answer': 'A1'}, 'move': {'record': 'L1N1'},
            'parts': {'answer': '0' * len(tasks['parts']['switches'])},
            'sense': {'answer': '1:1'}, 'fire': {'answer': '0'},
            'energy': {'answer': ','.join('0' for _ in tasks['energy']['systems'])},
        }
        for param, task in tasks.items():
            with self.subTest(param=param):
                self.assertFalse(engine.usable_attempt(task, {}))
                self.assertFalse(engine.usable_attempt(task, {'answer': 'broken', 'record': 'broken'}))
                self.assertTrue(engine.usable_attempt(task, valid[param]))

    def test_prepared_options_and_real_timeout_are_usable(self):
        energy = engine.gen_energy(1, 75, 3)
        self.assertTrue(engine.usable_attempt(energy, {'answer': 'o0'}))
        self.assertFalse(engine.usable_attempt(energy, {'answer': 'o9'}))
        fire = engine.gen_fire(1, 75, 3)
        self.assertTrue(engine.usable_attempt(fire, {'answer': 'reject:klass'}))
        timed = engine.gen_fire(1, 0, 3)
        self.assertTrue(engine.usable_attempt(timed, {'answer': 'timeout'}, 1000))
