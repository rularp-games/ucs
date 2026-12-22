# ucs в Docker на локальном сервере

Сайт целиком работает на одном компьютере: ноутбуке, мини-ПК или сервере.
Интернет нужен только дома, чтобы собрать образы. На площадке он не нужен.

| Контейнер | Что делает |
| --- | --- |
| `web` | nginx: принимает запросы, отдаёт статику |
| `ucs` | приложение; при старте само применяет миграции |
| `worker` | фоновые задачи `/api/` |
| `db` | PostgreSQL, данные в томе `ucs_db` |
| `redis` | очередь фоновых задач |

Все команды — из корня репозитория.

## Дома, с интернетом

1. Установите Docker с Compose. В Ubuntu:

   ```shell
   sudo apt install docker.io docker-compose-v2
   sudo usermod -aG docker "$USER"
   ```

   После этого выйдите из системы и войдите снова. Группа `docker` даёт права,
   равные root.

2. Склонируйте репозиторий и создайте настройки:

   ```shell
   git clone https://github.com/rularp-games/ucs.git
   cd ucs
   cp docker/.env.example docker/.env
   openssl rand -hex 32   # для UCS_SECRET_KEY
   openssl rand -hex 32   # для UCS_DB_PASSWORD
   ```

   Впишите обе строки в `docker/.env`.

3. Скачайте и соберите образы, запустите сайт:

   ```shell
   docker compose -f docker/compose.yml pull db redis
   docker compose -f docker/compose.yml build
   docker compose -f docker/compose.yml up -d --wait
   ```

4. Создайте учётку мастера:

   ```shell
   docker compose -f docker/compose.yml exec ucs python manage.py createsuperuser
   ```

5. Откройте на самом сервере `http://localhost:8000/ls/master/` и войдите.

6. **Проверьте работу без интернета.** Отключите его, перезагрузите сервер
   и откройте сайт снова. Контейнеры запускаются сами вместе с Docker.

## Если сервер совсем без интернета

Docker на сервере должен быть установлен заранее. Образы соберите на другом
компьютере с такой же архитектурой процессора (обычно x86-64) и перенесите
на флешке.

На компьютере с интернетом, после шагов 1–2:

```shell
docker compose -f docker/compose.yml pull db redis
docker compose -f docker/compose.yml build
docker save ucs-app:local ucs-web:local postgres:16-alpine redis:7-alpine | gzip > ucs-images.tar.gz
```

Скопируйте на сервер `ucs-images.tar.gz` и каталог репозитория вместе
с `docker/.env`. На сервере:

```shell
docker load -i ucs-images.tar.gz
docker compose -f docker/compose.yml up -d --wait --no-build --pull never
```

Затем создайте учётку мастера, как в шаге 4.

## Сеть на площадке

Телефоны и планшеты должны быть в одной сети с сервером. Сайт отвечает по любому
адресу сервера, настраивать его не нужно. Узнать адрес: `hostname -I` на сервере.
Есть два варианта сети:

- **Роутер.** Подключите сервер кабелем. Лучше закрепить за ним адрес в настройках
  DHCP роутера: если адрес сменится посреди игры, игрокам придётся открыть сайт
  по новому и войти заново.
- **Ноутбук с точкой доступа**, без роутера. Сеть включает `field/larp-net up`,
  адрес — `10.42.0.1`. Подробнее в [field/README.md](../field/README.md).
  `field/ucs-serve` при этом не запускайте: он займёт тот же порт.

QR-код входа в ls ведёт на адрес, с которого открыта страница мастера. Открывайте её
по сетевому адресу: по `localhost` QR-кода не будет.

## Адреса

| Адрес | Что |
| --- | --- |
| `http://<адрес сервера>:8000/ls/` | «Потеряно соединение со спутниками»: вход игрока |
| `http://<адрес сервера>:8000/ls/master/` | мастерская часть |
| `http://<адрес сервера>:8000/rg/` | «Родиния и Гагарин»: выбор сеанса и поста |
| `http://<адрес сервера>:8000/rg/master/` | пульт |
| `http://<адрес сервера>:8000/sim/` | симулятор модели науки |
| `http://<адрес сервера>:8000/admin/` | админка |

`/api/` работает без пароля, поэтому не открывайте сайт в интернет и защитите
Wi-Fi паролем.

## Перед игрой

- Откройте `http://<адрес сервера>:8000/ls/` с телефона через Wi-Fi игры.
- На телефонах отключите мобильные данные или выберите «Оставаться подключённым»:
  без интернета Android может уйти с этой сети.
- На ноутбуке отключите сон и действие при закрытии крышки.
- Сделайте копию базы.

## Копия базы

Сохранить:

```shell
docker compose -f docker/compose.yml exec -T db pg_dump -U ucs -Fc ucs > ucs.dump
```

Восстановить (текущие данные будут заменены):

```shell
docker compose -f docker/compose.yml stop ucs worker
docker compose -f docker/compose.yml exec -T db pg_restore -U ucs -d ucs --clean --if-exists --single-transaction < ucs.dump
```

Если ошибок нет, запустите сайт. При ошибке база остаётся прежней, запускать
тоже можно:

```shell
docker compose -f docker/compose.yml up -d --wait --no-build --pull never
```

База `field/ucs-serve` (`ucs/db.sqlite3`) отдельная, сеансы и учётки из неё сюда
не попадают.

## Обновление

С интернетом, после копии базы:

```shell
git pull
docker compose -f docker/compose.yml build
docker compose -f docker/compose.yml up -d --wait
```

## Если что-то не работает

```shell
docker compose -f docker/compose.yml ps
docker compose -f docker/compose.yml logs --tail 100 ucs web
```

| Признак | Что делать |
| --- | --- |
| Нет QR-кода входа | Страница открыта по `localhost`. Откройте её по сетевому адресу сервера |
| На сервере открывается, с телефона нет | Телефон в другой сети, на роутере включена изоляция клиентов или порт закрыт файрволом |
| `port is already allocated` | Порт занят, например `field/ucs-serve`. Остановите его или смените `UCS_PORT` |
| Compose пытается что-то скачать | Не все образы на месте: проверьте `docker images`, загрузите архив ещё раз |
| `password authentication failed` | `UCS_DB_PASSWORD` изменили после первого запуска. Верните прежний |

Остановить: `docker compose -f docker/compose.yml stop`. Команда `down` тоже сохраняет
базу, а `down -v` **удаляет её**.
