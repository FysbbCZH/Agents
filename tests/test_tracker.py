"""WorkspaceTracker 双轨变更追踪单元测试（非 Git 与 Git 场景）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_collab.controller.tracker import (
    WorkspaceTracker,
    detect_report_discrepancies,
    extract_file_diff,
    find_scope_overlaps,
    normalize_scope_paths,
    path_in_scope,
)


def test_non_git_snapshot_diff_and_agents_classification(tmp_path: Path) -> None:
    """非 Git 项目应精准捕获增删改并生成 Unified Diff，同时将 .agents/ 产物单独归类。"""
    workspace = tmp_path / "proj"
    workspace.mkdir()
    (workspace / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (workspace / "remove_me.txt").write_text("bye\n", encoding="utf-8")
    (workspace / ".collabignore").write_text("ignored.log\n", encoding="utf-8")

    collab_meta = workspace / ".agents" / ".agent-collab" / "tasks" / "t1"
    snapshots_dir = collab_meta / "snapshots"
    tracker = WorkspaceTracker(workspace, snapshots_dir)

    before = tracker.capture()
    assert before.mode == "snapshot"

    # 模拟辅助 Agent 修改业务文件、写入 .agents/deepseek 临时脚本、写入被忽略日志、以及框架写元数据
    (workspace / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (workspace / "new_mod.py").write_text("x = 42\n", encoding="utf-8")
    (workspace / "remove_me.txt").unlink()
    (workspace / "ignored.log").write_text("noise\n", encoding="utf-8")

    ds_dir = workspace / ".agents" / "deepseek"
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / "helper.py").write_text("# scratch script\n", encoding="utf-8")

    (collab_meta / "plan.md").parent.mkdir(parents=True, exist_ok=True)
    (collab_meta / "plan.md").write_text("plan\n", encoding="utf-8")

    after = tracker.capture()
    diff_file = collab_meta / "diff.patch"
    summary = tracker.diff(before, after, diff_file)

    assert summary.mode == "snapshot"
    assert summary.created == ["new_mod.py"]
    assert summary.modified == ["app.py"]
    assert summary.deleted == ["remove_me.txt"]
    assert summary.total_changed_project_files == 3

    # .agents/deepseek 产物被单独归类，框架自身 .agents/.agent-collab 不出现
    assert summary.agent_artifacts_created == [".agents/deepseek/helper.py"]
    assert not any(".agent-collab" in p for p in summary.created + summary.agent_artifacts_created)

    patch_text = diff_file.read_text(encoding="utf-8")
    assert "-print('v1')" in patch_text
    assert "+print('v2')" in patch_text
    assert "+x = 42" in patch_text
    assert "helper.py" not in patch_text

    app_diff = extract_file_diff(patch_text, "app.py")
    assert "+print('v2')" in app_diff
    assert "new_mod.py" not in app_diff


def test_git_repo_tracks_only_incremental_round_changes(tmp_path: Path) -> None:
    """Git 仓库即使任务前已有 dirty 修改，也应仅报告本轮增量改动。"""
    workspace = tmp_path / "git_proj"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    (workspace / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (workspace / "committed.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=workspace,
        check=True,
        capture_output=True,
    )

    # 任务开始前用户自己的未提交修改
    (workspace / "committed.py").write_text("a = 2\n", encoding="utf-8")

    snapshots_dir = workspace / ".agents" / ".agent-collab" / "tasks" / "t2" / "snapshots"
    tracker = WorkspaceTracker(workspace, snapshots_dir)
    before = tracker.capture()
    assert before.mode == "git"

    # 本轮辅助 Agent 只新增了 feature.py 和一个被 .gitignore 忽略的 cache.tmp
    (workspace / "feature.py").write_text("def ok(): return True\n", encoding="utf-8")
    (workspace / "cache.tmp").write_text("ignored\n", encoding="utf-8")

    after = tracker.capture()
    summary = tracker.diff(before, after, snapshots_dir.parent / "diff.patch")

    assert summary.mode == "git"
    assert summary.created == ["feature.py"]
    assert summary.modified == []  # committed.py 未在本轮变化
    assert summary.deleted == []


def test_ignore_ds_store_and_detect_discrepancies_and_rollback(tmp_path: Path) -> None:
    """验证 .DS_Store 自动过滤、自报差异检测与非 Git 一键回滚。"""
    workspace = tmp_path / "non_git_rb"
    workspace.mkdir()
    (workspace / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (workspace / "to_delete.py").write_text("old = True\n", encoding="utf-8")

    task_dir = workspace / ".agents" / ".agent-collab" / "tasks" / "t_rb"
    tracker = WorkspaceTracker(workspace, task_dir / "snapshots")
    before = tracker.capture(cache_text_blobs=True)
    snap_file = tracker.save_snapshot(before, task_dir / "rounds" / "round_1" / "pre_snapshot.json")

    # 模拟辅助 Agent 修改 keep.py、删除 to_delete.py、新增 hidden.py、系统生成 .DS_Store
    (workspace / "keep.py").write_text("x = 999\n", encoding="utf-8")
    (workspace / "to_delete.py").unlink()
    (workspace / "hidden.py").write_text("secret = 1\n", encoding="utf-8")
    (workspace / ".DS_Store").write_bytes(b"\x00\x01mac")

    after = tracker.capture(cache_text_blobs=True)
    summary = tracker.diff(before, after, task_dir / "rounds" / "round_1" / "diff.patch")

    assert ".DS_Store" not in summary.created
    assert summary.created == ["hidden.py"]
    assert summary.modified == ["keep.py"]
    assert summary.deleted == ["to_delete.py"]

    # 模拟辅助 Agent 报告漏报了 hidden.py，且幻觉提及不存在的 src/ghost.py
    report = "我修改了 `keep.py`，删除了 `to_delete.py`，并更新了 `src/ghost.py`。"
    discrepancies = detect_report_discrepancies(workspace, summary, report)
    assert any("hidden.py" in d for d in discrepancies)
    assert any("src/ghost.py" in d for d in discrepancies)

    # 执行非 Git 一键回滚
    loaded = WorkspaceTracker.load_snapshot(snap_file)
    rb = tracker.rollback_to_snapshot(loaded, task_id="t_rb", round_number=1)
    assert rb.removed_files == ["hidden.py"]
    assert set(rb.restored_files) == {"keep.py", "to_delete.py"}
    assert not (workspace / "hidden.py").exists()
    assert (workspace / "keep.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (workspace / "to_delete.py").read_text(encoding="utf-8") == "old = True\n"


def test_scope_path_normalization_overlap_and_scoped_diff_rollback(tmp_path: Path) -> None:
    """验证白名单路径规范化、重叠判定、并行变更隔离、越界告警与作用域安全回滚。"""
    assert normalize_scope_paths(["./src/llm/", "src/llm", "tests/test_llm.py"]) == [
        "src/llm",
        "tests/test_llm.py",
    ]
    with pytest.raises(ValueError):
        normalize_scope_paths(["/etc/passwd"])
    with pytest.raises(ValueError):
        normalize_scope_paths(["../escape.py"])

    assert path_in_scope("src/llm/client.py", ["src/llm"]) is True
    assert path_in_scope("src/task/worker.py", ["src/llm"]) is False
    assert find_scope_overlaps(["src/llm"], ["src/task"]) == []
    assert find_scope_overlaps(["src/llm"], ["src/llm/client.py"]) != []
    assert find_scope_overlaps([], ["src/task"]) == ["<workspace-wide>"]

    ws = tmp_path / "scoped_ws"
    (ws / "src" / "llm").mkdir(parents=True)
    (ws / "src" / "task").mkdir(parents=True)
    (ws / "src" / "llm" / "a.py").write_text("v = 1\n", encoding="utf-8")
    (ws / "src" / "task" / "b.py").write_text("v = 1\n", encoding="utf-8")
    (ws / "README.md").write_text("init\n", encoding="utf-8")

    task_dir = ws / ".agents" / ".agent-collab" / "tasks" / "t_scope"
    tracker = WorkspaceTracker(ws, task_dir / "snapshots")
    before = tracker.capture(cache_text_blobs=True)

    # 模拟本任务改了 src/llm/a.py，同时越界改了 README.md，而兄弟任务改了 src/task/b.py
    (ws / "src" / "llm" / "a.py").write_text("v = 2\n", encoding="utf-8")
    (ws / "README.md").write_text("oops\n", encoding="utf-8")
    (ws / "src" / "task" / "b.py").write_text("peer = 99\n", encoding="utf-8")

    after = tracker.capture(cache_text_blobs=True)
    summary = tracker.diff(
        before,
        after,
        task_dir / "diff.patch",
        allowed_paths=["src/llm"],
        concurrent_peer_paths=["src/task"],
    )
    assert summary.modified == ["README.md", "src/llm/a.py"]
    assert summary.out_of_scope_changes == ["README.md"]
    assert summary.excluded_concurrent_changes == ["src/task/b.py"]
    patch_text = (task_dir / "diff.patch").read_text(encoding="utf-8")
    assert "src/task/b.py" not in patch_text
    assert "README.md" in patch_text

    discrepancies = detect_report_discrepancies(ws, summary, "更新了 `src/llm/a.py` 和 `README.md`")
    assert any("out_of_scope_change" in d and "README.md" in d for d in discrepancies)

    # 仅回滚本任务白名单与越界改动，同时保护兄弟任务 src/task/b.py
    rb = tracker.rollback_to_snapshot(
        before,
        task_id="t_scope",
        round_number=1,
        include_paths=["src/llm", "README.md"],
        exclude_paths=["src/task"],
    )
    assert set(rb.restored_files) == {"src/llm/a.py", "README.md"}
    assert (ws / "src" / "llm" / "a.py").read_text(encoding="utf-8") == "v = 1\n"
    assert (ws / "README.md").read_text(encoding="utf-8") == "init\n"
    assert (ws / "src" / "task" / "b.py").read_text(encoding="utf-8") == "peer = 99\n"
