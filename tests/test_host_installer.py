"""主 Agent 接入安装器（HostAdapter / AntigravityHostAdapter）单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from agent_collab.host.installer import AntigravityHostAdapter, main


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
