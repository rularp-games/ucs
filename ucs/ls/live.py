"""Лёгкое состояние поста для опроса со всех страниц игрока.

Ответ содержит только то, что нужно странице, чтобы понять «что-то изменилось»: старт и паузу сеанса,
фазу и ревизию финала, число непрочитанных фрагментов, идёт ли сейчас вызов игрока в темноту (`in_dark`)
с непрозрачным номером вызова (`dark_id`, 0 — вызова нет), статус физической рации (`radio`: none, pending,
issued) с номером выдачи (`radio_id`, 0 — выдачи нет) и непрозрачные метки изменений.
Никаких текстов, кодов, символов, позывных, сообщений эфира и чужих заявок.
"""

from __future__ import annotations

import hashlib

from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import engine, services
from .models import Finale
from .views import player_required


def _mark(*parts) -> str:
    """Непрозрачная короткая метка: по ней видно изменение, но не содержание."""
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:12]


def radio_state(player) -> tuple[str, int]:
    """Текущая выдача физической рации: статус none / pending / issued и её номер (0 — выдачи нет)."""
    loan = services.active_radio(player)
    return services.radio_status(loan), loan.pk if loan else 0


def post_mark(player, minutes, radio=None) -> str:
    """Метка того, что показывает пост: старт, режимы работ, потолок этапа, допуски, статус рации."""
    values = player.sync_values()
    cap = engine.stage_cap(engine.stage(minutes))
    mode_of = getattr(services, 'param_mode', None)
    modes = tuple(
        (key, mode_of(player, key, minutes) if mode_of else engine.mode_of(values, key, minutes), values[key] >= cap)
        for key in engine.PARAMS)
    game = player.game
    return _mark(game.is_started, getattr(game, 'is_paused', False), modes, player.cards,
                 radio or radio_state(player), services.evade_ok(player))


@player_required
@require_GET
@never_cache
def player_state(request):
    player = request.player
    game = player.game
    services.sync_fragments(player)
    dark = services.active_dark_entry(player)
    radio = radio_state(player)
    finale = Finale.objects.filter(game=game).values('phase', 'revision').first() or {'phase': 'closed',
                                                                                      'revision': 0}
    return JsonResponse({
        'started': game.is_started,
        'paused': bool(getattr(game, 'is_paused', False)),
        'phase': finale['phase'],
        'revision': finale['revision'],
        'unseen': services.unseen_fragments(player),
        'in_dark': dark is not None,
        'dark_id': dark.pk if dark else 0,
        'radio': radio[0],
        'radio_id': radio[1],
        'post': post_mark(player, game.game_minutes(), radio),
    })
