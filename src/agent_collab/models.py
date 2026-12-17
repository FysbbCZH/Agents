"""框架核心数据结构与状态机定义。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    """返回带 UTC 时区的当前时间。"""
    return datetime.now(timezone.utc)


class ExecutionPolicy(str, Enum):
    """统一的辅助 Agent 执行权限策略。"""

    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_AUTO = "full-auto"


class TaskStatus(str, Enum):
    """任务生命周期状态机。"""

    PENDING = "pending"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    REVISING = "revising"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkerCapability(BaseModel):
    """辅助 Agent 能力声明。"""

    name: str
    display_name: str
    description: str
    supports_session_resume: bool = True
    supported_policies: list[ExecutionPolicy] = Field(
        default_factory=lambda: [
            ExecutionPolicy.READ_ONLY,
            ExecutionPolicy.WORKSPACE_WRITE,
            ExecutionPolicy.FULL_AUTO,
        ]
    )


class HealthStatus(BaseModel):
    """辅助 Agent 健康检查结果。"""

    worker: str
    available: bool
    executable: str | None = None
    version: str | None = None
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class TokenUsage(BaseModel):
    """辅助 Agent 单轮累计 Token 消耗统计。"""

    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    @property
    def cache_hit_rate(self) -> float | None:
        """计算输入缓存命中率（0.0 ~ 1.0），无输入时返回 None。"""
        denom = self.input_tokens + self.cache_read_tokens
        if denom <= 0:
            return None
        return round(self.cache_read_tokens / denom, 4)


class ChangeSummary(BaseModel):
    """客观探测到的工作区文件变更摘要。"""

    mode: str  # "git" | "snapshot"
    created: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    # 位于 .agents/ 下的非业务临时文件变更（与项目本体代码分开展示）
    agent_artifacts_created: list[str] = Field(default_factory=list)
    agent_artifacts_modified: list[str] = Field(default_factory=list)
    agent_artifacts_deleted: list[str] = Field(default_factory=list)
    # 当任务声明了 allowed_paths 时，记录越界修改的白名单外业务文件
    out_of_scope_changes: list[str] = Field(default_factory=list)
    # 并行调度期间自动排除的、归属于同工作区兄弟任务作用域的文件变更
    excluded_concurrent_changes: list[str] = Field(default_factory=list)
    # 客观变更与辅助 Agent 自报内容之间的差异提醒
    discrepancies: list[str] = Field(default_factory=list)
    diff_path: str | None = None
    diff_preview: str = ""
    total_changed_project_files: int = 0

    def compute_counts(self) -> None:
        self.total_changed_project_files = (
            len(self.created) + len(self.modified) + len(self.deleted)
        )


class WorkerRunRequest(BaseModel):
    """向 WorkerAdapter 下发的单轮运行请求。"""

    task_id: str
    round_number: int
    workspace: Path
    prompt: str
    policy: ExecutionPolicy = ExecutionPolicy.WORKSPACE_WRITE
    timeout_sec: int = 600
    idle_timeout_sec: int = 120
    model: str | None = None
    reasoning_effort: str | None = None
    round_dir: Path
    extra_writable_dirs: list[Path] = Field(default_factory=list)
    env_overrides: dict[str, str] = Field(default_factory=dict)


class WorkerRunStatus(BaseModel):
    """辅助 Agent 单轮执行的实时或最终状态。"""

    state: str  # "running" | "succeeded" | "failed" | "cancelled" | "timeout"
    session_id: str | None = None
    phase: str = ""
    turn: int = 0
    step: int = 0
    tool_call_count: int = 0
    last_tool: str | None = None
    last_tool_desc: str | None = None
    last_activity_at: datetime | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    final_text: str = ""
    error_code: str | None = None
    error_message: str | None = None
    exit_code: int | None = None
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None


class RoundRecord(BaseModel):
    """单轮执行（首次执行或返工）的持久化记录。"""

    round_number: int
    kind: str  # "initial" | "revision"
    status: str  # "running" | "succeeded" | "failed" | "cancelled" | "timeout"
    session_id: str | None = None
    phase: str = ""
    turn: int = 0
    step: int = 0
    tool_call_count: int = 0
    last_tool: str | None = None
    last_tool_desc: str | None = None
    last_activity_at: datetime | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    duration_sec: float | None = None
    worker_report: str = ""
    error_code: str | None = None
    error_message: str | None = None
    changes: ChangeSummary | None = None
    prompt_file: str | None = None
    feedback_file: str | None = None
    pre_snapshot_file: str | None = None
    stdout_file: str | None = None
    stderr_file: str | None = None


class RollbackResult(BaseModel):
    """按轮次回滚工作区后的结果摘要。"""

    task_id: str
    round_number: int
    restored_files: list[str] = Field(default_factory=list)
    removed_files: list[str] = Field(default_factory=list)
    skipped_files: list[str] = Field(default_factory=list)


class TaskRecord(BaseModel):
    """任务级持久化状态记录（存储于 task.json）。"""

    task_id: str
    title: str
    worker: str
    workspace: str
    policy: ExecutionPolicy = ExecutionPolicy.WORKSPACE_WRITE
    model: str | None = None
    reasoning_effort: str | None = None
    allowed_paths: list[str] = Field(default_factory=list)
    extra_writable_dirs: list[str] = Field(default_factory=list)
    status: TaskStatus = TaskStatus.PENDING
    session_id: str | None = None
    current_round: int = 0
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    plan_file: str | None = None
    rounds: list[RoundRecord] = Field(default_factory=list)
