from __future__ import annotations

import math
from datetime import timedelta

from django.db import models
from django.utils import timezone

SYMBOL_CHOICES = [
    ('circle', 'круг'),
    ('square', 'квадрат'),
    ('triangle', 'треугольник'),
    ('cross', 'крест'),
    ('star', 'звезда'),
]
PARAM_CHOICES = [
    ('nav', 'Навигация'),
    ('move', 'Движение'),
    ('parts', 'Части'),
    ('sense', 'Восприятие'),
    ('fire', 'Огонь'),
    ('energy', 'Питание'),
]
PURCHASE_KINDS = [
    ('self', 'О себе (прежние игры)'),
    ('flight', 'О звене'),
    ('program', 'О программе (прежние игры)'),
    ('archive', 'Архив'),
    ('radio', 'Рация'),
    ('extract', 'Перехват чужого буфера'),
]
GENDER_CHOICES = [
    ('m', 'м'),
    ('f', 'ж'),
]
ARCHIVE_VIA = [
    ('code', 'код'),
    ('card', 'карта'),
]
TOKEN_TTL = timedelta(minutes=20)  # жетон, который никто не ввёл за этот срок, сгорает


class Game(models.Model):
    """Игровая сессия: одна на сеанс, у неё свой код входа и свои часы."""

    code = models.CharField('код входа', max_length=32, unique=True)
    title = models.CharField('название', max_length=200)
    content_name = models.CharField('контент', max_length=64, default='game')
    started_at = models.DateTimeField('старт', null=True, blank=True)
    clock_offset_seconds = models.IntegerField('сдвиг часов, с', default=0)
    # Мастерская (внеигровая) пауза: часы стоят с этого момента. Возобновление сдвигает started_at.
    paused_at = models.DateTimeField('пауза с', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f'{self.title} ({self.code})'

    @property
    def is_started(self) -> bool:
        return self.started_at is not None

    @property
    def is_paused(self) -> bool:
        return self.started_at is not None and self.paused_at is not None

    def game_minutes(self, now=None) -> float | None:
        """Игровое время в минутах от старта: now - started_at + сдвиг. None до старта.

        На паузе часы стоят: время считается на момент `paused_at` (сдвиг учитывается как обычно)."""
        if self.started_at is None:
            return None
        now = now or timezone.now()
        if self.paused_at is not None and now > self.paused_at:
            now = self.paused_at
        return (now - self.started_at).total_seconds() / 60 + self.clock_offset_seconds / 60


class Flight(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='flights')
    name = models.CharField('название', max_length=64)

    class Meta:
        ordering = ['id']

    def __str__(self) -> str:
        return self.name


class Player(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='players')
    flight = models.ForeignKey(Flight, on_delete=models.CASCADE, related_name='players')
    callsign = models.CharField('позывной', max_length=64)
    symbol = models.CharField('символ', max_length=16, choices=SYMBOL_CHOICES)
    is_imp = models.BooleanField('ИМП (не используется)', default=False)
    character_id = models.CharField('персонаж', max_length=32)
    gender = models.CharField('пол роли', max_length=1, choices=GENDER_CHOICES, default='m')

    sync_nav = models.PositiveSmallIntegerField(default=0)
    sync_move = models.PositiveSmallIntegerField(default=0)
    sync_parts = models.PositiveSmallIntegerField(default=0)
    sync_sense = models.PositiveSmallIntegerField(default=0)
    sync_fire = models.PositiveSmallIntegerField(default=0)
    sync_energy = models.PositiveSmallIntegerField(default=0)
    # Выданные и ещё не отвеченные задачи: {параметр: задача}. Лежат в базе, а не в сессии,
    # чтобы повторный вход или другой браузер не давали новую задачу вместо неудобной.
    tasks = models.JSONField('текущие задачи', default=dict, blank=True)

    cards = models.PositiveIntegerField('карты', default=0)
    radio_level = models.PositiveSmallIntegerField('рация', default=0)
    wrong_codes = models.PositiveSmallIntegerField('неверных кодов подряд', default=0)
    codes_blocked_until = models.DateTimeField('ввод кодов закрыт до', null=True, blank=True)
    # Финал: мастер явно выдал уклонение (иначе нужно move >= 50 и energy >= 50).
    evade_granted = models.BooleanField('уклонение выдано мастером', default=False)
    # Ручной допуск мастера к учебному огню (иначе огонь открывается восприятием 50).
    fire_granted = models.BooleanField('допуск к учебному огню', default=False)

    class Meta:
        ordering = ['flight_id', 'id']
        constraints = [
            models.UniqueConstraint(fields=['game', 'callsign'], name='ls_unique_callsign_per_game'),
        ]

    def __str__(self) -> str:
        return self.callsign

    def sync_values(self) -> dict[str, int]:
        return {
            'nav': self.sync_nav,
            'move': self.sync_move,
            'parts': self.sync_parts,
            'sense': self.sync_sense,
            'fire': self.sync_fire,
            'energy': self.sync_energy,
        }

    def get_sync(self, param: str) -> int:
        return getattr(self, f'sync_{param}')

    def set_sync(self, param: str, value: int) -> None:
        setattr(self, f'sync_{param}', value)


class DarkEntry(models.Model):
    """Группа, которую мастер отправил в темноту: каждому в ней выданы жетоны."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='dark_entries')
    created_at = models.DateTimeField(default=timezone.now)
    players = models.ManyToManyField(Player, related_name='dark_entries')
    # Номер группы из расписания (`dark_groups` в контенте); пусто — группа собрана вручную.
    group_no = models.PositiveSmallIntegerField('группа по расписанию', null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['game', 'group_no'], name='ls_unique_dark_group_per_game'),
        ]


class Token(models.Model):
    """Жетон: четырёхзначный код и символ, выданный игроку в темноте.

    Состояния: ждёт (не введён, срок не вышел), совпал (ввёл игрок с тем же символом),
    сгорел (ввёл игрок с другим символом), просрочен (срок вышел, никто не ввёл).
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='tokens')
    code = models.CharField(max_length=4)
    symbol = models.CharField(max_length=16, choices=SYMBOL_CHOICES)
    issued_to = models.ForeignKey(Player, null=True, blank=True, on_delete=models.SET_NULL, related_name='tokens_issued')
    issued_at = models.DateTimeField(default=timezone.now)
    dark_entry = models.ForeignKey(DarkEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name='tokens')
    used_by = models.ForeignKey(Player, null=True, blank=True, on_delete=models.SET_NULL, related_name='tokens_used')
    used_at = models.DateTimeField(null=True, blank=True)
    burned = models.BooleanField('сгорел при вводе', default=False)

    class Meta:
        ordering = ['-issued_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['game', 'code'], name='ls_unique_token_code_per_game'),
        ]

    def __str__(self) -> str:
        return f'{self.code} ({self.symbol})'

    @property
    def expires_at(self):
        return self.issued_at + TOKEN_TTL

    @property
    def minutes_left(self) -> int:
        """Сколько минут жетон ещё действует, с округлением вверх: игроку показывается остаток, а не время по часам."""
        seconds = (self.expires_at - timezone.now()).total_seconds()
        return max(0, math.ceil(seconds / 60))

    def is_expired(self, now=None) -> bool:
        return (now or timezone.now()) >= self.expires_at

    def is_valid(self, now=None) -> bool:
        """Можно ли ещё ввести жетон: никто не вводил и срок не вышел."""
        return self.used_by_id is None and not self.burned and not self.is_expired(now)

    def state(self, now=None) -> str:
        if self.used_by_id is not None:
            return 'burned' if self.burned else 'matched'
        return 'expired' if self.is_expired(now) else 'waiting'


class ArchiveOpen(models.Model):
    """Запись архива, открытая игроком: кодом или картой."""

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='archive_opens')
    code = models.CharField(max_length=4)
    via = models.CharField(max_length=8, choices=ARCHIVE_VIA)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['player', 'code'], name='ls_unique_archive_open_per_player'),
        ]


class Purchase(models.Model):
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='purchases')
    kind = models.CharField(max_length=16, choices=PURCHASE_KINDS)
    key = models.CharField('что выбрано', max_length=64, blank=True, default='')
    payload = models.TextField('выдано', blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'id']


class RadioMessage(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='radio_messages')
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='radio_messages')
    text = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-id']


class FragmentDelivery(models.Model):
    """Фрагмент, попавший на пост игрока: свой (по расписанию) или чужой (помеха).

    Текст подставляется при выдаче и дальше не меняется. `trigger` — причина выдачи:
    `own:<id>`, `dark:<группа>`, `crosstalk:<минута>`, `card:<n>`; вместе с уникальностью
    фрагмента это делает выдачу идемпотентной.
    """

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='fragments')
    fragment_id = models.CharField('фрагмент', max_length=80)
    owner_id = models.CharField('чья память (персонаж)', max_length=32)
    own = models.BooleanField('своя память', default=False)
    trigger = models.CharField('причина выдачи', max_length=64)
    source = models.CharField('метка источника', max_length=16, blank=True, default='')
    text = models.TextField('текст')
    created_at = models.DateTimeField(default=timezone.now)
    seen_at = models.DateTimeField('просмотрен в журнале', null=True, blank=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['player', 'fragment_id'], name='ls_unique_fragment_per_player'),
            models.UniqueConstraint(fields=['player', 'trigger'], name='ls_unique_fragment_trigger_per_player'),
        ]


FINALE_PHASES = [
    ('closed', 'закрыт'),
    ('open', 'выбор'),
    ('locked', 'зафиксирован, подтверждение'),
    ('resolved', 'разрешён'),
]
FINALE_ACTIONS = [
    ('station', 'Пуск по станции'),
    ('self', 'Пуск по себе'),
    ('board', 'Пуск по борту'),
    ('turn', 'Курс от станции'),
    ('evade', 'Уклонение'),
    ('refuse', 'Отказ'),
]


class Finale(models.Model):
    """Финал «Сбой системы свой–чужой»: один на игру, фазы меняет только мастер."""

    game = models.OneToOneField(Game, on_delete=models.CASCADE, related_name='finale')
    phase = models.CharField(max_length=16, choices=FINALE_PHASES, default='closed')
    revision = models.PositiveIntegerField('ревизия фазы', default=0)
    opened_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField('итог', default=dict, blank=True)
    # Готовность к уклонению по подготовке на момент открытия: {player_id: bool}. После открытия
    # правка синхронизации её не меняет; ручная выдача (`Player.evade_granted`) — до фиксации.
    evade_snapshot = models.JSONField('уклонение по подготовке при открытии', default=dict, blank=True)


class FinaleClaim(models.Model):
    """Заявка игрока в финале. Последняя до фиксации считается; пуск требует подтверждения."""

    player = models.OneToOneField(Player, on_delete=models.CASCADE, related_name='finale_claim')
    action = models.CharField(max_length=16, choices=FINALE_ACTIONS)
    target = models.ForeignKey(Player, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    changes = models.PositiveSmallIntegerField('смен заявки', default=0)
    updated_at = models.DateTimeField(default=timezone.now)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    aborted_at = models.DateTimeField(null=True, blank=True)


class FinaleEvent(models.Model):
    """Журнал мастера: заявки и подтверждения финала, смены фаз, ручные выдачи и правки игроков."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='finale_events')
    player = models.ForeignKey(Player, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    text = models.CharField(max_length=300)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'id']


class TaskAttempt(models.Model):
    """Журнал попыток для мастера: и задачи, и намеренные отказы."""

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='attempts')
    param = models.CharField(max_length=16, choices=PARAM_CHOICES)
    level = models.PositiveSmallIntegerField('sync на момент попытки', default=0)
    success = models.BooleanField(default=False)
    deviation = models.BooleanField('отказ', default=False)
    card = models.BooleanField('карта за отказ', default=False)
    stage = models.PositiveSmallIntegerField('этап', default=1)
    summary = models.JSONField('сводка задачи', default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-id']
