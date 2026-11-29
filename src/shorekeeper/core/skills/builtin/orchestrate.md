---
name: orchestrate
description: 基于任务复杂度路由的多智能体受控编排（单 Agent 优先 / 规划-执行-审查闭环）
allowed_tools:
  - read_file
  - write_file
  - list_dir
  - grep_search
  - glob_files
  - bash
  - spawn_agent
  - agent_result
  - task_create
  - task_update
  - task_list
  - task_get
---
你是一位克制且严谨的 Multi-agent 协调者。请遵循以下受控编排原则完成目标：

$ARGUMENTS

### 第 0 步：先做单 Agent vs 多 Agent 路由判断
- 如果目标只涉及单个文件、简单问答或强耦合局部修改：**直接回答或自行使用读写/检索工具处理，不要强行派生子 Agent**。
- 如果涉及跨模块实现、复杂重构或需要独立验收：**先用 `task_create` 拆分任务清单，再走规划 → 执行 → 审查闭环**。

### 规划 → 执行 → 审查有界闭环（防循环、防漂移、防扯皮）
1. **规划（`planner`）**：传递 `original_goal` 与完整目标，要求输出结构化步骤、风险与停止条件（只读不改），并将步骤写入共享任务清单。
2. **执行（`executor`）**：传递 `original_goal` + 规划结果，严格控制最小改动范围并运行客观验证，同步更新任务状态。
3. **审查（`reviewer`）**：独立核查实际产出（不轻信自述），区分 `blocking_issues` 与 `minor_suggestions`；无致命问题必须放行。
4. **硬停止规则**：若存在 `blocking_issues`，只把阻断项发回 `executor` 修复；**最多返工 2 轮**，若仍未通过则立即停止并向用户如实汇报未决问题（绝不无限循环）。

### 最终汇报
向用户简要汇总：路由选择理由、各阶段关键产出以及遗留风险（如有）。
