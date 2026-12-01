"""报告构建与读取（版本校验）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contracts import (
    COVERAGE_PARTITIONS,
    COVERAGE_TOTAL_KEY,
    ContractError,
    validate_coverage,
)
from .exclude import EXCLUSION_LABELS
from .jsonio import read_json, write_json_atomic
from .models import ExclusionStat, FileEntry, GroupRecord, ScanStats
from .units import iso_from_mtime, parse_iso

REPORT_VERSION = 1
VALID_STATUSES = ("confirmed", "suspect", "shared")
_COVERAGE_PARTITION_SET = frozenset(COVERAGE_PARTITIONS)


class ReportError(RuntimeError):
    """报告格式/版本不匹配（退出码 3）。"""


def _format_file_id(entry: FileEntry) -> str | None:
    if entry.file_id is None:
        return None
    volume, index = entry.file_id
    return f"0x{volume:08X}{index:016X}"


def _exclusion_rows(exclusions: dict[str, ExclusionStat]) -> list[dict[str, Any]]:
    """排除分类 -> 报告行；按「影响最大」排序，前端可直接取前 3 类展示。

    同一个分类码可能既命中目录又命中文件（``glob`` 的规则可以同时匹配两者，
    重解析点也可能是目录）。``filesKnown`` 因此按**实际计数**判断：只有
    这一行里有目录、又没有任何文件级命中时，文件数才是未知的；绝不能按
    分类码固定成「目录类永远未知」，那会把「glob 命中 7 个文件」显示成
    「另有未知数量」。
    """
    rows: list[dict[str, Any]] = []
    for code, stat in exclusions.items():
        label, kind = EXCLUSION_LABELS.get(code, (code, "file"))
        # 有文件级命中 ⇒ 文件数已知；只有「纯目录命中」时才是未知（没枚举子树）。
        files_known = stat.files > 0 or (stat.dirs == 0 and kind == "file")
        rows.append(
            {
                "code": code,
                "label": label,
                "kind": kind,
                "dirs": stat.dirs,
                "files": stat.files,
                "filesKnown": files_known,
            }
        )
    rows.sort(key=lambda row: (-(row["dirs"] + row["files"]), row["code"]))
    return rows


def build_report(
    stats: ScanStats,
    groups: list[GroupRecord],
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ordered = sorted(groups, key=lambda group: (-group.savings_bytes, -group.size, group.id))
    scan_payload: dict[str, Any] = {
        "root": stats.root,
        "startedAt": stats.started_at.astimezone().isoformat(timespec="seconds"),
        "durationMs": stats.duration_ms,
        "filesScanned": stats.files_scanned,
        "excludedDirs": stats.excluded_dirs,
        "excludedFiles": stats.excluded_files,
        "accessDenied": stats.access_denied,
        "errors": stats.errors,
        "partial": stats.partial,
    }
    if options is not None:
        # 生效参数快照：用户事后判断「这份结果是怎么来的」的唯一依据。
        # 只加可选字段，旧读取端按报告 v1 规则忽略。
        scan_payload["options"] = dict(options)
    if stats.exclusions:
        scan_payload["exclusions"] = _exclusion_rows(stats.exclusions)
    if stats.coverage is not None:
        # 写入前自检：七分区一旦漏项或与总数不符，立刻在生成报告时暴露，
        # 而不是写出坏报告让用户拿去处置。失败抛 ReportError（退出码 3）。
        try:
            validate_coverage(stats.coverage)
        except ContractError as exc:
            raise ReportError(f"覆盖账校验失败: {exc}") from exc
        scan_payload["coverage"] = dict(stats.coverage)
    # 报告级摘要（可选字段，报告 version 仍为 1）：报告历史列表只读文件前缀
    # 就能显示组数与可节省空间，不必为统计重新解析整份大报告。旧报告没有
    # 这个字段时列表显示「组数未知」，绝不拿 groups 长度去补 —— 那要整份解析。
    counts = {"confirmed": 0, "suspect": 0, "shared": 0}
    summary_savings = 0
    for group in ordered:
        counts[group.status] = counts.get(group.status, 0) + 1
        if group.status == "confirmed":
            summary_savings += group.savings_bytes
    scan_payload["summary"] = {
        "groups": len(ordered),
        "confirmedGroups": counts["confirmed"],
        "suspectGroups": counts["suspect"],
        "sharedGroups": counts["shared"],
        "savingsBytes": summary_savings,
    }
    payload: dict[str, Any] = {
        "version": REPORT_VERSION,
        "scan": scan_payload,
        "groups": [],
    }
    for index, group in enumerate(ordered, start=1):
        group.id = index
        payload["groups"].append(
            {
                "id": group.id,
                "status": group.status,
                "size": group.size,
                "savingsBytes": group.savings_bytes,
                "files": [
                    {
                        "path": entry.path,
                        "normalizedName": entry.normalized_name,
                        "mtime": iso_from_mtime(entry.mtime),
                        "fileId": _format_file_id(entry),
                        "shared": entry.shared,
                        "unstable": entry.unstable,
                        "sizeOnDisk": entry.allocated if entry.allocated is not None else entry.size,
                    }
                    for entry in group.files
                ],
            }
        )
    return payload


def write_report(path: str | Path, payload: dict[str, Any]) -> None:
    write_json_atomic(path, payload)


@dataclass(slots=True)
class ReportFile:
    path: str
    size_on_disk: int | None
    normalized_name: str
    mtime: float | None
    file_id: str | None
    shared: bool
    unstable: bool


@dataclass(slots=True)
class ReportGroup:
    id: int
    status: str
    size: int
    savings_bytes: int
    files: list[ReportFile] = field(default_factory=list)


@dataclass(slots=True)
class ReportDocument:
    version: int
    path: Path
    root: str
    partial: bool
    groups: list[ReportGroup]
    raw_scan: dict[str, Any]
    #: 覆盖账七分区；旧报告没有 scan.coverage 时为 None（绝不补 0）。
    coverage: dict[str, int] | None = None
    #: 生效扫描参数；旧报告没有 scan.options 时为 None（不伪造默认值）。
    options: dict[str, Any] | None = None
    #: 排除分类聚合；旧报告没有 scan.exclusions 时为 None（不补 0）。
    exclusions: list[dict[str, Any]] | None = None


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ReportError(message)


def _is_count(value: Any) -> bool:
    """真正的整数计数；排除 bool（``True`` 是 int 子类）与 float。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_group_id(raw: Any, fallback: int, label: str) -> int:
    """组 id 必须是整数；``"abc"`` / ``None`` / ``NaN`` 都要转成 ReportError。

    直接 ``int(...)`` 会抛 ValueError/TypeError 冒到 CLI 之外，退出码变成 1
    并打印 traceback，而报告格式错误的约定退出码是 3。
    """
    if raw is None:
        return fallback
    if _is_count(raw):
        return raw
    raise ReportError(f"{label} 非法: {raw!r}")


def load_report(path: str | Path) -> ReportDocument:
    report_path = Path(path)
    try:
        raw = read_json(report_path)
    except OSError as exc:
        raise ReportError(f"无法读取报告: {exc}") from exc
    except ValueError as exc:
        raise ReportError(f"报告不是合法 JSON: {exc}") from exc
    return parse_report(raw, report_path)


def load_report_bytes(data: bytes, path: str | Path) -> ReportDocument:
    """从已读出的字节解析报告。

    报告指纹必须描述「读到的这份内容」，所以调用方一次读盘、一次解析：
    先解析再单独算摘要会留下「解析到旧内容、摘要算新文件」的窗口。
    """
    try:
        raw = json.loads(data)
    except ValueError as exc:
        raise ReportError(f"报告不是合法 JSON: {exc}") from exc
    return parse_report(raw, Path(path))


def parse_report(raw: Any, report_path: Path) -> ReportDocument:
    _require(isinstance(raw, dict), "报告根节点必须是对象")
    version = raw.get("version")
    # 必须是真正的整数：True == 1、1.0 == 1，用 == 比较会放过这两种写法
    _require(
        _is_count(version) and version == REPORT_VERSION,
        f"报告版本不匹配（期望 {REPORT_VERSION}，实际 {version!r}）",
    )

    scan = raw.get("scan")
    _require(isinstance(scan, dict), "缺少 scan 字段")
    root = scan.get("root")
    _require(isinstance(root, str) and root, "scan.root 必须是非空字符串")
    # 必须是 JSON 布尔：字符串 "false" 会被 bool() 变成 True，把合法报告误判为 partial
    raw_partial = scan.get("partial", False)
    _require(isinstance(raw_partial, bool), f"scan.partial 必须是布尔值: {raw_partial!r}")
    partial = raw_partial

    groups_raw = raw.get("groups")
    _require(isinstance(groups_raw, list), "groups 必须是数组")

    groups: list[ReportGroup] = []
    for index, item in enumerate(groups_raw):
        _require(isinstance(item, dict), f"groups[{index}] 必须是对象")
        status = item.get("status")
        _require(status in VALID_STATUSES, f"groups[{index}].status 非法: {status!r}")
        size = item.get("size")
        _require(_is_count(size) and size >= 0, f"groups[{index}].size 非法")
        savings = item.get("savingsBytes", 0)
        _require(_is_count(savings) and savings >= 0, f"groups[{index}].savingsBytes 非法")
        files_raw = item.get("files")
        _require(isinstance(files_raw, list) and files_raw, f"groups[{index}].files 必须是非空数组")
        files: list[ReportFile] = []
        for file_index, file_item in enumerate(files_raw):
            _require(isinstance(file_item, dict), f"groups[{index}].files[{file_index}] 必须是对象")
            file_path = file_item.get("path")
            _require(
                isinstance(file_path, str) and file_path,
                f"groups[{index}].files[{file_index}].path 非法",
            )
            raw_mtime = file_item.get("mtime")
            parsed_mtime = parse_iso(raw_mtime) if isinstance(raw_mtime, str) else None
            size_on_disk = file_item.get("sizeOnDisk")
            files.append(
                ReportFile(
                    path=file_path,
                    size_on_disk=size_on_disk if isinstance(size_on_disk, int) else None,
                    normalized_name=str(file_item.get("normalizedName", "")),
                    mtime=parsed_mtime,
                    file_id=file_item.get("fileId") if isinstance(file_item.get("fileId"), str) else None,
                    shared=bool(file_item.get("shared", False)),
                    unstable=bool(file_item.get("unstable", False)),
                )
            )
        groups.append(
            ReportGroup(
                id=_parse_group_id(item.get("id"), index + 1, f"groups[{index}].id"),
                status=str(status),
                size=size,
                savings_bytes=savings,
                files=files,
            )
        )

    return ReportDocument(
        version=int(version),
        path=report_path,
        root=root,
        partial=partial,
        groups=groups,
        raw_scan=scan,
        coverage=_parse_coverage(scan),
        options=_parse_options(scan),
        exclusions=_parse_exclusions(scan),
    )


def _parse_options(scan: dict[str, Any]) -> dict[str, Any] | None:
    """读取 scan.options；缺失返回 None，存在但不是对象则报格式错误。

    报告是长期用户数据：旧报告没有这个字段是正常的，前端显示「旧结果
    没有记录本次设置」，绝不补一份看起来像真的默认值。
    """
    if "options" not in scan:
        return None
    raw = scan["options"]
    if not isinstance(raw, dict):
        raise ReportError("scan.options 必须是对象")
    return dict(raw)


def _parse_exclusions(scan: dict[str, Any]) -> list[dict[str, Any]] | None:
    """读取 scan.exclusions（排除分类聚合）；缺失返回 None。

    行结构由本模块写出；读取端只做形状校验，未知字段容忍（报告 v1 规则）。
    损坏的排除账不该让整份报告不可读 —— 它只影响「跳过了什么」的展示。
    """
    if "exclusions" not in scan:
        return None
    raw = scan["exclusions"]
    if not isinstance(raw, list):
        raise ReportError("scan.exclusions 必须是数组")
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ReportError(f"scan.exclusions[{index}] 必须是对象")
        code = item.get("code")
        if not isinstance(code, str) or not code:
            raise ReportError(f"scan.exclusions[{index}].code 非法")
        dirs = item.get("dirs", 0)
        files = item.get("files", 0)
        if not _is_count(dirs) or dirs < 0 or not _is_count(files) or files < 0:
            raise ReportError(f"scan.exclusions[{index}] 的 dirs/files 必须是非负整数")
        label, kind = EXCLUSION_LABELS.get(code, (code, "file"))
        raw_known = item.get("filesKnown", files > 0 or (dirs == 0 and kind == "file"))
        if not isinstance(raw_known, bool):
            raise ReportError(f"scan.exclusions[{index}].filesKnown 必须是布尔值")
        rows.append(
            {
                "code": code,
                "label": item.get("label") if isinstance(item.get("label"), str) else label,
                "kind": item.get("kind") if item.get("kind") in ("dir", "file") else kind,
                "dirs": dirs,
                "files": files,
                "filesKnown": raw_known,
            }
        )
    return rows


def _parse_coverage(scan: dict[str, Any]) -> dict[str, int] | None:
    """解析并校验 scan.coverage；缺失返回 None（旧报告可读，绝不补 0）。

    存在但非法时抛 ReportError —— 坏掉的覆盖账会让用户对「扫了什么」产生
    错误判断，不如明确报错。未知键按报告 v1 规则容忍并忽略。
    """
    raw = scan.get("coverage")
    if raw is None:
        # 键不存在 → 旧报告，返回 None；显式 null 则形状非法（不是对象），
        # 用哨兵区分二者，避免把手改的 "coverage": null 当成「没有覆盖记录」。
        if "coverage" in scan:
            raise ReportError("scan.coverage 必须是对象，不能为 null")
        return None
    if not isinstance(raw, dict):
        raise ReportError("scan.coverage 必须是对象")
    try:
        validate_coverage(raw)
    except ContractError as exc:
        raise ReportError(f"scan.coverage 非法: {exc}") from exc
    # 只保留契约七分区 + 总数键，未知键忽略，值统一为真正的整数
    coverage: dict[str, int] = {}
    for key, value in raw.items():
        if key == COVERAGE_TOTAL_KEY or key in _COVERAGE_PARTITION_SET:
            if not _is_count(value):
                raise ReportError(f"scan.coverage.{key} 必须是整数: {value!r}")
            coverage[key] = value
    return coverage
