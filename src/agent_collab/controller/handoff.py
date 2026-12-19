"""交接目录存储管理（<workspace>/.agents/.agent-collab/tasks/<task_id>/）。"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path

from agent_collab.config import (
    AGENTS_ROOT_DIRNAME,
    COLLAB_METADATA_REL_PREFIX,
    get_collab_root,
    get_worker_scratch_dir,
)
from agent_collab.models import RoundRecord, TaskRecord

_CAMEL_BOUNDARY_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_SLUG_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def _char_width(ch: str) -> int:
    return 1 if ord(ch) < 128 else 2


def _truncate_token_by_width(token: str, max_width: int) -> str:
    width = 0
    chars: list[str] = []
    for ch in token:
        w = _char_width(ch)
        if width + w > max_width:
            break
        chars.append(ch)
        width += w
    return "".join(chars)


def slugify_task_name(
    text: str,
    *,
    max_words: int = 5,
    max_width: int = 36,
    fallback: str = "task",
) -> str:
    """将任务标题或简介规范化为文件系统安全的简短目录前缀（最多 max_words 个词）。"""
    normalized = unicodedata.normalize("NFKC", text or "").strip()
    if not normalized:
        return fallback
    split_camel = _CAMEL_BOUNDARY_2.sub(
        r"\1-\2", _CAMEL_BOUNDARY_1.sub(r"\1-\2", normalized)
    )
    tokens = _SLUG_TOKEN_RE.findall(split_camel.lower())
    if not tokens:
        return fallback

    selected: list[str] = []
    used_width = 0
    for token in tokens[:max_words]:
        tok_width = sum(_char_width(ch) for ch in token)
        sep_width = 1 if selected else 0
        if used_width + sep_width + tok_width <= max_width:
            selected.append(token)
            used_width += sep_width + tok_width
        elif not selected:
            # 首个词本身超过宽度上限（如长中文无空格标题）时按显示宽度安全截断
            truncated = _truncate_token_by_width(token, max_width)
            if truncated:
                selected.append(truncated)
            break
        else:
            break

    return "-".join(selected) if selected else fallback


def generate_task_id(
    title: str = "",
    *,
    slug: str | None = None,
    now: datetime | None = None,
    rand_hex: str | None = None,
) -> str:
    """生成可读的任务 ID 与目录名：`<任务简介>-<YYYYMMDD-HHMMSS>-<8位哈希>`。"""
    prefix = ""
    if slug:
        prefix = slugify_task_name(slug, fallback="")
    if not prefix and title:
        prefix = slugify_task_name(title, fallback="")
    if not prefix:
        prefix = "task"

    local_now = now if now is not None else datetime.now()
    timestamp = local_now.strftime("%Y%m%d-%H%M%S")
    short_hash = (rand_hex if rand_hex is not None else uuid.uuid4().hex)[:8].lower()
    return f"{prefix}-{timestamp}-{short_hash}"


def detect_workspace_toolchain_hints(workspace: Path) -> list[str]:
    """静态探测目标工作区本地虚拟环境/工具链，生成沙箱直达命令提示以避免无效探索。"""
    hints: list[str] = []
    ws = workspace.resolve()

    # 1. 检测本地 Python 虚拟环境（避开沙箱内 ~/.cache/uv 只读限制）
    venv_py_candidates = (
        ".venv/bin/python",
        "venv/bin/python",
        ".venv/Scripts/python.exe",
        "venv/Scripts/python.exe",
    )
    found_py: str | None = None
    for rel_py in venv_py_candidates:
        if (ws / rel_py).is_file():
            found_py = rel_py
            break

    if found_py:
        has_pytest_ctx = (
            (ws / Path(found_py).parent / "pytest").is_file()
            or (ws / Path(found_py).parent / "pytest.exe").is_file()
            or (ws / "tests").is_dir()
            or (ws / "pyproject.toml").is_file()
        )
        if has_pytest_ctx:
            hints.append(
                f"检测到本地 Python 虚拟环境 `{found_py}`：运行单元测试请直接使用 "
                f"`{found_py} -m pytest -q`（或 `{found_py} ...`），"
                "避免使用 `uv run`，以防沙箱内遇到 `~/.cache/uv` 权限或同步探索开销。"
            )
        else:
            hints.append(
                f"检测到本地 Python 虚拟环境 `{found_py}`：执行 Python 命令请优先直接使用该解释器，避免 `uv run`。"
            )

    # 2. 检测本地 Node.js 工具链
    if (ws / "package.json").is_file() and (ws / "node_modules" / ".bin").is_dir():
        hints.append(
            "检测到本地 `node_modules/.bin`：运行测试/检查请优先使用项目本地脚本或 `./node_modules/.bin/...`，避免 `npx` 联网拉取。"
        )

    # 3. 说明框架已自动重定向常见工具缓存至工作区内可写目录
    hints.append(
        "框架已将 `UV_CACHE_DIR` / `PIP_CACHE_DIR` / `RUFF_CACHE_DIR` / `MYPY_CACHE_DIR` / `XDG_CACHE_HOME` / `TMPDIR` "
        "自动重定向到工作区内可写目录，无需额外摸索绕过 `~/.cache` 只读限制。"
    )
    return hints


class HandoffStore:
    """负责任务目录创建、plan/feedback/result 读写以及标准化提示词拼装。"""

    def __init__(self, workspace: Path, task_id: str) -> None:
        self.workspace = workspace.resolve()
        self.task_id = task_id
        self.collab_root = get_collab_root(self.workspace)
        self.task_dir = self.collab_root / "tasks" / task_id
        self.rounds_dir = self.task_dir / "rounds"
        self.snapshots_dir = self.task_dir / "snapshots"
        self.task_json_path = self.task_dir / "task.json"
        self.plan_path = self.task_dir / "plan.md"

    def ensure_dirs(self, worker_name: str) -> Path:
        """初始化任务交接目录及该 worker 专属的 .agents/<worker_name>/ 目录。"""
        self.task_dir.mkdir(parents=True, exist_ok=True)
        self.rounds_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir = get_worker_scratch_dir(self.workspace, worker_name)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        return scratch_dir

    def round_dir(self, round_number: int) -> Path:
        d = self.rounds_dir / f"round_{round_number}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_plan(self, plan_markdown: str) -> Path:
        self.plan_path.parent.mkdir(parents=True, exist_ok=True)
        self.plan_path.write_text(plan_markdown, encoding="utf-8")
        return self.plan_path

    def write_round_prompt(self, round_number: int, prompt: str) -> Path:
        p = self.round_dir(round_number) / "prompt.md"
        p.write_text(prompt, encoding="utf-8")
        return p

    def write_round_feedback(self, round_number: int, feedback_markdown: str) -> Path:
        p = self.round_dir(round_number) / "feedback.md"
        p.write_text(feedback_markdown, encoding="utf-8")
        return p

    def write_round_result(self, round_record: RoundRecord) -> Path:
        p = self.round_dir(round_record.round_number) / "result.json"
        p.write_text(
            round_record.model_dump_json(indent=2),
            encoding="utf-8",
        )
        return p

    def save_task(self, record: TaskRecord) -> Path:
        self.task_json_path.parent.mkdir(parents=True, exist_ok=True)
        self.task_json_path.write_text(
            record.model_dump_json(indent=2),
            encoding="utf-8",
        )
        return self.task_json_path

    def load_task(self) -> TaskRecord:
        return TaskRecord.model_validate_json(
            self.task_json_path.read_text(encoding="utf-8")
        )

    def build_initial_prompt(
        self,
        title: str,
        worker_name: str,
        plan_markdown: str,
        allowed_paths: list[str] | None = None,
    ) -> str:
        """构造首次派发给辅助 Agent 的标准化提示词，注入目录、作用域与沙箱环境规范。"""
        scratch_rel = f"{AGENTS_ROOT_DIRNAME}/{worker_name}/"
        plan_rel = f"{COLLAB_METADATA_REL_PREFIX}/tasks/{self.task_id}/plan.md"

        scope_block = ""
        if allowed_paths:
            scope_items = "\n".join(f"   - `{p}`" for p in allowed_paths)
            scope_block = (
                "6. **允许修改的文件/目录白名单（严禁越界）**：本次任务仅允许新建、修改或删除以下路径范围内的项目文件"
                "（同工作区可能有其他并行辅助 Agent 正在修改其他模块，请勿触碰白名单外的任何文件）：\n"
                f"{scope_items}\n"
            )

        toolchain_hints = detect_workspace_toolchain_hints(self.workspace)
        env_block = "\n".join(f"- {hint}" for hint in toolchain_hints)

        return (
            f"# 协作任务：{title}\n"
            f"- 任务 ID：`{self.task_id}`\n"
            f"- 计划文件：`{plan_rel}`\n\n"
            "## 执行规范（必须遵守）\n"
            f"1. **非项目本体文件约束**：你生成的临时脚本、中间数据、测试草稿等与项目内容相关性不高的文件，"
            f"必须全部放入 `{scratch_rel}` 目录，禁止散落在项目根目录或其他业务目录。\n"
            f"2. **禁止修改交接元数据**：不要修改 `{COLLAB_METADATA_REL_PREFIX}/` 下的任何文件。\n"
            "3. **禁止递归调度**：直接在本工作区完成任务，不要尝试调用其他协作 Agent。\n"
            "4. **聚焦高效验证**：严格围绕计划中的验收标准开发和自测，避免在无头沙箱中尝试启动 Chrome/Firefox 等 GUI 浏览器截图；"
            "运行命令行/单元测试全部通过后立即收尾并输出总结。\n"
            "5. **汇报要求**：执行完毕后，请清晰总结：\n"
            "   - 你完成的改动概述\n"
            "   - 新增/修改/删除的文件路径清单\n"
            "   - 你运行过的验证命令与结果（如有）\n"
            "   - 仍存在的问题或需要主 Agent 决策的风险点（如有）\n"
            f"{scope_block}\n"
            "## 本地沙箱环境提示\n"
            f"{env_block}\n\n"
            "## 任务计划\n"
            f"{plan_markdown.strip()}\n"
        )

    def build_revision_prompt(
        self,
        worker_name: str,
        round_number: int,
        feedback_markdown: str,
        allowed_paths: list[str] | None = None,
    ) -> str:
        """构造返工轮次的提示词。"""
        scratch_rel = f"{AGENTS_ROOT_DIRNAME}/{worker_name}/"
        scope_line = ""
        if allowed_paths:
            joined = "、".join(f"`{p}`" for p in allowed_paths)
            scope_line = f"- 严禁越界修改允许白名单（{joined}）之外的文件。\n"
        return (
            f"# 返工意见（第 {round_number} 轮，任务 ID：`{self.task_id}`）\n\n"
            "主 Agent 对你上一轮的产出进行了验证，发现以下需要修改或补充的问题，请针对性修复：\n\n"
            f"{feedback_markdown.strip()}\n\n"
            "## 补充约束\n"
            f"- 临时脚本或中间数据请继续放在 `{scratch_rel}` 下。\n"
            f"{scope_line}"
            "- 避免启动 GUI 浏览器截图，优先直接调用本地虚拟环境/测试命令验证通过后立即输出总结。\n"
            "- 修复完成后，请说明本轮具体修改了哪些文件以及验证结果。\n"
        )
