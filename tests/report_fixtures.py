"""测试用的报告与文件构造工具（状态 / 忽略 / Web 状态用例共用）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

SIZE = 4096

#: ``write_report(summary=...)`` 的哨兵：区分「没传，按 groups 统计」与
#: 「显式传 None，故意省略可选字段模拟旧报告」。
_SUMMARY_UNSET = object()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_file(path: Path, size: int = SIZE, fill: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((fill * size)[:size])
    return path


def iso_mtime(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")


def report_entry(path: Path, *, file_id: str, size: int = SIZE) -> dict:
    return {
        "path": str(path),
        "normalizedName": path.stem,
        "mtime": iso_mtime(path),
        "fileId": file_id,
        "shared": False,
        "unstable": False,
        "sizeOnDisk": size,
    }


def write_report(
    tmp_path: Path,
    groups: list[list[Path]],
    *,
    size: int = SIZE,
    partial: bool = False,
    status: str = "confirmed",
    started_at: str | None = None,
    name: str = "report.json",
    coverage: dict | None = None,
    summary: dict | None | object = _SUMMARY_UNSET,
    extra_scan: dict | None = None,
    extra_top: dict | None = None,
) -> Path:
    """按给定文件列表写出一份合法报告；``groups`` 的每一项是一组重复文件。

    ``summary`` 默认按 ``groups`` 真实统计写出（与 ``build_report`` 一致）；
    传 ``None`` 表示**故意省略**这个可选字段，用来模拟旧报告；传 dict 则原样
    写入。``extra_scan`` / ``extra_top`` 往 ``scan`` 或顶层追加字段，供测试
    「未知字段容忍」与「非标准键序」。
    """
    scan = {
        "root": str(tmp_path),
        "startedAt": started_at if started_at is not None else _now_iso(),
        "durationMs": 1,
        "filesScanned": sum(len(group) for group in groups),
        "excludedDirs": 0,
        "excludedFiles": 0,
        "accessDenied": 0,
        "errors": 0,
        "partial": partial,
    }
    if coverage is not None:
        scan["coverage"] = coverage
    if summary is _SUMMARY_UNSET:
        summary = {
            "groups": len(groups),
            "confirmedGroups": len(groups) if status == "confirmed" else 0,
            "suspectGroups": len(groups) if status == "suspect" else 0,
            "sharedGroups": len(groups) if status == "shared" else 0,
            "savingsBytes": sum(size * (len(group) - 1) for group in groups) if status == "confirmed" else 0,
        }
    if summary is not None:
        scan["summary"] = summary
    if extra_scan:
        scan.update(extra_scan)
    payload = {
        "version": 1,
        "scan": scan,
        "groups": [
            {
                "id": index,
                "status": status,
                "size": size,
                "savingsBytes": size * (len(group) - 1),
                "files": [
                    report_entry(path, file_id=f"0x{index:08X}{item:016X}", size=size)
                    for item, path in enumerate(group)
                ],
            }
            for index, group in enumerate(groups, start=1)
        ],
    }
    if extra_top:
        payload.update(extra_top)
    report = tmp_path / name
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return report
