"""Тренировка: задачи шести работ без входа и вне игры.

Адрес `train/`: выбор ступени (0–75%), этапа и повышенной ступени, затем работы. Задачи те же, что в
игре (`engine.gen_*`), ответ проверяется той же серверной проверкой (`views._check_task`).

Изоляция от игры:

* вход не нужен, игрок и сеанс не используются; страницы не трогают `Player`, `Game` и журнал;
* настройки и выданные задачи лежат в сессии Django под ключом `ls-train` (сессии хранятся на
  сервере, ответ задачи в браузер не уходит);
* у задачи свой номер (`practice_id`): страница кладёт его в формы скрытым полем `practice`, и ответ
  из старой вкладки не снимает новую задачу;
* «Строй» и «Панель» собираются со случайным зерном зала, а не по сеансу.
"""

from __future__ import annotations

import random
import secrets
import time

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from . import engine, practice, views

SESSION_KEY = 'ls-train'
LEVELS = (0, 25, 50, 75)
STAGES = (1, 2, 3)
DEFAULTS = {'level': 0, 'stage': 1, 'extra': False}
STALE_TEXT = 'Эта задача уже сдана или заменена. Открыта новая.'


def _state(request) -> dict:
    state = request.session.get(SESSION_KEY) or {}
    settings = {**DEFAULTS, **(state.get('settings') or {})}
    return {'settings': settings, 'tasks': dict(state.get('tasks') or {})}


def _save(request, state: dict) -> None:
    request.session[SESSION_KEY] = state
    request.session.modified = True


def extra_allowed(level: int, stage: int) -> bool:
    """Повышенная ступень бывает у 50–75% на «Привыкании» и «Сбоях», как в игре (`engine._extra_on`)."""
    return level >= 50 and stage <= 2


def parse_settings(data) -> dict:
    """Настройки из формы; неизвестные значения заменяются значениями по умолчанию."""
    def pick(name, allowed):
        try:
            value = int(data.get(name, ''))
        except (TypeError, ValueError):
            return DEFAULTS[name]
        return value if value in allowed else DEFAULTS[name]

    level, stage = pick('level', LEVELS), pick('stage', STAGES)
    extra = data.get('extra') in ('1', 'on') and extra_allowed(level, stage)
    return {'level': level, 'stage': stage, 'extra': extra}


def generate(param: str, settings: dict, now: float, rng: random.Random | None = None) -> dict:
    """Новая задача по настройкам тренировки. Целиком на сервере, зерно случайное."""
    rng = rng or random.SystemRandom()
    level, stage, extra = settings['level'], settings['stage'], settings['extra']
    seed = rng.getrandbits(32)
    if param == 'nav':
        task = engine.gen_nav(seed, level, stage, extra=extra)
    elif param == 'move':
        task = engine.gen_move(seed, level, stage, now, rng.getrandbits(32), extra=extra)
    elif param == 'parts':
        task = engine.gen_parts(seed, level, stage, rng.getrandbits(32), extra=extra)
    elif param == 'sense':
        task = engine.gen_sense(seed, level, stage, extra=extra)
    elif param == 'energy':
        task = engine.gen_energy(seed, level, stage, extra=extra)
    else:
        task = engine.gen_fire(seed, level, stage, extra=extra)
    task.update({'level': level, 'stage': stage, 'issued_at': now, 'train': dict(settings),
                 'practice_id': secrets.token_hex(8)})
    return task


def _base(context: dict) -> dict:
    """Общие поля страниц тренировки: без игрока шапка показывает вход, справку и тренировку."""
    return {'player': None, 'active': 'train', **context}


@never_cache
def train_index(request):
    """Выбор настроек и работы. GET с параметрами формы сохраняет настройки; смена настроек снимает
    выданные задачи, чтобы следующая задача была уже по новым правилам."""
    state = _state(request)
    if request.GET.get('set'):
        settings = parse_settings(request.GET)
        if settings != state['settings']:
            state = {'settings': settings, 'tasks': {}}
            _save(request, state)
        return redirect('ls:train')
    settings = state['settings']
    works = [{'key': k, 'title': engine.PARAM_TITLES[k], 'model': engine.MODEL_TITLES[k]} for k in engine.PARAMS]
    return render(request, 'ls/train_index.html', _base({
        'settings': settings,
        'levels': LEVELS,
        'stages': [(n, engine.STAGE_TITLES[n]) for n in STAGES],
        'works': works,
    }))


def _task_context(param: str, task: dict, now: float) -> dict:
    return practice._task_context(param, task, now)


@never_cache
def train(request, param):
    """Задача тренировки. GET — задача, POST — ответ (`action=skip` — другая задача)."""
    if param not in engine.PARAMS:
        raise Http404
    state = _state(request)
    settings = state['settings']

    if request.method == 'POST':
        task = state['tasks'].get(param)
        if request.POST.get('action') == 'skip':
            state['tasks'].pop(param, None)
            _save(request, state)
            return redirect('ls:train_model', param=param)
        sent_id = request.POST.get('practice', '')
        if task is None or (sent_id and task.get('practice_id') != sent_id):
            messages.info(request, STALE_TEXT)
            return redirect('ls:train_model', param=param)
        state['tasks'].pop(param)
        _save(request, state)
        now = time.time()
        success, note = views._check_task(param, task, request.POST, now)
        if success:
            kind = 'done'
        elif engine.usable_attempt(task, request.POST, now - task['issued_at']):
            kind = 'miss'
        else:
            kind = 'empty'
        return render(request, 'ls/train_result.html', _base({
            'param': param,
            'param_title': engine.PARAM_TITLES[param],
            'model_title': engine.MODEL_TITLES[param],
            'kind': kind,
            'note': practice._note(param, note),
            'settings': task.get('train') or settings,
            'stage_title': engine.STAGE_TITLES[task['stage']],
        }))

    now = time.time()
    task = state['tasks'].get(param)
    if not task or task.get('train') != settings:
        task = generate(param, settings, now)
        state['tasks'][param] = task
        _save(request, state)
    level = settings['level']
    context = _base({
        'param': param,
        'param_title': engine.PARAM_TITLES[param],
        'model_title': engine.MODEL_TITLES[param],
        'value': level,
        'mode': engine.MODE_INSTRUCTION if level < 50 else engine.MODE_SHORT if level >= 75 else engine.MODE_FULL,
        'auto': False,
        'instruction': level < 50,
        'short': level >= 75,
        'stage_cap': engine.stage_cap(settings['stage']),
        'capped': False,
        'train': True,
        'practice_id': task['practice_id'],
        'stage_title': engine.STAGE_TITLES[settings['stage']],
        'task': task,
    })
    context.update(_task_context(param, task, now))
    return render(request, f'ls/model_{param}.html', context)
