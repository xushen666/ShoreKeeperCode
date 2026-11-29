import sitemap from '@astrojs/sitemap';
import { defineConfig } from 'astro/config';
import { remarkDocuments } from './src/remark-documents.mjs';

const releaseUrl = process.env.SITE_URL ? new URL(process.env.SITE_URL) : undefined;
const base = releaseUrl?.pathname ?? '/';

export default defineConfig({
  site: releaseUrl?.origin,
  base,
  outDir: releaseUrl ? './dist-release' : './dist',
  integrations: releaseUrl ? [sitemap()] : [],
  output: 'static',
  trailingSlash: 'always',
  markdown: { remarkPlugins: [[remarkDocuments, { base: `${base.replace(/\/$/, '')}/` }]] },
  devToolbar: { enabled: false },
});
