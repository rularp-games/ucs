"""Род в выданных текстах следует текущему полу роли, а не полу на момент выдачи.

Фрагменты (`FragmentDelivery.text`) и покупки (`Purchase.payload`) хранятся с метками
`{Позывной:м|ж}`; род подставляется при каждом показе (`services.shown`). Проверяется: свой фрагмент
у владельца, чужой обрывок с меткой этой роли у получателя, досье и перехват за допуск, архив,
мастерские страницы; ни один видимый текст не содержит фигурных скобок; данные миграции 0012.
"""

from __future__ import annotations

import importlib
import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import services
from .loader import GENDER_MARK, get_content
from .models import FragmentDelivery, Player, Purchase
from .tests import ExtrasContentMixin, login, main_html

# Обрывок Один-Один (f1c1/x1) с меткой рода чужой роли — для проверки получателя.
MARKED_EXTRA = '{Семь-Три:Он|Она} слышит в эфире чужой голос и {Семь-Три:молчит|молчит в ответ}.'


class GenderDisplayTests(ExtrasContentMixin, TestCase):
    def setUp(self):
        self.use_extras()
        self.game = services.create_game('Род', 'GENDER', 'game', seed=1)
        self.game.started_at = timezone.now() - timedelta(minutes=100)
        self.game.save()
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)

    def set_gender(self, callsign, gender):
        """Как в админке: прямая запись поля, без дополнительных действий."""
        Player.objects.filter(game=self.game, callsign=callsign).update(gender=gender)

    def journal(self, player):
        client = self.client_class()
        login(client, self.game, player)
        return main_html(client.get(reverse('ls:known')))

    def test_own_fragment_follows_owner_gender(self):
        four = self.game.players.get(callsign='Четыре-Ноль')
        services.sync_fragments(four)
        self.set_gender('Четыре-Ноль', 'f')
        html = self.journal(four)
        self.assertIn('Елена Брагина', html)
        self.set_gender('Четыре-Ноль', 'm')
        html = self.journal(four)
        self.assertIn('Ефим Брагин', html)
        self.assertNotIn('Елена Брагина', html)
        self.assertNotIn('{', html)

    def test_foreign_fragment_with_mark_follows_that_role(self):
        receiver = self.game.players.get(callsign='Два-Два')
        owner = self.content.character('f1c1')
        extra = owner.extras[0]
        FragmentDelivery.objects.create(player=receiver, fragment_id=extra.id, owner_id=owner.id, own=False,
                                        trigger='crosstalk:50', source='Б-10', text=MARKED_EXTRA)
        self.set_gender('Семь-Три', 'm')
        self.assertIn('Он слышит в эфире чужой голос и молчит.', self.journal(receiver))
        self.set_gender('Семь-Три', 'f')
        html = self.journal(receiver)
        self.assertIn('Она слышит в эфире чужой голос и молчит в ответ.', html)
        self.assertNotIn('{', html)

    def test_dossier_and_extract_payloads_follow_gender(self):
        reader = self.game.players.get(callsign='Два-Два')
        reader.cards = 16
        reader.save()
        rng = random.Random(1)
        for _ in range(15):
            outcome = services.buy(reader, 'flight', 'new', rng=rng)
            self.assertTrue(outcome.ok, outcome.message)
        purchase = Purchase.objects.get(player=reader, key='f1c2:life')             # дело Семь-Три
        self.assertIn('{Семь-Три:', purchase.payload)
        self.set_gender('Семь-Три', 'm')
        self.assertIn('учитель физики', self.journal(reader))
        self.set_gender('Семь-Три', 'f')
        html = self.journal(reader)
        self.assertIn('учительница физики', html)
        self.assertNotIn('{', html)
        outcome = services.buy(reader, 'extract')
        self.assertTrue(outcome.ok)
        self.assertNotIn('{', outcome.payload)

    def test_master_pages_follow_gender(self):
        four = self.game.players.get(callsign='Четыре-Ноль')
        services.sync_fragments(four)
        self.master = self.client_class()
        self.master.force_login(self.staff)
        url = reverse('ls:master_player', args=[self.game.pk, four.pk])
        self.set_gender('Четыре-Ноль', 'f')
        self.assertIn('Елена Брагина', self.master.get(url).content.decode())
        self.set_gender('Четыре-Ноль', 'm')
        html = self.master.get(url).content.decode()
        self.assertIn('Ефим Брагин', html)
        self.assertNotIn('Елена Брагина', html)

    def test_no_visible_braces_anywhere(self):
        for player in self.game.players.all():
            services.sync_fragments(player)
            player.cards = 3
            player.save()
            services.buy(player, 'flight', 'new')
            services.buy(player, 'extract')
            services.buy(player, 'archive')
        for gender in ('m', 'f'):
            self.game.players.update(gender=gender)
            for player in self.game.players.all():
                html = self.journal(player)
                self.assertNotIn('{', html, player.callsign)
                self.assertNotIn('}', html, player.callsign)


class RawTextMigrationTests(TestCase):
    """Данные миграции 0012: исходник с метками ставится, только если выданный текст — он же при
    каком-то выборе рода; иначе строка не меняется."""

    def setUp(self):
        self.migration = importlib.import_module('ls.migrations.0012_positions_and_raw_gender_texts')

    def test_restore_matches_any_gender_choice(self):
        content = get_content('game')
        raw = content.character('f1c5').memory_pack('arrival').text
        self.assertTrue(GENDER_MARK.search(raw))
        for gender in ('m', 'f'):
            genders = {c.callsign: gender for c in content.characters}
            rendered = services.shown(raw, genders)
            self.assertEqual(self.migration._restore(rendered, raw, GENDER_MARK), raw)
        self.assertIsNone(self.migration._restore('правленый после выдачи текст', raw, GENDER_MARK))
        self.assertIsNone(self.migration._restore('без меток', 'без меток', GENDER_MARK))

    def test_sources_cover_all_kinds(self):
        fragments, dossier = self.migration._sources(get_content('game'))
        self.assertIn('f1c1/name', fragments)
        self.assertIn('f1c1/x1', fragments)
        self.assertIn('program/p1', fragments)
        self.assertIn('f1c2:life', dossier)
