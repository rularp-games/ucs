/* Научные вкладки планшета станции «Родиния-1»: донесения, спектрометр, наведение, интерферометр.
 * Вкладки спектрометра, наведения и интерферометра на планшете сейчас скрыты (кнопок в post.html нет).
 * В донесении «Минералы» номер образца игроки придумывают сами и вводят подсчёт экземпляров по типам
 * (типы — `docs.types`, цвет → тип задаёт мастер).
 *
 * RgScience.init({cfg, url: function (op) {...}, post: function (url, data) -> Promise(json|null),
 *                 show: function (tab), toast: function (text)});
 * RgScience.apply(state.science) — на каждом опросе; RgScience.unlockAudio() — по касанию экрана.
 *
 * Введённое в формах живёт в памяти страницы: переход на радар и обратно его не теряет.
 * Короткие сигналы — WebAudio на самом планшете, звуковые каналы поста не занимаются.
 * Донесения и акты анализа оформлены служебными бланками (номер, гриф, форма, борт-время, визы,
 * приложения, исходящий номер) — компактно, под экран 8". Бланки и своя таблица расшифровки
 * (`docs`) приходят, только если изменились; иначе {rev, same: true}, и остаются прежние.
 */
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var O = null, CFG = null, last = null, docs = null, sig = {};

  // --- локальные сигналы ---------------------------------------------------------------------
  var actx = null;
  var TONES = {
    ok: [[880, 0.09], [1320, 0.14]],
    err: [[220, 0.3]],
    window: [[660, 0.14], [880, 0.14], [1100, 0.22]],
    invite: [[990, 0.1], [0, 0.08], [990, 0.1], [0, 0.08], [990, 0.16]]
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
        o.type = 'sine'; o.frequency.value = n[0];
        g.gain.setValueAtTime(0.0001, t);
        g.gain.exponentialRampToValueAtTime(0.35, t + 0.01);
        g.gain.exponentialRampToValueAtTime(0.0001, t + n[1]);
        o.connect(g); g.connect(actx.destination);
        o.start(t); o.stop(t + n[1] + 0.02);
      }
      t += n[1];
    });
  }

  // --- общие кусочки -------------------------------------------------------------------------
  function txt(id, v) {                   // текст меняется, только если он другой (опрос раз в секунду)
    var e = typeof id === 'string' ? $(id) : id;
    v = v === null || v === undefined ? '' : String(v);
    if (e.textContent !== v) e.textContent = v;
  }
  function clock(sec) { sec = Math.max(0, sec | 0); return Math.floor(sec / 60) + ':' + ('0' + sec % 60).slice(-2); }
  function slots(tpl) { return (tpl.match(/#/g) || []).length; }
  function fill(tpl, digits) {            // шаблон с цифрами; пустые места — «_»
    var i = 0, out = '';
    for (var k = 0; k < tpl.length; k++) {
      var ch = tpl.charAt(k);
      out += ch === '#' ? (i < digits.length ? digits.charAt(i++) : '_') : ch;
    }
    return out;
  }
  function digitsOf(tpl, code) {
    var out = '';
    for (var k = 0; k < tpl.length && k < code.length; k++) { if (tpl.charAt(k) === '#') out += code.charAt(k); }
    return out;
  }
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
  function changed(key, data) {           // перерисовывать список только при изменении, чтобы не терять касания
    var s = JSON.stringify(data);
    if (sig[key] === s) return false;
    sig[key] = s; return true;
  }
  function armed(b, text, fn) {           // второе касание в течение 3 с подтверждает
    if (b.dataset.armed) { fn(); return; }
    var was = b.textContent;
    b.dataset.armed = '1'; b.textContent = text;
    setTimeout(function () { delete b.dataset.armed; b.textContent = was; }, 3000);
  }
  function keypad(box, onKey) {
    ['1', '2', '3', '4', '5', '6', '7', '8', '9', 'del', '0', 'clr'].forEach(function (k) {
      var b = button(k === 'del' ? '⌫' : (k === 'clr' ? 'Сброс' : k), k.length > 1 ? 'fn' : '', function () { onKey(k); });
      box.appendChild(b);
    });
  }
  function typed(value, k, max) {
    if (k === 'del') return value.slice(0, -1);
    if (k === 'clr') return '';
    return value.length < max ? value + k : value;
  }
  function tiles(box, items, current, onPick) {
    box.innerHTML = '';
    items.forEach(function (it) {
      var b = button(it[1], it[0] === current ? 'sel' : '', function () { onPick(it[0]); });
      box.appendChild(b);
    });
  }
  function send(op, data, quiet) {        // quiet — сигнал «принято» подаёт вызывающий, по смыслу ответа
    return O.post(O.url(op), data).then(function (j) {
      if (!j) beep('err'); else if (!quiet) beep('ok');
      return j;
    });
  }
  function kindOf(key) { return CFG.kinds.filter(function (k) { return k.key === key; })[0] || null; }
  function conclusionTitle(kind, key) {
    var c = kind.conclusions.filter(function (c) { return c[0] === key; })[0];
    return c ? c[1] : key;
  }
  // Шапка служебного бланка: «Станция · Название № …» и гриф справа, ниже — форма и реквизиты.
  function paperHead(box, title, no, grif, meta) {
    var head = el('div', 'p-head');
    head.appendChild(el('span', '', CFG.paper.station + ' · ' + title + ' № ' + no));
    head.appendChild(el('span', 'grif', grif));
    box.appendChild(head);
    box.appendChild(el('div', 'p-meta mono', meta.filter(Boolean).join(' · ')));
  }
  function sign(list) { return list.map(function (v) { return v + ' ____'; }).join(', '); }

  // --- донесения -----------------------------------------------------------------------------
  var rep = {step: 'kind', kind: null, code: '', counts: {}, concl: null, value: '', signer: null, replaces: null};
  function repSteps() {
    var k = kindOf(rep.kind), s = ['kind', 'code'];
    if (rep.kind === 'minerals') s.push('count');
    s.push('concl');
    if (k && k.value) s.push('value');
    s.push('sign');
    return s;
  }
  function repReady(step) {
    var k = kindOf(rep.kind);
    if (step === 'kind') return !!k;
    if (step === 'code') return k && rep.code.length === slots(k.code);
    if (step === 'count') return countTotal() > 0;
    if (step === 'concl') return !!rep.concl;
    if (step === 'value') return rep.value.length > 0;
    if (step === 'sign') return !!rep.signer;
    return false;
  }
  function repGo(delta) {
    var s = repSteps(), i = s.indexOf(rep.step) + delta;
    if (i >= 0 && i < s.length) rep.step = s[i];
    renderRep();
  }
  function repReset() {
    rep = {step: 'kind', kind: null, code: '', counts: {}, concl: null, value: '', signer: rep.signer, replaces: null};
    renderRep();
  }
  // Типы экземпляров: все цвета, name — тип от мастера, пусто — цвет без типа (показывается цветом).
  function sampleTypes() {
    return docs && docs.types ? docs.types : CFG.colors.map(function (c) {
      return {color: c.key, title: c.title, swatch: c.color, name: ''};
    });
  }
  function countTotal() {
    var n = 0;
    Object.keys(rep.counts).forEach(function (c) { n += rep.counts[c] || 0; });
    return n;
  }
  function countsText(counts) {
    return sampleTypes().filter(function (t) { return counts[t.color]; }).map(function (t) {
      return (t.name || t.title) + ' — ' + counts[t.color];
    }).join(', ');
  }
  function renderCountRows() {
    var box = $('rep-counts');
    box.innerHTML = '';
    sampleTypes().forEach(function (t) {
      var row = el('div', 'count-row');
      var name = el('span', 'cname');
      var sw = el('i', 'sw'); sw.style.background = t.swatch;
      name.appendChild(sw); name.appendChild(document.createTextNode(t.name || t.title));
      var n = el('b', 'mono', String(rep.counts[t.color] || 0));
      function set(v) {
        rep.counts[t.color] = Math.max(0, Math.min(99, v));
        n.textContent = rep.counts[t.color];
        $('rep-next').disabled = !repReady(rep.step);
        renderSummary();
      }
      row.appendChild(name);
      row.appendChild(button('−', '', function () { set((rep.counts[t.color] || 0) - 1); }));
      row.appendChild(n);
      row.appendChild(button('+', '', function () { set((rep.counts[t.color] || 0) + 1); }));
      box.appendChild(row);
    });
  }
  function renderSummary() {
    var k = kindOf(rep.kind), parts = [];
    if (rep.replaces) parts.push('Замена донесения');
    if (k) {
      parts.push(k.title);
      if (rep.code) parts.push(fill(k.code, rep.code));
      if (rep.kind === 'minerals' && countTotal()) parts.push(countsText(rep.counts));
      if (rep.concl) parts.push(conclusionTitle(k, rep.concl));
      if (k.value && rep.value) parts.push(k.value.title + ': ' + rep.value);
      if (rep.signer) parts.push(rep.signer);
    }
    $('rep-summary').textContent = parts.join(' · ');
  }
  function renderRep() {
    var k = kindOf(rep.kind), step = rep.step;
    renderSummary();
    $('rep-title').textContent = {
      kind: 'Что сообщаем на поверхность',
      code: k ? k.code_title + (rep.kind === 'minerals' ? ' — придумайте сами' : '') : '',
      count: 'Образец №' + (k ? fill(k.code, rep.code) : '') + ': сколько экземпляров каждого типа',
      concl: 'Вывод', value: k && k.value ? k.value.title : '', sign: 'Кто отправляет'
    }[step];
    $('rep-kinds').hidden = step !== 'kind';
    $('rep-code-box').hidden = step !== 'code';
    $('rep-count-box').hidden = step !== 'count';
    if (step === 'count') renderCountRows();
    $('rep-concl').hidden = step !== 'concl';
    $('rep-value-box').hidden = step !== 'value';
    $('rep-signers').hidden = step !== 'sign';
    tiles($('rep-kinds'), CFG.kinds.map(function (x) { return [x.key, x.title]; }), rep.kind, function (key) {
      if (rep.kind !== key) { rep.code = ''; rep.counts = {}; rep.concl = null; rep.value = ''; }
      rep.kind = key; repGo(1);
    });
    if (k) {
      $('rep-code').textContent = fill(k.code, rep.code);
      tiles($('rep-concl'), k.conclusions, rep.concl, function (key) { rep.concl = key; repGo(1); });
      if (k.value) $('rep-value').textContent = rep.value || '_';
    }
    tiles($('rep-signers'), CFG.signers.map(function (x) { return [x, x]; }), rep.signer, function (x) { rep.signer = x; renderRep(); });
    $('rep-back').hidden = step === 'kind' && !rep.replaces;
    $('rep-back').textContent = step === 'kind' ? 'Отменить замену' : 'Назад';
    var lastStep = step === 'sign';
    $('rep-next').textContent = lastStep ? (rep.replaces ? 'Заменить' : 'В очередь') : 'Далее';
    $('rep-next').disabled = !repReady(step);
    $('rep-next').hidden = step === 'kind';
  }
  function repSubmit() {
    var k = kindOf(rep.kind);
    var data = {kind: rep.kind, key: fill(k.code, rep.code), conclusion: rep.concl, signer: rep.signer};
    if (k.value) data.value = rep.value;
    if (rep.kind === 'minerals') {
      sampleTypes().forEach(function (t) { data['c_' + t.color] = rep.counts[t.color] || 0; });
    }
    if (rep.replaces) data.replaces = rep.replaces;
    $('rep-next').disabled = true;
    send('report', data).then(function (j) {
      if (j) { O.toast('Донесение в очереди: уйдёт в ближайшее окно связи'); repReset(); }
      else { renderRep(); }
    });
  }
  function prefill(kind, code) {
    var k = kindOf(kind);
    rep = {step: kind === 'minerals' ? 'count' : 'concl', kind: kind, code: digitsOf(k.code, code), counts: {},
           concl: null, value: '', signer: rep.signer, replaces: null};
    renderRep();
    O.show('reports');
  }
  function renderReports(list) {
    $('rep-empty').hidden = list.length > 0;
    if (!changed('reports', list)) return;
    var ol = $('rep-list');
    ol.innerHTML = '';
    var P = CFG.paper.report;
    list.forEach(function (r) {
      var k = kindOf(r.kind), li = el('li', 'paper st-' + r.status), d = r.doc || {};
      var when = d.time + (r.status === 'sent' && d.sent_time ? ' → отпр. ' + d.sent_time : '');
      paperHead(li, P.title, d.no, P.grif, [P.form, when,
        ({queued: 'в очереди, ждёт окна связи', sent: 'отправлено', withdrawn: 'отозвано'})[r.status]]);
      var body = k.title + ' · ' + r.key + (r.counts_text ? ' · ' + r.counts_text : '') + ' · ' + conclusionTitle(k, r.conclusion);
      if (k.value && r.value !== null) body += ' · ' + k.value.title.toLowerCase() + ' ' + r.value;
      li.appendChild(el('b', 'p-body', body));
      li.appendChild(el('div', 'p-foot', ['Подписал: ' + r.signer, d.attach ? 'Прил.: ' + d.attach : '', d.out]
        .filter(Boolean).join(' · ')));
      if (r.receipt) li.appendChild(el('div', 'p-foot receipt', 'Виза: ' + (P.visas[0] || 'ЦУП') + ' — ' + r.receipt));
      if (r.status === 'queued') {
        var row = el('div', 'row');
        var w = button('Отозвать', '', function () {
          armed(w, 'Точно отозвать?', function () { send('withdraw', {id: r.id}); });
        });
        row.appendChild(w);
        row.appendChild(button('Заменить', '', function () {
          rep = {step: 'concl', kind: r.kind, code: digitsOf(k.code, r.key), counts: Object.assign({}, r.counts || {}),
                 concl: r.conclusion,
                 value: r.value === null ? '' : String(r.value), signer: r.signer, replaces: r.id};
          renderRep();
        }));
        li.appendChild(row);
      }
      ol.appendChild(li);
    });
  }

  // --- спектрометр ---------------------------------------------------------------------------
  var spec = {sample: '', counts: {}, shape: null, shown: null};
  var SAMPLE_TPL = '';
  function renderCounts() {
    var box = $('sp-counts');
    box.innerHTML = '';
    CFG.colors.forEach(function (c) {
      var row = el('div', 'count-row');
      var name = el('span', 'cname');
      var sw = el('i', 'sw'); sw.style.background = c.color;
      name.appendChild(sw); name.appendChild(document.createTextNode(c.title));
      var n = el('b', 'mono', String(spec.counts[c.key] || 0));
      row.appendChild(name);
      row.appendChild(button('−', '', function () { spec.counts[c.key] = Math.max(0, (spec.counts[c.key] || 0) - 1); n.textContent = spec.counts[c.key]; }));
      row.appendChild(n);
      row.appendChild(button('+', '', function () { spec.counts[c.key] = Math.min(99, (spec.counts[c.key] || 0) + 1); n.textContent = spec.counts[c.key]; }));
      box.appendChild(row);
    });
    tiles($('sp-shapes'), CFG.shapes.map(function (s) { return [s.key, s.title]; }), spec.shape, function (key) {
      spec.shape = key; renderCounts();
    });
    $('sp-go').disabled = !spec.shape;
  }
  function renderSample() {
    $('sp-sample').textContent = fill(SAMPLE_TPL, spec.sample);
    $('sp-next').disabled = spec.sample.length !== slots(SAMPLE_TPL);
  }
  function drawSpectrum(res) {
    var cv = $('sp-canvas'), dpr = window.devicePixelRatio || 1;
    var w = cv.clientWidth || 300, h = cv.clientHeight || 140;
    cv.width = Math.floor(w * dpr); cv.height = Math.floor(h * dpr);
    var ctx = cv.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = '#050a08'; ctx.fillRect(0, 0, w, h);
    if (!res) return;
    var bars = res.bars, max = 1;
    bars.forEach(function (b) { max = Math.max(max, b.count); });
    var bw = w / bars.length, base = h - 22;
    ctx.font = '13px ui-sans-serif, system-ui, sans-serif'; ctx.textAlign = 'center';
    bars.forEach(function (b, i) {
      var bh = (base - 10) * b.count / max, x = i * bw + bw * 0.18;
      ctx.fillStyle = b.swatch;
      ctx.globalAlpha = res.matched ? 1 : 0.45;
      ctx.fillRect(x, base - bh, bw * 0.64, bh);
      ctx.globalAlpha = 1;
      ctx.fillStyle = '#cfe3d6';
      ctx.fillText(String(b.count), i * bw + bw / 2, h - 6);
    });
  }
  function showReading(res) {
    spec.shown = res;
    drawSpectrum(res);
    var box = $('sp-result');
    box.innerHTML = '';
    if (!res) { box.appendChild(el('p', 'dim', 'Вскройте образец в крагах, посчитайте экземпляры и введите подсчёт слева.')); $('sp-report').hidden = true; return; }
    var P = CFG.paper.analysis, d = res.doc || {}, paper = el('div', 'paper');
    paperHead(paper, P.title, d.no, P.grif, [P.form, d.time, 'образец №' + res.sample, res.shape]);
    if (res.matched) {
      var ul = el('ul', 'table p-rows');
      res.bars.forEach(function (b) {
        if (!b.count) return;
        var li = el('li');
        var sw = el('i', 'sw'); sw.style.background = b.swatch;
        li.appendChild(sw);
        // Цвет вне своей таблицы — только цвет и число экземпляров, без пояснений.
        li.appendChild(document.createTextNode(b.title + ' — ' + b.count + (b.name ? ': ' + b.name : '')));
        ul.appendChild(li);
      });
      paper.appendChild(ul);
    }
    paper.appendChild(el('p', 'result' + (res.matched ? '' : ' warn'), (res.matched ? 'Заключение: ' : '') + res.verdict));
    (res.notes || []).forEach(function (n) { paper.appendChild(el('p', 'dim', n)); });
    if (res.joint) paper.appendChild(el('p', 'joint', res.joint));
    if (res.shape_note) paper.appendChild(el('p', 'warn', res.shape_note));
    paper.appendChild(el('div', 'p-foot', ['Исполнитель: ' + P.executor + ' ____', 'Визы: ' + sign(P.visas),
      P.attach ? 'Прил.: ' + P.attach : '', d.out].filter(Boolean).join(' · ')));
    box.appendChild(paper);
    $('sp-report').hidden = !res.matched;
  }
  function renderAnalyses(list) {
    if (!changed('analyses', list)) return;
    showReading(list[0] || null);
    var ol = $('sp-history');
    ol.innerHTML = '';
    list.slice(1).forEach(function (a) {
      ol.appendChild(el('li', 'dim', 'Ранее: ' + (a.doc ? a.doc.no + ' · ' : '') + '№' + a.sample + ' — ' + a.verdict));
    });
  }
  function renderTable(table) {                 // своя таблица расшифровки: мастер может поменять её по ходу
    if (!changed('table', table)) return;
    var box = $('sp-table');
    box.innerHTML = '';
    table.forEach(function (t) {
      var li = el('li'), sw = el('i', 'sw'); sw.style.background = t.swatch;
      li.appendChild(sw);
      li.appendChild(document.createTextNode(t.title + ' — ' + t.name + (t.note ? ' (' + t.note + ')' : '')));
      box.appendChild(li);
    });
  }

  // --- наведение -----------------------------------------------------------------------------
  var trCode = '';
  function renderTrack() {
    $('tr-code').textContent = fill(CFG.veil_code, trCode);
    $('tr-go').disabled = trCode.length !== slots(CFG.veil_code);
  }
  function renderTracked(list, tick) {
    txt('tr-clock', tick);
    var ids = list.map(function (o) { return o.id; });
    var ol = $('tr-list');
    if (changed('tracked', ids)) {
      ol.innerHTML = '';
      if (!list.length) ol.appendChild(el('li', 'dim', 'Прибор ни на что не наведён.'));
      list.forEach(function (o) {
        var li = el('li', 'tracked');
        li.dataset.id = o.id;
        li.appendChild(el('b', '', o.name + ' · ' + o.sector));
        var nums = el('div', 'readings mono');
        nums.innerHTML = '<span><small>Расстояние</small><b class="d"></b></span><span><small>Пеленг</small><b class="b"></b></span>';
        li.appendChild(nums);
        var row = el('div', 'row');
        row.appendChild(button('Оформить донесение', '', function () { prefill('objects', o.sector); }));
        row.appendChild(button('Снять', '', function () { send('untrack', {id: o.id}); }));
        li.appendChild(row);
        ol.appendChild(li);
      });
    }
    list.forEach(function (o) {
      var li = ol.querySelector('li[data-id="' + o.id + '"]');
      if (!li) return;
      txt(li.querySelector('.d'), o.dist === null ? 'вне обзора' : o.dist);
      txt(li.querySelector('.b'), o.bearing === null ? '—' : ('00' + o.bearing).slice(-3) + '°');
    });
  }

  // --- интерферометр -------------------------------------------------------------------------
  var jt = {target: null, entry: '', dismissed: null};
  function jtTemplate() {
    var one = new Array(CFG.digits + 1).join('#'), parts = [];
    for (var i = 0; i < CFG.numbers; i++) parts.push(one);
    return parts.join(' ');
  }
  function renderJointIdle() {
    tiles($('jt-targets'), CFG.targets.map(function (t) { return [t.key, t.title]; }), jt.target, function (key) {
      jt.target = key; renderJointIdle();
    });
    $('jt-open').disabled = !jt.target;
  }
  function renderEntry() {
    var tpl = jtTemplate();
    $('jt-entry-code').textContent = fill(tpl, jt.entry);
    $('jt-check').disabled = jt.entry.length !== slots(tpl);
  }
  function renderSession(s, count) {
    txt('jt-count', count);
    var st = s ? s.status : null;
    var finished = s && (st === 'done' || st === 'failed') && jt.dismissed !== s.id;
    $('jt-idle').hidden = !(!s || (st !== 'waiting' && st !== 'open' && !finished));
    $('jt-wait').hidden = !(st === 'waiting' && s.opener_is_me);
    $('jt-invite').hidden = !(st === 'waiting' && !s.opener_is_me);
    $('jt-run').hidden = st !== 'open';
    $('jt-final').hidden = !finished;
    $('jt-entry').hidden = !(st === 'open' && !s.we_ok);
    $('jt-hint').hidden = st === 'open' || st === 'done';
    if (!s) { txt('jt-we', ''); return; }
    if (st === 'waiting') {
      txt('jt-wait-partner', s.partner); txt('jt-inv-partner', s.partner);
      txt('jt-wait-title', s.target_title); txt('jt-inv-title', s.target_title);
      txt('jt-wait-left', clock(s.left)); txt('jt-inv-left', clock(s.left));
    }
    if (st === 'open') {
      txt('jt-run-title', s.target_title);
      txt('jt-mine', (s.mine || []).join(' · '));
      txt('jt-left', clock(s.left));
      txt('jt-entry-partner', s.partner);
      txt('jt-they', s.they_ok ? s.partner + ': наши фазы приняты ✓'
        : s.partner + ': ' + (s.partner_tries ? 'наши фазы пока не сошлись (попыток ' + s.partner_tries + ')' : 'наши фазы ещё не введены'));
    }
    txt('jt-we', st === 'open'
      ? (s.we_ok ? 'Фазы соседей приняты ✓ Ждём, пока соседи введут наши.' : (s.tries ? 'Фазы соседей не сошлись, попыток: ' + s.tries : ''))
      : '');
    if (finished) {
      txt('jt-final-title', st === 'done' ? 'Сеанс «' + s.target_title + '» завершён: общий результат'
        : 'Сеанс «' + s.target_title + '» сорван' + (s.reason ? ': ' + s.reason : '') + (s.by ? ' (' + s.by + ')' : ''));
      txt('jt-final-text', st === 'done' ? s.result : '');
      $('jt-report').hidden = !(st === 'done' && s.sector);
    }
  }
  function jointTransitions(prev, s) {
    if (!s) return;
    var was = prev && prev.id === s.id ? prev.status : null;
    if (s.status === 'waiting' && !s.opener_is_me && was !== 'waiting') beep('invite');
    if (s.status === 'open' && was === 'waiting') beep('invite');
    if (s.status === 'done' && was && was !== 'done') beep('ok');
    if (s.status === 'failed' && (was === 'open' || was === 'waiting')) beep('err');
    if (s.status === 'open' && was !== 'open') { jt.entry = ''; renderEntry(); }
  }

  // --- вход ----------------------------------------------------------------------------------
  function init(opts) {
    O = opts; CFG = opts.cfg;
    SAMPLE_TPL = kindOf('minerals').code;
    keypad($('rep-code-keys'), function (k) {
      var kk = kindOf(rep.kind); if (!kk) return;
      rep.code = typed(rep.code, k, slots(kk.code)); renderRep();
    });
    keypad($('rep-value-keys'), function (k) {
      var kk = kindOf(rep.kind); if (!kk || !kk.value) return;
      var v = typed(rep.value, k, String(kk.value.max).length);
      if (v && +v > kk.value.max) return;
      rep.value = v; renderRep();
    });
    $('rep-back').addEventListener('click', function () {
      if (rep.step === 'kind') { repReset(); return; }
      repGo(-1);
    });
    $('rep-next').addEventListener('click', function () {
      if (rep.step === 'sign') { repSubmit(); return; }
      if (repReady(rep.step)) repGo(1);
    });
    renderRep();

    keypad($('sp-sample-keys'), function (k) { spec.sample = typed(spec.sample, k, slots(SAMPLE_TPL)); renderSample(); });
    $('sp-next').addEventListener('click', function () {
      $('sp-sample-n').textContent = spec.sample;
      $('sp-step-sample').hidden = true; $('sp-step-count').hidden = false;
      renderCounts();
    });
    $('sp-back').addEventListener('click', function () { $('sp-step-sample').hidden = false; $('sp-step-count').hidden = true; });
    $('sp-go').addEventListener('click', function () {
      var data = {sample: spec.sample, shape: spec.shape};
      CFG.colors.forEach(function (c) { data['c_' + c.key] = spec.counts[c.key] || 0; });
      $('sp-go').disabled = true;
      send('analyze', data, true).then(function (j) {
        $('sp-go').disabled = !spec.shape;
        if (!j) return;
        beep(j.result && j.result.matched ? 'ok' : 'err');
        sig.analyses = null;
        showReading(j.result);
        if (j.result && j.result.matched) {          // следующий образец — с чистого листа
          spec = {sample: '', counts: {}, shape: null, shown: j.result};
          renderSample(); $('sp-step-sample').hidden = false; $('sp-step-count').hidden = true;
        }
      });
    });
    $('sp-report').addEventListener('click', function () { if (spec.shown) prefill('minerals', spec.shown.sample); });
    renderSample();

    keypad($('tr-keys'), function (k) { trCode = typed(trCode, k, slots(CFG.veil_code)); renderTrack(); });
    $('tr-go').addEventListener('click', function () {
      send('track', {sector: fill(CFG.veil_code, trCode)}, true).then(function (j) {
        if (!j) return;
        if (j.result && j.result.found) { beep('ok'); O.toast('Сопровождение: ' + j.result.name); trCode = ''; renderTrack(); }
        else { beep('err'); O.toast('В секторе нет объектов на интересующем удалении'); }
      });
    });
    $('tr-hint').textContent = 'Объект появится на радаре станции. Снимите расстояние дважды, с промежутком 30–60 с по бортовому времени: '
      + 'скорость = разница расстояний / разница времени. Опасны объекты со скоростью от ' + CFG.danger_speed + ' ед./с. '
      + 'Одновременно — не больше ' + CFG.max_tracked + ' объектов.';
    renderTrack();

    keypad($('jt-keys'), function (k) { jt.entry = typed(jt.entry, k, slots(jtTemplate())); renderEntry(); });
    $('jt-open').addEventListener('click', function () { send('session_open', {target: jt.target}); });
    $('jt-cancel').addEventListener('click', function () { send('session_abort'); });
    $('jt-decline').addEventListener('click', function () { send('session_abort'); });
    $('jt-join').addEventListener('click', function () { send('session_join'); });
    $('jt-abort').addEventListener('click', function () {
      armed($('jt-abort'), 'Точно прервать?', function () { send('session_abort'); });
    });
    $('jt-check').addEventListener('click', function () {
      var pairs = [], d = CFG.digits;
      for (var i = 0; i < CFG.numbers; i++) pairs.push(['n', jt.entry.substr(i * d, d)]);
      O.post(O.url('session_enter'), pairs).then(function (j) {
        if (!j) { beep('err'); return; }
        var ok = j.result && j.result.ok;
        beep(ok ? 'ok' : 'err');
        O.toast(ok ? 'Фазы соседей сошлись' : 'Фазы не сошлись: переспросите соседей');
        if (!ok) { jt.entry = ''; renderEntry(); }
      });
    });
    $('jt-new').addEventListener('click', function () {
      if (last && last.session) jt.dismissed = last.session.id;
      if (last) renderSession(last.session, last.joint_done);
    });
    $('jt-report').addEventListener('click', function () {
      if (last && last.session && last.session.sector) prefill('objects', last.session.sector);
    });
    renderJointIdle(); renderEntry();
  }

  function apply(s) {
    if (!s || !O) return;
    var prev = last, prevDocs = docs;
    if (s.docs && !s.docs.same) docs = s.docs;
    if (!docs) return;
    last = s;
    var w = s.window;
    $('win').className = 'win ' + (w.open ? 'open' : '') + (w.down ? ' down' : '');
    txt('win-text', w.down ? 'Нет связи с поверхностью: донесения ждут' :
      (w.open ? 'Окно связи открыто, ещё' : 'До окна связи'));
    txt('win-left', w.down ? '' : clock(w.left));
    if (prev && w.open && !prev.window.open) beep('window');
    if (prevDocs && prevDocs !== docs) {
      var was = {};
      prevDocs.reports.forEach(function (r) { was[r.id] = r.status; });
      if (docs.reports.some(function (r) { return r.status === 'sent' && was[r.id] === 'queued'; })) beep('ok');
    }
    renderReports(docs.reports);
    if (changed('types', docs.types) && rep.step === 'count') renderRep();   // мастер поменял типы
    renderAnalyses(docs.analyses);
    renderTable(docs.table);
    renderTracked(s.tracked, s.tick);
    jointTransitions(prev && prev.session, s.session);
    renderSession(s.session, s.joint_done);
    var badges = {
      reports: w.open ? 'окно' : '',
      joint: s.session && (s.session.status === 'open' || (s.session.status === 'waiting' && !s.session.opener_is_me)) ? '!' : ''
    };
    O.badges(badges);
  }

  window.RgScience = {init: init, apply: apply, unlockAudio: unlockAudio, beep: beep};
})();
