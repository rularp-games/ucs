"""Мастерские материалы: полные вводные ролей сеанса и данные, уже выданные игроку.

Только чтение. Модуль не вызывает `services.sync_fragments` и `services.mark_fragments_seen`, ничего
не создаёт и не сохраняет: открытие мастерской страницы не выдаёт фрагменты, не отмечает их
просмотренными и не трогает часы, задачи и финал. Источник текстов — контент сервера
(`data/<контент>.yaml`), сюжетный репозиторий на сервере не нужен.
"""

from __future__ import annotations

from django.db.models import Count, Q

from . import services
from .loader import DOSSIER_PART_TITLES, DOSSIER_PARTS, MEMORY_THEME_TITLES, get_content, render_gender
from .models import FragmentDelivery, Game, Player, Purchase

# Названия шести личных фрагментов — как в каноне (game-design.md, §7, «Основные утечки»).
MEMORY_TYPE_TITLES = {
    'name': 'Имя',
    'memory': 'Сцена и код',
    'link': 'Связь / адресат',
    'body': 'Новое тело',
    'death': 'Смерть прежнего тела',
    'arrival': 'Основание',
}
# Чего в контенте сервера нет: эти части роли есть только в каноне и в веб не переносятся.
CANON_ONLY = ('мастерская основа', 'основание набора', 'связи', 'социальная зацепка')
CANON_REF = 'game-design.md, §7 «Пятнадцать ролей»'
SCRIPT_REF = 'game-design.md, §10 «Воркшоп, ведение и финал»'


def roster(game: Game) -> dict:
    """Список ролей сеанса: игрок, имя в выбранном роде, счётчики уже выданного.

    `missing` — роли контента, которых в этом сеансе нет (состав меньше 15 или набран вручную)."""
    content = get_content(game.content_name)
    players = list(game.players.annotate(
        own_count=Count('fragments', filter=Q(fragments__own=True), distinct=True),
        foreign_count=Count('fragments', filter=Q(fragments__own=False) & ~Q(fragments__owner_id=''),
                            distinct=True),
        unseen_count=Count('fragments', filter=Q(fragments__seen_at=None), distinct=True),
        dossier_count=Count('purchases', filter=Q(purchases__kind='flight'), distinct=True),
        archive_count=Count('archive_opens', distinct=True),
    ))
    in_game = {p.character_id for p in players}
    rows = []
    for p in players:
        character = content.character(p.character_id)
        rows.append({'player': p, 'name': character.names[p.gender], 'own_total': len(character.memory)})
    return {
        'rows': rows,
        'missing': [c for c in content.characters if c.id not in in_game],
        'total': len(content.characters),
    }


def _callsign_of(content, character_id: str) -> str:
    try:
        return content.character(character_id).callsign
    except KeyError:
        return character_id


def role_material(game: Game, player: Player) -> dict:
    """Полная вводная роли игрока из контента: имена, досье, шесть личных фрагментов и три
    дополнительных обрывка с минутой открытия. Тексты — по текущему роду ролей сеанса.

    У каждой части — что из неё уже есть в сеансе: свой фрагмент у игрока (`delivery`), обрывок
    у других игроков (`receivers`), часть досье у купивших (`readers`). Только чтение."""
    content = get_content(game.content_name)
    character = content.character(player.character_id)
    genders = services.game_genders(game)
    own = {d.fragment_id: d for d in player.fragments.filter(own=True)}
    memory = [{
        'type': pack.type,
        'title': MEMORY_TYPE_TITLES[pack.type],
        'minute': content.schedule.memory[pack.type],
        'text': render_gender(pack.text, genders),
        'delivery': own.get(f'{character.id}/{pack.type}'),
    } for pack in character.memory]

    extra_ids = [e.id for e in character.extras]
    receivers: dict[str, list] = {}
    for d in (FragmentDelivery.objects.filter(player__game=game, fragment_id__in=extra_ids)
              .select_related('player').order_by('created_at', 'id')):
        receivers.setdefault(d.fragment_id, []).append(d)
    extras = [{
        'id': e.id.split('/', 1)[1],
        'minute': e.not_before,
        'text': render_gender(e.text, genders),
        'receivers': receivers.get(e.id, []),
    } for e in character.extras]

    keys = [f'{character.id}:{part}' for part in DOSSIER_PARTS]
    readers: dict[str, list] = {}
    for p in (Purchase.objects.filter(player__game=game, kind='flight', key__in=keys)
              .select_related('player').order_by('created_at', 'id')):
        readers.setdefault(p.key.split(':', 1)[1], []).append(p)
    dossier = [{
        'part': part,
        'title': DOSSIER_PART_TITLES[part],
        'minute': content.dossier_locks[part],
        'text': render_gender(character.dossier[part], genders),
        'readers': readers.get(part, []),
    } for part in DOSSIER_PARTS]

    return {
        'character': character,
        'name': character.names[player.gender],
        'names': character.names,
        'source_gender': character.gender,
        'source_label': services.source_labels(game).get(character.id, ''),
        'memory': memory,
        'extras': extras,
        'dossier': dossier,
        'canon_only': CANON_ONLY,
        'canon_ref': CANON_REF,
    }


def _trigger_text(trigger: str) -> str:
    """Причина выдачи фрагмента словами (формат `trigger` — в `models.FragmentDelivery`)."""
    kind, _, arg = trigger.partition(':')
    if kind == 'own':
        return 'по расписанию'
    if kind == 'program':
        return 'служебная, по расписанию'
    if kind == 'dark':
        return 'возврат из темноты'
    if kind == 'crosstalk':
        return f'перекрёстная помеха, {arg}-я минута'
    if kind == 'card':
        return f'перехват за допуск № {arg}'
    return trigger


def received(game: Game, player: Player) -> dict:
    """Что игрок уже получил на пост — с текстом, чьё это и прочитано ли. Только выданное.

    `fragments` — свои, чужие и служебные фрагменты в порядке выдачи; у чужих раскрыт владелец
    (игроку виден только `source`). `dossier` — купленные части досье с настоящим позывным дела.
    `archive` — открытые записи архива. `other` — прочие карточки прежних игр. Все тексты (`text`) —
    по текущему роду ролей сеанса, как их сейчас видит игрок."""
    content = get_content(game.content_name)
    genders = services.game_genders(game)
    fragments = []
    for d in player.fragments.all():
        if d.own:
            kind, title = 'own', MEMORY_TYPE_TITLES.get(d.fragment_id.split('/')[-1], d.fragment_id)
        elif d.owner_id:
            kind = 'foreign'
            title = f'{_callsign_of(content, d.owner_id)} · обрывок {d.fragment_id.split("/")[-1]}'
        else:
            kind, title = 'program', 'Служебная запись'
        fragments.append({'d': d, 'kind': kind, 'title': title, 'how': _trigger_text(d.trigger),
                          'text': services.shown(d.text, genders)})

    purchases = list(player.purchases.all())
    cases = {c['character_id']: c['label'] for c in services.dossier_cases_of(player)}
    dossier, other = [], []
    for p in purchases:
        if p.kind == 'flight' and p.key:
            character_id, _, part = p.key.partition(':')
            dossier.append({'p': p, 'label': cases.get(character_id, ''),
                            'callsign': _callsign_of(content, character_id),
                            'part': DOSSIER_PART_TITLES.get(part, part), 'text': services.shown(p.payload, genders)})
        elif p.kind in ('self', 'program') or (p.kind == 'flight' and not p.key):
            other.append({'p': p, 'title': MEMORY_THEME_TITLES.get(p.key, '') if p.kind == 'self' else '',
                          'text': services.shown(p.payload, genders)})

    entries = {e.code: e for e in content.archive}
    archive = [{'o': o, 'title': entries[o.code].title, 'text': services.shown(entries[o.code].text, genders)}
               for o in player.archive_opens.all() if o.code in entries]

    return {
        'fragments': fragments,
        'own_count': sum(1 for f in fragments if f['kind'] == 'own'),
        'own_total': len(content.character(player.character_id).memory),
        'unseen_count': sum(1 for f in fragments if f['d'].seen_at is None),
        'dossier': dossier,
        'archive': archive,
        'other': other,
    }
