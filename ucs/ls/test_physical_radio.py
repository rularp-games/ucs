"""Физическая рация одного уровня и ошибочные допуски: запрос, выдача, возврат группы, отмена."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import ArchiveOpen, DarkEntry, FinaleEvent, FragmentDelivery, Purchase, RadioLoan, RadioMessage

TRADE_WORDS = ('карт', 'купи', 'куплен', 'прода', 'в руке', 'Эфир', 'наград')


def new_game(code: str = 'RADIO', started_minutes_ago: float | None = 30):
    game = services.create_game('Рации', code, 'game', 1)
    if started_minutes_ago is not None:
        game.started_at = timezone.now() - timedelta(minutes=started_minutes_ago)
        game.save()
    return game


def login(client, game, player) -> None:
    response = client.post(reverse('ls:login'), {'game_id': game.pk, 'player_id': player.pk})
    assert response.status_code == 302, 'вход не удался'


def staff_client(client_class):
    user = get_user_model().objects.create_user(f'm{get_user_model().objects.count()}', password='x',
                                                is_staff=True)
    client = client_class()
    client.force_login(user)
    return client


class Base(TestCase):
    def setUp(self):
        self.game = new_game()
        self.players = list(self.game.players.order_by('flight_id', 'id'))
        self.a, self.b, self.c = self.players[:3]
        for p in self.players:
            p.cards = 1
            p.save()

    def reload(self, player):
        player.refresh_from_db()
        return player

    def loan(self, player) -> RadioLoan:
        return player.radio_loans.order_by('-requested_at', '-id').first()

    def issued(self, player, minutes_ago: float = 0) -> RadioLoan:
        """Запрос за допуск и выдача мастером `minutes_ago` минут назад."""
        self.assertTrue(services.buy(player, 'radio').ok)
        self.assertTrue(services.issue_radio(self.game, player,
                                             now=timezone.now() - timedelta(minutes=minutes_ago)).ok)
        return self.loan(player)


# --- Запрос за ошибочный допуск -----------------------------------------------

class RequestTests(Base):
    def test_request_spends_exactly_one_and_waits_for_master(self):
        self.a.cards = 3
        self.a.save()
        outcome = services.buy(self.a, 'radio')
        self.assertEqual((outcome.level, outcome.message, outcome.payload),
                         ('ok', 'Запрос физического канала зарегистрирован. Поднимите руку; '
                                'дождитесь выдачи мастером.', ''))
        self.assertEqual(self.reload(self.a).cards, 2)
        loan = self.loan(self.a)
        self.assertEqual((loan.status, loan.paid, loan.issued_at), ('pending', True, None))
        self.assertEqual(list(Purchase.objects.values_list('kind', flat=True)), ['radio'])
        self.assertEqual(self.reload(self.a).radio_level, 0)

    def test_repeat_pending_or_issued_is_free_even_without_допусков(self):
        self.assertTrue(services.buy(self.a, 'radio').ok)
        self.assertEqual(self.reload(self.a).cards, 0)
        repeat = services.buy(self.a, 'radio')
        self.assertEqual(repeat.level, 'warn')
        self.assertIn('Допуск не использован', repeat.message)
        self.assertNotEqual(repeat, services.NO_CARDS)
        services.issue_radio(self.game, self.a)
        self.a.cards = 2
        self.a.save()
        repeat = services.buy(self.a, 'radio')
        self.assertIn('уже у вас', repeat.message)
        self.assertEqual(self.reload(self.a).cards, 2)
        self.assertEqual(RadioLoan.objects.count(), 1)
        self.assertEqual(Purchase.objects.count(), 1)

    def test_no_допуск_no_request(self):
        self.a.cards = 0
        self.a.save()
        self.assertEqual(services.buy(self.a, 'radio'), services.NO_CARDS)
        self.assertFalse(RadioLoan.objects.exists())

    def test_no_auto_issue_by_time_or_pages(self):
        services.buy(self.a, 'radio')
        loan = self.loan(self.a)
        RadioLoan.objects.filter(pk=loan.pk).update(requested_at=timezone.now() - timedelta(hours=2))
        login(self.client, self.game, self.a)
        for name in ('ls:post', 'ls:cards', 'ls:radio', 'ls:live_state'):
            self.client.get(reverse(name))
        services.sync_fragments(self.a)
        self.assertEqual(self.loan(self.a).status, 'pending')

    def test_guards_before_start_pause_and_finale(self):
        game = new_game('WAIT', started_minutes_ago=None)
        player = game.players.first()
        player.cards = 1
        player.save()
        self.assertIn('Ожидание сеанса', services.buy(player, 'radio').message)
        services.pause_game(self.game)
        self.assertEqual(services.buy(self.a, 'radio'), services.PAUSED)
        services.resume_game(self.game)
        services.finale_transition(self.game, 'closed', 'open')
        self.assertIn('Ручной режим', services.buy(self.a, 'radio').message)
        self.assertFalse(RadioLoan.objects.exists())
        self.assertEqual(sum(p.cards for p in self.game.players.all()) + player.cards, len(self.players) + 1)

    def test_one_active_loan_per_player_in_db(self):
        RadioLoan.objects.create(player=self.a, status='pending')
        with self.assertRaises(IntegrityError), transaction.atomic():
            RadioLoan.objects.create(player=self.a, status='issued', issued_at=timezone.now())
        RadioLoan.objects.create(player=self.a, status='cancelled')          # закрытых сколько угодно

    def test_messages_have_no_trade_words(self):
        outcomes = [services.buy(self.a, 'radio'), services.buy(self.a, 'radio'),
                    services.cancel_radio_request(self.a), services.cancel_radio_request(self.a),
                    services.buy(self.b, 'extract'), services.NO_CARDS, services.NOT_YET,
                    services.Outcome('ok', services.ACCESS_FAULT_MESSAGE)]
        for outcome in outcomes:
            for word in TRADE_WORDS:
                self.assertNotIn(word, outcome.message.lower() if word.islower() else outcome.message)


# --- Отмена запроса -----------------------------------------------------------

class CancelTests(Base):
    def test_paid_cancel_refunds_exactly_once(self):
        services.buy(self.a, 'radio')
        outcome = services.cancel_radio_request(self.a)
        self.assertTrue(outcome.ok)
        self.assertIn('Ошибочный допуск не сброшен', outcome.message)
        self.assertEqual(services.cancel_radio_request(self.a).level, 'warn')
        self.assertEqual(services.cancel_radio_request(self.a, by_master=True).level, 'warn')
        self.assertEqual(self.reload(self.a).cards, 1)
        loan = self.loan(self.a)
        self.assertEqual(loan.status, 'cancelled')
        self.assertIsNotNone(loan.closed_at)

    def test_free_cancel_gives_nothing(self):
        services.grant_radio_request(self.game, self.a)
        self.assertTrue(services.cancel_radio_request(self.a).ok)
        self.assertEqual(self.reload(self.a).cards, 1)

    def test_issued_radio_cannot_be_cancelled_for_refund(self):
        self.issued(self.a)
        self.assertEqual(services.cancel_radio_request(self.a).level, 'bad')
        self.assertEqual(services.cancel_radio_request(self.a, by_master=True).level, 'bad')
        self.assertEqual((self.reload(self.a).cards, self.loan(self.a).status), (0, 'issued'))

    def test_player_cancels_only_own_request_by_post(self):
        services.buy(self.a, 'radio')
        services.buy(self.b, 'radio')
        login(self.client, self.game, self.a)
        self.client.post(reverse('ls:radio'), {'op': 'cancel', 'player': self.b.pk})
        self.assertEqual((self.loan(self.a).status, self.loan(self.b).status), ('cancelled', 'pending'))
        self.assertEqual((self.reload(self.a).cards, self.reload(self.b).cards), (1, 0))

    def test_request_cancel_and_new_request(self):
        services.buy(self.a, 'radio')
        services.cancel_radio_request(self.a)
        self.assertTrue(services.buy(self.a, 'radio').ok)
        self.assertEqual(self.reload(self.a).cards, 0)
        self.assertEqual(list(self.a.radio_loans.values_list('status', flat=True)), ['cancelled', 'pending'])


# --- Выдача, бесплатные запросы, сбор -----------------------------------------

class IssueTests(Base):
    def test_issue_only_pending_and_repeat_does_not_extend(self):
        self.assertEqual(services.issue_radio(self.game, self.a).level, 'warn')       # запроса нет
        self.assertFalse(RadioLoan.objects.exists())
        services.buy(self.a, 'radio')
        first = timezone.now() - timedelta(minutes=5)
        self.assertTrue(services.issue_radio(self.game, self.a, now=first).ok)
        self.assertEqual(services.issue_radio(self.game, self.a).level, 'warn')
        loan = self.loan(self.a)
        self.assertEqual((loan.status, loan.issued_at), ('issued', first))
        self.assertEqual(self.reload(self.a).cards, 0)
        self.assertTrue(FinaleEvent.objects.filter(text__contains='физическая рация выдана').exists())

    def test_issue_for_other_game_is_refused(self):
        other = new_game('OTHER')
        stranger = other.players.first()
        stranger.cards = 1
        stranger.save()
        services.buy(stranger, 'radio')
        self.assertEqual(services.issue_radio(self.game, stranger).level, 'bad')
        self.assertEqual(self.loan(stranger).status, 'pending')

    def test_master_views_need_staff_and_same_game(self):
        services.buy(self.a, 'radio')
        url = reverse('ls:master_action', args=[self.game.pk])
        login(self.client, self.game, self.a)
        self.client.post(url, {'op': 'radio_issue', 'player': self.a.pk})
        self.assertEqual(self.loan(self.a).status, 'pending')                       # игрок не мастер
        master = staff_client(self.client_class)
        other = new_game('OTHER')
        stranger = other.players.first()
        self.assertEqual(master.post(url, {'op': 'radio_issue', 'player': stranger.pk}).status_code, 404)
        master.post(url, {'op': 'radio_issue', 'player': self.a.pk})
        self.assertEqual(self.loan(self.a).status, 'issued')

    def test_master_buttons(self):
        master = staff_client(self.client_class)
        url = reverse('ls:master_action', args=[self.game.pk])
        services.buy(self.a, 'radio')
        master.post(url, {'op': 'radio_cancel', 'player': self.a.pk})
        self.assertEqual((self.loan(self.a).status, self.reload(self.a).cards), ('cancelled', 1))
        master.post(url, {'op': 'radio_grant', 'player': self.b.pk})
        self.assertEqual((self.loan(self.b).status, self.loan(self.b).paid), ('pending', False))
        master.post(url, {'op': 'radio_issue', 'player': self.b.pk})
        master.post(url, {'op': 'radio_return', 'player': self.b.pk})
        master.post(url, {'op': 'radio_return', 'player': self.b.pk})
        self.assertEqual(self.loan(self.b).status, 'returned')
        self.assertEqual(self.reload(self.b).cards, 1)                              # сбор не возвращает допуск
        master.post(url, {'op': 'radio_grant_all'})
        self.assertEqual(RadioLoan.objects.filter(status='pending', paid=False).count(), len(self.players))
        self.assertFalse(RadioLoan.objects.filter(status='issued').exists())

    def test_grant_all_skips_busy_and_issues_nothing(self):
        self.issued(self.a)
        services.buy(self.b, 'radio')
        outcome = services.grant_radio_request(self.game)
        self.assertTrue(outcome.ok)
        self.assertNotIn(self.a.callsign, outcome.message)
        self.assertEqual(self.loan(self.a).status, 'issued')
        self.assertEqual((self.loan(self.b).status, self.loan(self.b).paid), ('pending', True))
        free = RadioLoan.objects.filter(paid=False)
        self.assertEqual(free.count(), len(self.players) - 2)
        self.assertEqual(set(free.values_list('status', flat=True)), {'pending'})
        self.assertEqual(services.grant_radio_request(self.game).level, 'warn')
        self.assertEqual(RadioLoan.objects.count(), len(self.players))

    def test_return_all_collects_issued_only(self):
        self.issued(self.a)
        self.issued(self.b)
        services.buy(self.c, 'radio')
        self.assertTrue(services.return_all_radios(self.game).ok)
        self.assertEqual([self.loan(p).status for p in (self.a, self.b, self.c)], ['returned', 'returned', 'pending'])
        self.assertEqual(services.return_all_radios(self.game).level, 'warn')

    def test_no_timer_closes_radio(self):
        loan = self.issued(self.a, minutes_ago=120)
        entry = services.issue_dark_entry(self.game, [self.b], now=timezone.now() - timedelta(minutes=60))
        services.sync_fragments(self.a)
        services.sync_fragments(self.b)
        self.assertEqual(self.loan(self.a).status, 'issued')
        self.assertIsNone(DarkEntry.objects.get(pk=entry.pk).returned_at)
        self.assertEqual(loan.pk, self.loan(self.a).pk)


# --- Фактический возврат группы из темноты --------------------------------------

class DarkReturnTests(Base):
    def test_return_closes_only_issued_radios_of_group(self):
        before = self.issued(self.a, minutes_ago=20)                  # взята до ухода
        entry = services.issue_dark_entry(self.game, [self.a, self.b, self.c],
                                          now=timezone.now() - timedelta(minutes=10))
        during = self.issued(self.b, minutes_ago=5)                   # выдана во время этого ухода
        services.buy(self.c, 'radio')                                 # не выдана — не трогается
        outsider = self.players[3]
        outsider.cards = 1
        outsider.save()
        foreign = self.issued(outsider, minutes_ago=15)               # не в группе
        outcome = services.return_dark_entry(self.game, entry.pk)
        self.assertTrue(outcome.ok)
        self.assertIn('Рации собраны', outcome.message)
        for loan, status in ((before, 'returned'), (during, 'returned'), (foreign, 'issued')):
            loan.refresh_from_db()
            self.assertEqual(loan.status, status)
        self.assertEqual(before.returned_entry_id, entry.pk)
        self.assertEqual(self.loan(self.c).status, 'pending')
        self.assertEqual([self.reload(p).cards for p in (self.a, self.b, self.c)], [0, 0, 0])

    def test_repeat_return_does_not_take_radio_issued_later(self):
        entry = services.issue_dark_entry(self.game, [self.a], now=timezone.now() - timedelta(minutes=10))
        returned_at = timezone.now() - timedelta(minutes=3)
        self.assertTrue(services.return_dark_entry(self.game, entry.pk, now=returned_at).ok)
        later = self.issued(self.a)                                   # после отмеченного возврата
        repeat = services.return_dark_entry(self.game, entry.pk)
        self.assertEqual(repeat.level, 'warn')
        later.refresh_from_db()
        self.assertEqual(later.status, 'issued')
        self.assertEqual(DarkEntry.objects.get(pk=entry.pk).returned_at, returned_at)
        nxt = services.issue_dark_entry(self.game, [self.a, self.b])
        services.return_dark_entry(self.game, nxt.pk)
        later.refresh_from_db()
        self.assertEqual((later.status, later.returned_entry_id), ('returned', nxt.pk))

    def test_other_game_entry_is_refused(self):
        other = new_game('OTHER')
        entry = services.issue_dark_entry(other, list(other.players.all()[:2]))
        self.issued(self.a)
        self.assertEqual(services.return_dark_entry(self.game, entry.pk).level, 'bad')
        self.assertEqual(services.return_dark_entry(self.game, 'x').level, 'bad')
        self.assertIsNone(DarkEntry.objects.get(pk=entry.pk).returned_at)
        self.assertEqual(self.loan(self.a).status, 'issued')

    def test_later_requests_do_not_extend_issued_radio(self):
        loan = self.issued(self.a, minutes_ago=30)
        self.a.cards = 2
        self.a.save()
        services.buy(self.a, 'radio')
        services.issue_radio(self.game, self.a)
        loan.refresh_from_db()
        self.assertEqual(loan.issued_at, self.loan(self.a).issued_at)
        entry = services.issue_dark_entry(self.game, [self.a])
        services.return_dark_entry(self.game, entry.pk)
        self.assertEqual((self.loan(self.a).status, self.reload(self.a).cards), ('returned', 2))

    def test_early_return_releases_buffer_and_ends_dark(self):
        entry = services.issue_dark_entry(self.game, [self.a, self.b], now=timezone.now() - timedelta(minutes=1))
        self.assertEqual(services.active_dark_entry(self.a), entry)
        services.sync_fragments(self.a)
        self.assertFalse(self.a.fragments.filter(trigger=f'dark:{entry.pk}').exists())
        outcome = services.return_dark_entry(self.game, entry.pk)
        self.assertEqual(outcome.payload, '')
        self.assertIsNone(services.active_dark_entry(self.a))
        services.sync_fragments(self.a)
        self.assertTrue(self.a.fragments.filter(trigger=f'dark:{entry.pk}').exists())

    def test_paused_game_gets_no_buffer_after_return(self):
        entry = services.issue_dark_entry(self.game, [self.a], now=timezone.now() - timedelta(minutes=1))
        services.pause_game(self.game)
        services.return_dark_entry(self.game, entry.pk)
        services.sync_fragments(self.a)
        self.assertFalse(FragmentDelivery.objects.filter(trigger=f'dark:{entry.pk}').exists())

    def test_auto_buffer_after_window_without_return(self):
        entry = services.issue_dark_entry(self.game, [self.a], now=timezone.now() - timedelta(minutes=30))
        services.sync_fragments(self.a)
        self.assertTrue(self.a.fragments.filter(trigger=f'dark:{entry.pk}').exists())
        self.assertIsNone(DarkEntry.objects.get(pk=entry.pk).returned_at)

    def test_master_panel_dark_return_and_context(self):
        master = staff_client(self.client_class)
        entry = services.issue_dark_entry(self.game, [self.a, self.b], now=timezone.now() - timedelta(minutes=30))
        self.issued(self.a)
        services.buy(self.c, 'radio')
        page = master.get(reverse('ls:master_game', args=[self.game.pk]))
        self.assertEqual([loan.player for loan in page.context['radio_loans']], [self.a, self.c])
        shown = next(e for e in page.context['dark_entries'] if e.pk == entry.pk)
        self.assertTrue(shown.needs_return and shown.overdue)
        self.assertEqual(shown.radio_holders, [self.a])
        master.post(reverse('ls:master_action', args=[self.game.pk]), {'op': 'dark_return', 'entry': entry.pk})
        self.assertEqual(self.loan(self.a).status, 'returned')
        page = master.get(reverse('ls:master_game', args=[self.game.pk]))
        shown = next(e for e in page.context['dark_entries'] if e.pk == entry.pk)
        self.assertFalse(shown.needs_return)
        self.assertEqual([loan.player for loan in page.context['radio_loans']], [self.c])


# --- Без веб-эфира ----------------------------------------------------------------

class NoWebChatTests(Base):
    def test_master_archive_uses_fault_access_label(self):
        ArchiveOpen.objects.create(player=self.a, code='6060', via='card')
        master = staff_client(self.client_class)
        response = master.get(reverse('ls:master_player', args=[self.game.pk, self.a.pk]))
        self.assertEqual(response.context['archive_opens'][0]['via'], 'ошибочный допуск')

    def test_radio_page_has_no_chat(self):
        RadioMessage.objects.create(game=self.game, player=self.b, text='Прежний эфир')
        self.issued(self.a)
        login(self.client, self.game, self.a)
        self.client.post(reverse('ls:radio'), {'text': 'Слышу вас'})
        self.assertEqual(RadioMessage.objects.count(), 1)
        page = self.client.get(reverse('ls:radio'))
        self.assertEqual(page.context['radio_status'], 'issued')
        self.assertNotIn('items', page.context)
        self.assertNotContains(page, 'Прежний эфир')
        self.assertNotContains(page, 'Слышу вас')
        self.assertEqual([loan.status for loan in page.context['radio_history']], ['issued'])

    def test_legacy_radio_level_is_inactive(self):
        self.a.radio_level = 2
        self.a.save()
        login(self.client, self.game, self.a)
        for name in ('ls:post', 'ls:cards', 'ls:radio', 'ls:help'):
            response = self.client.get(reverse(name))
            self.assertEqual(response.context['radio_status'], 'none', name)
            self.assertFalse(response.context['has_radio'], name)

    def test_finale_master_radio_ops(self):
        master = staff_client(self.client_class)
        url = reverse('ls:master_finale', args=[self.game.pk])
        master.post(url, {'op': 'radio_grant', 'player': self.a.pk})
        self.assertEqual((self.loan(self.a).status, self.loan(self.a).paid), ('pending', False))
        master.post(url, {'op': 'radio_grant_all'})
        self.assertEqual(RadioLoan.objects.filter(status='pending').count(), len(self.players))
        page = master.get(url)
        self.assertEqual({r['radio_status'] for r in page.context['rows']}, {'pending'})
        services.finale_transition(self.game, 'closed', 'open')
        services.finale_transition(self.game, 'open', 'locked')
        services.finale_transition(self.game, 'locked', 'resolved')
        RadioLoan.objects.all().delete()
        self.assertEqual(services.grant_radio_request(self.game).level, 'warn')
        self.assertFalse(RadioLoan.objects.exists())
