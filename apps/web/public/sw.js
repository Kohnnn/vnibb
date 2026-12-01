/* Self-disabling cleanup worker.
 *
 * This worker has no fetch handler. Installing it does not claim a page or add
 * offline behavior. Activation deletes every CacheStorage bucket for this
 * origin (including buckets from the retired next-pwa worker), then the worker
 * unregisters itself. This is an origin-scoped cleanup only: it does not clear
 * localStorage, IndexedDB, or any other browser state.
 */

self.addEventListener("install", (event) => {
  // let a waiting cleanup worker activate without requiring all tabs to close.
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const cacheNames = await caches.keys();
      await Promise.all(cacheNames.map((name) => caches.delete(name)));
      // Only unregister after every CacheStorage deletion has fulfilled.
      await self.registration.unregister();
    })(),
  );
});
