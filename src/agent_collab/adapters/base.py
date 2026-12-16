"""辅助 Agent 适配器统一抽象接口。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from agent_collab.models import (
    HealthStatus,
    WorkerCapability,
    WorkerRunRequest,
    WorkerRunStatus,
)


@dataclass
class WorkerHandle:
    """运行中或已结束的辅助 Agent 句柄。"""

    run_id: str
    worker_name: str
    task_id: str
    round_number: int
    internal: Any = field(default=None, repr=False)


class WorkerAdapter(ABC):
    """所有辅助 Agent 适配器必须实现的统一基类。"""

    @property
    @abstractmethod
    def capability(self) -> WorkerCapability:
        """返回该辅助 Agent 的能力声明。"""

    @abstractmethod
    async def health_check(self) -> HealthStatus:
        """检查本地 CLI/服务是否可用及鉴权状态。"""

    @abstractmethod
    async def start(self, req: WorkerRunRequest) -> WorkerHandle:
        """启动一个全新会话并异步执行任务。"""

    @abstractmethod
    async def resume(self, session_id: str, req: WorkerRunRequest) -> WorkerHandle:
        """基于已有 session_id 发起返工或续聊。"""

    @abstractmethod
    async def poll(self, handle: WorkerHandle) -> WorkerRunStatus:
        """查询当前执行状态（非阻塞，随时返回最新状态快照）。"""

    @abstractmethod
    async def wait(
        self,
        handle: WorkerHandle,
        timeout_sec: float | None = None,
    ) -> WorkerRunStatus:
        """等待执行结束，或等待最多 timeout_sec 秒后返回当前状态。"""

    @abstractmethod
    async def cancel(self, handle: WorkerHandle) -> WorkerRunStatus:
        """中止正在运行的子进程。"""
