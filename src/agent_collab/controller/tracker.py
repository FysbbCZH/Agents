"""工作区变更追踪器：支持 Git（尊重 .gitignore）与非 Git（纯文件树快照）双模式精准增量 Diff。"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_collab.config import (
    AGENTS_ROOT_DIRNAME,
    COLLAB_METADATA_REL_PREFIX,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_FILES,
    DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
)
from agent_collab.models import ChangeSummary, RollbackResult


@dataclass(frozen=True)
class FileEntry:
    """单个文件的轻量元数据快照。"""

    rel_path: str
    size: int
    mtime_ns: int
    sha256: str
    is_text_cached: bool


@dataclass
class WorkspaceSnapshot:
    """某一时刻的工作区快照。"""

    mode: str  # "git" | "snapshot"
    workspace: Path
    entries: dict[str, FileEntry]


def _is_binary_bytes(sample: bytes) -> bool:
    """启发式判断文件是否为二进制（包含 NUL 字节即视为二进制）。"""
    return b"\x00" in sample


def _is_collab_metadata(rel_path: str) -> bool:
    """判断路径是否属于本框架自身元数据目录 .agents/.agent-collab。"""
    norm = rel_path.replace("\\", "/")
    return norm == COLLAB_METADATA_REL_PREFIX or norm.startswith(
        f"{COLLAB_METADATA_REL_PREFIX}/"
    )


def _is_agent_artifact(rel_path: str) -> bool:
    """判断路径是否属于 .agents/ 下的非项目本体产物（排除框架元数据）。"""
    norm = rel_path.replace("\\", "/")
    if _is_collab_metadata(norm):
        return False
    return norm == AGENTS_ROOT_DIRNAME or norm.startswith(f"{AGENTS_ROOT_DIRNAME}/")


def _load_collabignore(workspace: Path) -> list[str]:
    """读取项目根目录可选的 .collabignore 规则。"""
    ignore_file = workspace / ".collabignore"
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for raw in ignore_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line.rstrip("/"))
    return patterns


def _matches_ignore(rel_path: str, patterns: list[str]) -> bool:
    """检查相对路径是否匹配 .collabignore 模式。"""
    if not patterns:
        return False
    parts = rel_path.split("/")
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat) or any(fnmatch.fnmatch(p, pat) for p in parts):
            return True
    return False


_GLOB_CHARS = frozenset({"*", "?", "["})


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_CHARS)


def normalize_scope_paths(paths: list[str] | None) -> list[str]:
    """规范化工作区相对路径/目录白名单，禁止绝对路径或向上越界（..）。"""
    if not paths:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = raw.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.rstrip("/")
        if not norm or norm == ".":
            continue
        if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()):
            raise ValueError(f"allowed_paths 必须为工作区相对路径，不能是绝对路径: {raw!r}")
        parts = norm.split("/")
        if any(p == ".." for p in parts):
            raise ValueError(f"allowed_paths 不允许包含向上越界段 '..': {raw!r}")
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def path_in_scope(rel_path: str, scope_paths: list[str] | None) -> bool:
    """判断相对路径是否落入指定作用域列表内（空列表表示整个工作区）。"""
    if not scope_paths:
        return True
    norm = rel_path.replace("\\", "/").lstrip("./")
    for pat in scope_paths:
        if _has_glob(pat):
            if fnmatch.fnmatch(norm, pat):
                return True
        else:
            if norm == pat or norm.startswith(f"{pat}/"):
                return True
    return False


def _static_prefix(pattern: str) -> str:
    """提取路径模式中首个通配符之前的静态目录前缀。"""
    parts = pattern.split("/")
    static: list[str] = []
    for part in parts:
        if _has_glob(part):
            break
        static.append(part)
    return "/".join(static)


def find_scope_overlaps(paths_a: list[str], paths_b: list[str]) -> list[str]:
    """检测两个写任务作用域列表是否存在交集或重叠风险。"""
    if not paths_a or not paths_b:
        return ["<workspace-wide>"]

    overlaps: list[str] = []
    seen: set[str] = set()
    for a in paths_a:
        for b in paths_b:
            conflict = False
            if not _has_glob(a) and not _has_glob(b):
                if a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/"):
                    conflict = True
            else:
                if fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
                    conflict = True
                else:
                    pa = _static_prefix(a)
                    pb = _static_prefix(b)
                    if (
                        not pa
                        or not pb
                        or pa == pb
                        or pa.startswith(f"{pb}/")
                        or pb.startswith(f"{pa}/")
                    ):
                        conflict = True
            if conflict:
                pair = a if a == b else f"{a} <-> {b}"
                if pair not in seen:
                    seen.add(pair)
                    overlaps.append(pair)
    return overlaps


class WorkspaceTracker:
    """工作区增量变更追踪器（Git 优先感知忽略规则，非 Git 自动降级为文件树快照）。"""

    def __init__(
        self,
        workspace: Path,
        snapshot_dir: Path,
        max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    ) -> None:
        self.workspace = workspace.resolve()
        self.snapshot_dir = snapshot_dir.resolve()
        self.blobs_dir = self.snapshot_dir / "blobs"
        self.max_file_bytes = max_file_bytes
        self._git_available = self._detect_git_repo()

    def _detect_git_repo(self) -> bool:
        """检查目标目录是否处于 Git 仓库中且本机存在 git 命令。"""
        if shutil.which("git") is None:
            return False
        if (self.workspace / ".git").exists():
            return True
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.returncode == 0 and proc.stdout.strip() == "true"
        except (OSError, subprocess.SubprocessError):
            return False

    def _list_files_git(self, extra_ignores: list[str]) -> list[str]:
        """利用 git ls-files 列出受管及未忽略文件，同时补充扫描 .agents/ 下的临时产物。"""
        rel_paths: set[str] = set()
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=self.workspace,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            for item in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
                if not item:
                    continue
                norm = item.replace("\\", "/")
                if (
                    Path(norm).name in DEFAULT_IGNORE_FILES
                    or _is_collab_metadata(norm)
                    or _matches_ignore(norm, extra_ignores)
                ):
                    continue
                if (self.workspace / norm).is_file():
                    rel_paths.add(norm)
        else:
            return self._list_files_walk(extra_ignores)

        # 即便 .agents/ 被写进 .gitignore，也单独扫描以感知辅助 Agent 的临时产物
        agents_dir = self.workspace / AGENTS_ROOT_DIRNAME
        if agents_dir.is_dir():
            for root, dirs, files in os.walk(agents_dir):
                rel_root = Path(root).relative_to(self.workspace).as_posix()
                dirs[:] = [
                    d
                    for d in dirs
                    if d not in DEFAULT_IGNORE_DIRS
                    and not _is_collab_metadata(f"{rel_root}/{d}")
                ]
                for fname in files:
                    if fname in DEFAULT_IGNORE_FILES:
                        continue
                    rel = f"{rel_root}/{fname}"
                    if not _is_collab_metadata(rel):
                        rel_paths.add(rel)

        return sorted(rel_paths)

    def _list_files_walk(self, extra_ignores: list[str]) -> list[str]:
        """非 Git 项目下的纯 Python 目录遍历。"""
        rel_paths: list[str] = []
        for root, dirs, files in os.walk(self.workspace):
            root_path = Path(root)
            rel_root = (
                ""
                if root_path == self.workspace
                else root_path.relative_to(self.workspace).as_posix()
            )
            filtered_dirs: list[str] = []
            for d in dirs:
                rel_d = f"{rel_root}/{d}" if rel_root else d
                if d in DEFAULT_IGNORE_DIRS:
                    continue
                if _is_collab_metadata(rel_d):
                    continue
                if _matches_ignore(rel_d, extra_ignores):
                    continue
                filtered_dirs.append(d)
            dirs[:] = filtered_dirs

            for fname in files:
                if fname in DEFAULT_IGNORE_FILES:
                    continue
                rel_f = f"{rel_root}/{fname}" if rel_root else fname
                if _is_collab_metadata(rel_f) or _matches_ignore(rel_f, extra_ignores):
                    continue
                full_path = root_path / fname
                if full_path.is_file() and not full_path.is_symlink():
                    rel_paths.append(rel_f)

        return sorted(rel_paths)

    def _cache_blob(self, sha256: str, data: bytes) -> None:
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        blob_path = self.blobs_dir / sha256
        if not blob_path.exists():
            blob_path.write_bytes(data)

    def _read_blob_text(self, sha256: str) -> list[str] | None:
        blob_path = self.blobs_dir / sha256
        if not blob_path.is_file():
            return None
        return blob_path.read_text(encoding="utf-8", errors="replace").splitlines(
            keepends=True
        )

    def capture(self, cache_text_blobs: bool = True) -> WorkspaceSnapshot:
        """采集当前工作区快照。"""
        extra_ignores = _load_collabignore(self.workspace)
        mode = "git" if self._git_available else "snapshot"
        rel_files = (
            self._list_files_git(extra_ignores)
            if self._git_available
            else self._list_files_walk(extra_ignores)
        )

        entries: dict[str, FileEntry] = {}
        for rel in rel_files:
            full = self.workspace / rel
            try:
                stat = full.stat()
            except OSError:
                continue

            hasher = hashlib.sha256()
            is_text_cached = False
            if stat.st_size <= self.max_file_bytes:
                try:
                    raw = full.read_bytes()
                except OSError:
                    continue
                hasher.update(raw)
                digest = hasher.hexdigest()
                if cache_text_blobs and not _is_binary_bytes(raw[:8192]):
                    self._cache_blob(digest, raw)
                    is_text_cached = True
            else:
                try:
                    with full.open("rb") as fh:
                        while chunk := fh.read(65536):
                            hasher.update(chunk)
                except OSError:
                    continue
                digest = hasher.hexdigest()

            entries[rel] = FileEntry(
                rel_path=rel,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                sha256=digest,
                is_text_cached=is_text_cached,
            )

        return WorkspaceSnapshot(mode=mode, workspace=self.workspace, entries=entries)

    def diff(
        self,
        before: WorkspaceSnapshot,
        after: WorkspaceSnapshot,
        diff_output_path: Path,
        preview_char_limit: int = 4000,
        allowed_paths: list[str] | None = None,
        concurrent_peer_paths: list[str] | None = None,
    ) -> ChangeSummary:
        """对比前后快照，生成精准的增量变更清单与 Unified Diff。

        当提供 allowed_paths / concurrent_peer_paths 时：
        - 归属于并行兄弟任务领地且不在本任务白名单内的文件变更将自动排除并记入 excluded_concurrent_changes；
        - 既不在本任务白名单内、也不属于并行兄弟任务领地的变更将保留在 Diff 中，并标入 out_of_scope_changes。
        """
        summary = ChangeSummary(mode=after.mode)
        all_paths = sorted(set(before.entries) | set(after.entries))
        patch_chunks: list[str] = []

        for rel in all_paths:
            prev = before.entries.get(rel)
            curr = after.entries.get(rel)
            changed = (
                (prev is None and curr is not None)
                or (prev is not None and curr is None)
                or (prev is not None and curr is not None and prev.sha256 != curr.sha256)
            )
            if not changed:
                continue

            is_artifact = _is_agent_artifact(rel)
            if not is_artifact and allowed_paths:
                in_self_scope = path_in_scope(rel, allowed_paths)
                if not in_self_scope:
                    if concurrent_peer_paths and path_in_scope(rel, concurrent_peer_paths):
                        summary.excluded_concurrent_changes.append(rel)
                        continue
                    summary.out_of_scope_changes.append(rel)

            if prev is None and curr is not None:
                if is_artifact:
                    summary.agent_artifacts_created.append(rel)
                else:
                    summary.created.append(rel)
                    patch_chunks.append(self._format_file_diff(rel, None, curr))
            elif prev is not None and curr is None:
                if is_artifact:
                    summary.agent_artifacts_deleted.append(rel)
                else:
                    summary.deleted.append(rel)
                    patch_chunks.append(self._format_file_diff(rel, prev, None))
            elif prev is not None and curr is not None and prev.sha256 != curr.sha256:
                if is_artifact:
                    summary.agent_artifacts_modified.append(rel)
                else:
                    summary.modified.append(rel)
                    patch_chunks.append(self._format_file_diff(rel, prev, curr))

        patch_text = "\n".join(chunk for chunk in patch_chunks if chunk).strip()
        if patch_text:
            patch_text += "\n"

        diff_output_path.parent.mkdir(parents=True, exist_ok=True)
        diff_output_path.write_text(patch_text, encoding="utf-8")

        summary.diff_path = str(diff_output_path)
        if len(patch_text) > preview_char_limit:
            summary.diff_preview = (
                patch_text[:preview_char_limit]
                + f"\n... [diff truncated, total {len(patch_text)} chars; use get_task_diff to inspect]"
            )
        else:
            summary.diff_preview = patch_text
        summary.compute_counts()
        return summary

    def _format_file_diff(
        self,
        rel_path: str,
        before: FileEntry | None,
        after: FileEntry | None,
    ) -> str:
        """为单个项目文件生成 Unified Diff 文本。"""
        before_lines: list[str] | None = [] if before is None else None
        after_lines: list[str] | None = [] if after is None else None

        if before is not None and before.is_text_cached:
            before_lines = self._read_blob_text(before.sha256)

        if after is not None:
            if after.is_text_cached:
                after_lines = self._read_blob_text(after.sha256)
            elif after.size <= self.max_file_bytes:
                full = self.workspace / rel_path
                if full.is_file():
                    raw = full.read_bytes()
                    if not _is_binary_bytes(raw[:8192]):
                        after_lines = raw.decode("utf-8", errors="replace").splitlines(
                            keepends=True
                        )

        header = f"diff --collab a/{rel_path} b/{rel_path}\n"
        if before_lines is None or after_lines is None:
            return header + f"Binary or large file changed: {rel_path}\n"

        fromfile = "/dev/null" if before is None else f"a/{rel_path}"
        tofile = "/dev/null" if after is None else f"b/{rel_path}"
        diff_lines = list(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=fromfile,
                tofile=tofile,
            )
        )
        if not diff_lines:
            return ""
        return header + "".join(diff_lines)

    def save_snapshot(self, snapshot: WorkspaceSnapshot, path: Path) -> Path:
        """将快照元数据索引序列化到磁盘，供后续跨进程回滚使用。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mode": snapshot.mode,
            "workspace": str(snapshot.workspace),
            "entries": {k: asdict(v) for k, v in snapshot.entries.items()},
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    @staticmethod
    def load_snapshot(path: Path) -> WorkspaceSnapshot:
        """从磁盘读取已保存的快照元数据索引。"""
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = {
            k: FileEntry(**v) for k, v in (payload.get("entries") or {}).items()
        }
        return WorkspaceSnapshot(
            mode=str(payload.get("mode") or "snapshot"),
            workspace=Path(payload["workspace"]),
            entries=entries,
        )

    def rollback_to_snapshot(
        self,
        target: WorkspaceSnapshot,
        task_id: str,
        round_number: int,
        *,
        include_paths: list[str] | None = None,
        exclude_paths: list[str] | None = None,
    ) -> RollbackResult:
        """将当前工作区的项目业务文件回滚到指定快照状态（兼容非 Git 项目与并行作用域隔离）。"""
        current = self.capture(cache_text_blobs=False)
        result = RollbackResult(task_id=task_id, round_number=round_number)
        all_paths = sorted(set(target.entries) | set(current.entries))

        for rel in all_paths:
            if _is_collab_metadata(rel) or _is_agent_artifact(rel):
                continue
            if exclude_paths and path_in_scope(rel, exclude_paths):
                continue
            if include_paths and not path_in_scope(rel, include_paths):
                continue
            prev = target.entries.get(rel)
            curr = current.entries.get(rel)
            full_path = self.workspace / rel

            if prev is None and curr is not None:
                # 本轮新建的文件 -> 删除
                try:
                    full_path.unlink(missing_ok=True)
                    result.removed_files.append(rel)
                except OSError:
                    result.skipped_files.append(f"{rel} (删除失败)")
            elif prev is not None and (curr is None or curr.sha256 != prev.sha256):
                # 本轮删除或修改的文件 -> 从内容缓存恢复
                blob_path = self.blobs_dir / prev.sha256
                if prev.is_text_cached and blob_path.is_file():
                    full_path.parent.mkdir(parents=True, exist_ok=True)
                    full_path.write_bytes(blob_path.read_bytes())
                    result.restored_files.append(rel)
                else:
                    result.skipped_files.append(
                        f"{rel} (二进制或超限文件未缓存，需手动恢复)"
                    )

        return result

    def cleanup_snapshots(self) -> None:
        """清理任务快照缓存目录。"""
        if self.snapshot_dir.exists():
            shutil.rmtree(self.snapshot_dir, ignore_errors=True)


_BACKTICK_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9_]+)`")


def detect_report_discrepancies(
    workspace: Path,
    changes: ChangeSummary,
    worker_report: str,
) -> list[str]:
    """交叉比对客观文件变更与辅助 Agent 自报摘要，识别越界修改、漏报与不存在路径。"""
    discrepancies: list[str] = []

    for rel in changes.out_of_scope_changes:
        discrepancies.append(
            f"out_of_scope_change: 客观变更了允许白名单外的文件 `{rel}`，请核查是否越界"
        )

    if not worker_report or not worker_report.strip():
        return discrepancies

    report_norm = worker_report.replace("\\", "/")

    changed_all = changes.created + changes.modified + changes.deleted
    for rel in changed_all:
        basename = Path(rel).name
        if rel not in report_norm and basename not in report_norm:
            discrepancies.append(f"unreported_change: 客观变更了 `{rel}`，但自报摘要未提及")

    deleted_set = set(changes.deleted)
    seen_mentions: set[str] = set()
    for match in _BACKTICK_PATH_RE.finditer(report_norm):
        candidate = match.group(1).lstrip("./")
        if candidate in seen_mentions:
            continue
        seen_mentions.add(candidate)
        # 仅检查包含目录层级且非框架/网址的疑似项目相对路径
        if "/" not in candidate:
            continue
        if candidate.startswith(("http", "api/", ".agents/", "/")):
            continue
        if candidate in deleted_set:
            continue
        if not (workspace / candidate).exists():
            discrepancies.append(
                f"missing_mentioned_path: 自报摘要提及 `{candidate}`，但工作区中未找到该文件"
            )

    return discrepancies


def extract_file_diff(patch_text: str, file_path: str) -> str:
    """从完整的 diff.patch 文本中提取单个文件的 Diff 片段。"""
    norm = file_path.replace("\\", "/").lstrip("./")
    marker = f"diff --collab a/{norm} b/{norm}"
    sections = patch_text.split("diff --collab ")
    for sec in sections[1:]:
        full_sec = "diff --collab " + sec
        first_line = full_sec.splitlines()[0].strip()
        if first_line == marker:
            return full_sec.strip() + "\n"
    return ""
