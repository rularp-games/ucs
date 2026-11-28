/* Лента ЦУП на посту «Родиния-1»: телетайп на экране радара, вкладка с историей, шифровки, квитанции.
 *
 * RgCup.init({key, url: function (op) {...}, post: function (url, data) -> Promise(json|null),
 *             show: function (tab), tab: function () -> имя вкладки, toast: function (text),
 *             askCode: function (title, onCode) | null, mark: function (count, blink)});
 * RgCup.apply(state.cup) — на каждом опросе; RgCup.seen() — вкладку ЦУП открыли;
 * RgCup.unlockAudio() — по касанию экрана.
 *
 * Сигнал прихода — WebAudio на самом планшете, звуковые каналы поста не занимаются и не обрываются.
 * Прочитанное помнит сам планшет (localStorage): новое после перезагрузки остаётся непрочитанным.
 * Ленту сервер повторяет, только если она изменилась: иначе приходит {rev, same: true}, и остаётся прежняя.
 */
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var O = null, last = null, known = null, seenId = 0, sig = '', typing = null;

  // --- сигнал прихода -------------------------------------------------------------------------
  var actx = null;
  var TONES = {
    msg: [[740, 0.07], [0, 0.05], [740, 0.07], [0, 0.05], [990, 0.14]],
    cipher: [[520, 0.16], [0, 0.06], [520, 0.16], [0, 0.06], [780, 0.28]],
    err: [[220, 0.3]],
    ok: [[880, 0.09], [1320, 0.14]]
  };
  function unlockAudio() {
    try {
      actx = actx || new (window.AudioContext || window.webkitAudioContext)();
      if (actx.resume) actx.resume();
    } catch (e) { actx = null; }
  }
  function beep(kind) {
    if (!actx || !TONES[kind]) return;
    var t = actx.currentTime + 0.02;
    TONES[kind].forEach(function (n) {
      if (n[0]) {
        var o = actx.createOscillator(), g = actx.createGain();
        o.type = 'square'; o.frequency.value = n[0];
        g.gain.setValueAtTime(0.0001, t);
        g.gain.exponentialRampToValueAtTime(0.18, t + 0.01);
        g.gain.exponentialRampToValueAtTime(0.0001, t + n[1]);
        o.connect(g); g.connect(actx.destination);
        o.start(t); o.stop(t + n[1] + 0.02);
      }
      t += n[1];
    });
  }

  // --- прочитанное ------------------------------------------------------------------------------
  function loadSeen() {
    try { seenId = parseInt(localStorage.getItem(O.key) || '0', 10) || 0; } catch (e) { seenId = 0; }
  }
  function saveSeen() {
    try { localStorage.setItem(O.key, String(seenId)); } catch (e) { /* без хранилища — до перезагрузки */ }
  }
  function unread() {
    if (!last) return 0;
    return last.messages.filter(function (m) { return m.id > seenId; }).length;
  }
  function seen() {
    if (!last || !last.messages.length) return;
    var top = last.messages[0].id;
    marks();
    if (top <= seenId) return;
    seenId = top; saveSeen();
    marks();
    render(true);
  }
  function marks() {
    var n = unread(), here = O.tab() === 'cup';
    O.mark(n, n > 0 && !here);
    $('ticker').classList.toggle('alert', n > 0 && !here);
  }

  // --- кусочки ---------------------------------------------------------------------------------
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function button(text, cls, onClick) {
    var b = el('button', cls, text);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }
  function armed(b, text, fn) {           // второе касание в течение 3 с подтверждает
    if (b.dataset.armed) { fn(); return; }
    var was = b.textContent;
    b.dataset.armed = '1'; b.textContent = text; b.classList.add('armed');
    setTimeout(function () { delete b.dataset.armed; b.textContent = was; b.classList.remove('armed'); }, 3000);
  }
  function send(op, data) {
    return O.post(O.url(op), data).then(function (j) { beep(j ? 'ok' : 'err'); return j; });
  }

  // --- телетайп на экране радара ----------------------------------------------------------------
  function hhmm(iso) { var d = new Date(iso); return isNaN(d) ? '' : d.toTimeString().slice(0, 5); }
  function headOf(m) { return hhmm(m.at) + ' · ' + m.from + ' → ' + m.to; }
  function bodyOf(m) { return m.open ? m.text : m.title; }
  function ticker(fresh) {
    var head = $('ticker-head'), text = $('ticker-text'), box = $('ticker');
    clearInterval(typing); typing = null;
    box.classList.toggle('down', !!last.down);
    if (last.down) {
      head.textContent = 'ЦУП';
      text.textContent = last.notice;
      return;
    }
    var m = last.messages[0];
    if (!m) { head.textContent = 'ЦУП'; text.textContent = 'Сообщений нет'; return; }
    head.textContent = headOf(m) + (m.cipher ? ' · шифровка' : '') + (m.receipt && !m.answer ? ' · ждёт ответа' : '');
    var full = bodyOf(m);
    if (!fresh) { text.textContent = full; return; }
    var i = 0;                                       // телетайп: текст печатается по буквам
    text.textContent = '';
    typing = setInterval(function () {
      i += 2;
      text.textContent = full.slice(0, i);
      if (i >= full.length) { clearInterval(typing); typing = null; }
    }, 30);
  }

  // --- лента -----------------------------------------------------------------------------------
  function card(m) {
    var li = el('li', 'msg' + (m.id > seenId ? ' unread' : '') + (m.cipher ? ' cipher' : '') + (m.cut ? ' cut' : ''));
    var head = el('div', 'm-head');
    head.appendChild(el('span', 'mono dim', hhmm(m.at)));
    head.appendChild(el('b', '', m.from));
    head.appendChild(el('span', 'dim', '→'));
    head.appendChild(el('span', '', m.to));
    if (m.cipher) head.appendChild(el('span', 'tag', 'шифровка'));
    if (m.receipt) head.appendChild(el('span', 'tag', 'квитанция'));
    if (m.cut) head.appendChild(el('span', 'tag warn', 'обрыв'));
    li.appendChild(head);
    if (m.open) {
      li.appendChild(el('p', 'm-text', m.text));
      if (m.cut) li.appendChild(el('p', 'warn m-note', 'Связь прервалась на этом месте'));
    } else {
      li.appendChild(el('p', 'm-text m-sealed', m.title));
    }
    var row = el('div', 'row');
    if (m.cipher && !m.open && O.askCode) {
      var title = m.personal === 'deputy' ? 'Второй ключ заместителя командира' : 'Код консоли командира';
      row.appendChild(button('Открыть кодом', 'primary', function () {
        O.askCode(title, function (code) { send('open', {id: m.id, code: code}); });
      }));
    }
    if (m.cipher && m.open) {
      row.appendChild(button('Скрыть шифровку', '', function () { O.post(O.url('hide'), {id: m.id}); }));
    }
    if (m.receipt && !m.answer && m.open) {
      var yes = button('Принял', 'primary', function () {
        armed(yes, 'Точно: «Принял»?', function () { send('answer', {id: m.id, answer: 'accept'}); });
      });
      var no = button('Отказываюсь', 'danger', function () {
        armed(no, 'Точно: «Отказываюсь»?', function () { send('answer', {id: m.id, answer: 'refuse'}); });
      });
      row.appendChild(yes); row.appendChild(no);
    }
    if (row.childNodes.length) li.appendChild(row);
    if (m.answer) {
      li.appendChild(el('p', 'm-answer ' + (m.no_ack ? 'warn' : 'receipt'),
        'Ответ: ' + m.answer_title + (m.no_ack ? ' · ' + last.no_ack : ' · передан')));
    }
    return li;
  }
  function render(force) {
    $('cup-down').hidden = !last.down;
    $('cup-down').textContent = last.notice;
    $('cup-empty').hidden = last.messages.length > 0;
    var s = JSON.stringify([last.messages, last.down, seenId]);
    if (!force && s === sig) return;                 // перерисовывать только при изменении, чтобы не терять касания
    sig = s;
    var ol = $('cup-list');
    ol.innerHTML = '';
    last.messages.forEach(function (m) { ol.appendChild(card(m)); });
  }

  function apply(c) {
    if (!c || !O) return;
    if (c.same) { if (!last) return; c = last; }
    var prev = last;
    last = c;
    var ids = c.messages.map(function (m) { return m.id; });
    var fresh = [];
    if (known) fresh = c.messages.filter(function (m) { return known.indexOf(m.id) < 0; });
    known = ids;
    if (fresh.length) beep(fresh.some(function (m) { return m.cipher; }) ? 'cipher' : 'msg');
    var topChanged = !prev || !prev.messages.length !== !c.messages.length ||
      (c.messages[0] && prev.messages[0] && JSON.stringify(c.messages[0]) !== JSON.stringify(prev.messages[0])) ||
      prev.down !== c.down;
    if (topChanged) ticker(fresh.length > 0);
    if (O.tab() === 'cup') seen();
    render(false);
    marks();
  }

  function init(opts) {
    O = opts;
    loadSeen();
    $('ticker').addEventListener('click', function () { O.show('cup'); });
  }

  window.RgCup = {init: init, apply: apply, seen: seen, unlockAudio: unlockAudio, beep: beep};
})();
