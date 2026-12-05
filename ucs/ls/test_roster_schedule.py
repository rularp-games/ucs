"""Состав от 5 до 15 игроков и расписание темноты под состав (`schedule.py`).

Расписание проверяется по всем составам 5..15 (по порядку состава) и нескольким зёрнам: отрезок
0:25–1:56, не больше двух окон сразу, размер групп, равное число выходов, отдых между выходами,
равномерность по отрезку и третям, встречи основных пар рано и поздно, разнообразие собеседников,
детерминированность и время построения.
"""

from __future__ import annotations

import itertools
import time
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from . import schedule, services
from .loader import ContentError, get_content, parse_content
from .models import Game
from .tests import FIVE, load_yaml

SEEDS = (1, 2, 7, 2026)


def roster_callsigns(n: int) -> list[str]:
    content = get_content('game')
    return [c.callsign for c in content.ordered(content.default_roster(n))]


def main_pairs() -> list[tuple[str, str]]:
    content = get_content('game')
    return [(content.character(a).callsign, content.character(b).callsign) for a, b in content.main_pairs]


class RosterContentTests(SimpleTestCase):
    def test_priority_and_pairs_in_content(self):
        content = get_content('game')
        self.assertEqual([content.character(cid).callsign for cid in content.priority], [
            'Один-Один', 'Пять-Один', 'Семь-Три', 'Два-Два', 'Восемь-Три', 'Два-Семь', 'Шесть-Пять', 'Девять-Один',
            'Три-Три', 'Ноль-Семь', 'Четыре-Ноль', 'Восемь-Восемь', 'Девять-Девять', 'Шесть-Ноль', 'Один-Четыре'])
        self.assertEqual(len(content.main_pairs), 6)

    def test_first_five_cover_all_situations_and_pairs_close_in_order(self):
        content = get_content('game')
        first = [content.character(cid).situation for cid in content.priority[:5]]
        self.assertEqual(len(set(first)), 5)
        partner = {}
        for a, b in content.main_pairs:
            partner[a], partner[b] = b, a
        self.assertEqual(partner['f1c1'], 'f2c5')                      # Один-Один / Пять-Один в первых пяти
        for n in range(6, 16):
            present = set(content.priority[:n - 1])
            open_pairs = {cid for cid in present if cid in partner and partner[cid] not in present}
            if open_pairs:
                self.assertIn(partner.get(content.priority[n - 1]), open_pairs, n)

    def test_loader_checks_priority(self):
        data = load_yaml()
        data['roster_priority'] = data['roster_priority'][:-1]
        with self.assertRaises(ContentError):
            parse_content(data)
        data = load_yaml()
        p = data['roster_priority']
        p[0], p[2] = p[2], p[0]                                         # первые пять те же, но пара 1/2 не та
        parse_content(data)
        data = load_yaml()
        p = data['roster_priority']
        p[4], p[12] = p[12], p[4]                                       # Девять-Девять пятым: нет «ошибки»
        with self.assertRaises(ContentError):
            parse_content(data)
        data = load_yaml()
        p = data['roster_priority']
        p[5], p[12] = p[12], p[5]                                       # шестой не замыкает открытую пару
        with self.assertRaises(ContentError):
            parse_content(data)
        data = load_yaml()
        data['main_pairs'].append(['Один-Один', 'Девять-Девять'])      # роль в двух парах
        with self.assertRaises(ContentError):
            parse_content(data)


class RosterServiceTests(TestCase):
    def test_every_size_from_five_to_fifteen(self):
        content = get_content('game')
        for n in range(5, 16):
            game = services.create_game(f'N{n}', f'N{n}', 'game', n, seed=3)
            ids = list(game.players.values_list('character_id', flat=True))
            self.assertEqual(set(ids), set(content.priority[:n]), n)
            self.assertEqual(ids, [c.id for c in content.ordered(ids)], n)     # порядок ролей контента
            members = {cs for g in game.dark_schedule for cs in g['callsigns']}
            self.assertEqual(members, set(game.players.values_list('callsign', flat=True)), n)
            for p in game.players.all():
                self.assertEqual(p.gender, content.character(p.character_id).gender)

    def test_manual_roster(self):
        roster = ['f3c1', 'f3c2', 'f3c3', 'f3c4', 'f3c5', 'f1c1']
        game = services.create_game('Вручную', 'MAN', 'game', roster, seed=1)
        self.assertEqual(set(game.players.values_list('character_id', flat=True)), set(roster))

    def test_set_roster_before_start_rebuilds_schedule(self):
        game = services.create_game('Смена', 'SET', 'game', 5, seed=4)
        keep = game.players.get(callsign='Семь-Три')
        keep.gender = 'f'
        keep.save()
        before = game.dark_schedule
        outcome = services.set_roster(game, list(get_content('game').priority[:8]))
        self.assertTrue(outcome.ok, outcome.message)
        game.refresh_from_db()
        self.assertEqual(game.players.count(), 8)
        self.assertNotEqual(game.dark_schedule, before)
        self.assertEqual({cs for g in game.dark_schedule for cs in g['callsigns']},
                         set(game.players.values_list('callsign', flat=True)))
        self.assertEqual(game.players.get(callsign='Семь-Три').gender, 'f')           # оставшийся не тронут
        self.assertEqual(services.set_roster(game, ['f1c1']).level, 'bad')
        self.assertEqual(services.set_roster(game, list(get_content('game').priority[:8])).level, 'warn')

    def test_set_roster_closed_after_start_or_dark_call(self):
        game = services.create_game('Смена', 'SET', 'game', 5, seed=4)
        services.issue_dark_entry(game, [game.players.first()])
        self.assertEqual(services.set_roster(game, 6).level, 'warn')
        game = services.create_game('Старт', 'START', 'game', 5, seed=4)
        game.started_at = timezone.now()
        game.save()
        self.assertEqual(services.set_roster(game, 6).level, 'warn')
        self.assertEqual(game.players.count(), 5)

    def test_present_only_in_dossier_foreign_and_finale(self):
        game = services.create_game('Пять', 'FIVE', 'game', FIVE, seed=1)
        player = game.players.get(callsign='Семь-Три')
        self.assertEqual(set(services.dossier_deck(player)), set(FIVE))
        client = self.client_class()
        client.post(reverse('ls:login'), {'game_id': game.pk, 'player_id': player.pk})
        game.started_at = timezone.now()
        game.save()
        from .tests import finale_to
        finale_to(game, 'open')
        boards = client.get(reverse('ls:finale')).context['boards']
        self.assertEqual({b.character_id for b in boards}, set(FIVE) - {player.character_id})

    def test_archive_codes_of_absent_roles_still_open(self):
        game = services.create_game('Пять', 'FIVE', 'game', FIVE, seed=1)
        game.started_at = timezone.now() - timedelta(minutes=60)
        game.save()
        player = game.players.get(callsign='Семь-Три')
        outcome = services.redeem_codes(player, '3108')[0]          # Три-Три и Ноль-Семь не в составе
        self.assertTrue(outcome.ok)
        self.assertIn('Ахмеров', outcome.payload)


class RosterMasterTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user('master', password='x', is_staff=True)
        self.client.force_login(self.staff)

    def test_form_shows_all_roles_checked_by_priority(self):
        html = self.client.get(reverse('ls:master_index')).content.decode()
        self.assertEqual(html.count('name="roster"'), 15)
        self.assertIn('name="players"', html)
        self.assertNotIn('Звеньев', html)

    def test_create_by_count_and_by_checkboxes(self):
        self.client.post(reverse('ls:master_index'), {'title': 'A', 'code': 'a', 'content': 'game', 'players': '7'})
        self.assertEqual(Game.objects.get(code='a').players.count(), 7)
        roster = ['f1c1', 'f1c2', 'f1c3', 'f1c4', 'f1c5', 'f2c1']
        self.client.post(reverse('ls:master_index'), {'title': 'B', 'code': 'b', 'content': 'game', 'players': '15',
                                                      'roster': roster})
        game = Game.objects.get(code='b')
        self.assertEqual(set(game.players.values_list('character_id', flat=True)), set(roster))
        self.client.post(reverse('ls:master_index'), {'title': 'C', 'code': 'c', 'content': 'game',
                                                      'roster': roster[:4]})
        self.assertFalse(Game.objects.filter(code='c').exists())

    def test_game_page_roster_form_until_start_and_exits(self):
        game = services.create_game('Игра', 'G', 'game', 6, seed=2)
        url = reverse('ls:master_game', args=[game.pk])
        html = self.client.get(url).content.decode()
        self.assertIn('id="roster"', html)
        self.assertIn('Ещё не выходили', html)
        for p in game.players.all():
            self.assertIn(p.callsign, html.split('id="exits"')[1])
        roster = list(get_content('game').priority[:7])
        self.client.post(reverse('ls:master_action', args=[game.pk]), {'op': 'roster', 'roster': roster})
        self.assertEqual(game.players.count(), 7)
        services.send_dark_group(game, 1)
        html = self.client.get(url).content.decode()
        self.assertNotIn('id="roster"', html)
        sent = set(game.dark_entries.get().players.values_list('callsign', flat=True))
        not_yet = html.split('Ещё не выходили:')[1].split('</p>')[0]
        for p in game.players.all():
            (self.assertNotIn if p.callsign in sent else self.assertIn)(p.callsign, not_yet)


class ScheduleTests(SimpleTestCase):
    """Требования к расписанию для каждого состава 5..15 и нескольких зёрен."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.built = {}
        cls.elapsed = {}
        for n in range(5, 16):
            for seed in SEEDS:
                start = time.monotonic()
                cls.built[n, seed] = schedule.build(roster_callsigns(n), main_pairs(), seed)
                cls.elapsed[n, seed] = time.monotonic() - start

    def each(self):
        for (n, seed), groups in self.built.items():
            with self.subTest(n=n, seed=seed):
                yield n, seed, groups

    def exits(self, n, groups):
        return {cs: [g.at for g in groups if cs in g.callsigns] for cs in roster_callsigns(n)}

    def test_window_bounds_and_overlap(self):
        for n, seed, groups in self.each():
            self.assertEqual(groups[0].at, 25)
            self.assertLessEqual(groups[-1].at + schedule.WINDOW, 116)
            self.assertEqual([g.no for g in groups], list(range(1, len(groups) + 1)))
            for a, b in zip(groups, groups[1:]):
                self.assertGreaterEqual(b.at - a.at, 5)               # перекрытие не больше минуты
            for a, c in zip(groups, groups[2:]):
                self.assertGreaterEqual(c.at, a.at + schedule.WINDOW)  # не больше двух окон сразу

    def test_group_sizes(self):
        for n, seed, groups in self.each():
            sizes = {len(g.callsigns) for g in groups}
            if n == 5:
                self.assertEqual(sizes, {3})
            else:
                self.assertTrue(sizes <= {3, 4, 5}, sizes)

    def test_equal_exits(self):
        for n, seed, groups in self.each():
            counts = {len(v) for v in self.exits(n, groups).values()}
            self.assertLessEqual(max(counts) - min(counts), 1)
            self.assertLessEqual(max(counts), 6)
            if 6 <= n <= 12:
                self.assertEqual(counts, {6})
            elif n >= 13:
                self.assertEqual(counts, {5})
            else:
                self.assertGreaterEqual(min(counts), 4)

    def test_rest_between_exits(self):
        for n, seed, groups in self.each():
            for cs, times in self.exits(n, groups).items():
                # окна не пересекаются, и в окно, которое начинается сразу после возврата (раньше чем через
                # REST минут), он не идёт
                for a, b in zip(times, times[1:]):
                    self.assertGreaterEqual(b - (a + schedule.WINDOW), schedule.REST, cs)

    def test_uniform_spread(self):
        for n, seed, groups in self.each():
            for cs, times in self.exits(n, groups).items():
                gaps = [b - a for a, b in zip(times, times[1:])]
                self.assertLessEqual(max(gaps), 1.5 * sum(gaps) / len(gaps) + 1e-9, (cs, times))
                thirds = [sum(1 for t in times if schedule.third_of(t) == k) for k in range(3)]
                self.assertGreaterEqual(min(thirds), 1, (cs, times))
                if len(times) == 6:
                    self.assertLessEqual(max(thirds), 3, (cs, times))

    def test_main_pairs_meet_early_and_late(self):
        for n, seed, groups in self.each():
            present = set(roster_callsigns(n))
            for a, b in main_pairs():
                if a in present and b in present:
                    shared = [g.at for g in groups if a in g.callsigns and b in g.callsigns]
                    self.assertGreaterEqual(len(shared), 2, (a, b))
                    self.assertTrue(any(t + 3 < schedule.MIDDLE for t in shared), (a, b, shared))
                    self.assertTrue(any(t + 3 >= schedule.MIDDLE for t in shared), (a, b, shared))

    def test_many_different_partners(self):
        for n, seed, groups in self.each():
            met = {pair for g in groups for pair in itertools.combinations(sorted(g.callsigns), 2)}
            total = n * (n - 1) // 2
            self.assertGreaterEqual(len(met), schedule.MIN_COVERAGE * total)
            if n <= 12:
                self.assertGreaterEqual(len(met), 0.95 * total)

    def test_deterministic_and_fast(self):
        for n in (5, 10, 15):
            self.assertEqual(schedule.build(roster_callsigns(n), main_pairs(), 1), self.built[n, 1])
        self.assertLess(max(self.elapsed.values()), 1.0, max(self.elapsed.items(), key=lambda x: x[1]))

    def test_manual_roster_and_absent_pairs(self):
        callsigns = ['Девять-Девять', 'Шесть-Ноль', 'Один-Четыре', 'Три-Три', 'Ноль-Семь', 'Один-Один']
        groups = schedule.build(callsigns, main_pairs(), 5)
        shared = [g.at for g in groups if 'Три-Три' in g.callsigns and 'Ноль-Семь' in g.callsigns]
        self.assertGreaterEqual(len(shared), 2)
        self.assertEqual({cs for g in groups for cs in g.callsigns}, set(callsigns))

    def test_roster_limits(self):
        with self.assertRaises(schedule.ScheduleError):
            schedule.build(roster_callsigns(5)[:4], main_pairs(), 1)


class CanonRosterTests(SimpleTestCase):
    """Порядок состава и основные пары в каноне совпадают с YAML сервера."""

    def test_priority_and_pairs_match_canon(self):
        from .tests import LARP
        source = LARP / 'game-design.md'
        if not source.is_file():
            self.skipTest('нет репозитория игры')
        md = source.read_text(encoding='utf-8')
        section = md.split('### Состав игры: от 5 до 15', 1)[1].split('\n### ', 1)[0]
        rows = [line.split('|')[1:3] for line in section.splitlines() if line.startswith('| ') and line[2].isdigit()]
        content = get_content('game')
        self.assertEqual([r[1].strip() for r in rows], [content.character(cid).callsign for cid in content.priority])
        for a, b in main_pairs():
            self.assertIn(f'{a} / {b}', section)
