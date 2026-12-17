"""DeepSeek Harness (dsh headless) 辅助 Agent 适配器。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_collab.adapters.base import WorkerAdapter, WorkerHandle
from agent_collab.config import DEFAULT_DSH_MACOS_PATHS
from agent_collab.models import (
    ExecutionPolicy,
    HealthStatus,
    WorkerCapability,
    WorkerRunRequest,
    WorkerRunStatus,
    utc_now,
)

POLICY_TO_DSH_PRESET: dict[ExecutionPolicy, str] = {
    ExecutionPolicy.READ_ONLY: "read-only",
    ExecutionPolicy.WORKSPACE_WRITE: "workspace-write",
    ExecutionPolicy.FULL_AUTO: "danger-full-access",
}

VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high"})
DEFAULT_ACCOUNT_MODEL = "deepseek-flash"
DEFAULT_REASONING_EFFORT = "high"
# 已知模型不支持特定 reasoningEffort 时的安全映射，避免 1~2 秒前置参数失败
MODEL_REASONING_EFFORT_ALIASES: dict[str, dict[str, str]] = {
    "deepseek-flash": {
        "medium": "high",
    },
}


def _get_desktop_patch_path() -> Path:
    dsh_home = Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh")))
    return dsh_home / "profiles" / "desktop" / "cordis.patch.yml"


def has_desktop_account_setup() -> bool:
    """检查用户是否已在 ~/.dsh 桌面端配置了 DeepSeek 账号登录。"""
    desktop_patch = _get_desktop_patch_path()
    if not desktop_patch.is_file():
        return False
    try:
        content = desktop_patch.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "deepseek-account" in content


def read_desktop_account_defaults() -> tuple[str | None, str | None]:
    """从桌面端 cordis.patch.yml 中轻量提取 agent-default-model 的默认 model 与 reasoningEffort。"""
    desktop_patch = _get_desktop_patch_path()
    if not desktop_patch.is_file():
        return None, None
    try:
        lines = desktop_patch.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None, None

    in_target_block = False
    model: str | None = None
    effort: str | None = None
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- id:"):
            in_target_block = stripped.split(":", 1)[1].strip().strip("\"'") == "agent-default-model"
            continue
        if not in_target_block:
            continue
        if stripped.startswith("model:"):
            val = stripped.split(":", 1)[1].strip().strip("\"'")
            if val:
                model = val
        elif stripped.startswith("reasoningEffort:"):
            val = stripped.split(":", 1)[1].strip().strip("\"'")
            if val in VALID_REASONING_EFFORTS:
                effort = val
    return model, effort


def normalize_reasoning_effort(
    model: str | None,
    reasoning_effort: str | None,
) -> str | None:
    """校验并按模型兼容性归一化 reasoning_effort（如 deepseek-flash 不支持 medium 时自动升级为 high）。"""
    if reasoning_effort is None:
        return None
    if reasoning_effort not in VALID_REASONING_EFFORTS:
        raise ValueError(
            f"不支持的 reasoning_effort={reasoning_effort!r}，可选: {sorted(VALID_REASONING_EFFORTS)}"
        )
    if model:
        aliases = MODEL_REASONING_EFFORT_ALIASES.get(model)
        if aliases and reasoning_effort in aliases:
            return aliases[reasoning_effort]
    return reasoning_effort


def build_runtime_patch_yaml(
    *,
    enable_account_auth: bool,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> str | None:
    """根据认证方式与模型参数动态生成 dsh --patch YAML 内容。"""
    effective_model = model or (DEFAULT_ACCOUNT_MODEL if enable_account_auth else None)
    effective_effort = normalize_reasoning_effort(effective_model, reasoning_effort)

    blocks: list[str] = []
    if enable_account_auth:
        blocks.append(
            "- id: credentials\n"
            "  disabled: false\n"
            "- id: authorization\n"
            "  disabled: false\n"
            "- id: deepseek-account\n"
            "  disabled: false"
        )

    model_cfg_lines: list[str] = []
    if enable_account_auth:
        model_cfg_lines.append("    provider: deepseek-account")
    if effective_model:
        model_cfg_lines.append(f"    model: {effective_model}")
    if effective_effort:
        model_cfg_lines.append(f"    reasoningEffort: {effective_effort}")

    if model_cfg_lines:
        blocks.append(
            "- id: agent-default-model\n  config:\n" + "\n".join(model_cfg_lines)
        )

    if not blocks:
        return None
    return "\n".join(blocks) + "\n"


def resolve_dsh_executable(explicit_path: str | None = None) -> str | None:
    """按「显式路径 -> DSH_BIN 环境变量 -> PATH -> macOS 默认路径」查找 dsh。"""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_bin = os.environ.get("DSH_BIN")
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("dsh")
    if which_bin:
        candidates.append(which_bin)
    candidates.extend(DEFAULT_DSH_MACOS_PATHS)

    for candidate in candidates:
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def parse_dsh_event(line: str) -> dict[str, Any] | None:
    """解析单行 dsh --json NDJSON 输出，忽略非 JSON 噪音行。"""
    text = line.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _summarize_tool_input(tool_input: Any) -> str | None:
    """从 tool_call 的 input 中提取简短可读描述（最多 120 字）。"""
    if not isinstance(tool_input, dict):
        return None
    for key in ("description", "path", "file_path", "command", "pattern", "query"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            one_line = " ".join(val.strip().splitlines())
            return one_line[:117] + "..." if len(one_line) > 120 else one_line
    return None


def apply_dsh_event(
    status: WorkerRunStatus,
    event: dict[str, Any],
    text_chunks: list[str] | None = None,
) -> None:
    """将单条 dsh NDJSON 事件合并更新到 WorkerRunStatus 中。"""
    status.last_activity_at = utc_now()
    ev_type = event.get("type")

    if ev_type == "session":
        sid = event.get("sessionId")
        if isinstance(sid, str) and sid:
            status.session_id = sid
    elif ev_type == "status":
        phase = event.get("phase")
        if isinstance(phase, str):
            status.phase = phase
        if isinstance(event.get("turn"), int):
            status.turn = event["turn"]
        if isinstance(event.get("step"), int):
            status.step = event["step"]
        usage = event.get("usage")
        if isinstance(usage, dict):
            status.usage.input_tokens += int(usage.get("inputTokens") or 0)
            status.usage.cache_read_tokens += int(usage.get("cacheReadTokens") or 0)
            status.usage.cache_write_tokens += int(usage.get("cacheWriteTokens") or 0)
            status.usage.output_tokens += int(usage.get("outputTokens") or 0)
            status.usage.total_tokens += int(usage.get("totalTokens") or 0)
        reason = event.get("reason")
        if isinstance(reason, dict) and reason.get("kind") == "error":
            err = reason.get("error") or {}
            if isinstance(err, dict):
                status.error_code = str(err.get("code") or status.error_code or "")
                status.error_message = str(
                    err.get("message") or status.error_message or ""
                )
    elif ev_type == "tool_call":
        tool_name = event.get("tool")
        status.tool_call_count += 1
        if isinstance(tool_name, str) and tool_name:
            status.last_tool = tool_name
            status.phase = f"tool:{tool_name}"
        desc = _summarize_tool_input(event.get("input"))
        if desc:
            status.last_tool_desc = desc
    elif ev_type == "tool_result":
        status.phase = "thinking"
    elif ev_type == "text":
        chunk = event.get("text")
        if isinstance(chunk, str) and chunk and text_chunks is not None:
            text_chunks.append(chunk)
    elif ev_type == "final":
        sid = event.get("sessionId")
        if isinstance(sid, str) and sid:
            status.session_id = sid
        text = event.get("text")
        if isinstance(text, str):
            status.final_text = text
        reason = event.get("reason")
        if isinstance(reason, dict):
            kind = reason.get("kind")
            if kind == "error":
                err = reason.get("error") or {}
                if isinstance(err, dict):
                    status.error_code = str(err.get("code") or "DSH_ERROR")
                    status.error_message = str(err.get("message") or "Unknown error")
                status.state = "failed"
            else:
                status.state = "succeeded"


@dataclass
class _DshRunContext:
    """单个 dsh 子进程运行的内部上下文。"""

    process: asyncio.subprocess.Process
    status: WorkerRunStatus
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    monitor_task: asyncio.Task[None] | None = None
    cancelled_by_user: bool = False
    last_activity_mono: float = field(default_factory=time.monotonic)
    text_chunks: list[str] = field(default_factory=list)


class DeepSeekHarnessAdapter(WorkerAdapter):
    """基于 `dsh --profile headless --json` 的 DeepSeek Harness 适配器。"""

    def __init__(
        self,
        executable: str | None = None,
        use_account_patch: bool | None = None,
        default_reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    ) -> None:
        self._explicit_executable = executable
        # None 表示自动判断：若未设置 DEEPSEEK_API_KEY 且本机已配置桌面账号登录，则自动启用 --patch 复用账号态
        self._use_account_patch = use_account_patch
        self._default_reasoning_effort = default_reasoning_effort

    @property
    def capability(self) -> WorkerCapability:
        return WorkerCapability(
            name="deepseek",
            display_name="DeepSeek Harness (dsh)",
            description="本地 DeepSeek Harness CLI（headless 模式），支持代码读写、命令执行、推理深度控制、双超时保护与原生 session 续聊返工。",
            supports_session_resume=True,
            supported_policies=[
                ExecutionPolicy.READ_ONLY,
                ExecutionPolicy.WORKSPACE_WRITE,
                ExecutionPolicy.FULL_AUTO,
            ],
        )

    def _get_executable(self) -> str:
        exe = resolve_dsh_executable(self._explicit_executable)
        if not exe:
            raise FileNotFoundError(
                "未找到 DeepSeek Harness CLI (dsh)。请确认已安装 DeepSeek Harness.app 或设置环境变量 DSH_BIN。"
            )
        return exe

    def _should_use_account_patch(self) -> bool:
        if self._use_account_patch is not None:
            return self._use_account_patch
        if os.environ.get("DEEPSEEK_API_KEY"):
            return False
        return has_desktop_account_setup()

    def _resolve_model_and_effort(
        self,
        *,
        enable_account: bool,
        model: str | None,
        reasoning_effort: str | None,
    ) -> tuple[str | None, str | None]:
        """解析实际生效的 model 与 reasoning_effort（自动兼容桌面默认与模型限制）。"""
        if enable_account:
            desktop_model, desktop_effort = read_desktop_account_defaults()
            eff_model = model or desktop_model or DEFAULT_ACCOUNT_MODEL
            raw_effort = reasoning_effort or desktop_effort or self._default_reasoning_effort
        else:
            eff_model = model
            raw_effort = reasoning_effort
        eff_effort = normalize_reasoning_effort(eff_model, raw_effort)
        return eff_model, eff_effort

    def _write_runtime_patch(self, req: WorkerRunRequest) -> Path | None:
        enable_account = self._should_use_account_patch()
        eff_model, eff_effort = self._resolve_model_and_effort(
            enable_account=enable_account,
            model=req.model,
            reasoning_effort=req.reasoning_effort,
        )
        yaml_content = build_runtime_patch_yaml(
            enable_account_auth=enable_account,
            model=eff_model,
            reasoning_effort=eff_effort,
        )
        if yaml_content is None:
            return None
        req.round_dir.mkdir(parents=True, exist_ok=True)
        patch_path = req.round_dir / "dsh-runtime.patch.yml"
        patch_path.write_text(yaml_content, encoding="utf-8")
        return patch_path

    def build_command(
        self,
        req: WorkerRunRequest,
        session_id: str | None = None,
        patch_file: Path | None = None,
    ) -> list[str]:
        """构造 dsh headless 命令行参数列表（通过 stdin '-' 读入任务文本）。"""
        exe = self._get_executable()
        preset = POLICY_TO_DSH_PRESET[req.policy]
        cmd = [
            exe,
            "--profile",
            "headless",
        ]
        if patch_file is not None:
            cmd.extend(["--patch", str(patch_file.resolve())])
        cmd.extend(
            [
                "--json",
                "--permission-mode",
                preset,
                "--approval-policy",
                "never",
            ]
        )
        if session_id:
            cmd.extend(["--session-id", session_id])
        for extra_dir in req.extra_writable_dirs:
            cmd.extend(["--add-dir", str(extra_dir.resolve())])
        cmd.append("-")
        return cmd

    async def health_check(self) -> HealthStatus:
        exe = resolve_dsh_executable(self._explicit_executable)
        if not exe:
            return HealthStatus(
                worker="deepseek",
                available=False,
                message="未找到 dsh 可执行文件（已检查 DSH_BIN、PATH 与 macOS Applications 目录）。",
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            version = stdout.decode("utf-8", errors="replace").strip()
            env_key_present = bool(os.environ.get("DEEPSEEK_API_KEY"))
            desktop_account_ready = has_desktop_account_setup()
            desktop_model, desktop_effort = (
                read_desktop_account_defaults() if desktop_account_ready else (None, None)
            )
            eff_default_model = desktop_model or DEFAULT_ACCOUNT_MODEL
            eff_default_effort = normalize_reasoning_effort(
                eff_default_model,
                desktop_effort or self._default_reasoning_effort,
            )
            if env_key_present:
                msg = "dsh CLI 就绪（将使用环境变量 DEEPSEEK_API_KEY）。"
            elif desktop_account_ready:
                msg = (
                    f"dsh CLI 就绪（检测到桌面版 DeepSeek 账号配置，将自动通过 --patch 复用账号登录态，"
                    f"默认 model={eff_default_model}，reasoningEffort={eff_default_effort}）。"
                )
            else:
                msg = "dsh CLI 就绪。（未检测到 DEEPSEEK_API_KEY 或桌面账号配置，运行时可能报 MISSING_CREDENTIAL。）"
            return HealthStatus(
                worker="deepseek",
                available=proc.returncode == 0,
                executable=exe,
                version=version or None,
                message=msg,
                details={
                    "env_api_key_present": env_key_present,
                    "desktop_account_ready": desktop_account_ready,
                    "default_model": eff_default_model,
                    "default_reasoning_effort": eff_default_effort,
                    "recommended_reasoning_efforts": ["high", "low"],
                    "reasoning_effort_notes": (
                        "deepseek-flash 不支持 medium（若传入 medium 将自动映射为 high 以避免前置报错）。"
                    ),
                    "stderr": stderr.decode("utf-8", errors="replace").strip(),
                },
            )
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(
                worker="deepseek",
                available=False,
                executable=exe,
                message=f"检查 dsh 版本失败: {exc}",
            )

    async def start(self, req: WorkerRunRequest) -> WorkerHandle:
        return await self._launch(req, session_id=None)

    async def resume(self, session_id: str, req: WorkerRunRequest) -> WorkerHandle:
        return await self._launch(req, session_id=session_id)

    async def _launch(
        self,
        req: WorkerRunRequest,
        session_id: str | None,
    ) -> WorkerHandle:
        req.round_dir.mkdir(parents=True, exist_ok=True)
        patch_file = self._write_runtime_patch(req)
        cmd = self.build_command(req, session_id=session_id, patch_file=patch_file)
        stdout_path = req.round_dir / "stdout.jsonl"
        stderr_path = req.round_dir / "stderr.log"

        env = os.environ.copy()
        env.update(req.env_overrides)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(req.workspace.resolve()),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # 通过 stdin 一次性写入任务 prompt 并关闭输入流
        assert proc.stdin is not None
        proc.stdin.write(req.prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        status = WorkerRunStatus(
            state="running",
            session_id=session_id,
            phase="launching",
            last_activity_at=utc_now(),
        )
        ctx = _DshRunContext(process=proc, status=status)
        ctx.monitor_task = asyncio.create_task(
            self._monitor_process(
                ctx=ctx,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_sec=req.timeout_sec,
                idle_timeout_sec=req.idle_timeout_sec,
            )
        )

        return WorkerHandle(
            run_id=uuid.uuid4().hex[:12],
            worker_name=self.capability.name,
            task_id=req.task_id,
            round_number=req.round_number,
            internal=ctx,
        )

    async def _monitor_process(
        self,
        ctx: _DshRunContext,
        stdout_path: Path,
        stderr_path: Path,
        timeout_sec: int,
        idle_timeout_sec: int,
    ) -> None:
        proc = ctx.process
        started_mono = time.monotonic()
        timeout_reason: str | None = None

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            with stdout_path.open("w", encoding="utf-8") as out_f:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    ctx.last_activity_mono = time.monotonic()
                    line = raw.decode("utf-8", errors="replace")
                    out_f.write(line)
                    out_f.flush()
                    event = parse_dsh_event(line)
                    if event is not None:
                        apply_dsh_event(ctx.status, event, text_chunks=ctx.text_chunks)

        async def _read_stderr() -> None:
            assert proc.stderr is not None
            with stderr_path.open("w", encoding="utf-8") as err_f:
                while True:
                    raw = await proc.stderr.readline()
                    if not raw:
                        break
                    err_f.write(raw.decode("utf-8", errors="replace"))
                    err_f.flush()

        async def _watchdog() -> None:
            nonlocal timeout_reason
            while proc.returncode is None:
                await asyncio.sleep(0.5)
                now = time.monotonic()
                if timeout_sec > 0 and (now - started_mono) >= timeout_sec:
                    timeout_reason = "HARD_TIMEOUT"
                    await self._terminate_process(proc)
                    return
                if idle_timeout_sec > 0 and (now - ctx.last_activity_mono) >= idle_timeout_sec:
                    timeout_reason = "IDLE_TIMEOUT"
                    await self._terminate_process(proc)
                    return

        watchdog_task = asyncio.create_task(_watchdog())
        try:
            await asyncio.gather(_read_stdout(), _read_stderr(), proc.wait())
        finally:
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass

            ctx.status.exit_code = proc.returncode
            ctx.status.finished_at = utc_now()

            if ctx.cancelled_by_user:
                ctx.status.state = "cancelled"
            elif timeout_reason == "IDLE_TIMEOUT":
                ctx.status.state = "timeout"
                ctx.status.error_code = "IDLE_TIMEOUT"
                ctx.status.error_message = (
                    f"DeepSeek Harness 超过 {idle_timeout_sec}s 无新输出（已执行 {ctx.status.step} 步，"
                    f"最后阶段: {ctx.status.phase}，最后工具: {ctx.status.last_tool or '无'}）"
                )
            elif timeout_reason == "HARD_TIMEOUT":
                ctx.status.state = "timeout"
                ctx.status.error_code = "TIMEOUT"
                ctx.status.error_message = (
                    f"DeepSeek Harness 总执行时间超过 {timeout_sec}s（已执行 {ctx.status.step} 步、"
                    f"{ctx.status.tool_call_count} 次工具调用，最后工具: {ctx.status.last_tool or '无'}）"
                )
            elif ctx.status.state == "running":
                if proc.returncode == 0 and not ctx.status.error_code:
                    ctx.status.state = "succeeded"
                else:
                    ctx.status.state = "failed"
                    if not ctx.status.error_message:
                        ctx.status.error_message = (
                            f"dsh 进程异常退出，exit_code={proc.returncode}"
                        )

            # 若进程未发出 final 文本但此前有流式 text 输出，保留作为兜底报告
            if not ctx.status.final_text and ctx.text_chunks:
                ctx.status.final_text = "".join(ctx.text_chunks).strip()

            ctx.done_event.set()

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (ProcessLookupError, asyncio.TimeoutError):
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass

    async def poll(self, handle: WorkerHandle) -> WorkerRunStatus:
        ctx: _DshRunContext = handle.internal
        return ctx.status.model_copy(deep=True)

    async def wait(
        self,
        handle: WorkerHandle,
        timeout_sec: float | None = None,
    ) -> WorkerRunStatus:
        ctx: _DshRunContext = handle.internal
        if not ctx.done_event.is_set():
            try:
                await asyncio.wait_for(ctx.done_event.wait(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                pass
        return ctx.status.model_copy(deep=True)

    async def cancel(self, handle: WorkerHandle) -> WorkerRunStatus:
        ctx: _DshRunContext = handle.internal
        ctx.cancelled_by_user = True
        await self._terminate_process(ctx.process)
        await ctx.done_event.wait()
        return ctx.status.model_copy(deep=True)
