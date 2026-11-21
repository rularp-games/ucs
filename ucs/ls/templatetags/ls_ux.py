"""Помощники интерфейса поста: группировка работ и предел этапа. Только чтение, без записи в базу."""

from django import template

from .. import engine

register = template.Library()

PREFIX = 'ls-'


@register.filter
def item_count(section) -> int:
    """Сколько записей в разделе журнала (во всех группах)."""
    return sum(len(g.get('items') or []) for g in (section or {}).get('groups') or [])


@register.filter
def new_count(section) -> int:
    """Сколько новых записей в разделе журнала (`item.new`, если его передал backend)."""
    return sum(1 for g in (section or {}).get('groups') or [] for i in g.get('items') or [] if i.get('new'))


@register.filter
def next_group(schedule):
    """Первая неотправленная группа темноты с игроками этой игры (для карточки мастера)."""
    return next((g for g in schedule or [] if not g.get('sent') and g.get('callsigns')), None)


@register.simple_tag
def ux_works(params, player=None):
    """Разложить работы поста на рекомендованную, открытые, автоматику и закрытые.

    `params` — список из `views.post` (`key`, `title`, `model`, `value`, `mode`, иногда `capped`).
    Предел этапа берётся из `capped`, если его передал backend, иначе считается по игровому времени.
    Рекомендация — первая открытая работа не на автоматике и не на пределе; выбор остаётся свободным.
    """
    cap = None
    if player is not None and getattr(player, 'game', None) is not None:
        cap = engine.stage_cap(engine.stage(player.game.game_minutes()))
    open_items, auto_items, closed_items = [], [], []
    for p in params or []:
        item = dict(p)
        if 'capped' not in item:
            item['capped'] = (cap is not None and item.get('mode') not in (engine.MODE_CLOSED, engine.MODE_AUTO)
                              and item.get('value', 0) >= cap)
        mode = item.get('mode')
        if mode == engine.MODE_CLOSED:
            closed_items.append(item)
        elif mode == engine.MODE_AUTO:
            auto_items.append(item)
        else:
            open_items.append(item)
    ready = [i for i in open_items if not i['capped']]
    return {
        'next': ready[0] if ready else None,
        'open': open_items,
        'auto': auto_items,
        'closed': closed_items,
        'all_capped': bool(open_items) and not ready,
    }
