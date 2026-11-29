export const documentSections = [
  { key: 'guide', title: '用户指南' },
  { key: 'architecture', title: '技术架构' },
];

export function documentRoute(file) {
  const [root, section] = file.split('/');
  if (root !== 'docs' || !documentSections.some(({ key }) => key === section) || !file.endsWith('.md')) {
    return undefined;
  }
  const stem = file.slice(0, -3).replace(/\/(?:README|index)$/i, '');
  return `/${stem}/`;
}
