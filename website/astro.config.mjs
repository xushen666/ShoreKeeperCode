import sitemap from '@astrojs/sitemap';
import { defineConfig } from 'astro/config';

const releaseUrl = process.env.SITE_URL ? new URL(process.env.SITE_URL) : undefined;

export default defineConfig({
  site: releaseUrl?.origin,
  base: releaseUrl?.pathname,
  outDir: releaseUrl ? './dist-release' : './dist',
  integrations: releaseUrl ? [sitemap()] : [],
  output: 'static',
  trailingSlash: 'always',
  devToolbar: { enabled: false },
});
