"""Тренировка (`ls.train`): задачи шести работ без входа и вне игры.

Через тестовый клиент Django: страницы открываются без входа, все сочетания ступени, этапа и
повышенной ступени дают задачу, ответ проверяется движком, ничего не пишется в базу, а игрок,
вошедший на пост, тренировкой не затрагивается.
"""

import itertools

from django.test import TestCase
from django.urls import reverse

from . import engine, services, train
from .models import Game, Player, TaskAttempt
from .test_optional_work import main_html, solve


class TrainTests(TestCase):
    def setUp(self):
        self.index = reverse('ls:train')

    def url(self, param):
        return reverse('ls:train_model', args=[param])

    def apply(self, level=0, stage=1, extra=False):
        data = {'set': '1', 'level': level, 'stage': stage}
        if extra:
            data['extra'] = '1'
        self.assertRedirects(self.client.get(self.index, data), self.index)

    def submit(self, param, task, data=None):
        """Ответ на выданную задачу. «Строй» засчитывается только после времени задачи: выдача сдвигается назад."""
        if param == 'move':
            session = self.client.session
            session[train.SESSION_KEY]['tasks'][param]['issued_at'] = task['issued_at'] - task['seconds'] - 1
            session.save()
        data = dict(solve(param, task) if data is None else data)
        data.setdefault('practice', task['practice_id'])
        return self.client.post(self.url(param), data)

    def task(self, param):
        self.assertEqual(self.client.get(self.url(param)).status_code, 200)
        return self.client.session[train.SESSION_KEY]['tasks'][param]

    def test_index_without_login(self):
        res = self.client.get(self.index)
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        for key in engine.PARAMS:
            self.assertIn(self.url(key), html)
        self.assertIn('Тренировка', html)
        self.assertNotIn('Выйти с поста', html)

    def test_login_page_links_to_training(self):
        self.assertContains(self.client.get(reverse('ls:login')), self.index)

    def test_every_setting_gives_a_task(self):
        for level, stage in itertools.product(train.LEVELS, train.STAGES):
            for extra in (False, True) if train.extra_allowed(level, stage) else (False,):
                self.apply(level, stage, extra)
                for param in engine.PARAMS:
                    with self.subTest(level=level, stage=stage, extra=extra, param=param):
                        res = self.client.get(self.url(param))
                        self.assertEqual(res.status_code, 200)
                        task = self.client.session[train.SESSION_KEY]['tasks'][param]
                        self.assertEqual((task['level'], task['stage']), (level, stage))
                        self.assertEqual(bool(task.get('extra')), extra)
                        html = main_html(res)
                        self.assertIn('id="train-note"', html)
                        self.assertNotIn('Отказаться от задачи', html)
                        self.assertNotIn(reverse('ls:post'), html)
                        self.assertEqual('id="instr"' in html, level < 50)

    def test_bad_settings_fall_back_to_defaults(self):
        self.apply(50, 2)
        self.client.get(self.index, {'set': '1', 'level': '40', 'stage': '9', 'extra': '1'})
        self.assertEqual(self.client.session[train.SESSION_KEY]['settings'], train.DEFAULTS)
        self.apply(0, 1, extra=True)                        # повышенная ступень только для 50–75%
        self.assertFalse(self.client.session[train.SESSION_KEY]['settings']['extra'])

    def test_refresh_keeps_task_and_new_settings_replace_it(self):
        first = self.task('nav')
        self.assertEqual(self.task('nav')['practice_id'], first['practice_id'])
        self.apply(50, 2)
        second = self.task('nav')
        self.assertNotEqual(second['practice_id'], first['practice_id'])
        self.assertEqual(second['level'], 50)

    def test_right_answer_is_accepted(self):
        for level, stage in ((0, 1), (25, 1), (50, 2), (75, 2)):
            self.apply(level, stage)
            for param in engine.PARAMS:
                with self.subTest(level=level, stage=stage, param=param):
                    task = self.task(param)
                    res = self.submit(param, task)
                    self.assertContains(res, 'Условие выполнено')
                    self.assertNotIn(param, self.client.session[train.SESSION_KEY]['tasks'])

    def test_wrong_and_empty_answers(self):
        task = self.task('nav')
        res = self.client.post(self.url('nav'), {'answer': 'A1,A1,A1,A1', 'practice': task['practice_id']})
        self.assertContains(res, 'Ответ не совпал с условием')
        task = self.task('nav')
        res = self.client.post(self.url('nav'), {'answer': '', 'practice': task['practice_id']})
        self.assertContains(res, 'Ответ не распознан')

    def test_skip_and_stale_tab(self):
        task = self.task('fire')
        self.assertRedirects(self.client.post(self.url('fire'), {'action': 'skip'}), self.url('fire'))
        fresh = self.task('fire')
        self.assertNotEqual(fresh['practice_id'], task['practice_id'])
        res = self.client.post(self.url('fire'), {'answer': 'x', 'practice': task['practice_id']}, follow=True)
        self.assertContains(res, train.STALE_TEXT)
        self.assertEqual(self.task('fire')['practice_id'], fresh['practice_id'])   # старая вкладка не сняла новую

    def test_unknown_work(self):
        self.assertEqual(self.client.get('/ls/train/nope/').status_code, 404)

    def test_nothing_written_and_player_untouched(self):
        game = services.create_game('Тр', 'train-test', 'game', 10, seed=1)
        player = Player.objects.filter(game=game).order_by('id').first()
        self.client.post(reverse('ls:login'), {'game_id': game.pk, 'player_id': player.pk})
        before = (Game.objects.count(), Player.objects.count(), TaskAttempt.objects.count())
        sync, tasks = player.sync_values(), dict(player.tasks)
        for param in engine.PARAMS:
            task = self.task(param)
            self.assertContains(self.submit(param, task), 'Условие выполнено')
        self.assertEqual((Game.objects.count(), Player.objects.count(), TaskAttempt.objects.count()), before)
        player.refresh_from_db()
        self.assertEqual((player.sync_values(), player.tasks), (sync, tasks))
        self.assertEqual(self.client.get(reverse('ls:post')).status_code, 200)   # вход на пост сохранился
