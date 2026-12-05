from __future__ import annotations

import json
import re
from functools import wraps

from django.contrib.admin.views.decorators import staff_member_required
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import engine, loader, services
from .models import Console, Game

SESSION_GAME = 'rg_game'
SESSION_POST = 'rg_post'
SESSION_CONSOLE = 'rg_console'      # {station: {'lock': поколение замка, 'by': commander|deputy}} — служебный раздел
SESSION_CIPHER = 'rg_cipher'        # {id сообщения: поколение замка, при котором шифровка открыта}
# Кириллица в JSON как есть, а не \uXXXX: ответ опроса вдвое меньше.
JSON_UTF8 = {'ensure_ascii': False}


def _json(data, status=200):
    return JsonResponse(data, status=status, json_dumps_params=JSON_UTF8)


def _error(message, status=400):
    return _json({'ok': False, 'error': message}, status=status)


def post_required(view):
    """Пускает планшет, выбравший сеанс и пост; иначе на выбор поста."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        game = Game.objects.filter(pk=request.session.get(SESSION_GAME)).first()
        post = request.session.get(SESSION_POST)
        if game is None or post not in engine.POSTS:
            if request.headers.get('accept', '').startswith('application/json') or request.method == 'POST':
                return _error('Пост не выбран', 403)
            return redirect('rg:login')
        request.rg_game, request.rg_post = game, post
        return view(request, *args, **kwargs)

    return wrapper


def _console_open(request):
    """Служебный раздел открыт на этом планшете: 'commander', 'deputy' или None.

    Открытие действует до «Закрыть» или до «Запереть консоли» на пульте (поколение замка).
    """
    post = request.rg_post
    if post not in engine.STATIONS:
        return None
    opened = request.session.get(SESSION_CONSOLE, {}).get(post)
    if isinstance(opened, int):                 # запись сессии до второго ключа: открыто кодом консоли
        opened = {'lock': opened, 'by': 'commander'}
    if not isinstance(opened, dict) or opened.get('lock') != request.rg_game.console_lock:
        return None
    return opened.get('by') if opened.get('by') in services.ACCESS else None


def _opened(request) -> frozenset:
    """Шифровки, открытые на этом планшете. «Запереть консоли» на пульте закрывает и их."""
    lock = request.rg_game.console_lock
    out = set()
    for mid, gen in request.session.get(SESSION_CIPHER, {}).items():
        if gen == lock and str(mid).isdigit():
            out.add(int(mid))
    return frozenset(out)


def _state(request, console_open=None, have=None) -> dict:
    if console_open is None:
        console_open = _console_open(request)
    return services.post_state(request.rg_game, request.rg_post, console_open=console_open or None,
                               opened=_opened(request), have=have)


# --- планшет поста ----------------------------------------------------------------------------

@never_cache
def login_view(request):
    games = list(Game.objects.all()[:20])
    content = loader.load()
    error = ''
    if request.method == 'POST':
        game = Game.objects.filter(pk=request.POST.get('game')).first()
        post = request.POST.get('post', '')
        if game is None or post not in engine.POSTS:
            error = 'Выберите сеанс и пост'
        else:
            request.session[SESSION_GAME] = game.pk
            request.session[SESSION_POST] = post
            request.session[SESSION_CONSOLE] = {}
            request.session[SESSION_CIPHER] = {}
            return redirect('rg:post')
    return render(request, 'rg/login.html', {
        'games': games, 'posts': content.posts, 'error': error,
        'current_game': request.session.get(SESSION_GAME), 'current_post': request.session.get(SESSION_POST),
    })


def logout_view(request):
    for key in (SESSION_GAME, SESSION_POST, SESSION_CONSOLE, SESSION_CIPHER):
        request.session.pop(key, None)
    return redirect('rg:login')


def science_config(content, station) -> dict:
    """Что планшету станции нужно знать о приборах заранее: подписи, шаблоны кодов, реквизиты бланков.

    Без ключей: ни составов образцов, ни ответов по секторам, ни скоростей объектов,
    ни результатов сеансов, ни таблицы соседней станции.
    """
    sci = content.science
    spectro = sci.spectrometer
    kinds = []
    for key in loader.REPORT_KINDS:
        k = sci.kinds[key]
        kinds.append({'key': k.key, 'title': k.title, 'code': k.code, 'code_title': k.code_title,
                      'conclusions': [list(c) for c in k.conclusions],
                      'value': {'title': k.value.title, 'max': k.value.max} if k.value else None})
    paper = sci.paperwork
    return {
        'kinds': kinds,
        'signers': list(sci.signers),
        'window': {'period': sci.window.period, 'length': sci.window.length},
        'colors': [{'key': c.key, 'title': c.title, 'color': c.color} for c in spectro.colors],
        'shapes': [{'key': s.key, 'title': s.title} for s in spectro.shapes],
        # Своя таблица расшифровки — в состоянии (`science.docs.table`): мастер может поменять её по ходу.
        'paper': {'station': content.post(station).name, 'prefix': paper.prefix[station],
                  'analysis': {'title': paper.analysis.title, 'form': paper.analysis.form,
                               'grif': paper.analysis.grif, 'executor': paper.analysis.executor,
                               'visas': list(paper.analysis.visas), 'attach': paper.analysis.attach.get('', '')},
                  'report': {'title': paper.report.title, 'form': paper.report.form, 'grif': paper.report.grif,
                             'visas': list(paper.report.visas)}},
        'veil_code': sci.kinds['objects'].code,
        'danger_speed': sci.veil.danger_speed,
        'max_tracked': sci.veil.max_tracked,
        'targets': [{'key': t.key, 'title': t.title} for t in sci.interferometer.targets],
        'numbers': sci.interferometer.numbers,
        'digits': sci.interferometer.digits,
    }


@post_required
@never_cache
def post(request):
    game, post_id = request.rg_game, request.rg_post
    content = services.content_of(game)
    is_station = post_id in engine.STATIONS
    return render(request, 'rg/post.html', {
        'game': game,
        'post': content.post(post_id),
        'is_station': is_station,
        'colors': json.dumps({p.id: p.color for p in content.posts}),
        'channels': ['all', post_id],
        'science': science_config(content, post_id) if is_station else None,
    })


@post_required
@require_GET
@never_cache
def post_state(request):
    """Опрос раз в секунду. `cup` и `docs` — версии ленты ЦУП и бланков, которые у планшета уже есть:
    если они не изменились, сервер их не повторяет."""
    have = {k: request.GET.get(k, '')[:16] for k in ('cup', 'docs')}
    return _json(_state(request, have=have))


@post_required
@require_POST
def post_control(request):
    try:
        n = int(request.POST.get('n', 1))
    except ValueError:
        n = 1
    try:
        services.control(request.rg_game, request.rg_post, request.POST.get('op', ''), n)
    except services.ActionError as exc:
        return _error(str(exc))
    return _json({'ok': True, **_state(request)})


@post_required
@require_POST
def console_unlock(request):
    """Служебный раздел: код консоли (командир) или второй ключ (замком)."""
    station = request.rg_post
    if station not in engine.STATIONS:
        return _error('На этом посту служебного доступа нет', 403)
    by = services.check_access(request.rg_game, station, request.POST.get('code', ''))
    if by is None:
        return _error('Неверный код')
    opened = dict(request.session.get(SESSION_CONSOLE, {}))
    opened[station] = {'lock': request.rg_game.console_lock, 'by': by}
    request.session[SESSION_CONSOLE] = opened
    return _json({'ok': True, **_state(request, by)})


@post_required
@require_POST
def console_close(request):
    opened = dict(request.session.get(SESSION_CONSOLE, {}))
    opened.pop(request.rg_post, None)
    request.session[SESSION_CONSOLE] = opened
    return _json({'ok': True, **_state(request, False)})


@post_required
@require_POST
def console_launch(request):
    if not _console_open(request):
        return _error('Консоль заперта', 403)
    try:
        services.launch(request.rg_game, request.rg_post, request.POST.get('target', ''))
    except services.ActionError as exc:
        return _error(str(exc))
    return _json({'ok': True, **_state(request)})


@post_required
@require_POST
def console_strike(request, op):
    """Наземная цель: `aim` — проверить код сектора, `launch` — пуск с сектором и вторым ключом."""
    if request.rg_post not in engine.STATIONS:
        return _error('На этом посту консоли нет', 403)
    by = _console_open(request)
    if not by:
        return _error('Консоль заперта', 403)
    game, station, data = request.rg_game, request.rg_post, request.POST
    try:
        if op == 'aim':
            result = {'sector': services.strike_aim(game, station, data.get('digits', ''))}
        elif op == 'launch':
            services.strike_launch(game, station, data.get('digits', ''), data.get('key', ''), opened_by=by)
            result = {'text': 'Пуск произведён. Подтверждения нет'}
        else:
            return _error('Неизвестная команда', 404)
    except services.ActionError as exc:
        return _error(str(exc))
    return _json({'ok': True, 'result': result, **_state(request)})


# --- лента ЦУП на посту -----------------------------------------------------------------------

@post_required
@require_POST
def post_cup(request, op):
    """`open` — шифровка кодом, `hide` — закрыть её на планшете, `answer` — квитанция."""
    game, post_id, data = request.rg_game, request.rg_post, request.POST
    try:
        if op == 'open':
            if post_id not in engine.STATIONS:
                return _error('На этом посту шифровок нет', 403)
            mid = data.get('id', '')
            if not services.open_cipher(game, post_id, mid, data.get('code', '')):
                return _error('Неверный код')
            opened = dict(request.session.get(SESSION_CIPHER, {}))
            opened[str(int(mid))] = game.console_lock
            request.session[SESSION_CIPHER] = opened
        elif op == 'hide':
            opened = dict(request.session.get(SESSION_CIPHER, {}))
            opened.pop(str(data.get('id', '')), None)
            request.session[SESSION_CIPHER] = opened
        elif op == 'answer':
            services.answer_message(game, post_id, data.get('id', ''), data.get('answer', ''),
                                    opened=_opened(request))
        else:
            return _error('Неизвестная команда', 404)
    except services.ActionError as exc:
        return _error(str(exc))
    return _json({'ok': True, **_state(request)})


# --- звук с поддержкой Range ------------------------------------------------------------------

AUDIO_NAME = re.compile(r'^[\w-]+\.mp3$')
RANGE = re.compile(r'^bytes=(\d*)-(\d*)$')
AUDIO_CHUNK = 64 * 1024


def _chunks(path, start, length):
    with open(path, 'rb') as f:
        f.seek(start)
        while length > 0:
            data = f.read(min(AUDIO_CHUNK, length))
            if not data:
                return
            length -= len(data)
            yield data


@require_GET
def audio(request, name):
    """Файл оповещения с ответом на Range.

    Статика runserver (`django.views.static.serve`) Range не понимает, и браузер считает такой звук
    неперематываемым (`audio.seekable` пуст): после перезагрузки поста 15-минутный отсчёт начинался
    с начала, а не с нужной секунды.
    """
    path = loader.AUDIO_DIR / name
    if not AUDIO_NAME.match(name) or not path.is_file():
        raise Http404
    size = path.stat().st_size
    m = RANGE.match(request.headers.get('range', '').strip())
    if not m or (not m.group(1) and not m.group(2)):
        resp = FileResponse(open(path, 'rb'), content_type='audio/mpeg')
    else:
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:                                   # bytes=-N — последние N байт
            start, end = max(0, size - int(m.group(2))), size - 1
        if start >= size or start > end:
            resp = HttpResponse(status=416)
            resp['Content-Range'] = f'bytes */{size}'
            return resp
        resp = StreamingHttpResponse(_chunks(path, start, end - start + 1), status=206, content_type='audio/mpeg')
        resp['Content-Range'] = f'bytes {start}-{end}/{size}'
        resp['Content-Length'] = str(end - start + 1)
    resp['Accept-Ranges'] = 'bytes'
    resp['Cache-Control'] = 'public, max-age=86400'
    return resp


# --- наука на планшете станции ---------------------------------------------------------------

def _science_op(request, op):
    game, station, data = request.rg_game, request.rg_post, request.POST
    if op == 'report':
        replaces = data.get('replaces') or None
        counts = {key[2:]: value for key, value in data.items() if key.startswith('c_')}
        report = services.create_report(game, station, data.get('kind', ''), data.get('key', ''),
                                         data.get('conclusion', ''), data.get('value'), data.get('signer', ''),
                                         replaces=int(replaces) if replaces and replaces.isdigit() else None,
                                         counts=counts)
        return {'id': report.pk}
    if op == 'withdraw':
        services.withdraw_report(game, station, data.get('id', ''))
        return None
    if op == 'analyze':
        counts = {key[2:]: value for key, value in data.items() if key.startswith('c_')}
        return services.analyze(game, station, data.get('sample', ''), counts, data.get('shape', ''))
    if op == 'track':
        return services.track(game, station, data.get('sector', ''))
    if op == 'untrack':
        services.untrack(game, station, data.get('id', ''))
        return None
    if op == 'session_open':
        services.session_open(game, station, data.get('target', ''))
        return None
    if op == 'session_join':
        services.session_join(game, station)
        return None
    if op == 'session_enter':
        return {'ok': services.session_enter(game, station, data.getlist('n'))}
    if op == 'session_abort':
        services.session_abort(game, station)
        return None
    raise services.ActionError('Неизвестная команда')


@post_required
@require_POST
def post_science(request, op):
    if request.rg_post not in engine.STATIONS:
        return _error('На этом посту научных приборов нет', 403)
    try:
        result = _science_op(request, op)
    except services.ActionError as exc:
        return _error(str(exc))
    return _json({'ok': True, 'result': result, **_state(request)})


# --- пульт мастера ----------------------------------------------------------------------------

@staff_member_required
def master_index(request):
    if request.method == 'POST':
        title = request.POST.get('title', '').strip() or 'Родиния и Гагарин'
        game = services.create_game(title)
        return redirect('rg:master_game', game_id=game.pk)
    return render(request, 'rg/master_index.html', {'games': Game.objects.all()[:50]})


def cup_groups(content) -> list:
    """Шаблоны ЦУП для блока пульта по актам — в порядке, в каком они стоят в шагах хода игры."""
    templates = {t.key: t for t in content.cup.templates}
    used, groups = set(), []
    for act in content.acts:
        keys = []
        for step in act.steps:
            for a in step.actions:
                kind, _, value = a.op.partition(':')
                key = value.partition('@')[0]
                if kind == 'cup' and key not in used:
                    used.add(key)
                    keys.append(key)
        if keys:
            groups.append({'title': act.title, 'templates': [templates[k] for k in keys]})
    rest = [t for t in content.cup.templates if t.key not in used]
    if rest:
        groups.append({'title': 'Вне шагов хода игры', 'templates': rest})
    return groups


def cup_forms(content) -> dict:
    """Поля шаблонов для формы свободного текста пульта (кнопка ✎)."""
    kinds = {('', False): 'open', ('', True): 'receipt', ('commander', False): 'commander',
             ('deputy', False): 'deputy'}
    return {t.key: {'to': t.audience, 'from': t.sender, 'addressee': t.addressee, 'text': t.text, 'cut': t.cut,
                    'kind': kinds.get((t.personal, t.receipt), 'commander' if t.personal == 'commander' else 'deputy')}
            for t in content.cup.templates}


@staff_member_required
@never_cache
def master_game(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    content = services.content_of(game)
    return render(request, 'rg/master_game.html', {
        'cup_groups': cup_groups(content),
        'cup_forms': cup_forms(content),
        'cup_senders': content.cup.senders,
        'cup_audiences': [('all', 'Всем постам'), ('stations', 'Обеим станциям'),
                          *[(p.id, p.title) for p in content.posts]],
        'stations': [(p.id, p.title) for p in content.posts if p.kind == 'station'],
        'game': game,
        'content': content,
        'consoles': Console.objects.filter(game=game).order_by('station'),
        'colors_json': json.dumps({p.id: p.color for p in content.posts}),
        'scenes': loader.SCENE_LABELS,
        'controllable': [('gondwana', 'Гондвана-1'), ('laurasia', 'Лавразия-1')],
    })


@staff_member_required
@require_GET
@never_cache
def master_state(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    return JsonResponse(services.master_state(game))


def _cup_notice(rows) -> str:
    if rows and rows[0].status == 'lost':
        return 'Нет связи с поверхностью: сообщение не доставлено'
    return ''


def _run_op(game, op, request):
    """Выполняет одну команду пульта. Возвращает предупреждение для мастера (или пусто) либо бросает ActionError."""
    kind, _, value = op.partition(':')
    content = services.content_of(game)
    if kind == 'scene':
        services.scene(game, value)
    elif kind == 'radar':
        if value not in loader.RADAR_OPS:
            raise services.ActionError('Неизвестная команда радара')
        services.set_running(game, value == 'run')
    elif kind == 'sound':
        key, _, channel = value.partition('@')
        services.play(game, key, channel or None)
    elif kind == 'stop':
        services.stop(game, value or 'all')
    elif kind == 'radio':
        services.set_radio(game, value)
    elif kind == 'obj':
        oid, _, cmd = value.partition(':')
        if cmd == 'remove':
            services.remove_object(game, oid)
        else:
            try:
                n = int(request.POST.get('n', 1))
            except ValueError:
                n = 1
            services.control(game, oid, cmd, n, master=True)
    elif kind == 'console':
        station, _, cmd = value.partition(':')
        if station == 'all' and cmd == 'lock':
            services.lock_consoles(game)
        elif station not in content.consoles:
            raise services.ActionError('Неизвестная консоль')
        elif cmd == 'more':
            services.set_rockets(game, station, +1)
        elif cmd == 'less':
            services.set_rockets(game, station, -1)
        elif cmd == 'code':
            services.set_code(game, station, request.POST.get('code', ''))
        elif cmd == 'key2':
            services.set_deputy_key(game, station, request.POST.get('code', ''))
        else:
            raise services.ActionError('Неизвестная команда консоли')
    elif kind == 'cup':
        key, _, chosen = value.partition('@')
        rows = services.send_template(game, key, chosen or None)
        return _cup_notice(rows)
    elif kind == 'cupfree':
        data = request.POST
        rows = services.send_free(game, data.get('to', ''), data.get('from', ''), data.get('text', ''),
                                  data.get('kind', 'open'), data.get('cut') in ('1', 'true', 'on'),
                                  data.get('addressee', ''), data.get('template', ''))
        return _cup_notice(rows)
    elif kind == 'link':
        if value not in loader.LINK_OPS:
            raise services.ActionError('Неизвестная команда связи')
        services.set_link(game, value == 'down')
    elif kind == 'fuel':
        station, _, cmd = value.partition(':')
        if station == 'burn':
            services.burn_fuel(game)
        elif cmd == 'set':
            services.set_fuel(game, station, request.POST.get('value', ''))
        else:
            raise services.ActionError('Неизвестная команда топлива')
    elif kind == 'spectro':
        if value == 'save':
            services.set_spectro(game, request.POST.get('data', ''))
        elif value == 'reset':
            services.set_spectro(game, None)
        else:
            raise services.ActionError('Неизвестная команда спектрометра')
    elif kind == 'types':
        if value == 'save':
            services.set_sample_types(game, request.POST.get('data', ''))
        elif value == 'reset':
            services.set_sample_types(game, None)
        else:
            raise services.ActionError('Неизвестная команда типов образцов')
    elif kind == 'strike':
        if value not in loader.STRIKE_OPS:
            raise services.ActionError('Неизвестная команда наземной цели')
        services.set_strike(game, value == 'on')
    elif kind == 'science':
        cmd, _, arg = value.partition(':')
        if cmd == 'window':
            services.window_now(game)
        elif cmd == 'verdict':
            rid, _, verdict = arg.partition(':')
            services.set_verdict(game, rid, verdict)
        elif cmd == 'news':
            services.report_news(game, arg, request.POST.get('sound', ''))
        elif cmd == 'session_abort':
            services.session_master_abort(game)
        else:
            raise services.ActionError('Неизвестная команда науки')
    else:
        raise services.ActionError('Неизвестная команда')


@staff_member_required
@require_POST
def master_action(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    try:
        notice = _run_op(game, request.POST.get('op', ''), request) or ''
    except services.ActionError as exc:
        return JsonResponse({'ok': False, 'error': str(exc), **services.master_state(game)}, status=400)
    return JsonResponse({'ok': True, 'notice': notice, **services.master_state(game)})
