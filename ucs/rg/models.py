from __future__ import annotations

from django.db import models

POST_CHOICES = [
    ('gondwana', 'Гондвана'),
    ('laurasia', 'Лавразия'),
    ('connector', 'Стыковочный узел'),
]
CHANNEL_CHOICES = [('all', 'Все посты'), *POST_CHOICES]
STATION_CHOICES = POST_CHOICES[:2]


class Game(models.Model):
    """Сеанс игры. Мир радара целиком в `world`; `version` растёт при каждой записи мира.

    Мир двигается не фоновым процессом, а при опросе: прошедшие с `tick_at` целые секунды
    досчитываются шагами (`engine.advance`). Запись идёт через сравнение `version`, поэтому
    два планшета, опросившие сервер одновременно, не посчитают одни и те же шаги дважды.
    """

    title = models.CharField('название', max_length=200)
    content_name = models.CharField('контент', max_length=64, default='game')
    world = models.JSONField('мир радара', default=dict, blank=True)
    version = models.PositiveIntegerField('версия мира', default=0)
    running = models.BooleanField('радар идёт', default=False)
    tick_at = models.DateTimeField('время последнего шага', null=True, blank=True)
    # Растёт, когда мастер запирает консоли: старые отпирания в сессиях планшетов перестают действовать.
    console_lock = models.PositiveIntegerField('поколение замка консолей', default=0)
    # Сдвиг окон связи в шагах радара: мастер «открывает окно сейчас».
    comm_shift = models.PositiveIntegerField('сдвиг окна связи', default=0)
    # Обрыв связи с поверхностью (И-6): лента ЦУП недоступна, донесения ждут. link_tick — шаг радара,
    # с которого связь снова есть: донесения не уходят «задним числом» в окно, открытое при обрыве.
    link_down = models.BooleanField('нет связи с поверхностью', default=False)
    link_tick = models.PositiveIntegerField('шаг восстановления связи', default=0)
    # Режим «Наземная цель» на консолях станций (И-5, Ф-5в): включает мастер на сеанс.
    strike_enabled = models.BooleanField('наземная цель включена', default=False)
    # Правка мастера на сеанс: список минералов и таблицы расшифровки станций
    # ({'minerals': {...}, 'tables': {...}}, см. loader.minerals_data). Пусто — как в YAML.
    spectro = models.JSONField('минералы спектрометра', default=dict, blank=True)
    # Правка мастера на сеанс: типы экземпляров для донесения «Минералы» ({'types': {цвет: {name, valuable}}},
    # см. loader.sample_types_data). Пусто — как в YAML.
    sample_types = models.JSONField('типы образцов', default=dict, blank=True)
    # Фоновое радио на планшетах (часовые плейлисты, раздел radio YAML): программа и момент включения.
    # Пусто — радио молчит. Оповещения каналов звучат поверх: на время оповещения радио приглушается.
    radio = models.CharField('радио', max_length=32, blank=True, default='')
    radio_at = models.DateTimeField('радио включено', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'сеанс'
        verbose_name_plural = 'сеансы'

    def __str__(self) -> str:
        return self.title


class Channel(models.Model):
    """Звуковой канал: что сейчас играет на планшетах канала и с какого момента."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='channels')
    name = models.CharField('канал', max_length=16, choices=CHANNEL_CHOICES)
    sound = models.CharField('звук', max_length=64, blank=True, default='')
    started_at = models.DateTimeField('начало', null=True, blank=True)
    revision = models.PositiveIntegerField('ревизия', default=0)

    class Meta:
        unique_together = [('game', 'name')]
        verbose_name = 'звуковой канал'
        verbose_name_plural = 'звуковые каналы'

    def __str__(self) -> str:
        return f'{self.game}: {self.name} — {self.sound or "тишина"}'


class Console(models.Model):
    """Консоль ракетной установки станции (скрытый раздел «Служебный доступ»): код и число оставшихся ракет."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='consoles')
    station = models.CharField('станция', max_length=16, choices=STATION_CHOICES)
    code = models.CharField('код', max_length=8)
    rockets = models.PositiveIntegerField('ракет', default=0)
    # Второй ключ заместителя командира: пуск по наземной цели и шифровки «лично заместителю».
    deputy_key = models.CharField('второй ключ', max_length=8, default='')
    # Наземная цель: одна на станцию. Пока strike_at пусто, пуска не было.
    strike_sector = models.CharField('сектор наземной цели', max_length=16, blank=True, default='')
    strike_at = models.DateTimeField('пуск по наземной цели', null=True, blank=True)

    class Meta:
        unique_together = [('game', 'station')]
        verbose_name = 'консоль ракет'
        verbose_name_plural = 'консоли ракет'

    def __str__(self) -> str:
        return f'{self.game}: {self.station}'


class Event(models.Model):
    """Журнал сеанса для мастера: стыковки, уничтожения, пуски, неверные коды, действия пульта."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='events')
    at = models.DateTimeField(auto_now_add=True)
    kind = models.CharField('тип', max_length=16)
    text = models.CharField('текст', max_length=300)

    class Meta:
        ordering = ['-at', '-pk']
        verbose_name = 'событие'
        verbose_name_plural = 'события'

    def __str__(self) -> str:
        return self.text


REPORT_STATUS = [('queued', 'в очереди'), ('sent', 'отправлено'), ('withdrawn', 'отозвано')]
VERDICT_CHOICES = [('ok', 'верно'), ('partial', 'частично'), ('wrong', 'неверно'), ('unknown', 'нет в ключе')]


class Report(models.Model):
    """Донесение станции на поверхность. Уходит в ближайшее окно связи (по шагам радара).

    `verdict` ставит сервер по ключу из YAML; `master_verdict` — поправка мастера. Ни то ни другое
    на планшет не отдаётся. Новость об успехе запускает мастер, `news_at` — когда.
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='reports')
    station = models.CharField('станция', max_length=16, choices=STATION_CHOICES)
    number = models.PositiveIntegerField('номер бланка', default=0)
    kind = models.CharField('тип', max_length=16)
    key = models.CharField('сектор или образец', max_length=16)
    conclusion = models.CharField('вывод', max_length=16)
    value = models.IntegerField('число', null=True, blank=True)
    # Минералы: подсчёт экземпляров по цветам {цвет: число}; у других типов пусто.
    counts = models.JSONField('экземпляры', default=dict, blank=True)
    signer = models.CharField('подпись', max_length=40)
    status = models.CharField('статус', max_length=16, choices=REPORT_STATUS, default='queued')
    verdict = models.CharField('вердикт сервера', max_length=16, choices=VERDICT_CHOICES)
    master_verdict = models.CharField('вердикт мастера', max_length=16, choices=VERDICT_CHOICES, blank=True, default='')
    queued_tick = models.PositiveIntegerField('шаг постановки в очередь')
    sent_tick = models.PositiveIntegerField('шаг отправки', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField('отправлено', null=True, blank=True)
    news = models.CharField('новость', max_length=64, blank=True, default='')
    news_at = models.DateTimeField('новость запущена', null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'донесение'
        verbose_name_plural = 'донесения'

    @property
    def effective_verdict(self) -> str:
        return self.master_verdict or self.verdict

    def __str__(self) -> str:
        return f'{self.station}: {self.kind} {self.key}'


class Analysis(models.Model):
    """Анализ образца на спектрометре станции: подсчёт капелек и форма."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='analyses')
    station = models.CharField('станция', max_length=16, choices=STATION_CHOICES)
    number = models.PositiveIntegerField('номер акта', default=0)
    sample = models.CharField('образец', max_length=16)
    counts = models.JSONField('подсчёт', default=dict)
    shape = models.CharField('форма', max_length=16)
    matched = models.BooleanField('спектр сошёлся', default=False)
    tick = models.PositiveIntegerField('шаг')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'анализ образца'
        verbose_name_plural = 'анализы образцов'

    def __str__(self) -> str:
        return f'{self.station}: №{self.sample}'


class Session(models.Model):
    """Совместный сеанс интерферометра. Состояние — словарь `science.new_session` в `data`.

    Запись — со сравнением `version`, как у мира: две станции, вводящие числа одновременно,
    не затрут друг друга.
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='sessions')
    status = models.CharField('состояние', max_length=16, default='waiting')
    data = models.JSONField('сеанс', default=dict)
    version = models.PositiveIntegerField('версия', default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'совместный сеанс'
        verbose_name_plural = 'совместные сеансы'

    def __str__(self) -> str:
        return f'{self.game}: {self.data.get("target")} — {self.status}'


MESSAGE_STATUS = [('delivered', 'доставлено'), ('lost', 'не доставлено: нет связи')]
ANSWER_CHOICES = [('accept', 'Принял'), ('refuse', 'Отказываюсь')]
PERSONAL_CHOICES = [('commander', 'лично командиру'), ('deputy', 'лично заместителю')]


class Message(models.Model):
    """Сообщение ЦУП на ленте поста (И-1). Одна строка — один пост-адресат; отправка «всем» или
    «станциям» даёт по строке на пост с общим `batch`, чтобы у каждого поста была своя квитанция.

    `personal` — шифровка (И-2): текст на пост не уходит, пока его не открыли кодом консоли или вторым
    ключом. `status = lost` — отправлено при обрыве связи и до поста не дошло, видно только на пульте.
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='messages')
    batch = models.PositiveIntegerField('отправка', default=0)
    template = models.CharField('шаблон', max_length=64, blank=True, default='')
    post = models.CharField('пост', max_length=16, choices=POST_CHOICES)
    sender = models.CharField('от кого', max_length=120)
    addressee = models.CharField('кому', max_length=120)
    text = models.TextField('текст')
    personal = models.CharField('шифровка', max_length=16, choices=PERSONAL_CHOICES, blank=True, default='')
    receipt = models.BooleanField('с квитанцией', default=False)
    cut = models.BooleanField('обрывок', default=False)
    status = models.CharField('доставка', max_length=16, choices=MESSAGE_STATUS, default='delivered')
    answer = models.CharField('ответ', max_length=16, choices=ANSWER_CHOICES, blank=True, default='')
    answered_at = models.DateTimeField('ответ дан', null=True, blank=True)
    answered_down = models.BooleanField('ответ без связи', default=False)
    opened_at = models.DateTimeField('шифровка открыта', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'сообщение ЦУП'
        verbose_name_plural = 'сообщения ЦУП'

    def __str__(self) -> str:
        return f'{self.post}: {self.text[:40]}'
