"""交接目录存储管理（<workspace>/.agents/.agent-collab/tasks/<task_id>/）。"""

from __future__ import annotations

from pathlib import Path

from agent_collab.config import (
    AGENTS_ROOT_DIRNAME,
    COLLAB_METADATA_REL_PREFIX,
    get_collab_root,
    get_worker_scratch_dir,
)
from agent_collab.models import RoundRecord, TaskRecord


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
    ) -> str:
        """构造首次派发给辅助 Agent 的标准化提示词，注入目录与汇报规范。"""
        scratch_rel = f"{AGENTS_ROOT_DIRNAME}/{worker_name}/"
        plan_rel = f"{COLLAB_METADATA_REL_PREFIX}/tasks/{self.task_id}/plan.md"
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
            "   - 仍存在的问题或需要主 Agent 决策的风险点（如有）\n\n"
            "## 任务计划\n"
            f"{plan_markdown.strip()}\n"
        )

    def build_revision_prompt(
        self,
        worker_name: str,
        round_number: int,
        feedback_markdown: str,
    ) -> str:
        """构造返工轮次的提示词。"""
        scratch_rel = f"{AGENTS_ROOT_DIRNAME}/{worker_name}/"
        return (
            f"# 返工意见（第 {round_number} 轮，任务 ID：`{self.task_id}`）\n\n"
            "主 Agent 对你上一轮的产出进行了验证，发现以下需要修改或补充的问题，请针对性修复：\n\n"
            f"{feedback_markdown.strip()}\n\n"
            "## 补充约束\n"
            f"- 临时脚本或中间数据请继续放在 `{scratch_rel}` 下。\n"
            "- 避免启动 GUI 浏览器截图，通过单元测试/命令行验证通过后立即输出总结。\n"
            "- 修复完成后，请说明本轮具体修改了哪些文件以及验证结果。\n"
        )
