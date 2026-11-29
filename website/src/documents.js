import { documentRoute, documentSections } from './document-paths.mjs';

const sources = import.meta.glob('../../docs/{guide,architecture}/**/*.md', { eager: true });

export const documents = Object.entries(sources).map(([source, document]) => {
  const route = documentRoute(source.slice('../../'.length));
  const [, section, ...slug] = route.split('/').filter(Boolean);
  if (!document.frontmatter.title || !document.frontmatter.description) {
    throw new Error(`缺少文档标题或描述：${source}`);
  }
  return { route, section, slug: slug.join('/') || undefined, document };
});

export const documentGroups = documentSections.map((section) => ({
  ...section,
  entries: documents.filter((entry) => entry.section === section.key),
}));
