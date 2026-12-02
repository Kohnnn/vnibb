import { once } from 'node:events';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import { setTimeout as delay } from 'node:timers/promises';
import { promisify } from 'node:util';
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import {
  CURRENT_MIGRATION_VERSION, CURRENT_STORAGE_VERSION, DASHBOARD_STORAGE_COMMIT_KEY,
  FOLDERS_KEY, LAST_VIEW_STATE_KEY, MIGRATION_VERSION_KEY, STORAGE_KEY,
  STORAGE_VERSION_KEY,
} from '../src/contexts/DashboardContext/constants';
import type { Dashboard } from '../src/types/dashboard';

/**
 * PWA retirement / offline replay. Two independent fresh-profile cases:
 *  1. clean profile: workers allowed, but the candidate registers none; saved
 *     workspaces remain readable while actually offline, the banner clears on
 *     reconnect, and manual Refresh renders a changed synthetic HPG quote.
 *  2. legacy profile: an old controlling worker at /sw.js caches a synthetic
 *     share plus multiple CacheStorage buckets; the candidate 200 retirement
 *     worker replaces it, deletes every bucket and unregisters itself, share
 *     reads become 410/offline-fail, and saved workspace survives a reload.
 *
 * All traffic is gated to http://127.0.0.1:3101 and http://127.0.0.1:8000.
 * Fixture data, storage keys and selectors are copied from the exact named
 * company-research.fixture.mjs and no-sw-reconnect.cjs files. No other checkout,
 * production data, live API, commit or build is touched.
 */
const APP_ORIGIN = 'http://127.0.0.1:3101';
const API_ORIGIN = 'http://127.0.0.1:8000';
const APP_URL = 'http://127.0.0.1:3101/dashboard';
const SW_URL = `${APP_ORIGIN}/sw.js`;
const DASH_ID = 'pwa-offline-qa';
const TAB_ID = 'pwa-offline-qa-tab';
const WIDGET_ID = 'pwa-offline-qa-notes';
const TICKER_WIDGET_ID = 'no-sw-qa-ticker-info';
const NOTE = 'pwa-dashboard offline QA: saved workspace note, not market data.';
const FOLDER_ID = 'qa-pwa-folder';
const SHARE_ID = 'qa-legacy-share';
const SHARE_PATH = `/research-shares/${SHARE_ID}`;
const SHARE_BODY = 'SYNTHETIC QA SHARE — not real research data';
const LEGACY_VERSION = 'pwa-retirement-legacy-v1';
const BUCKETS = ['workbox-precache-v2', 'apis', 'cross-origin', 'arbitrary-qa-bucket'] as const;
const BASE_HPG_PRICE_TEXT = '27,300.00';
const BASE_HPG_DATE = '2026-11-13';
const CHANGED_HPG_PRICE = 28150;
const CHANGED_HPG_PRICE_TEXT = '28,150.00';
const CHANGED_HPG_DATE = '2026-11-30';
const CHANGED_SOURCE = 'Synthetic QA API reconnect tick';
const QUOTE_PATH = '/api/v1/equity/HPG/quote';

// A shared, serializable seed function copied from no-sw-reconnect.cjs. It runs
// via context.addInitScript without importing browser-incompatible modules.
function seedWorkspace(args: {
  origin: string; dashId: string; tabId: string; widgetId: string; tickerId: string;
  note: string; folderId: string; versionKey: string; version: string;
  migrationKey: string; migration: string; commitKey: string; folders: string;
  storage: string; lastView: string;
}) {
  if (location.origin !== args.origin || sessionStorage.getItem('qa-pwa-seeded')) return;
  sessionStorage.setItem('qa-pwa-seeded', '1');
  const dashboard = {
    id: args.dashId, name: 'PWA Offline QA', folderId: args.folderId, order: 0,
    isDefault: false, isEditable: true, isDeletable: true, showGroupLabels: false, syncGroups: [],
    createdAt: '2026-01-02T09:00:00.000Z', updatedAt: '2026-01-04T09:00:00.000Z',
    tabs: [{ id: args.tabId, name: 'Notes', order: 0, widgets: [
      {
        id: args.widgetId, type: 'notes', tabId: args.tabId,
        config: { notesBySymbol: { HPG: args.note }, thesesBySymbol: {} },
        layout: { i: args.widgetId, x: 0, y: 0, w: 24, h: 10 },
      },
      {
        id: args.tickerId, type: 'ticker_info', tabId: args.tabId, config: {},
        layout: { i: args.tickerId, x: 0, y: 10, w: 12, h: 12 },
      },
    ] }],
  };
  localStorage.setItem(args.versionKey, args.version);
  localStorage.setItem(args.migrationKey, String(args.migration));
  localStorage.setItem(args.commitKey, 'committed');
  localStorage.setItem(args.folders, JSON.stringify([
    { id: args.folderId, name: 'Offline QA', order: 0, isExpanded: true },
  ]));
  localStorage.setItem(args.storage, JSON.stringify([dashboard]));
  localStorage.setItem(args.lastView, JSON.stringify({
    activeDashboardId: args.dashId,
    lastActiveTabIdByDashboard: { [args.dashId]: args.tabId },
  }));
  localStorage.setItem('vnibb-user-preferences', JSON.stringify({
    defaultTicker: 'HPG', defaultTab: 'news-events',
    onboarding: { dashboardWalkthroughVersion: 4, dashboardWalkthroughDismissedVersion: 4 },
  }));
  localStorage.setItem('vnibb:whats-new-acknowledged:v1', 'v1.5.0');
  localStorage.setItem('vnibb-global-symbol', 'HPG');
  localStorage.setItem('vnibb-theme', 'dark');
}

const SEED_ARGS = {
  origin: APP_ORIGIN, dashId: DASH_ID, tabId: TAB_ID, widgetId: WIDGET_ID,
  tickerId: TICKER_WIDGET_ID, note: NOTE, folderId: FOLDER_ID,
  versionKey: STORAGE_VERSION_KEY, version: CURRENT_STORAGE_VERSION,
  migrationKey: MIGRATION_VERSION_KEY, migration: String(CURRENT_MIGRATION_VERSION),
  commitKey: DASHBOARD_STORAGE_COMMIT_KEY, folders: FOLDERS_KEY,
  storage: STORAGE_KEY, lastView: LAST_VIEW_STATE_KEY,
};

type WorkerState = { controller: string | null; registrations: string[] };

async function workerState(page: Page): Promise<WorkerState> {
  return page.evaluate(async () => ({
    controller: navigator.serviceWorker.controller ? navigator.serviceWorker.controller.scriptURL : null,
    registrations: (await navigator.serviceWorker.getRegistrations()).map((registration) => registration.scope),
  }));
}

async function expectSavedWorkspace(page: Page, phase: string) {
  const saved = await page.evaluate(({ storage, lastView, dashId, tabId }) => {
    const dashboards = JSON.parse(localStorage.getItem(storage) ?? '[]') as Dashboard[];
    const view = JSON.parse(localStorage.getItem(lastView) ?? '{}') as {
      activeDashboardId?: string; lastActiveTabIdByDashboard?: Record<string, string>;
    };
    const dashboard = dashboards.find((item) => item?.id === dashId) ?? null;
    return {
      id: dashboard?.id ?? null, name: dashboard?.name ?? null,
      tabs: (dashboard?.tabs ?? []).map((tab) => tab.id),
      layout: (dashboard?.tabs ?? []).flatMap((tab) => tab.widgets.map((widget) => widget.layout)),
      active: view.activeDashboardId ?? null,
      activeTab: view.lastActiveTabIdByDashboard?.[dashId] ?? null,
      selectedTab: tabId,
    };
  }, { storage: STORAGE_KEY, lastView: LAST_VIEW_STATE_KEY, dashId: DASH_ID, tabId: TAB_ID });
  expect(saved, phase).toEqual({
    id: DASH_ID, name: 'PWA Offline QA', tabs: [TAB_ID],
    layout: [
      { i: WIDGET_ID, x: 0, y: 0, w: 24, h: 10 },
      { i: TICKER_WIDGET_ID, x: 0, y: 10, w: 12, h: 12 },
    ],
    active: DASH_ID, activeTab: TAB_ID, selectedTab: TAB_ID,
  });
  const field = page.locator(`main [data-widget-type="notes"][data-widget-id="${WIDGET_ID}"]`)
    .getByRole('textbox', { name: 'Legacy notes', exact: true });
  await expect(field, phase).toBeVisible();
  await expect(field, phase).toHaveValue(NOTE);
  expect(await page.locator(`main [data-widget-type="ticker_info"][data-widget-id="${TICKER_WIDGET_ID}"]`).count(),
    `${phase}: ticker tile remains mounted`).toBe(1);
  return saved;
}

function quoteGroup(page: Page) {
  return page.locator(`main [data-widget-type="ticker_info"][data-widget-id="${TICKER_WIDGET_ID}"]`)
    .getByRole('group', { name: 'HPG quote and freshness' });
}

async function expectQuote(page: Page, priceText: string, date: string) {
  const group = quoteGroup(page);
  await expect(group).toBeVisible();
  await expect(group.getByText(priceText, { exact: true })).toBeVisible();
  await expect(group.getByText(`As of ${date}`, { exact: true })).toBeVisible();
  await expect(group.getByText('VND', { exact: true })).toBeVisible();
}

async function expectOfflineBanner(page: Page) {
  const banner = page.locator('[role="status"][aria-live="polite"]', { hasText: 'You are offline.' });
  await expect(banner).toBeVisible();
  expect(await banner.innerText()).toContain('Saved workspaces stay readable');
}

async function expectNoOfflineBanner(page: Page) {
  await expect(page.locator('[role="status"][aria-live="polite"]', { hasText: 'You are offline.' })).toHaveCount(0);
}

function changedQuoteBody() {
  return {
    symbol: 'HPG', cached: false,
    meta: { source: CHANGED_SOURCE, as_of: CHANGED_HPG_DATE, stale: false },
    data: {
      symbol: 'HPG', price: CHANGED_HPG_PRICE, change: CHANGED_HPG_PRICE - 27300,
      change_pct: 3.11, prev_close: 27300, open: 27350,
      high: CHANGED_HPG_PRICE + 200, low: 27200, volume: 1987654,
      price_unit: 'VND', as_of: CHANGED_HPG_DATE, updated_at: CHANGED_HPG_DATE,
    },
  };
}

/** Strict loopback/read-only gate. Anything else is aborted and recorded. */
async function gateContext(context: BrowserContext, rejected: string[]) {
  await context.route('**/*', async (route) => {
    const request = route.request();
    let parsed: URL;
    try { parsed = new URL(request.url()); } catch {
      rejected.push(`${request.method()} ${request.url()}`);
      return route.abort('blockedbyclient');
    }
    const method = request.method();
    const allowedOrigins = [APP_ORIGIN, API_ORIGIN];
    if (!allowedOrigins.includes(parsed.origin) || !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
      rejected.push(`${method} ${request.url()}`);
      return route.abort('blockedbyclient');
    }
    return route.continue();
  });
  // No live WebSocket or third-party socket egress in either case.
  await context.routeWebSocket(/.*/, (socket) => socket.close());
}

/**
 * Clean profile: leave workers enabled and observe register() from document
 * start, including transient attempts that clean themselves up before load.
 */
test('clean profile: no service worker registration; saved work survive real offline and reconnect', async ({ browser }) => {
  const rejected: string[] = [];
  const changedRequests: string[] = [];
  let changedActive = false;
  const context = await browser.newContext({
    serviceWorkers: 'allow', locale: 'en-US', timezoneId: 'Asia/Ho_Chi_Minh',
    reducedMotion: 'reduce', viewport: { width: 1440, height: 1000 },
  });
  try {
    await context.addInitScript(seedWorkspace, SEED_ARGS);
    await context.addInitScript(() => {
      if (!('serviceWorker' in navigator)) return;
      const register = ServiceWorkerContainer.prototype.register;
      ServiceWorkerContainer.prototype.register = function (...args: Parameters<typeof register>) {
        console.debug('[pwa-qa] register()', String(args[0]));
        return Reflect.apply(register, this, args);
      };
    });
    await gateContext(context, rejected);
    await context.route(`${API_ORIGIN}${QUOTE_PATH}`, async (route) => {
      if (changedActive) {
        changedRequests.push(new Date().toISOString());
        return route.fulfill({
          status: 200, contentType: 'application/json',
          headers: { 'access-control-allow-origin': APP_ORIGIN, 'cache-control': 'no-store' },
          body: JSON.stringify(changedQuoteBody()),
        });
      }
      return route.continue();
    });

    const page = await context.newPage();
    const registrationCalls: string[] = [];
    page.on('console', (message) => {
      if (message.text().startsWith('[pwa-qa] register() ')) registrationCalls.push(message.text());
    });
    page.setDefaultTimeout(15_000);
    const navigations: string[] = [];
    page.on('framenavigated', (frame) => {
      if (frame === page.mainFrame()) navigations.push(frame.url());
    });

    await page.goto(APP_URL, { waitUntil: 'domcontentloaded' });
    await expectSavedWorkspace(page, 'initial dashboard');
    const initialWorker = await workerState(page);
    expect(initialWorker.controller, 'candidate must not install a controller').toBeNull();
    expect(initialWorker.registrations, 'candidate must not register any service worker').toEqual([]);
    expect(await page.evaluate(() => navigator.onLine)).toBe(true);
    await expectQuote(page, BASE_HPG_PRICE_TEXT, BASE_HPG_DATE);
    const beforeOfflineNavigations = navigations.length;

    await context.setOffline(true);
    await page.waitForFunction(() => navigator.onLine === false);
    await expectOfflineBanner(page);
    const offlineSaved = await expectSavedWorkspace(page, 'while actually offline');
    await expectQuote(page, BASE_HPG_PRICE_TEXT, BASE_HPG_DATE);
    const offlineWorker = await workerState(page);
    expect(offlineWorker.controller, 'no worker may appear offline').toBeNull();
    expect(offlineWorker.registrations, 'no registration may appear offline').toEqual([]);

    // Stage the changed synthetic quote only after offline is established.
    changedActive = true;
    await delay(1200);
    expect(changedRequests, 'no changed quote may be fetched while offline').toEqual([]);

    await context.setOffline(false);
    await page.waitForFunction(() => navigator.onLine === true);
    await expectNoOfflineBanner(page);
    expect(await expectSavedWorkspace(page, 'after reconnect')).toEqual(offlineSaved);
    const reconnectedWorker = await workerState(page);
    expect(reconnectedWorker.controller).toBeNull();
    expect(reconnectedWorker.registrations).toEqual([]);

    // The real query contract uses networkMode online with a 300s closed-market
    // poll, so use the widget's explicit Refresh for a deterministic receipt.
    await page.locator(`main [data-widget-type="ticker_info"][data-widget-id="${TICKER_WIDGET_ID}"]`)
      .getByRole('button', { name: 'Refresh', exact: true }).click();
    await expectQuote(page, CHANGED_HPG_PRICE_TEXT, CHANGED_HPG_DATE);
    expect(changedRequests.length, 'manual Refresh must fetch the changed synthetic quote').toBeGreaterThan(0);
    expect(navigations.length, 'offline -> reconnect must not force a reload').toBe(beforeOfflineNavigations);
    expect(registrationCalls, 'the app must not call register(), even transiently').toEqual([]);
    expect(rejected, 'no non-loopback or non-read-only request').toEqual([]);
  } finally {
    await context.close();
  }
});

/**
 * Minimal legacy worker source. Installs WITHOUT claiming a page but is made
 * to control the dashboard by navigating once more after registration. Its
 * fetch handler serves the seeded synthetic share from CacheStorage so we can
 * prove the prior worker really controlled the page and delivered cached data.
 * It has no update/cleanup behavior of its own; the candidate 200 worker does.
 */
function legacyWorkerSource() {
  return `
const VERSION = '${LEGACY_VERSION}';
const SHARE_URL = new URL('${SHARE_PATH}', self.location.origin).href;
self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(VERSION);
    await cache.put(SHARE_URL, new Response('${SHARE_BODY}', {
      status: 200, headers: { 'content-type': 'text/plain', 'x-qa-share': 'legacy-cache' },
    }));
    await self.skipWaiting();
  })());
});
self.addEventListener('activate', (event) => { event.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.pathname === '${SHARE_PATH}') {
    event.respondWith((async () => {
      const cache = await caches.open(VERSION);
      return (await cache.match(SHARE_URL)) ?? new Response('legacy share gone', { status: 410 });
    })());
  }
});
`;
}

function htmlToLegacyWorker(proxyPort: number) {
  // The fixture worker claims this page during activation. The test waits
  // for that controller before reading registration or cache state.
  const script = `void navigator.serviceWorker.register('/sw.js');`;
  return `<!doctype html><html><head><meta charset="utf-8"><title>legacy profile bootstrap</title></head>
<body><p>Legacy worker bootstrap proxy ${proxyPort}</p><script>${script}</script></body></html>`;
}

type ProxyMode = 'legacy' | 'candidate' | 'after-update';
type ProxyState = {
  server: Server;
  port: number;
  mode: ProxyMode;
  swRequests: string[];
  shareRequests: string[];
  candidateSwBody: string;
};

/** Loopback reverse proxy on the browser origin. page.route cannot reliably
 * intercept worker-script requests, so /sw.js is served here from a real URL.
 * Only requests to exact loopback app/API URLs are ever forwarded. */
async function startLegacyProxy(): Promise<ProxyState> {
  const candidateSwResponse = await fetch(SW_URL, { cache: 'no-store', redirect: 'manual' });
  expect(candidateSwResponse.status, 'candidate /sw.js must directly return HTTP 200').toBe(200);
  const contentType = candidateSwResponse.headers.get('content-type') ?? '';
  const cacheControl = candidateSwResponse.headers.get('cache-control') ?? '';
  expect(contentType).toMatch(/^(?:application|text)\/javascript(?:\s*;|$)/i);
  expect(cacheControl).toMatch(/(?:^|,)\s*no-store\s*(?:,|$)/i);
  const candidateSwBody = await candidateSwResponse.text();

  const state: ProxyState = {
    server: undefined as unknown as Server, port: 0, mode: 'legacy',
    swRequests: [], shareRequests: [], candidateSwBody,
  };
  state.server = createServer(async (req: IncomingMessage, res: ServerResponse) => {
    const url = new URL(req.url ?? '/', APP_ORIGIN);
    const method = req.method ?? 'GET';
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) { res.writeHead(405).end(); return; }
    if (url.pathname === '/sw.js') {
      state.swRequests.push(`${new Date().toISOString()} ${state.mode} ${method}`);
      if (state.mode === 'legacy') {
        res.writeHead(200, {
          'content-type': 'application/javascript; charset=utf-8',
          'cache-control': 'no-store',
        }).end(legacyWorkerSource());
      } else {
        // Exact candidate 200 /sw.js: no synthetic retirement script of ours.
        res.writeHead(200, {
          'content-type': contentType,
          'cache-control': cacheControl,
          'x-qa-source': 'exact-candidate-sw',
        }).end(state.candidateSwBody);
      }
      return;
    }
    if (url.pathname === '/__qa/bootstrap') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' })
        .end(htmlToLegacyWorker(state.port));
      return;
    }
    if (url.pathname === SHARE_PATH) {
      state.shareRequests.push(`${new Date().toISOString()} ${state.mode}`);
      res.writeHead(410, { 'content-type': 'text/plain', 'cache-control': 'no-store' }).end('share gone');
      return;
    }
    // Plain loopback forward to the exact candidate app; no mutation is sent.
    const target = new URL(APP_ORIGIN);
    target.pathname = url.pathname;
    target.search = url.search;
    try {
      const upstream = await fetch(target, {
        method,
        headers: { accept: req.headers.accept ?? '*/*' },
        redirect: 'manual',
      });
      const headers: Record<string, string> = {};
      upstream.headers.forEach((value, key) => {
        if (!['connection', 'content-length', 'content-encoding', 'transfer-encoding'].includes(key)) {
          headers[key] = value;
        }
      });
      res.writeHead(upstream.status, headers).end(Buffer.from(await upstream.arrayBuffer()));
    } catch {
      res.writeHead(502).end('loopback proxy upstream failed');
    }
  });
  const listening = once(state.server, 'listening');
  state.server.listen(0, '127.0.0.1');
  await listening;
  const address = state.server.address();
  if (!address || typeof address === 'string') throw new Error('loopback proxy failed to bind');
  state.port = address.port;
  return state;
}

async function cachedBuckets(page: Page): Promise<Record<string, string[]>> {
  return page.evaluate(async () => {
    const result: Record<string, string[]> = {};
    for (const name of await caches.keys()) {
      const cache = await caches.open(name);
      result[name] = (await cache.keys()).map((request) => new URL(request.url).pathname).sort();
    }
    return result;
  });
}

/**
 * Case 2: legacy profile. A genuine old worker controls the dashboard and
 * serves a seeded synthetic share from CacheStorage. Then the proxy hands off
 * to the exact candidate HTTP 200 /sw.js; activation purges every bucket and
 * unregisters, share reads become 410/offline-fail, and saved work survives.
 */
test('legacy profile: controlling worker is replaced by candidate 200, caches purged, workspace preserved', async ({ browser }) => {
  const proxy = await startLegacyProxy();
  const rejected: string[] = [];
  const PROXY_ORIGIN = `http://127.0.0.1:${proxy.port}`;
  const bootstrapURL = `${PROXY_ORIGIN}/__qa/bootstrap`;
  const context = await browser.newContext({
    serviceWorkers: 'allow', locale: 'en-US', timezoneId: 'Asia/Ho_Chi_Minh',
    reducedMotion: 'reduce', viewport: { width: 1440, height: 1000 },
  });
  try {
    await context.addInitScript(seedWorkspace, { ...SEED_ARGS, origin: PROXY_ORIGIN });
    await gateContext(context, rejected);
    // The reverse proxy itself is an additional loopback origin, read-only.
    await context.route(`${PROXY_ORIGIN}/**`, async (route) => {
      const method = route.request().method();
      if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
        rejected.push(`${method} ${route.request().url()}`);
        return route.abort('blockedbyclient');
      }
      return route.continue();
    });

    const page = await context.newPage();
    const legacyNavigations: string[] = [];
    page.on('framenavigated', (frame) => {
      if (frame === page.mainFrame()) legacyNavigations.push(frame.url());
    });
    page.setDefaultTimeout(15_000);
    await page.goto(bootstrapURL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
    await expect.poll(async () => (await workerState(page)).registrations).toEqual([`${PROXY_ORIGIN}/`]);
    const legacyWorker = await workerState(page);
    expect(legacyWorker.controller).toBe(`${PROXY_ORIGIN}/sw.js`);
    expect(legacyWorker.registrations).toEqual([`${PROXY_ORIGIN}/`]);

    // Seed several CacheStorage buckets, including a cross-origin request and
    // an arbitrary cache, plus the synthetic share served by the old worker.
    await page.evaluate(async ({ sharePath, shareBody, buckets, version }) => {
      const shareUrl = new URL(sharePath, location.origin).href;
      for (const name of buckets) {
        const cache = await caches.open(name);
        const target = name === 'cross-origin'
          ? new Request('http://127.0.0.1:8000/api/v1/health')
          : new Request(name === 'arbitrary-qa-bucket'
            ? new URL('/qa/arbitrary-resource', location.origin).href
            : new URL(sharePath, location.origin).href);
        await cache.put(target, new Response(`${name}: seeded synthetic cache`, {
          status: 200, headers: { 'content-type': 'text/plain' },
        }));
      }
      const legacy = await caches.open(version);
      await legacy.put(shareUrl, new Response(shareBody, {
        status: 200, headers: { 'content-type': 'text/plain', 'x-qa-share': 'legacy-cache' },
      }));
    }, { sharePath: SHARE_PATH, shareBody: SHARE_BODY, buckets: BUCKETS, version: LEGACY_VERSION });

    const servedShare = await page.evaluate(async (sharePath) => {
      const response = await fetch(sharePath, { cache: 'no-store' });
      return { status: response.status, body: await response.text(), header: response.headers.get('x-qa-share') };
    }, SHARE_PATH);
    expect(servedShare.status).toBe(200);
    expect(servedShare.body).toBe(SHARE_BODY);
    expect(servedShare.header).toBe('legacy-cache');
    const beforeBuckets = await cachedBuckets(page);
    for (const name of [...BUCKETS, LEGACY_VERSION]) expect(Object.keys(beforeBuckets)).toContain(name);

    // Navigate to the candidate dashboard through the proxy. The controlling
    // legacy worker must still be present and serving the synthesized share.
    await page.goto(`${PROXY_ORIGIN}/dashboard`, { waitUntil: 'domcontentloaded' });
    await expectSavedWorkspace(page, 'legacy-controlled dashboard');
    const navigationsBeforeUpdate = legacyNavigations.length;
    const controlled = await workerState(page);
    expect(controlled.controller).toBe(`${PROXY_ORIGIN}/sw.js`);
    expect(Object.keys(await cachedBuckets(page)).length).toBeGreaterThanOrEqual(BUCKETS.length + 1);

    // Handoff: from here /sw.js is the EXACT candidate HTTP 200 retirement
    // script (never a 404). Trigger update; its activate deletes all buckets
    // for this origin and unregisters the worker.
    proxy.mode = 'candidate';
    await page.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration();
      if (!registration) throw new Error('legacy registration missing');
      await registration.update();
    });
    // Wait for concrete snapshots, not a promise returned to waitForFunction.
    // The replacement may remain controller of this tab until navigation.
    await expect.poll(async () => ({
      caches: await page.evaluate(() => caches.keys()),
      registrations: (await workerState(page)).registrations,
    }), { timeout: 20_000 }).toEqual({ caches: [], registrations: [] });
    expect(proxy.swRequests.some((entry) => entry.includes(' candidate '))).toBe(true);

    // Share is now neither cached nor worker-served: online response is 410,
    // and a fetch while actually offline fails outright.
    const afterShare = await page.evaluate(async (sharePath) => {
      const response = await fetch(sharePath, { cache: 'no-store' });
      return { status: response.status, body: await response.text() };
    }, SHARE_PATH);
    expect(afterShare.status).toBe(410);
    expect(afterShare.body).not.toContain(SHARE_BODY);
    expect(proxy.shareRequests.length).toBeGreaterThan(0);

    await context.setOffline(true);
    await page.waitForFunction(() => navigator.onLine === false);
    const offlineShare = await page.evaluate(async (sharePath) => {
      try {
        const response = await fetch(sharePath, { cache: 'no-store' });
        return { ok: true, status: response.status, body: await response.text() };
      } catch (error) {
        return { ok: false, message: error instanceof Error ? error.message : String(error) };
      }
    }, SHARE_PATH);
    expect(offlineShare.ok, 'offline share fetch must fail with no worker/cache').toBe(false);
    await expectOfflineBanner(page);
    const offlineSaved = await expectSavedWorkspace(page, 'retired worker offline');
    await context.setOffline(false);
    await page.waitForFunction(() => navigator.onLine === true);
    await expectNoOfflineBanner(page);
    expect(await expectSavedWorkspace(page, 'after reconnect')).toEqual(offlineSaved);

    expect(legacyNavigations.length, 'retirement must not force a reload').toBe(navigationsBeforeUpdate);

    // Reload after reconnect: still no worker and the saved note/tab/layout
    // survive on disk without any forced reload during the offline interval.
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expectSavedWorkspace(page, 'after reconnect reload');
    const afterReloadWorker = await workerState(page);
    expect(afterReloadWorker.controller).toBeNull();
    expect(afterReloadWorker.registrations).toEqual([]);
    expect(await cachedBuckets(page)).toEqual({});
    expect(rejected, 'no non-loopback or non-read-only request').toEqual([]);
  } finally {
    proxy.mode = 'after-update';
    await context.close();
    await promisify(proxy.server.close.bind(proxy.server))();
  }
});
