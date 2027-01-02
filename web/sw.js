/**
 * AETHERGUARD / Worldwide AI Ecosystem Radar - Offline Service Worker
 * Provides offline caching, App Shell resiliency, and background fetch support.
 */

const CACHE_NAME = 'aetherguard-pwa-v11';
const API_CACHE_NAME = 'aetherguard-api-v1';
const MAX_API_CACHE_ENTRIES = 50;
const PRECACHE_ASSETS = [
  '/',
  '/index.html',
  '/gazette',
  '/reels',
  '/reels.html',
  '/js/reels.js',
  '/trust',
  '/trust.html',
  '/js/trust.js',
  '/js/vendor/tailwindcss.js',
  '/js/vendor/lucide.min.js',
  '/privacy',
  '/terms',
  '/manifest.json',
  '/favicon.ico',
  '/icon.svg',
  '/apple-touch-icon.png'
];

// Install: Pre-cache App Shell assets resiliently (a single 404 won't abort the rest)
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => {
      return Promise.allSettled(
        PRECACHE_ASSETS.map((url) =>
          cache.add(url).catch((err) => {
            console.warn('[SW] Precache skip:', url, err);
          })
        )
      );
    }).then(() => {
      return self.skipWaiting();
    }).catch((err) => {
      console.warn('[SW] Precache notice:', err);
    })
  );
});

async function trimCache(cacheName, maxEntries) {
  try {
    const cache = await caches.open(cacheName);
    const keys = await cache.keys();
    if (keys.length > maxEntries) {
      await Promise.all(
        keys.slice(0, keys.length - maxEntries).map((key) => cache.delete(key))
      );
    }
  } catch (_) {}
}

// Activate: Purge old cache versions
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((cacheNames) => {
      return Promise.all(
        cacheNames
          .filter((name) => name !== CACHE_NAME && name !== API_CACHE_NAME)
          .map((name) => caches.delete(name))
      );
    }).then(() => {
      return self.clients.claim();
    })
  );
});

// Fetch: Strategy dispatch (Network-first for API, Stale-while-revalidate for static)
self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // Skip non-GET requests or WebSocket connections
  if (request.method !== 'GET' || url.protocol.startsWith('ws')) {
    return;
  }

  // Authenticated operator trust APIs: always network-only (never store in CacheStorage)
  if (url.pathname.startsWith('/api/trust/')) {
    return;
  }

  // API Requests: Network-first with cache fallback
  if (url.pathname.startsWith('/api/')) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          // Clone and cache successful API responses (bounded LRU-style cap)
          if (response && response.status === 200) {
            const clone = response.clone();
            caches.open(API_CACHE_NAME).then((cache) => {
              return cache.put(request, clone).then(() => trimCache(API_CACHE_NAME, MAX_API_CACHE_ENTRIES));
            }).catch(() => {});
          }
          return response;
        })
        .catch(async () => {
          const cached = await caches.match(request, { cacheName: API_CACHE_NAME });
          if (cached) {
            return cached;
          }
          return new Response(
            JSON.stringify({
              error: 'Offline mode active. Using local cached intelligence.',
              offline: true,
              timestamp: new Date().toISOString()
            }),
            {
              headers: { 'Content-Type': 'application/json' },
              status: 503
            }
          );
        })
    );
    return;
  }

  // HTML documents & Reels controller: Network-First so mobile devices get immediate UI updates
  const isHtmlOrReelsAsset =
    request.mode === 'navigate' ||
    request.destination === 'document' ||
    url.pathname === '/reels' ||
    url.pathname === '/reels/' ||
    url.pathname === '/trust' ||
    url.pathname === '/trust/' ||
    url.pathname.endsWith('.html') ||
    url.pathname === '/js/reels.js' ||
    url.pathname === '/js/trust.js';

  if (isHtmlOrReelsAsset) {
    event.respondWith(
      new Promise((resolve) => {
        let settled = false;
        const timer = setTimeout(async () => {
          if (!settled) {
            settled = true;
            const cached = await caches.match(request, { cacheName: CACHE_NAME, ignoreSearch: true });
            if (cached) {
              resolve(cached);
              return;
            }
            if (request.mode === 'navigate' || request.destination === 'document') {
              const fallback = await caches.match('/', { cacheName: CACHE_NAME });
              resolve(fallback || (await caches.match('/index.html', { cacheName: CACHE_NAME })) || new Response('Offline', { status: 503 }));
              return;
            }
            resolve(new Response('', { status: 504 }));
          }
        }, 2500);

        fetch(request, { cache: 'no-cache' })
          .then((response) => {
            if (!settled) {
              settled = true;
              clearTimeout(timer);
              if (response && response.status === 200) {
                const clone = response.clone();
                caches.open(CACHE_NAME).then((cache) => cache.put(request, clone)).catch(() => {});
              }
              resolve(response);
            }
          })
          .catch(async () => {
            if (!settled) {
              settled = true;
              clearTimeout(timer);
              const cached = await caches.match(request, { cacheName: CACHE_NAME, ignoreSearch: true });
              if (cached) {
                resolve(cached);
                return;
              }
              if (request.mode === 'navigate' || request.destination === 'document') {
                const fallback = await caches.match('/', { cacheName: CACHE_NAME });
                resolve(fallback || (await caches.match('/index.html', { cacheName: CACHE_NAME })) || new Response('Offline', { status: 503 }));
                return;
              }
              resolve(new Response('', { status: 503 }));
            }
          });
      })
    );
    return;
  }

  // Static Assets (CSS, JS, Fonts, Icons): Stale-While-Revalidate (Sub-millisecond load + background cache refresh)
  event.respondWith(
    caches.match(request, { cacheName: CACHE_NAME, ignoreSearch: true }).then((cachedResponse) => {
      const fetchPromise = fetch(request)
        .then((networkResponse) => {
          if (networkResponse && networkResponse.status === 200) {
            const clone = networkResponse.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone)).catch(() => {});
          }
          return networkResponse;
        })
        .catch(() => cachedResponse || new Response('', { status: 503, statusText: 'Offline' }));

      return cachedResponse || fetchPromise;
    })
  );
});
