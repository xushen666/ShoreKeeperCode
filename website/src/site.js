export const projectName = 'ShoreKeeperCode';
export const repository = 'https://github.com/xushen666/ShoreKeeperCode';

export function siteHref(path) {
  return `${import.meta.env.BASE_URL}${path.replace(/^\//, '')}`;
}

export const topics = [
  { slug: 'workbench', title: '工作台与命令', summary: '选择工作区、恢复会话，了解交互和单次运行入口。', documents: ['guide/workbench', 'architecture/tui', 'architecture/runtime'] },
  { slug: 'models', title: '模型与配置', summary: '选择协议、服务端点与模型，了解配置范围。', documents: ['guide/installation', 'architecture/llm'] },
  { slug: 'knowledge', title: '记忆与知识库', summary: '管理读取授权，导入资料并查看来源。', documents: ['guide/sessions-and-knowledge', 'architecture/memory', 'architecture/rag', 'architecture/dreaming'] },
  { slug: 'tools', title: '工具与权限', summary: '了解哪些操作需要审批，以及怎样运行只读任务。', documents: ['guide/permissions', 'architecture/tools-and-permissions', 'architecture/extensibility'] },
  { slug: 'operations', title: '架构与排障', summary: '检查后台连接、定位运行失败和查看协议。', documents: ['guide/troubleshooting', 'architecture/overview', 'architecture/observability', 'architecture/ipc-and-events'] },
];

export const installCommands = [
  `git clone ${repository}.git`,
  `cd ${projectName}`,
  'uv sync',
  'uv run sk init',
  'uv run sk',
];

export const features = [
  { topic: 'workbench', stage: 'S8.6', title: '终端工作台', text: '切换项目和会话，在终端查看对话、任务和工具动作。' },
  { topic: 'knowledge', stage: 'S8.5', title: '记忆与证据', text: '在授权范围内检索过往会话和导入资料，打开可用引用来源。' },
  { topic: 'tools', stage: 'S13', title: '工具审批', text: '审阅待写入内容后决定是否允许。单次 CLI 任务可设为只读。' },
  { topic: 'models', stage: 'S13', title: '双协议模型', text: '支持 Anthropic 原生与 OpenAI 兼容端点，按需配置模型。' },
];
