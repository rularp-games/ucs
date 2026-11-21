"""Вход в дополнительную работу для шаблонов поста и итога. Только чтение; правила — `ls.practice`."""

from django import template

register = template.Library()


@register.simple_tag
def practice_offers(player):
    """Ветки с открытой дополнительной работой (пусто до старта, на паузе и в финале)."""
    from ..practice import offers

    return offers(player) if player is not None else []


@register.simple_tag
def practice_offer(player, param):
    """Дополнительная работа по одной ветке или None."""
    return next((o for o in practice_offers(player) if o['key'] == param), None)
