/*
 * Reittiä's service worker: makes the site installable and opens the app shell offline.
 *
 * What it caches, and why nothing else:
 * - /assets/*: Vite's hashed files never change under the same name, so cache-first is safe and makes the
 *   second visit start without the network.
 * - The page itself ("/"): network first, so a deploy is picked up at once; the cached copy only when offline.
 * - Icons, the manifest and the favicon: served from cache, refreshed in the background.
 * - Never /api, /v1, /mcp, /health or /ready: answers, chats, files and usage are personal and change all the
 *   time. Caching them could show one person's data to the next person on a shared computer.
 *
 * Bump VERSION when this file's caching rules change; old caches are deleted on activation.
 */
const VERSION = 'reittia-2026-12-18';
const SHELL = ['/', '/manifest.webmanifest', '/favicon.svg', '/icons/icon-192.png', '/icons/icon-512.png'];
const NEVER = ['/api/', '/v1/', '/mcp', '/health', '/ready', '/docs', '/openapi.json', '/privacy', '/terms', '/delete-account'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(VERSION)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (NEVER.some((p) => url.pathname === p || url.pathname.startsWith(p))) return;
  if ((request.headers.get('accept') || '').includes('text/event-stream')) return;

  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request));
  } else if (url.pathname.startsWith('/assets/')) {
    event.respondWith(cacheFirst(request));
  } else if (SHELL.includes(url.pathname) || url.pathname.startsWith('/icons/')) {
    event.respondWith(staleWhileRevalidate(request));
  }
});

async function networkFirst(request) {
  const cache = await caches.open(VERSION);
  try {
    const response = await fetch(request);
    if (response.ok) cache.put('/', response.clone());
    return response;
  } catch {
    return (await cache.match('/')) || Response.error();
  }
}

async function cacheFirst(request) {
  const cache = await caches.open(VERSION);
  const hit = await cache.match(request);
  if (hit) return hit;
  const response = await fetch(request);
  if (response.ok) cache.put(request, response.clone());
  return response;
}

async function staleWhileRevalidate(request) {
  const cache = await caches.open(VERSION);
  const hit = await cache.match(request);
  const fresh = fetch(request)
    .then((response) => {
      if (response.ok) cache.put(request, response.clone());
      return response;
    })
    .catch(() => hit);
  return hit || fresh;
}
