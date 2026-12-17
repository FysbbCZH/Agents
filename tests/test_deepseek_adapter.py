"""DeepSeekHarnessAdapter 单元测试（NDJSON 解析、命令构建与 Mock 子进程）。"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from agent_collab.adapters.deepseek import (
    DEFAULT_REASONING_EFFORT,
    DeepSeekHarnessAdapter,
    apply_dsh_event,
    build_runtime_patch_yaml,
    normalize_reasoning_effort,
    parse_dsh_event,
    read_desktop_account_defaults,
)
from agent_collab.models import ExecutionPolicy, WorkerRunRequest, WorkerRunStatus


def test_parse_and_apply_dsh_events() -> None:
    status = WorkerRunStatus(state="running")
    lines = [
        '{"type":"session","sessionId":"session-abc","cwd":"/tmp/x"}',
        '{"type":"status","phase":"step_start","turn":1,"step":2}',
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"completed"},"text":"全部完成"}',
    ]
    for line in lines:
        ev = parse_dsh_event(line)
        assert ev is not None
        apply_dsh_event(status, ev)

    assert status.session_id == "session-abc"
    assert status.phase == "step_start"
    assert status.turn == 1
    assert status.step == 2
    assert status.state == "succeeded"
    assert status.final_text == "全部完成"


def test_apply_dsh_error_event() -> None:
    status = WorkerRunStatus(state="running")
    ev = parse_dsh_event(
        '{"type":"final","sessionId":"session-err","reason":{"kind":"error","error":{"code":"MISSING_CREDENTIAL","message":"no key"}},"text":""}'
    )
    assert ev is not None
    apply_dsh_event(status, ev)
    assert status.state == "failed"
    assert status.error_code == "MISSING_CREDENTIAL"
    assert status.error_message == "no key"


def test_build_command_flags(tmp_path: Path) -> None:
    fake_dsh = tmp_path / "dsh"
    fake_dsh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_dsh.chmod(fake_dsh.stat().st_mode | stat.S_IEXEC)

    adapter = DeepSeekHarnessAdapter(executable=str(fake_dsh))
    req = WorkerRunRequest(
        task_id="task-1",
        round_number=1,
        workspace=tmp_path,
        prompt="hello",
        policy=ExecutionPolicy.WORKSPACE_WRITE,
        round_dir=tmp_path / "r1",
    )
    cmd = adapter.build_command(req, session_id="session-123")
    assert cmd[:6] == [
        str(fake_dsh),
        "--profile",
        "headless",
        "--json",
        "--permission-mode",
        "workspace-write",
    ]
    assert "--approval-policy" in cmd and "never" in cmd
    assert "--session-id" in cmd and "session-123" in cmd
    assert cmd[-1] == "-"


@pytest.mark.asyncio
async def test_mock_dsh_start_and_resume(tmp_path: Path) -> None:
    """用 Python 伪造 dsh CLI，验证 start/resume、stdin 传递、stderr 隔离与文件修改。"""
    fake_dsh = tmp_path / "fake_dsh.py"
    fake_dsh.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
session_id = "session-mock-001"
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]

prompt = sys.stdin.read()
sys.stderr.write("dsh: simulated socks warning\\n")
sys.stderr.flush()

print(json.dumps({{"type": "session", "sessionId": session_id, "cwd": os.getcwd()}}), flush=True)
print(json.dumps({{"type": "status", "phase": "turn_start", "turn": 1}}), flush=True)

if "返工意见" in prompt:
    Path("hello.txt").write_text("fixed\\n", encoding="utf-8")
    msg = "已按返工意见修复 hello.txt"
else:
    Path("hello.txt").write_text("draft\\n", encoding="utf-8")
    msg = "已创建 hello.txt"

print(json.dumps({{"type": "final", "sessionId": session_id, "reason": {{"kind": "completed"}}, "text": msg}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_dsh.chmod(fake_dsh.stat().st_mode | stat.S_IEXEC)

    ws = tmp_path / "ws"
    ws.mkdir()
    adapter = DeepSeekHarnessAdapter(executable=str(fake_dsh))

    req1 = WorkerRunRequest(
        task_id="t1",
        round_number=1,
        workspace=ws,
        prompt="请创建 hello.txt",
        round_dir=tmp_path / "r1",
    )
    h1 = await adapter.start(req1)
    st1 = await adapter.wait(h1, timeout_sec=10)
    assert st1.state == "succeeded"
    assert st1.session_id == "session-mock-001"
    assert "已创建" in st1.final_text
    assert (ws / "hello.txt").read_text(encoding="utf-8") == "draft\n"
    assert "socks warning" in (tmp_path / "r1" / "stderr.log").read_text(encoding="utf-8")

    req2 = WorkerRunRequest(
        task_id="t1",
        round_number=2,
        workspace=ws,
        prompt="# 返工意见\n改成 fixed",
        round_dir=tmp_path / "r2",
    )
    h2 = await adapter.resume(st1.session_id, req2)
    st2 = await adapter.wait(h2, timeout_sec=10)
    assert st2.state == "succeeded"
    assert st2.session_id == "session-mock-001"
    assert (ws / "hello.txt").read_text(encoding="utf-8") == "fixed\n"


def test_parse_tool_call_and_usage_events() -> None:
    """验证 tool_call 与 step_end.usage 的实时累加与解析。"""
    status = WorkerRunStatus(state="running")
    events = [
        '{"type":"status","phase":"step_start","turn":1,"step":1}',
        '{"type":"tool_call","tool":"write","input":{"path":"pomodoro/engine.py"}}',
        '{"type":"tool_result","status":"completed"}',
        '{"type":"status","phase":"step_end","turn":1,"step":1,"usage":{"inputTokens":100,"cacheReadTokens":500,"outputTokens":80,"totalTokens":680}}',
        '{"type":"tool_call","tool":"bash","input":{"description":"Run unit tests","command":"pytest"}}',
        '{"type":"status","phase":"step_end","turn":1,"step":2,"usage":{"inputTokens":50,"cacheReadTokens":600,"outputTokens":40,"totalTokens":690}}',
    ]
    for line in events:
        ev = parse_dsh_event(line)
        assert ev is not None
        apply_dsh_event(status, ev)

    assert status.step == 2
    assert status.tool_call_count == 2
    assert status.last_tool == "bash"
    assert status.last_tool_desc == "Run unit tests"
    assert status.usage.input_tokens == 150
    assert status.usage.cache_read_tokens == 1100
    assert status.usage.output_tokens == 120
    assert status.usage.total_tokens == 1370


def test_build_runtime_patch_yaml() -> None:
    yml = build_runtime_patch_yaml(
        enable_account_auth=True,
        model="deepseek-flash",
        reasoning_effort="low",
    )
    assert yml is not None
    assert "provider: deepseek-account" in yml
    assert "reasoningEffort: low" in yml

    with pytest.raises(ValueError):
        build_runtime_patch_yaml(enable_account_auth=False, reasoning_effort="ultra")


def test_deepseek_flash_medium_effort_normalizes_to_high(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """deepseek-flash 不支持 medium，应自动归一化为 high；其他模型保留 medium。"""
    assert DEFAULT_REASONING_EFFORT == "high"
    assert normalize_reasoning_effort("deepseek-flash", "medium") == "high"
    assert normalize_reasoning_effort("deepseek-flash", "low") == "low"
    assert normalize_reasoning_effort("deepseek-chat", "medium") == "medium"

    yml_flash = build_runtime_patch_yaml(
        enable_account_auth=True,
        model=None,
        reasoning_effort="medium",
    )
    assert yml_flash is not None
    assert "model: deepseek-flash" in yml_flash
    assert "reasoningEffort: high" in yml_flash

    # 验证从模拟桌面配置读取默认 model 与 reasoningEffort
    dsh_home = tmp_path / "dsh_home"
    patch_file = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    patch_file.parent.mkdir(parents=True)
    patch_file.write_text(
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: deepseek-account\n"
        "    model: deepseek-flash\n"
        "    reasoningEffort: high\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(dsh_home))
    assert read_desktop_account_defaults() == ("deepseek-flash", "high")


def test_build_command_includes_extra_writable_dirs(tmp_path: Path) -> None:
    fake_dsh = tmp_path / "dsh"
    fake_dsh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_dsh.chmod(fake_dsh.stat().st_mode | stat.S_IEXEC)

    extra_dir = tmp_path / "shared_dir"
    extra_dir.mkdir()
    adapter = DeepSeekHarnessAdapter(executable=str(fake_dsh))
    req = WorkerRunRequest(
        task_id="task-add-dir",
        round_number=1,
        workspace=tmp_path,
        prompt="hi",
        round_dir=tmp_path / "r1",
        extra_writable_dirs=[extra_dir],
    )
    cmd = adapter.build_command(req)
    idx = cmd.index("--add-dir")
    assert cmd[idx + 1] == str(extra_dir.resolve())


@pytest.mark.asyncio
async def test_idle_timeout_kills_stalled_worker(tmp_path: Path) -> None:
    """当子进程长时间无新 stdout 事件时，应触发 IDLE_TIMEOUT 快速熔断。"""
    stalled_dsh = tmp_path / "stalled_dsh.py"
    stalled_dsh.write_text(
        f"""#!{sys.executable}
import json, sys, time
sys.stdin.read()
print(json.dumps({{"type": "session", "sessionId": "session-stall"}}), flush=True)
print(json.dumps({{"type": "tool_call", "tool": "bash", "input": {{"description": "hanging command"}}}}), flush=True)
time.sleep(30)
""",
        encoding="utf-8",
    )
    stalled_dsh.chmod(stalled_dsh.stat().st_mode | stat.S_IEXEC)

    ws = tmp_path / "ws"
    ws.mkdir()
    adapter = DeepSeekHarnessAdapter(executable=str(stalled_dsh), use_account_patch=False)
    req = WorkerRunRequest(
        task_id="t-idle",
        round_number=1,
        workspace=ws,
        prompt="hang",
        timeout_sec=30,
        idle_timeout_sec=1,
        round_dir=tmp_path / "r1",
    )
    handle = await adapter.start(req)
    status = await adapter.wait(handle, timeout_sec=10)
    assert status.state == "timeout"
    assert status.error_code == "IDLE_TIMEOUT"
    assert status.last_tool == "bash"
    assert "hanging command" == status.last_tool_desc
