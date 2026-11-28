"""Лента ЦУП и наземная цель «Родиния и Гагарин»: чистые функции без Django.

Конфигурация — объекты из `loader` (CupTemplate, Strike), здесь они читаются только по атрибутам.

- Лента ЦУП (И-1): сообщение с поверхности адресовано посту; «всем» и «станциям» раскладываются
  на отдельные посты, чтобы у каждого поста была своя квитанция.
- Обрыв связи (И-6): пока связи нет, до постов доходят только обрывки (`cut`) — «последнее
  сообщение». Остальное не доставляется и не копится: мастер видит его на пульте как недоставленное.
- Шифровка (И-2): сообщение лично командиру открывается кодом консоли станции, лично
  заместителю — вторым ключом. До правильного кода текст на пост не уходит.
- Квитанция (И-3): «Принял» или «Отказываюсь», один раз.
- Наземная цель (И-5, Ф-5в): код сектора со снимка своей станции и второй ключ заместителя.
"""

from __future__ import annotations

import re

STATIONS = ('gondwana', 'laurasia')
CONNECTOR = 'connector'
POSTS = (*STATIONS, CONNECTOR)

# Кому: все посты, обе станции, один пост или «станция на выбор мастера» (кнопка на каждую станцию).
AUDIENCES = ('all', 'stations', *POSTS, 'choose')
PERSONAL = {'commander': 'Лично командиру', 'deputy': 'Лично заместителю командира'}
ANSWERS = {'accept': 'Принял', 'refuse': 'Отказываюсь'}
STATUS = {'delivered': 'доставлено', 'lost': 'не доставлено: нет связи'}
CUT_MARK = '…'
NO_LINK = 'Канал недоступен'
NO_ACK = 'Нет подтверждения приёма'
TEXT_LIMIT = 600


class CupError(ValueError):
    """Действие отклонено: текст показывается мастеру или на планшете."""


# --- адресаты --------------------------------------------------------------------------------

def recipients(audience, chosen=None):
    """Посты, на которые уходит сообщение. `chosen` — пост для «станции на выбор»."""
    if audience == 'all':
        return POSTS
    if audience == 'stations':
        return STATIONS
    if audience == 'choose':
        if chosen not in STATIONS:
            raise CupError('Выберите станцию')
        return (chosen,)
    if audience in POSTS:
        if chosen not in (None, '', audience):
            raise CupError('У сообщения свой адресат')
        return (audience,)
    raise CupError('Неизвестный адресат')


def check(audience, personal, receipt, posts):
    """Сообщение допустимо: шифровка — только станциям (у узла нет консоли и замкома)."""
    if personal and personal not in PERSONAL:
        raise CupError('Шифровка — лично командиру или заместителю')
    if personal and any(p not in STATIONS for p in posts):
        raise CupError('Шифровка уходит только на станции: у узла нет консоли')
    if not posts:
        raise CupError('Нет адресата')


def addressee(audience, personal, posts, titles, label=''):
    """Строка «кому» на ленте. `label` из шаблона главнее; шифровке добавляется «лично…»."""
    if label:
        return label
    if personal:
        return PERSONAL[personal]
    if audience == 'all':
        return 'Всем постам'
    if audience == 'stations':
        return 'Станциям'
    return titles[posts[0]]


def clean_text(text):
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    if not text:
        raise CupError('Пустое сообщение')
    if len(text) > TEXT_LIMIT:
        raise CupError(f'Не длиннее {TEXT_LIMIT} знаков')
    return text


def cut_text(text):
    """Обрывок: если текст ещё не оборван, остаются первые две трети слов и многоточие."""
    text = text.rstrip()
    if text.endswith(CUT_MARK) or text.endswith('...'):
        return text
    words = text.split(' ')
    keep = max(1, (len(words) * 2) // 3)
    return ' '.join(words[:keep]).rstrip('.,;:!?—- ') + CUT_MARK


def needs_edit(text):
    """В тексте шаблона есть места для подстановки мастером: «[две фамилии]»."""
    return re.search(r'\[[^\]]+\]', text) is not None


def deliverable(link_down, cut):
    """Без связи до постов доходит только обрывок."""
    return not link_down or cut


# --- сообщение на посту ----------------------------------------------------------------------

def post_view(msg, opened):
    """Сообщение для ленты поста. `msg` — словарь полей строки; шифровка без кода — без текста.

    opened — шифровка открыта на этом планшете правильным кодом.
    """
    secret = bool(msg['personal'])
    out = {
        'id': msg['id'], 'at': msg['at'], 'from': msg['sender'], 'to': msg['addressee'],
        'cipher': secret, 'personal': msg['personal'], 'receipt': msg['receipt'], 'cut': msg['cut'],
        'answer': msg['answer'], 'answer_title': ANSWERS.get(msg['answer'], ''),
        'no_ack': bool(msg['answer'] and msg['answered_down']),
        'open': not secret or opened,
    }
    if out['open']:
        out['text'] = msg['text']
    else:
        out['title'] = f'Шифровка. {PERSONAL[msg["personal"]]}'
    return out


def check_answer(msg, answer, opened):
    if answer not in ANSWERS:
        raise CupError('Ответ — «Принял» или «Отказываюсь»')
    if not msg['receipt']:
        raise CupError('Это сообщение без квитанции')
    if msg['answer']:
        raise CupError('Ответ уже дан')
    if msg['personal'] and not opened:
        raise CupError('Сначала откройте шифровку')


# --- наземная цель ---------------------------------------------------------------------------

def strike_code(template, digits):
    """Код сектора по цифрам: буквы стоят в шаблоне, как в подписи снимка."""
    digits = str(digits or '').strip()
    if not re.fullmatch(r'[0-9]+', digits) or len(digits) != template.count('#'):
        raise CupError('Введите все цифры сектора')
    it = iter(digits)
    return ''.join(next(it) if ch == '#' else ch for ch in template)


def strike_region(strike, station, code):
    """Область сектора со снимка своей станции или None: чужие и выдуманные коды не принимаются."""
    return strike.sectors.get(station, {}).get(code)
