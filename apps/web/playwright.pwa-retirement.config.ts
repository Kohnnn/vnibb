import { defineConfig } from '@playwright/test';

/**
 * Standalone PWA-retirement replay.
 *
 * The candidate app is prestarted by the caller at http://127.0.0.1:3101 and
 * the immutable synthetic API fixture is prestarted at 127.0.0.1:8000. This
 * config deliberately has NO webServer: it must not start or mutate either
 * process. Only the two loopback origins above are reachable by the tests.
 *
 * Run from apps/web with the prestarted app/API already listening:
 *   playwright test --config=playwright.pwa-retirement.config.ts
 *
 * LOCAL_CHROME is optional; when provided it pins the headed Chromium binary,
 * otherwise the Playwright-managed Chromium is used. Chromium is always headed
 * but launched without a first-run dialog and with proxy/autofill noise off.
 * Clean-profile case uses default serviceWorkers:'allow': registrations must be
 * observed empty in the live rendered dashboard, not masked by a browser block.
 * Legacy case swaps the proxied legacy worker for the exact candidate 200 /sw.js.
 */
export default defineConfig({
  testDir: './e2e',
  testMatch: '**/pwa-retirement.offline.ts',
  forbidOnly: true,
  retries: 0,
  workers: 1,
  reporter: 'line',
  outputDir: './test-results/pwa-retirement',
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  use: {
    baseURL: 'http://127.0.0.1:3101',
    browserName: 'chromium',
    headless: false,
    locale: 'en-US',
    timezoneId: 'Asia/Ho_Chi_Minh',
    viewport: { width: 1440, height: 1000 },
    launchOptions: {
      ...(process.env.LOCAL_CHROME ? { executablePath: process.env.LOCAL_CHROME } : {}),
      args: ['--no-sandbox', '--disable-gpu', '--no-proxy-server', '--no-first-run'],
    },
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    video: 'off',
  },
  // No webServer on purpose: the parent owns both loopback processes.
});
