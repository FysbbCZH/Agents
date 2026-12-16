---
name: agent-collab
description: 指导主 Agent 通过 agent-collab MCP 调度辅助 Agent（如 DeepSeek Harness）执行子任务、实时观测进度、核验客观变更与差异告警，并组织返工或回滚的标准协作流程。
---

# 多 Agent 协作规范（Host Orchestrator SOP）

当你需要把明确的子任务委派给辅助 Agent（如 `deepseek`）执行时，按以下流程操作：

## 1. 派发前准备
1. 调用 `list_workers(check_health=True)` 确认目标辅助 Agent 可用。
2. 合理选择推理深度与超时参数：
   - 常规功能开发/修复：`reasoning_effort="medium"`（默认），`timeout_sec=600`，`idle_timeout_sec=120`。
   - 简单小改/文档修改：`reasoning_effort="low"`，提速明显。
   - 复杂算法/架构重构：`reasoning_effort="high"`，`timeout_sec=900`。
3. 编写清晰的 `plan_markdown`，必须包含：
   - **目标**：要完成什么功能或修复什么问题。
   - **范围与上下文**：涉及的关键文件路径、接口约定。
   - **验收标准**：明确怎样算完成（例如需要通过哪些测试命令、边界条件是什么）。
   - **目录约束**：非项目本体的临时脚本或数据放入 `<workspace>/.agents/<worker>/`（框架也会自动注入该约束）。

## 2. 异步派发与进度观测
1. 调用 `dispatch_task(...)` 获取 `task_id`。
2. 循环调用 `wait_task(task_id, wait_sec=30)` 等待执行结束，同时观察返回的实时进度字段：
   - `rounds[-1].step` / `tool_call_count`：步数和工具调用是否在持续推进。
   - `rounds[-1].last_tool` / `last_tool_desc`：辅助 Agent 当前正在执行什么操作。
   - `rounds[-1].usage`：累计 Token 与缓存复用统计。
3. 若发现方向明显跑偏或陷入无效循环，可调用 `cancel_task(task_id)` 及时中止；框架内置 `idle_timeout_sec` 也会在长时间无输出时自动熔断。

## 3. 双轨验证（严禁只看自报摘要）
当任务进入 `awaiting_review`（或即使触发 `timeout` 但已产生文件改动）时：
1. **核对客观变更与差异告警**：
   - 检查 `rounds[-1].changes` 中的 `created / modified / deleted` 与 `agent_artifacts_*`。
   - 重点查看 `rounds[-1].changes.discrepancies`（框架自动标出的漏报改动或不存在路径）。
2. **审查 Diff**：调用 `get_task_diff(task_id, file_path=...)` 逐个审阅关键文件改动。
3. **独立验证**：在主 Agent 侧运行必要的测试、构建或静态检查确认功能无误。

## 4. 返工、回滚或验收
- **发现问题需要修改**：调用 `request_revision(task_id, feedback_markdown)`，复用原会话针对性修复（同一任务建议最多返工 **3 轮**）。
- **某轮改坏需要撤销（支持非 Git 项目）**：调用 `rollback_round(task_id, round_number)` 一键将项目业务文件恢复到该轮执行前快照，然后再重新派发或接管。
- **验证通过**：调用 `accept_task(task_id)` 关闭任务并清理快照缓存，向用户汇报最终结果。
- **跨会话恢复**：若 MCP Server 重启，可先调用 `list_workspace_tasks(workspace)` 找到历史 `task_id`，再调用 `load_task(workspace, task_id)` 恢复审查或返工。
