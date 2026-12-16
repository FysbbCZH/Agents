"""主 Agent 接入安装器（CLI: agent-collab-install）。"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from agent_collab import __version__
from agent_collab.host.base import HostAdapter, HostInstallResult, InstallMode


def detect_repo_root() -> Path:
    """从当前包源码位置推导仓库根目录（包含 pyproject.toml 与 skills/）。"""
    # src/agent_collab/host/installer.py -> 向上 4 层为项目根目录
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "pyproject.toml").is_file() and (candidate / "skills").is_dir():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "pyproject.toml").is_file() and (cwd / "skills").is_dir():
        return cwd
    raise FileNotFoundError(
        "无法定位 agent-collab 仓库根目录（需包含 pyproject.toml 与 skills/）。请使用 --repo 指定。"
    )


def resolve_uv_executable(explicit: str | None = None) -> str:
    """解析本机 uv 绝对路径，避免 GUI 主 Agent 启动 MCP 时因精简 PATH 找不到 uv。"""
    if explicit:
        return explicit
    found = shutil.which("uv")
    if found:
        return str(Path(found).resolve())
    return "uv"


class AntigravityHostAdapter(HostAdapter):
    """Antigravity 主 Agent 接入适配器（以全局 Plugin 形式安装到 ~/.gemini/config/plugins/agent-collab）。"""

    PLUGIN_NAME = "agent-collab"

    @property
    def name(self) -> str:
        return "antigravity"

    @property
    def description(self) -> str:
        return "Google Antigravity 全局插件适配器（生成 plugin.json + mcp_config.json + skills 软链/拷贝）。"

    def _plugin_dir(self, target_root: Path | None) -> Path:
        base = (
            target_root.expanduser().resolve()
            if target_root is not None
            else (Path.home() / ".gemini" / "config" / "plugins")
        )
        return base / self.PLUGIN_NAME

    def _discover_repo_skills(self, repo: Path) -> list[Path]:
        """发现仓库 skills/ 下所有包含 SKILL.md 的技能目录。"""
        skills_root = repo / "skills"
        if not skills_root.is_dir():
            raise FileNotFoundError(f"未找到仓库 skills 目录: {skills_root}")
        found = sorted(
            child
            for child in skills_root.iterdir()
            if child.is_dir() and (child / "SKILL.md").is_file()
        )
        if not found:
            raise FileNotFoundError(f"仓库 {skills_root} 下未找到任何包含 SKILL.md 的技能目录")
        return found

    def install(
        self,
        repo_root: Path,
        *,
        mode: InstallMode = "link",
        target_root: Path | None = None,
        uv_executable: str | None = None,
    ) -> HostInstallResult:
        repo = repo_root.expanduser().resolve()
        skill_sources = self._discover_repo_skills(repo)

        uv_bin = resolve_uv_executable(uv_executable)
        plugin_dir = self._plugin_dir(target_root)
        plugin_dir.mkdir(parents=True, exist_ok=True)

        # 1. 写入 plugin.json
        plugin_manifest = {
            "name": "Agent Collab",
            "version": __version__,
            "description": "多 Agent 协作调度框架（MCP Server + agent-collab 与 dev-by-spec 系列技能包）",
        }
        (plugin_dir / "plugin.json").write_text(
            json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 2. 写入 mcp_config.json（自动使用 uv 绝对路径与当前仓库绝对路径）
        mcp_config = {
            "mcpServers": {
                "agent-collab": {
                    "command": uv_bin,
                    "args": [
                        "--directory",
                        str(repo),
                        "run",
                        "agent-collab-mcp",
                    ],
                }
            }
        }
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps(mcp_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 3. 挂载仓库中全部 skills/*（优先软链接以便热更新；不支持时自动降级 copy）
        skills_parent = plugin_dir / "skills"
        skills_parent.mkdir(parents=True, exist_ok=True)
        expected_names = {src.name for src in skill_sources}
        # 清理旧版残留或已删除的技能挂载
        for existing in list(skills_parent.iterdir()):
            if existing.name not in expected_names:
                self._remove_path(existing)

        actual_mode: InstallMode = mode
        mounted_names: list[str] = []
        for src_skill_dir in skill_sources:
            dest_skill_dir = skills_parent / src_skill_dir.name
            self._remove_path(dest_skill_dir)
            if mode == "link":
                try:
                    dest_skill_dir.symlink_to(src_skill_dir, target_is_directory=True)
                except OSError:
                    shutil.copytree(src_skill_dir, dest_skill_dir)
                    actual_mode = "copy"
            else:
                shutil.copytree(src_skill_dir, dest_skill_dir)
            mounted_names.append(src_skill_dir.name)

        details: dict[str, str] = {
            "plugin_json": str(plugin_dir / "plugin.json"),
            "mcp_config": str(plugin_dir / "mcp_config.json"),
            "skills_dir": str(skills_parent),
            "skills": ", ".join(mounted_names),
        }

        # 若同级目录存在独立的 dev-by-spec 插件且本次已内置同名技能，提示避免重复加载
        legacy_dev_by_spec = plugin_dir.parent / "dev-by-spec"
        if "dev-by-spec" in expected_names and legacy_dev_by_spec.exists():
            details["duplicate_plugin_warning"] = (
                f"检测到已安装独立插件 {legacy_dev_by_spec}，而 agent-collab 已内置 dev-by-spec 系列技能；"
                "建议在 Plugins Manager 中禁用或移除旧的 dev-by-spec 插件以避免同名技能重复显示。"
            )

        return HostInstallResult(
            host=self.name,
            action="install",
            installed=True,
            install_dir=str(plugin_dir),
            mode=actual_mode,
            mcp_command=f"{uv_bin} --directory {repo} run agent-collab-mcp",
            details=details,
        )

    def uninstall(self, *, target_root: Path | None = None) -> HostInstallResult:
        plugin_dir = self._plugin_dir(target_root)
        existed = plugin_dir.exists() or plugin_dir.is_symlink()
        if existed:
            self._remove_path(plugin_dir)
        return HostInstallResult(
            host=self.name,
            action="uninstall",
            installed=False,
            install_dir=str(plugin_dir),
            details={"removed": str(existed)},
        )

    def status(self, *, target_root: Path | None = None) -> HostInstallResult:
        plugin_dir = self._plugin_dir(target_root)
        mcp_path = plugin_dir / "mcp_config.json"
        skills_parent = plugin_dir / "skills"
        installed = (plugin_dir / "plugin.json").is_file() and mcp_path.is_file()

        mounted_skills: list[str] = []
        mode: str | None = None
        if skills_parent.is_dir():
            for child in sorted(skills_parent.iterdir()):
                if (child / "SKILL.md").is_file():
                    mounted_skills.append(child.name)
                    if mode is None:
                        mode = "link" if child.is_symlink() else "copy"

        mcp_cmd: str | None = None
        if mcp_path.is_file():
            try:
                cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
                srv = (cfg.get("mcpServers") or {}).get("agent-collab") or {}
                if srv.get("command"):
                    args = " ".join(str(a) for a in (srv.get("args") or []))
                    mcp_cmd = f"{srv['command']} {args}".strip()
            except (OSError, json.JSONDecodeError):
                pass

        return HostInstallResult(
            host=self.name,
            action="status",
            installed=installed,
            install_dir=str(plugin_dir),
            mode=mode,
            mcp_command=mcp_cmd,
            details={"skills": ", ".join(mounted_skills)} if mounted_skills else {},
        )

    @staticmethod
    def _remove_path(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)


class HostRegistry:
    """主 Agent 接入适配器注册表（便于扩展 Codex / DeepSeek / Claude Code 等宿主）。"""

    def __init__(self) -> None:
        self._adapters: dict[str, HostAdapter] = {}

    def register(self, adapter: HostAdapter) -> None:
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> HostAdapter:
        if name not in self._adapters:
            available = ", ".join(sorted(self._adapters)) or "(none)"
            raise KeyError(f"未支持的主 Agent 宿主: {name}（当前支持: {available}）")
        return self._adapters[name]

    def list_hosts(self) -> list[HostAdapter]:
        return list(self._adapters.values())


def create_default_host_registry() -> HostRegistry:
    registry = HostRegistry()
    registry.register(AntigravityHostAdapter())
    return registry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-collab-install",
        description="将 agent-collab 协作框架安装/卸载到指定主 Agent（Host Adapter）。",
    )
    parser.add_argument(
        "--host",
        default="antigravity",
        help="目标主 Agent 名称（默认: antigravity）。",
    )
    parser.add_argument(
        "--mode",
        choices=("link", "copy"),
        default="link",
        help="Skill 挂载方式：link（软链接热同步，默认）或 copy（独立拷贝）。",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="显式指定 agent-collab 仓库根目录（默认自动推导）。",
    )
    parser.add_argument(
        "--target-root",
        type=Path,
        default=None,
        help="覆盖默认安装目录（主要用于测试或自定义配置目录）。",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="从目标主 Agent 卸载本框架。",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="查看目标主 Agent 当前安装状态。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    registry = create_default_host_registry()
    try:
        adapter = registry.get(args.host)
        if args.status:
            result = adapter.status(target_root=args.target_root)
        elif args.uninstall:
            result = adapter.uninstall(target_root=args.target_root)
        else:
            repo_root = args.repo if args.repo is not None else detect_repo_root()
            result = adapter.install(
                repo_root=repo_root,
                mode=args.mode,
                target_root=args.target_root,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"操作失败: {exc}", file=sys.stderr)
        return 1

    print(result.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
