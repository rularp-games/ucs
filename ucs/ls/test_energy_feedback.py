"""Видимые условия питания и совпадение браузерных проверок с сервером."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase
from django.urls import reverse

from . import engine
from .test_ux import UxBase
from .views import _energy_context


class EnergyFeedbackPages(UxBase):
    def test_conditions_remain_visible_on_every_tier(self):
        self.start(80)
        for level in (0, 25, 50, 75):
            with self.subTest(level=level):
                self.set_sync('energy', level)
                response = self.client.get(reverse('ls:model', args=['energy']))
                self.assertTrue(response.context['live_check'])
                self.assertContains(response, 'Верхнего порога охлаждения нет')
                self.assertContains(response, 'Равенство допустимо')
                self.assertContains(response, 'включительно')
                self.assertContains(response, 'id="t-ready"')
                self.assertContains(response, 'id="energy-checks"')
                self.assertContains(response, 'data-requirement=')
                self.assertContains(response, 'требования сцены: ')

    def test_optional_link_is_in_the_same_checklist(self):
        task = engine.gen_energy(17, 50, 1, extra=True)
        checks = _energy_context(task)['energy_checks']
        self.assertEqual(len(checks), len(task['reqs']) + len(task['links']))
        self.assertEqual(checks[-1]['key'], task['links'][0][0])
        self.assertEqual(checks[-1]['other'], task['links'][0][1])


NODE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const results = input.cases.map(test => {
  const els = {};
  const el = id => els[id] || (els[id] = {textContent: '', className: '', value: '', addEventListener() {}});
  el('energy-checks').textContent = JSON.stringify(test.checks);
  el('energy-coefficients').textContent = JSON.stringify(test.coeffs);
  el('energy-option-values').textContent = JSON.stringify(test.options || []);
  const markers = test.checks.map(() => ({textContent: '', className: ''}));
  const rows = test.options ? [] : test.systems.map((key, i) => ({
    dataset: {key, radiator: key === 'radiators' ? '1' : '0'},
    querySelector(selector) { return selector === 'input:checked' ? {value: String(test.levels[i])} : el('now-' + key); },
    addEventListener() {}
  }));
  const form = el('answer-form');
  form.querySelector = () => test.selected == null ? null : {value: 'o' + test.selected};
  const document = {
    getElementById(id) { return id === 'submit-opt' && !test.options ? null : el(id); },
    querySelectorAll() { return rows; },
    querySelector(selector) { return markers[Number(selector.match(/\d+/)[0])]; }
  };
  vm.runInNewContext(input.script, {document});
  return {
    ready: el('t-ready').textContent,
    valid: el('t-ready').className === 'good',
    power: Number(el('t-power').textContent),
    heat: Number(el('t-heat').textContent),
    cooling: Number(el('t-cool').textContent),
    marks: markers.map(m => m.textContent),
    disabled: test.options ? el('submit-opt').disabled : false
  };
});
process.stdout.write(JSON.stringify(results));
"""


@skipUnless(shutil.which('node'), 'Для исполнения браузерного JavaScript нужен Node.js')
class EnergyFeedbackJavascript(SimpleTestCase):
    def task(self):
        return {
            'systems': ['container', 'sensors', 'radiators'],
            'power': {'container': 1, 'sensors': 1, 'radiators': 1},
            'heat': {'container': 1, 'sensors': 1, 'radiators': 0},
            'base_cool': 1, 'cool_per': 1, 'reserve': 0, 'fault': None,
            'floor': 3, 'budget': 4, 'tier': 1,
            'reqs': {'container': [1, None], 'sensors': [1, None]},
        }

    def execute(self, task, levels, options=False):
        context = _energy_context(task)
        cases = []
        for i, values in enumerate(levels):
            case = {'systems': task['systems'], 'levels': values,
                    'checks': context['energy_checks'], 'coeffs': context['coeffs']}
            if options:
                case.update(options=[dict(zip(task['systems'], v)) for v in levels], selected=i)
            cases.append(case)
        source = (Path(__file__).parent / 'templates/ls/model_energy.html').read_text()
        script = re.search(r'<script>([\s\S]*?)</script>', source).group(1)
        result = subprocess.run(
            [shutil.which('node'), '-e', NODE_HARNESS],
            input=json.dumps({'script': script, 'cases': cases}), text=True,
            capture_output=True, timeout=20, check=True,
        )
        return json.loads(result.stdout)

    def check_cases(self, task, levels, options=False):
        for values, result in zip(levels, self.execute(task, levels, options)):
            with self.subTest(levels=values, options=options):
                expected = engine.energy_eval(task, values)
                self.assertEqual(result['valid'], not expected['violations'])
                for field in ('power', 'heat', 'cooling'):
                    self.assertEqual(result[field], expected[field])
                self.assertTrue(all(mark in ('— выполнено', '— не выполнено') for mark in result['marks']))
                if options:
                    self.assertFalse(result['disabled'])

    def test_inclusive_boundaries_extra_cooling_and_failure_reasons(self):
        task = self.task()
        levels = [[1, 1, 1], [1, 1, 2], [1, 1, 0], [2, 1, 2], [1, 2, 0], [1, 0, 2]]
        self.check_cases(task, levels)
        result = self.execute(task, levels)
        self.assertTrue(result[0]['valid'])  # питание = нижней границе, тепло = охлаждению
        self.assertTrue(result[1]['valid'])  # питание = верхней границе, охлаждения больше нужного
        self.assertIn('до минимума', result[2]['ready'])
        self.assertIn('лимит питания', result[3]['ready'])
        self.assertIn('охлаждения', result[4]['ready'])
        self.assertIn('требования сцены', result[5]['ready'])

    def test_reserve_and_fault_are_included(self):
        task = self.task()
        task['reserve'] = 1
        self.check_cases(task, [[1, 1, 1], [1, 1, 2]])
        self.assertTrue(self.execute(task, [[1, 1, 2]])[0]['valid'])
        task['fault'] = 'sensors'
        self.check_cases(task, [[1, 1, 2], [1, 2, 1]])

    def test_links_and_prepared_options_use_the_same_rules(self):
        task = self.task()
        task['systems'].append('drive')
        task['power']['drive'] = task['heat']['drive'] = 0
        task['links'] = [['radiators', 'drive']]
        levels = [[1, 1, 1, 0], [1, 1, 1, 2], [1, 1, 2, 0], [1, 0, 2, 0]]
        self.check_cases(task, levels)
        self.check_cases(task, levels, options=True)
