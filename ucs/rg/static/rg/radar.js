/* Радар «Родиния-1»: отрисовка на canvas, общая для постов и пульта мастера.
 *
 * const r = new RgRadar(canvas, {colors: {gondwana: '#e0604f', ...}, fps: 10, edge: ['station', ...]});
 * r.set({objects: [{id, name, names?, ids?, kind, dx, dy, own}], range: 380, heading: 180, selected: 'hekata'});
 * Отрисовка идёт сама по таймеру, set() только меняет данные.
 * Координаты объектов — относительно центра радара, ось y вниз; heading 0 — вверх, по часовой.
 * Объект дальше `range` рисуется отметкой на кольце в своём направлении (треугольник, подпись, расстояние),
 * если его вид есть в `edge`; остальные дальние не рисуются. Пост получает с сервера только то, что ему
 * положено видеть за краем; пульт передаёт всё.
 * Связка (`names`) подписывается столбиком; подписи, которые легли бы друг на друга, сдвигаются вниз.
 *
 * Слабый планшет (Adreno 308, WebView): непрерывная отрисовка на каждом кадре (requestAnimationFrame,
 * 35–60 кадров в секунду) перегружает GPU, и браузер замирает на 7–30 секунд. Поэтому кадров — `fps`
 * (по умолчанию 10), неподвижная подложка рисуется один раз в отдельный canvas, а скрытый радар
 * (другая вкладка, свёрнутый браузер) не рисуется вовсе.
 */
(function () {
  'use strict';
  var KIND_COLOR = {
    connector: '#d9c27a', shuttle: '#f2f2f2', rocket: '#ff4b3a', meteor: '#8c9a94', veil: '#c39bff'
  };
  var MAX_DPR = 2;
  var EDGE = ['station', 'connector', 'shuttle'];

  function RgRadar(canvas, opts) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.colors = (opts && opts.colors) || {};
    this.interval = 1000 / ((opts && opts.fps) || 10);
    this.edge = (opts && opts.edge) || EDGE;
    this.data = {objects: [], range: 380, heading: null, selected: null};
    this.sweep = 0;
    this.last = 0;
    this.size = 0;
    this.dpr = 1;
    this.base = null;          // подложка: фон, кольца, оси, подписи дальности
    this.baseKey = '';
    this.timer = null;
    var self = this;
    this.resize();
    window.addEventListener('resize', function () { self.resize(); });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) self.kick(); });
    this.kick();
  }

  RgRadar.prototype.resize = function () {
    var rect = this.canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;              // радар скрыт: размер узнаем, когда его покажут
    var dpr = Math.min(MAX_DPR, window.devicePixelRatio || 1);
    var size = Math.max(100, Math.floor(Math.min(rect.width, rect.height)));
    var px = Math.floor(size * dpr);
    if (size !== this.size || dpr !== this.dpr || this.canvas.width !== px) {
      this.size = size;
      this.dpr = dpr;
      this.canvas.width = px;
      this.canvas.height = px;
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.baseKey = '';
    }
    this.kick();                                          // радар снова на экране — продолжить отрисовку
  };

  RgRadar.prototype.set = function (data) {
    for (var k in data) { if (Object.prototype.hasOwnProperty.call(data, k)) this.data[k] = data[k]; }
  };

  RgRadar.prototype.colorOf = function (obj) {
    if (obj.kind === 'station' && this.colors[obj.id]) return this.colors[obj.id];
    if (obj.kind === 'connector' && this.colors.connector) return this.colors.connector;
    return KIND_COLOR[obj.kind] || '#3fd28b';
  };

  RgRadar.prototype.visible = function () {
    return !document.hidden && this.canvas.offsetParent !== null;
  };

  // Следующий кадр — не раньше чем через interval. Скрытый радар таймер не держит: его будит kick().
  RgRadar.prototype.kick = function () {
    if (this.timer) return;
    var self = this;
    this.timer = setTimeout(function () {
      self.timer = null;
      if (!self.visible()) { self.last = 0; return; }
      requestAnimationFrame(function (t) { self.frame(t); });
    }, this.last ? this.interval : 0);
  };

  RgRadar.prototype.frame = function (t) {
    var dt = this.last ? Math.min(500, t - this.last) : 0;
    this.last = t;
    this.sweep = (this.sweep + dt * 0.072) % 360;     // оборот за 5 секунд
    if (!this.size) this.resize();
    if (this.size) this.draw(t);
    this.kick();
  };

  RgRadar.prototype.drawBase = function (s, range) {
    var key = s + '|' + this.dpr + '|' + range;
    if (this.baseKey === key) return;
    var cv = this.base || document.createElement('canvas');
    cv.width = this.canvas.width; cv.height = this.canvas.height;
    var ctx = cv.getContext('2d'), c = s / 2, r = c - 6;
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, s, s);
    var bg = ctx.createRadialGradient(c, c, 0, c, c, r);
    bg.addColorStop(0, '#0d211a');
    bg.addColorStop(1, '#050a08');
    ctx.fillStyle = bg;
    ctx.beginPath(); ctx.arc(c, c, r, 0, Math.PI * 2); ctx.fill();

    ctx.strokeStyle = 'rgba(63,210,139,.22)';
    ctx.lineWidth = 1;
    for (var i = 1; i <= 4; i++) { ctx.beginPath(); ctx.arc(c, c, r * i / 4, 0, Math.PI * 2); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(c, c - r); ctx.lineTo(c, c + r); ctx.moveTo(c - r, c); ctx.lineTo(c + r, c); ctx.stroke();

    ctx.fillStyle = 'rgba(127,224,174,.55)';
    ctx.font = Math.max(10, Math.round(s / 48)) + 'px ui-monospace, monospace';
    ctx.textAlign = 'left';
    ctx.fillText(Math.round(range / 2), c + 4, c - r / 2 - 4);
    ctx.fillText(Math.round(range), c + 4, c - r + 14);

    ctx.strokeStyle = 'rgba(63,210,139,.6)';
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.arc(c, c, r, 0, Math.PI * 2); ctx.stroke();
    this.base = cv;
    this.baseKey = key;
  };

  RgRadar.prototype.draw = function (t) {
    var ctx = this.ctx, s = this.size, c = s / 2, r = c - 6;
    var range = this.data.range || 380, scale = r / range;
    this.drawBase(s, range);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    ctx.drawImage(this.base, 0, 0);
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);

    // луч развёртки
    var a = (this.sweep - 90) * Math.PI / 180;
    var grad = ctx.createLinearGradient(c, c, c + r * Math.cos(a), c + r * Math.sin(a));
    grad.addColorStop(0, 'rgba(63,210,139,.45)');
    grad.addColorStop(1, 'rgba(63,210,139,0)');
    ctx.fillStyle = grad;
    ctx.beginPath(); ctx.moveTo(c, c); ctx.arc(c, c, r, a - 0.22, a, false); ctx.closePath(); ctx.fill();

    // свой курс
    if (this.data.heading !== null && this.data.heading !== undefined) {
      var h = (this.data.heading - 90) * Math.PI / 180;
      ctx.strokeStyle = 'rgba(233,255,242,.85)';
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(c, c); ctx.lineTo(c + 0.16 * r * Math.cos(h), c + 0.16 * r * Math.sin(h)); ctx.stroke();
      ctx.fillStyle = '#e9fff2';
      ctx.beginPath(); ctx.arc(c, c, 4, 0, Math.PI * 2); ctx.fill();
    }

    var fontPx = Math.max(11, Math.round(s / 40));
    var blink = Math.floor(t / 400) % 2 === 0;
    var objs = this.data.objects || [];
    var placed = [];                           // прямоугольники уже нарисованных подписей кадра
    ctx.font = fontPx + 'px ui-sans-serif, system-ui, sans-serif';
    for (var j = 0; j < objs.length; j++) {
      var o = objs[j];
      var x = c + o.dx * scale, y = c + o.dy * scale;
      var col = this.colorOf(o);
      var sel = this.data.selected && (this.data.selected === o.id || (o.ids && o.ids.indexOf(this.data.selected) >= 0));
      if ((x - c) * (x - c) + (y - c) * (y - c) > r * r) {
        if (this.edge.indexOf(o.kind) >= 0) this.drawEdge(o, col, c, r, fontPx, placed, sel);
        continue;
      }
      var size = o.kind === 'meteor' ? 4 : (o.kind === 'rocket' ? 5 : 7);
      if (o.kind === 'rocket' && !blink) col = '#7a1f17';
      ctx.fillStyle = col;
      if (o.kind === 'station' || o.kind === 'connector') {
        ctx.fillRect(x - size, y - size, size * 2, size * 2);
      } else if (o.kind === 'veil') {             // объект Вуали — ромб
        ctx.beginPath(); ctx.moveTo(x, y - size); ctx.lineTo(x + size, y); ctx.lineTo(x, y + size); ctx.lineTo(x - size, y); ctx.closePath(); ctx.fill();
      } else if (o.kind === 'rocket') {
        ctx.beginPath(); ctx.moveTo(x, y - size - 2); ctx.lineTo(x + size, y + size); ctx.lineTo(x - size, y + size); ctx.closePath(); ctx.fill();
      } else {
        ctx.beginPath(); ctx.arc(x, y, size, 0, Math.PI * 2); ctx.fill();
      }
      if (sel) {
        ctx.strokeStyle = '#ffffff'; ctx.lineWidth = 2;
        ctx.beginPath(); ctx.arc(x, y, size + 8, 0, Math.PI * 2); ctx.stroke();
      }
      if (o.kind !== 'meteor' || objs.length < 12) {
        ctx.fillStyle = o.kind === 'meteor' ? 'rgba(200,210,205,.7)' : '#e9fff2';
        this.label(o.names || [o.name], x, y, size, fontPx, s, placed);
      }
    }
  };

  // Подпись у отметки: справа (у правого края — слева), строки столбиком; не поверх уже нарисованных.
  RgRadar.prototype.label = function (lines, x, y, size, fontPx, s, placed) {
    var ctx = this.ctx, w = 0, lh = fontPx + 2, i;
    for (i = 0; i < lines.length; i++) w = Math.max(w, ctx.measureText(lines[i]).width);
    var right = x + size + 4 + w > s - 4;
    var lx = right ? x - size - 4 - w : x + size + 4;
    var ly = y - size - 2 - fontPx;                // верх первой строки
    ly = this.free(lx, ly, w, lines.length * lh, placed);
    ctx.textAlign = 'left';
    for (i = 0; i < lines.length; i++) ctx.fillText(lines[i], lx, ly + fontPx + i * lh);
  };

  // Сдвигает прямоугольник подписи вниз, пока он пересекается с уже нарисованными (не больше 4 раз).
  RgRadar.prototype.free = function (x, y, w, h, placed) {
    for (var tries = 0; tries < 4; tries++) {
      var hit = null;
      for (var k = 0; k < placed.length; k++) {
        var p = placed[k];
        if (x < p.x + p.w && p.x < x + w && y < p.y + p.h && p.y < y + h) { hit = p; break; }
      }
      if (!hit) break;
      y = hit.y + hit.h + 1;
    }
    placed.push({x: x, y: y, w: w, h: h});
    return y;
  };

  // Отметка за краем: треугольник на кольце остриём наружу, внутри — подпись и расстояние.
  RgRadar.prototype.drawEdge = function (o, col, c, r, fontPx, placed, sel) {
    var ctx = this.ctx;
    var a = Math.atan2(o.dx, -o.dy), sin = Math.sin(a), cos = -Math.cos(a);     // 0 — вверх, по часовой
    var dist = Math.round(Math.sqrt(o.dx * o.dx + o.dy * o.dy));
    var tip = r - 2, base = r - 15, half = 7;
    var tx = c + tip * sin, ty = c + tip * cos, bx = c + base * sin, by = c + base * cos;
    ctx.fillStyle = col;
    ctx.beginPath();
    ctx.moveTo(tx, ty);
    ctx.lineTo(bx - half * cos, by + half * sin);
    ctx.lineTo(bx + half * cos, by - half * sin);
    ctx.closePath(); ctx.fill();
    if (sel) { ctx.strokeStyle = '#ffffff'; ctx.lineWidth = 2; ctx.stroke(); }
    var lines = (o.names || [o.name]).slice();
    lines.push('› ' + dist);
    var w = 0, lh = fontPx + 2, i;
    for (i = 0; i < lines.length; i++) w = Math.max(w, ctx.measureText(lines[i]).width);
    var h = lines.length * lh;
    var lx = c + (base - 6) * sin, ly = c + (base - 6) * cos;      // ближе к центру, чем треугольник
    lx = sin > 0.3 ? lx - w : (sin < -0.3 ? lx : lx - w / 2);
    ly = cos > 0.3 ? ly - h : (cos < -0.3 ? ly : ly - h / 2);
    ly = this.free(lx, ly, w, h, placed);
    ctx.fillStyle = '#e9fff2';
    ctx.textAlign = 'left';
    for (i = 0; i < lines.length; i++) ctx.fillText(lines[i], lx, ly + fontPx + i * lh);
  };

  window.RgRadar = RgRadar;
})();
