"""Лёгкое состояние поста для опроса со всех страниц игрока.

Ответ содержит только то, что нужно странице, чтобы понять «что-то изменилось»: старт и паузу сеанса,
фазу и ревизию финала, число непрочитанных фрагментов, есть ли активные жетоны и непрозрачные метки изменений.
Никаких текстов, кодов, символов, позывных и чужих заявок.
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


def post_mark(player, minutes) -> str:
    """Метка того, что показывает пост: старт, режимы работ, потолок этапа."""
    values = player.sync_values()
    cap = engine.stage_cap(engine.stage(minutes))
    mode_of = getattr(services, 'param_mode', None)
    modes = tuple(
        (key, mode_of(player, key, minutes) if mode_of else engine.mode_of(values, key, minutes), values[key] >= cap)
        for key in engine.PARAMS)
    game = player.game
    return _mark(game.is_started, getattr(game, 'is_paused', False), modes, player.cards, player.radio_level,
                 services.evade_ok(player))


@player_required
@require_GET
@never_cache
def player_state(request):
    player = request.player
    game = player.game
    services.sync_fragments(player)
    tokens = services.active_tokens(player)
    finale = Finale.objects.filter(game=game).values('phase', 'revision').first() or {'phase': 'closed',
                                                                                      'revision': 0}
    return JsonResponse({
        'started': game.is_started,
        'paused': bool(getattr(game, 'is_paused', False)),
        'phase': finale['phase'],
        'revision': finale['revision'],
        'unseen': services.unseen_fragments(player),
        'has_tokens': bool(tokens),
        'tokens': _mark(tuple(t.pk for t in tokens)) if tokens else '',
        'post': post_mark(player, game.game_minutes()),
    })
