"""TaskManager 全流程闭环与防递归测试。"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from agent_collab.adapters.deepseek import DeepSeekHarnessAdapter
from agent_collab.config import ENV_COLLAB_DEPTH
from agent_collab.controller.manager import RecursionForbiddenError, TaskManager
from agent_collab.controller.registry import WorkerRegistry
from agent_collab.models import TaskStatus


def _create_mock_dsh(path: Path) -> Path:
    path.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

assert os.environ.get("AGENT_COLLAB_ROLE") == "worker"
assert os.environ.get("AGENT_COLLAB_DEPTH") == "1"

args = sys.argv[1:]
session_id = "session-e2e-01"
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]

prompt = sys.stdin.read()
print(json.dumps({{"type": "session", "sessionId": session_id}}), flush=True)

if "返工意见" in prompt:
    Path("calc.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    msg = "已修复 calc.py 的加法实现"
else:
    Path("calc.py").write_text("def add(a, b):\\n    return a - b\\n", encoding="utf-8")
    scratch = Path(".agents/deepseek")
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / "notes.txt").write_text("temp note\\n", encoding="utf-8")
    msg = "已完成初版 calc.py"

print(json.dumps({{"type": "final", "sessionId": session_id, "reason": {{"kind": "completed"}}, "text": msg}}), flush=True)
""",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.mark.asyncio
async def test_full_dispatch_review_revision_accept_cycle(tmp_path: Path) -> None:
    """验证：派发 -> 客观非 Git Diff -> 打回返工复用 session -> 验收清理。"""
    mock_dsh = _create_mock_dsh(tmp_path / "mock_dsh.py")
    registry = WorkerRegistry()
    registry.register(DeepSeekHarnessAdapter(executable=str(mock_dsh)))
    manager = TaskManager(registry=registry)

    ws = tmp_path / "workspace"
    ws.mkdir()

    # 1. 派发任务
    task = await manager.dispatch_task(
        worker="deepseek",
        workspace=ws,
        title="实现加法函数",
        plan_markdown="在 calc.py 中实现 add(a, b) 返回两数之和。",
    )
    assert task.status == TaskStatus.RUNNING
    assert (ws / ".agents" / ".agent-collab" / "tasks" / task.task_id / "plan.md").is_file()
    assert (ws / ".agents" / "deepseek").is_dir()

    # 2. 等待首轮完成并核验客观 Diff
    task = await manager.wait_task(task.task_id, wait_sec=10)
    assert task.status == TaskStatus.AWAITING_REVIEW
    assert task.session_id == "session-e2e-01"
    r1 = task.rounds[0]
    assert r1.changes is not None
    assert r1.changes.created == ["calc.py"]
    assert r1.changes.agent_artifacts_created == [".agents/deepseek/notes.txt"]
    diff1 = manager.get_task_diff(task.task_id, round_number=1, file_path="calc.py")
    assert "+    return a - b" in diff1

    # 3. 主 Agent 发现写成了减法，打回返工
    task = await manager.request_revision(
        task.task_id,
        feedback_markdown="calc.py 中 `return a - b` 写错了，应改为 `return a + b`。",
    )
    assert task.status == TaskStatus.REVISING
    assert task.current_round == 2

    task = await manager.wait_task(task.task_id, wait_sec=10)
    assert task.status == TaskStatus.AWAITING_REVIEW
    r2 = task.rounds[1]
    assert r2.session_id == "session-e2e-01"
    assert r2.changes is not None
    assert r2.changes.modified == ["calc.py"]
    diff2 = manager.get_task_diff(task.task_id, round_number=2)
    assert "-    return a - b" in diff2
    assert "+    return a + b" in diff2

    # 4. 验收通过并清理快照缓存
    task = await manager.accept_task(task.task_id, cleanup_snapshots=True)
    assert task.status == TaskStatus.COMPLETED
    snapshots_dir = ws / ".agents" / ".agent-collab" / "tasks" / task.task_id / "snapshots"
    assert not snapshots_dir.exists()


@pytest.mark.asyncio
async def test_recursion_guard_blocks_nested_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当处于辅助 Agent 上下文 (AGENT_COLLAB_DEPTH=1) 时必须拒绝递归调度。"""
    monkeypatch.setenv(ENV_COLLAB_DEPTH, "1")
    manager = TaskManager()
    with pytest.raises(RecursionForbiddenError, match="RECURSION_FORBIDDEN"):
        await manager.dispatch_task(
            worker="deepseek",
            workspace=tmp_path,
            title="nested",
            plan_markdown="should fail",
        )


@pytest.mark.asyncio
async def test_load_list_and_rollback_round(tmp_path: Path) -> None:
    """验证跨进程恢复、工作区历史任务列表扫描与按轮次一键回滚。"""
    mock_dsh = _create_mock_dsh(tmp_path / "mock_dsh_rb.py")
    registry = WorkerRegistry()
    registry.register(DeepSeekHarnessAdapter(executable=str(mock_dsh), use_account_patch=False))
    manager1 = TaskManager(registry=registry)

    ws = tmp_path / "ws_rb"
    ws.mkdir()
    (ws / "existing.py").write_text("v = 0\n", encoding="utf-8")

    task = await manager1.dispatch_task(
        worker="deepseek",
        workspace=ws,
        title="测试回滚",
        plan_markdown="创建 calc.py",
        reasoning_effort="low",
    )
    task = await manager1.wait_task(task.task_id, wait_sec=10)
    assert (ws / "calc.py").is_file()

    # 模拟新进程重新初始化 TaskManager
    manager2 = TaskManager(registry=registry)
    found = manager2.list_workspace_tasks(ws)
    assert len(found) == 1
    assert found[0].task_id == task.task_id

    loaded = manager2.load_task(ws, task.task_id)
    assert loaded.reasoning_effort == "low"

    rb = await manager2.rollback_round(task.task_id, round_number=1)
    assert rb.removed_files == ["calc.py"]
    assert not (ws / "calc.py").exists()
    assert (ws / "existing.py").read_text(encoding="utf-8") == "v = 0\n"
