import { siteHref } from '../site.js';

export function GET({ site }) {
  const rules = site
    ? `Allow: /\nSitemap: ${new URL(siteHref('/sitemap-index.xml'), site)}`
    : 'Disallow: /';

  return new Response(`User-agent: *\n${rules}\n`, {
    headers: { 'content-type': 'text/plain; charset=utf-8' },
  });
}
