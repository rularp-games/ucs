"""QR-код и ссылка для входа с другого устройства."""

import glob
import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from . import entry_link, qr, services
from .views import SESSION_KEY
from .tests import FIVE

LOGIN = reverse('ls:login')
MASTER = reverse('ls:master_index')
LAN_HOSTS = ['192.168.1.10', 'game.example.org', '[fd00::10]', 'testserver', 'localhost', '127.0.0.1', '[::1]']
CLEAN_ENV = {k: v for k, v in os.environ.items() if k != entry_link.ENV_NAME}


# --- Независимый декодер для проверки ----------------------------------------
# Не использует таблицы и функции ls.qr: позиции выравнивания считаются по
# формуле, коды Рида — Соломона проверяются синдромами.

_EXP, _LOG = [0] * 512, [0] * 256
_v = 1
for _i in range(255):
    _EXP[_i], _LOG[_v] = _v, _i
    _v = (_v << 1) ^ (0x11D if _v & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]
# Уровень M: (EC-байт на блок, число блоков).
_EC_M = {1: (10, 1), 2: (16, 1), 3: (26, 1), 4: (18, 2), 5: (24, 2),
         6: (16, 4), 7: (18, 4), 8: (22, 4), 9: (22, 5), 10: (26, 5)}


def _alignment(version):
    if version == 1:
        return []
    count = version // 7 + 2
    step = (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
    last = version * 4 + 10
    return [6] + sorted(last - i * step for i in range(count - 1))


def _poly_at(block, x_log):
    acc = 0
    for coef in block:
        acc = (_EXP[_LOG[acc] + x_log] if acc else 0) ^ coef
    return acc


def decode(m):
    """Текст из матрицы QR (байтовый режим, уровень M) с проверкой структуры."""
    n = len(m)
    version = (n - 17) // 4
    assert n == 4 * version + 17 and 1 <= version <= 10, n
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(7):
            for dc in range(7):
                expect = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                assert m[r0 + dr][c0 + dc] == expect, 'искажён искатель'
    for i in range(8, n - 8):
        assert m[6][i] == (i % 2 == 0) and m[i][6] == (i % 2 == 0), 'искажена синхронизация'
    assert m[n - 8][8], 'нет тёмного модуля'

    first = [(i, 8) for i in range(6)] + [(7, 8), (8, 8), (8, 7)] + [(8, 14 - i) for i in range(9, 15)]
    second = [(8, n - 1 - i) for i in range(8)] + [(n - 15 + i, 8) for i in range(8, 15)]
    words = [sum(m[r][c] << i for i, (r, c) in enumerate(pos)) ^ 0x5412 for pos in (first, second)]
    assert words[0] == words[1], 'копии служебной информации различаются'
    rem = words[0]
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    assert rem == 0, 'неверный BCH служебной информации'
    ecl, mask = words[0] >> 13, (words[0] >> 10) & 7
    assert ecl == 0, 'ожидался уровень M'

    func = [[False] * n for _ in range(n)]

    def mark(r0, r1, c0, c1):
        for r in range(r0, r1):
            for c in range(c0, c1):
                func[r][c] = True

    mark(0, 9, 0, 9)
    mark(0, 9, n - 8, n)
    mark(n - 8, n, 0, 9)
    mark(6, 7, 0, n)
    mark(0, n, 6, 7)
    pos = _alignment(version)
    for r in pos:
        for c in pos:
            if not ((r == 6 and c == 6) or (r == 6 and c == pos[-1]) or (r == pos[-1] and c == 6)):
                mark(r - 2, r + 3, c - 2, c + 3)
    if version >= 7:
        mark(n - 11, n - 8, 0, 6)
        mark(0, 6, n - 11, n - 8)

    rule = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
            lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
            lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
            lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
            lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0][mask]
    bits = []
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for c in (col, col - 1):
                if not func[r][c]:
                    bits.append(int(m[r][c] ^ rule(r, c)))
        upward = not upward
        col -= 2
    total = len(bits) // 8
    stream = [int(''.join(map(str, bits[i * 8:i * 8 + 8])), 2) for i in range(total)]

    ec_len, count = _EC_M[version]
    short = total // count - ec_len
    longs = total % count
    sizes = [short] * (count - longs) + [short + 1] * longs
    blocks = [[] for _ in sizes]
    k = 0
    for i in range(short + 1):
        for b, size in enumerate(sizes):
            if i < size:
                blocks[b].append(stream[k])
                k += 1
    ecc = [[] for _ in sizes]
    for i in range(ec_len):
        for b in range(count):
            ecc[b].append(stream[k])
            k += 1
    data = []
    for block, tail in zip(blocks, ecc):
        word = block + tail
        assert all(_poly_at(word, i) == 0 for i in range(ec_len)), 'синдром RS не нулевой'
        data += block

    bitstr = ''.join(f'{b:08b}' for b in data)
    assert bitstr[:4] == '0100', 'ожидался байтовый режим'
    length_bits = 8 if version < 10 else 16
    length = int(bitstr[4:4 + length_bits], 2)
    start = 4 + length_bits
    payload = bytes(int(bitstr[start + 8 * i:start + 8 * i + 8], 2) for i in range(length))
    return payload.decode('utf-8')


def matrix_from_svg(svg):
    size = int(re.search(r'viewBox="0 0 (\d+) \1"', svg).group(1))
    border = 4
    n = size - 2 * border
    m = [[False] * n for _ in range(n)]
    d = re.search(r'<path fill="#000" d="([^"]*)"', svg).group(1)
    assert re.fullmatch(r'(M\d+ \d+h\d+v1h-\d+z)*', d), 'в SVG что-то кроме чисел'
    for x, y, w in re.findall(r'M(\d+) (\d+)h(\d+)v1h-\d+z', d):
        for c in range(int(x), int(x) + int(w)):
            m[int(y) - border][c - border] = True
    return m


def qr_url_in(html):
    match = re.search(r'<svg [^>]*class="entry-qr-code".*?</svg>', html, re.S)
    assert match, 'нет QR-кода'
    return decode(matrix_from_svg(match.group(0)))


# --- Кодировщик ----------------------------------------------------------------

# Длины, дающие версии 1–10 уровня M в байтовом режиме.
LENGTHS = {1: 10, 2: 20, 3: 40, 4: 60, 5: 80, 6: 100, 7: 120, 8: 150, 9: 175, 10: 210}


def sample(length):
    base = 'http://192.168.1.10:8000/ls/'
    return (base + 'abcdefghij' * 30)[:length] if length > len(base) else base[:length]


class EncoderTests(SimpleTestCase):
    def test_every_version_and_mask_decodes(self):
        for version, length in LENGTHS.items():
            text = sample(length)
            self.assertEqual(qr.choose_version(text.encode()), version)
            for mask in range(8):
                with self.subTest(version=version, mask=mask):
                    self.assertEqual(decode(qr.matrix(text, mask=mask)), text)

    def test_auto_mask_and_svg_decode(self):
        for text in ('http://192.168.1.10:8000/ls/', 'https://game.example.org/ls/', 'http://[fd00::10]:8000/ls/'):
            self.assertEqual(decode(qr.matrix(text)), text)
            self.assertEqual(decode(matrix_from_svg(qr.svg(text))), text)

    def test_svg_has_white_quiet_zone_and_no_text(self):
        svg = qr.svg('http://192.168.1.10:8000/ls/?<script>')
        self.assertIn('<rect width="', svg)
        self.assertIn('fill="#fff"', svg)
        self.assertNotIn('<script', svg)
        self.assertNotIn('192.168', svg)

    def test_too_long_is_rejected(self):
        with self.assertRaises(qr.QRTooLong):
            qr.matrix('x' * 214)


def _node():
    found = shutil.which('node') or shutil.which('nodejs')
    if found:
        return found
    candidates = sorted(glob.glob(os.path.expanduser('~/.nvm/versions/node/*/bin/node')))
    return candidates[-1] if candidates else None


REFERENCE = Path('/usr/share/nodejs/qrcode-terminal/vendor/QRCode/index.js')
NODE = _node()
REFERENCE_JS = """
var QRCode = require(process.argv[1]);
var text = process.argv[2], version = +process.argv[3], out = [];
for (var mask = 0; mask < 8; mask++) {
  var q = new QRCode(version, 0); q.addData(text); q.makeImpl(false, mask);
  var rows = [];
  for (var r = 0; r < q.getModuleCount(); r++) {
    var s = ''; for (var c = 0; c < q.getModuleCount(); c++) s += q.isDark(r, c) ? '1' : '0';
    rows.push(s);
  }
  out.push(rows.join(','));
}
console.log(out.join(' '));
"""


@skipUnless(NODE and REFERENCE.exists(), 'нет node или эталонного кодировщика qrcode-terminal')
class ReferenceEncoderTests(SimpleTestCase):
    """Сверка модуль-в-модуль с независимым кодировщиком (Kazuhiko Arase, MIT), локально."""

    def test_matches_reference_for_all_versions_and_masks(self):
        for version, length in LENGTHS.items():
            text = sample(length)
            result = subprocess.run(
                [NODE, '-e', REFERENCE_JS, str(REFERENCE.parent), text, str(version)],
                capture_output=True, text=True, timeout=30, check=True,
            )
            reference = result.stdout.split()
            self.assertEqual(len(reference), 8)
            for mask in range(8):
                mine = ','.join(''.join('1' if x else '0' for x in row) for row in qr.matrix(text, mask=mask))
                with self.subTest(version=version, mask=mask):
                    self.assertEqual(mine, reference[mask])


# --- Проверка адреса -----------------------------------------------------------

class ParseBaseTests(SimpleTestCase):
    def test_valid_addresses_are_normalized(self):
        cases = {
            'http://192.168.1.10:8000': 'http://192.168.1.10:8000',
            'HTTP://Game.Example.ORG': 'http://game.example.org',
            'https://game.example.org:443': 'https://game.example.org',
            'http://game.example.org:80/': 'http://game.example.org',
            'https://game.example.org:8443': 'https://game.example.org:8443',
            'http://[FD00:0:0::10]:8000': 'http://[fd00::10]:8000',
            'http://10.0.0.2:65535': 'http://10.0.0.2:65535',
        }
        for raw, origin in cases.items():
            with self.subTest(raw=raw):
                base = entry_link.parse_base(raw)
                self.assertEqual(base.origin, origin)
                self.assertFalse(base.loopback)

    def test_path_prefix_is_kept(self):
        self.assertEqual(entry_link.parse_base('http://10.0.0.2:8000/game/').path, '/game')
        self.assertEqual(entry_link.parse_base('http://10.0.0.2:8000/a/b-c_d.e~f').path, '/a/b-c_d.e~f')

    def test_loopback_hosts_are_detected(self):
        for raw in ('http://localhost:8000', 'http://LOCALHOST', 'http://app.localhost', 'http://127.0.0.1:8000',
                    'http://127.5.6.7', 'http://[::1]:8000', 'http://0.0.0.0:8000', 'http://[::]',
                    'http://[::ffff:127.0.0.1]'):
            with self.subTest(raw=raw):
                self.assertTrue(entry_link.parse_base(raw).loopback)

    def test_invalid_addresses_are_rejected(self):
        bad = [
            '', 'x' * 201, 'ftp://10.0.0.2', 'javascript:alert(1)', 'data:text/html,1', 'file:///etc/passwd',
            '//10.0.0.2', 'http:10.0.0.2', 'http:/10.0.0.2', '10.0.0.2:8000', 'http://',
            'http://user:pw@10.0.0.2', 'http://user@10.0.0.2', 'http://10.0.0.2/?next=/x', 'http://10.0.0.2/#x',
            'http://10.0.0.2/%2e%2e/', 'http://10.0.0.2/../admin', 'http://10.0.0.2/./x', 'http://10.0.0.2//evil.example',
            'http://10.0.0.2/a b', 'http://10.0.0.2\n', 'http://10.0.0.2/\x00', 'http://10.0.0.2\\@evil.example',
            'http://10.0.0.2:0', 'http://10.0.0.2:70000', 'http://10.0.0.2:abc', 'http://10.0.0.2:', 'http://10.0.0.2:0080',
            'http://[::1', 'http://[fe80::1%25eth0]', 'http://0x7f.1', 'http://127.1', 'http://010.0.0.2',
            'http://-bad.example', 'http://bad_.example', 'http://игра.рф', 'http://10.0.0.2"><script>',
            "http://10.0.0.2/'onmouseover=1", 'http://evil.example.', 'http://1.2.3',
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(entry_link.BadURL):
                    entry_link.parse_base(raw)


# --- Страницы ------------------------------------------------------------------

@override_settings(ALLOWED_HOSTS=LAN_HOSTS)
@mock.patch.dict(os.environ, CLEAN_ENV, clear=True)
class LoginEntryTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Сеанс', 'SECRET-QR-777', 'game', FIVE)

    def get(self, host, **extra):
        return self.client.get(LOGIN, HTTP_HOST=host, **extra)

    def assert_qr(self, response, url):
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(qr_url_in(html), url)
        self.assertIn(f'<a id="entry-qr-url" href="{url}" rel="noreferrer">{url}</a>', html)
        self.assertIn('той же сети', html)
        self.assertIn('Сеанс и позывной нужно выбрать на устройстве.', html)
        return html

    def assert_no_qr(self, response):
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="entry-qr"', html)
        self.assertIn('QR-код не показан', html)
        self.assertNotIn('<svg', html)
        self.assertNotIn('entry-qr-url', html)
        return html

    def test_lan_host_gives_real_qr_with_port(self):
        self.assert_qr(self.get('192.168.1.10:8000'), 'http://192.168.1.10:8000/ls/')

    def test_https_and_default_port(self):
        self.assert_qr(self.get('game.example.org', secure=True), 'https://game.example.org/ls/')
        self.assert_qr(self.get('game.example.org:8443', secure=True), 'https://game.example.org:8443/ls/')

    def test_ipv6_host(self):
        self.assert_qr(self.get('[fd00::10]:8000'), 'http://[fd00::10]:8000/ls/')

    def test_localhost_has_no_fake_qr(self):
        for host in ('localhost:8000', '127.0.0.1:8000', '[::1]:8000', 'localhost'):
            with self.subTest(host=host):
                html = self.assert_no_qr(self.get(host))
                self.assertIn('localhost', html)
                self.assertIn('попросите мастера указать сетевой адрес', html)
                self.assertNotIn('LS_PUBLIC_URL', html)          # технические подсказки только мастеру

    def test_env_override_replaces_localhost(self):
        with mock.patch.dict(os.environ, {entry_link.ENV_NAME: 'http://192.168.1.10:8000'}):
            self.assert_qr(self.get('localhost:8000'), 'http://192.168.1.10:8000/ls/')
            self.assert_qr(self.get('game.example.org'), 'http://192.168.1.10:8000/ls/')   # Host запроса не важен

    def test_env_prefix_and_existing_login_path(self):
        cases = {
            'http://192.168.1.10:8000/game': 'http://192.168.1.10:8000/game/ls/',
            'http://192.168.1.10:8000/ls': 'http://192.168.1.10:8000/ls/',
            'http://192.168.1.10:8000/ls/': 'http://192.168.1.10:8000/ls/',
            ' https://game.example.org:443/ ': 'https://game.example.org/ls/',
        }
        for raw, url in cases.items():
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {entry_link.ENV_NAME: raw}):
                self.assert_qr(self.get('localhost'), url)

    @override_settings(LS_PUBLIC_URL='http://[fd00::10]:9000')
    def test_settings_override(self):
        self.assert_qr(self.get('localhost'), 'http://[fd00::10]:9000/ls/')

    def test_invalid_env_is_not_echoed_and_does_not_fall_back(self):
        for raw in ('javascript:alert(1)', 'http://192.168.1.10/"><script>alert(1)</script>',
                    'http://user:pw@192.168.1.10', 'http://192.168.1.10/?next=//evil.example'):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {entry_link.ENV_NAME: raw}):
                html = self.assert_no_qr(self.get('192.168.1.10:8000'))
                self.assertNotIn('alert(1)', html)
                self.assertNotIn('user:pw', html)
                self.assertNotIn('evil.example', html)

    def test_env_loopback_or_unknown_host_gives_no_qr(self):
        for raw in ('http://127.0.0.1:8000', 'http://localhost:8000', 'http://10.9.9.9:8000'):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {entry_link.ENV_NAME: raw}):
                self.assert_no_qr(self.get('192.168.1.10:8000'))

    def test_disallowed_host_is_rejected_by_django(self):
        self.assertEqual(self.get('evil.example').status_code, 400)

    def test_qr_carries_no_player_data_or_secrets(self):
        player = self.game.players.first()
        response = self.client.get(f'{LOGIN}?game={self.game.pk}', HTTP_HOST='192.168.1.10:8000')
        html = response.content.decode()
        url = qr_url_in(html)
        self.assertEqual(url, 'http://192.168.1.10:8000/ls/')
        for secret in ('SECRET-QR-777', player.callsign, '?', '#', 'sessionid', 'csrf', '@'):
            self.assertNotIn(secret, url)
        csrf = response.cookies.get('csrftoken')
        if csrf:
            self.assertNotIn(csrf.value, url)
        self.assertNotIn('SECRET-QR-777', html)

    def test_qr_does_not_log_in(self):
        self.client.get('/ls/', HTTP_HOST='192.168.1.10:8000')
        self.assertIsNone(self.client.session.get(SESSION_KEY))

    def test_layout_fits_320px_static(self):
        """Вёрстка без браузера: QR тянется по ширине и не шире 220px (на 320px есть ~270px)."""
        html = self.get('192.168.1.10:8000').content.decode()
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1"', html)
        block = html.split('id="entry-qr"', 1)[1].split('</section>', 1)[0]
        self.assertIn('flex-wrap:wrap', block)
        self.assertIn('flex:0 1 220px;width:100%;max-width:220px;min-width:0', block)
        self.assertIn('overflow-wrap:anywhere', block)
        svg = re.search(r'<svg [^>]*>', block).group(0)
        self.assertIn('style="display:block;width:100%;height:auto"', svg)
        self.assertNotRegex(svg, r'\s(width|height)="')
        widths = [int(w) for w in re.findall(r'(?:max-width|flex:0 1 )\D{0,3}(\d+)px', block)]
        self.assertTrue(widths and max(widths) <= 440)
        self.assertLessEqual(220, 320 - 2 * 12 - 2 * 12 - 2)


@override_settings(ALLOWED_HOSTS=LAN_HOSTS)
@mock.patch.dict(os.environ, CLEAN_ENV, clear=True)
class MasterEntryTests(TestCase):
    def setUp(self):
        self.game = services.create_game('Сеанс', 'SECRET-QR-888', 'game', FIVE)
        self.staff = get_user_model().objects.create_user('master', password='pw-qr-test', is_staff=True)

    def test_anonymous_and_player_cannot_open_master(self):
        response = self.client.get(MASTER, HTTP_HOST='192.168.1.10:8000')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response['Location'])
        player = self.game.players.first()
        session = self.client.session
        session[SESSION_KEY] = player.pk
        session.save()
        response = self.client.get(MASTER, HTTP_HOST='192.168.1.10:8000')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('entry-qr', response.content.decode())

    def test_master_sees_login_qr_not_master_url(self):
        self.client.force_login(self.staff)
        html = self.client.get(MASTER, HTTP_HOST='192.168.1.10:8000').content.decode()
        url = qr_url_in(html)
        self.assertEqual(url, 'http://192.168.1.10:8000/ls/')
        self.assertNotIn('master', url)
        self.assertNotIn('admin', url)
        self.assertIn('Адрес взят из текущего запроса', html)
        self.assertIn('rel="noreferrer"', html)

    def test_master_gets_setup_hint_on_localhost(self):
        self.client.force_login(self.staff)
        html = self.client.get(MASTER, HTTP_HOST='127.0.0.1:8000').content.decode()
        self.assertNotIn('<svg', html)
        self.assertIn('QR-код не показан', html)
        self.assertIn('LS_PUBLIC_URL=http://&lt;IP компьютера в локальной сети&gt;:&lt;порт&gt;', html)
        self.assertIn('ALLOWED_HOSTS', html)

    def test_master_hints_for_env_states(self):
        self.client.force_login(self.staff)
        cases = {
            'http://192.168.1.10:8000': 'Адрес задан переменной окружения',
            'ftp://192.168.1.10': 'задан неверно',
            'http://127.0.0.1:8000': 'указывает на localhost',
            'http://10.9.9.9:8000': 'не входит в <span class="mono">ALLOWED_HOSTS</span>',
        }
        for raw, hint in cases.items():
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {entry_link.ENV_NAME: raw}):
                html = self.client.get(MASTER, HTTP_HOST='127.0.0.1:8000').content.decode()
                self.assertIn(hint, html)
                self.assertEqual('<svg' in html, raw == 'http://192.168.1.10:8000')
