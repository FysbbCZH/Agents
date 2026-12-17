"""主 Agent 接入安装器（HostAdapter / AntigravityHostAdapter）单元测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from agent_collab.host.installer import AntigravityHostAdapter, detect_repo_root, main


def _make_fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fake_repo"
    for name, body in (
        ("agent-collab", "# SOP v1\n"),
        ("dev-by-spec", "# Spec Plan\n"),
        ("dev-by-spec-coding", "# Spec Coding\n"),
        ("dev-by-spec-make", "# Spec Make\n"),
    ):
        skill_dir = repo / "skills" / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'agent-collab'\n", encoding="utf-8")
    return repo


def test_antigravity_install_link_status_and_uninstall(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_root = tmp_path / "plugins"
    adapter = AntigravityHostAdapter()

    # 1. link 模式安装
    res = adapter.install(
        repo_root=repo,
        mode="link",
        target_root=plugins_root,
        uv_executable="/usr/local/bin/uv",
    )
    assert res.installed is True
    assert res.mode == "link"

    plugin_dir = plugins_root / "agent-collab"
    assert (plugin_dir / "plugin.json").is_file()
    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["agent-collab"]
    assert srv["command"] == "/usr/local/bin/uv"
    assert srv["args"] == ["--directory", str(repo.resolve()), "run", "agent-collab-mcp"]

    skill_link = plugin_dir / "skills" / "agent-collab"
    assert skill_link.is_symlink()
    # 验证修改源 Skill 立即透传可见
    (repo / "skills" / "agent-collab" / "SKILL.md").write_text("# SOP v2\n", encoding="utf-8")
    assert (skill_link / "SKILL.md").read_text(encoding="utf-8") == "# SOP v2\n"

    # 2. 状态查询
    st = adapter.status(target_root=plugins_root)
    assert st.installed is True
    assert st.mode == "link"
    assert "/usr/local/bin/uv" in (st.mcp_command or "")

    # 3. 卸载
    un = adapter.uninstall(target_root=plugins_root)
    assert un.installed is False
    assert not plugin_dir.exists()


def test_antigravity_install_copy_mode_via_cli(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_root = tmp_path / "plugins_cli"

    rc = main(
        [
            "--host",
            "antigravity",
            "--mode",
            "copy",
            "--repo",
            str(repo),
            "--target-root",
            str(plugins_root),
        ]
    )
    assert rc == 0
    skill_dir = plugins_root / "agent-collab" / "skills" / "agent-collab"
    assert skill_dir.is_dir() and not skill_dir.is_symlink()
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == "# SOP v1\n"


def test_antigravity_mounts_all_skills_and_warns_legacy_dev_by_spec(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_root = tmp_path / "plugins_warn"
    # 模拟已存在旧的独立 dev-by-spec 插件
    (plugins_root / "dev-by-spec").mkdir(parents=True)

    adapter = AntigravityHostAdapter()
    res = adapter.install(
        repo_root=repo,
        mode="link",
        target_root=plugins_root,
        uv_executable="/usr/local/bin/uv",
    )
    assert "agent-collab" in res.details["skills"]
    assert "dev-by-spec-coding" in res.details["skills"]
    assert "duplicate_plugin_warning" in res.details

    st = adapter.status(target_root=plugins_root)
    assert "dev-by-spec-make" in st.details["skills"]


def test_antigravity_status_detects_missing_repo_and_broken_symlinks(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_root = tmp_path / "plugins_broken"
    adapter = AntigravityHostAdapter()

    adapter.install(
        repo_root=repo,
        mode="link",
        target_root=plugins_root,
    )

    # 模拟本地仓库被误重命名，复现断链与 --directory 失效故障
    renamed = tmp_path / "renamed_repo"
    repo.rename(renamed)

    st = adapter.status(target_root=plugins_root)
    assert st.installed is True
    assert st.healthy is False
    assert st.mode == "link"
    assert st.details["health"] == "broken"
    assert "MCP 工作目录不存在" in st.details["issues"]
    assert "悬空 Skill 软链接" in st.details["issues"]

    # CLI --status 在已安装但配置损坏时应返回非 0 退出码
    rc = main(["--host", "antigravity", "--status", "--target-root", str(plugins_root)])
    assert rc == 1


def test_antigravity_install_standalone_survives_repo_removal(tmp_path: Path) -> None:
    real_repo = detect_repo_root()
    # 复制一份临时源码仓库用于验证脱离源目录后的完全隔离性
    temp_repo = tmp_path / "temp_agents_repo"
    shutil.copytree(
        real_repo,
        temp_repo,
        ignore=shutil.ignore_patterns(".git", ".venv", ".pytest_cache", "__pycache__", ".DS_Store"),
    )

    plugins_root = tmp_path / "plugins_standalone"
    adapter = AntigravityHostAdapter()

    res1 = adapter.install(
        repo_root=temp_repo,
        mode="standalone",
        target_root=plugins_root,
    )
    assert res1.installed is True
    assert res1.healthy is True
    assert res1.mode == "standalone"
    venv1 = Path(res1.details["runtime_venv"])
    assert venv1.is_dir()

    plugin_dir = plugins_root / "agent-collab"
    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["agent-collab"]
    mcp_bin = Path(srv["command"])
    assert mcp_bin.is_file()
    assert srv["args"] == []
    assert not (plugin_dir / "skills" / "agent-collab").is_symlink()

    # 再次安装升级，验证旧代际 venv 会被自动清理
    res2 = adapter.install(
        repo_root=temp_repo,
        mode="standalone",
        target_root=plugins_root,
    )
    venv2 = Path(res2.details["runtime_venv"])
    assert venv2.is_dir()
    assert venv2 != venv1
    assert not venv1.exists()

    # 彻底删除临时源仓库后，独立 MCP 与 Skill 仍保持健康且能正常完成 MCP 协议握手
    shutil.rmtree(temp_repo)

    st = adapter.status(target_root=plugins_root)
    assert st.installed is True
    assert st.healthy is True
    assert st.mode == "standalone"
    assert st.details["health"] == "ok"
    assert "agent-collab" in st.details["skills"]

    mcp_cfg2 = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv2 = mcp_cfg2["mcpServers"]["agent-collab"]
    init_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0.1"},
            },
        }
    ) + "\n"
    proc = subprocess.run(
        [srv2["command"], *srv2["args"]],
        input=init_req,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.strip().splitlines()[0])
    assert resp["result"]["serverInfo"]["name"] == "agent-collab"
