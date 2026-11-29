# 添加一个只读 Skill

在已经登记的临时项目根目录创建 `.shorekeeper/skills/read-entry.md`。这个例子把文件名作为参数，工具名单只给读取文件所需的能力。

```markdown
---
name: read-entry
description: 从给定文件中说明项目入口
allowed_tools: [read_file]
---

读取下面参数指定的相对路径。根据文件说明入口，只读检查。

$ARGUMENTS
```

在绑定该项目的工作台会话中输入 `/read-entry README.md`。预期斜杠补全显示该项，模型能看到渲染后的参数。在工具记录核对它读取了哪些文件。后续的普通消息不保留本轮的 Skill 工具名单。

`SkillLoader` 依次按项目、用户、内置位置查找同名文件。省略 `allowed_tools`、写空列表和写具体名单具有不同含义。空列表会禁用本轮工具。格式或名单类型无效时加载会报错。 [加载器](../../src/shorekeeper/core/skills/loader.py) · [S7.5 权限验收](../stages/s7.5.md)

在源码仓库根运行 `uv run pytest tests/unit/test_skill_loader.py -q`。可以同时核对参数替换、项目覆盖和非法名单。想让 Skill 引导角色协作，可读 [多 Agent](../architecture/multi-agent.md) 中的 `/orchestrate` 链路。
