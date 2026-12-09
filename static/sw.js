self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('fetch', e => { /* 视频走网络直取，不缓存进 Service Worker */ });
self.addEventListener('push', e => {
  var data = {};
  try { data = e.data ? e.data.json() : {}; } catch (err) {}
  var count = data.count || 0;
  var badge = Promise.resolve();
  if ('setAppBadge' in navigator) {
    try {
      badge = (count > 0 ? navigator.setAppBadge(count) : navigator.clearAppBadge()).catch(function () {});
    } catch (err) { badge = Promise.resolve(); }
  }
  var note = self.registration.showNotification(data.title || '新视频', {
    body: data.body || '',
    icon: 'static/icon-192.png',
    data: { url: data.url || '/' }
  });
  e.waitUntil(Promise.all([badge, note]));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
    var target = new URL(url, self.location.origin).pathname;
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (new URL(c.url).pathname === target && 'focus' in c) return c.focus();
    }
    if (self.clients.openWindow) return self.clients.openWindow(url);
  }));
});
