"""Порядок игроков по ролям контента и исходные тексты с метками рода в уже выданном.

Раньше `FragmentDelivery.text` и `Purchase.payload` хранили текст с уже подставленным родом, и смена
пола роли не меняла выданное. Теперь там хранится исходник с метками `{Позывной:м|ж}`, а род
подставляется при показе. Здесь исходник восстанавливается по `fragment_id` (свои — `<роль>/<тип>`,
служебные — `program/<id>`, чужие — `<роль>/<id обрывка>`) и по `Purchase.key` (досье — `<роль>:<часть>`,
перехват — id обрывка, прежние темы о себе — тип своего фрагмента). Исходник ставится, только если
выданный текст — это он же при каком-то выборе рода; иначе (текст правили после выдачи, исходник не
найден, контент не читается) строка остаётся как есть. Обратная миграция подставляет род по текущему
полу ролей игры.
"""

import re

from django.db import migrations


def _pattern(raw: str, mark) -> re.Pattern:
    """Регулярное выражение: исходник при любом выборе рода в каждой метке."""
    parts, pos = [], 0
    for m in mark.finditer(raw):
        parts.append(re.escape(raw[pos:m.start()]))
        parts.append(f'(?:{re.escape(m.group(2))}|{re.escape(m.group(3))})')
        pos = m.end()
    parts.append(re.escape(raw[pos:]))
    return re.compile(''.join(parts), re.S)


def _sources(content) -> tuple[dict[str, str], dict[str, str]]:
    """Исходники с метками: по `fragment_id` и по ключу покупки досье."""
    fragments, dossier = {}, {}
    for c in content.characters:
        for pack in c.memory:
            fragments[f'{c.id}/{pack.type}'] = pack.text
        for extra in c.extras:
            fragments[extra.id] = extra.text
        for part, text in c.dossier.items():
            dossier[f'{c.id}:{part}'] = text
    for pack in content.program:
        fragments[f'program/{pack.id}'] = pack.text
    return fragments, dossier


def _restore(stored: str, raw: str | None, mark) -> str | None:
    if not raw or not mark.search(raw) or stored == raw:
        return None
    return raw if _pattern(raw, mark).fullmatch(stored) else None


def forward(apps, schema_editor):
    from ls.loader import GENDER_MARK, ContentError, get_content

    Game = apps.get_model('ls', 'Game')
    Player = apps.get_model('ls', 'Player')
    FragmentDelivery = apps.get_model('ls', 'FragmentDelivery')
    Purchase = apps.get_model('ls', 'Purchase')
    for game in Game.objects.all():
        try:
            content = get_content(game.content_name)
        except (ContentError, OSError):
            continue
        order = {c.id: n for n, c in enumerate(content.characters)}
        fragments, dossier = _sources(content)
        for player in Player.objects.filter(game=game):
            position = order.get(player.character_id, 0)
            if player.position != position:
                player.position = position
                player.save(update_fields=['position'])
        for d in FragmentDelivery.objects.filter(player__game=game):
            raw = _restore(d.text, fragments.get(d.fragment_id), GENDER_MARK)
            if raw is not None:
                d.text = raw
                d.save(update_fields=['text'])
        for p in Purchase.objects.filter(player__game=game).select_related('player'):
            if p.kind == 'flight':
                source = dossier.get(p.key)
            elif p.kind == 'extract':
                source = fragments.get(p.key)
            elif p.kind == 'self':
                source = fragments.get(f'{p.player.character_id}/{p.key}')
            else:
                source = None
            raw = _restore(p.payload, source, GENDER_MARK)
            if raw is not None:
                p.payload = raw
                p.save(update_fields=['payload'])


def backward(apps, schema_editor):
    from ls.loader import GENDER_MARK, ContentError, get_content

    Game = apps.get_model('ls', 'Game')
    Player = apps.get_model('ls', 'Player')
    FragmentDelivery = apps.get_model('ls', 'FragmentDelivery')
    Purchase = apps.get_model('ls', 'Purchase')
    for game in Game.objects.all():
        try:
            genders = {c.callsign: c.gender for c in get_content(game.content_name).characters}
        except (ContentError, OSError):
            genders = {}
        genders.update(Player.objects.filter(game=game).values_list('callsign', 'gender'))

        def render(text: str) -> str:
            return GENDER_MARK.sub(lambda m: m.group(2) if genders.get(m.group(1), 'm') == 'm' else m.group(3), text)

        for d in FragmentDelivery.objects.filter(player__game=game):
            if GENDER_MARK.search(d.text):
                d.text = render(d.text)
                d.save(update_fields=['text'])
        for p in Purchase.objects.filter(player__game=game):
            if GENDER_MARK.search(p.payload):
                p.payload = render(p.payload)
                p.save(update_fields=['payload'])


class Migration(migrations.Migration):

    dependencies = [
        ('ls', '0011_roster_schedule_no_radio'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
