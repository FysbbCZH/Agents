---
name: agent-collab
description: 指导主 Agent 通过 agent-collab MCP 调度辅助 Agent（如 DeepSeek Harness）执行子任务、实时观测进度、核验客观变更与差异告警，并组织返工或回滚的标准协作流程。
---

# 多 Agent 协作规范（Host Orchestrator SOP）

## 0. 派发前路由决策（省资源与降延迟原则）
启动辅助 Agent 存在固定冷启动成本（约 6K+ 系统提示词/工具定义 tokens + 快照与交接开销），**并非所有任务都应委派**。请先按以下门槛判断：

- **主 Agent 直接执行（不派发）**：
  - 预计 ≤ 3 步、改动 ≤ 1 个文件的小修改（如改几行配置、修显而易见的拼写/单行 Bug）。
  - 纯 Git 操作（`status / add / commit / push`）、安装依赖、单条状态查询等运维命令。
  - 需要访问工作区外敏感路径或凭据的操作（如 `~/.ssh`、全局配置）。
- **委派给辅助 Agent 执行**：
  - 独立功能开发、多文件重构、补全成套单元测试、或需要大量读取源码与反复运行排错的任务（预计 ≥ 5~10 步）。
  - 会产生大量中间日志/探索噪声的工作，适合隔离在辅助 Agent 的独立上下文中，只将最终客观 Diff 与结果摘要回传主 Agent。

## 1. 派发前准备
1. 调用 `list_workers(check_health=True)` 确认目标辅助 Agent 可用，并查看其返回的 `default_model`、`default_reasoning_effort` 与推荐参数。
2. 合理选择推理深度与超时参数：
   - **常规/复杂功能开发与重构**：`deepseek` 默认使用 `reasoning_effort="high"`（默认 `deepseek-flash` 模型不支持 `"medium"`，若传入会自动映射为 `"high"`），`timeout_sec=600`（超大型任务可设为 `900`），`idle_timeout_sec=120`。
   - **简单小改/文档修改**：`reasoning_effort="low"`，可明显提速并减少思考输出。
3. 编写清晰的 `plan_markdown`，必须包含：
   - **目标**：要完成什么功能或修复什么问题。
   - **范围与上下文**：涉及的关键文件路径、接口约定。
   - **明确沙箱友好的验收命令**：直接给出可直接运行的本地虚拟环境命令（如 `.venv/bin/python -m pytest -q`、`.venv/bin/python -m pytest tests/test_xxx.py -q`），**避免让辅助 Agent 摸索 `uv run`**（框架同时会自动将 `UV_CACHE_DIR` 等缓存重定向至工作区内可写目录，并在提示词中注入本地虚拟环境提示）。
   - **目录约束**：非项目本体的临时脚本或数据放入 `<workspace>/.agents/<worker>/`（框架也会自动注入该约束）。
4. **作用域白名单（`allowed_paths`）与无冲突并行派发**：
   - 当有多个互不依赖且改动文件无重叠的模块/任务时，**优先并行派发**以大幅压缩总耗时（可减少 20%~30% 墙钟时间）。
   - 在同一工作区并行派发多个写任务时，**必须为每个并发写任务分别传入互不重叠的 `allowed_paths`**（工作区相对文件/目录列表，例如任务 A 传 `["src/llm", "tests/test_llm.py"]`，任务 B 传 `["src/task", "tests/test_task.py"]`）。
   - 框架会自动校验冲突（重叠或未声明白名单时自动拦截）、在 Diff 与差异校验时自动隔离兄弟任务变更，并在需要 `rollback_round` 时保护并行兄弟任务不被误伤。只读任务（`policy="read-only"`）可与任意任务无约束并行。

## 2. 异步派发与进度观测
1. 单任务或无冲突多任务连续调用 `dispatch_task(...)` 获取 `task_id`；**建议传入简短的英文 `slug`**（2~5 个小写单词，连字符分隔，如 `"add-auth-session"`），框架会自动生成 `<slug>-<YYYYMMDD-HHMMSS>-<8位哈希>` 作为 `task_id` 与 `.agents/.agent-collab/tasks/` 下的目录名，方便人工排查（省略时自动从 `title` 提取）。
2. **减少无效轮询，按体量拉大等待间隔**：
   - 单任务：调用 `wait_task(task_id, wait_sec=60)`；预计耗时 3~5 分钟的中大型任务建议设为 `wait_sec=60~90`（小任务可用 `30`），以大幅减少主 Agent 轮询轮次与上下文开销。
   - **并行多任务（推荐）**：调用 `wait_tasks(task_ids=[...], wait_sec=60~90, return_when="first_completed")`（省略 `task_ids` 时自动监听全部运行中任务）。任一任务率先完成即刻唤醒，主 Agent 可立刻审查验收先完成的任务，同时其余任务继续在后台运行，实现流水线并行。
   - `wait_task` / `wait_tasks` 在运行中默认返回紧凑进度（`elapsed_sec`、`step`、`tool_call_count`、`last_tool`、`last_tool_desc`、`usage.cache_hit_rate`）；如需查看全部历史轮次原始字段，可传 `compact=False`。
3. 若发现方向明显跑偏或陷入无效循环，可调用 `cancel_task(task_id)` 及时中止；框架内置 `idle_timeout_sec` 也会在长时间无输出时自动熔断。

## 3. 双轨验证（严禁只看自报摘要）
当任务进入 `awaiting_review`（或即使触发 `timeout` 但已产生文件改动）时：
1. **核对客观变更与差异告警**：
   - 检查 `latest_round.changes` 中的 `created / modified / deleted` 与 `agent_artifacts_*`。
   - 重点查看 `latest_round.changes.out_of_scope_changes`（若声明了 `allowed_paths` 却触碰白名单外文件）以及 `latest_round.changes.discrepancies`（漏报改动、越界修改或不存在路径）。并行模式下可顺手确认 `excluded_concurrent_changes` 均归属兄弟任务。
2. **审查 Diff**：调用 `get_task_diff(task_id, file_path=...)` 逐个审阅关键文件改动。
3. **独立验证**：在主 Agent 侧运行必要的测试、构建或静态检查确认功能无误。

## 4. 返工、回滚或验收
- **发现问题需要修改**：调用 `request_revision(task_id, feedback_markdown)`，复用原会话针对性修复（同一任务建议最多返工 **3 轮**）。
- **某轮改坏需要撤销（支持非 Git 项目与并行安全隔离）**：调用 `rollback_round(task_id, round_number)` 一键将项目业务文件恢复到该轮执行前快照（并行模式下会自动排除兄弟任务领地，仅回滚本任务作用域），然后再重新派发或接管。
- **验证通过**：调用 `accept_task(task_id)` 关闭任务并清理快照缓存，向用户汇报最终结果。
- **跨会话恢复**：若 MCP Server 重启，可先调用 `list_workspace_tasks(workspace)` 找到历史 `task_id`，再调用 `load_task(workspace, task_id)` 恢复审查或返工。

## 5. 与 `dev-by-spec` 规范开发流程联用
本框架同时内置了 `dev-by-spec-make`、`dev-by-spec`、`dev-by-spec-coding` 规范驱动开发技能，联用时必须严格区分阶段边界：

1. **禁止派发阶段**：`$dev-by-spec-make`（写/改 `specs/`）与 `$dev-by-spec`（读规范、查冲突、同步 `.agents/plans/`）必须由主 Agent 亲自完成，严禁派发给辅助 Agent。
2. **推荐派发阶段**：仅在工程师明确批准 Plan、进入 `$dev-by-spec-coding` 并通过 `verify_spec_baseline.py` 复核且生成 `.agents/tasks/*.task.md` 之后，将核心编码/测试 Task 委派给辅助 Agent；对于批次中「涉及的文件」完全无交集且无依赖关系的 Task，推荐携带各自 `allowed_paths` 并行派发并用 `wait_tasks` 流水线验收。
3. **防越界验收**：派发时在 `allowed_paths` 与 `plan_markdown` 中严格限定允许改动的文件，并显式禁止修改 `specs/`、`.agents/plans/`、`.agents/tasks/`；收尾时核查客观变更（含 `out_of_scope_changes` 与 `agent_artifacts_*`），确保辅助 Agent 未越界改动规范或状态文件。
