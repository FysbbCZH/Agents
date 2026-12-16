"""主 Agent MCP Server 入口（基于 MCPServer）。"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from agent_collab.controller.manager import TaskManager
from agent_collab.models import ExecutionPolicy

mcp = MCPServer(
    name="agent-collab",
    instructions=(
        "多 Agent 协作调度服务。主 Agent 可通过本工具将子任务派发给已注册的辅助 Agent（如 deepseek），"
        "实时观测执行步数、工具调用与 Token 消耗，查看客观探测到的项目文件变更、Diff 与差异告警，"
        "并支持基于同一会话发起返工或按轮次一键回滚（兼容非 Git 项目）。"
    ),
)

_manager = TaskManager()


def _to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


@mcp.tool()
async def list_workers(check_health: bool = False) -> str:
    """列出已注册的辅助 Agent 及其能力声明；check_health=True 时同时检查本机 CLI 可用性。"""
    capabilities = [c.model_dump(mode="json") for c in _manager.list_workers()]
    payload: dict[str, Any] = {"workers": capabilities}
    if check_health:
        health = await _manager.health_check_workers()
        payload["health"] = [h.model_dump(mode="json") for h in health]
    return _to_json(payload)


@mcp.tool()
async def dispatch_task(
    worker: str,
    workspace: str,
    title: str,
    plan_markdown: str,
    policy: str = "workspace-write",
    timeout_sec: int = 600,
    idle_timeout_sec: int = 120,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    """向指定辅助 Agent 异步派发子任务，立刻返回 task_id 与初始状态。

    Args:
        worker: 辅助 Agent 名称（例如 "deepseek"）。
        workspace: 目标项目根目录的绝对路径。
        title: 任务简短标题。
        plan_markdown: 详细的任务目标、涉及文件、约束条件与验收标准（Markdown）。
        policy: 权限策略，可选 "read-only" | "workspace-write" | "full-auto"。
        timeout_sec: 单轮总时长上限秒数，默认 600。
        idle_timeout_sec: 无新输出静默超时秒数（防卡死），默认 120。
        model: 可选，覆盖辅助 Agent 默认模型名。
        reasoning_effort: 可选，推理深度 "low" | "medium" | "high"（deepseek 默认 medium）。
    """
    exec_policy = ExecutionPolicy(policy)
    record = await _manager.dispatch_task(
        worker=worker,
        workspace=workspace,
        title=title,
        plan_markdown=plan_markdown,
        policy=exec_policy,
        timeout_sec=timeout_sec,
        idle_timeout_sec=idle_timeout_sec,
        model=model,
        reasoning_effort=reasoning_effort,
    )
    return record.model_dump_json(indent=2)


@mcp.tool()
async def wait_task(task_id: str, wait_sec: float = 30.0) -> str:
    """等待任务最多 wait_sec 秒并返回最新状态（含实时 step/last_tool/usage 进度；本轮结束时自动附带客观变更、差异告警与报告）。"""
    record = await _manager.wait_task(task_id=task_id, wait_sec=wait_sec)
    return record.model_dump_json(indent=2)


@mcp.tool()
async def get_task_diff(
    task_id: str,
    round_number: int | None = None,
    file_path: str | None = None,
) -> str:
    """获取指定任务某轮（默认最新轮）的客观 Unified Diff；可传入 file_path 仅查看单个文件。"""
    diff_text = _manager.get_task_diff(
        task_id=task_id,
        round_number=round_number,
        file_path=file_path,
    )
    return diff_text or "(本轮未检测到项目文件变更)"


@mcp.tool()
async def request_revision(
    task_id: str,
    feedback_markdown: str,
    timeout_sec: int = 600,
    idle_timeout_sec: int = 120,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    """验证未通过时，基于同一会话向辅助 Agent 发起新一轮返工。"""
    record = await _manager.request_revision(
        task_id=task_id,
        feedback_markdown=feedback_markdown,
        timeout_sec=timeout_sec,
        idle_timeout_sec=idle_timeout_sec,
        model=model,
        reasoning_effort=reasoning_effort,
    )
    return record.model_dump_json(indent=2)


@mcp.tool()
async def rollback_round(
    task_id: str,
    round_number: int | None = None,
) -> str:
    """将目标工作区业务文件回滚到指定轮次（默认最新轮次）执行前的快照状态（兼容非 Git 项目）。"""
    result = await _manager.rollback_round(task_id=task_id, round_number=round_number)
    return result.model_dump_json(indent=2)


@mcp.tool()
async def accept_task(task_id: str, cleanup_snapshots: bool = True) -> str:
    """主 Agent 验收通过，关闭任务并默认清理快照缓存。"""
    record = await _manager.accept_task(
        task_id=task_id,
        cleanup_snapshots=cleanup_snapshots,
    )
    return record.model_dump_json(indent=2)


@mcp.tool()
async def cancel_task(task_id: str) -> str:
    """中止正在运行的辅助 Agent 任务。"""
    record = await _manager.cancel_task(task_id=task_id)
    return record.model_dump_json(indent=2)


@mcp.tool()
async def load_task(workspace: str, task_id: str) -> str:
    """从目标项目 .agents/.agent-collab/tasks/<task_id>/ 恢复历史任务，以便继续查看 Diff、返工、回滚或验收。"""
    record = _manager.load_task(workspace=workspace, task_id=task_id)
    return record.model_dump_json(indent=2)


@mcp.tool()
async def list_workspace_tasks(workspace: str) -> str:
    """扫描目标工作区 `.agents/.agent-collab/tasks/` 下所有持久化协作任务列表。"""
    tasks = [t.model_dump(mode="json") for t in _manager.list_workspace_tasks(workspace)]
    return _to_json({"tasks": tasks})


@mcp.tool()
async def list_tasks() -> str:
    """列出当前 MCP 会话内存中所有协作任务的状态摘要。"""
    tasks = [t.model_dump(mode="json") for t in _manager.list_tasks()]
    return _to_json({"tasks": tasks})


def main() -> None:
    """启动 stdio MCP Server（启动前执行防递归检查）。"""
    TaskManager.assert_not_recursive()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
