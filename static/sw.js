self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('fetch', e => { /* 视频走网络直取，不缓存进 Service Worker */ });
