import { defineConfig } from '@playwright/test';

const port = Number(process.env.PLAYWRIGHT_PORT ?? '4321');
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error('PLAYWRIGHT_PORT 必须是 1 到 65535 的整数');
}

const sitePath = process.env.SITE_URL ? new URL(process.env.SITE_URL).pathname : '/';
const previewUrl = new URL(`http://127.0.0.1:${port}`);
previewUrl.pathname = sitePath.endsWith('/') ? sitePath : `${sitePath}/`;

export default defineConfig({
  testDir: './tests',
  reporter: 'list',
  use: {
    baseURL: previewUrl.href,
    browserName: 'chromium',
    channel: process.env.PLAYWRIGHT_CHANNEL,
    trace: 'retain-on-failure',
  },
  webServer: {
    command: `npm run preview -- --host 127.0.0.1 --port ${port}`,
    url: previewUrl.href,
    reuseExistingServer: true,
  },
});
