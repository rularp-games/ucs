"""Панель мастера обновляется сама: опрос `master/<игра>/live/`."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import Game


class MasterLiveTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Тест', 'TEST', 'game', 10, seed=1)
        self.url = reverse('ls:master_live', args=[self.game.pk])
        staff = get_user_model().objects.create_user('m', password='x', is_staff=True)
        self.client.force_login(staff)

    def live(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_staff_only(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_before_start(self):
        d = self.live()
        self.assertFalse(d['started'])
        self.assertIsNone(d['minutes'])
        self.assertEqual(d['next']['no'], 1)
        self.assertEqual(len(d['players']), 10)

    def test_next_group_and_away_follow_the_game(self):
        services.start_game(self.game)
        game = Game.objects.get(pk=self.game.pk)
        first = self.live()
        self.assertTrue(first['started'])
        self.assertLess(first['minutes'], 1)
        self.assertEqual(first['next']['no'], 1)
        self.assertEqual(first['next']['at_min'], first['schedule'][0]['at_min'])
        self.assertEqual(first['away'], [])

        services.send_dark_group(game, 1)
        after = self.live()
        self.assertNotEqual(after['mark'], first['mark'])           # вызов меняет разметку
        self.assertEqual(after['next']['no'], 2)
        self.assertTrue(after['schedule'][0]['sent'])
        self.assertEqual(len(after['away']), 1)
        self.assertFalse(after['away'][0]['overdue'])
        sent = {p['id']: p['exits'] for p in after['players']}
        self.assertEqual(sum(sent.values()), len(game.dark_schedule[0]['callsigns']))

        entry = game.dark_entries.get()
        game.dark_entries.filter(pk=entry.pk).update(created_at=timezone.now() - timedelta(minutes=7))
        self.assertTrue(self.live()['away'][0]['overdue'])
        services.return_dark_entry(game, entry.pk)
        back = self.live()
        self.assertEqual(back['away'], [])
        self.assertNotEqual(back['mark'], after['mark'])

    def test_numbers_do_not_change_mark(self):
        services.start_game(self.game)
        before = self.live()
        player = self.game.players.first()
        player.cards = 3
        player.save(update_fields=['cards'])
        after = self.live()
        self.assertEqual(after['mark'], before['mark'])
        self.assertEqual(next(p['cards'] for p in after['players'] if p['id'] == player.pk), 3)

    def test_page_carries_mark_and_poller(self):
        page = self.client.get(reverse('ls:master_game', args=[self.game.pk]))
        self.assertContains(page, self.url)
        self.assertContains(page, f"var MARK = '{self.live()['mark']}'")
        self.assertContains(page, 'id="ng-count"')
