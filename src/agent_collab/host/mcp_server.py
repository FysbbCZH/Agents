"""主 Agent MCP Server 入口（基于 MCPServer）。"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from agent_collab.controller.manager import TaskManager
from agent_collab.models import ExecutionPolicy, RoundRecord, TaskRecord, TaskStatus, TokenUsage, utc_now

mcp = MCPServer(
    name="agent-collab",
    instructions=(
        "多 Agent 协作调度服务。主 Agent 可通过本工具将子任务派发给已注册的辅助 Agent（如 deepseek），"
        "支持通过 allowed_paths 对无冲突模块并行派发并用 wait_tasks 流水线等待，"
        "实时观测执行步数、耗时、工具调用与缓存命中率，查看客观探测到的项目文件变更、越界/差异告警与 Diff，"
        "并支持基于同一会话发起返工或按轮次一键回滚（兼容非 Git 项目）。"
    ),
)

_manager = TaskManager()


def _to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _format_usage(usage: TokenUsage) -> dict[str, Any]:
    data = usage.model_dump(mode="json")
    data["cache_hit_rate"] = usage.cache_hit_rate
    return data


def _round_elapsed_sec(round_rec: RoundRecord) -> float:
    if round_rec.duration_sec is not None:
        return round_rec.duration_sec
    end_at = round_rec.finished_at or utc_now()
    return round(max(0.0, (end_at - round_rec.started_at).total_seconds()), 2)


def _format_round_brief(round_rec: RoundRecord) -> dict[str, Any]:
    return {
        "round_number": round_rec.round_number,
        "kind": round_rec.kind,
        "status": round_rec.status,
        "step": round_rec.step,
        "tool_call_count": round_rec.tool_call_count,
        "duration_sec": _round_elapsed_sec(round_rec),
        "total_changed_project_files": (
            round_rec.changes.total_changed_project_files if round_rec.changes else 0
        ),
        "usage": _format_usage(round_rec.usage),
    }


def format_task_view(record: TaskRecord, *, compact: bool = True) -> dict[str, Any]:
    """根据任务状态输出紧凑视图或完整视图，降低轮询对主 Agent 上下文的消耗。"""
    if not compact:
        full = record.model_dump(mode="json")
        for idx, r in enumerate(record.rounds):
            full["rounds"][idx]["usage"] = _format_usage(r.usage)
        return full

    latest = record.rounds[-1] if record.rounds else None
    is_running = record.status in (TaskStatus.RUNNING, TaskStatus.REVISING)

    if is_running and latest is not None:
        payload: dict[str, Any] = {
            "task_id": record.task_id,
            "title": record.title,
            "worker": record.worker,
            "status": record.status.value,
            "current_round": record.current_round,
            "elapsed_sec": _round_elapsed_sec(latest),
            "round": {
                "round_number": latest.round_number,
                "kind": latest.kind,
                "phase": latest.phase,
                "turn": latest.turn,
                "step": latest.step,
                "tool_call_count": latest.tool_call_count,
                "last_tool": latest.last_tool,
                "last_tool_desc": latest.last_tool_desc,
                "usage": _format_usage(latest.usage),
            },
            "hint": "任务仍在运行；中大型任务建议以 wait_sec=60~90 继续等待，并行任务可调用 wait_tasks。",
        }
        if record.allowed_paths:
            payload["allowed_paths"] = record.allowed_paths
        return payload

    # 已停下或终结（awaiting_review / failed / cancelled / completed）：完整展示最新轮，历史轮仅保留摘要
    latest_payload: dict[str, Any] | None = None
    if latest is not None:
        latest_payload = {
            "round_number": latest.round_number,
            "kind": latest.kind,
            "status": latest.status,
            "session_id": latest.session_id,
            "step": latest.step,
            "tool_call_count": latest.tool_call_count,
            "duration_sec": _round_elapsed_sec(latest),
            "usage": _format_usage(latest.usage),
            "worker_report": latest.worker_report,
            "error_code": latest.error_code,
            "error_message": latest.error_message,
            "changes": latest.changes.model_dump(mode="json") if latest.changes else None,
        }

    result: dict[str, Any] = {
        "task_id": record.task_id,
        "title": record.title,
        "worker": record.worker,
        "workspace": record.workspace,
        "policy": record.policy.value,
        "status": record.status.value,
        "session_id": record.session_id,
        "current_round": record.current_round,
        "latest_round": latest_payload,
    }
    if record.allowed_paths:
        result["allowed_paths"] = record.allowed_paths
    if len(record.rounds) > 1:
        result["previous_rounds"] = [_format_round_brief(r) for r in record.rounds[:-1]]
    return result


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
    allowed_paths: list[str] | None = None,
    extra_writable_dirs: list[str] | None = None,
    slug: str | None = None,
) -> str:
    """向指定辅助 Agent 异步派发子任务，立刻返回 task_id 与初始状态。

    Args:
        worker: 辅助 Agent 名称（例如 "deepseek"）。
        workspace: 目标项目根目录的绝对路径。
        title: 任务简短标题。
        plan_markdown: 详细的任务目标、涉及文件、约束条件与验收标准（Markdown；建议直接写明沙箱友好的测试命令如 `.venv/bin/python -m pytest -q`）。
        policy: 权限策略，可选 "read-only" | "workspace-write" | "full-auto"。
        timeout_sec: 单轮总时长上限秒数，默认 600。
        idle_timeout_sec: 无新输出静默超时秒数（防卡死），默认 120。
        model: 可选，覆盖辅助 Agent 默认模型名（deepseek 账号模式默认 deepseek-flash）。
        reasoning_effort: 可选，推理深度 "low" | "medium" | "high"（deepseek 默认 "high"；deepseek-flash 不支持 "medium"，传入时会自动映射为 "high"）。
        allowed_paths: 可选，允许修改的工作区相对文件/目录白名单。多个无文件重叠的模块分别指定互不重叠的 allowed_paths 后，可在同工作区安全并行派发。
        extra_writable_dirs: 可选，需额外放行写入权限的物理目录绝对路径列表（映射为 dsh --add-dir）。
        slug: 可选，任务简短目录标识（推荐 2~5 个小写英文单词，如 "add-auth-session"），用于生成可读 task_id 与目录名（格式：`<slug>-<YYYYMMDD-HHMMSS>-<8位哈希>`）；省略时自动从 title 提取。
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
        allowed_paths=allowed_paths,
        extra_writable_dirs=extra_writable_dirs,
        slug=slug,
    )
    return _to_json(format_task_view(record, compact=True))


@mcp.tool()
async def wait_task(
    task_id: str,
    wait_sec: float = 60.0,
    compact: bool = True,
) -> str:
    """等待单个任务最多 wait_sec 秒（默认 60s；中大型任务建议 60~90s）。运行中默认返回紧凑进度以节省上下文，结束时返回客观变更、越界/差异告警与报告。"""
    record = await _manager.wait_task(task_id=task_id, wait_sec=wait_sec)
    return _to_json(format_task_view(record, compact=compact))


@mcp.tool()
async def wait_tasks(
    task_ids: list[str] | None = None,
    wait_sec: float = 60.0,
    return_when: str = "first_completed",
    compact: bool = True,
) -> str:
    """并发等待多个任务（不传 task_ids 时默认等待所有运行中任务）。

    Args:
        task_ids: 待等待的任务 ID 列表；省略或传 null 时自动监测当前全部运行中任务。
        wait_sec: 最长等待秒数，默认 60.0（中大型并行任务建议 60~90）。
        return_when: "first_completed"（默认，任一任务完成立刻唤醒便于流水线验收）或 "all_completed"（等待全部完成）。
        compact: 默认 True，运行中任务仅返回紧凑进度，已完成任务返回最新轮验收结果。
    """
    records = await _manager.wait_tasks(
        task_ids=task_ids,
        wait_sec=wait_sec,
        return_when=return_when,
    )
    running_ids = [
        r.task_id
        for r in records
        if r.status in (TaskStatus.RUNNING, TaskStatus.REVISING)
    ]
    completed_ids = [
        r.task_id
        for r in records
        if r.status not in (TaskStatus.RUNNING, TaskStatus.REVISING)
    ]
    return _to_json(
        {
            "return_when": return_when,
            "completed_task_ids": completed_ids,
            "running_task_ids": running_ids,
            "tasks": [format_task_view(r, compact=compact) for r in records],
        }
    )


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
    return _to_json(format_task_view(record, compact=True))


@mcp.tool()
async def rollback_round(
    task_id: str,
    round_number: int | None = None,
    scope_only: bool | None = None,
) -> str:
    """将目标工作区业务文件回滚到指定轮次（默认最新轮次）执行前的快照状态（兼容非 Git 项目；并行模式下自动隔离兄弟任务作用域）。"""
    result = await _manager.rollback_round(
        task_id=task_id,
        round_number=round_number,
        scope_only=scope_only,
    )
    return result.model_dump_json(indent=2)


def _format_task_list_item(record: TaskRecord) -> dict[str, Any]:
    latest = record.rounds[-1] if record.rounds else None
    item: dict[str, Any] = {
        "task_id": record.task_id,
        "title": record.title,
        "worker": record.worker,
        "workspace": record.workspace,
        "status": record.status.value,
        "current_round": record.current_round,
        "updated_at": record.updated_at.isoformat(),
    }
    if record.allowed_paths:
        item["allowed_paths"] = record.allowed_paths
    if latest is not None:
        item["latest_round"] = _format_round_brief(latest)
    return item


@mcp.tool()
async def accept_task(task_id: str, cleanup_snapshots: bool = True) -> str:
    """主 Agent 验收通过，关闭任务并默认清理快照缓存。"""
    record = await _manager.accept_task(
        task_id=task_id,
        cleanup_snapshots=cleanup_snapshots,
    )
    return _to_json(_format_task_list_item(record))


@mcp.tool()
async def cancel_task(task_id: str) -> str:
    """中止正在运行的辅助 Agent 任务。"""
    record = await _manager.cancel_task(task_id=task_id)
    return _to_json(format_task_view(record, compact=True))


@mcp.tool()
async def load_task(workspace: str, task_id: str, compact: bool = True) -> str:
    """从目标项目 .agents/.agent-collab/tasks/<task_id>/ 恢复历史任务，以便继续查看 Diff、返工、回滚或验收。"""
    record = _manager.load_task(workspace=workspace, task_id=task_id)
    return _to_json(format_task_view(record, compact=compact))


@mcp.tool()
async def list_workspace_tasks(workspace: str, compact: bool = True) -> str:
    """扫描目标工作区 `.agents/.agent-collab/tasks/` 下所有持久化协作任务列表。"""
    records = _manager.list_workspace_tasks(workspace)
    tasks = (
        [_format_task_list_item(t) for t in records]
        if compact
        else [t.model_dump(mode="json") for t in records]
    )
    return _to_json({"tasks": tasks})


@mcp.tool()
async def list_tasks(compact: bool = True) -> str:
    """列出当前 MCP 会话内存中所有协作任务的状态摘要。"""
    records = _manager.list_tasks()
    tasks = (
        [_format_task_list_item(t) for t in records]
        if compact
        else [t.model_dump(mode="json") for t in records]
    )
    return _to_json({"tasks": tasks})


def main() -> None:
    """启动 stdio MCP Server（启动前执行防递归检查）。"""
    TaskManager.assert_not_recursive()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
