---
title: 记忆与知识库
description: 管理个人与项目资料的读取授权，导入文档、查看引用来源并审核记忆建议。
---

## 设置会话读取范围

在工作台按 `Ctrl+K` 或输入 `/knowledge`，打开「授权设置」。个人记忆与资料默认可供会话读取，首次在已绑定项目的会话使用时也会授予项目范围读取权。可以分别调整「个人记忆和资料」「项目记忆和资料」与「预加载重要偏好」，然后选择「保存会话授权」。界面会显示模型接收端，生成回答时用到的已授权片段可能发给这个接收端。 [工作台与命令](../workbench/) · [知识服务源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/knowledge_service.py)

## 导入和管理资料

1. 选择「个人范围」或当前项目范围。若还未绑定项目，可在工作台按 `Ctrl+B` 将会话归入项目。
2. 打开「资料」，输入本机的 Markdown、TXT 或 PDF 文件路径并选择「导入」。
3. 输入关键词查找资料，或在「记忆」中选择「新增记忆」，保存事实、偏好、决定或经验。

会话中的混合检索结合 SQLite FTS5 词法查询与向量查询。使用前需配置可用的 Embedding 后端。使用远程端点时，在本机设置 `SK_EMBEDDING_API_URL` 和 `SK_EMBEDDING_MODEL_NAME`，然后重启守护进程。 [知识库界面源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/tui/knowledge.py) · [混合检索源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/retrieval/hybrid.py)

## 阅读回答中的来源

可以请工作台「根据我导入的资料解释配置方式，并给出来源」。在需要引用且检索到有效证据时，运行时会检查 `[E1]` 这类证据标识是否符合要求。回答下方的来源条目可打开引用片段，便于核对上下文和回答所据内容。 [引用核验源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/citation_verifier.py)

## 审核记忆建议

打开「待审核」，查看 Dreaming 提交的记忆候选或主题整理建议。选中条目后可以查看详情、编辑支持编辑的内容，再确认或拒绝。管理项目后台记忆时，可另外查看授权设置中的「项目后台记忆」。 [知识库界面源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/tui/knowledge.py)
