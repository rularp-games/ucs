"""Дополнительная работа: добровольный тренажёр повышенной ступени для веток на пределе этапа и на автоматике.

Работа открывается по ветке, когда основная работа по ней исчерпана: открытая ветка на пределе этапа
(50% на «Привыкании», 75% на «Сбоях») или на автоматике (100%). Закрытые ветки (восприятие до 45-й минуты,
огонь без допуска) не открываются. До старта, на паузе и после открытия финала работа закрыта.

Изоляция от основной работы:

* свой адрес `post/practice/<param>/`; формы моделей без `action` отправляются туда же, откуда открыты;
* задача лежит в `Player.tasks` под ключом `practice:<param>`: обычные задачи (`Player.tasks[param]`)
  её не видят, она — их; пауза сеанса сдвигает её `issued_at`, как и у обычных задач;
* у задачи свой номер (`practice_id`): страница кладёт его в формы скрытым полем `practice`; обычная модель
  отвергает отправку с этим полем, не трогая свою задачу;
* ответ ничего не записывает, кроме снятия задачи: нет `TaskAttempt`, процентов, автоматики, допусков,
  фрагментов. Поэтому попытки не входят ни в скрытую страховку трёх ошибок, ни в паузу перекалибровки.

Задача берётся из готовых генераторов с флагом `extra` (`engine.gen_*`): форма полной (50%) или
сокращённой (75%) задачи плюс одно новое правило, названное на экране. На «Готовности» флаг генераторов
не действует, поэтому задача собирается по правилам «Сбоев». На автоматике форма выбирается случайно —
полная или сокращённая, зерно случайное.
"""

from __future__ import annotations

import random
import secrets
import time

from django.contrib import messages
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache

from . import engine, services, views
from .models import Player

KEY_PREFIX = 'practice:'
FORMS = (50, 75)            # полная и сокращённая форма повышенной ступени

INTRO = ('Основной этап по этой работе выполнен. Дополнительная калибровка — по желанию: она не нужна '
         'для допуска и дальнейшего участия, проценты, автоматику и допуски не меняет. Бросить можно '
         'в любой момент без последствий.')
CLOSED_TEXT = 'Дополнительная калибровка «{title}» сейчас недоступна: основная работа по ветке открыта или ветка закрыта.'
STALE_TEXT = 'Эта задача уже сдана или заменена. Открыта текущая.'


def task_key(param: str) -> str:
    return KEY_PREFIX + param


def basis(player: Player, param: str, minutes: float | None) -> dict | None:
    """Основание дополнительной работы по ветке или None, если её нет.

    Есть, когда ветка открыта (`param_mode` с ручным допуском к огню) и основная работа по ней
    исчерпана: автоматика или уровень не ниже потолка этапа. Ступени с инструкцией (0–25%) сюда не
    попадают: потолок этапа не ниже 50%. Паузу, старт и финал проверяет `closed_reason`."""
    if param not in engine.PARAMS:
        return None
    mode = services.param_mode(player, param, minutes)
    if mode == engine.MODE_CLOSED:
        return None
    level = player.get_sync(param)
    stage = engine.stage(minutes)
    if mode != engine.MODE_AUTO and level < engine.stage_cap(stage):
        return None
    return {'level': level, 'stage': stage, 'auto': mode == engine.MODE_AUTO}


def closed_reason(game) -> services.Outcome | None:
    """Почему работа закрыта сейчас: до старта, пауза, финал. Те же правила, что у основной работы."""
    return services.actions_closed(game)


def offers(player: Player) -> list[dict]:
    """Ветки, по которым сейчас открыта дополнительная работа, для поста. Пусто, если работа закрыта."""
    if closed_reason(player.game):
        return []
    minutes = player.game.game_minutes()
    rows = []
    for key in engine.PARAMS:
        found = basis(player, key, minutes)
        if found is not None:
            rows.append({'key': key, 'title': engine.PARAM_TITLES[key], 'model': engine.MODEL_TITLES[key],
                         'auto': found['auto'], 'value': found['level']})
    return rows


def plan(level: int, stage_no: int, rng: random.Random) -> tuple[int, int]:
    """Уровень и этап для генератора повышенной ступени: флаг `extra` действует на 50–75% до «Сбоев»."""
    form = rng.choice(FORMS) if level >= engine.SYNC_MAX else min(level, FORMS[-1])
    return form, min(stage_no, 2)


def generate(param: str, found: dict, game, now: float, rng: random.Random | None = None, player=None) -> dict:
    """Новая задача повышенной ступени. Целиком на сервере; в задаче — основание, по которому выдана.
    `player` нужен «Строю»: уже встреченный игроком тип сбоя тяги называется по имени."""
    rng = rng or random.SystemRandom()
    level, stage = plan(found['level'], found['stage'], rng)
    seed = rng.getrandbits(32)
    minutes = game.game_minutes()
    if param == 'nav':
        task = engine.gen_nav(seed, level, stage, extra=True)
    elif param == 'move':
        task = engine.gen_move(seed, level, stage, now, engine.hall_seed(game.pk, minutes, 'move'), extra=True,
                               glitches_seen=services.move_glitches_seen(player) if player is not None else ())
    elif param == 'parts':
        task = engine.gen_parts(seed, level, stage, engine.hall_seed(game.pk, minutes, 'parts'), extra=True)
    elif param == 'sense':
        task = engine.gen_sense(seed, level, stage, extra=True)
    elif param == 'energy':
        task = engine.gen_energy(seed, level, stage, extra=True)
    else:
        task = engine.gen_fire(seed, level, stage, extra=True)
    task.update({'level': level, 'stage': stage, 'issued_at': now, 'practice': True,
                 'practice_id': secrets.token_hex(8),
                 'basis_level': found['level'], 'basis_stage': found['stage']})
    return task


def _fits(task: dict | None, found: dict) -> bool:
    return bool(task) and task.get('basis_level') == found['level'] and task.get('basis_stage') == found['stage']


def current_task(player: Player, param: str, found: dict, now: float) -> dict:
    """Выданная задача или новая. Новая — только если прежней нет или основание сменилось (уровень, этап).
    Обновление страницы и второй браузер получают ту же задачу."""
    key = task_key(param)
    with transaction.atomic():
        fresh = Player.objects.select_for_update().select_related('game').get(pk=player.pk)
        task = fresh.tasks.get(key)
        if not _fits(task, found):
            task = generate(param, found, fresh.game, now, player=fresh)
            fresh.tasks[key] = task
            fresh.save(update_fields=['tasks'])
    player.tasks = fresh.tasks
    return task


def take_task(player: Player, param: str, practice_id: str = '') -> dict | None:
    """Снять выданную задачу атомарно: один ответ на одну задачу, даже при двойной отправке.

    Если форма прислала номер задачи и он не совпал с выданной (вкладка со старой задачей), ничего не
    снимается. Без номера (страница без JavaScript) снимается текущая задача."""
    key = task_key(param)
    with transaction.atomic():
        fresh = Player.objects.select_for_update().get(pk=player.pk)
        task = fresh.tasks.get(key)
        if task is not None and practice_id and task.get('practice_id') != practice_id:
            task = None
        if task is not None:
            fresh.tasks.pop(key)
            fresh.save(update_fields=['tasks'])
    player.tasks = fresh.tasks
    return task


def drop_task(player: Player, param: str) -> None:
    """Убрать задачу дополнительной работы (бросить, сменить). Основные задачи не трогаются."""
    take_task(player, param)


def _task_context(param: str, task: dict, now: float) -> dict:
    if param == 'nav':
        return views._nav_context(task)
    if param == 'parts':
        return views._parts_context(task)
    if param == 'sense':
        return views._sense_context(task)
    if param == 'fire':
        return views._fire_context(task, now)
    if param == 'energy':
        return views._energy_context(task)
    return {}


def _note(param: str, note: str) -> str:
    """Строка итога без игровых последствий: «засчитано» основной работы здесь неуместно."""
    if param == 'fire':
        return note.replace(' Засчитано.', ' Ответ по критериям верный.')
    return note


def _normal_next(player: Player, minutes: float | None) -> dict | None:
    """Доступная основная работа (как «Следующая операция» поста), без веток на перекалибровке."""
    from .templatetags.ls_ux import ux_works

    rows = [r for r in views._param_rows(player, minutes)
            if r['mode'] in (engine.MODE_CLOSED, engine.MODE_AUTO) or r['capped']
            or not services.pause_seconds(player, r['key'])]
    return ux_works(rows)['next']


def _result(request, param: str, kind: str, note: str = ''):
    player = Player.objects.select_related('game').get(pk=request.player.pk)
    request.player = player
    minutes = player.game.game_minutes()
    stopped = closed_reason(player.game)
    found = None if stopped else basis(player, param, minutes)
    return views.render_player(request, 'ls/practice_result.html', {
        'param': param,
        'param_title': engine.PARAM_TITLES[param],
        'model_title': engine.MODEL_TITLES[param],
        'kind': kind,
        'note': _note(param, note),
        'value': player.get_sync(param),
        'mode': services.param_mode(player, param, minutes),
        'stopped': stopped.message if stopped else '',
        'again': found is not None,
        'normal_next': None if stopped else _normal_next(player, minutes),
        'active': 'post',
    })


@views.player_required
@views.finale_guard
@never_cache
def practice(request, param):
    """Дополнительная калибровка по ветке. GET — задача, POST — ответ (`action=skip` — сменить задачу).

    Ответ только показывает технический итог: ни процентов, ни журнала попыток, ни допусков."""
    if param not in engine.PARAMS:
        raise Http404
    player = request.player
    stopped = closed_reason(player.game)
    if stopped:
        views.flash(request, stopped)
        return redirect('ls:post')
    minutes = player.game.game_minutes()
    found = basis(player, param, minutes)
    title = engine.PARAM_TITLES[param]
    if found is None:
        drop_task(player, param)
        messages.info(request, CLOSED_TEXT.format(title=title))
        return redirect('ls:post')

    if request.method == 'POST':
        if request.POST.get('action') == 'skip':
            drop_task(player, param)
            return redirect('ls:practice', param=param)
        task = take_task(player, param, request.POST.get('practice', ''))
        if task is None:
            messages.info(request, STALE_TEXT)
            return redirect('ls:practice', param=param)
        if not _fits(task, found):
            return redirect('ls:practice', param=param)
        now = time.time()
        success, note = views._check_task(param, task, request.POST, now)
        if success:
            kind = 'done'
        elif engine.usable_attempt(task, request.POST, now - task['issued_at']):
            kind = 'miss'
        else:
            kind = 'empty'
        return _result(request, param, kind, note)

    now = time.time()
    task = current_task(player, param, found, now)
    context = {
        'param': param,
        'param_title': title,
        'model_title': engine.MODEL_TITLES[param],
        'value': found['level'],
        'mode': services.param_mode(player, param, minutes),
        'auto': False,
        'instruction': False,
        'short': task['level'] >= FORMS[-1],
        'stage_cap': engine.stage_cap(found['stage']),
        'capped': False,
        'practice': True,
        'practice_id': task['practice_id'],
        'practice_intro': INTRO,
        'task': task,
        'active': 'post',
    }
    context.update(_task_context(param, task, now))
    return views.render_player(request, f'ls/model_{param}.html', context)
