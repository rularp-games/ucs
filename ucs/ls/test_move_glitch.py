"""«Строй»: уже встреченный игроком тип сбоя тяги в новой задаче называется по имени (`glitches_seen`)."""

from __future__ import annotations

from django.test import TestCase
from django.urls import reverse

from . import engine, services
from .models import TaskAttempt
from .tests import FIVE, at_minute, login


class MoveGlitchSeenTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Строй', 'MOVE', 'game', FIVE, seed=1)
        at_minute(self.game, 50)                                       # «Сбои»: в задаче есть сбой тяги
        self.player = self.game.players.get(callsign='Семь-Три')
        login(self.client, self.game, self.player)
        self.url = reverse('ls:model', args=['move'])

    def test_known_glitch_is_named_in_next_task(self):
        html = self.client.get(self.url).content.decode()
        self.player.refresh_from_db()
        kind = self.player.tasks['move']['physics']['glitch']['type']
        self.assertNotIn('Сбой тяги: <b>', html)                       # впервые — без имени
        self.assertEqual(services.move_glitches_seen(self.player), set())
        self.client.post(self.url, {'action': 'refuse'})               # попытка со сбоем в журнале
        self.assertTrue(TaskAttempt.objects.filter(player=self.player, summary__glitch=kind).exists())
        self.assertEqual(services.move_glitches_seen(self.player), {kind})
        html = self.client.get(self.url).content.decode()
        self.player.refresh_from_db()
        self.assertEqual(self.player.tasks['move']['physics']['glitch']['type'], kind)
        self.assertIn(f'Сбой тяги: <b>{engine.MOVE_GLITCH_TITLES[kind]}</b>', html)

    def test_other_players_glitches_do_not_count(self):
        other = self.game.players.get(callsign='Два-Два')
        TaskAttempt.objects.create(player=other, param='move', summary={'glitch': 'invert'})
        self.assertEqual(services.move_glitches_seen(self.player), set())
