// Minimal service worker: cache the app shell so the PWA starts offline-capable.
// API calls always go to the network; inventory data is never served stale.
const CACHE = "partsbin-shell-v15";
const SHELL = ["/", "/static/style.css", "/static/app.js", "/static/supvan.js", "/manifest.webmanifest", "/static/icons/icon.svg"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) return;
  // Network first, cache as fallback, so updates show up immediately when online.
  e.respondWith(
    fetch(e.request, { cache: "no-cache" }) // always revalidate, never a heuristically cached app.js
      .then((res) => {
        const copy = res.clone();
        if (res.ok && SHELL.includes(url.pathname)) caches.open(CACHE).then((c) => c.put(e.request, copy));
        return res;
      })
      .catch(() => caches.match(e.request).then((r) => r || caches.match("/")))
  );
});
