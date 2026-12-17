"""主 Agent 接入适配器（HostAdapter）抽象接口定义。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

InstallMode = Literal["standalone", "link", "copy"]


class HostInstallResult(BaseModel):
    """主 Agent 接入安装/卸载结果。"""

    host: str
    action: str  # "install" | "uninstall" | "status"
    installed: bool
    healthy: bool = True
    install_dir: str
    mode: str | None = None
    mcp_command: str | None = None
    details: dict[str, str] = {}


class HostAdapter(ABC):
    """不同主 Agent（Antigravity / Codex / DeepSeek / Claude Code 等）的统一接入抽象。"""

    @property
    @abstractmethod
    def name(self) -> str:
        """主 Agent 唯一标识名（例如 'antigravity'）。"""

    @property
    @abstractmethod
    def description(self) -> str:
        """主 Agent 适配说明。"""

    @abstractmethod
    def install(
        self,
        repo_root: Path,
        *,
        mode: InstallMode = "standalone",
        target_root: Path | None = None,
        uv_executable: str | None = None,
    ) -> HostInstallResult:
        """将框架（MCP Server 与 Skill）安装/挂载到目标主 Agent。"""

    @abstractmethod
    def uninstall(self, *, target_root: Path | None = None) -> HostInstallResult:
        """从目标主 Agent 卸载本框架。"""

    @abstractmethod
    def status(self, *, target_root: Path | None = None) -> HostInstallResult:
        """查询当前安装状态。"""
