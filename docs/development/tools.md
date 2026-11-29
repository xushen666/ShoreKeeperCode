# 增加一个内置工具

以 `read_file` 为例。模型只给文件路径，工具必须先有可校验的参数结构，并清楚返回读到了什么。下面用一个只处理字符串的例子复现同一结构。

## 写参数和返回值

在自己的开发分支给 `src/shorekeeper/core/tools/builtin/` 增加 `label.py`。以下函数只输出带标签的输入。

```python
from pydantic import BaseModel

from shorekeeper.core.tools.base import BaseTool, ToolResult


class LabelParams(BaseModel):
    label: str


class LabelTool(BaseTool):
    name = "show_label"
    description = "原样显示短标签"
    params_model = LabelParams
    input_schema = LabelParams.model_json_schema()

    # 将已校验的标签转换成模型可以读取的文本结果。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        args = LabelParams.model_validate(params)
        return ToolResult(content=f"标签：{args.label}")
```

`AgentRunner._build_registry` 组装已知工具。在该处导入并用已有的 `registry.register(...)` 方式登记 `LabelTool()`。在 `DEFAULT_POLICIES` 按任务所需声明策略。仅处理输入字符串、没有额外数据访问的示例可以用 `ToolPolicy(default=PermissionDecision.ALLOW)`。若以后要读写文件，权限、路径和只读模式的判定须根据新行为重新核对。 [Runner](../../src/shorekeeper/core/runner.py) · [策略](../../src/shorekeeper/core/permissions/policy.py)

## 沿工具入口验证

从仓库根运行 `uv run pytest tests/unit/test_tool_registry.py tests/unit/test_permission_policy.py -q`，验证既有注册和策略行为。新增工具的测试可沿 [工具注册测试](../../tests/unit/test_tool_registry.py) 的方式注册真实工具。提供 `{"label": "amber"}` 时断言结果为 `标签：amber`，提供缺失字段时断言注册表返回参数错误。测试完成后，用新启动的守护进程和临时项目检查实际工具记录。

完整路径和可重试边界见 [工具与权限](../architecture/tools-and-permissions.md)。若行为只需要追加一段指令并限制现有工具，可以从 [Skills](skills.md) 开始。
