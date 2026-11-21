"""Путь игрока после ответа: «Следующая задача» ведёт в живую ветку, журнал читается как сбой."""

import re
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from . import engine, services, views
from .models import Finale, TaskAttempt
from .test_ux import UxBase
from .tests import at_minute

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'ls'
NOTICE = 'Обнаружены ошибочные записи журнала. Пожалуйста, сообщите о них в координационный центр.'


def main_html(response) -> str:
    html = response.content.decode()
    return html.split('<main', 1)[1].split('</main>', 1)[0]


class FlowBase(UxBase):
    def setUp(self):
        super().setUp()
        at_minute(self.game, 20)

    def sync(self, **values):
        self.player.refresh_from_db()
        self.player.tasks = {}
        for key, value in values.items():
            self.player.set_sync(key, value)
        self.player.save()

    def answer(self, success=True, param='nav'):
        """Взять задачу и ответить на неё: исход задаётся явно, генераторы задач не важны."""
        url = reverse('ls:model', args=[param])
        self.client.get(url)
        with mock.patch.object(views, '_check_task', return_value=(success, '')), \
                mock.patch.object(engine, 'usable_attempt', return_value=True):
            return self.client.post(url, {'answer': 'A1'})

    def fail_recently(self, param, seconds_ago=5):
        """Провал по ветке `param` несколько секунд назад: ветка на перекалибровке."""
        self.player.refresh_from_db()
        TaskAttempt.objects.create(player=self.player, param=param, level=self.player.get_sync(param),
                                   success=False, stage=1, summary={},
                                   created_at=timezone.now() - timedelta(seconds=seconds_ago))

    def assert_next_to(self, response, param):
        flow = response.context['flow']
        self.assertFalse(flow['same'])
        self.assertEqual(flow['next']['key'], param)
        html = main_html(response)
        self.assertIn(f'id="next" href="{reverse("ls:model", args=[param])}"', html)
        self.assertIn('Следующая задача', html)
        self.assertIn(engine.PARAM_TITLES[param], html.split('id="next"', 1)[1])

    def assert_no_task_links(self, response):
        html = main_html(response)
        self.assertNotIn('id="next"', html)
        for param in engine.PARAMS:
            self.assertNotIn(reverse('ls:model', args=[param]), html)


class NextTaskTests(FlowBase):
    def test_ordinary_progress_keeps_the_same_branch(self):
        response = self.answer()
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 25)
        self.assertTrue(response.context['flow']['same'])
        self.assertIn(f'id="next" href="{reverse("ls:model", args=["nav"])}"', main_html(response))

    def test_fail_keeps_the_same_branch_with_pause(self):
        response = self.answer(success=False)
        self.assertEqual(response.context['kind'], 'fail')
        self.assertTrue(response.context['flow']['same'])
        self.assertEqual(response.context['pause'], 30)
        self.assertContains(response, 'id="pause-line"')

    def test_reaching_50_on_stage_one_leads_to_another_branch(self):
        self.sync(nav=25)
        response = self.answer()
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 50)
        self.assertContains(response, 'Предел калибровки на этом этапе')
        self.assertContains(response, 'Работа «Навигация» на пределе этапа.')
        self.assert_next_to(response, 'move')
        self.assertEqual(response.context['pause'], 0)

    def test_success_already_at_cap_leads_to_another_branch(self):
        self.sync(nav=50)
        response = self.answer()
        self.assertTrue(response.context['capped'])
        self.assert_next_to(response, 'move')

    def test_reaching_75_on_stage_two(self):
        at_minute(self.game, 60)
        self.sync(nav=50, move=75)
        response = self.answer()
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 75)
        self.assert_next_to(response, 'parts')

    def test_stage_two_below_cap_stays_on_branch(self):
        at_minute(self.game, 60)
        self.sync(nav=25)
        response = self.answer()
        self.assertTrue(response.context['flow']['same'])

    def test_reaching_automation_leads_to_another_branch(self):
        at_minute(self.game, 90)
        self.sync(nav=75)
        response = self.answer()
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 100)
        self.assertEqual(response.context['mode'], engine.MODE_AUTO)
        self.assertContains(response, 'Работа «Навигация» переведена на автоматику.')
        self.assert_next_to(response, 'move')

    def test_hidden_calibration_to_cap_leads_to_another_branch(self):
        self.sync(nav=25)
        for _ in range(3):
            response = self.answer(success=False)
            self.player.attempts.update(created_at=timezone.now() - timedelta(seconds=31))
        self.player.refresh_from_db()
        self.assertEqual(self.player.sync_nav, 50)
        self.assertEqual(response.context['kind'], 'calibration')
        self.assertContains(response, 'Калибровка скорректирована')
        self.assert_next_to(response, 'move')

    def test_hidden_calibration_below_cap_stays_on_branch(self):
        for _ in range(3):
            response = self.answer(success=False)
            self.player.attempts.update(created_at=timezone.now() - timedelta(seconds=31))
        self.assertEqual(response.context['kind'], 'calibration')
        self.assertTrue(response.context['flow']['same'])
        self.assertEqual(response.context['pause'], 0)

    def test_skips_capped_auto_closed_and_recalibrating_branches(self):
        self.sync(nav=25, move=50, parts=100, energy=0)
        self.fail_recently('energy')
        response = self.answer()
        flow = response.context['flow']
        self.assertIsNone(flow['next'])
        self.assertEqual(flow['waiting'], [{'title': 'Питание', 'pause': mock.ANY}])
        self.assertGreater(flow['waiting'][0]['pause'], 0)
        self.assert_no_task_links(response)
        self.assertContains(response, 'Доступных задач сейчас нет')
        self.assertContains(response, 'Перекалибровка: Питание —')

    def test_recalibration_over_gives_that_branch(self):
        self.sync(nav=25, move=50, parts=100, energy=0)
        self.fail_recently('energy', seconds_ago=31)
        response = self.answer()
        self.assert_next_to(response, 'energy')

    def test_opened_sense_is_offered_and_closed_fire_is_not(self):
        at_minute(self.game, 50)
        self.sync(nav=50, move=75, parts=75, energy=75)
        response = self.answer()
        self.assert_next_to(response, 'sense')
        self.assertEqual(services.param_mode(self.player, 'fire', self.game.game_minutes()), engine.MODE_CLOSED)

    def test_all_branches_exhausted_is_honest(self):
        self.sync(nav=25, move=50, parts=50, energy=50)
        response = self.answer()
        flow = response.context['flow']
        self.assertIsNone(flow['next'])
        self.assertTrue(flow['rises'])
        self.assert_no_task_links(response)
        html = main_html(response)
        self.assertIn('Доступных задач сейчас нет', html)
        self.assertIn('Предел поднимется со временем сеанса.', html)
        self.assertIn(f'href="{reverse("ls:post")}"', html)
        self.assertIn(f'href="{reverse("ls:known")}"', html)

    def test_all_on_automation(self):
        at_minute(self.game, 90)
        self.sync(nav=75, move=100, parts=100, energy=100, sense=100, fire=100)
        response = self.answer()
        self.assertFalse(response.context['flow']['rises'])
        self.assertContains(response, 'Открытые работы выполняет автоматика.')
        self.assert_no_task_links(response)

    def test_recommendation_matches_post(self):
        self.sync(nav=25, move=50)
        response = self.answer()
        post = self.client.get(reverse('ls:post'))
        from .templatetags.ls_ux import ux_works
        self.assertEqual(ux_works(post.context['params'], self.player)['next']['key'],
                         response.context['flow']['next']['key'])
        self.assertEqual(response.context['flow']['next']['key'], 'parts')

    def test_refusal_below_cap_stays_on_branch(self):
        self.sync(nav=50)
        url = reverse('ls:model', args=['nav'])
        self.client.get(url)
        response = self.client.post(url, {'action': 'refuse'})
        self.assertEqual(response.context['kind'], 'deviation')
        self.assertTrue(response.context['flow']['same'])


class StoppedGameTests(FlowBase):
    """Пауза и финал: страница итога не предлагает активных тренировок."""

    def result(self):
        request = RequestFactory().get('/')
        request.session = SessionStore()
        request._messages = FallbackStorage(request)
        request.player = self.player
        return views._model_result(request, 'nav', self.player.sync_values(), 'success')

    def test_paused_game(self):
        self.sync(nav=25)
        services.pause_game(self.game)
        response = self.result()
        html = main_html(response)
        self.assertIn(services.PAUSED.message, html)
        self.assertNotIn('id="next"', html)
        self.assertNotIn(reverse('ls:model', args=['nav']), html)
        self.assertNotIn(reverse('ls:model', args=['move']), html)

    def test_finale(self):
        self.sync(nav=50)
        Finale.objects.update_or_create(game=self.game, defaults={'phase': 'open'})
        html = main_html(self.result())
        self.assertIn(services.MANUAL.message, html)
        self.assertNotIn('id="next"', html)
        self.assertNotIn(reverse('ls:model', args=['move']), html)


class JournalNoticeTests(FlowBase):
    def test_notice_is_shown_and_optional_reading_kept(self):
        services.sync_fragments(self.player)
        response = self.client.get(reverse('ls:known'))
        html = main_html(response)
        self.assertIn('Системное уведомление', html)
        self.assertIn(NOTICE, html)
        self.assertIn('Читать не обязательно; записи не пропадают.', html)
        self.assertLess(html.index(NOTICE), html.index('Читать не обязательно'))

    def test_notice_has_no_request_button_or_channel(self):
        html = main_html(self.client.get(reverse('ls:known')))
        block = html.split('id="sys-alert"', 1)[1].split('</div>', 1)[0]
        for word in ('<a', '<form', '<button', 'href'):
            self.assertNotIn(word, block)
        self.assertNotIn('<form', html)

    def test_notice_hidden_on_empty_journal(self):
        text = (TEMPLATES / 'known.html').read_text()
        self.assertIn('main:not(:has(details.sec)) .sys-alert { display: none; }', text)
        self.assertIn("document.getElementById('sys-alert').hidden = true", text)

    def test_reading_does_not_remove_entries(self):
        services.sync_fragments(self.player)
        before = self.player.fragments.count()
        self.client.get(reverse('ls:known'))
        self.client.get(reverse('ls:known'))
        self.assertEqual(self.player.fragments.count(), before)


class NarrowScreenTests(FlowBase):
    """320 px: ни одной фиксированной ширины больше экрана, кнопка следующей задачи на всю ширину."""

    WIDE = re.compile(r'(?<![-\w])(?:min-)?width:\s*(\d{3,})px')

    def test_no_wide_fixed_widths(self):
        for name in ('known.html', 'model_result.html'):
            style = (TEMPLATES / name).read_text().split('{% block style %}', 1)[1].split('{% endblock %}', 1)[0]
            for value in self.WIDE.findall(style):
                self.assertLessEqual(int(value), 288, name)
            self.assertNotIn('nowrap', style, name)

    def test_next_button_wraps_its_caption(self):
        self.sync(nav=25)
        response = self.answer()
        style = response.content.decode()
        self.assertIn('.btn.go { width: 100%; flex-direction: column;', style)
        self.assertIn('<span class="go-sub">Движение · ', style)
