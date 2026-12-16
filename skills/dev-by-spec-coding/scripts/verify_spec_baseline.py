#!/usr/bin/env python3
"""复核单一目标项目的 Spec 基线与 Plan 内容摘要。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path


BASELINE_START = "<!-- SPEC_BASELINE_START -->"
BASELINE_END = "<!-- SPEC_BASELINE_END -->"
PLANS_DIRECTORY = Path(".agents") / "plans"
SPEC_FILENAME = re.compile(r"^spec(?:\..+)?\.md$")
HASH = re.compile(r"^[0-9a-fA-F]{64}$")
PLAN_STATUS_LINE = re.compile(
    r"(?m)^(?P<prefix>- 状态：)(?P<status>[^\r\n]+)(?P<carriage_return>\r?)$"
)
TICKED_ROW = re.compile(
    r"^\|\s*`(?P<path>[^`]+)`\s*\|\s*`(?P<hash>[0-9a-fA-F]{64})`\s*\|\s*$"
)


class BaselineError(ValueError):
    """表示 Plan 的 Spec 基线格式或路径无效。"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def unescape_markdown(value: str) -> str:
    return value.replace(r"\|", "|").replace(r"\`", "`").replace(r"\\", "\\")


def parse_plain_row(line: str) -> tuple[str, str] | None:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    if len(cells) != 2:
        return None
    path = cells[0].strip("`").strip()
    expected = cells[1].strip("`").strip()
    if not HASH.fullmatch(expected):
        return None
    return path, expected.lower()


def parse_baseline(plan_text: str) -> list[tuple[str, str]]:
    if plan_text.count(BASELINE_START) != 1 or plan_text.count(BASELINE_END) != 1:
        raise BaselineError("Plan 必须且只能包含一组 Spec 基线边界标记")

    start = plan_text.index(BASELINE_START)
    end = plan_text.index(BASELINE_END)
    if end <= start:
        raise BaselineError("Spec 基线结束标记位于开始标记之前")
    if plan_text[:start].strip():
        raise BaselineError("Spec 基线必须位于 Plan 文件开头")

    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    baseline = plan_text[start + len(BASELINE_START) : end]
    for raw_line in baseline.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        if "Spec 路径" in line and "SHA-256" in line:
            continue
        if re.fullmatch(r"\|[\s:|-]+\|[\s:|-]+\|", line):
            continue

        ticked = TICKED_ROW.fullmatch(line)
        parsed = (
            (ticked.group("path"), ticked.group("hash").lower())
            if ticked
            else parse_plain_row(line)
        )
        if parsed is None:
            raise BaselineError(f"无法解析 Spec 基线表格行：{raw_line}")

        raw_path, expected = parsed
        spec_path = unescape_markdown(raw_path.strip())
        if spec_path in seen:
            raise BaselineError(f"Spec 基线包含重复路径：{spec_path}")
        seen.add(spec_path)
        rows.append((spec_path, expected))

    if not rows:
        raise BaselineError("Spec 基线中没有任何文件摘要")
    return rows


def plan_status_and_content_sha256(plan_text: str) -> tuple[str, str]:
    """读取生命周期状态，并计算不受状态流转影响的 Plan 内容摘要。"""
    start = plan_text.index(BASELINE_START) + len(BASELINE_START)
    end = plan_text.index(BASELINE_END)
    baseline = plan_text[start:end]
    matches = list(PLAN_STATUS_LINE.finditer(baseline))
    if len(matches) != 1:
        raise BaselineError("Spec 基线必须且只能包含一个 '- 状态：' 生命周期字段")

    status = matches[0].group("status").strip()
    if not status:
        raise BaselineError("Plan 生命周期状态不能为空")

    match = matches[0]
    # 生命周期状态会在审核、实施和完成之间变化，不应因此使 Task 批次失效。
    normalized_status = (
        f"{match.group('prefix')}<PLAN_LIFECYCLE_STATUS>"
        f"{match.group('carriage_return')}"
    )
    normalized_baseline = (
        baseline[: match.start()] + normalized_status + baseline[match.end() :]
    )
    normalized_plan = plan_text[:start] + normalized_baseline + plan_text[end:]
    content_sha256 = hashlib.sha256(normalized_plan.encode("utf-8")).hexdigest()
    return status, content_sha256


def validate_plan(repo: Path, plan: Path) -> tuple[Path, Path, str]:
    repo = repo.resolve()
    plans_root = (repo / PLANS_DIRECTORY).resolve()
    resolved_plan = plan if plan.is_absolute() else repo / plan
    resolved_plan = resolved_plan.resolve()

    if not plans_root.is_dir() or not is_within(plans_root, repo):
        raise BaselineError(f"项目中不存在有效的 Plan 目录：{repo / PLANS_DIRECTORY}")
    if not is_within(resolved_plan, plans_root):
        raise BaselineError(f"Plan 不在项目 .agents/plans 目录内：{plan}")
    if not resolved_plan.is_file():
        raise BaselineError(f"Plan 不存在或不是普通文件：{plan}")
    return repo, resolved_plan, resolved_plan.relative_to(repo).as_posix()


def check_specs(
    repo: Path, rows: list[tuple[str, str]]
) -> list[dict[str, str | None]]:
    specs_root = (repo / "specs").resolve()
    if not specs_root.is_dir() or not is_within(specs_root, repo):
        raise BaselineError(f"项目中不存在有效的 specs 目录：{repo / 'specs'}")

    results: list[dict[str, str | None]] = []
    for relative, expected in rows:
        supplied = Path(relative)
        if supplied.is_absolute():
            raise BaselineError(f"Spec 基线路径必须相对项目根目录：{relative}")
        resolved = (repo / supplied).resolve()
        if not is_within(resolved, specs_root):
            raise BaselineError(f"Spec 基线路径越出项目 specs 目录：{relative}")
        if SPEC_FILENAME.fullmatch(resolved.name) is None:
            raise BaselineError(f"不是 spec.md 或 spec.<主题>.md：{relative}")

        if not resolved.is_file():
            results.append(
                {
                    "path": relative,
                    "expected": expected,
                    "actual": None,
                    "status": "missing",
                }
            )
            continue

        actual = sha256_file(resolved)
        results.append(
            {
                "path": relative,
                "expected": expected,
                "actual": actual,
                "status": "match" if actual == expected else "mismatch",
            }
        )
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="复核 Plan 中的 Spec SHA-256 基线；不会修改项目文件。"
    )
    parser.add_argument(
        "--repo",
        default=".",
        type=Path,
        help="目标项目根目录，不能是多个项目的共同父目录；默认是当前目录",
    )
    parser.add_argument("--plan", required=True, type=Path, help="要复核的 Plan 路径")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式，默认是 text",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        repo, plan, relative_plan = validate_plan(args.repo, args.plan)
        plan_bytes = plan.read_bytes()
        plan_text = plan_bytes.decode("utf-8")
        rows = parse_baseline(plan_text)
        plan_status, plan_content_sha256 = plan_status_and_content_sha256(plan_text)
        results = check_specs(repo, rows)
    except (BaselineError, OSError, UnicodeDecodeError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    checked_at = datetime.now().astimezone().replace(microsecond=0).isoformat()
    plan_sha256 = hashlib.sha256(plan_bytes).hexdigest()
    passed = all(item["status"] == "match" for item in results)
    payload = {
        "ok": passed,
        "checked_at": checked_at,
        "plan": relative_plan,
        "plan_sha256": plan_sha256,
        "plan_content_sha256": plan_content_sha256,
        "plan_status": plan_status,
        "specs": results,
    }

    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Plan：{relative_plan}")
        print(f"Plan SHA-256：{plan_sha256}")
        print(f"Plan 内容 SHA-256：{plan_content_sha256}")
        print(f"Plan 状态：{plan_status}")
        print(f"复核时间：{checked_at}")
        print(f"Spec 基线：{'passed' if passed else 'changed'}")
        for item in results:
            print(f"[{item['status']}] {item['path']}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
