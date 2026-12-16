"""统一任务控制器：状态机、异步调度、变更追踪收尾、轮次回滚与防递归守卫。"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from agent_collab.adapters.base import WorkerHandle
from agent_collab.config import (
    ENV_COLLAB_DEPTH,
    ENV_COLLAB_ROLE,
    ENV_COLLAB_TASK_ID,
    get_collab_root,
    get_recursion_depth,
)
from agent_collab.controller.handoff import HandoffStore
from agent_collab.controller.registry import WorkerRegistry, create_default_registry
from agent_collab.controller.tracker import (
    WorkspaceSnapshot,
    WorkspaceTracker,
    detect_report_discrepancies,
    extract_file_diff,
)
from agent_collab.models import (
    ExecutionPolicy,
    HealthStatus,
    RollbackResult,
    RoundRecord,
    TaskRecord,
    TaskStatus,
    WorkerCapability,
    WorkerRunRequest,
    WorkerRunStatus,
    utc_now,
)


class RecursionForbiddenError(RuntimeError):
    """辅助 Agent 试图递归调用协作框架时抛出的错误。"""


@dataclass
class _ActiveRun:
    """内存中维护的活动任务运行时状态。"""

    task: TaskRecord
    store: HandoffStore
    tracker: WorkspaceTracker
    handle: WorkerHandle | None = None
    pre_snapshot: WorkspaceSnapshot | None = None
    finalized_round: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class TaskManager:
    """多 Agent 协作统一控制器核心。"""

    def __init__(self, registry: WorkerRegistry | None = None) -> None:
        self.registry = registry or create_default_registry()
        self._tasks: dict[str, _ActiveRun] = {}

    @staticmethod
    def assert_not_recursive() -> None:
        """星型拓扑防递归守卫：禁止辅助 Agent 嵌套调用本框架。"""
        depth = get_recursion_depth()
        if depth >= 1:
            raise RecursionForbiddenError(
                f"RECURSION_FORBIDDEN: 当前进程处于辅助 Agent 嵌套上下文 (depth={depth})，禁止递归调度其他 Agent。"
            )

    def list_workers(self) -> list[WorkerCapability]:
        return self.registry.list_capabilities()

    async def health_check_workers(self) -> list[HealthStatus]:
        return await self.registry.health_check_all()

    def _build_worker_env(self, task_id: str) -> dict[str, str]:
        """构造注入子进程的防递归环境变量。"""
        next_depth = get_recursion_depth() + 1
        return {
            ENV_COLLAB_ROLE: "worker",
            ENV_COLLAB_DEPTH: str(next_depth),
            ENV_COLLAB_TASK_ID: task_id,
        }

    def _get_active(self, task_id: str) -> _ActiveRun:
        if task_id not in self._tasks:
            raise KeyError(f"未找到任务: {task_id}")
        return self._tasks[task_id]

    def load_task(self, workspace: str | Path, task_id: str) -> TaskRecord:
        """从磁盘交接目录恢复已持久化的任务（支持重启后继续审查、返工、回滚或验收）。"""
        ws_path = Path(workspace).expanduser().resolve()
        store = HandoffStore(ws_path, task_id)
        if not store.task_json_path.is_file():
            raise FileNotFoundError(f"未找到持久化任务文件: {store.task_json_path}")
        record = store.load_task()
        tracker = WorkspaceTracker(ws_path, store.snapshots_dir)
        self._tasks[task_id] = _ActiveRun(
            task=record,
            store=store,
            tracker=tracker,
            finalized_round=record.current_round,
        )
        return record.model_copy(deep=True)

    @staticmethod
    def list_workspace_tasks(workspace: str | Path) -> list[TaskRecord]:
        """扫描指定工作区 `.agents/.agent-collab/tasks/` 下所有持久化任务记录。"""
        ws_path = Path(workspace).expanduser().resolve()
        tasks_root = get_collab_root(ws_path) / "tasks"
        if not tasks_root.is_dir():
            return []
        records: list[TaskRecord] = []
        for task_json in sorted(tasks_root.glob("*/task.json")):
            try:
                records.append(
                    TaskRecord.model_validate_json(task_json.read_text(encoding="utf-8"))
                )
            except Exception:  # noqa: BLE001
                continue
        records.sort(key=lambda r: r.updated_at, reverse=True)
        return records

    async def dispatch_task(
        self,
        worker: str,
        workspace: str | Path,
        title: str,
        plan_markdown: str,
        policy: ExecutionPolicy = ExecutionPolicy.WORKSPACE_WRITE,
        timeout_sec: int = 600,
        idle_timeout_sec: int = 120,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> TaskRecord:
        """创建新任务、采集并落盘 Pre-Snapshot，并异步启动辅助 Agent。"""
        self.assert_not_recursive()
        ws_path = Path(workspace).expanduser().resolve()
        if not ws_path.is_dir():
            raise FileNotFoundError(f"目标工作区目录不存在: {ws_path}")

        adapter = self.registry.get(worker)
        task_id = f"task-{uuid.uuid4().hex[:8]}"
        store = HandoffStore(ws_path, task_id)
        store.ensure_dirs(worker)
        plan_path = store.write_plan(plan_markdown)

        tracker = WorkspaceTracker(ws_path, store.snapshots_dir)
        pre_snapshot = tracker.capture(cache_text_blobs=True)

        round_num = 1
        round_dir = store.round_dir(round_num)
        pre_snap_path = tracker.save_snapshot(pre_snapshot, round_dir / "pre_snapshot.json")
        prompt = store.build_initial_prompt(
            title=title,
            worker_name=worker,
            plan_markdown=plan_markdown,
        )
        prompt_path = store.write_round_prompt(round_num, prompt)

        req = WorkerRunRequest(
            task_id=task_id,
            round_number=round_num,
            workspace=ws_path,
            prompt=prompt,
            policy=policy,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            model=model,
            reasoning_effort=reasoning_effort,
            round_dir=round_dir,
            env_overrides=self._build_worker_env(task_id),
        )
        handle = await adapter.start(req)

        round_rec = RoundRecord(
            round_number=round_num,
            kind="initial",
            status="running",
            phase="launching",
            prompt_file=str(prompt_path),
            pre_snapshot_file=str(pre_snap_path),
            stdout_file=str(round_dir / "stdout.jsonl"),
            stderr_file=str(round_dir / "stderr.log"),
        )
        task = TaskRecord(
            task_id=task_id,
            title=title,
            worker=worker,
            workspace=str(ws_path),
            policy=policy,
            model=model,
            reasoning_effort=reasoning_effort,
            status=TaskStatus.RUNNING,
            current_round=round_num,
            plan_file=str(plan_path),
            rounds=[round_rec],
        )
        store.save_task(task)

        self._tasks[task_id] = _ActiveRun(
            task=task,
            store=store,
            tracker=tracker,
            handle=handle,
            pre_snapshot=pre_snapshot,
        )
        return task.model_copy(deep=True)

    async def wait_task(
        self,
        task_id: str,
        wait_sec: float = 30.0,
    ) -> TaskRecord:
        """等待任务最多 wait_sec 秒；实时同步步数/工具进度，并在本轮结束时自动采集 Diff。"""
        active = self._get_active(task_id)
        if active.handle is not None and active.task.status in (
            TaskStatus.RUNNING,
            TaskStatus.REVISING,
        ):
            adapter = self.registry.get(active.task.worker)
            run_status = await adapter.wait(active.handle, timeout_sec=wait_sec)
            await self._sync_round_status(active, run_status)
        return active.task.model_copy(deep=True)

    async def get_task(self, task_id: str) -> TaskRecord:
        """非阻塞获取最新任务状态。"""
        return await self.wait_task(task_id, wait_sec=0.0)

    async def _sync_round_status(
        self,
        active: _ActiveRun,
        run_status: WorkerRunStatus,
    ) -> None:
        """将 WorkerRunStatus 同步到 TaskRecord；本轮终结时幂等执行 Post-Snapshot、Diff 与差异校验。"""
        async with active.lock:
            task = active.task
            round_rec = task.rounds[-1]
            round_rec.phase = run_status.phase
            round_rec.turn = run_status.turn
            round_rec.step = run_status.step
            round_rec.tool_call_count = run_status.tool_call_count
            round_rec.last_tool = run_status.last_tool
            round_rec.last_tool_desc = run_status.last_tool_desc
            round_rec.last_activity_at = run_status.last_activity_at
            round_rec.usage = run_status.usage.model_copy(deep=True)

            if run_status.session_id:
                round_rec.session_id = run_status.session_id
                task.session_id = run_status.session_id

            if run_status.state == "running":
                task.updated_at = utc_now()
                active.store.save_task(task)
                return

            if active.finalized_round == round_rec.round_number:
                return

            round_rec.status = run_status.state
            round_rec.finished_at = run_status.finished_at or utc_now()
            round_rec.worker_report = run_status.final_text
            round_rec.error_code = run_status.error_code
            round_rec.error_message = run_status.error_message

            if active.pre_snapshot is not None:
                post_snapshot = active.tracker.capture(cache_text_blobs=True)
                diff_path = active.store.round_dir(round_rec.round_number) / "diff.patch"
                changes = active.tracker.diff(
                    before=active.pre_snapshot,
                    after=post_snapshot,
                    diff_output_path=diff_path,
                )
                changes.discrepancies = detect_report_discrepancies(
                    workspace=active.tracker.workspace,
                    changes=changes,
                    worker_report=round_rec.worker_report,
                )
                round_rec.changes = changes

            if run_status.state == "succeeded":
                task.status = TaskStatus.AWAITING_REVIEW
            elif run_status.state == "cancelled":
                task.status = TaskStatus.CANCELLED
            else:
                task.status = TaskStatus.FAILED

            task.updated_at = utc_now()
            active.finalized_round = round_rec.round_number
            active.store.write_round_result(round_rec)
            active.store.save_task(task)

    async def request_revision(
        self,
        task_id: str,
        feedback_markdown: str,
        timeout_sec: int = 600,
        idle_timeout_sec: int = 120,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> TaskRecord:
        """主 Agent 验证不通过时发起新一轮返工（优先复用原 session_id）。"""
        self.assert_not_recursive()
        active = self._get_active(task_id)

        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            await self.wait_task(task_id, wait_sec=0.0)
        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            raise RuntimeError(f"任务 {task_id} 仍在运行中，无法发起返工。")
        if active.task.status == TaskStatus.COMPLETED:
            raise RuntimeError(f"任务 {task_id} 已验收完成，无法再发起返工。")

        adapter = self.registry.get(active.task.worker)
        next_round = active.task.current_round + 1
        round_dir = active.store.round_dir(next_round)
        feedback_path = active.store.write_round_feedback(next_round, feedback_markdown)
        prompt = active.store.build_revision_prompt(
            worker_name=active.task.worker,
            round_number=next_round,
            feedback_markdown=feedback_markdown,
        )
        prompt_path = active.store.write_round_prompt(next_round, prompt)

        # 每轮返工前重新采集并持久化 Pre-Snapshot，支持增量 Diff 与按轮次一键回滚
        active.pre_snapshot = active.tracker.capture(cache_text_blobs=True)
        pre_snap_path = active.tracker.save_snapshot(
            active.pre_snapshot, round_dir / "pre_snapshot.json"
        )

        eff_model = model if model is not None else active.task.model
        eff_reasoning = (
            reasoning_effort
            if reasoning_effort is not None
            else active.task.reasoning_effort
        )

        req = WorkerRunRequest(
            task_id=task_id,
            round_number=next_round,
            workspace=Path(active.task.workspace),
            prompt=prompt,
            policy=active.task.policy,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            model=eff_model,
            reasoning_effort=eff_reasoning,
            round_dir=round_dir,
            env_overrides=self._build_worker_env(task_id),
        )

        if active.task.session_id and adapter.capability.supports_session_resume:
            handle = await adapter.resume(active.task.session_id, req)
        else:
            handle = await adapter.start(req)

        round_rec = RoundRecord(
            round_number=next_round,
            kind="revision",
            status="running",
            session_id=active.task.session_id,
            phase="launching",
            prompt_file=str(prompt_path),
            feedback_file=str(feedback_path),
            pre_snapshot_file=str(pre_snap_path),
            stdout_file=str(round_dir / "stdout.jsonl"),
            stderr_file=str(round_dir / "stderr.log"),
        )
        active.handle = handle
        active.task.current_round = next_round
        active.task.model = eff_model
        active.task.reasoning_effort = eff_reasoning
        active.task.status = TaskStatus.REVISING
        active.task.updated_at = utc_now()
        active.task.rounds.append(round_rec)
        active.store.save_task(active.task)
        return active.task.model_copy(deep=True)

    async def rollback_round(
        self,
        task_id: str,
        round_number: int | None = None,
    ) -> RollbackResult:
        """将项目业务文件一键回滚到指定轮次（默认最新轮次）执行前的状态（兼容非 Git 项目）。"""
        active = self._get_active(task_id)
        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            await self.wait_task(task_id, wait_sec=0.0)
        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            raise RuntimeError(f"任务 {task_id} 仍在运行中，请先 cancel_task 再回滚。")

        target_round = round_number or active.task.current_round
        snap_path = active.store.round_dir(target_round) / "pre_snapshot.json"
        if not snap_path.is_file():
            raise FileNotFoundError(
                f"未找到第 {target_round} 轮的快照索引文件: {snap_path}（可能已被清理或为旧版任务）"
            )
        target_snapshot = WorkspaceTracker.load_snapshot(snap_path)
        return active.tracker.rollback_to_snapshot(
            target=target_snapshot,
            task_id=task_id,
            round_number=target_round,
        )

    async def accept_task(
        self,
        task_id: str,
        cleanup_snapshots: bool = True,
    ) -> TaskRecord:
        """主 Agent 验收通过，关闭任务并可选清理快照缓存。"""
        active = self._get_active(task_id)
        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            await self.wait_task(task_id, wait_sec=0.0)
        if active.task.status in (TaskStatus.RUNNING, TaskStatus.REVISING):
            raise RuntimeError(f"任务 {task_id} 仍在运行中，无法验收。")

        active.task.status = TaskStatus.COMPLETED
        active.task.updated_at = utc_now()
        active.store.save_task(active.task)
        if cleanup_snapshots:
            active.tracker.cleanup_snapshots()
        return active.task.model_copy(deep=True)

    async def cancel_task(self, task_id: str) -> TaskRecord:
        """中止正在运行的辅助 Agent 任务。"""
        active = self._get_active(task_id)
        if active.handle is not None and active.task.status in (
            TaskStatus.RUNNING,
            TaskStatus.REVISING,
        ):
            adapter = self.registry.get(active.task.worker)
            run_status = await adapter.cancel(active.handle)
            await self._sync_round_status(active, run_status)
        else:
            active.task.status = TaskStatus.CANCELLED
            active.task.updated_at = utc_now()
            active.store.save_task(active.task)
        return active.task.model_copy(deep=True)

    def get_task_diff(
        self,
        task_id: str,
        round_number: int | None = None,
        file_path: str | None = None,
    ) -> str:
        """读取指定轮次（默认最新轮次）的客观 Unified Diff，可按文件过滤。"""
        active = self._get_active(task_id)
        target_round = round_number or active.task.current_round
        diff_path = active.store.round_dir(target_round) / "diff.patch"
        if not diff_path.is_file():
            return ""
        patch_text = diff_path.read_text(encoding="utf-8")
        if file_path:
            return extract_file_diff(patch_text, file_path)
        return patch_text

    def list_tasks(self) -> list[TaskRecord]:
        """列出当前控制器内存中的所有任务。"""
        return [a.task.model_copy(deep=True) for a in self._tasks.values()]
