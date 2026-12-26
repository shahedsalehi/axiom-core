// Axiom Research Desk - conservative service worker
// Caches only the app shell; never caches /api or Vite dev internals.
// Version bump this string to invalidate old caches.
const CACHE_NAME = 'axiom-shell-v1';

// Only precache stable shell assets (no hashed JS/CSS — stale in dev).
const PRECACHE_URLS = [
  '/',
  '/manifest.webmanifest',
  '/icons/icon-192.png',
  '/icons/icon-512.png'
];

// Install: precache shell and take over quickly.
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting())
  );
});

// Activate: delete any old axiom-shell caches.
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.map((key) => {
          if (key !== CACHE_NAME && key.startsWith('axiom-shell-')) {
            return caches.delete(key);
          }
          return undefined;
        })
      )
    ).then(() => self.clients.claim())
  );
});

// Fetch: conservative strategy — never touch /api, skip Vite internals.
self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);

  // Never intercept API calls — always go to network.
  if (url.pathname.startsWith('/api')) {
    return;
  }

  // Skip Vite dev internals — transformed and unhashed.
  if (url.pathname.includes('/node_modules/.vite') || url.pathname.includes('.vite/')) {
    return;
  }

  // Only handle same-origin GETs.
  if (request.method !== 'GET' || url.origin !== self.location.origin) {
    return;
  }

  // Navigation requests: network-first, fall back to cached shell.
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(() => caches.match('/'))
    );
    return;
  }

  // Other same-origin GETs: network-first, cache successful responses
  // as a fallback copy (stale-while-revalidate style).
  event.respondWith(
    fetch(request)
      .then((response) => {
        // Only cache successful (2xx) responses.
        if (response && response.ok) {
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
        }
        return response;
      })
      .catch(() => caches.match(request))
  );
});
