"""TaskManager 全流程闭环与防递归测试。"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from agent_collab.adapters.deepseek import DeepSeekHarnessAdapter
from agent_collab.config import ENV_COLLAB_DEPTH
from agent_collab.controller.manager import (
    ParallelConflictError,
    RecursionForbiddenError,
    TaskManager,
)
from agent_collab.controller.registry import WorkerRegistry
from agent_collab.host.mcp_server import format_task_view
from agent_collab.models import ExecutionPolicy, TaskStatus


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


def _create_parallel_mock_dsh(path: Path) -> Path:
    """模拟支持延时、环境变量断言与分模块写入的 mock dsh。"""
    path.write_text(
        f"""#!{sys.executable}
import json, os, re, sys, time
from pathlib import Path

prompt = sys.stdin.read()
uv_cache = os.environ.get("UV_CACHE_DIR", "")
assert ".agents/.agent-collab/cache/uv" in uv_cache, f"unexpected UV_CACHE_DIR={{uv_cache}}"

delay_m = re.search(r"SLEEP=([0-9.]+)", prompt)
if delay_m:
    time.sleep(float(delay_m.group(1)))

target_m = re.search(r"WRITE=([^\\s]+)", prompt)
target = target_m.group(1) if target_m else "out.txt"
p = Path(target)
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(f"written by {{os.environ.get('AGENT_COLLAB_TASK_ID')}}\\n", encoding="utf-8")

print(json.dumps({{"type": "session", "sessionId": f"s-{{target}}"}}), flush=True)
print(
    json.dumps({{
        "type": "status",
        "phase": "step_end",
        "turn": 1,
        "step": 2,
        "usage": {{"inputTokens": 100, "cacheReadTokens": 900, "outputTokens": 50, "totalTokens": 1050}},
    }}),
    flush=True,
)
print(
    json.dumps({{
        "type": "final",
        "sessionId": f"s-{{target}}",
        "reason": {{"kind": "completed"}},
        "text": f"已完成 `{{target}}`",
    }}),
    flush=True,
)
""",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.mark.asyncio
async def test_sandbox_env_prompt_hints_and_parallel_dispatch_wait_tasks(tmp_path: Path) -> None:
    """验证沙箱缓存重定向、.venv 提示注入、并行冲突拦截、无冲突并行派发、wait_tasks 与并行安全回滚。"""
    mock_dsh = _create_parallel_mock_dsh(tmp_path / "parallel_dsh.py")
    registry = WorkerRegistry()
    registry.register(DeepSeekHarnessAdapter(executable=str(mock_dsh), use_account_patch=False))
    manager = TaskManager(registry=registry)

    ws = tmp_path / "ws_parallel"
    (ws / ".venv" / "bin").mkdir(parents=True)
    (ws / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    # 1. 启动任务 A（限定 src/llm，耗时 0.8s）
    t_a = await manager.dispatch_task(
        worker="deepseek",
        workspace=ws,
        title="开发 LLM 模块",
        plan_markdown="SLEEP=0.8 WRITE=src/llm/client.py",
        allowed_paths=["src/llm"],
    )

    # 验证 prompt 自动注入了 .venv/bin/python -m pytest -q 与白名单红线
    prompt_a = Path(t_a.rounds[0].prompt_file or "").read_text(encoding="utf-8")
    assert ".venv/bin/python -m pytest -q" in prompt_a
    assert "src/llm" in prompt_a

    # 2. 同工作区尝试派发无白名单或重叠白名单的写任务 -> 必须拦截
    with pytest.raises(ParallelConflictError, match="PARALLEL_CONFLICT"):
        await manager.dispatch_task(
            worker="deepseek",
            workspace=ws,
            title="未声明白名单冲突任务",
            plan_markdown="WRITE=src/other.py",
        )
    with pytest.raises(ParallelConflictError, match="PARALLEL_CONFLICT"):
        await manager.dispatch_task(
            worker="deepseek",
            workspace=ws,
            title="白名单重叠冲突任务",
            plan_markdown="WRITE=src/llm/sub.py",
            allowed_paths=["src/llm/sub.py"],
        )

    # 3. 派发无冲突写任务 B（限定 src/task，耗时 0.15s）与只读任务 C -> 全部放行并行！
    t_b = await manager.dispatch_task(
        worker="deepseek",
        workspace=ws,
        title="开发 Task 模块",
        plan_markdown="SLEEP=0.15 WRITE=src/task/engine.py",
        allowed_paths=["src/task"],
    )
    t_ro = await manager.dispatch_task(
        worker="deepseek",
        workspace=ws,
        title="只读巡检",
        plan_markdown="SLEEP=0.05 WRITE=.agents/deepseek/ro.txt",
        policy=ExecutionPolicy.READ_ONLY,
    )

    # 4. wait_tasks(first_completed)：快任务先完成立刻唤醒，慢任务 A 仍在运行
    batch1 = await manager.wait_tasks(
        [t_a.task_id, t_b.task_id],
        wait_sec=5.0,
        return_when="first_completed",
    )
    by_id1 = {r.task_id: r for r in batch1}
    assert by_id1[t_b.task_id].status == TaskStatus.AWAITING_REVIEW
    assert by_id1[t_a.task_id].status == TaskStatus.RUNNING

    # 验证运行中紧凑视图极简且包含 elapsed_sec，已完成紧凑视图包含 cache_hit_rate
    running_view = format_task_view(by_id1[t_a.task_id], compact=True)
    assert "elapsed_sec" in running_view
    assert "rounds" not in running_view
    done_view = format_task_view(by_id1[t_b.task_id], compact=True)
    assert done_view["latest_round"]["usage"]["cache_hit_rate"] == 0.9
    assert done_view["latest_round"]["duration_sec"] is not None

    # 5. wait_tasks(all_completed) 等待全部完成，核验双方变更精准隔离、不互相污染
    batch2 = await manager.wait_tasks(
        [t_a.task_id, t_b.task_id, t_ro.task_id],
        wait_sec=5.0,
        return_when="all_completed",
    )
    by_id2 = {r.task_id: r for r in batch2}
    assert by_id2[t_a.task_id].status == TaskStatus.AWAITING_REVIEW
    ch_a = by_id2[t_a.task_id].rounds[0].changes
    ch_b = by_id2[t_b.task_id].rounds[0].changes
    assert ch_a is not None and ch_b is not None
    assert ch_a.created == ["src/llm/client.py"]
    assert ch_a.excluded_concurrent_changes == ["src/task/engine.py"]
    assert ch_a.discrepancies == []
    assert ch_b.created == ["src/task/engine.py"]
    assert ch_b.discrepancies == []

    # 6. 并行安全回滚：回滚任务 A 只删除 src/llm/client.py，任务 B 的 src/task/engine.py 完好无损
    rb_a = await manager.rollback_round(t_a.task_id, round_number=1)
    assert rb_a.removed_files == ["src/llm/client.py"]
    assert not (ws / "src" / "llm" / "client.py").exists()
    assert (ws / "src" / "task" / "engine.py").is_file()
