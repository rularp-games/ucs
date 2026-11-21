"""Вход на пост через выбор сеанса и игрока из списков."""

import json
import re

from django.test import TestCase
from django.urls import reverse

from . import services
from .loader import get_content
from .views import SESSION_KEY

LOGIN = reverse('ls:login')
POST = reverse('ls:post')


def roster_of(response) -> dict:
    match = re.search(r'<script id="login-roster" type="application/json">(.*?)</script>',
                      response.content.decode(), re.S)
    assert match, 'нет списка игроков'
    return json.loads(match.group(1))


def player_select(html: str) -> str:
    """Только список игроков: id сеансов и игроков могут совпадать."""
    return html.split('id="login-player"', 1)[1].split('</select>', 1)[0]


class EmptyLoginTests(TestCase):
    def test_no_games_shows_hint_without_form(self):
        response = self.client.get(LOGIN)
        self.assertContains(response, 'Мастер ещё не создал сеанс')
        html = response.content.decode()
        self.assertNotIn('<select', html)
        self.assertNotIn('Войти', html)
        self.assertNotIn('login-roster', html)

    def test_post_without_games_does_not_fail(self):
        response = self.client.post(LOGIN, {'game_id': '1', 'player_id': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.client.session.get(SESSION_KEY))


class LoginSelectTests(TestCase):
    def setUp(self):
        self.a = services.create_game('Сеанс', 'SECRET-A-777', 'game', 2)
        self.b = services.create_game('Сеанс', 'SECRET-B-888', 'game', 1)
        self.pa = self.a.players.order_by('id').first()
        self.pb = self.b.players.order_by('id').first()

    def post(self, game_id, player_id):
        return self.client.post(LOGIN, {'game_id': game_id, 'player_id': player_id})

    def assert_not_logged_in(self):
        self.assertIsNone(self.client.session.get(SESSION_KEY))
        self.assertRedirects(self.client.get(POST), LOGIN)

    def test_page_has_two_labelled_selects_and_no_text_inputs(self):
        html = self.client.get(LOGIN).content.decode()
        self.assertIn('<label class="field" for="login-game">Сеанс', html)
        self.assertIn('<label class="field" for="login-player">Игрок', html)
        self.assertIn('<select id="login-game" name="game_id" required>', html)
        self.assertIn('<select id="login-player" name="player_id" required disabled>', html)
        self.assertNotIn('type="text"', html)
        self.assertNotIn('name="code"', html)
        self.assertNotIn('name="callsign"', html)

    def test_duplicate_titles_differ_by_number_not_code(self):
        html = self.client.get(LOGIN).content.decode()
        self.assertIn(f'Сеанс — №{self.a.pk},', html)
        self.assertIn(f'Сеанс — №{self.b.pk},', html)
        self.assertNotIn('SECRET-', html)

    def test_several_games_select_nothing(self):
        html = self.client.get(LOGIN).content.decode()
        self.assertNotIn(' selected>', html)
        self.assertIn('сначала выберите сеанс', html)
        self.assertIn(f'href="?game={self.a.pk}"', html)        # вариант без JavaScript

    def test_roster_json_is_minimal(self):
        roster = roster_of(self.client.get(LOGIN))
        self.assertEqual(set(roster), {str(self.a.pk), str(self.b.pk)})
        self.assertEqual(len(roster[str(self.a.pk)]), self.a.players.count())
        self.assertEqual(len(roster[str(self.b.pk)]), self.b.players.count())
        for rows in roster.values():
            for row in rows:
                self.assertEqual(set(row), {'id', 'callsign', 'flight'})
        self.assertEqual(roster[str(self.b.pk)][0],
                         {'id': self.pb.pk, 'callsign': self.pb.callsign, 'flight': self.pb.flight.name})

    def test_no_secrets_in_html(self):
        response = self.client.get(LOGIN, {'game': self.a.pk})
        html = re.sub(r'<script id="login-roster".*?</script>', '', response.content.decode(), flags=re.S)
        text = html + json.dumps(roster_of(response), ensure_ascii=False)
        content = get_content('game')
        for character in content.characters:
            for name in character.names.values():
                self.assertNotIn(name, text)
            self.assertNotRegex(text, rf'\b{character.id}\b')
        for entry in content.archive:
            self.assertNotRegex(text, rf'(?<!\d){entry.code}(?!\d)')

    def test_game_param_preselects_only_its_players(self):
        html = self.client.get(LOGIN, {'game': self.b.pk}).content.decode()
        self.assertIn(f'<option value="{self.b.pk}" selected>', html)
        players = player_select(html)
        self.assertIn(f'<option value="{self.pb.pk}">{self.pb.callsign} · ', players)
        self.assertNotIn(f'<option value="{self.pa.pk}">', players)
        self.assertNotIn('selected', players)                     # игрока сам не выбирает
        self.assert_not_logged_in()

    def test_readonly_get_does_not_log_in(self):
        response = self.client.get(LOGIN, {'game': self.a.pk, 'game_id': self.a.pk, 'player_id': self.pa.pk})
        self.assertEqual(response.status_code, 200)
        self.assert_not_logged_in()

    def test_login_cycles_session_key(self):
        self.client.get(LOGIN)
        self.client.session.save()
        before = self.client.session.session_key
        response = self.post(self.a.pk, self.pa.pk)
        self.assertRedirects(response, POST)
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.session[SESSION_KEY], self.pa.pk)

    def test_player_of_other_game_is_rejected(self):
        response = self.post(self.a.pk, self.pb.pk)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'role="alert"')
        self.assertContains(response, 'Нет такого сеанса или игрока.')
        self.assert_not_logged_in()

    def test_error_keeps_valid_game_selected(self):
        html = self.post(self.b.pk, self.pa.pk).content.decode()
        self.assertIn(f'<option value="{self.b.pk}" selected>', html)
        self.assertNotIn(f'<option value="{self.pa.pk}">', player_select(html))

    def test_bad_ids_do_not_fail(self):
        bad = ['', ' ', 'abc', '1.5', '-1', '0', '+1', '1e3', '9' * 40, '١', '²', '0x1', '999999999', '1\x00']
        for value in bad:
            with self.subTest(value=value):
                for data in ({'game_id': value, 'player_id': self.pa.pk},
                             {'game_id': self.a.pk, 'player_id': value},
                             {'game_id': value, 'player_id': value}):
                    response = self.client.post(LOGIN, data)
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, 'role="alert"')
                self.assertEqual(self.client.get(LOGIN, {'game': value}).status_code, 200)
        self.assertEqual(self.client.post(LOGIN, {}).status_code, 200)
        self.assert_not_logged_in()

    def test_logged_in_is_redirected(self):
        self.post(self.a.pk, self.pa.pk)
        self.assertRedirects(self.client.get(LOGIN), POST)

    def test_logout_then_other_player(self):
        self.post(self.a.pk, self.pa.pk)
        self.client.post(reverse('ls:logout'))
        self.assert_not_logged_in()
        self.assertRedirects(self.post(self.b.pk, self.pb.pk), POST)
        self.assertContains(self.client.get(POST), self.pb.callsign)


class SingleGameLoginTests(TestCase):
    def test_single_game_preselected_player_not(self):
        game = services.create_game('Единственный', 'ONLY', 'game', 1)
        html = self.client.get(LOGIN).content.decode()
        self.assertIn(f'<option value="{game.pk}" selected>', html)
        self.assertIn('<select id="login-player" name="player_id" required>', html)
        self.assertIn('— выберите позывной —', html)
        self.assertEqual(html.count('<option value="'), 3 + game.players.count())
        self.assertNotIn('selected', player_select(html))
        self.assertNotIn('<noscript>', html)
