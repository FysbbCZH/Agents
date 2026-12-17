"""主 Agent 接入安装器（CLI: agent-collab-install）。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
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


def _is_within(path: Path, parent: Path) -> bool:
    """判断 path 是否位于 parent 目录之下（或等于 parent）。"""
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _resolve_base_python(repo: Path) -> str:
    """解析不依赖仓库本地 .venv 的基础 Python 解释器路径，供独立运行时创建 venv 使用。"""
    raw = getattr(sys, "_base_executable", None) or sys.executable
    try:
        candidate = Path(raw).resolve()
        if candidate.is_file() and not _is_within(candidate, repo):
            return str(candidate)
    except OSError:
        pass
    return ">=3.11"


def _venv_bin_path(venv_dir: Path, name: str) -> Path:
    """跨平台定位虚拟环境内的可执行文件路径。"""
    if os.name == "nt":
        suffix = ".exe" if not name.endswith(".exe") else ""
        return venv_dir / "Scripts" / f"{name}{suffix}"
    return venv_dir / "bin" / name


class AntigravityHostAdapter(HostAdapter):
    """Antigravity 主 Agent 接入适配器（以全局 Plugin 形式安装到 ~/.gemini/config/plugins/agent-collab）。"""

    PLUGIN_NAME = "agent-collab"
    RUNTIME_DIRNAME = "runtime"
    MCP_ENTRY_NAME = "agent-collab-mcp"

    @property
    def name(self) -> str:
        return "antigravity"

    @property
    def description(self) -> str:
        return (
            "Google Antigravity 全局插件适配器（支持 standalone 独立自托管运行时，"
            "以及 link / copy 开发挂载模式）。"
        )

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

    def _build_standalone_runtime(
        self,
        plugin_dir: Path,
        repo: Path,
        uv_bin: str,
    ) -> tuple[Path, Path]:
        """在插件目录内构建完全独立于开发仓库的虚拟环境与 MCP 可执行文件。"""
        runtime_root = plugin_dir / self.RUNTIME_DIRNAME
        runtime_root.mkdir(parents=True, exist_ok=True)
        venv_dir = runtime_root / f"venv-{uuid.uuid4().hex[:8]}"
        base_python = _resolve_base_python(repo)

        try:
            venv_proc = subprocess.run(
                [uv_bin, "venv", "--python", base_python, str(venv_dir)],
                capture_output=True,
                text=True,
            )
            if venv_proc.returncode != 0:
                raise RuntimeError(
                    f"创建独立运行环境失败: {(venv_proc.stderr or venv_proc.stdout).strip()}"
                )

            venv_python = _venv_bin_path(venv_dir, "python")
            # 优先离线安装（利用本机 uv 缓存，极速且不依赖网络）；缓存缺失时自动回退联网安装
            install_proc = subprocess.run(
                [uv_bin, "pip", "install", "--python", str(venv_python), "--offline", str(repo)],
                capture_output=True,
                text=True,
            )
            if install_proc.returncode != 0:
                install_proc = subprocess.run(
                    [uv_bin, "pip", "install", "--python", str(venv_python), str(repo)],
                    capture_output=True,
                    text=True,
                )
            if install_proc.returncode != 0:
                raise RuntimeError(
                    f"安装 agent-collab 到独立运行环境失败: {(install_proc.stderr or install_proc.stdout).strip()}"
                )

            mcp_bin = _venv_bin_path(venv_dir, self.MCP_ENTRY_NAME)
            if not mcp_bin.is_file():
                raise RuntimeError(f"独立运行环境未生成可执行入口: {mcp_bin}")

            # 脱离仓库目录验证模块导入且确保指向独立 venv 内部（非 editable 指向开发仓库）
            verify_code = (
                "import pathlib, agent_collab, agent_collab.host.mcp_server; "
                "print(pathlib.Path(agent_collab.__file__).resolve())"
            )
            verify_proc = subprocess.run(
                [str(venv_python), "-c", verify_code],
                cwd=str(plugin_dir),
                capture_output=True,
                text=True,
            )
            if verify_proc.returncode != 0:
                raise RuntimeError(
                    f"独立运行环境导入自检失败: {(verify_proc.stderr or verify_proc.stdout).strip()}"
                )
            imported_file = Path(verify_proc.stdout.strip().splitlines()[-1])
            if not _is_within(imported_file, venv_dir):
                raise RuntimeError(
                    f"独立运行环境隔离校验失败：模块仍指向外部路径 {imported_file}"
                )
        except Exception:
            self._remove_path(venv_dir)
            raise

        return venv_dir, mcp_bin

    def _cleanup_old_runtimes(self, plugin_dir: Path, keep_venv: Path | None) -> None:
        """清理插件 runtime 目录下不再使用的旧代际 venv（删除被占用目录时静默忽略）。"""
        runtime_root = plugin_dir / self.RUNTIME_DIRNAME
        if not runtime_root.is_dir():
            return
        keep_resolved = keep_venv.resolve() if keep_venv is not None else None
        for child in list(runtime_root.iterdir()):
            if keep_resolved is not None and child.resolve() == keep_resolved:
                continue
            try:
                self._remove_path(child)
            except OSError:
                pass
        if keep_venv is None:
            try:
                if not any(runtime_root.iterdir()):
                    runtime_root.rmdir()
            except OSError:
                pass

    def install(
        self,
        repo_root: Path,
        *,
        mode: InstallMode = "standalone",
        target_root: Path | None = None,
        uv_executable: str | None = None,
    ) -> HostInstallResult:
        repo = repo_root.expanduser().resolve()
        skill_sources = self._discover_repo_skills(repo)

        uv_bin = resolve_uv_executable(uv_executable)
        plugin_dir = self._plugin_dir(target_root)
        plugin_dir.mkdir(parents=True, exist_ok=True)

        # 1. 根据模式准备 MCP 启动配置（standalone 先构建完新运行时再切配置，保证升级原子安全）
        active_venv: Path | None = None
        if mode == "standalone":
            active_venv, mcp_bin = self._build_standalone_runtime(plugin_dir, repo, uv_bin)
            mcp_server_entry: dict[str, object] = {
                "command": str(mcp_bin),
                "args": [],
            }
            mcp_command_str = str(mcp_bin)
        else:
            mcp_server_entry = {
                "command": uv_bin,
                "args": [
                    "--directory",
                    str(repo),
                    "run",
                    self.MCP_ENTRY_NAME,
                ],
            }
            mcp_command_str = f"{uv_bin} --directory {repo} run {self.MCP_ENTRY_NAME}"

        # 2. 写入 plugin.json
        plugin_manifest = {
            "name": "Agent Collab",
            "version": __version__,
            "description": "多 Agent 协作调度框架（MCP Server + agent-collab 与 dev-by-spec 系列技能包）",
        }
        (plugin_dir / "plugin.json").write_text(
            json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 3. 写入 mcp_config.json
        mcp_config = {
            "mcpServers": {
                "agent-collab": mcp_server_entry,
            }
        }
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps(mcp_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 4. 清理旧代际独立运行时（standalone 保留最新 venv；切换回 link/copy 时清理旧 runtime）
        self._cleanup_old_runtimes(plugin_dir, keep_venv=active_venv)

        # 5. 挂载仓库中全部 skills/*（standalone/copy 独立拷贝，link 软链接热同步）
        skills_parent = plugin_dir / "skills"
        skills_parent.mkdir(parents=True, exist_ok=True)
        expected_names = {src.name for src in skill_sources}
        # 清理旧版残留或已删除的技能挂载
        for existing in list(skills_parent.iterdir()):
            if existing.name not in expected_names:
                self._remove_path(existing)

        actual_mode: InstallMode = mode
        mounted_names: list[str] = []
        copy_ignore = shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc")
        for src_skill_dir in skill_sources:
            dest_skill_dir = skills_parent / src_skill_dir.name
            self._remove_path(dest_skill_dir)
            if mode == "link":
                try:
                    dest_skill_dir.symlink_to(src_skill_dir, target_is_directory=True)
                except OSError:
                    shutil.copytree(src_skill_dir, dest_skill_dir, ignore=copy_ignore)
                    actual_mode = "copy"
            else:
                shutil.copytree(src_skill_dir, dest_skill_dir, ignore=copy_ignore)
            mounted_names.append(src_skill_dir.name)

        details: dict[str, str] = {
            "plugin_json": str(plugin_dir / "plugin.json"),
            "mcp_config": str(plugin_dir / "mcp_config.json"),
            "skills_dir": str(skills_parent),
            "skills": ", ".join(mounted_names),
            "health": "ok",
        }
        if active_venv is not None:
            details["runtime_venv"] = str(active_venv)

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
            healthy=True,
            install_dir=str(plugin_dir),
            mode=actual_mode,
            mcp_command=mcp_command_str,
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
            healthy=True,
            install_dir=str(plugin_dir),
            details={"removed": str(existed)},
        )

    def status(self, *, target_root: Path | None = None) -> HostInstallResult:
        plugin_dir = self._plugin_dir(target_root)
        mcp_path = plugin_dir / "mcp_config.json"
        skills_parent = plugin_dir / "skills"
        installed = (plugin_dir / "plugin.json").is_file() and mcp_path.is_file()

        mounted_skills: list[str] = []
        broken_skills: list[str] = []
        has_skill_symlink = False
        has_skill_copy = False
        if skills_parent.is_dir():
            for child in sorted(skills_parent.iterdir()):
                if child.is_symlink():
                    has_skill_symlink = True
                    if not child.exists():
                        try:
                            target = os.readlink(child)
                        except OSError:
                            target = "?"
                        broken_skills.append(f"{child.name} -> {target}")
                        continue
                elif child.is_dir():
                    has_skill_copy = True
                if (child / "SKILL.md").is_file():
                    mounted_skills.append(child.name)

        issues: list[str] = []
        mcp_cmd: str | None = None
        is_standalone_cmd = False
        if mcp_path.is_file():
            try:
                cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
                srv = (cfg.get("mcpServers") or {}).get("agent-collab") or {}
                cmd = srv.get("command")
                args_list = [str(a) for a in (srv.get("args") or [])]
                if not cmd:
                    issues.append("mcp_config.json 缺少 agent-collab.command 配置")
                else:
                    mcp_cmd = f"{cmd} {' '.join(args_list)}".strip()
                    cmd_path = Path(str(cmd))
                    runtime_root = plugin_dir / self.RUNTIME_DIRNAME
                    if cmd_path.is_absolute() and _is_within(cmd_path, runtime_root):
                        is_standalone_cmd = True
                    if cmd_path.is_absolute():
                        if not cmd_path.is_file():
                            issues.append(f"MCP 可执行文件不存在: {cmd_path}")
                    elif shutil.which(str(cmd)) is None:
                        issues.append(f"在 PATH 中找不到 MCP 命令: {cmd}")

                    # 检查 --directory <path> 指向的目录是否存在（常见于仓库被移动/重命名）
                    for idx, arg in enumerate(args_list):
                        if arg == "--directory" and idx + 1 < len(args_list):
                            target_dir = Path(args_list[idx + 1])
                            if not target_dir.is_dir():
                                issues.append(f"MCP 工作目录不存在（可能已被移动或重命名）: {target_dir}")
            except (OSError, json.JSONDecodeError) as exc:
                issues.append(f"mcp_config.json 读取或解析失败: {exc}")

        if broken_skills:
            issues.append(f"检测到悬空 Skill 软链接: {', '.join(broken_skills)}")
        if installed and not mounted_skills:
            issues.append("未检测到任何有效挂载的 Skill（缺少 SKILL.md）")

        mode: str | None = None
        if is_standalone_cmd:
            mode = "standalone"
        elif has_skill_symlink:
            mode = "link"
        elif has_skill_copy:
            mode = "copy"

        healthy = installed and not issues
        details: dict[str, str] = {}
        if mounted_skills:
            details["skills"] = ", ".join(mounted_skills)
        if not installed:
            details["health"] = "not_installed"
        elif healthy:
            details["health"] = "ok"
        else:
            details["health"] = "broken"
            details["issues"] = "; ".join(issues)
            details["fix_hint"] = "请在仓库目录重新执行: uv run agent-collab-install --host antigravity"

        return HostInstallResult(
            host=self.name,
            action="status",
            installed=installed,
            healthy=healthy,
            install_dir=str(plugin_dir),
            mode=mode,
            mcp_command=mcp_cmd,
            details=details,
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
        choices=("standalone", "link", "copy"),
        default="standalone",
        help=(
            "安装模式：standalone（默认，独立虚拟环境 + 技能拷贝，彻底解耦开发目录）、"
            "link（uv 运行开发仓库 + 技能软链接热同步）或 copy（uv 运行开发仓库 + 技能拷贝）。"
        ),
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
    if args.status and result.installed and not result.healthy:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
