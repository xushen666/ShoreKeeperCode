# S8.6 前端参考调研

查阅日期为 2026-11-25。调研使用上游仓库源码、依赖清单、许可证、官方产品文档和官方演示。以下设计取舍是对 ShoreKeeperCode 的推断。各项目的源码位置以注明的分支或提交为准，第三方体验未在本机安装运行。

## Agent 客户端源码

| 参考项目 | 已核查的实现 | 可迁移的设计与接入边界 |
| --- | --- | --- |
| `sinply/dsh-tui` `0.1.7` 与 DeepSeek Harness `7248b5e` | 第三方维护者以 TypeScript、pi-tui 和 Cordis 配置接入一个已配置 Agent。公开文档呈现耐久会话、流式 Markdown、注入上下文和可折叠工具卡。上游历史包将终端输入和展示放在 TUI，Agent 生命周期和持久化留在服务层。其公开包文档描述按追加事件恢复历史、按工具提供的显示语义选择卡片、用 FIFO 模态队列处理多类问题，并在模型容量未知时显示明确状态。上游删除 TUI 的提交和第三方接入配置均已打开核查。 [第三方包与依赖](https://github.com/sinply/dsh-tui/blob/main/package.json) · [Cordis 配置](https://raw.githubusercontent.com/sinply/dsh-tui/main/cordis.patch.yml) · [上游历史包](https://github.com/deepseek-ai/deepseek-harness/tree/7248b5e/packages/ui/tui) · [上游删除提交](https://github.com/deepseek-ai/deepseek-harness/commit/10bb9cbf4a) | 沿用注入上下文、工具摘要和正文的明确标注。恢复历史时呈现能由持久化事件证明的状态。继续使用项目现有的 SocketClient 和 Core 服务，Cordis 配置属于 DSH 的接入方式。 |
| OpenAI Codex CLI `main` | Rust、Ratatui、Crossterm。`ChatWidget` 消费协议事件，已完成 `HistoryCell` 与流式更新单元分开，历史覆盖层可以同时显示实时尾部。`approval_overlay.rs` 将不同审批请求转换为相应选项，按请求和线程关联，选择产生显式决定事件。目录还将输入覆盖层、恢复选择、Markdown、流式渲染和快捷键分开维护。 [ChatWidget](https://github.com/openai/codex/blob/main/codex-rs/tui/src/chatwidget.rs#L1) · [审批覆盖层](https://github.com/openai/codex/blob/main/codex-rs/tui/src/bottom_pane/approval_overlay.rs#L68) · [界面源码目录](https://github.com/openai/codex/tree/main/codex-rs/tui/src) | 活动消息做原位更新，保持历史的阅读位置。审批按当前会话、运行和请求归属呈现。关闭命令面板或返回历史只改变焦点，审批决定由明确操作产生。具体快捷键由本项目终端兼容性确认。 |
| OpenCode `dev`，`@opencode/tui` `2.4.1` | TypeScript、Solid、OpenTUI。`app.tsx` 根据会话路由和面板状态分配可见宽度，关闭与当前会话不匹配的面板。会话路由读取客户端数据及主题，`ToolPart` 按工具显示类别生成部件，流式 Markdown 配置与重试状态在会话视图处理。官方手册列出多行输入、文件引用、Session 和命令。 [包清单](https://github.com/anomalyco/opencode/blob/dev/packages/tui/package.json) · [应用布局](https://github.com/anomalyco/opencode/blob/dev/packages/tui/src/app.tsx) · [会话路由](https://github.com/anomalyco/opencode/blob/dev/packages/tui/src/routes/session/index.tsx#L2526) · [TUI 手册](https://opencode.ai/docs/cli/tui/) | 详情与会话绑定，窄窗切换到独立视图。常见工具给目标、耗时和完成状态，完整输入输出主动展开。把快捷键、主题和显示行为作为客户端约定，保留 Python 项目的框架和构建上下文。 |
| Zed `main`，`agent_ui` `0.1.0` | Rust、GPUI、ACP。`agent_panel.rs` 将线程、模型配置和工作区动作组织到 Agent Panel。`agent_diff.rs` 监听与变更有关的线程事件，更新工作区中的审查编辑器。官方文档展示对话内文件摘要、审查入口和多文件 Diff，可选择保留或拒绝各段。 [面板源码](https://github.com/zed-industries/zed/blob/main/crates/agent_ui/src/agent_panel.rs) · [Diff 源码](https://github.com/zed-industries/zed/blob/main/crates/agent_ui/src/agent_diff.rs) · [Agent Panel 手册](https://zed.dev/docs/ai/agent-panel#reviewing-changes) | 对话保留变更摘要，独立审查视图保留会话和来源上下文。逐段应用或撤销依赖项目有可靠的 Diff 来源、所有权与授权语义，原型只表达交互位置。 |

`sinply/dsh-tui` 的 `src/` 和 `LICENSE` 文件页在当前浏览环境无法读取。以上关于第三方包的结论限于其公开说明、`package.json` 和 `cordis.patch.yml`，关于历史实现的说明限于 DeepSeek 官方历史包文档。

## 专业工具界面

| 产品 | 官方界面证据 | 用于本项目的交互 |
| --- | --- | --- |
| Linear | 产品首页的事项工作区按导航、对象标题、活动和元数据安排阅读层级。Display options 说明不同列表可选择显示的属性、排序和分组。 [产品演示](https://linear.app/) · [Display options](https://linear.app/docs/display-options) | 会话与知识条目使用可扫描的行和稳定字段。当前对象的状态靠近标题，来源和审查详情按需展开。 |
| Raycast | Root Search 在单一输入中实时搜索。Action Panel 随选中对象改变动作，列出主要操作和快捷键，`Esc` 返回上一级。 [产品演示](https://www.raycast.com/) · [Search Bar](https://manual.raycast.com/search-bar) · [Action Panel](https://manual.raycast.com/action-panel) | 命令面板区分全局入口和当前对象动作，共用命令名称。搜索打开即聚焦，键盘可切换结果，退出时回到调用位置。 |
| Zed | 官方产品页展示项目与编辑空间，Agent Panel 手册说明任务在面板流式更新、文件变更汇总后可进入审查。 [产品演示](https://zed.dev/) · [Agent Panel](https://zed.dev/docs/ai/agent-panel) | 有必要同时看代码与对话时使用第二阅读区域。窄窗用页面切换，并保留返回位置。 |
| Ghostty | 官方文档区分终端应用可调用的能力与终端自己的窗口、标签和分屏。支持亮暗主题，1.4.0 发布说明明确记录 Kitty 图形动画支持。 [功能概览](https://ghostty.org/docs/features) · [主题](https://ghostty.org/docs/features/theme) · [1.4.0 发布说明](https://ghostty.org/docs/install/release-notes/1-4-0) | 角色状态以文字为标准入口。高级图形按终端能力独立验证，保持命令、键盘导航与内容完整。 |
| Codex 桌面端与 CLI | 官方桌面端发布文档展示项目分组、按会话组织任务、会话内 Diff 和在编辑器打开变更。CLI 研究另见上表的 `ChatWidget` 和审批源码。 [桌面端官方演示](https://openai.com/index/introducing-the-codex-app/) | 任务上下文按项目和会话组织。桌面候选可并排讨论与阅读证据，终端候选将详情放在同一会话的次级视图。 |

## 设计与技术取舍

- **单栏对话方向。** 借鉴 Codex CLI 的稳定历史和 DSH 的全屏对话。常驻输入、工具摘要、当前审批和取消始终可达，使用命令搜索切换会话和记忆页面。优先验证窄终端翻阅历史时收到实时输出，以及键盘完成审批后恢复编辑焦点。
- **可切换侧栏方向。** 借鉴 OpenCode 的按会话呈现详情和 Linear 的对象列表布局。会话正文保持默认入口，用户可打开会话导航或活动详情。验证关闭侧栏后焦点和选择保持，窗口宽度下降时能通过同一命令打开独立视图。
- **工作区方向。** 借鉴 Zed 和 Codex 桌面的并排证据审查。项目、会话与来源对象保有独立导航和可返回位置，适用于持续检查代码、Diff 或来源的工作。验证项目切换不会保留上一工作区的审批、文档证据或记忆内容。
- **终端图形。** 原生终端能力随宿主、版本和复用器而异。Windows Terminal 1.22 正式版公开支持 Sixel，Ghostty 1.4.0 公开支持 Kitty 图形动画。WSL 内的程序仍通过实际使用的终端宿主显示。`NO_COLOR` 和低色深下以文本与符号保持信息，Unicode 与 Braille 另需验证字体、字符宽度和中文混排。 [Windows Terminal 发布说明](https://devblogs.microsoft.com/commandline/windows-terminal-preview-1-23-release/) · [Kitty 图形协议](https://sw.kovidgoyal.net/kitty/graphics-protocol/) · [NO_COLOR 约定](https://no-color.org/)

| 技术候选 | 可验证的接入路径 | 决策证据 |
| --- | --- | --- |
| 继续使用 Textual | 客户端用现有 Python SocketClient，Textual `run_test`/Pilot 验证真实键盘，snapshot 验证窄宽窗口。 | 记录 60×18、80×24、120×36 的可读性和焦点。测长输出流中的重绘和滚动。 [Textual 测试](https://textual.textualize.io/guide/testing/) |
| Python + PySide6 | 使用 Python 协议客户端，开发 Qt 与 asyncio 的调度桥接。Qt 提供富文本 Markdown 和纯文本编辑组件，Diff 导航仍需实现。 | 验证 IPC 解码、流式视图更新、三平台打包及使用模块的许可。 [Qt Markdown](https://doc.qt.io/qtforpython-6/PySide6/QtGui/QTextDocument.html) · [Qt 文本组件](https://doc.qt.io/qtforpython-6/PySide6/QtWidgets/QPlainTextEdit.html) · [Qt for Python 许可](https://doc.qt.io/qtforpython-6/licenses.html) |
| Tauri + React / TypeScript | React 视图通过 Tauri 宿主消息接入现有 TCP Daemon，Rust 宿主维护客户端连接。Tauri 复用系统 WebView。 | 验证系统 WebView 的渲染和焦点差异、事件订阅及请求关联、打包体积和启动开销。 [Tauri 架构](https://v2.tauri.app/concept/architecture/) |
| Electron + React / TypeScript | 主进程维护现有 TCP 协议，隔离的 preload 桥向 Chromium 渲染进程提供特定请求和事件。 | 验证桥接作用域、后台重连、长日志滚动及空闲内存。相同场景比较 Tauri 和 Qt 的安装体积、冷启动与资源使用。 [Electron 进程模型](https://www.electronjs.org/docs/latest/tutorial/process-model) |

## 源码和品牌素材使用条件

| 来源 | 核查记录 |
| --- | --- |
| `sinply/dsh-tui` | 项目声明 BSD-3-Clause。采用其信息呈现方式，DeepSeek 标记和具体角色资产需另行核查来源和授权。 [项目许可声明](https://github.com/sinply/dsh-tui#license) |
| OpenAI Codex CLI | 可读的 CLI 仓库采用 Apache-2.0，并附 `NOTICE`。桌面端采用官方产品文档中的交互证据。 [CLI 许可](https://github.com/openai/codex/blob/main/LICENSE) · [NOTICE](https://github.com/openai/codex/blob/main/NOTICE) |
| OpenCode | 根许可与 TUI 包均标注 MIT。参考会话布局和工具展示行为。 [MIT 许可](https://github.com/anomalyco/opencode/blob/dev/LICENSE) |
| Zed | 根仓库含 Apache 与 GPL 许可文件，所审查的 `agent_ui` 包具体标注 `GPL-3.0-or-later`。保留交互参考，项目独立实现 UI。 [包许可字段](https://github.com/zed-industries/zed/blob/main/crates/agent_ui/Cargo.toml#L1) |

本阶段仅记录公开实现和设计取舍。第三方界面、图标、角色立绘、像素图和动画素材的公开发布须确认具体素材的授权范围，设计稿以原创符号和状态表现作为交付依据。

原型设计与审查记录见 [S8.6 阶段文档](../../stages/s8.6.md)。
