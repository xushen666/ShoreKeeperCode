import { readdirSync } from 'node:fs';
import AxeBuilder from '@axe-core/playwright';
import { expect, test } from '@playwright/test';
import { documentRoute, documentSections } from '../src/document-paths.mjs';

const docsRoutes = [
  'docs/workbench/',
  'docs/models/',
  'docs/knowledge/',
  'docs/tools/',
  'docs/operations/',
];
const publishedRoutes = documentSections.flatMap(({ key }) => {
  const section = new URL(`../../docs/${key}/`, import.meta.url);
  return readdirSync(section, { recursive: true })
    .map((file) => documentRoute(`docs/${key}/${file.replaceAll('\\', '/')}`))
    .filter(Boolean)
    .map((route) => route.slice(1));
});
const routes = ['./', 'quickstart/', 'docs/', ...docsRoutes, ...publishedRoutes];
const missingRoute = 'docs/not-a-topic/';
const siteUrl = process.env.SITE_URL ? new URL(process.env.SITE_URL) : null;
if (siteUrl && !siteUrl.pathname.endsWith('/')) siteUrl.pathname += '/';

const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'tablet', width: 768, height: 1024 },
  { name: 'mobile', width: 390, height: 844 },
];

test('静态构建支持直接打开旧入口和公开文档', async ({ page, baseURL }) => {
  const failures = [];
  const siteOrigin = new URL(baseURL).origin;
  page.on('pageerror', (error) => failures.push(`${page.url()}: ${error.message}`));
  page.on('response', (response) => {
    if (new URL(response.url()).origin === siteOrigin && response.status() >= 400) {
      failures.push(`${response.status()} ${response.url()}`);
    }
  });

  for (const route of routes) {
    const response = await page.goto(route);
    expect(response.status(), route).toBe(200);
    await expect(page).toHaveURL(new URL(route, baseURL).href);
    await expect(page.locator('main h1')).toBeVisible();
    await expect(page).toHaveTitle(/ShoreKeeperCode/);
    const diagrams = await page.locator('pre[data-mermaid-source], .doc-diagram').count();
    await expect(page.locator('.doc-diagram > svg'), route).toHaveCount(diagrams);
  }

  expect(failures).toEqual([]);
});

test('未定义的路由返回 HTTP 404', async ({ request }) => {
  const response = await request.get(missingRoute);
  expect(response.status()).toBe(404);
});

test('官网从仓库 Markdown 展示架构正文和引用', async ({ page, baseURL }) => {
  await page.goto('docs/');
  await page.getByRole('link', { name: '系统架构总览' }).click();
  await expect(page).toHaveURL(new URL('docs/architecture/overview/', baseURL).href);
  const article = page.locator('main article');
  await expect(article.getByRole('heading', { level: 1 })).toHaveCount(1);
  await expect(article.getByRole('heading', { level: 1 })).toHaveText('系统架构总览');
  await expect(article.getByRole('link', { name: '一次运行如何完成' })).toHaveAttribute(
    'href', new URL('docs/architecture/runtime/', baseURL).pathname,
  );
  await expect(article.getByRole('link', { name: 'Ping 命令' })).toHaveAttribute(
    'href', 'https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/cli/commands/ping.py',
  );
  await expect(article.locator('.doc-diagram svg')).toBeVisible();
  await page.getByRole('link', { name: '从一次握手找到进程边界' }).click();
  await expect(article.locator(':target')).toHaveText('从一次握手找到进程边界');
});

test('全站同源链接和锚点在构建产物中有效', async ({ page, request, baseURL }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const base = new URL(baseURL);
  const documents = new Map();
  for (const route of [...routes, missingRoute]) {
    await page.goto(route);
    const documentLinks = await page.evaluate(() => ({
      links: Array.from(document.querySelectorAll('a[href]'), (link) => link.href),
      anchors: Array.from(document.querySelectorAll('[id]'), (element) => element.id),
    }));
    documents.set(page.url(), documentLinks);
  }

  const linkTargets = new Set();
  for (const [source, { links }] of documents) {
    for (const href of links) {
      const target = new URL(href);
      if (target.origin !== base.origin) continue;

      expect(target.pathname.startsWith(base.pathname), `${source} 链接到站点路径之外的 ${href}`).toBe(true);
      const anchor = decodeURIComponent(target.hash.slice(1));
      target.hash = '';
      if (anchor) {
        expect(documents.get(target.href)?.anchors, `${source} 链接到 ${href}`).toContain(anchor);
      }
      if (target.href !== source || !anchor) linkTargets.add(target.href);
    }
  }

  for (const href of linkTargets) {
    const response = await request.get(href);
    expect(response.status(), href).toBe(200);
  }
});

test('各页面的 SEO 标签符合预览或正式发布设置', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const robots = page.locator('meta[name="robots"]');
  const canonical = page.locator('link[rel="canonical"]');
  const socialUrl = page.locator('meta[property="og:url"]');

  for (const route of routes) {
    await page.goto(route);
    await expect(page.locator('meta[name="description"]')).toHaveAttribute('content', /\S/);
    if (siteUrl) {
      const expected = new URL(route, siteUrl).href;
      await expect(canonical).toHaveAttribute('href', expected);
      await expect(socialUrl).toHaveAttribute('content', expected);
      await expect(page.locator('meta[name="robots"][content*="noindex" i]')).toHaveCount(0);
    } else {
      await expect(robots).toHaveAttribute('content', /\bnoindex\b/i);
      await expect(canonical).toHaveCount(0);
    }
  }

  const missing = await page.goto(missingRoute);
  expect(missing.status()).toBe(404);
  await expect(page.getByRole('heading', { name: '页面未找到', level: 1 })).toBeVisible();
  await expect(robots).toHaveAttribute('content', /\bnoindex\b/i);
});

test('robots.txt 与 XML 站点地图只开放正式发布的页面', async ({ page, request }) => {
  const robotsResponse = await request.get('robots.txt');
  expect(robotsResponse.status()).toBe(200);
  const robotsLines = (await robotsResponse.text()).split(/\r?\n/).map((line) => line.trim());
  expect(robotsLines).toContain('User-agent: *');

  const index = await request.get('sitemap-index.xml');
  const sitemap = await request.get('sitemap-0.xml');
  if (!siteUrl) {
    expect(robotsLines).toContain('Disallow: /');
    expect(robotsLines.some((line) => line.startsWith('Sitemap:'))).toBe(false);
    expect(index.status()).toBe(404);
    expect(sitemap.status()).toBe(404);
    return;
  }

  expect(robotsLines).toContain(`Sitemap: ${new URL('sitemap-index.xml', siteUrl).href}`);
  expect(robotsLines).not.toContain('Disallow: /');
  expect(index.status()).toBe(200);
  expect(sitemap.status()).toBe(200);

  const parsed = await page.evaluate((xmlSources) => xmlSources.map((xmlSource) => {
    const xml = new DOMParser().parseFromString(xmlSource, 'application/xml');
    return {
      root: xml.documentElement.localName,
      locations: Array.from(xml.getElementsByTagNameNS('*', 'loc'), (element) => element.textContent.trim()),
    };
  }), [await index.text(), await sitemap.text()]);

  expect(parsed[0]).toEqual({
    root: 'sitemapindex',
    locations: [new URL('sitemap-0.xml', siteUrl).href],
  });
  expect(parsed[1].root).toBe('urlset');
  expect(parsed[1].locations.sort()).toEqual(routes.map((route) => new URL(route, siteUrl).href).sort());
});

test('首页操作和功能方块进入对应的独立页面', async ({ page, baseURL }) => {
  await page.goto('./');
  await page.locator('.hero .primary').click();
  await expect(page).toHaveURL(new URL('quickstart/', baseURL).href);

  await page.goBack();
  await page.locator('.hero .secondary').click();
  await expect(page).toHaveURL(new URL('docs/', baseURL).href);

  await page.goBack();
  const cards = page.locator('.feature-grid .feature-card');
  await expect(cards).toHaveCount(4);
  for (const destination of ['docs/workbench/', 'docs/knowledge/', 'docs/tools/', 'docs/models/']) {
    const target = new URL(destination, baseURL);
    await page.locator(`.feature-card[href='${target.pathname}']`).click();
    await expect(page).toHaveURL(target.href);
    await expect(page.locator(`.doc-nav a[href='${target.pathname}']`)).toHaveAttribute('aria-current', 'page');
    await page.goBack();
  }
});

test('键盘可从跳过链接移动到正文', async ({ page }) => {
  await page.goto('./');
  const skipLink = page.locator('a[href="#main"]');
  await page.keyboard.press('Tab');
  await expect(skipLink).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
});

test('手机菜单可用键盘打开，并在 Escape 后归还焦点', async ({ page, baseURL }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('./');
  const menu = page.locator('#menu-button');
  const navigation = page.locator('#site-nav');
  const firstLink = navigation.getByRole('link', { name: '快速开始' });
  await expect(navigation).toBeHidden();
  for (let stop = 0; stop < 4; stop += 1) await page.keyboard.press('Tab');
  await expect(menu).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(menu).toHaveAttribute('aria-expanded', 'true');
  await expect(navigation).toBeVisible();
  await expect(firstLink).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(navigation.getByRole('link', { name: '技术文档' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(menu).toHaveAttribute('aria-expanded', 'false');
  await expect(menu).toBeFocused();
  await expect(navigation).toBeHidden();

  await page.keyboard.press('Enter');
  await expect(firstLink).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(new URL('quickstart/', baseURL).href);
  await expect(navigation).toBeHidden();
});

test('主题首次跟随系统，手动选择跨页面和刷新保留', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.goto('./');
  const root = page.locator('html');
  await expect(root).toHaveAttribute('data-theme', 'dark');
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#0b1018');

  await page.emulateMedia({ colorScheme: 'light' });
  await expect(root).toHaveAttribute('data-theme', 'light');
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#f3f7fa');
  const toggle = page.locator('#theme-toggle');
  await toggle.press('Enter');
  await expect(root).toHaveAttribute('data-theme', 'dark');
  await expect(toggle).toHaveAttribute('aria-pressed', 'true');

  await page.goto('docs/knowledge/');
  await expect(root).toHaveAttribute('data-theme', 'dark');
  await page.reload();
  await expect(root).toHaveAttribute('data-theme', 'dark');
});

test('首页和快速开始写入真实浏览器剪贴板', async ({ page, context, baseURL }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(baseURL).origin });
  await page.goto('./');
  const homepageCopy = page.locator('[data-copy="hero-install-command"]');
  await homepageCopy.click();
  await expect(homepageCopy.locator('..').getByRole('status')).toHaveText('已复制');
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('uv sync');

  await page.goto('quickstart/');
  const guideCopy = page.locator('[data-copy="install-command"]');
  await guideCopy.click();
  await expect(guideCopy.locator('..').getByRole('status')).toHaveText('已复制');
  const expected = (await page.locator('#install-command').textContent()).trim();
  const actual = await page.evaluate(() => navigator.clipboard.readText());
  expect(actual.replace(/\r\n/g, '\n')).toBe(expected);
  expect(actual).toContain('uv run sk init');
});

test('两个动图可暂停，系统减少动态效果时默认静态', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('./');
  const images = page.locator('[data-motion-src]');
  const motionButton = page.locator('#motion-button');
  await expect(images).toHaveCount(2);
  await expect(motionButton).toHaveText('播放动图');
  const posters = await images.evaluateAll((entries) => entries.map((image) => image.src));
  for (const [index, poster] of posters.entries()) {
    await expect(images.nth(index)).toHaveJSProperty('src', poster);
    await expect.poll(() => images.nth(index).evaluate((image) => image.naturalWidth)).toBeGreaterThan(0);
  }

  await motionButton.press('Enter');
  await expect(motionButton).toHaveText('暂停动图');
  const animations = await images.evaluateAll((entries) => entries.map((image) => new URL(image.dataset.motionSrc, location.href).href));
  for (const [index, animation] of animations.entries()) {
    expect(animation).not.toBe(posters[index]);
    await expect(images.nth(index)).toHaveJSProperty('src', animation);
    await expect.poll(() => images.nth(index).evaluate((image) => image.naturalWidth)).toBeGreaterThan(0);
  }

  await motionButton.click();
  await expect(motionButton).toHaveText('播放动图');
  for (const [index, poster] of posters.entries()) {
    await expect(images.nth(index)).toHaveJSProperty('src', poster);
  }

  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.reload();
  await expect(motionButton).toHaveText('暂停动图');
  for (const [index, animation] of animations.entries()) {
    await expect(images.nth(index)).toHaveJSProperty('src', animation);
  }
});

for (const viewport of viewports) {
  for (const colorScheme of ['light', 'dark']) {
    test(`${viewport.name} ${colorScheme} 首页重排及页面宽度`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.emulateMedia({ colorScheme, reducedMotion: 'reduce' });

      await page.goto('./');
      await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme);
      const intro = await page.locator('.hero-copy').boundingBox();
      const recording = await page.locator('.runtime-figure').boundingBox();
      const cardRows = await page.locator('.feature-grid .feature-card').evaluateAll((cards) =>
        [...new Set(cards.map((card) => Math.round(card.getBoundingClientRect().top)))].length,
      );
      if (viewport.name === 'desktop') {
        expect(intro.x + intro.width).toBeLessThanOrEqual(recording.x + 1);
        expect(cardRows).toBe(1);
      } else {
        expect(intro.y + intro.height).toBeLessThanOrEqual(recording.y + 1);
        expect(cardRows).toBeGreaterThan(1);
      }
      await page.screenshot({ path: testInfo.outputPath('homepage.png'), fullPage: true });

      for (const route of ['./', 'quickstart/', 'docs/', 'docs/tools/', 'docs/architecture/overview/']) {
        await page.goto(route);
        const dimensions = await page.evaluate(() => ({
          full: document.documentElement.scrollWidth,
          viewport: document.documentElement.clientWidth,
        }));
        expect(dimensions.full, route).toBeLessThanOrEqual(dimensions.viewport);
      }
    });
  }
}

for (const colorScheme of ['light', 'dark']) {
  test(`${colorScheme} 各类页面通过 axe 无障碍检查`, async ({ page }) => {
    await page.emulateMedia({ colorScheme, reducedMotion: 'reduce' });
    for (const route of ['./', 'quickstart/', 'docs/', 'docs/knowledge/', 'docs/architecture/overview/']) {
      await page.goto(route);
      await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme);
      const result = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
        .analyze();
      expect(result.violations.map(({ id, nodes }) => ({ id, targets: nodes.map((node) => node.target) })), route).toEqual([]);
    }
  });
}
