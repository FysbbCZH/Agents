"""核心配置与路径约定。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

# 防递归调用环境变量键名
ENV_COLLAB_ROLE: Final[str] = "AGENT_COLLAB_ROLE"
ENV_COLLAB_DEPTH: Final[str] = "AGENT_COLLAB_DEPTH"
ENV_COLLAB_TASK_ID: Final[str] = "AGENT_COLLAB_TASK_ID"

# 项目内 .agents 目录约定
AGENTS_ROOT_DIRNAME: Final[str] = ".agents"
COLLAB_DIRNAME: Final[str] = ".agent-collab"

# 快照变更追踪的默认忽略目录/文件
DEFAULT_IGNORE_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
    }
)

# 默认忽略的系统噪音文件
DEFAULT_IGNORE_FILES: Final[frozenset[str]] = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
    }
)

# 仅排除框架自身的交接与快照元数据目录，保留对 .agents/<worker> 的追踪（单独归类）
COLLAB_METADATA_REL_PREFIX: Final[str] = f"{AGENTS_ROOT_DIRNAME}/{COLLAB_DIRNAME}"

# 内容快照缓存单文件大小上限（默认 512 KB）
DEFAULT_MAX_SNAPSHOT_FILE_BYTES: Final[int] = 512 * 1024

# DeepSeek Harness macOS 默认安装路径
DEFAULT_DSH_MACOS_PATHS: Final[tuple[str, ...]] = (
    "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
    str(Path.home() / "Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"),
)


def get_collab_root(workspace: Path) -> Path:
    """返回目标工作区下的框架交接根目录：<workspace>/.agents/.agent-collab。"""
    return workspace.resolve() / AGENTS_ROOT_DIRNAME / COLLAB_DIRNAME


def get_collab_cache_dir(workspace: Path) -> Path:
    """返回目标工作区下的沙箱可写缓存目录：<workspace>/.agents/.agent-collab/cache。"""
    return get_collab_root(workspace) / "cache"


def get_worker_scratch_dir(workspace: Path, worker_name: str) -> Path:
    """返回指定辅助 Agent 的专属临时产物目录：<workspace>/.agents/<worker_name>。"""
    return workspace.resolve() / AGENTS_ROOT_DIRNAME / worker_name


def get_recursion_depth() -> int:
    """读取当前进程所处的协作嵌套深度（0 表示顶层主 Agent）。"""
    raw = os.environ.get(ENV_COLLAB_DEPTH, "0").strip()
    try:
        return int(raw)
    except ValueError:
        return 0
