"""Страницы игрока и панель мастера."""

from __future__ import annotations

import hashlib
import random
import time
from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.db.models import Count
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import engine, master_materials, schedule, services
from .entry_link import entry_link
from .loader import (DOSSIER_PART_TITLES, GENDERS, MEMORY_THEME_TITLES, ROSTER_MIN, SITUATIONS, ContentError,
                     available_contents, get_content)
from .models import FinaleClaim, Game, Player
from .services import LEVEL_BAD, LEVEL_OK

SESSION_KEY = 'ls_player_id'
DARK_LIMIT = 10

MODE_LABELS = {
    engine.MODE_CLOSED: 'закрыто',
    engine.MODE_INSTRUCTION: 'открыто',
    engine.MODE_FULL: 'открыто',
    engine.MODE_SHORT: 'открыто',
    engine.MODE_AUTO: 'автоматика',
}
MESSAGE_LEVELS = {
    LEVEL_OK: messages.SUCCESS,
    LEVEL_BAD: messages.ERROR,
}


# --- Общее для игрока -------------------------------------------------------

def player_required(view):
    """Пускает только вошедшего игрока; иначе на страницу входа."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        player_id = request.session.get(SESSION_KEY)
        player = Player.objects.select_related('game').filter(pk=player_id).first() if player_id else None
        if player is None:
            return redirect('ls:login')
        request.player = player
        return view(request, *args, **kwargs)

    return wrapper


def finale_guard(view):
    """Когда мастер открыл финал, обычные действия поста перехватываются экраном финала."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if services.finale_phase(request.player.game) != 'closed':
            return redirect('ls:finale')
        return view(request, *args, **kwargs)

    return wrapper


def flash(request, outcome: services.Outcome) -> None:
    """Сообщение об исходе действия. Текст пакета, если он есть, идёт отдельным блоком:
    игрок должен прочитать купленное сразу, не уходя на страницу «Что я знаю»."""
    messages.add_message(request, MESSAGE_LEVELS.get(outcome.level, messages.WARNING), outcome.message)
    if outcome.payload:
        messages.add_message(request, messages.INFO, outcome.payload, extra_tags='payload')


def render_player(request, template: str, context: dict | None = None, status: int = 200):
    """Отрисовка страницы поста: общие поля игрока добавляются ко всем страницам."""
    player = request.player
    base = {
        'player': player,
        'started': player.game.is_started,
        'in_finale': services.finale_phase(player.game) != 'closed',
    }
    base.update(context or {})
    return render(request, template, base, status=status)


def login_view(request):
    """Вход на пост: сеанс и игрок выбираются из списков, коды не вводятся.

    POST: `game_id`, `player_id`; игрок должен принадлежать выбранному сеансу.
    GET `?game=<id>` только предвыбирает сеанс (вариант без JavaScript) и не входит."""
    if request.session.get(SESSION_KEY) and Player.objects.filter(pk=request.session[SESSION_KEY]).exists():
        return redirect('ls:post')
    error = ''
    if request.method == 'POST':
        game_id = _login_id(request.POST.get('game_id'))
        player_id = _login_id(request.POST.get('player_id'))
        player = (
            Player.objects.filter(pk=player_id, game_id=game_id).first()
            if game_id and player_id else None
        )
        if player is not None:
            request.session.cycle_key()
            request.session[SESSION_KEY] = player.pk
            return redirect('ls:post')
        error = 'Нет такого сеанса или игрока.'
    else:
        game_id = _login_id(request.GET.get('game'))
    games = list(Game.objects.order_by('-created_at', '-id'))
    roster: dict[str, list[dict]] = {str(g.pk): [] for g in games}
    for p in Player.objects.order_by('game_id', 'position', 'id'):
        roster[str(p.game_id)].append({'id': p.pk, 'callsign': p.callsign})
    if len(games) == 1:
        game_id = games[0].pk
    selected = str(game_id) if game_id and str(game_id) in roster else ''
    return render(request, 'ls/login.html', {
        'error': error,
        'games': games,
        'roster': roster,
        'selected_game': selected,
        'selected_players': roster.get(selected, []),
        'entry': entry_link(request),
    })


@require_POST
def logout_view(request):
    request.session.pop(SESSION_KEY, None)
    return redirect('ls:login')


def _login_id(value) -> int | None:
    """Положительный id из формы входа или None: пустое, дробное, отрицательное,
    не ASCII-цифры и слишком длинное не проходят."""
    text = (value or '').strip()
    if not (0 < len(text) <= 9 and text.isascii() and text.isdigit()):
        return None
    return int(text) or None


def _session_player(request) -> Player | None:
    """Игрок действующей сессии или None (для страниц, открытых и без входа)."""
    player_id = request.session.get(SESSION_KEY)
    if not player_id:
        return None
    return Player.objects.select_related('game').filter(pk=player_id).first()


def _param_rows(player: Player, minutes: float | None) -> list[dict]:
    """Шесть параметров для поста: режим, значение и признак предела этапа (`capped`)."""
    values = player.sync_values()
    cap = services.stage_cap_of(player.game)
    rows = []
    for key in engine.PARAMS:
        mode = services.param_mode(player, key, minutes)
        rows.append({
            'key': key,
            'title': engine.PARAM_TITLES[key],
            'model': engine.MODEL_TITLES[key],
            'value': values[key],
            'mode': mode,
            'label': MODE_LABELS[mode],
            'capped': mode not in (engine.MODE_CLOSED, engine.MODE_AUTO) and values[key] >= cap,
        })
    return rows


@player_required
@finale_guard
def post(request):
    player = request.player
    services.sync_fragments(player)
    minutes = player.game.game_minutes()
    content = get_content(player.game.content_name)
    return render_player(request, 'ls/post.html', {
        'params': _param_rows(player, minutes),
        'stage_cap': services.stage_cap_of(player.game),
        'waiting': not player.game.is_started,
        'dark_entry': services.active_dark_entry(player),
        'unseen': services.unseen_fragments(player),
        'leak_message': services.LEAK_MESSAGE,
        'tech_note': services.lock_open(content.schedule.tech_note, minutes),
        'evade': services.evade_ok(player),
        'evade_sync': engine.EVADE_SYNC,
        'active': 'post',
    })


# --- Модели тренировок ------------------------------------------------------

NAV_CELL = 50          # клетка поля в единицах SVG
NAV_MARGIN = 34        # поле для подписей столбцов и строк
NAV_CARD_PAD = 0.45    # запас вокруг созвездия на карточке, клетки


def _field_context() -> dict:
    """Общая разметка книжного поля 8 × 11 (навигация и восприятие): клетки, подписи, размеры."""
    width, height = engine.NAV_COLS * NAV_CELL, engine.NAV_ROWS * NAV_CELL
    return {
        'cells': [{'label': engine.cell_label(c, r), 'x': c * NAV_CELL, 'y': r * NAV_CELL}
                  for r in range(engine.NAV_ROWS) for c in range(engine.NAV_COLS)],
        'cell': NAV_CELL,
        'width': width,
        'height': height,
        'margin': NAV_MARGIN,
        'view_w': width + NAV_MARGIN + 6,
        'view_h': height + NAV_MARGIN + 6,
        'col_labels': [{'text': chr(ord('A') + c), 'x': c * NAV_CELL + NAV_CELL // 2}
                       for c in range(engine.NAV_COLS)],
        'row_labels': [{'text': r + 1, 'y': r * NAV_CELL + NAV_CELL // 2 + 7}
                       for r in range(engine.NAV_ROWS)],
    }


def _nav_context(task: dict) -> dict:
    field = _field_context()
    cards = []
    for n, card in enumerate(task['cards']):
        extent = max(max(abs(x), abs(y)) for x, y in card['points']) + NAV_CARD_PAD
        size = round(2 * extent * NAV_CELL, 1)
        cards.append({
            'number': n + 1,
            'size': size,
            'half': round(size / 2, 1),
            # Карточка в масштабе 1:1 с полем: её ширина — доля ширины поля.
            'width_pct': round(100 * size / field['view_w'], 2),
            'points': [{'x': round(x * NAV_CELL, 1), 'y': round(y * NAV_CELL, 1)} for x, y in card['points']],
        })
    target = None
    if task['target']:
        t = task['target']
        cx, cy = (t['x'] + 0.5) * NAV_CELL, (t['y'] + 0.5) * NAV_CELL
        target = {'x': cx, 'y': cy, 'x2': cx + t['dx'] * NAV_CELL, 'y2': cy + t['dy'] * NAV_CELL,
                  'rx': cx - 9, 'ry': cy - 9, 'lx': min(cx + 12, NAV_CELL * (engine.NAV_COLS - 3)),
                  'ly': cy - 12 if cy > NAV_CELL else cy + 26}
    return {
        **field,
        'stars': [{'x': round(x * NAV_CELL, 1), 'y': round(y * NAV_CELL, 1)} for x, y in task['stars']],
        'highlight': [{'x': round(x * NAV_CELL, 1), 'y': round(y * NAV_CELL, 1)} for x, y in task['highlight']],
        'beacon_lines': [{'number': n + 1, 'text': text} for n, text in enumerate(task['beacon_text'])],
        'nav_cards': cards,
        'target_mark': target,
        'need': len(task['beacons']) + 1,
    }


def _sense_context(task: dict) -> dict:
    field = _field_context()
    frames = [[{'x': round(x * NAV_CELL, 1), 'y': round(y * NAV_CELL, 1), 'r': round(2.0 * k, 2)}
               for x, y, k in frame]
              for frame in task['frames']]
    return {
        **field,
        'frames': frames,
        'glow': task['glow'],
        'need': task['need'],
        'frame_ms': engine.SENSE_FRAME_MS,
    }


def _parts_context(task: dict) -> dict:
    switches = []
    for i, name in enumerate(task['switches']):
        words = engine.switch_words(name)
        switches.append({'index': i, 'name': name, 'on': task['initial'][i], 'on_word': words[2],
                         'off_word': words[3]})
    return {
        'switches': switches,
        'checklist': [{'index': n, 'label': item['label']} for n, item in enumerate(task['items'])],
    }


def _fire_context(task: dict, now: float) -> dict:
    targets = []
    for index, target in enumerate(task['targets']):
        targets.append({
            **target,
            'index': index,
            'number': index + 1,
            'code_text': target['code'] or 'нет',
        })
    reference = [
        {'klass': k, 'shapes': [{'key': s, 'title': engine.SHAPE_TITLES[s]}
                                for s in engine.SHAPES if engine.SHAPE_CLASS[s] == k]}
        for k in engine.KLASSES
    ]
    limit = task.get('time_limit')
    return {
        'targets': targets,
        'criteria_text': engine.criteria_text(task['criteria']),
        'reference': reference,
        'reasons': [{'key': r, 'title': engine.FIRE_REASON_TITLES[r]} for r in engine.FIRE_REASONS
                    if r != 'sector' or task['criteria']['sector']],
        'time_left': max(0, round(limit - (now - task['issued_at']))) if limit else None,
    }


def _energy_context(task: dict) -> dict:
    """Таблица «Контура»: точные итоги и видимые проверки ограничений на любой ступени."""
    rows = []
    for s in task['systems']:
        lo, hi = task['reqs'].get(s, [None, None])
        heat_real = task['heat'][s] + (1 if task['fault'] == s else 0)
        rows.append({'key': s, 'title': engine.ENERGY_TITLES[s], 'power': task['power'][s],
                     'heat': task['heat'][s], 'heat_real': heat_real, 'lo': lo if lo is not None else 0,
                     'hi': hi if hi is not None else engine.ENERGY_MAX_LEVEL,
                     'fault': task['fault'] == s, 'radiator': s == 'radiators'})
    options = []
    for i, levels in enumerate(task.get('options') or []):
        totals = engine.energy_eval(task, levels)
        options.append({'index': i, 'letter': 'АБВГ'[i],
                        'levels': [{'key': s, 'title': engine.ENERGY_TITLES[s], 'value': v}
                                   for s, v in zip(task['systems'], levels)],
                        'power': totals['power'], 'heat': totals['heat'], 'cooling': totals['cooling']})
    labels = iter(engine.energy_req_text(task))
    checks = [dict(key=s, lo=task['reqs'][s][0], hi=task['reqs'][s][1], label=next(labels))
              for s in task['systems'] if s in task['reqs']]
    checks.extend(dict(key=a, other=b, label=next(labels)) for a, b in task.get('links', ()))
    return {
        'rows': rows,
        'reqs': engine.energy_req_text(task),
        'energy_checks': checks,
        'fault_title': engine.ENERGY_TITLES[task['fault']] if task['fault'] else '',
        'live': True,                       # счётчики шины и тепла есть всегда
        'live_check': True,
        'coeffs': {
            'power': {s: task['power'][s] for s in task['systems']},
            'heat': {r['key']: r['heat_real'] for r in rows},
            'base_cool': task['base_cool'], 'cool_per': task['cool_per'],
            'floor': task['floor'], 'budget': task['budget'], 'reserve': task['reserve'],
        },
        'energy_options': options,
        'energy_option_values': [dict(zip(task['systems'], values)) for values in task.get('options', ())],
        'levels': list(range(engine.ENERGY_MAX_LEVEL + 1)),
    }


def _new_task(param: str, level: int, stage: int, game: Game, now: float, player: Player | None = None) -> dict:
    """Новая задача по уровню синхронизации и этапу игры. Зерно случайное, задача целиком на сервере.
    `player` нужен «Строю»: уже встреченный игроком тип сбоя тяги называется по имени."""
    seed = random.getrandbits(32)
    if param == 'nav':
        task = engine.gen_nav(seed, level, stage)
    elif param == 'move':
        task = engine.gen_move(seed, level, stage, now, engine.hall_seed(game.pk, game.game_minutes(), 'move'),
                               glitches_seen=services.move_glitches_seen(player) if player is not None else ())
    elif param == 'parts':
        task = engine.gen_parts(seed, level, stage, engine.hall_seed(game.pk, game.game_minutes(), 'parts'))
    elif param == 'sense':
        task = engine.gen_sense(seed, level, stage)
    elif param == 'energy':
        task = engine.gen_energy(seed, level, stage)
    else:
        task = engine.gen_fire(seed, level, stage)
    task.update({'level': level, 'stage': stage, 'issued_at': now})
    return task


def _check_task(param: str, task: dict, data, now: float) -> tuple[bool, str]:
    """Серверная проверка ответа: данные формы разбираются и сверяются с задачей.

    Возвращает успех и строку для экрана итога (обычно пустую).
    """
    if param == 'nav':
        return engine.check_nav(task, data.get('answer', '')), ''
    if param == 'move':
        return engine.check_move(task, data.get('record', ''), now), ''
    if param == 'parts':
        state = engine.parse_parts_answer(data.get('answer', ''), len(task['switches']))
        marked = engine.parse_marked(data.get('missing', ''))
        return state is not None and engine.check_parts(task, state, marked), ''
    if param == 'sense':
        success = engine.check_sense(task, data.get('answer', ''))
        return success, engine.sense_note(task, success, task['stage'])
    if param == 'energy':
        answer = data.get('answer', '')
        success = engine.check_energy(task, answer)
        return success, '' if success else engine.energy_note(task, answer)
    answer = data.get('answer', '')
    success = engine.check_fire(task, answer, now - task['issued_at'])
    return success, engine.fire_note(task, answer, success, task['stage'])


def _take_task(player: Player, param: str) -> dict | None:
    """Снять выданную задачу атомарно: один ответ на одну задачу, даже при двойной отправке."""
    with transaction.atomic():
        fresh = Player.objects.select_for_update().get(pk=player.pk)
        task = fresh.tasks.pop(param, None)
        if task is not None:
            fresh.save(update_fields=['tasks'])
    player.tasks = fresh.tasks
    return task


def _current_task(player: Player, param: str, level: int, stage: int, now: float) -> dict:
    """Выданная задача или новая. Новая выдаётся только если прежней нет (ответ или отказ сняли её)
    или если уровень игрока с тех пор изменился (мастер поправил синхронизацию)."""
    with transaction.atomic():
        fresh = Player.objects.select_for_update().select_related('game').get(pk=player.pk)
        task = fresh.tasks.get(param)
        if not task or task.get('level') != level:
            task = _new_task(param, level, stage, fresh.game, now, fresh)
            fresh.tasks[param] = task
            fresh.save(update_fields=['tasks'])
    player.tasks = fresh.tasks
    return task


def _result_flow(player: Player, param: str, minutes: float | None) -> dict:
    """Следующий шаг со страницы итога — по состоянию после ответа, вместе со скрытой автокалибровкой.

    `same` — у ветки `param` есть очередная задача: «Следующая задача» ведёт в неё же. Иначе ветка
    исчерпана (`exhausted`: предел этапа — `at_cap`, автоматика или закрыта), и `next` — другая открытая
    ветка не на пределе, не на автоматике и не на перекалибровке, выбранная так же, как «Следующая
    операция» поста (`ux_works`). `waiting` — такие ветки на перекалибровке (название, секунды);
    `rises` — среди открытых есть ветки на пределе, он поднимется со временем сеанса. На паузе и в
    финале (`stopped` — текст причины) активные тренировки не предлагаются.
    """
    from .templatetags.ls_ux import ux_works

    rows = _param_rows(player, minutes)
    current = next(r for r in rows if r['key'] == param)
    stopped = services.actions_closed(player.game)
    flow = {
        'stopped': stopped.message if stopped else '',
        'at_cap': current['capped'],
        'exhausted': current['capped'] or current['mode'] in (engine.MODE_CLOSED, engine.MODE_AUTO),
        'same': False, 'next': None, 'waiting': [],
        'rises': any(r['capped'] for r in rows),
    }
    if stopped:
        return flow
    if not flow['exhausted']:
        flow['same'] = True
        return flow
    others = []
    for row in rows:
        if row['key'] == param:
            continue
        ready = row['mode'] not in (engine.MODE_CLOSED, engine.MODE_AUTO) and not row['capped']
        pause = services.pause_seconds(player, row['key']) if ready else 0
        if pause:
            flow['waiting'].append({'title': row['title'], 'pause': pause})
        else:
            others.append(row)
    flow['next'] = ux_works(others)['next']
    return flow


def _model_result(request, param: str, before: dict[str, int], kind: str, *, capped: bool = False,
                  card: bool = False, note: str = ''):
    """Страница итога: «Выполнено», «Провал» или «Отказ принят» и следующий шаг (`flow`)."""
    player = Player.objects.select_related('game').get(pk=request.player.pk)
    request.player = player
    values = player.sync_values()
    minutes = player.game.game_minutes()
    unlocked = [engine.PARAM_TITLES[key] for key in engine.PARAMS
                if key != param and engine.is_open(values, key, minutes, player.fire_granted)
                and not engine.is_open(before, key, minutes, player.fire_granted)]
    flow = _result_flow(player, param, minutes)
    return render_player(request, 'ls/model_result.html', {
        'param': param,
        'param_title': engine.PARAM_TITLES[param],
        'kind': kind,
        'value': values[param],
        'mode': services.param_mode(player, param, minutes),
        'unlocked': ', '.join(unlocked),
        'capped': capped or flow['at_cap'],
        'flow': flow,
        'card': card,
        'fault_message': services.ACCESS_FAULT_MESSAGE if card else '',
        'note': note,
        'pause': services.pause_seconds(player, param) if kind == 'fail' and flow['same'] else 0,
        'active': 'post',
    })


@player_required
@finale_guard
def model(request, param):
    if param not in engine.PARAMS:
        raise Http404
    player = request.player
    closed = services.actions_closed(player.game)
    if closed:
        # До «Старта» работы не идут: ни задачи, ни роста процентов. GET объясняет, POST ничего не пишет.
        flash(request, closed)
        return redirect('ls:post')
    mode = services.param_mode(player, param, player.game.game_minutes())
    if mode == engine.MODE_CLOSED:
        messages.warning(request, f'Параметр «{engine.PARAM_TITLES[param]}» закрыт.')
        return redirect('ls:post')
    level = player.get_sync(param)
    stage = services.stage_of(player.game)

    if request.method == 'POST':
        if request.POST.get('practice'):
            # Ответ дополнительной работы (`practice.py`) обычную задачу не снимает и не засчитывается.
            return redirect('ls:practice', param=param)
        if mode == engine.MODE_AUTO:
            return redirect('ls:model', param=param)
        before = player.sync_values()
        if request.POST.get('action') == 'refuse':
            task = _take_task(player, param)
            summary = engine.attempt_summary(task) if task else {'stage': stage}
            card = services.apply_deviation(player, param, stage, summary)
            if card is None:
                flash(request, services.actions_closed(player.game) or services.MANUAL)
                return redirect('ls:finale' if player.game.is_started else 'ls:post')
            return _model_result(request, param, before, 'deviation', card=card)
        task = _take_task(player, param)
        if not task or task.get('level') != level:
            return redirect('ls:model', param=param)
        now = time.time()
        success, note = _check_task(param, task, request.POST, now)
        summary = engine.attempt_summary(task, request.POST, now - task['issued_at'])
        if not success and not engine.usable_attempt(task, request.POST, now - task['issued_at']):
            summary['technical_error'] = True
        capped = services.record_attempt(player, param, success, stage, summary)
        if capped is None:
            flash(request, services.actions_closed(player.game) or services.MANUAL)
            return redirect('ls:finale' if player.game.is_started else 'ls:post')
        kind = 'success' if success else 'calibration' if player.get_sync(param) > before[param] else 'fail'
        return _model_result(request, param, before, kind, capped=capped, note=note)

    cap = engine.stage_cap(stage)
    context = {
        'param': param,
        'param_title': engine.PARAM_TITLES[param],
        'model_title': engine.MODEL_TITLES[param],
        'value': level,
        'mode': mode,
        'auto': mode == engine.MODE_AUTO,
        'instruction': mode == engine.MODE_INSTRUCTION,
        'short': mode == engine.MODE_SHORT,
        'stage_cap': cap,
        'capped': mode != engine.MODE_AUTO and level >= cap,
        'active': 'post',
    }
    if mode == engine.MODE_AUTO:
        return render_player(request, f'ls/model_{param}.html', context)

    if param not in player.tasks:
        pause = services.pause_seconds(player, param)
        if pause:
            return render_player(request, 'ls/model_pause.html', {**context, 'pause': pause})
    now = time.time()
    task = _current_task(player, param, level, stage, now)
    context['task'] = task
    if param == 'nav':
        context.update(_nav_context(task))
    elif param == 'parts':
        context.update(_parts_context(task))
    elif param == 'sense':
        context.update(_sense_context(task))
    elif param == 'fire':
        context.update(_fire_context(task, now))
    elif param == 'energy':
        context.update(_energy_context(task))
    return render_player(request, f'ls/model_{param}.html', context)


# --- Коды и ошибочные допуски ------------------------------------------------

@player_required
@finale_guard
def codes(request):
    player = request.player
    if request.method == 'POST':
        for outcome in services.redeem_codes(player, request.POST.get('codes', '')):
            flash(request, outcome)
        return redirect('ls:codes')
    return render_player(request, 'ls/codes.html', {
        'dark_entry': services.active_dark_entry(player),
        'blocked_seconds': services.block_seconds(player),
        'active': 'codes',
    })


CARD_KINDS = [
    ('extract', 'Перехват чужого буфера', 'Внештатно. Один чужой фрагмент из канала. Источник без позывного.'),
    ('flight', 'Сброс реестра экипажей', 'Внештатно. Новое дело из реестра экипажей сеанса или продолжение '
                                          'открытого. Позывного в реестре нет.'),
    ('archive', 'Сброс архивного сектора', 'Внештатно. Следующая запись сектора. Остальные записи — только по коду.'),
]


def _card_options(player: Player) -> dict[str, list[services.Option]]:
    return {'flight': services.flight_options(player, player.game.game_minutes())}


@player_required
@finale_guard
def cards(request):
    if request.method == 'POST':
        flash(request, services.buy(request.player, request.POST.get('kind', ''), request.POST.get('choice', '')))
        return redirect('ls:cards')
    options = _card_options(request.player)
    kinds = [{'key': k, 'title': t, 'hint': h, 'options': options.get(k)} for k, t, h in CARD_KINDS]
    return render_player(request, 'ls/cards.html', {'kinds': kinds, 'active': 'cards'})


def _known_sections(player: Player, new_ids: set[int] | None = None) -> list[dict]:
    """Журнал необработанных фрагментов: всё, что протекло на пост. Только выданное, без перечня будущего.

    `new_ids` — выдачи, которых игрок ещё не видел: у таких записей `new` = True (шаблон ставит метку
    и якорь `#new`)."""
    new_ids = new_ids or set()
    purchases = list(player.purchases.all())
    deliveries = list(player.fragments.all())
    genders = services.game_genders(player.game)

    def text(raw: str) -> str:
        return services.shown(raw, genders)

    own = [{'title': '', 'text': text(d.text), 'new': d.pk in new_ids} for d in deliveries if d.own]
    own += [{'title': MEMORY_THEME_TITLES.get(p.key, ''), 'text': text(p.payload)}
            for p in purchases if p.kind == 'self']

    foreign: dict[str, list] = {}
    for d in deliveries:
        if not d.own and d.owner_id:
            foreign.setdefault(d.source, []).append({'title': '', 'text': text(d.text), 'new': d.pk in new_ids})
    foreign_groups = [{'title': f'Буфер {label}', 'items': items} for label, items in foreign.items()]

    by_key = {p.key: p.payload for p in purchases if p.kind == 'flight' and p.key}
    cases = []
    for case in services.dossier_cases_of(player):
        cases.append({'title': case['label'], 'items': [
            {'title': DOSSIER_PART_TITLES[part], 'text': text(by_key[f'{case["character_id"]}:{part}'])}
            for part in case['parts']]})
    old = [{'title': '', 'text': text(p.payload)} for p in purchases if p.kind == 'flight' and not p.key]
    if old:
        cases.append({'title': 'Прежние карточки', 'items': old})

    service = [{'title': '', 'text': text(d.text)} for d in deliveries if d.fragment_id.startswith('program/')]
    service += [{'title': '', 'text': text(p.payload)} for p in purchases if p.kind == 'program']

    return [
        {'key': 'self', 'title': 'Буфер поста', 'groups': [{'title': '', 'items': own}]},
        {'key': 'foreign', 'title': 'Чужие буферы', 'groups': foreign_groups},
        {'key': 'program', 'title': 'Служебные записи', 'groups': [{'title': '', 'items': service}]},
        {'key': 'flight', 'title': 'Реестр экипажей', 'groups': cases},
    ]


@player_required
def known(request):
    player = request.player
    services.sync_fragments(player)
    new_ids = set(player.fragments.filter(seen_at=None).values_list('pk', flat=True))
    services.mark_fragments_seen(player)
    entries = {e.code: e for e in get_content(player.game.content_name).archive}
    genders = services.game_genders(player.game)
    archive = [
        {'code': o.code, 'title': entries[o.code].title, 'text': services.shown(entries[o.code].text, genders)}
        for o in player.archive_opens.all() if o.code in entries
    ]
    return render_player(request, 'ls/known.html', {
        'sections': _known_sections(player, new_ids), 'archive': archive, 'new_count': len(new_ids),
        'active': 'known'})


# --- Справка и лёгкое состояние ---------------------------------------------

def help_view(request):
    """Справка игрока. Открыта и без входа. Без спойлеров: раздел о финале — только когда финал
    игры этого игрока уже открыт (`help_finale_open`)."""
    player = _session_player(request)
    context = {
        'player': player,
        'evade_sync': engine.EVADE_SYNC,
        'help_finale_open': False,
        'finale_phase': 'closed',
        'open_keys': [],
        'active': 'help',
    }
    if player is not None:
        phase = services.finale_phase(player.game)
        minutes = player.game.game_minutes()
        context.update({
            'started': player.game.is_started,
            'in_finale': phase != 'closed',
            'help_finale_open': phase != 'closed',
            'finale_phase': phase,
            'open_keys': [k for k in engine.PARAMS
                          if services.param_mode(player, k, minutes) != engine.MODE_CLOSED],
        })
    return render(request, 'ls/help.html', context)


@player_required
@require_GET
@never_cache
def post_state(request):
    """Лёгкое состояние для опроса со всех страниц игрока: без текстов и чужих данных."""
    player = request.player
    fin = services.finale_of(player.game) if services.finale_phase(player.game) != 'closed' else None
    dark = services.active_dark_entry(player)
    return JsonResponse({
        'phase': fin.phase if fin else 'closed',
        'revision': fin.revision if fin else 0,
        'dark_id': dark.pk if dark else 0,
        'in_dark': dark is not None,
        'unseen': services.unseen_fragments(player),
        'started': player.game.is_started,
    })


# --- Финал «Сбой системы свой–чужой» ------------------------------------------

def _finale_screen(player: Player, fin) -> dict:
    """Общее для экрана финала и его автообновления: шаг и журнал «Состояние систем»."""
    claim = FinaleClaim.objects.select_related('target').filter(player=player).first()
    return {'claim': claim, 'systems': services.finale_systems(fin, claim)}


@player_required
@never_cache
def finale(request):
    player = request.player
    game = player.game
    phase = services.finale_phase(game)
    if phase == 'closed':
        if request.method == 'POST':
            messages.warning(request, 'Выбор закрыт.')
        return redirect('ls:post')
    if request.method == 'POST':
        op = request.POST.get('op', '')
        args = (request.POST.get('phase', ''), request.POST.get('revision', ''))
        if op == 'declare':
            outcome = services.finale_declare(player, request.POST.get('action', ''),
                                              request.POST.get('target', ''), *args)
        elif op == 'confirm':
            if request.POST.get('sure') != 'yes':
                outcome = services.Outcome(services.LEVEL_WARN, 'Подтверждение не отмечено. Пуска нет.')
            else:
                outcome = services.finale_confirm(player, request.POST.get('key', ''), *args)
        elif op == 'revoke':
            outcome = services.finale_revoke(player, *args)
        else:
            outcome = services.Outcome(services.LEVEL_BAD, 'Неизвестное действие.')
        flash(request, outcome)
        return redirect('ls:finale')
    fin = services.finale_of(game)
    screen = _finale_screen(player, fin)
    claim = screen['claim']
    context = {
        'finale': fin,
        **screen,
        'step_title': fin.get_phase_display(),
        'pre_choice': fin.phase in ('brief', 'task', 'lost'),
        'tech_note': services.FINALE_TECH_NOTE,
        'task_lines': services.FINALE_TASK_LINES,
        'lost_lines': services.FINALE_LOST_LINES,
        'channel_note': services.FINALE_CHANNEL_NOTE,
        'claim_text': services.claim_text(claim),
        'claim_key': services.claim_key(claim),
        'needs_confirm': claim is not None and claim.action != 'refuse',
        'is_launch': claim is not None and claim.action in engine.LAUNCH_ACTIONS,
        'boards': game.players.exclude(pk=player.pk).order_by('callsign'),
        'evade': services.evade_ok(player),
        'evade_sync': engine.EVADE_SYNC,
        'active': 'finale',
    }
    if fin.phase == 'resolved':
        context.update(services.finale_view(player, fin))
    return render_player(request, 'ls/finale.html', context)


@player_required
@require_GET
@never_cache
def finale_state(request):
    """Состояние для автообновления экрана финала: шаг, ревизия и журнал «Состояние систем»
    (общее состояние шага и только собственный выбор игрока, без чужих заявок)."""
    player = request.player
    fin = services.finale_of(player.game) if services.finale_phase(player.game) != 'closed' else None
    return JsonResponse({
        'phase': fin.phase if fin else 'closed',
        'revision': fin.revision if fin else 0,
        'systems': _finale_screen(player, fin)['systems'] if fin else [],
    })


# --- Панель мастера ---------------------------------------------------------

def format_minutes(minutes: float | None) -> str:
    if minutes is None:
        return 'не начата'
    sign = '-' if minutes < 0 else ''
    total = int(abs(minutes))
    return f'{sign}{total // 60}:{total % 60:02d}'


def _roster_choices(content, chosen: set[str]) -> list[dict]:
    """Все роли контента для галочек состава: номер в порядке состава, позывной, основание, пара."""
    rank = {cid: n for n, cid in enumerate(content.priority, start=1)}
    partner = {}
    for a, b in content.main_pairs:
        partner[a], partner[b] = b, a
    callsign = {c.id: c.callsign for c in content.characters}
    rows = [{'id': c.id, 'callsign': c.callsign, 'rank': rank.get(c.id, 0),
             'situation': SITUATIONS.get(c.situation, ''), 'pair': callsign.get(partner.get(c.id), ''),
             'checked': c.id in chosen}
            for c in content.characters]
    return sorted(rows, key=lambda r: r['rank'])


def _content_info(contents: list[str]) -> dict[str, dict]:
    """Для формы создания: сколько ролей и порядок состава (id) в каждом контенте."""
    result = {}
    for name in contents:
        try:
            content = get_content(name)
        except ContentError:
            continue
        result[name] = {'total': len(content.characters), 'priority': list(content.priority)}
    return result


@staff_member_required
def master_index(request):
    contents = available_contents()
    info = _content_info(contents)
    if request.method == 'POST':
        title = request.POST.get('title', '').strip()
        code = request.POST.get('code', '').strip()
        content_name = request.POST.get('content', '')
        roster = request.POST.getlist('roster')
        error = ''
        if not title or not code:
            error = 'Нужны название и код.'
        elif any(g.code.casefold() == code.casefold() for g in Game.objects.all()):
            error = 'Игра с таким кодом уже есть.'
        elif content_name not in info:
            error = 'Неизвестный контент.'
        if not error:
            if not roster:
                try:
                    roster = int(request.POST.get('players', ''))
                except ValueError:
                    roster = 0
            try:
                game = services.create_game(title, code, content_name, roster)
            except ValueError as exc:
                error = str(exc)
            except (ContentError, schedule.ScheduleError) as exc:
                error = f'Игра не создана: {exc}'
            else:
                messages.success(request, f'Игра «{game.title}» создана: игроков {game.players.count()}.')
                return redirect('ls:master_game', game_id=game.pk)
        messages.error(request, error)
        return redirect('ls:master_index')
    games = Game.objects.annotate(player_count=Count('players', distinct=True))
    default = 'game' if 'game' in info else next(iter(info), '')
    content = get_content(default) if default else None
    return render(request, 'ls/master_index.html', {
        'games': games,
        'contents': [{'name': name, 'total': info[name]['total']} for name in info],
        'default_content': default,
        'roster_min': ROSTER_MIN,
        'roster_max': len(content.characters) if content else 0,
        'roster_rows': _roster_choices(content, set(content.priority)) if content else [],
        'entry': entry_link(request),
    })


def _character_name(content, player: Player) -> str:
    """Полное имя персонажа по текущему полу игрока."""
    return content.character(player.character_id).names[player.gender]


def timeline_title(minutes: float | None, schedule_) -> str:
    """Блок игры по часам для мастера: вводная, поток, финал, дебриф."""
    if minutes is None:
        return 'до старта'
    if minutes < engine.INTRO_END:
        return 'вводная'
    if minutes < schedule_.final:
        return 'поток'
    if minutes < schedule_.game_end:
        return 'финал «Сбой системы свой–чужой»'
    if minutes < schedule_.debrief_end:
        return 'дебриф'
    return 'время вышло'


def _dark_schedule(game: Game, minutes: float | None) -> list[dict]:
    """Расписание темноты игры для панели: время, участники, отправлена ли группа и пора ли."""
    sent = {e.group_no: e for e in game.dark_entries.exclude(group_no=None)}
    in_game = set(game.players.values_list('callsign', flat=True))
    rows = []
    for g in services.dark_schedule(game):
        rows.append({
            'no': g.no, 'at': format_minutes(g.at), 'back': format_minutes(g.back),
            'callsigns': [cs for cs in g.callsigns if cs in in_game],
            'sent': g.no in sent,
            'due': minutes is not None and minutes >= g.at and g.no not in sent,
        })
    return rows


def _dark_counts(game: Game, players: list[Player]) -> list[dict]:
    """Выходы каждого игрока: по расписанию, уже вызывали (по расписанию и вручную), ещё не выходил."""
    planned: dict[str, int] = {}
    for g in services.dark_schedule(game):
        for cs in g.callsigns:
            planned[cs] = planned.get(cs, 0) + 1
    done = dict(game.players.annotate(n=Count('dark_entries')).values_list('pk', 'n'))
    return [{'player': p, 'planned': planned.get(p.callsign, 0), 'done': done.get(p.pk, 0)} for p in players]


def _dark_entries(game: Game, content, now=None) -> list:
    """Последние вызовы в темноту для панели мастера. К каждому добавлено: `players_list`,
    `needs_return` — возврат ещё не отмечен, `overdue` — не отмечен, а окно `schedule.dark_window`
    уже прошло."""
    now = now or timezone.now()
    window = timedelta(minutes=content.schedule.dark_window)
    entries = list(game.dark_entries.prefetch_related('players')[:DARK_LIMIT])
    for entry in entries:
        entry.players_list = list(entry.players.all())
        entry.needs_return = entry.returned_at is None
        entry.overdue = entry.needs_return and entry.created_at <= now - window
    return entries


def _master_players(game: Game, content, minutes: float | None) -> list[Player]:
    """Игроки для таблиц панели мастера: синхронизация с режимами, счётчики, дебриф."""
    players = list(game.players.annotate(
        purchase_count=Count('purchases', distinct=True),
        archive_count=Count('archive_opens', distinct=True),
    ))
    debrief = services.debrief(game)
    for p in players:
        p.character_name = _character_name(content, p)
        p.debrief = debrief[p.pk]
        p.sync_cells = [
            {'key': key, 'title': engine.PARAM_TITLES[key], 'value': p.get_sync(key),
             'mode': services.param_mode(p, key, minutes)}
            for key in engine.PARAMS
        ]
    return players


def _master_mark(game: Game, fin, players: list[Player]) -> str:
    """Метка того, что меняет разметку панели: часы, состав, вызовы и возвраты, финал, пол и допуски.
    Числа в таблицах игроков в неё не входят: они обновляются на месте."""
    entries = tuple(game.dark_entries.values_list('pk', 'returned_at', 'group_no'))
    people = tuple((p.pk, p.callsign, p.gender, p.fire_granted) for p in players)
    raw = repr((game.started_at, game.paused_at, game.clock_offset_seconds, game.dark_schedule,
                fin.phase, entries, people))
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


@staff_member_required
def master_game(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    minutes = game.game_minutes()
    stage = engine.stage(minutes)
    content = get_content(game.content_name)
    players = _master_players(game, content, minutes)
    fin = services.finale_of(game)
    roster_open = not game.is_started and not game.dark_entries.exists() and fin.phase == 'closed'
    counts = _dark_counts(game, players)
    return render(request, 'ls/master_game.html', {
        'game': game,
        'players': players,
        'dark_entries': _dark_entries(game, content),
        'minutes': format_minutes(minutes),
        'offset_minutes': game.clock_offset_seconds // 60,
        'stage': stage,
        'stage_title': engine.STAGE_TITLES[stage],
        'stage_cap': engine.stage_cap(stage),
        'timeline': timeline_title(minutes, content.schedule),
        'dark_schedule': _dark_schedule(game, minutes),
        'dark_counts': counts,
        'not_yet': [c['player'] for c in counts if not c['done']],
        'finale_phase': fin.get_phase_display(),
        'roster_open': roster_open,
        'roster_rows': _roster_choices(content, {p.character_id for p in players}) if roster_open else [],
        'roster_min': ROSTER_MIN,
        'roster_max': len(content.characters),
        'mark': _master_mark(game, fin, players),
        'dark_window': content.schedule.dark_window,
    })


@staff_member_required
@require_GET
@never_cache
def master_live(request, game_id):
    """Опрос панели мастера раз в пару секунд: часы, следующая группа, кто в темноте, числа игроков.

    Часы и обратные отсчёты страница досчитывает сама между ответами. `mark` меняется, когда нужна
    новая разметка (вызов, возврат, пауза, сдвиг часов, шаг финала, состав), — тогда страница
    перезагружается, если мастер ничего не вводит."""
    game = get_object_or_404(Game, pk=game_id)
    now = timezone.now()
    minutes = game.game_minutes(now)
    content = get_content(game.content_name)
    players = _master_players(game, content, minutes)
    fin = services.finale_of(game)
    stage = engine.stage(minutes)
    rows = _dark_schedule(game, minutes)
    sched = {g.no: g for g in services.dark_schedule(game)}
    nxt = next((g for g in rows if not g['sent'] and g['callsigns']), None)
    window = timedelta(minutes=content.schedule.dark_window)
    away = [{'id': e.pk, 'since_ms': int(e.created_at.timestamp() * 1000),
             'overdue': e.created_at <= now - window}
            for e in game.dark_entries.filter(returned_at=None)]
    counts = {c['player'].pk: c['done'] for c in _dark_counts(game, players)}
    return JsonResponse({
        'now_ms': int(now.timestamp() * 1000),
        'started': game.is_started,
        'paused': game.is_paused,
        'minutes': minutes,
        'stage': stage,
        'stage_title': engine.STAGE_TITLES[stage],
        'stage_cap': engine.stage_cap(stage),
        'timeline': timeline_title(minutes, content.schedule),
        'finale': fin.get_phase_display(),
        'next': {**nxt, 'at_min': sched[nxt['no']].at, 'back_min': sched[nxt['no']].back} if nxt else None,
        'schedule': [{'no': g['no'], 'at_min': sched[g['no']].at, 'sent': g['sent']} for g in rows],
        'window_ms': int(window.total_seconds() * 1000),
        'away': away,
        'players': [{
            'id': p.pk,
            'sync': {c['key']: [c['value'], c['mode']] for c in p.sync_cells},
            'cards': p.cards, 'purchases': p.purchase_count, 'archive': p.archive_count,
            'exits': counts.get(p.pk, 0), 'debrief': p.debrief,
        } for p in players],
        'mark': _master_mark(game, fin, players),
    })


@staff_member_required
@require_POST
def master_action(request, game_id):
    """Одна точка входа для кнопок мастера: старт, часы, состав, темнота, правки игрока."""
    game = get_object_or_404(Game, pk=game_id)
    op = request.POST.get('op', '')
    anchor = ''
    if op == 'start':
        flash(request, services.start_game(game))
    elif op == 'clock':
        try:
            delta = int(request.POST.get('delta', '0'))
        except ValueError:
            delta = 0
        flash(request, services.shift_clock(game, delta))
    elif op == 'pause':
        flash(request, services.pause_game(game))
    elif op == 'resume':
        flash(request, services.resume_game(game))
    elif op == 'roster':
        flash(request, services.set_roster(game, request.POST.getlist('roster')))
        anchor = '#roster'
    elif op == 'dark':
        ids = [int(i) for i in request.POST.getlist('players') if i.isdigit()]
        chosen = list(game.players.filter(pk__in=ids))
        if not chosen:
            messages.error(request, 'Никто не отмечен.')
        else:
            services.issue_dark_entry(game, chosen)
            messages.success(request, 'В темноту: ' + ', '.join(p.callsign for p in chosen) + '.')
    elif op == 'dark_group':
        try:
            no = int(request.POST.get('group', ''))
        except ValueError:
            no = 0
        flash(request, services.send_dark_group(game, no))
    elif op == 'fire_all':
        flash(request, services.grant_fire(game, None))
    elif op == 'dark_return':
        flash(request, services.return_dark_entry(game, request.POST.get('entry', '')))
        anchor = '#dark'
    else:
        raw = request.POST.get('player', '')
        player = get_object_or_404(Player, pk=int(raw) if raw.isdigit() else 0, game=game)
        anchor = f'#p{player.pk}'
        parts = op.split(':')
        try:
            if parts[0] == 'sync' and parts[1] in engine.PARAMS:
                before = player.get_sync(parts[1])
                player.set_sync(parts[1], max(0, min(engine.SYNC_MAX, before + int(parts[2]))))
                note = f'{engine.PARAM_TITLES[parts[1]]} {before} → {player.get_sync(parts[1])}'
            elif parts[0] == 'cards':
                before = player.cards
                player.cards = max(0, player.cards + int(parts[1]))
                note = f'ошибочные допуски {before} → {player.cards}'
            elif parts[0] == 'gender' and parts[1] in GENDERS:
                player.gender = parts[1]
                note = f'пол роли: {parts[1]}'
            elif parts[0] == 'fire' and parts[1:] == ['grant']:
                flash(request, services.grant_fire(game, player))
                return redirect(reverse('ls:master_game', args=[game.pk]) + anchor)
            else:
                raise ValueError(op)
        except (IndexError, ValueError):
            messages.error(request, 'Непонятная команда.')
            return redirect(reverse('ls:master_game', args=[game.pk]))
        player.save()
        services.log_master(game, f'{player.callsign}: {note}', player)
    return redirect(reverse('ls:master_game', args=[game.pk]) + anchor)


@staff_member_required
def master_player(request, game_id, player_id):
    game = get_object_or_404(Game, pk=game_id)
    player = get_object_or_404(Player, pk=player_id, game=game)
    entries = {e.code: e for e in get_content(game.content_name).archive}
    opens = [
        {'code': o.code, 'title': entries[o.code].title if o.code in entries else '?',
         'via': 'ошибочный допуск' if o.via == 'card' else o.get_via_display(), 'created_at': o.created_at}
        for o in player.archive_opens.all()
    ]
    genders = services.game_genders(game)
    purchases = [{'p': p, 'text': services.shown(p.payload, genders)} for p in player.purchases.all()]
    return render(request, 'ls/master_player.html', {
        'game': game,
        'player': player,
        'character_name': _character_name(get_content(game.content_name), player),
        'attempts': [{'a': a, 'text': engine.summary_text(a.summary or {})} for a in player.attempts.all()[:200]],
        'purchases': purchases,
        'dark_entries': player.dark_entries.order_by('-created_at', '-id').prefetch_related('players'),
        'archive_opens': opens,
        'received': master_materials.received(game, player),
        'titles': engine.PARAM_TITLES,
        'master_events': game.finale_events.filter(player=player).order_by('-created_at', '-id')[:100],
    })


@staff_member_required
@require_GET
@never_cache
def master_materials_view(request, game_id):
    """Вводные персонажей и данные игроков сеанса: список ролей со ссылками. Только чтение."""
    game = get_object_or_404(Game, pk=game_id)
    return render(request, 'ls/master_materials.html', {
        'game': game,
        'minutes': format_minutes(game.game_minutes()),
        'script_ref': master_materials.SCRIPT_REF,
        'canon_ref': master_materials.CANON_REF,
        **master_materials.roster(game),
    })


@staff_member_required
@require_GET
@never_cache
def master_role(request, game_id, player_id):
    """Полная вводная роли игрока сеанса — авторский материал целиком, с отметками уже выданного.
    Только чтение: ничего не выдаёт и не отмечает просмотренным."""
    game = get_object_or_404(Game, pk=game_id)
    player = get_object_or_404(Player, pk=player_id, game=game)
    minutes = game.game_minutes()
    return render(request, 'ls/master_role.html', {
        'game': game,
        'player': player,
        'minutes': format_minutes(minutes),
        'now_minute': minutes,
        **master_materials.role_material(game, player),
    })


@staff_member_required
def master_help(request):
    """Справка мастера. Только для `is_staff`, остальных — на вход в админку."""
    content = get_content()
    return render(request, 'ls/master_help.html', {
        'schedule': content.schedule,
        'dark': {'window': schedule.WINDOW, 'first': format_minutes(schedule.FIRST_CALL),
                 'last_return': format_minutes(schedule.LAST_RETURN), 'rest': schedule.REST,
                 'group_min': schedule.GROUP_MIN, 'group_max': schedule.GROUP_MAX,
                 'exits': schedule.MAX_EXITS},
        'roster_min': ROSTER_MIN,
        'roster_max': len(content.characters),
        'priority': [content.character(cid).callsign for cid in content.priority],
        'stage_faults_from': engine.STAGE_FAULTS_FROM,
        'stage_ready_from': engine.STAGE_READY_FROM,
        'stage_caps': engine.STAGE_CAPS,
        'sense_opens_at': engine.SENSE_OPENS_AT,
        'evade_sync': engine.EVADE_SYNC,
        'tech_note': services.FINALE_TECH_NOTE,
        'task_lines': services.FINALE_TASK_LINES,
        'lost_lines': services.FINALE_LOST_LINES,
        'channel_note': services.FINALE_CHANNEL_NOTE,
    })


@staff_member_required
def master_finale(request, game_id):
    """Пульт финала: текущий шаг, следующий шаг с подписью «что увидят игроки», безопасный откат,
    готовность всех, выдачи, журнал и итог."""
    game = get_object_or_404(Game, pk=game_id)
    if request.method == 'POST':
        op = request.POST.get('op', '')
        expect = request.POST.get('expect', '')
        target = None
        if request.POST.get('player'):
            raw = request.POST.get('player', '')
            target = get_object_or_404(Player, pk=int(raw) if raw.isdigit() else 0, game=game)
        if op in services.FINALE_STEPS:
            outcome = services.finale_transition(game, expect, op)
        elif op == 'grant_evade':
            outcome = services.grant_evade(game, target)
        else:
            outcome = services.Outcome(services.LEVEL_BAD, 'Непонятная команда.')
        flash(request, outcome)
        return redirect('ls:master_finale', game_id=game.pk)
    fin = services.finale_of(game)
    claims = {c.player_id: c for c in FinaleClaim.objects.filter(player__game=game).select_related('target')}
    rows = []
    for p in game.players.all():
        c = claims.get(p.pk)
        rows.append({'player': p, 'claim': services.claim_text(c), 'c': c,
                     'needs_confirm': c is not None and c.action != 'refuse',
                     'evade': services.evade_ok(p), 'granted': p.evade_granted,
                     'move': p.sync_move, 'energy': p.sync_energy})
    result = fin.result or {}
    names = result.get('callsigns', {})
    detail = []
    for launch in result.get('launches', []):
        target = names.get(str(launch['target']), '') if launch['action'] == 'board' else ''
        detail.append(f'{names.get(str(launch["from"]), "?")}: '
                      f'{services.FINALE_ACTION_TITLES[launch["action"]]} {target}'.strip())
    nxt, prev = services.next_step(fin.phase), services.previous_step(fin.phase)
    steps = [{'key': key, 'title': services.step_title(key), 'preview': services.FINALE_STEP_PREVIEW[key],
              'state': 'done' if services.FINALE_STEPS.index(key) < services.FINALE_STEPS.index(fin.phase)
              else 'now' if key == fin.phase else 'next'}
             for key in services.FINALE_STEPS]
    to_confirm = [r for r in rows if r['needs_confirm']]
    return render(request, 'ls/master_finale.html', {
        'game': game,
        'finale': fin,
        'steps': steps,
        'next': {'key': nxt, 'title': services.step_title(nxt), 'preview': services.FINALE_STEP_PREVIEW[nxt]}
        if nxt else None,
        'prev': {'key': prev, 'title': services.step_title(prev), 'preview': services.FINALE_STEP_PREVIEW[prev]}
        if prev else None,
        'can_grant': fin.phase not in ('locked', 'resolved'),
        'rows': rows,
        'declared': sum(1 for r in rows if r['c'] is not None),
        'to_confirm': len(to_confirm),
        'confirmed': sum(1 for r in to_confirm if r['c'].confirmed_at),
        'events': game.finale_events.select_related('player')[:300],
        'result': result,
        'launch_lines': detail,
        'destroyed': [names.get(str(i), '?') for i in result.get('destroyed', [])],
        'evaded': [names.get(str(i), '?') for i in result.get('evaded', [])],
        'unconfirmed': [names.get(str(i), '?') for i in result.get('unconfirmed', [])],
    })
