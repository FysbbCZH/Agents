"""辅助 Agent 注册表。"""

from __future__ import annotations

from agent_collab.adapters.base import WorkerAdapter
from agent_collab.adapters.deepseek import DeepSeekHarnessAdapter
from agent_collab.models import HealthStatus, WorkerCapability


class WorkerRegistry:
    """管理所有已注册的辅助 Agent 适配器。"""

    def __init__(self) -> None:
        self._adapters: dict[str, WorkerAdapter] = {}

    def register(self, adapter: WorkerAdapter) -> None:
        self._adapters[adapter.capability.name] = adapter

    def get(self, name: str) -> WorkerAdapter:
        if name not in self._adapters:
            available = ", ".join(sorted(self._adapters)) or "(none)"
            raise KeyError(f"未注册的辅助 Agent: {name}（当前可用: {available}）")
        return self._adapters[name]

    def list_capabilities(self) -> list[WorkerCapability]:
        return [adapter.capability for adapter in self._adapters.values()]

    async def health_check_all(self) -> list[HealthStatus]:
        return [await adapter.health_check() for adapter in self._adapters.values()]


def create_default_registry() -> WorkerRegistry:
    """创建包含默认内置适配器的注册表。"""
    registry = WorkerRegistry()
    registry.register(DeepSeekHarnessAdapter())
    return registry
