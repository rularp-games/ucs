"""Мастерские материалы: вводные персонажей и данные игроков — только staff, только чтение."""

import random
import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from . import services
from .loader import get_content, render_gender
from .models import (ArchiveOpen, Finale, FinaleEvent, FragmentDelivery, Game, Player, Purchase, RadioLoan,
                     TaskAttempt)
from .tests import at_minute

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
NEW_TEMPLATES = ('master_materials.html', 'master_role.html', 'master_player.html')


class MaterialsBase(TestCase):
    def setUp(self):
        self.game = services.create_game('Материалы', 'MAT-1', 'game', 3)
        self.other = services.create_game('Другая', 'MAT-2', 'game', 1)
        self.content = get_content('game')
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)
        self.player = self.game.players.get(callsign='Один-Один')

    def as_staff(self):
        self.client.force_login(self.staff)

    def pages(self, game=None, player=None):
        game = game or self.game
        player = player or self.player
        return [reverse('ls:master_materials', args=[game.pk]),
                reverse('ls:master_role', args=[game.pk, player.pk]),
                reverse('ls:master_player', args=[game.pk, player.pk])]

    def shown(self, text):
        return escape(render_gender(text, services.game_genders(self.game)))


class AccessTests(MaterialsBase):
    def assert_to_admin_login(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith(reverse('admin:login')), response['Location'])

    def test_anonymous_is_sent_to_admin_login(self):
        for url in self.pages():
            self.assert_to_admin_login(self.client.get(url))

    def test_player_session_is_not_staff(self):
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        for url in self.pages():
            self.assert_to_admin_login(self.client.get(url))

    def test_plain_user_is_not_staff(self):
        self.client.force_login(get_user_model().objects.create_user('plain', password='x'))
        for url in self.pages():
            self.assert_to_admin_login(self.client.get(url))

    def test_foreign_game_or_player_is_404(self):
        self.as_staff()
        stranger = self.other.players.first()
        self.assertEqual(self.client.get(reverse('ls:master_role', args=[self.game.pk, stranger.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('ls:master_player', args=[self.game.pk, stranger.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('ls:master_role', args=[self.other.pk, self.player.pk])).status_code, 404)
        missing = Game.objects.order_by('-pk').first().pk + 100
        self.assertEqual(self.client.get(reverse('ls:master_materials', args=[missing])).status_code, 404)
        self.assertEqual(self.client.get(reverse('ls:master_role', args=[missing, self.player.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('ls:master_role', args=[self.game.pk, 10 ** 8])).status_code, 404)

    def test_pages_accept_only_get(self):
        self.as_staff()
        for url in self.pages()[:2]:
            self.assertEqual(self.client.post(url).status_code, 405)


class ContentTests(MaterialsBase):
    def test_roster_lists_all_fifteen_with_links(self):
        self.as_staff()
        response = self.client.get(reverse('ls:master_materials', args=[self.game.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['rows']), 15)
        self.assertEqual(response.context['missing'], [])
        html = response.content.decode()
        for p in self.game.players.select_related('flight'):
            character = self.content.character(p.character_id)
            self.assertIn(p.callsign, html)
            self.assertIn(escape(character.names[p.gender]), html)
            self.assertIn(reverse('ls:master_role', args=[self.game.pk, p.pk]), html)
            self.assertIn(reverse('ls:master_player', args=[self.game.pk, p.pk]), html)
        self.assertIn(reverse('ls:master_help'), html)
        self.assertIn('§10', html)

    def test_partial_session_names_missing_roles(self):
        self.as_staff()
        response = self.client.get(reverse('ls:master_materials', args=[self.other.pk]))
        self.assertEqual(len(response.context['rows']), 5)
        self.assertEqual(len(response.context['missing']), 10)
        self.assertEqual(response.context['total'], 15)

    def test_every_role_has_dossier_six_fragments_and_three_extras(self):
        self.as_staff()
        for p in self.game.players.all():
            character = self.content.character(p.character_id)
            response = self.client.get(reverse('ls:master_role', args=[self.game.pk, p.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.context['memory']), 6)
            self.assertEqual(len(response.context['extras']), 3)
            self.assertEqual([d['part'] for d in response.context['dossier']], ['life', 'death', 'arrival'])
            html = response.content.decode()
            for pack in character.memory:
                self.assertIn(self.shown(pack.text), html, f'{p.callsign}/{pack.type}')
                self.assertIn(f'с {self.content.schedule.memory[pack.type]}-й минуты', html)
            for extra in character.extras:
                self.assertIn(self.shown(extra.text), html, extra.id)
                self.assertIn(f'с {extra.not_before}-й минуты', html)
            for text in character.dossier.values():
                self.assertIn(self.shown(text), html)
            self.assertIn('Граница полноты', html)
            self.assertIn(reverse('ls:master_player', args=[self.game.pk, p.pk]), html)

    def test_selected_gender_is_applied(self):
        self.as_staff()
        role = reverse('ls:master_role', args=[self.game.pk, self.player.pk])
        for gender, name, other in (('m', 'Тимофей', 'Тамара'), ('f', 'Тамара', 'Тимофей')):
            self.player.gender = gender
            self.player.save()
            roster = self.client.get(reverse('ls:master_materials', args=[self.game.pk])).content.decode()
            self.assertIn(self.content.character('f1c1').names[gender], roster)
            html = self.client.get(role).content.decode()
            self.assertIn(f'«{name}».', html)
            self.assertNotIn(f'«{other}».', html)
        self.player.gender = 'm'
        self.player.save()
        html = self.client.get(role).content.decode()
        self.assertIn('51 год, пилот-испытатель.', html)
        self.assertNotIn('пилот-испытательница', html)


class ReadOnlyTests(MaterialsBase):
    def snapshot(self):
        game = Game.objects.get(pk=self.game.pk)
        return {
            'fragments': list(FragmentDelivery.objects.filter(player__game=self.game)
                              .order_by('pk').values_list('pk', 'seen_at')),
            'purchases': Purchase.objects.filter(player__game=self.game).count(),
            'archive': ArchiveOpen.objects.filter(player__game=self.game).count(),
            'attempts': TaskAttempt.objects.filter(player__game=self.game).count(),
            'events': FinaleEvent.objects.filter(game=self.game).count(),
            'finales': list(Finale.objects.filter(game=self.game).values_list('phase', 'revision')),
            'radio': RadioLoan.objects.filter(player__game=self.game).count(),
            'clock': (game.started_at, game.clock_offset_seconds, game.paused_at),
            'players': list(Player.objects.filter(game=self.game).order_by('pk')
                            .values_list('pk', 'tasks', 'cards', 'gender', 'sync_nav', 'sync_fire')),
        }

    def test_reading_gives_nothing_and_marks_nothing(self):
        at_minute(self.game, 100)                    # всё по часам уже положено
        services.sync_fragments(self.player)         # часть выдана, но не просмотрена
        self.assertTrue(self.player.fragments.filter(seen_at=None).exists())
        before = self.snapshot()
        self.as_staff()
        for p in self.game.players.all():
            for url in self.pages(player=p):
                self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.snapshot(), before)
        untouched = self.game.players.get(callsign='Семь-Три')
        self.assertEqual(untouched.fragments.count(), 0)

    def test_due_but_undelivered_fragment_is_not_given(self):
        at_minute(self.game, 30)
        self.as_staff()
        html = self.client.get(reverse('ls:master_role', args=[self.game.pk, self.player.pk])).content.decode()
        self.assertIn('по часам положен, на посту ещё нет', html)
        self.assertIn('ещё не выдан', html)
        self.assertEqual(self.player.fragments.count(), 0)


class ReceivedTests(MaterialsBase):
    def test_delivered_texts_with_owner_source_and_seen_mark(self):
        at_minute(self.game, 60)
        services.sync_fragments(self.player)                         # свои 1–5, служебные, помеха 50-й минуты
        foreign = self.player.fragments.get(own=False, trigger='crosstalk:50')
        owner = self.content.character(foreign.owner_id)
        self.player.cards = 1
        self.player.save()
        services.buy(self.player, 'flight', 'new', rng=random.Random(3))
        dossier = self.player.purchases.get(kind='flight')
        case_owner = self.content.character(dossier.key.split(':')[0])

        self.as_staff()
        html = self.client.get(reverse('ls:master_player', args=[self.game.pk, self.player.pk])).content.decode()
        self.assertIn(escape(foreign.text), html)
        self.assertIn(f'{owner.callsign} · обрывок', html)
        self.assertIn(f'«Буфер {foreign.source}»', html)
        self.assertIn('не просмотрен', html)
        for d in self.player.fragments.filter(own=True):
            self.assertIn(escape(d.text), html)
        self.assertIn(escape(dossier.payload), html)
        self.assertIn(f'на самом деле {case_owner.callsign}', html)

        # Игрок открыл журнал — у мастера появилась отметка просмотра.
        self.client.logout()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        self.client.get(reverse('ls:known'))
        self.client.force_login(self.staff)
        html = self.client.get(reverse('ls:master_player', args=[self.game.pk, self.player.pk])).content.decode()
        self.assertNotIn('<span class="tag closed">не просмотрен</span>', html)

        # В вводной владельца обрывка виден получатель.
        owner_player = self.game.players.get(character_id=owner.id)
        role = self.client.get(reverse('ls:master_role', args=[self.game.pk, owner_player.pk])).content.decode()
        self.assertIn(f'>{self.player.callsign}</a>', role.split(f'id="extra-{foreign.fragment_id.split("/")[1]}"')[1])

    def test_role_marks_own_delivery(self):
        at_minute(self.game, 20)
        services.sync_fragments(self.player)
        self.as_staff()
        response = self.client.get(reverse('ls:master_role', args=[self.game.pk, self.player.pk]))
        states = {m['type']: m['delivery'] is not None for m in response.context['memory']}
        self.assertEqual(states, {'name': True, 'memory': True, 'link': False, 'body': False, 'death': False,
                                  'arrival': False})


class LinksAndLeaksTests(MaterialsBase):
    def test_master_pages_link_to_materials(self):
        self.as_staff()
        materials = reverse('ls:master_materials', args=[self.game.pk])
        self.assertIn(materials, self.client.get(reverse('ls:master_index')).content.decode())
        game_html = self.client.get(reverse('ls:master_game', args=[self.game.pk])).content.decode()
        self.assertIn(materials, game_html)
        for p in self.game.players.all():
            self.assertIn(reverse('ls:master_role', args=[self.game.pk, p.pk]), game_html)
        card = self.client.get(reverse('ls:master_player', args=[self.game.pk, self.player.pk])).content.decode()
        self.assertIn(reverse('ls:master_role', args=[self.game.pk, self.player.pk]), card)
        self.assertIn(materials, card)
        for url in self.pages():
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_player_pages_do_not_leak_materials(self):
        at_minute(self.game, 20)
        future = self.shown(self.content.character('f1c1').memory_pack('arrival').text)
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        for name in ('post', 'known', 'help', 'radio', 'login'):
            html = self.client.get(reverse(f'ls:{name}'), follow=True).content.decode()
            self.assertNotIn('/materials/', html, name)
            self.assertNotIn('/role/', html, name)
            self.assertNotIn(future, html, name)
        for name in ('post_state', 'live_state'):
            body = self.client.get(reverse(f'ls:{name}')).content.decode()
            self.assertNotIn('materials', body)
            self.assertNotIn('role', body)


class NarrowScreenTests(MaterialsBase):
    """320 px без браузера: таблицы только в прокручиваемой обёртке, без широких фиксированных ширин."""

    WIDE = re.compile(r'(?<![-\w])(?:min-)?width:\s*(\d{3,})px')

    def test_templates_fit_320(self):
        for name in NEW_TEMPLATES:
            source = (TEMPLATES / name).read_text()
            style = source.split('{% block style %}', 1)[1].split('{% endblock %}', 1)[0]
            for value in self.WIDE.findall(source):
                self.assertLessEqual(int(value), 288, name)
            self.assertNotIn('nowrap', style, name)
            self.assertIn('overflow-wrap: anywhere', style, name)
            tables = source.count('<table')
            self.assertEqual(tables, len(re.findall(r'class="[^"]*table-wrap[^"]*"[^>]*>\s*<table', source)), name)

    def test_pages_have_viewport(self):
        self.as_staff()
        for url in self.pages():
            self.assertIn('name="viewport" content="width=device-width, initial-scale=1"',
                          self.client.get(url).content.decode())
