/**
 * Installable web app: registers public/sw.js in production builds (see that file for what it caches).
 * Not in development: a service worker caching Vite's dev modules would serve stale code.
 */
export function shouldRegister(prod: boolean, nav: Pick<Navigator, 'serviceWorker'> | undefined): boolean {
  return prod && !!nav && 'serviceWorker' in nav && !!nav.serviceWorker;
}

export function registerServiceWorker(): void {
  if (!shouldRegister(import.meta.env.PROD, typeof navigator === 'undefined' ? undefined : navigator)) return;
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch(() => {
      // Not fatal: the site works the same without it, it just can't be installed or opened offline.
    });
  });
}
