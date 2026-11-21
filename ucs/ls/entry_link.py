"""Адрес страницы входа для другого устройства и QR-код к нему.

Источник адреса:
1. `LS_PUBLIC_URL` (настройка Django или переменная окружения) — базовый сетевой
   адрес сайта: `http(s)://хост[:порт][/префикс]`. К нему добавляется путь входа.
2. Иначе — схема и хост текущего запроса (`request.get_host()` уже проверен
   по ALLOWED_HOSTS).

localhost, 127.0.0.0/8, ::1, 0.0.0.0 и :: с другого устройства не открываются,
поэтому QR-код для них не строится. Сетевые интерфейсы не перебираются.
QR-код ведёт только на страницу входа: без параметров, сеанса и секретов."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http.request import validate_host
from django.urls import get_script_prefix, reverse
from django.utils.safestring import mark_safe

from . import qr

ENV_NAME = 'LS_PUBLIC_URL'
MAX_URL_LENGTH = 200

STATUS_OK = 'ok'
STATUS_LOOPBACK = 'loopback'          # адрес работает только на этом компьютере
STATUS_INVALID = 'invalid'            # LS_PUBLIC_URL не прошёл проверку
STATUS_NOT_ALLOWED = 'not_allowed'    # хост из LS_PUBLIC_URL не входит в ALLOWED_HOSTS

SOURCE_ENV = 'env'
SOURCE_REQUEST = 'request'

_URL_CHARS = re.compile(r'[A-Za-z0-9._~:/\[\]-]+\Z')
_DNS_LABEL = re.compile(r'(?!-)[a-z0-9-]{1,63}(?<!-)\Z')
_IPV4_LIKE = re.compile(r'[0-9.]+\Z')
_PATH_SEGMENT = re.compile(r'[A-Za-z0-9._~-]+\Z')
_DEFAULT_PORTS = {'http': 80, 'https': 443}


class BadURL(ValueError):
    pass


@dataclass(frozen=True)
class Base:
    scheme: str
    host: str          # в нижнем регистре, IPv6 в квадратных скобках
    port: int | None   # None — порт схемы по умолчанию
    path: str          # '' или '/a/b' без завершающего '/'
    loopback: bool

    @property
    def origin(self) -> str:
        port = f':{self.port}' if self.port is not None else ''
        return f'{self.scheme}://{self.host}{port}'


@dataclass(frozen=True)
class EntryLink:
    status: str
    source: str
    url: str = ''
    svg: str = ''

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


def _check_host(hostname: str) -> tuple[str, bool]:
    if ':' in hostname:
        addr = ipaddress.IPv6Address(hostname)
        mapped = addr.ipv4_mapped
        local = addr.is_loopback or addr.is_unspecified or (
            mapped is not None and (mapped.is_loopback or mapped.is_unspecified))
        return f'[{addr.compressed}]', local
    if _IPV4_LIKE.match(hostname):
        addr4 = ipaddress.IPv4Address(hostname)
        return str(addr4), addr4.is_loopback or addr4.is_unspecified
    labels = hostname.split('.')
    if len(hostname) > 253 or not all(_DNS_LABEL.match(label) for label in labels):
        raise BadURL('недопустимое имя хоста')
    if labels[-1].isdigit():
        raise BadURL('недопустимое имя хоста')
    return hostname, labels[-1] == 'localhost'


def _check_path(path: str) -> str:
    if path in ('', '/'):
        return ''
    if not path.startswith('/'):
        raise BadURL('путь должен начинаться с /')
    segments = path[1:].removesuffix('/').split('/')
    for segment in segments:
        if not _PATH_SEGMENT.match(segment) or segment in ('.', '..'):
            raise BadURL('недопустимый путь')
    return '/' + '/'.join(segments)


def parse_base(value: str) -> Base:
    """Строгая проверка базового адреса; возвращает нормализованные части.

    Разрешены только http/https, хост, порт и путь из безопасных символов:
    без логина/пароля, параметров, якоря, %-кодирования, пробелов и управляющих символов."""
    if not isinstance(value, str) or not value or len(value) > MAX_URL_LENGTH:
        raise BadURL('пустой или слишком длинный адрес')
    if not _URL_CHARS.match(value):
        raise BadURL('недопустимые символы')
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise BadURL('неверный хост или порт') from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise BadURL('нужна схема http или https')
    if not value.lower().startswith(f'{scheme}://') or parts.query or parts.fragment:
        raise BadURL('неверный адрес')
    hostname = parts.hostname
    if not hostname or parts.username is not None or parts.password is not None:
        raise BadURL('нет хоста')
    try:
        host, loopback = _check_host(hostname)
    except ValueError as exc:
        raise BadURL('неверный хост') from exc
    netloc = parts.netloc.lower()
    raw_host = f'[{hostname}]' if ':' in hostname else hostname
    if netloc != raw_host and netloc != f'{raw_host}:{parts.port}':
        raise BadURL('неверный хост или порт')
    if port is not None and not 1 <= port <= 65535:
        raise BadURL('неверный порт')
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return Base(scheme, host, port, _check_path(parts.path), loopback)


def _configured() -> str:
    value = getattr(settings, ENV_NAME, '') or os.environ.get(ENV_NAME, '')
    return value.strip() if isinstance(value, str) else ''


def _login_relative() -> str:
    """Путь входа относительно корня приложения: обычно `ls/`."""
    path = reverse('ls:login')
    prefix = get_script_prefix()
    return path[len(prefix):] if path.startswith(prefix) else path.lstrip('/')


def _allowed_hosts() -> list[str]:
    hosts = list(settings.ALLOWED_HOSTS)
    if settings.DEBUG and not hosts:
        hosts = ['.localhost', '127.0.0.1', '[::1]']
    return hosts


def _done(source: str, url: str) -> EntryLink:
    return EntryLink(STATUS_OK, source, url, mark_safe(qr.svg(url)))


def entry_link(request) -> EntryLink:
    """Адрес и QR-код страницы входа или честная причина, почему QR-кода нет."""
    relative = _login_relative()
    configured = _configured()
    if configured:
        try:
            base = parse_base(configured)
        except BadURL:
            return EntryLink(STATUS_INVALID, SOURCE_ENV)
        if base.loopback:
            return EntryLink(STATUS_LOOPBACK, SOURCE_ENV)
        if not validate_host(base.host, _allowed_hosts()):
            return EntryLink(STATUS_NOT_ALLOWED, SOURCE_ENV)
        tail = '/' + relative.rstrip('/')
        path = base.path + '/' if base.path.endswith(tail) else f'{base.path}/{relative}'
        return _done(SOURCE_ENV, base.origin + path)
    try:
        base = parse_base(f'{request.scheme}://{request.get_host()}{reverse("ls:login")}')
    except (BadURL, DisallowedHost):
        return EntryLink(STATUS_INVALID, SOURCE_REQUEST)
    if base.loopback:
        return EntryLink(STATUS_LOOPBACK, SOURCE_REQUEST)
    return _done(SOURCE_REQUEST, f'{base.origin}{base.path}/')
