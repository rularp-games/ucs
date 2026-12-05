"""Раций нет: ни физических, ни веб. В темноте и в финале говорят голосом без устройств.

Проверяется выдача игроку (все страницы поста, справка, финал на каждом шаге, лёгкие состояния) и
мастеру (панель игры, карточка игрока, материалы, пульт финала, справка): ни слова «рация», ни ссылок,
ни кнопок, ни трат допуска на рацию; моделей и маршрутов раций нет. Сюжетный обрывок роли, где рация —
предмет из прошлого персонажа, механикой не считается и из проверки исключён.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from django.utils.html import escape

from . import live, models, services, views
from .loader import get_content
from .tests import FIVE, finale_to, login

# «рация», «рации», «рацию», «рацией», «Рация» — но не «операция», «операции».
RADIO_WORD = re.compile(r'(?<![А-Яа-яЁё])[Рр]аци')
RADIO_MARKS = ('ls:radio', '/ls/radio/', 'radio_', 'data-radio', 'RADIO_TEXT', 'has_radio')


class NoRadioTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Без устройств', 'NOVOICE', 'game', FIVE, seed=1)
        self.game.started_at = timezone.now() - timedelta(minutes=60)
        self.game.save()
        self.player = self.game.players.get(callsign='Семь-Три')
        self.player.cards = 3
        self.player.save()
        login(self.client, self.game, self.player)
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)
        self.master = self.client_class()
        self.master.force_login(self.staff)

    def assert_clean(self, text, where):
        # Сюжетный текст роли может упоминать рацию как предмет из прошлого — это не механика игры.
        for c in get_content('game').characters:
            for extra in c.extras:
                if RADIO_WORD.search(extra.text):
                    text = text.replace(escape(services.shown(extra.text, services.game_genders(self.game))), '')
        self.assertIsNone(RADIO_WORD.search(text), where)
        for mark in RADIO_MARKS:
            self.assertNotIn(mark, text, (where, mark))

    def test_no_models_routes_or_services(self):
        for name in ('RadioLoan', 'RadioMessage', 'RADIO_ACTIVE', 'RADIO_STATUSES'):
            self.assertFalse(hasattr(models, name), name)
        self.assertFalse(hasattr(models.Player, 'radio_level'))
        for name in ('active_radio', 'issue_radio', 'return_radio', 'grant_radio_request', 'cancel_radio_request',
                     'return_all_radios', 'RADIO_REQUESTED'):
            self.assertFalse(hasattr(services, name), name)
        self.assertFalse(hasattr(views, 'radio'))
        self.assertFalse(hasattr(live, 'radio_state'))
        with self.assertRaises(NoReverseMatch):
            reverse('ls:radio')
        self.assertEqual(self.client.get('/ls/radio/').status_code, 404)
        self.assertNotIn('radio', dict(models.PURCHASE_KINDS))

    def test_access_fault_cannot_be_spent_on_radio(self):
        outcome = services.buy(self.player, 'radio')
        self.assertEqual(outcome.level, 'bad')
        self.player.refresh_from_db()
        self.assertEqual(self.player.cards, 3)
        self.assertFalse(self.player.purchases.exists())

    def test_player_pages_and_states(self):
        services.issue_dark_entry(self.game, [self.player])
        for name, args in (('ls:post', []), ('ls:codes', []), ('ls:cards', []), ('ls:known', []), ('ls:help', []),
                           ('ls:model', ['nav'])):
            self.assert_clean(self.client.get(reverse(name, args=args)).content.decode(), name)
        for name in ('ls:post_state', 'ls:live_state', 'ls:finale_state'):
            self.assert_clean(self.client.get(reverse(name)).content.decode(), name)
        self.client.post(reverse('ls:logout'))
        self.assert_clean(self.client.get(reverse('ls:login')).content.decode(), 'login')
        self.assert_clean(self.client.get(reverse('ls:help')).content.decode(), 'help anonymous')

    def test_finale_every_step(self):
        for step in ('brief', 'task', 'lost', 'open', 'locked', 'resolved'):
            finale_to(self.game, step)
            for name in ('ls:finale', 'ls:help', 'ls:finale_state'):
                self.assert_clean(self.client.get(reverse(name)).content.decode(), (step, name))
            self.assert_clean(self.master.get(reverse('ls:master_finale', args=[self.game.pk])).content.decode(),
                              (step, 'master_finale'))

    def test_finale_talk_is_voice_without_devices(self):
        finale_to(self.game, 'lost')
        html = self.client.get(reverse('ls:finale')).content.decode()
        self.assertIn('Ограничитель связи между экипажами не функционирует', html)
        self.assertIn('без устройств', html)

    def test_master_pages(self):
        services.issue_dark_entry(self.game, [self.player])
        for url in (reverse('ls:master_index'), reverse('ls:master_game', args=[self.game.pk]),
                    reverse('ls:master_player', args=[self.game.pk, self.player.pk]),
                    reverse('ls:master_materials', args=[self.game.pk]),
                    reverse('ls:master_role', args=[self.game.pk, self.player.pk]),
                    reverse('ls:master_finale', args=[self.game.pk]), reverse('ls:master_help')):
            self.assert_clean(self.master.get(url).content.decode(), url)

    def test_old_master_radio_ops_change_nothing(self):
        url = reverse('ls:master_action', args=[self.game.pk])
        for op in ('radio_issue', 'radio_return', 'radio_cancel', 'radio_grant', 'radio_grant_all', 'radio_return_all'):
            response = self.master.post(url, {'op': op, 'player': self.player.pk}, follow=True)
            self.assertContains(response, 'Непонятная команда', msg_prefix=op)
