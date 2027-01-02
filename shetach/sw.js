/* רישום שטח: פותח את הדף גם בלי אינטרנט. מטפל רק בתיקייה הזאת, ולא נוגע בשאר אורביט.
   V נגזר מתוכן הקבצים. אחרי כל שינוי בהם מעדכנים אותו (הבדיקה shetach.test.ts אומרת לאיזה ערך). */
var V = 'shetach-f072afd0';
/* אותו סדר כמו בבדיקה: V הוא הגיבוב של ארבעת אלה בדיוק */
var CORE = ['./', 'app.js', 'style.css', 'manifest.webmanifest'];
var ICONS = ['icon-192.png', 'icon-512.png'];

/* ?v= כדי לא לקבל עותק ישן ששמור בדרך אצל GitHub */
function get(url) {
  return fetch(new Request(url + '?v=' + V, { cache: 'reload' })).then(function (r) {
    if (!r.ok || r.redirected) throw new Error(url + ' ' + r.status);
    return r;
  });
}
function fnv(t) {
  for (var h = 0x811c9dc5, i = 0; i < t.length; i++) h = Math.imul(h ^ t.charCodeAt(i), 0x01000193);
  return ('0000000' + (h >>> 0).toString(16)).slice(-8);
}
/* הכול או כלום: דף חסימה של סינון, עותק ישן בדרך או ערבוב גרסאות לא נכנסים למטמון. האייקונים הם רק תוספת */
function fill() {
  return Promise.all(CORE.map(get)).then(function (rs) {
    return Promise.all(rs.map(function (r) { return r.clone().text(); })).then(function (texts) {
      if ('shetach-' + fnv(texts.join('')) !== V) throw new Error('not the files of ' + V);
      return caches.open(V).then(function (c) {
        return Promise.all(CORE.map(function (u, i) { return c.put(u, rs[i]); })
          .concat(ICONS.map(function (u) { return get(u).then(function (r) { if (/^image\//.test(r.headers.get('Content-Type'))) return c.put(u, r); }).catch(function () { /* בלי אייקון אפשר */ }); })));
      });
    });
  });
}
self.addEventListener('install', function (e) { e.waitUntil(fill().then(function () { return self.skipWaiting(); })); });
self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k.indexOf('shetach-') === 0 && k !== V; })
      .map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

/* אם דף אחר באתר ניקה את המטמון, ממלאים אותו שוב בפתיחה הבאה עם אינטרנט */
var filling = null;
function refill() {
  if (!filling) filling = check().then(function () { filling = null; });
  return filling;
}
function check() {
  return caches.open(V).then(function (c) {
    return Promise.all(CORE.map(function (u) { return c.match(u); }));
  }).then(function (hits) { if (!hits.every(Boolean)) return fill(); }).catch(function () { /* ננסה בפתיחה הבאה */ });
}
self.addEventListener('message', function (e) { e.waitUntil(refill()); });

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET' || req.url.indexOf(self.registration.scope) !== 0) return;
  var page = req.mode === 'navigate';
  if (page) e.waitUntil(refill());
  e.respondWith(caches.open(V).then(function (c) {
    return c.match(page ? './' : req, { ignoreSearch: true });
  }).then(function (hit) { return hit || fetch(req); }));
});
