import { statSync } from 'node:fs';
import { dirname, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { visit } from 'unist-util-visit';
import { documentRoute } from './document-paths.mjs';

const repositoryRoot = fileURLToPath(new URL('../../', import.meta.url));
const github = 'https://github.com/xushen666/ShoreKeeperCode';

function repositoryPath(file) {
  return relative(repositoryRoot, file).split(sep).join('/');
}

function publishedHref(url, source, base) {
  if (!url || url.startsWith('#') || url.startsWith('/') || URL.canParse(url)) {
    return url;
  }
  const pathname = url.split(/[?#]/, 1)[0];
  if (!pathname) return url;
  const target = resolve(dirname(source), decodeURIComponent(pathname));
  const targetPath = repositoryPath(target);
  if (targetPath === '..' || targetPath.startsWith('../')) {
    throw new Error(`文档链接指向仓库范围外：${url}`);
  }
  const suffix = url.slice(pathname.length);
  const directory = statSync(target, { throwIfNoEntry: false })?.isDirectory();
  const document = directory ? `${targetPath}/README.md` : targetPath;
  const route = documentRoute(document);
  if (route) {
    const path = route.split('/').map(encodeURIComponent).join('/');
    return `${base}${path.slice(1)}${suffix}`;
  }
  const encoded = targetPath.split('/').map(encodeURIComponent).join('/');
  return `${github}/${directory ? 'tree' : 'blob'}/main/${encoded}${suffix}`;
}

export function remarkDocuments({ base = '/' } = {}) {
  return (tree, file) => {
    if (!file.path || !documentRoute(repositoryPath(file.path))) return;

    const imageReferences = new Set();
    visit(tree, 'imageReference', (node) => {
      imageReferences.add(node.identifier);
    });
    visit(tree, ['link', 'definition'], (node) => {
      if (node.type === 'definition' && imageReferences.has(node.identifier)) return;
      node.url = publishedHref(node.url, file.path, base);
    });

    visit(tree, 'code', (node, index, parent) => {
      if (node.lang !== 'mermaid') return;
      parent.children[index] = {
        type: 'paragraph',
        data: { hName: 'pre', hProperties: { 'data-mermaid-source': true } },
        children: [{ type: 'text', value: node.value }],
      };
    });
  };
}
