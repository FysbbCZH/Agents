#!/usr/bin/env python3
"""计算目标项目内选定 Spec 的 SHA-256，并输出 Plan 基线。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable


SPEC_FILENAME = re.compile(r"^spec(?:\..+)?\.md$")


def sha256_file(path: Path) -> str:
    """按原始文件字节分块计算 SHA-256。"""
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


def resolve_specs(repo: Path, values: Iterable[str]) -> list[tuple[str, Path]]:
    repo = repo.resolve()
    specs_root = (repo / "specs").resolve()
    if not specs_root.is_dir() or not is_within(specs_root, repo):
        raise ValueError(f"项目中不存在有效的 specs 目录：{repo / 'specs'}")

    selected: dict[str, Path] = {}
    for value in values:
        supplied = Path(value)
        candidate = supplied if supplied.is_absolute() else repo / supplied
        resolved = candidate.resolve()

        if not is_within(resolved, specs_root):
            raise ValueError(f"文件不在项目 specs 目录内：{value}")
        if SPEC_FILENAME.fullmatch(resolved.name) is None:
            raise ValueError(
                f"只允许计算 spec.md 或 spec.<主题>.md：{value}"
            )
        if not resolved.is_file():
            raise ValueError(f"Spec 文件不存在或不是普通文件：{value}")

        relative = resolved.relative_to(repo).as_posix()
        selected[relative] = resolved

    def order(item: tuple[str, Path]) -> tuple[int, str, int, str]:
        relative = Path(item[0])
        return (
            len(relative.parent.parts),
            relative.parent.as_posix(),
            0 if relative.name == "spec.md" else 1,
            relative.name,
        )

    return sorted(selected.items(), key=order)


def escape_markdown(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def render_markdown(timestamp: str, records: list[dict[str, str]]) -> str:
    lines = [
        "<!-- SPEC_BASELINE_START -->",
        "# Spec 基线",
        "",
        f"- 同步时间：{timestamp}",
        "- 状态：待工程师审核",
        "",
        "| Spec 路径 | SHA-256 |",
        "|---|---|",
    ]
    for record in records:
        path = escape_markdown(record["path"])
        lines.append(f"| `{path}` | `{record['sha256']}` |")
    lines.append("<!-- SPEC_BASELINE_END -->")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "计算指定 spec.md 或 spec.<主题>.md 的 SHA-256；"
            "不会自动扫描或修改项目文件。"
        )
    )
    parser.add_argument(
        "--repo",
        default=".",
        type=Path,
        help="目标项目根目录，不能是多个项目的共同父目录；默认是当前目录",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="输出格式，默认输出可写入 plan 的 Markdown 基线",
    )
    parser.add_argument(
        "spec",
        nargs="+",
        help="选定的主规范或子规范路径；可用项目相对路径或绝对路径",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        selected = resolve_specs(args.repo, args.spec)
        records = [
            {"path": relative, "sha256": sha256_file(path)}
            for relative, path in selected
        ]
    except (OSError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    timestamp = datetime.now().astimezone().replace(microsecond=0).isoformat()
    if args.format == "json":
        print(
            json.dumps(
                {"synced_at": timestamp, "specs": records},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render_markdown(timestamp, records))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
