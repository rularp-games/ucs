"""Дополнительная работа (`ls.practice`): добровольный тренажёр повышенной ступени.

Проверяется через настоящие представления и тестовый клиент Django (не живой прогон на устройстве):
доступ по пределу этапа и автоматике во всех шести ветках, отсутствие побочных эффектов (проценты,
автоматика, допуски, журнал попыток, фрагменты, рация), неучастие в скрытой страховке и паузе
перекалибровки, одна выданная задача на refresh и второй браузер, повтор POST, закрытие до старта,
на паузе и в финале, и то, что основной поток сам в дополнительную работу не ведёт.
"""

import itertools
import re
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from . import engine, practice, services, views
from .models import Player, RadioLoan, TaskAttempt
from .tests import at_minute, solve_move

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
KEY = practice.task_key


def solve(param: str, task: dict) -> dict:
    """Верный ответ на задачу, собранный по правилам движка (для «Строя» — честная запись нажатий)."""
    if param == 'nav':
        return {'answer': ','.join(engine.nav_expected(task))}
    if param == 'move':
        return {'record': engine.encode_move_record(solve_move(task['physics']))}
    if param == 'parts':
        state = ''.join('1' if v else '0' for v in engine.parts_target(task))
        return {'answer': state, 'missing': ','.join(str(n) for n in sorted(engine.phantom_items(task)))}
    if param == 'sense':
        return {'answer': ';'.join(f'{x}:{y}' for x, y in task['targets'])}
    if param == 'fire':
        if task['short']:
            bad = engine.violations(task['criteria'], task['targets'][0])
            return {'answer': 'confirm' if not bad else f'reject:{sorted(bad)[0]}'}
        return {'answer': engine.fire_expected(task)}
    if task.get('options'):
        return {'answer': 'o%d' % next(i for i, o in enumerate(task['options']) if engine.energy_valid(task, o))}
    combos = itertools.product(range(engine.ENERGY_MAX_LEVEL + 1), repeat=len(task['systems']))
    return {'answer': ','.join(map(str, next(list(c) for c in combos if engine.energy_valid(task, list(c)))))}


def main_html(response) -> str:
    return response.content.decode().split('<main', 1)[1].split('</main>', 1)[0]


class PracticeBase(TestCase):
    def setUp(self):
        self.game = services.create_game('OW', 'ow-test', 'game', 3)
        self.player = Player.objects.filter(game=self.game).order_by('id').first()
        self.client.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        at_minute(self.game, 20)

    def sync(self, **values):
        self.player.refresh_from_db()
        for key in engine.PARAMS:
            self.player.set_sync(key, values.get(key, 0))
        self.player.save()

    def url(self, param):
        return reverse('ls:practice', args=[param])

    def tasks(self):
        self.player.refresh_from_db()
        return self.player.tasks

    def open_task(self, param, client=None):
        response = (client or self.client).get(self.url(param))
        self.assertEqual(response.status_code, 200, param)
        return response, self.tasks()[KEY(param)]

    def snapshot(self):
        p = Player.objects.get(pk=self.player.pk)
        return {
            'sync': p.sync_values(), 'cards': p.cards, 'fire_granted': p.fire_granted,
            'evade_granted': p.evade_granted, 'attempts': TaskAttempt.objects.filter(player=p).count(),
            'fragments': p.fragments.count(), 'purchases': p.purchases.count(),
            'radio': RadioLoan.objects.filter(player=p).count(), 'archive': p.archive_opens.count(),
            'normal_tasks': {k: v for k, v in p.tasks.items() if not k.startswith(practice.KEY_PREFIX)},
        }

    def answer(self, param, data=None, task=None):
        task = task or self.tasks()[KEY(param)]
        if param == 'move':
            stored = self.tasks()
            stored[KEY(param)]['issued_at'] = time.time() - task['seconds'] - 1
            Player.objects.filter(pk=self.player.pk).update(tasks=stored)
        data = dict(solve(param, task) if data is None else data)
        data.setdefault('practice', task['practice_id'])
        return self.client.post(self.url(param), data)


class SixBranchTests(PracticeBase):
    def check_branch(self, param, level):
        before = self.snapshot()
        response, task = self.open_task(param)
        html = response.content.decode()
        self.assertIs(task['extra'], True, param)
        self.assertIs(task['practice'], True)
        self.assertIn('Повышенная ступень.', html)
        self.assertIn(task['extra_text'], html)
        self.assertIn('id="practice-note"', html)
        self.assertNotIn('name="action" value="refuse"', html)
        self.assertNotIn('Инструкция', main_html(response))
        self.assertIn(f"input.value = '{task['practice_id']}'", html)
        self.assertIn(task['level'], practice.FORMS)
        self.assertLessEqual(task['stage'], 2)
        result = self.answer(param, task=task)
        self.assertEqual(result.status_code, 200, param)
        self.assertEqual(result.context['kind'], 'done', param)
        text = main_html(result)
        self.assertIn('Условие выполнено', text)
        self.assertNotIn('Провал', text)
        self.assertNotIn('Выполнено', text)
        self.assertNotIn(KEY(param), self.tasks())
        self.assertEqual(self.snapshot(), before, param)
        self.player.refresh_from_db()
        self.assertEqual(self.player.get_sync(param), level)

    def test_all_six_at_stage_cap(self):
        for param in engine.PARAMS:
            with self.subTest(param=param):
                self.sync(**{param: 50})
                self.check_branch(param, 50)

    def test_all_six_on_auto_at_ready_stage(self):
        at_minute(self.game, 80)
        for param in engine.PARAMS:
            with self.subTest(param=param):
                self.sync(**{param: 100})
                self.check_branch(param, 100)
                self.player.refresh_from_db()
                self.assertEqual(services.param_mode(self.player, param, self.game.game_minutes()), engine.MODE_AUTO)

    def test_short_form_at_75_on_faults(self):
        at_minute(self.game, 50)
        for param in engine.PARAMS:
            with self.subTest(param=param):
                self.sync(**{param: 75})
                response, task = self.open_task(param)
                self.assertEqual((task['level'], task['stage']), (75, 2))
                self.assertTrue(response.context['short'])
                self.assertEqual(self.answer(param, task=task).context['kind'], 'done')

    def test_wrong_answer_is_technical_and_free(self):
        self.sync(nav=50)
        before = self.snapshot()
        self.open_task('nav')
        result = self.answer('nav', {'answer': 'A1'})
        self.assertEqual(result.context['kind'], 'miss')
        text = main_html(result)
        self.assertIn('Ответ не совпал с условием', text)
        self.assertNotIn('Провал', text)
        self.assertNotIn('Перекалибровка', text)
        self.assertEqual(self.snapshot(), before)
        self.open_task('nav')
        empty = self.answer('nav', {'answer': ''})
        self.assertEqual(empty.context['kind'], 'empty')
        self.assertEqual(self.snapshot(), before)


class AccessTests(PracticeBase):
    def assertClosed(self, param):
        before = self.snapshot()
        response = self.client.get(self.url(param))
        self.assertRedirects(response, reverse('ls:post'), fetch_redirect_response=False)
        self.assertNotIn(KEY(param), self.tasks())
        self.client.post(self.url(param), {'answer': 'A1'})
        self.assertEqual(self.snapshot(), before)

    def test_limits_by_stage(self):
        cases = [(20, 0, False), (20, 25, False), (20, 50, True), (20, 75, True), (20, 100, True),
                 (50, 25, False), (50, 50, False), (50, 75, True), (50, 100, True),
                 (80, 50, False), (80, 75, False), (80, 100, True)]
        for minute, level, ok in cases:
            with self.subTest(minute=minute, level=level):
                at_minute(self.game, minute)
                self.sync(nav=level)
                if ok:
                    self.open_task('nav')
                else:
                    self.assertClosed('nav')
                offered = [o['key'] for o in practice.offers(Player.objects.get(pk=self.player.pk))]
                self.assertEqual('nav' in offered, ok)

    def test_closed_branches_not_bypassed(self):
        self.sync(nav=50)
        self.assertClosed('sense')            # до 45-й минуты восприятие закрыто
        self.sync(sense=25)
        self.assertClosed('fire')             # огонь без допуска закрыт
        self.assertClosed('sense')            # 25% ниже предела: обычная работа открыта
        self.assertEqual(self.client.get('/ls/post/practice/bogus/').status_code, 404)

    def test_before_start_pause_and_finale(self):
        self.sync(nav=50)
        self.game.started_at = None
        self.game.save()
        self.assertClosed('nav')
        self.assertEqual(practice.offers(Player.objects.get(pk=self.player.pk)), [])
        at_minute(self.game, 20)
        self.open_task('nav')
        services.pause_game(self.game)
        before = self.snapshot()
        task = self.tasks()[KEY('nav')]
        response = self.answer('nav', task=task)
        self.assertRedirects(response, reverse('ls:post'), fetch_redirect_response=False)
        self.assertEqual(self.snapshot(), before)
        self.assertIn(KEY('nav'), self.tasks())           # задача ждёт конца паузы
        self.assertNotIn('id="practice"', main_html(self.client.get(reverse('ls:post'))))
        services.resume_game(self.game)
        self.assertGreaterEqual(self.tasks()[KEY('nav')]['issued_at'], task['issued_at'])   # пауза сдвигает и её
        services.finale_transition(self.game, 'closed', 'open')
        response = self.answer('nav', task=task)
        self.assertRedirects(response, reverse('ls:finale'), fetch_redirect_response=False)
        response = self.client.get(self.url('nav'))
        self.assertRedirects(response, reverse('ls:finale'), fetch_redirect_response=False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(practice.offers(Player.objects.get(pk=self.player.pk)), [])

    def test_basis_change_drops_task(self):
        """Предел поднялся (новый этап): основная работа снова открыта, задача тренажёра снимается."""
        self.sync(nav=50)
        _, task = self.open_task('nav')
        at_minute(self.game, 50)
        before = self.snapshot()
        response = self.answer('nav', task=task)
        self.assertRedirects(response, reverse('ls:post'), fetch_redirect_response=False)
        self.assertNotIn(KEY('nav'), self.tasks())
        self.assertEqual(self.snapshot(), before)


class IsolationTests(PracticeBase):
    def test_refresh_and_second_browser_keep_one_task(self):
        self.sync(nav=50)
        _, first = self.open_task('nav')
        _, again = self.open_task('nav')
        other = Client()
        other.post(reverse('ls:login'), {'game_id': self.game.pk, 'player_id': self.player.pk})
        _, third = self.open_task('nav', client=other)
        self.assertEqual(first['practice_id'], again['practice_id'])
        self.assertEqual(first['practice_id'], third['practice_id'])
        self.assertEqual(first, third)

    def test_repeat_post_counts_once(self):
        self.sync(nav=50)
        _, task = self.open_task('nav')
        data = {**solve('nav', task), 'practice': task['practice_id']}
        first = self.client.post(self.url('nav'), data)
        self.assertEqual(first.context['kind'], 'done')
        before = self.snapshot()
        second = self.client.post(self.url('nav'), data)
        self.assertRedirects(second, self.url('nav'), fetch_redirect_response=False)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn(KEY('nav'), self.tasks())        # повтор не снял и не выдал задачу

    def test_stale_tab_does_not_take_current_task(self):
        self.sync(nav=50)
        _, task = self.open_task('nav')
        response = self.client.post(self.url('nav'), {**solve('nav', task), 'practice': 'deadbeef'})
        self.assertRedirects(response, self.url('nav'), fetch_redirect_response=False)
        self.assertEqual(self.tasks()[KEY('nav')]['practice_id'], task['practice_id'])

    def test_normal_and_practice_tasks_do_not_touch_each_other(self):
        self.sync(nav=50, move=25)
        self.client.get(reverse('ls:model', args=['nav']))          # обычная задача на пределе
        normal = self.tasks()['nav']
        _, task = self.open_task('nav')
        self.assertEqual(self.tasks()['nav'], normal)
        self.client.get(reverse('ls:model', args=['nav']))
        self.assertEqual(self.tasks()[KEY('nav')], task)
        self.assertEqual(self.answer('nav', task=task).context['kind'], 'done')
        self.assertEqual(self.tasks()['nav'], normal)
        self.client.post(self.url('nav'), {'action': 'skip'})
        self.assertEqual(self.tasks()['nav'], normal)

    def test_practice_post_to_normal_model_gives_nothing(self):
        """Ответ с полем `practice`, ушедший в обычную модель, не снимает обычную задачу и не даёт +25."""
        self.sync(nav=25)
        self.client.get(reverse('ls:model', args=['nav']))
        normal = self.tasks()['nav']
        before = self.snapshot()
        response = self.client.post(reverse('ls:model', args=['nav']),
                                    {'answer': ','.join(engine.nav_expected(normal)), 'practice': 'x'})
        self.assertRedirects(response, self.url('nav'), fetch_redirect_response=False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.tasks()['nav'], normal)

    def test_failures_not_in_hidden_assist_or_pause(self):
        self.sync(nav=50, move=25)
        for _ in range(4):
            self.open_task('nav')
            self.assertEqual(self.answer('nav', {'answer': 'A1'}).context['kind'], 'miss')
        self.player.refresh_from_db()
        self.assertEqual(TaskAttempt.objects.filter(player=self.player).count(), 0)
        self.assertEqual(services.pause_seconds(self.player, 'nav'), 0)
        response = self.client.get(reverse('ls:model', args=['nav']))
        self.assertTemplateNotUsed(response, 'ls/model_pause.html')
        # Обычные ошибки по «Движению» вперемешку с ошибками тренажёра: страховка считает только обычные,
        # третья обычная ошибка даёт автокалибровку как прежде; тренажёр не мешает и не помогает.
        for n in range(3):
            self.client.get(reverse('ls:model', args=['move']))
            with mock.patch.object(views, '_check_task', return_value=(False, '')), \
                    mock.patch.object(engine, 'usable_attempt', return_value=True):
                self.client.post(reverse('ls:model', args=['move']), {'record': 'N1'})
            TaskAttempt.objects.filter(player=self.player).update(created_at=timezone.now() - timedelta(minutes=5))
            if n < 2:
                self.player.refresh_from_db()
                self.assertEqual(self.player.sync_move, 25)
                self.open_task('nav')
                self.assertEqual(self.answer('nav', {'answer': 'A1'}).context['kind'], 'miss')
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_move, 50)
        self.assertEqual(self.player.sync_nav, 50)
        self.assertEqual(TaskAttempt.objects.filter(player=self.player).count(), 3)
        self.assertFalse(TaskAttempt.objects.filter(player=self.player, param='nav').exists())

    def test_skip_and_leave_are_free(self):
        self.sync(nav=100)
        _, task = self.open_task('nav')
        before = self.snapshot()
        response = self.client.post(self.url('nav'), {'action': 'skip', 'practice': task['practice_id']})
        self.assertRedirects(response, self.url('nav'), fetch_redirect_response=False)
        self.assertNotIn(KEY('nav'), self.tasks())
        _, fresh = self.open_task('nav')
        self.assertNotEqual(fresh['practice_id'], task['practice_id'])
        refuse = self.client.post(self.url('nav'), {'action': 'refuse', 'practice': fresh['practice_id']})
        self.assertEqual(refuse.context['kind'], 'empty')           # отказа в тренажёре нет
        after = self.snapshot()
        self.assertEqual(after, before)
        self.assertEqual(after['sync']['nav'], 100)
        self.assertEqual(self.client.get(reverse('ls:post')).status_code, 200)


class EntryTests(PracticeBase):
    def test_post_offers_only_eligible_and_keeps_recommendation(self):
        self.sync(nav=50, move=25)
        html = main_html(self.client.get(reverse('ls:post')))
        self.assertIn('id="practice"', html)
        self.assertIn(self.url('nav'), html)
        self.assertNotIn(self.url('move'), html)
        self.assertIn('не нужно\n    для допуска и дальнейшего участия', html)
        self.assertNotIn('id="practice" open', html)                        # есть обычная работа
        nxt = html.split('Следующая операция', 1)[1].split('</a>', 1)[0]
        self.assertIn(reverse('ls:model', args=['move']), nxt)
        self.assertNotIn('/practice/', nxt)

    def test_post_opens_offer_when_no_regular_work(self):
        self.sync(nav=50, move=50, parts=50, energy=100)
        html = main_html(self.client.get(reverse('ls:post')))
        self.assertIn('id="practice" open', html)
        for param in ('nav', 'move', 'parts', 'energy'):
            self.assertIn(self.url(param), html)
        self.assertNotIn(self.url('sense'), html)

    def test_no_offer_for_beginner(self):
        self.sync(nav=25)
        self.assertNotIn('id="practice"', main_html(self.client.get(reverse('ls:post'))))

    def test_result_flow_keeps_next_regular_work(self):
        """Ветка дошла до предела: «Следующая задача» ведёт в другую обычную ветку, тренажёр — отдельно."""
        self.sync(nav=25, move=25)
        self.client.get(reverse('ls:model', args=['nav']))
        with mock.patch.object(views, '_check_task', return_value=(True, '')):
            response = self.client.post(reverse('ls:model', args=['nav']), {'answer': 'A1'})
        flow = response.context['flow']
        self.assertEqual(flow['next']['key'], 'move')
        html = main_html(response)
        self.assertIn(f'id="next" href="{reverse("ls:model", args=["move"])}"', html)
        self.assertIn('id="practice-offer"', html)
        self.assertLess(html.index('id="next"'), html.index('id="practice-offer"'))
        self.assertNotIn(KEY('nav'), self.tasks())                    # сам тренажёр не выдан

    def test_result_without_offer_while_branch_live(self):
        self.sync(nav=0)
        self.client.get(reverse('ls:model', args=['nav']))
        with mock.patch.object(views, '_check_task', return_value=(True, '')):
            response = self.client.post(reverse('ls:model', args=['nav']), {'answer': 'A1'})
        self.assertTrue(response.context['flow']['same'])
        self.assertNotIn('practice-offer', main_html(response))

    def test_model_pages_link_to_practice(self):
        self.sync(nav=100, move=50, parts=25)
        self.assertIn(self.url('nav'), main_html(self.client.get(reverse('ls:model', args=['nav']))))
        self.assertIn(self.url('move'), main_html(self.client.get(reverse('ls:model', args=['move']))))
        self.assertNotIn('/practice/', main_html(self.client.get(reverse('ls:model', args=['parts']))))
        self.assertNotIn(KEY('nav'), self.tasks())

    def test_practice_result_points_to_regular_work_first(self):
        self.sync(nav=50, move=25)
        self.open_task('nav')
        response = self.answer('nav', {'answer': 'A1'})
        self.assertEqual(response.context['normal_next']['key'], 'move')
        html = main_html(response)
        self.assertLess(html.index('id="next"'), html.index('id="practice-again"'))


class PlanTests(TestCase):
    """Уровень и этап генератора: всегда повышенная ступень (50/75, не выше «Сбоев»), зерно разное."""

    class FakeGame:
        pk = 7

        @staticmethod
        def game_minutes():
            return 80.0

    def test_plan(self):
        import random
        rng = random.Random(1)
        self.assertEqual(practice.plan(50, 1, rng), (50, 1))
        self.assertEqual(practice.plan(75, 2, rng), (75, 2))
        self.assertEqual(practice.plan(75, 1, rng), (75, 1))
        forms = {practice.plan(100, 3, rng) for _ in range(40)}
        self.assertEqual(forms, {(50, 2), (75, 2)})

    def test_generate_all_branches_extra_and_solvable(self):
        import random
        for param in engine.PARAMS:
            ids, seeds = set(), set()
            for n in range(8):
                found = {'level': 100, 'stage': 3, 'auto': True}
                task = practice.generate(param, found, self.FakeGame, time.time(), random.Random(n))
                self.assertIs(task.get('extra'), True, (param, n))
                self.assertEqual((task['basis_level'], task['basis_stage']), (100, 3))
                ids.add(task['practice_id'])
                seeds.add(repr(sorted((k, repr(v)) for k, v in task.items()
                                      if k not in ('practice_id', 'issued_at'))))
                if param != 'move':
                    ok, _ = views._check_task(param, task, solve(param, task), time.time())
                    self.assertTrue(ok, (param, n))
            self.assertEqual(len(ids), 8)
            self.assertGreater(len(seeds), 4, param)


class NarrowScreenTests(TestCase):
    WIDE = re.compile(r'(?<![-\w])(?:min-)?width:\s*(\d{3,})px')

    def test_no_wide_fixed_widths(self):
        for name in ('practice_result.html', 'model_base.html', 'post.html'):
            style = (TEMPLATES / name).read_text().split('{% block style %}', 1)[1].split('{% endblock %}', 1)[0]
            for value in self.WIDE.findall(style):
                self.assertLessEqual(int(value), 288, name)
            self.assertNotIn('nowrap', style, name)
        base = (TEMPLATES / 'model_base.html').read_text()
        self.assertIn('.practice-leave form, .practice-leave form button, .practice-leave .btn { flex: 1 1 100%;', base)
