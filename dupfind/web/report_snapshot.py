"""报告快照：同一时刻的 stat、指纹与 24 小时时效判定。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..contracts import (
    FRESHNESS_AGE_UNKNOWN,
    FRESHNESS_EXPIRED,
    FRESHNESS_FRESH,
    REPORT_SHA256_MAX_BYTES,
    ContractError,
    ErrorCode,
    ReportFingerprint,
    report_age_seconds,
    report_freshness,
    sha256_digest,
)
from ..report import ReportDocument


@dataclass(frozen=True, slots=True)
class ReportSnapshot:
    fingerprint: ReportFingerprint
    freshness: str
    age_seconds: int | None

    @property
    def fresh(self) -> bool:
        return self.freshness == FRESHNESS_FRESH

    @property
    def expired(self) -> bool:
        return self.freshness == FRESHNESS_EXPIRED

    @property
    def age_unknown(self) -> bool:
        return self.freshness == FRESHNESS_AGE_UNKNOWN

    def to_dict(self) -> dict[str, object]:
        return {
            "fingerprint": self.fingerprint.to_dict(),
            "freshness": self.freshness,
            "ageSeconds": self.age_seconds,
        }


def _stat_once(path: Path) -> tuple[int, int]:
    try:
        info = os.stat(path)
    except FileNotFoundError as exc:
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不存在: {path}") from exc
    except OSError as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"无法读取报告: {exc}") from exc
    return int(info.st_size), int(info.st_mtime_ns)


def _read_digest(path: Path) -> str:
    with open(path, "rb") as handle:
        return sha256_digest(handle.read())


def load_report_snapshot(
    path: str | Path,
    *,
    now: datetime | None = None,
    with_sha256: bool | None = None,
) -> tuple[ReportSnapshot, ReportDocument]:
    """一次读盘同时得到「报告内容」与「描述这份内容的指纹」。

    先读字节、再 stat-read-stat：解析用的字节与摘要用的是同一份内存内容，
    因此 ``sha256`` 描述的就是这次解析的报告。执行端拿它与预览时的指纹
    比对，才能真的挡住「预览后同名报告被覆盖」。
    """
    from ..report import load_report_bytes

    report_path = Path(os.path.abspath(str(path)))
    size_before, mtime_before = _stat_once(report_path)
    try:
        with open(report_path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError as exc:
        # stat 与 open 之间被删掉：与 _stat_once 保持同一错误码，前端才能
        # 显示「报告不存在」而不是含糊的「格式非法」
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不存在: {report_path}") from exc
    except OSError as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"无法读取报告: {exc}") from exc
    size_after, mtime_after = _stat_once(report_path)
    if (size_before, mtime_before) != (size_after, mtime_after) or len(data) != size_after:
        raise ContractError(
            ErrorCode.REPORT_CHANGING,
            "报告正在被改写，请稍后重试",
            current={"size": size_after, "mtimeNs": str(mtime_after)},
        )
    if with_sha256 is None:
        with_sha256 = size_after <= REPORT_SHA256_MAX_BYTES
    sha = sha256_digest(data) if with_sha256 else None
    document = load_report_bytes(data, report_path)
    started_at = document.raw_scan.get("startedAt")
    fingerprint = ReportFingerprint(
        path=str(report_path),
        size=size_after,
        mtime_ns=mtime_after,
        scan_started_at=started_at if isinstance(started_at, str) else None,
        sha256=sha,
    )
    snapshot = ReportSnapshot(
        fingerprint=fingerprint,
        freshness=report_freshness(fingerprint.scan_started_at, now=now),
        age_seconds=report_age_seconds(fingerprint.scan_started_at, now=now),
    )
    return snapshot, document


def snapshot_report(
    path: str | Path,
    *,
    scan_started_at: str | None,
    now: datetime | None = None,
    with_sha256: bool | None = None,
) -> ReportSnapshot:
    """stat-read-stat 读取报告，生成指纹并判定时效。

    两次 stat 不一致说明报告正在被重写（扫描任务刚落盘），此时任何基于
    ``size/mtime`` 的判断都会在下一秒失效，必须让调用方重试而不是继续。
    """
    report_path = Path(os.path.abspath(str(path)))
    size_before, mtime_before = _stat_once(report_path)
    sha: str | None = None
    if with_sha256 is None:
        with_sha256 = size_before <= REPORT_SHA256_MAX_BYTES
    if with_sha256:
        sha = _read_digest(report_path)
    size_after, mtime_after = _stat_once(report_path)
    if (size_before, mtime_before) != (size_after, mtime_after):
        raise ContractError(
            ErrorCode.REPORT_CHANGING,
            "报告正在被改写，请稍后重试",
            current={"size": size_after, "mtimeNs": str(mtime_after)},
        )
    fingerprint = ReportFingerprint(
        path=str(report_path),
        size=size_after,
        mtime_ns=mtime_after,
        scan_started_at=scan_started_at,
        sha256=sha,
    )
    return ReportSnapshot(
        fingerprint=fingerprint,
        freshness=report_freshness(scan_started_at, now=now),
        age_seconds=report_age_seconds(scan_started_at, now=now),
    )


def capabilities_for(snapshot: ReportSnapshot | None, *, partial: bool) -> dict[str, object]:
    """把指纹时效翻译成前端按钮状态。

    ``reason`` 是机器码（契约错误码），前端据此决定提示文案；不能用中文
    文本，否则改文案就等于改协议。
    """
    if snapshot is None:
        return {
            "canView": True,
            "canPreview": False,
            "canApply": False,
            "canRestore": False,
            "canIgnore": True,
            "reason": ErrorCode.REPORT_MISSING.value,
            "freshness": None,
        }
    if partial:
        return {
            "canView": True,
            "canPreview": False,
            "canApply": False,
            "canRestore": True,
            "canIgnore": True,
            "reason": ErrorCode.REPORT_PARTIAL.value,
            "freshness": snapshot.freshness,
        }
    if snapshot.freshness != FRESHNESS_FRESH:
        # 过期与时间戳不可解析都关闭清理入口：前者提示重扫，后者提示
        # 「这份结果的时间无法确认」。查看与还原不受影响。
        return {
            "canView": True,
            "canPreview": False,
            "canApply": False,
            "canRestore": True,
            "canIgnore": True,
            "reason": ErrorCode.REPORT_EXPIRED.value,
            "freshness": snapshot.freshness,
        }
    return {
        "canView": True,
        "canPreview": True,
        "canApply": True,
        "canRestore": True,
        "canIgnore": True,
        "reason": None,
        "freshness": FRESHNESS_FRESH,
    }
