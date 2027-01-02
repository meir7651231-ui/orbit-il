/* רישום שטח: יומן שעות, הוצאות, כסף שהתקבל, משימות וקניות לטאבלט.
   הכול נשמר במכשיר (IndexedDB בשם fieldlog). שום דבר לא נשלח לשרת, ואין קשר לנתונים של אורביט.
   הקוד בתחביר ES5 בכוונה, כדי שיעבוד גם בדפדפן של טאבלט ישן. */
(function () {
  'use strict';

  // אותה בנייה מוגשת גם בכתובות אחרות. הרישומים נשמרים לפי כתובת, לכן יש רק אחת.
  var PREVIEW = window.FIELDLOG_STORE || null;
  if (!PREVIEW && !/^(https:\/\/orbit-il\.com|http:\/\/localhost:\d+)$/.test(location.origin)) {
    location.replace('https://orbit-il.com/shetach/');
    return;
  }

  if (!PREVIEW && window.top !== window.self) return; // לא רצים בתוך מסגרת של אתר אחר

  var HOURS = 1, EXPENSE = 2, INCOME = 3, TASK = 1, SHOP = 2, WORKERS = 1, SITES = 2;
  var TYPE = ['', 'שעות עבודה', 'הוצאה', 'קבלת כסף'];
  var PAY = ['מזומן', 'אשראי', 'העברה'];
  var OTHER = 'אחר', NO_SITE = 'בלי אתר';
  var DAYS = ['ראשון', 'שני', 'שלישי', 'רביעי', 'חמישי', 'שישי', 'שבת'];
  var MONTHS = ['ינואר', 'פברואר', 'מרץ', 'אפריל', 'מאי', 'יוני', 'יולי', 'אוגוסט', 'ספטמבר', 'אוקטובר', 'נובמבר', 'דצמבר'];
  var MIN_DAY = 1440, PAGE = 200, DAY_MS = 86400000;
  var WRITTEN = new Date(2026, 11, 29).getTime(); // תאריך מוקדם מזה אומר שהשעון בטאבלט לא נכון

  // ---- שמירה במכשיר ----

  function uid() { return Date.now().toString(36) + Math.random().toString(36).slice(2, 10); }

  function idbStore() {
    var opening = null;

    function open() {
      if (opening) return opening;
      opening = new Promise(function (resolve, reject) {
        var r = indexedDB.open('fieldlog', 1);
        r.onupgradeneeded = function () {
          var db = r.result, auto = { keyPath: 'id', autoIncrement: true };
          db.createObjectStore('entries', auto);
          db.createObjectStore('items', auto);
          db.createObjectStore('meta', { keyPath: 'key' }).add({ key: 'log', uid: uid() }); // מזהה היומן, כדי לדעת אם הדפדפן מחק אותו
          var names = db.createObjectStore('names', auto);
          ['דימי', 'לאלי', 'מאיר'].forEach(function (n) { names.add({ kind: WORKERS, name: n }); });
          names.add({ kind: SITES, name: 'בויאן' });
        };
        r.onsuccess = function () {
          var db = r.result;
          db.onclose = function () { opening = null; if (api.onlost) api.onlost(); };
          db.onversionchange = function () { db.close(); opening = null; };
          resolve(db);
        };
        r.onerror = function () { reject(r.error); };
      });
      opening.catch(function () { opening = null; });
      return opening;
    }

    /** מצליח רק אחרי שהכתיבה הסתיימה בדיסק. חיבור שאנדרואיד סגר נפתח שוב פעם אחת. */
    function run(stores, mode, work, again) {
      return open().then(function (db) {
        return new Promise(function (resolve, reject) {
          var tx = db.transaction(stores, mode, { durability: 'strict' }), out = {};
          tx.oncomplete = function () { resolve(out); };
          tx.onabort = tx.onerror = function () { reject(tx.error); };
          work(tx, out);
        });
      }).catch(function (e) {
        if (again || !e || e.name !== 'InvalidStateError') throw e;
        opening = null;
        return run(stores, mode, work, true);
      });
    }

    var api = {
      load: function () {
        var all = ['entries', 'items', 'names', 'meta'];
        return run(all, 'readonly', function (tx, out) {
          all.forEach(function (s) {
            out[s] = [];
            tx.objectStore(s).openCursor().onsuccess = function (e) {
              var c = e.target.result;
              if (c) { out[s].push(c.value); c['continue'](); }
            };
          });
        });
      },
      /** old: השורה כפי שהייתה בתחילת העריכה. אם היא השתנתה או נמחקה מאז בלשונית אחרת, לא כותבים. */
      put: function (store, row, old) {
        return run([store], 'readwrite', function (tx, out) {
          var s = tx.objectStore(store);
          function write() { s.put(row).onsuccess = function (e) { out.id = e.target.result; }; }
          if (!old) { write(); return; }
          s.get(old.id).onsuccess = function (e) {
            if (JSON.stringify(e.target.result) === JSON.stringify(old)) write(); else out.changed = true;
          };
        }).then(function (out) {
          if (out.changed) throw { name: 'Changed' };
          return out.id;
        });
      },
      /** מחזיר הכול בפעולה אחת. מה שנרשם בינתיים נשאר: מזהה תפוס מוחלף בחדש, ומה שכבר הוחזר לא נכפל. */
      restore: function (rows) {
        return run(['entries', 'items', 'names'], 'readwrite', function (tx) {
          ['entries', 'items', 'names'].forEach(function (name) {
            var s = tx.objectStore(name), there = [];
            s.openCursor().onsuccess = function (e) {
              var c = e.target.result;
              if (c) { there.push(c.value); c['continue'](); return; }
              var missing = rows[name].filter(function (row) {
                return !there.some(function (t) { return name === 'names' ? t.kind === row.kind && t.name === row.name : t.uid === row.uid; });
              });
              function taken(row) { return there.some(function (t) { return t.id === row.id; }); }
              missing.forEach(function (row) { if (!taken(row)) s.put(row); });
              missing.filter(taken).forEach(function (row) { var copy = JSON.parse(JSON.stringify(row)); delete copy.id; s.put(copy); });
            };
          });
        });
      },
      del: function (store, id) {
        return run([store], 'readwrite', function (tx) { tx.objectStore(store)['delete'](id); });
      }
    };
    return api;
  }

  var store = PREVIEW || idbStore();
  var data = { entries: [], items: [], names: [], meta: [] };

  function meta(key) { return data.meta.filter(function (m) { return m.key === key; })[0] || null; }

  function reload() {
    return store.load().then(function (d) {
      var before = data, log = meta('log');
      data = d;
      if (log && before.entries.length + before.items.length && (!meta('log') || meta('log').uid !== log.uid)) wiped(before);
    });
  }

  var lost = null; // העותק היחיד, אחרי שהדפדפן מחק את הנתונים. נשמר עד שבוחרים מה לעשות

  function wiped(before) { lost = lost || before; askRestore(); }

  function askRestore() {
    dialog({
      title: 'הנתונים נמחקו מהדפדפן',
      text: 'הרישומים שהיו פתוחים כאן עוד בזיכרון (' + lost.entries.length + '). אפשר להחזיר אותם עכשיו, לפני שהדף נסגר.',
      main: {
        text: 'להחזיר', cls: 'head-c', run: function () {
          var rows = lost;
          if (!rows) return; // כבר הוחזר
          store.restore(rows).then(function () { lost = null; return reload(); })
            .then(function () { closeDialog(); showAll(); toast('הרישומים הוחזרו'); }, notSaved);
        }
      },
      second: { text: 'לא, להתחיל מחדש', run: function () { lost = null; } }
    });
  }

  /** כותב למכשיר, ורק אחרי הצלחה מעדכן את מה שמוצג. */
  function put(name, row, old) {
    return store.put(name, row, old).then(function (id) {
      var key = name === 'meta' ? 'key' : 'id';
      if (key === 'id') row.id = id;
      data[name] = data[name].filter(function (x) { return x[key] !== row[key]; });
      data[name].push(row);
      return row;
    });
  }

  function del(name, id) {
    return store.del(name, id).then(function () {
      data[name] = data[name].filter(function (x) { return x.id !== id; });
    });
  }

  function names(kind) {
    return data.names.filter(function (n) { return n.kind === kind; })
      .sort(function (a, b) { return a.id - b.id; }).map(function (n) { return n.name; });
  }

  function byId(list, id) { return list.filter(function (x) { return x.id === id; })[0] || null; }

  function newestFirst() { return data.entries.slice().sort(function (a, b) { return b.time - a.time || b.id - a.id; }); }

  /** הרישום האחרון שהוזן מאותו סוג, גם אם תאריכו מוקדם יותר. */
  function lastOf(type) {
    return data.entries.reduce(function (best, e) { return e.type === type && (!best || e.id > best.id) ? e : best; }, null);
  }

  /** פתוחים קודם, לפי יעד קרוב, ואחריהם מה שסומן. */
  function items(kind) {
    return data.items.filter(function (i) { return i.kind === kind; }).sort(function (a, b) {
      return (a.done ? 1 : 0) - (b.done ? 1 : 0) || (a.due ? 0 : 1) - (b.due ? 0 : 1) || a.due - b.due || b.id - a.id;
    });
  }

  function overdue(i) { return i.kind === TASK && !i.done && i.due !== 0 && i.due < Date.now(); }

  function notSaved(e) {
    var why = e && e.name;
    message('לא נשמר', why === 'VersionError' ? 'יש גרסה חדשה של הדף. צריך לטעון אותו מחדש ואז לשמור שוב.' :
      why === 'QuotaExceededError' ? 'אין מספיק מקום פנוי במכשיר. צריך לפנות מקום ולנסות שוב.' :
        'השינוי לא נשמר במכשיר. אפשר לנסות שוב.');
  }

  /** שורה ברשימה שהשתנתה בלשונית אחרת: מציגים את המצב האמיתי. */
  function itemFailed(e) {
    if (!e || e.name !== 'Changed') { notSaved(e); return; }
    reload().then(showAll, notSaved);
  }

  // ---- טקסט, מספרים וזמן ----

  function two(n) { return (n < 10 ? '0' : '') + n; }
  function clock(min) { return two(Math.floor(min / 60)) + ':' + two(min % 60); }
  function duration(min) { return Math.floor(min / 60) + ':' + two(min % 60) + ' שעות'; }
  /** יציאה מוקדמת מהכניסה = המשמרת עברה חצות. */
  function shift(start, end) { return (end - start + MIN_DAY) % MIN_DAY; }
  function dateText(ms) { var d = new Date(ms); return 'יום ' + DAYS[d.getDay()] + ' ' + d.getDate() + '.' + (d.getMonth() + 1) + '.' + d.getFullYear(); }
  function minutesOf(ms) { var d = new Date(ms); return d.getHours() * 60 + d.getMinutes(); }
  function timeText(ms) { return clock(minutesOf(ms)); }
  function isoDay(ms) { var d = new Date(ms); return d.getFullYear() + '-' + two(d.getMonth() + 1) + '-' + two(d.getDate()); }
  function midnight(ms, plus) { var d = new Date(ms); return new Date(d.getFullYear(), d.getMonth(), d.getDate() + (plus || 0)).getTime(); }
  /** הרישום הכי רחוק בעתיד, אם יש. סימן שהשעון טועה עכשיו, או שטעה כשרשמו אותו. */
  function future() {
    return data.entries.reduce(function (max, e) { return Math.max(max, e.time); }, Date.now() + DAY_MS);
  }
  function clockWrong() { return Date.now() < WRITTEN || future() > Date.now() + DAY_MS; }
  function clockNote() {
    if (Date.now() < WRITTEN) return 'השעון בטאבלט מראה ' + dateText(Date.now()) + '. כדאי לתקן אותו בהגדרות לפני שרושמים.';
    return clockWrong() ? 'יש רישום על ' + dateText(future()) + ', והיום ' + dateText(Date.now()) + '. אם התאריך של היום נכון, כדאי לתקן את הרישום ההוא.' : '';
  }
  function setMinutes(ms, min) { var d = new Date(ms); return new Date(d.getFullYear(), d.getMonth(), d.getDate(), Math.floor(min / 60), min % 60).getTime(); }

  /** שומר על סדר נכון כשיש אנגלית או מספרים בתוך טקסט עברי. */
  function isolate(s) { return '\u2068' + s + '\u2069'; }

  /** מוריד תווי כיוון, ומחזיר ריק אם אין בטקסט שום תו שרואים. */
  function clean(s) {
    s = s.replace(/[\u200E\u200F\u202A-\u202E\u2066-\u2069]/g, '').trim();
    return /[^\s\u200B-\u200D\u2060-\u2065\uFEFF\uFE0F]/.test(s) ? s : '';
  }

  /** סכומים ושעות נשמרים במאיות. מחזיר 1- אם זה לא מספר תקין עם עד שתי ספרות אחרי הנקודה. */
  function hundredths(s) {
    s = clean(s).replace(/[\s₪]/g, '')
      .replace(/[\u0660-\u0669\u06F0-\u06F9]/g, function (c) { return String(c.charCodeAt(0) & 15); });
    if (/^[1-9]\d{0,2}(,\d{3})+(\.\d*)?$/.test(s)) s = s.replace(/,/g, '');
    else if (/^\d+,\d{1,2}$/.test(s)) s = s.replace(',', '.');
    var m = /^(\d{0,8})(?:\.(\d{0,2}))?$/.exec(s); // 1.250 נדחה: לא ברור אם הכוונה לאלף
    if (!m || !(m[1] || m[2])) return -1;
    return Number(m[1] || 0) * 100 + Number(((m[2] || '') + '00').slice(0, 2));
  }

  function fixed2(v) { return Math.floor(v / 100) + '.' + two(v % 100); }
  function plain(v) { return fixed2(v).replace(/\.?0+$/, ''); }
  function money(v) {
    return (v % 100 ? fixed2(v) : String(v / 100)).replace(/^\d+/, function (n) { return n.replace(/\B(?=(\d{3})+$)/g, ','); }) + ' ₪';
  }

  function entryTitle(e) {
    if (e.type === HOURS) {
      return isolate(e.worker) + ': ' + (e.start >= 0 ? duration(shift(e.start, e.end)) : e.value === 100 ? 'שעה אחת' : plain(e.value) + ' שעות');
    }
    return (e.type === EXPENSE ? isolate(e.what) : 'מאת ' + isolate(e.from)) + (e.value === null ? '' : ': ' + money(e.value));
  }

  function entryDetails(e) {
    var d = [];
    if (e.start >= 0) d.push('כניסה ' + clock(e.start) + ', יציאה ' + clock(e.end) + (e.end < e.start ? ' למחרת' : ''));
    if (e.payment) d.push(e.payment);
    if (e.supplier) d.push('ספק: ' + isolate(e.supplier));
    if (e.site) d.push('אתר: ' + isolate(e.site));
    return d.join(', ');
  }

  // ---- רכיבים ----

  function el(tag, cls, content) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (typeof content === 'string') n.textContent = content;
    else if (content) content.forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }

  function btn(text, cls, onTap) {
    var b = el('button', cls, text);
    b.type = 'button';
    b.addEventListener('click', onTap);
    return b;
  }

  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }

  function field(label, number, hint) {
    var i = el('input');
    i.type = 'text';
    i.autocomplete = 'off';
    i.maxLength = number ? 12 : 200;
    if (number) i.setAttribute('inputmode', 'decimal');
    if (hint) i.placeholder = hint;
    i.setAttribute('aria-label', label);
    i.addEventListener('keydown', function (e) { if (e.keyCode === 13) { e.preventDefault(); i.blur(); } });
    return i;
  }

  function labeled(label, node) { return el('div', '', [el('span', 'label', label), node]); }

  /** שורת כפתורי בחירה. אם מותר לא לבחור, לחיצה נוספת מבטלת. */
  function choice(options, optional) {
    var c = { index: -1, onChange: null };
    var buttons = options.map(function (o, i) {
      return btn(o, '', function () { c.select(optional && c.index === i ? -1 : i); if (c.onChange) c.onChange(); });
    });
    c.node = el('div', 'bar choice', buttons);
    c.select = function (i) {
      c.index = i;
      buttons.forEach(function (b, k) { b.className = k === i ? 'on' : ''; b.setAttribute('aria-pressed', String(k === i)); });
    };
    c.value = function () { return c.index < 0 ? '' : options[c.index]; };
    c.select(-1);
    return c;
  }

  // ---- חלונות ----

  var dialogNode = null, toastTimer = 0, settleTimer = 0;

  /** המסך התחלף: מתעלמים מנגיעות לרגע, אחרת נגיעה כפולה לוחצת על מה שהופיע מתחת לאצבע. */
  function settle() {
    clearTimeout(settleTimer);
    document.body.className = 'settling';
    settleTimer = setTimeout(function () { document.body.className = ''; }, 350);
  }

  function closeDialog() { if (dialogNode) { settle(); document.body.removeChild(dialogNode); dialogNode = null; } }

  /** main.run מחזיר false כדי להשאיר את החלון פתוח. */
  function dialog(o) {
    closeDialog();
    settle();
    var foot = el('div', 'bar foot', [
      o.main && btn(o.main.text, o.main.cls, function () { if (o.main.run() !== false && dialogNode === shade) closeDialog(); }),
      o.second && btn(o.second.text, '', function () { closeDialog(); if (o.second.run) o.second.run(); })
    ]);
    var box = el('div', 'dialog', [el('h2', '', o.title), o.text && el('p', '', o.text), o.extra && el('div', 'extra', [o.extra]), foot]);
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-label', o.title);
    box.tabIndex = -1;
    var shade = el('div', 'shade', [box]);
    dialogNode = shade;
    if (document.activeElement) document.activeElement.blur();
    document.body.appendChild(shade);
    (o.focus || box).focus();
    arm();
  }

  function message(title, text) { dialog({ title: title, text: text, main: { text: 'אישור', cls: 'black', run: function () {} } }); }

  function confirm(title, text, yes, onYes, no) {
    dialog({ title: title, text: text, main: { text: yes, cls: 't2', run: onYes }, second: { text: no } });
  }

  function pick(title, options, onPick) {
    dialog({
      title: title,
      extra: el('div', 'options', options.map(function (o) { return btn(o, '', function () { closeDialog(); onPick(o); }); })),
      second: { text: 'סגירה' }
    });
  }

  function toast(text) {
    var old = document.querySelector('.toast');
    if (old) old.parentNode.removeChild(old);
    clearTimeout(toastTimer);
    var t = el('div', 'toast', text);
    t.setAttribute('role', 'status');
    document.body.appendChild(t);
    toastTimer = setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 2500);
  }

  /** לוח חודש גדול, יום ראשון מימין. */
  function pickDate(current, noFuture, onPick) {
    if (clockWrong()) noFuture = false; // השעון בטאבלט טועה, אז גם "עתיד" יכול להיות נכון
    var now = new Date(), chosen = midnight(current), y = new Date(current).getFullYear(), m = new Date(current).getMonth();
    var name = el('div', 'month w3'), grid = el('div', 'near');
    var prev = btn('הקודם', 'w2', function () { move(-1); }), next = btn('הבא', 'w2', function () { move(1); });
    function move(by) { var d = new Date(y, m + by, 1); y = d.getFullYear(); m = d.getMonth(); draw(); }
    function draw() {
      name.textContent = MONTHS[m] + ' ' + y;
      next.disabled = noFuture && new Date(y, m + 1, 1) > now;
      clear(grid);
      grid.appendChild(el('div', 'bar cells', ['א', 'ב', 'ג', 'ד', 'ה', 'ו', 'ש'].map(function (w) { return el('span', '', w); })));
      var blank = new Date(y, m, 1).getDay(), count = new Date(y, m + 1, 0).getDate(), week = null;
      for (var i = 0; i < 42; i++) { // תמיד שש שורות, שהחלון לא יקפוץ
        if (i % 7 === 0) { week = el('div', 'bar cells'); grid.appendChild(week); }
        week.appendChild(cell(i - blank + 1, count));
      }
    }
    function cell(n, count) {
      if (n < 1 || n > count) { var e = btn('', 'blank', function () {}); e.disabled = true; return e; }
      var ms = new Date(y, m, n).getTime();
      var b = btn(String(n), ms === chosen ? 'on' : '', function () { closeDialog(); onPick(ms); });
      b.disabled = noFuture && ms > now.getTime();
      return b;
    }
    draw();
    dialog({ title: 'בחירת תאריך', extra: el('div', '', [el('div', 'bar', [prev, name, next]), grid]), second: { text: 'ביטול' } });
  }

  /** שעה ודקות בכפתורים גדולים: שתי נגיעות ואישור. */
  function pickTime(current, onPick) {
    var h = Math.floor(current / 60), m = current % 60, hours = [], minutes = [];
    var shown = el('div', 'clock');
    function draw() {
      shown.textContent = clock(h * 60 + m);
      hours.forEach(function (b, i) { b.className = i === h ? 'on' : ''; });
      minutes.forEach(function (b, i) { b.className = i * 5 === m ? 'on' : ''; });
    }
    function rows(list, count, per, text, tap) {
      var out = el('div'), row = null;
      for (var i = 0; i < count; i++) {
        if (i % per === 0) { row = el('div', 'bar cells'); out.appendChild(row); }
        list.push(make(i));
        row.appendChild(list[i]);
      }
      function make(i) { return btn(text(i), '', function () { tap(i); draw(); }); }
      return out;
    }
    var hourRows = rows(hours, 24, 6, String, function (i) { h = i; });
    var minuteRows = rows(minutes, 12, 6, function (i) { return two(i * 5); }, function (i) { m = i * 5; });
    draw();
    dialog({
      title: 'בחירת שעה',
      extra: el('div', '', [shown, el('span', 'label', 'שעה'), hourRows, el('span', 'label', 'דקות'), minuteRows,
        el('div', 'bar near', [
          btn('עוד דקה', '', function () { m = (m + 1) % 60; draw(); }),
          btn('פחות דקה', '', function () { m = (m + 59) % 60; draw(); })])]),
      main: { text: 'אישור', cls: 'head-c', run: function () { closeDialog(); onPick(h * 60 + m); } },
      second: { text: 'ביטול' }
    });
  }

  /** רשימה של עובדים או אתרים, עם כפתורי הוספה והסרה לידה. */
  function namePicker(kind) {
    var workers = kind === WORKERS, selected = '', isOther = false, p = {};
    var drop = btn('', 'pick w4', open);
    p.other = field(workers ? 'שם העובד' : '', false, 'שם העובד');
    p.other.className = 'near';
    p.node = el('div', '', [
      el('div', 'bar', [drop, btn('הוספה', 'head-c w2', ask), btn('הסרה', 'red w2', remove)]), p.other]);
    p.isOther = function () { return isOther; };
    p.value = function () { return isOther ? clean(p.other.value) : selected; };
    /** עובד שאינו ברשימה מוצג תחת "אחר". אתר שהוסר מהרשימה נשאר כפי שנרשם. */
    p.set = function (name) {
      isOther = workers && name !== '' && names(kind).indexOf(name) < 0;
      p.other.value = isOther ? name : '';
      selected = isOther ? '' : name;
      show();
    };
    p.setOther = function (text) { isOther = true; selected = ''; p.other.value = text; show(); };
    p.removed = function (k, name) { if (k === kind && selected === name) p.set(''); };

    function show() {
      p.other.hidden = !isOther;
      drop.textContent = (isOther ? OTHER : selected || (workers ? 'בחירת עובד' : NO_SITE)) + '  ▼';
    }
    function open() {
      var last = workers ? OTHER : NO_SITE;
      pick(workers ? 'בחירת עובד' : 'בחירת אתר', names(kind).filter(function (n) { return n !== last; }).concat(last), function (n) {
        if (n !== last) p.set(n);
        else if (workers) { p.setOther(''); p.other.focus(); }
        else p.set('');
      });
    }
    function ask() {
      var title = workers ? 'שם העובד החדש' : 'שם האתר החדש', input = field(title);
      dialog({
        title: title, extra: input, focus: input,
        main: {
          text: 'הוספה', cls: 'head-c', run: function () {
            var n = clean(input.value);
            if (!n) { input.focus(); return false; }
            if (names(kind).indexOf(n) >= 0) { p.set(n); return true; }
            put('names', { kind: kind, name: n }).then(function () { p.set(n); }, notSaved);
          }
        },
        second: { text: 'ביטול' }
      });
    }
    function remove() {
      var list = names(kind);
      if (!list.length) { message('הרשימה ריקה', 'אין שמות להסרה.'); return; }
      pick(workers ? 'איזה עובד להסיר?' : 'איזה אתר להסיר?', list, function (n) {
        confirm('להסיר את ' + isolate(n) + ' מהרשימה?', 'רישומים קיימים לא ישתנו.', 'הסרה', function () {
          var row = data.names.filter(function (x) { return x.kind === kind && x.name === n; })[0];
          if (row) del('names', row.id).then(function () { nameRemoved(kind, n); }, notSaved);
        }, 'ביטול');
      });
    }
    p.set('');
    return p;
  }

  /** תאריך ושעה. ברישומים מתמלא לעכשיו, ובמשימות אפשר להשאיר ריק. */
  function whenField(optional) {
    var w = { touched: false, hasTime: false, onChange: null }, ms = 0, hasDate = false;
    var date = btn('', 'w4', function () {
      pickDate(hasDate ? ms : Date.now(), !optional, function (day) {
        ms = setMinutes(day, w.hasTime ? minutesOf(ms) : 0);
        hasDate = w.touched = true;
        changed();
      });
    });
    var time = btn('', 'w2', function () {
      pickTime(minutesOf(w.hasTime ? ms : Date.now()), function (min) {
        ms = setMinutes(hasDate ? ms : Date.now(), min); // שעה בלי תאריך = היום
        hasDate = w.hasTime = w.touched = true;
        changed();
      });
    });
    w.node = el('div', 'bar', [date, time, optional && btn('ניקוי', 'w2', function () { w.clear(); })]);
    w.clear = function () { hasDate = w.hasTime = w.touched = false; show(); };
    w.set = function (v, withTime) { ms = v; hasDate = true; w.hasTime = withTime; show(); };
    /** 0 = לא נבחר יעד. יעד בלי שעה הוא סוף אותו יום. */
    w.value = function () { return !hasDate ? 0 : w.hasTime ? ms : midnight(ms, 1) - 1000; };
    function changed() { show(); if (w.onChange) w.onChange(); }
    function show() {
      date.textContent = hasDate ? dateText(ms) : 'תאריך';
      time.textContent = w.hasTime ? timeText(ms) : 'שעה';
    }
    if (optional) w.clear(); else w.set(Date.now(), true);
    return w;
  }

  // ---- טופס רישום ----

  function entryForm(type, old) {
    var f = { type: type, old: old, uid: uid() }, saving = false, start = -1, end = -1, yesterday = false, asOf = Date.now(), empty = '';
    var worker, mode, hours, what, amount, supplier, from, payment;
    var startButton, endButton, total, clockPart;
    var site = namePicker(SITES), when = whenField(false);
    var error = el('div', 'error'), said = el('div', 'total'), saveButton = btn('שמירה', 'w2 t' + type, save);
    error.setAttribute('role', 'alert');
    var parts = [el('h1', 'c' + type, (old ? 'עריכה: ' : '') + TYPE[type])];

    function add(label, node) { parts.push(labeled(label, node)); }

    if (type === HOURS) {
      worker = namePicker(WORKERS);
      mode = choice(['כניסה ויציאה', 'מספר שעות'], false);
      startButton = btn('', 'pick', function () { pickTime(start < 0 ? 7 * 60 : start, function (m) { error.textContent = ''; setClock(m, end); }); });
      endButton = btn('', 'pick', function () { pickTime(end < 0 ? 16 * 60 : end, function (m) { error.textContent = ''; setClock(start, m); }); });
      total = el('div', 'total');
      clockPart = el('div', 'near', [el('div', 'bar', [startButton, endButton]), total]);
      hours = field('מספר שעות', true, 'למשל 8 או 7.5');
      hours.className = 'near';
      when.onChange = function () { setClock(start, end); };
      hours.addEventListener('input', sayHours);
      mode.onChange = function () { modeChanged(); if (mode.index === 1) hours.focus(); };
      add('עובד', worker.node);
      add('שעות', el('div', '', [mode.node, clockPart, hours, said]));
      mode.select(0);
      modeChanged();
    } else {
      if (type === EXPENSE) add('מה קנית', what = field('מה קנית'));
      else add('ממי התקבל', from = field('ממי התקבל'));
      add('סכום בשקלים (אפשר להשלים אחר כך)', amount = field('סכום בשקלים', true));
      payment = choice(PAY, true);
      add('תשלום (לא חובה)', payment.node);
      if (type === EXPENSE) add('ספק (לא חובה)', supplier = field('ספק'));
    }
    add('אתר (לא חובה)', site.node);
    add('תאריך ושעת רישום', when.node);
    parts.push(error, el('div', 'bar below save', [saveButton, btn('ביטול', '', function () { f.close(); })]));
    f.node = el('div', 'page', parts);

    function modeChanged() { clockPart.hidden = mode.index !== 0; hours.hidden = said.hidden = mode.index !== 1; sayHours(); setClock(start, end); }

    /** 8.30 הוא 8 שעות ו-18 דקות, ולא שמונה וחצי. מראים את זה בזמן ההקלדה. */
    function sayHours() {
      var v = readHours(), min = Math.round(v * 60 / 100);
      said.textContent = v <= 0 || v > 2400 ? '' : 'כלומר ' + Math.floor(min / 60) + ' שעות ו-' + (min % 60) + ' דקות. לשמונה וחצי כותבים 8.5 או 8:30';
    }

    function readHours() {
      var m = /^(\d{1,2}):([0-5]\d)$/.exec(clean(hours.value));
      return m ? Math.round(Number(m[1]) * 100 + Number(m[2]) * 100 / 60) : hundredths(hours.value);
    }

    function setClock(s, e) {
      start = s;
      end = e;
      startButton.textContent = 'שעת כניסה: ' + (s < 0 ? '--:--' : clock(s));
      endButton.textContent = 'שעת יציאה: ' + (e < 0 ? '--:--' : clock(e));
      dated();
      total.textContent = s < 0 || e < 0 || s === e ? '' : 'סך הכול ' + duration(shift(s, e)) + (e < s ? ', יציאה למחרת' : '') +
        (yesterday ? '. השעה הזאת עוד לא הגיעה היום, אז הרישום הוא על אתמול.' : '') + clockChange(s, e);
    }

    /** בלילה שבו עוברים לשעון קיץ או חורף המשמרת קצרה או ארוכה בשעה ממה שהשעון מראה. */
    function clockChange(s, e) {
      var from = setMinutes(when.value(), s), to = setMinutes(e < s ? midnight(from, 1) : from, e), real = Math.round((to - from) / 60000);
      return real === shift(s, e) ? '' : '. בלילה הזה השעון זז, ובפועל עברו ' + duration(real) + '. אפשר לרשום את זה במספר שעות.';
    }

    /** רושמים עבודה שכבר נעשתה. שעת כניסה שעוד לא הגיעה היום היא של אתמול. */
    function dated() {
      if (old || when.touched) { yesterday = false; return; }
      if (!frozen()) asOf = Date.now();
      yesterday = type === HOURS && mode.index === 0 && start >= 0 && end >= 0 && start !== end && start > minutesOf(asOf);
      when.set(autoTime(), true);
    }

    function autoTime() { return yesterday ? setMinutes(midnight(asOf, -1), minutesOf(asOf)) : asOf; }

    function fail(text, input) {
      error.textContent = text;
      if (input) input.focus(); else if (error.scrollIntoView) error.scrollIntoView(false);
    }

    function save() {
      if (saving) return;
      error.textContent = '';
      var e = { type: type, value: null, start: -1, end: -1, site: site.value(), worker: '', what: '', payment: '', supplier: '', from: '' };
      if (type === HOURS) {
        e.worker = worker.value();
        if (!e.worker) return worker.isOther() ? fail('צריך לכתוב את שם העובד', worker.other) : fail('צריך לבחור עובד');
        if (mode.index === 0) {
          if (start < 0 || end < 0) return fail('צריך לבחור שעת כניסה ושעת יציאה');
          if (start === end) return fail('שעת הכניסה ושעת היציאה זהות');
          e.start = start;
          e.end = end;
          e.value = Math.round(shift(start, end) * 100 / 60);
        } else {
          e.value = readHours();
          if (e.value <= 0) return fail('צריך לכתוב מספר שעות, למשל 8 או 7.5', hours);
          if (e.value > 2400) return fail('אי אפשר לרשום יותר מ-24 שעות ברישום אחד', hours);
        }
      } else {
        e.payment = payment.value();
        if (type === EXPENSE) {
          e.what = clean(what.value);
          e.supplier = clean(supplier.value);
          if (!e.what) return fail('צריך לכתוב מה קנית', what);
        } else {
          e.from = clean(from.value);
          if (!e.from) return fail('צריך לכתוב ממי התקבל הכסף', from);
        }
        if (amount.value.trim()) {
          e.value = hundredths(amount.value.trim());
          if (e.value <= 0) return fail('הסכום לא תקין. אפשר לתקן, או למחוק ולהשלים אחר כך', amount);
        }
      }
      e.time = when.value(); // בדיוק מה שמוצג בטופס, גם אם חצות עבר הרגע
      e.uid = old && old.uid || f.uid;
      if (old) e.id = old.id;
      busy(true);
      put('entries', e, old).then(function () { saved(e); }, function (x) {
        busy(false);
        if (x && x.name === 'Changed') changedElsewhere(e); else notSaved(x);
      });
    }

    function slow() {
      if (saving && form === f) {
        dialog({
          title: 'השמירה מתעכבת', text: 'הרישום עוד לא נשמר. אפשר לטעון את הדף מחדש, ומה שמילאת יחזור.',
          main: { text: 'לטעון מחדש', cls: 'black', run: function () { saveDraft(); location.reload(); } }, second: { text: 'להמתין' }
        });
      }
    }

    function busy(on) { if (on) setTimeout(slow, 10000); saving = on; saveButton.textContent = on ? 'שומר…' : 'שמירה'; }

    /** הרישום השתנה או נמחק בלשונית אחרת בזמן שהטופס הזה היה פתוח. לא דורסים. */
    function changedElsewhere(e) {
      reload().then(function () {
        if (lost) return; // הכול נמחק, והחלון שמציע להחזיר כבר פתוח
        var now = byId(data.entries, old.id);
        dialog({
          title: now ? 'הרישום השתנה בינתיים' : 'הרישום נמחק בינתיים',
          text: 'זה קרה בלשונית אחרת, ולכן מה שמילאת כאן עוד לא נשמר.' + (now ? '\nעכשיו שמור: ' + entryTitle(now) + (now.value === null ? ', סכום חסר' : '') : ''),
          main: {
            text: now ? 'לפתוח את מה ששמור' : 'לסגור את הטופס', cls: 'black',
            run: function () { if (now) openForm(type, now); else closeForm(); }
          },
          second: { text: 'לשמור את שלי כרישום חדש', run: function () { delete e.id; e.uid = f.uid; put('entries', e).then(function () { saved(e); }, notSaved); } }
        });
      }, notSaved);
    }

    function state() {
      return {
        t: [hours, what, amount, supplier, from].map(function (i) { return i ? i.value : ''; }),
        site: site.value(), worker: worker ? worker.value() : '', other: !!worker && worker.isOther(),
        mode: mode ? mode.index : 0, start: start, end: end, pay: payment ? payment.index : -1
      };
    }
    /** asOf: מתי מילאו. מהרגע שהתחילו למלא (ובמשמרת, שיש כניסה ויציאה), התאריך עומד במקום. אחרת טופס שנשאר פתוח עד מחר היה עובר ליום הלא נכון. */
    function started() { return JSON.stringify(state()) !== empty; }
    function frozen() { return started() && !(type === HOURS && mode.index === 0 && (start < 0 || end < 0)); }
    f.draft = function () {
      var d = state();
      d.uid = f.uid;
      d.when = when.touched || old ? when.value() : 0;
      d.at = !old && frozen() ? asOf : 0;
      return d;
    };
    f.same = function (d) { var mine = f.draft(); mine.uid = d.uid; return JSON.stringify(mine) === JSON.stringify(d); };
    f.restore = function (d) {
      f.uid = d.uid || f.uid;
      if (d.at) asOf = d.at;
      [hours, what, amount, supplier, from].forEach(function (i, k) { if (i) i.value = d.t[k]; });
      site.set(d.site);
      if (worker) {
        if (d.other) worker.setOther(d.worker); else worker.set(d.worker);
        mode.select(d.mode);
        start = d.start;
        end = d.end;
        modeChanged();
      }
      if (payment) payment.select(d.pay);
      if (d.when) { when.set(d.when, true); when.touched = true; }
      if (worker) setClock(start, end); else dated();
    };
    f.close = function () {
      if (saving) return;
      if (JSON.stringify(f.draft()) === initial) closeForm();
      else confirm('לצאת בלי לשמור?', 'מה שמילאת בטופס יימחק.', 'יציאה', closeForm, 'חזרה לטופס');
    };
    f.tick = dated;
    f.nameRemoved = function (kind, name) {
      if (old) return; // בעריכה נשאר מה שנרשם במקור
      site.removed(kind, name);
      if (worker) worker.removed(kind, name);
    };

    if (old) {
      site.set(old.site);
      when.set(old.time, true);
      if (type === HOURS) {
        worker.set(old.worker);
        if (old.start >= 0) setClock(old.start, old.end);
        else { mode.select(1); modeChanged(); hours.value = plain(old.value); }
      } else {
        payment.select(PAY.indexOf(old.payment));
        amount.value = old.value === null ? '' : plain(old.value);
        if (type === EXPENSE) { what.value = old.what; supplier.value = old.supplier; } else from.value = old.from;
      }
    } else {
      var last = lastOf(type);
      if (last && names(SITES).indexOf(last.site) >= 0) site.set(last.site);
      if (last && payment) payment.select(PAY.indexOf(last.payment));
    }
    empty = JSON.stringify(state());
    var initial = JSON.stringify(f.draft());
    return f;
  }

  // ---- משימות וקניות ----

  function itemsPage(kind) {
    var task = kind === TASK, p = {}, shownLate = '', adding = false, moved = 0;
    p.text = field(task ? 'משימה' : 'פריט');
    p.qty = field('כמות');
    var site = namePicker(SITES), due = whenField(true), id = uid(), error = el('div', 'error'), list = el('div', 'below');
    var first = labeled(task ? 'משימה' : 'פריט', p.text), qtyBox = labeled('כמות (לא חובה)', p.qty);
    first.className = 'w3';
    qtyBox.className = 'w2';
    p.node = el('div', 'page', [
      el('div', 'bar', [first, !task && qtyBox]),
      labeled('אתר (לא חובה)', site.node),
      task && labeled('תאריך ושעת יעד (לא חובה)', due.node),
      error,
      el('div', 'bar below save', [btn(task ? 'הוספת משימה' : 'הוספת פריט', 'head-c', add)]),
      list]);

    function add() {
      if (adding) return;
      var i = { kind: kind, text: clean(p.text.value), qty: clean(p.qty.value), site: site.value(), due: due.value(), dueHasTime: due.hasTime, done: false, uid: id };
      error.textContent = i.text ? '' : task ? 'צריך לכתוב את המשימה' : 'צריך לכתוב את הפריט';
      if (!i.text) { p.text.focus(); return; }
      adding = true;
      put('items', i).then(function () {
        adding = false;
        id = uid();
        p.text.value = p.qty.value = '';
        site.set('');
        due.clear();
        if (document.activeElement) document.activeElement.blur();
        p.refresh();
      }, function (x) { adding = false; notSaved(x); });
    }

    function lateIds() { return items(kind).filter(overdue).map(function (i) { return i.id; }).join(); }

    function row(i) {
      var late = overdue(i), word = task ? 'בוצע' : 'נקנה', d = [];
      if (i.site) d.push('אתר: ' + isolate(i.site));
      if (i.due) d.push('יעד: ' + dateText(i.due) + (i.dueHasTime ? ' ' + timeText(i.due) : ''));
      return el('div', 'row ' + (i.done ? 'done' : late ? 'late' : task ? 'task' : 'shop'), [
        btn((i.done ? '✓ ' : '') + word, 'check ' + (i.done ? 't3' : 'green'), function () {
          if (Math.abs(Date.now() - moved) < 350) return; // השורה זזה, ונגיעה כפולה הייתה מסמנת את הבאה אחריה
          var copy = JSON.parse(JSON.stringify(i));
          copy.done = !i.done;
          put('items', copy, i).then(function () { moved = Date.now(); p.refresh(); }, itemFailed);
        }),
        el('div', 'texts', [
          el('div', 'main', isolate(i.text) + (i.qty ? ', כמות: ' + isolate(i.qty) : '')),
          d.length > 0 && el('div', '', d.join(', ')),
          late && el('div', 'latemark', 'היעד עבר')]),
        btn('מחיקה', 'red', function () {
          confirm(task ? 'למחוק את המשימה?' : 'למחוק את הפריט?', isolate(i.text) + '\nאי אפשר לשחזר אחרי מחיקה.', 'מחיקה',
            function () { del('items', i.id).then(p.refresh, notSaved); }, 'ביטול');
        })]);
    }

    p.refresh = function () {
      shownLate = lateIds();
      clear(list);
      items(kind).forEach(function (i) { list.appendChild(row(i)); });
      if (!list.firstChild) list.appendChild(el('div', '', task ? 'אין משימות.' : 'הרשימה ריקה.'));
    };
    /** מסמן משימה שהיעד שלה עבר בזמן שהדף פתוח. */
    p.tick = function () { if (lateIds() !== shownLate) p.refresh(); };
    p.removed = site.removed;
    p.draft = function () { return { text: p.text.value, qty: p.qty.value, site: site.value(), due: due.value(), time: due.hasTime, uid: id }; };
    p.restore = function (d) {
      if (data.items.some(function (i) { return d.uid && i.uid === d.uid; })) return; // כבר נשמר לפני שהדף נסגר
      id = d.uid || id;
      p.text.value = d.text;
      p.qty.value = d.qty;
      site.set(d.site);
      if (d.due) due.set(d.due, d.time);
    };
    p.refresh();
    return p;
  }

  // ---- רשימת הרישומים ----

  var day = 0, allDays = false, limit = PAGE, shownToday = 0; // day=0: היום, ומתחלף לבד בחצות
  var sharing = false, records = {}, offlineText = '', cached = null, tries = 0, rest = 0;

  function dayStart() { return midnight(day || Date.now()); }

  function buildRecords() {
    var r = records;
    r.day = btn('', 'w4', function () { pickDate(dayStart(), true, function (d) { allDays = false; day = d; limit = PAGE; refresh(); }); });
    r.next = btn('הבא', 'w2', function () { move(1); });
    r.today = btn('היום', 'w2', function () { allDays = false; day = 0; refresh(); });
    r.all = btn('כל הימים', 'w3', function () { allDays = !allDays; limit = PAGE; refresh(); });
    r.list = el('div');
    r.clock = el('div', 'error');
    r.copy = el('p', 'note');
    r.offline = el('p', 'note');
    r.node = el('div', 'page', [
      el('div', 'bar big', [HOURS, EXPENSE, INCOME].map(function (t) { return btn(TYPE[t], 't' + t, function () { openForm(t, null); }); })),
      el('div', 'bar below filter', [btn('הקודם', 'w2', function () { move(-1); }), r.day, r.next, r.today, r.all]),
      el('div', 'bar near export', [
        btn('ייצוא כל הרישומים ושיתוף', 'black w4', function () { exportAll(true); }),
        btn('שמירה בטאבלט', 'w2', function () { exportAll(false); })]),
      r.copy, r.clock, r.list, r.offline]);
  }

  function move(by) {
    day = allDays ? dayStart() : midnight(dayStart(), by);
    allDays = false;
    limit = PAGE;
    refresh();
  }

  function refresh() {
    var r = records, today = midnight(Date.now());
    shownToday = today;
    if (day && dayStart() === today) day = 0;
    var from = dayStart(), to = midnight(from, 1);
    var shown = newestFirst().filter(function (e) { return allDays || (e.time >= from && e.time < to); });
    r.day.textContent = allDays ? 'בחירת יום' : dateText(from);
    r.next.disabled = allDays || (from >= today && !clockWrong());
    r.clock.textContent = clockNote();
    r.today.className = 'w2' + (!allDays && !day ? ' on' : '');
    r.all.className = 'w3' + (allDays ? ' on' : '');
    clear(r.list);
    if (!shown.length) r.list.appendChild(el('p', 'empty', allDays ? 'עדיין אין רישומים.' : 'אין רישומים ביום הזה.'));
    shown.slice(0, limit).forEach(function (e) { r.list.appendChild(entryRow(e)); });
    if (shown.length > limit) {
      r.list.appendChild(el('div', 'bar near', [btn('הצגת עוד רישומים', '', function () { limit += PAGE; refresh(); })]));
    }
    r.copy.textContent = 'הרישומים נשמרים רק במכשיר הזה, ומחיקת נתוני הדפדפן מוחקת אותם. כדאי לייצא בסוף כל יום. ' + lastCopy();
    r.offline.textContent = offlineText;
  }

  function showAll() { refresh(); tasks.refresh(); shopping.refresh(); }

  function lastCopy() {
    var last = meta('export');
    if (!last) return 'עוד לא נשמר עותק.';
    return 'ייצוא אחרון: ' + dateText(last.time) + ' ' + timeText(last.time) + (last.sum === checksum() ? '.' : ', ומאז היו שינויים.');
  }

  function checksum() {
    var text = csv(newestFirst().reverse()), h = 0;
    for (var i = 0; i < text.length; i++) h = (h * 31 + text.charCodeAt(i)) | 0;
    return h;
  }

  function entryRow(e) {
    var details = entryDetails(e);
    return el('div', 'row e' + e.type, [
      el('div', 'texts', [
        el('div', 'kind', TYPE[e.type] + ', ' + (allDays ? dateText(e.time) + ' ' : '') + timeText(e.time)),
        el('div', 'main', entryTitle(e)),
        e.value === null && el('div', 'missing', 'סכום חסר'),
        details !== '' && el('div', '', details)]),
      btn('עריכה', '', function () { openForm(e.type, e); }),
      btn('מחיקה', 'red', function () {
        confirm('למחוק את הרישום?', entryTitle(e) + '\nאי אפשר לשחזר אחרי מחיקה.', 'מחיקה',
          function () { del('entries', e.id).then(refresh, notSaved); }, 'ביטול');
      })]);
  }

  // ---- ייצוא ----

  /** טקסט שמתחיל בתו כזה היה נקרא באקסל כנוסחה. גרש בתחילתו מונע את זה. */
  function csvText(s) {
    s = s.replace(/;/g, ','); // אקסל שמפריד בנקודה-פסיק היה שובר כאן עמודה
    return /^[\s\u200B-\u200F\u202A-\u202E\u2060-\u2069\uFEFF"']*[=+\-@\uFF1D\uFF0B\uFF0D\uFF20]/.test(s) ? "'" + s : s;
  }

  /** שעות מדויקות (8:20 = 8.3333), כדי שסכום של עמודה שלמה באקסל ייצא נכון. */
  function csvHours(e) { return e.start < 0 ? fixed2(e.value) : String(Number((shift(e.start, e.end) / 60).toFixed(4))); }

  function csvRow(cells) {
    return cells.map(function (c) {
      c = c.replace(/[\r\n\t]+/g, ' ');
      return /[",;]/.test(c) ? '"' + c.replace(/"/g, '""') + '"' : c;
    }).join(',') + '\r\n';
  }

  /** UTF-8 עם BOM, כדי שאקסל יציג עברית נכון. */
  function csv(list) {
    return '\uFEFF' + csvRow(['תאריך', 'שעת רישום', 'סוג', 'אתר', 'עובד', 'כניסה', 'יציאה', 'שעות', 'מה נקנה', 'ספק',
      'סכום הוצאה', 'התקבל מ', 'סכום שהתקבל', 'תשלום']) + list.map(function (e) {
      var v = e.value === null ? 'סכום חסר' : fixed2(e.value);
      return csvRow([isoDay(e.time), timeText(e.time), TYPE[e.type], csvText(e.site), csvText(e.worker),
        e.start < 0 ? '' : clock(e.start), e.end < 0 ? '' : clock(e.end), e.type === HOURS ? csvHours(e) : '',
        csvText(e.what), csvText(e.supplier), e.type === EXPENSE ? v : '', csvText(e.from), e.type === INCOME ? v : '', e.payment]);
    }).join('');
  }

  function exportAll(share) {
    if (share && sharing) return;
    var list = newestFirst().reverse();
    if (!list.length) { message('אין מה לייצא', 'עדיין אין רישומים במכשיר.'); return; }
    var now = Date.now(), text = csv(list), sum = checksum(), type = 'text/csv';
    var name = 'רישום שטח ' + isoDay(now) + ' ' + timeText(now).replace(':', '-') + '.csv', file = null;
    try { file = new File([text], name, { type: type }); } catch (e) { /* דפדפן ישן, בלי שיתוף קבצים */ }

    function done() {
      put('meta', { key: 'export', time: now, sum: sum }).then(refresh, function () { /* רק שורת המידע לא תתעדכן */ });
    }
    function save(title, more) {
      var url = URL.createObjectURL(new Blob([text], { type: type })), a = el('a');
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 60000);
      dialog({ // נרשם כייצוא רק כשאומרים שהקובץ הגיע
        title: title, text: 'כדאי לבדוק שהוא בתיקיית ההורדות, בשם:\n' + isolate(name) + more,
        main: { text: 'הקובץ שם', cls: 'black', run: done },
        second: { text: 'הוא לא שם, להעתיק כטקסט', run: function () { copyText(list); } }
      });
    }

    var canShare = false;
    try { canShare = !!(share && file && navigator.share && navigator.canShare && navigator.canShare({ files: [file] })); } catch (e) { /* לא נתמך */ }
    if (canShare) {
      sharing = true;
      navigator.share({ files: [file] }).then(function () {
        sharing = false; // אנדרואיד מודיע רק שנבחרה אפליקציה, לא שהקובץ נשלח
        dialog({ title: 'הקובץ נשלח?', main: { text: 'כן, נשלח', cls: 'black', run: done }, second: { text: 'לא' } });
      }, function (e) {
        sharing = false;
        if (!e || e.name !== 'AbortError') save('השיתוף לא נפתח, אז הקובץ ירד לטאבלט', '\nאפשר לצרף אותו משם בוואטסאפ.');
      });
    } else if (share) save('הדפדפן הזה לא משתף קבצים, אז הקובץ ירד לטאבלט', '\nאפשר לצרף אותו משם בוואטסאפ.');
    else save('הקובץ ירד לטאבלט', '');
  }

  /** מוצא אחרון, לדפדפן שלא משתף ולא מוריד: אותם רישומים כטקסט להדבקה. */
  function copyText(list) {
    var box = el('textarea', 'copybox');
    box.value = list.map(function (e) {
      return dateText(e.time) + ' ' + timeText(e.time) + ' | ' + TYPE[e.type] + ' | ' + entryTitle(e) + (e.value === null ? ' (סכום חסר)' : '') +
        (entryDetails(e) ? ' | ' + entryDetails(e) : '');
    }).join('\n').replace(/[\u2068\u2069]/g, '');
    document.body.appendChild(box);
    box.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { /* ok נשאר false */ }
    document.body.removeChild(box);
    if (ok) message('הרישומים הועתקו', 'עכשיו פותחים וואטסאפ, לוחצים לחיצה ארוכה בשורת הכתיבה ומדביקים.');
    else message('ההעתקה לא הצליחה', 'הדפדפן הזה לא מאפשר להעתיק. הרישומים עצמם שמורים.');
  }

  // ---- לשוניות, כפתור "חזרה" וטיוטה ----

  var app = document.getElementById('app'), content, tabs, tab = 0, form = null, tasks, shopping;
  var armed = !!(history.state && history.state.fieldlog);

  function selectTab(index) {
    tab = index;
    tabs.forEach(function (b, i) { b.className = i === index ? 'on' : ''; b.setAttribute('aria-pressed', String(i === index)); });
    var node = index === 1 ? tasks.node : index === 2 ? shopping.node : form ? form.node : records.node;
    if (index === 1) tasks.refresh();
    if (content.firstChild !== node) { settle(); clear(content); content.appendChild(node); content.scrollTop = 0; }
    arm();
  }

  function openForm(type, old) { form = entryForm(type, old); selectTab(0); }

  function closeForm() { form = null; selectTab(0); refresh(); }

  function saved(e) {
    closeDialog();
    if (!allDays && midnight(e.time) !== dayStart()) day = e.time; // שהרישום יופיע מיד ברשימה
    closeForm();
    saveDraft();
    toast('נשמר');
    keep();
  }

  /** בקשה מהדפדפן לא לפנות את הרישומים כשנגמר המקום. בכרום אין על זה שאלה למשתמש. */
  function keep() {
    try { if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(function () {}); } catch (e) { /* לא נתמך */ }
  }

  function nameRemoved(kind, name) {
    if (form) form.nameRemoved(kind, name);
    tasks.removed(kind, name);
    shopping.removed(kind, name);
  }

  function backable() { return !!dialogNode || tab !== 0 || !!form; }

  /** כפתור "חזרה" סוגר חלון או טופס במקום לצאת מהדף. */
  function arm() { if (!armed && backable() && !PREVIEW) { history.pushState({ fieldlog: 1 }, ''); armed = true; } }

  window.addEventListener('popstate', function () {
    armed = false;
    if (!backable()) { history.back(); return; }
    if (dialogNode) closeDialog();
    else if (tab !== 0) selectTab(0);
    else form.close();
    arm();
  });

  function saveDraft() {
    try {
      sessionStorage.setItem('fieldlog.draft', JSON.stringify({
        tab: tab, task: tasks.draft(), shop: shopping.draft(),
        form: form && { type: form.type, old: form.old, d: form.draft() }
      }));
    } catch (e) { /* הטיוטה היא רק נוחות */ }
  }

  /** old הוא הרישום כפי שהיה בתחילת העריכה, ולכן שינוי מלשונית אחרת עדיין יתגלה בשמירה. */
  function restoreForm(type, old, d) {
    var now = old && byId(data.entries, old.id);
    if (old && !now) { toast('הרישום שערכת נמחק בינתיים'); return; }
    if (old ? entryForm(type, now).same(d) : data.entries.some(function (e) { return d.uid && e.uid === d.uid; })) return; // הספיק להישמר
    form = entryForm(type, old);
    form.restore(d);
    toast('שוחזר טופס שעוד לא נשמר');
  }

  function restoreDraft() {
    var s = null;
    try { s = JSON.parse(sessionStorage.getItem('fieldlog.draft')); } catch (e) { /* אין טיוטה */ }
    if (!s) return;
    tasks.restore(s.task);
    shopping.restore(s.shop);
    if (s.form) restoreForm(TYPE[s.form.type] ? s.form.type : EXPENSE, s.form.old, s.form.d);
    tab = s.tab === 1 || s.tab === 2 ? s.tab : 0;
  }

  function tick() {
    if (lost && !dialogNode) askRestore();
    tasks.tick();
    if (form) form.tick();
    if (midnight(Date.now()) !== shownToday) refresh();
    if (cached === false && --rest <= 0) prepare();
  }

  function start() {
    clear(app);
    tabs = ['רישום', 'משימות', 'קניות'].map(function (t, i) { return btn(t, '', function () { selectTab(i); }); });
    content = el('div', 'content');
    app.appendChild(el('div', 'head bar', tabs));
    app.appendChild(content);
    buildRecords();
    tasks = itemsPage(TASK);
    shopping = itemsPage(SHOP);
    try { restoreDraft(); } catch (e) { form = null; tab = 0; saveDraft(); } // טיוטה מגרסה אחרת של הדף
    refresh();
    selectTab(tab);
    keep();
    setInterval(tick, 15000);
    window.addEventListener('pagehide', saveDraft);
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) { saveDraft(); return; }
      sharing = false; // יש מכשירים שלא מודיעים שחלון השיתוף נסגר
      // אולי הדף פתוח פעמיים, או שעבר זמן: קוראים שוב מהמכשיר
      reload().then(function () { showAll(); tick(); }, function () { /* נשאר מה שמוצג */ });
    });
  }

  function show(t) { offlineText = t; records.offline.textContent = t; }

  function checkCache() {
    Promise.all([navigator.serviceWorker.getRegistration(), caches.match('./'), caches.match('app.js'), caches.match('style.css')]).then(function (x) {
      cached = !!(x[0] && x[0].active && x[1] && x[2] && x[3]);
      show(cached ? '✓ הדף שמור במכשיר ונפתח גם בלי אינטרנט.' :
        tries < 6 ? 'הדף עוד לא מוכן לעבודה בלי אינטרנט. צריך להשאיר אותו פתוח עם חיבור עד שהשורה הזאת תתחלף.' :
          'הדף עוד לא מוכן לעבודה בלי אינטרנט, וההכנה לא מצליחה ברשת הזאת. כדאי לפתוח אותו פעם אחת ברשת אחרת.');
    }, function () { cached = false; });
  }

  /** אם החיבור נקטע באמצע ההכנה, tick מנסה שוב, כל פעם אחרי המתנה ארוכה יותר (עד 10 דקות). */
  function prepare() {
    rest = Math.min(Math.pow(2, tries++), 40);
    navigator.serviceWorker.register('sw.js').then(function (reg) {
      var sw = reg.installing || reg.waiting;
      if (sw) sw.addEventListener('statechange', checkCache);
      else if (reg.active) reg.active.postMessage('refill'); // המטמון נוקה בידי דף אחר באתר
      checkCache();
    }, checkCache);
  }

  function offline() {
    if (PREVIEW) return;
    if (!('serviceWorker' in navigator && window.caches)) {
      show('הדפדפן הזה לא שומר את הדף במכשיר, ולכן צריך אינטרנט כדי לפתוח אותו.');
      return;
    }
    cached = false;
    prepare();
    window.addEventListener('online', function () { if (!cached) { tries = 0; prepare(); } });
  }

  window.addEventListener('beforeinstallprompt', function (e) { e.preventDefault(); }); // בלי הצעות התקנה באמצע העבודה

  function failed(e) {
    var text = app.querySelector('.loading');
    text.textContent = e && e.name === 'VersionError' ? 'במכשיר יש כבר גרסה חדשה יותר של הדף. צריך חיבור לאינטרנט ולטעון אותו מחדש. הרישומים שמורים.' :
      'לא הצלחתי לפתוח את הרישומים השמורים במכשיר. כדאי לנסות שוב. אם הדף נפתח בחלון פרטי (גלישה בסתר), צריך לפתוח אותו בחלון רגיל.';
    app.appendChild(btn('ניסיון נוסף', 'head-c retry', function () { location.reload(); }));
  }

  store.onlost = function () { reload().then(showAll, function () { /* ננסה שוב בפעולה הבאה */ }); };
  function again() { return new Promise(function (r) { setTimeout(r, 1000); }).then(reload); }
  reload().then(null, again).then(function () { start(); offline(); }, failed);
})();
