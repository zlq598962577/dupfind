"""报告快照：指纹、stat-read-stat 竞态与 24 小时时效。"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dupfind.contracts import (
    FRESHNESS_AGE_UNKNOWN,
    FRESHNESS_EXPIRED,
    FRESHNESS_FRESH,
    ContractError,
    ErrorCode,
)
from dupfind.web.report_snapshot import capabilities_for, snapshot_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _started(age_seconds: int) -> str:
    return (NOW - timedelta(seconds=age_seconds)).isoformat(timespec="seconds")


def _started_now(age_seconds: int) -> str:
    """接口不注入时钟，报告时间必须相对真实当前时间，否则会被判成未来时间。"""
    return (datetime.now().astimezone() - timedelta(seconds=age_seconds)).isoformat(timespec="seconds")


@pytest.fixture
def report(tmp_path: Path) -> Path:
    path = tmp_path / "report.json"
    path.write_text('{"version": 1}', encoding="utf-8")
    return path


def test_snapshot_matches_stat(report: Path):
    info = os.stat(report)
    snapshot = snapshot_report(report, scan_started_at=_started(10), now=NOW)
    assert snapshot.fingerprint.path == str(report)
    assert snapshot.fingerprint.size == info.st_size
    assert snapshot.fingerprint.mtime_ns == info.st_mtime_ns
    assert snapshot.fingerprint.sha256 is not None
    assert snapshot.freshness == FRESHNESS_FRESH
    assert snapshot.age_seconds == 10


def test_snapshot_serializes_mtime_ns_as_string(report: Path):
    payload = snapshot_report(report, scan_started_at=_started(0), now=NOW).to_dict()
    fingerprint = payload["fingerprint"]
    assert isinstance(fingerprint["mtimeNs"], str)
    assert int(fingerprint["mtimeNs"]) == os.stat(report).st_mtime_ns


def test_snapshot_skips_sha256_when_asked(report: Path):
    snapshot = snapshot_report(report, scan_started_at=_started(0), now=NOW, with_sha256=False)
    assert snapshot.fingerprint.sha256 is None


def test_snapshot_marks_expired_at_exactly_24h(report: Path):
    snapshot = snapshot_report(report, scan_started_at=_started(86400), now=NOW)
    assert snapshot.freshness == FRESHNESS_EXPIRED
    assert snapshot.expired


def test_snapshot_marks_age_unknown_for_bad_timestamp(report: Path):
    for started in (None, "", "not-a-time"):
        snapshot = snapshot_report(report, scan_started_at=started, now=NOW)
        assert snapshot.freshness == FRESHNESS_AGE_UNKNOWN
        assert snapshot.age_unknown


def test_snapshot_missing_report_raises_report_missing(tmp_path: Path):
    with pytest.raises(ContractError) as excinfo:
        snapshot_report(tmp_path / "nope.json", scan_started_at=_started(0), now=NOW)
    assert excinfo.value.code is ErrorCode.REPORT_MISSING
    assert excinfo.value.http_status == 404


def test_snapshot_detects_report_being_rewritten(report: Path, monkeypatch):
    real_stat = os.stat
    calls = {"count": 0}

    class _Info:
        def __init__(self, size: int, mtime_ns: int) -> None:
            self.st_size = size
            self.st_mtime_ns = mtime_ns

    def fake_stat(path, *args, **kwargs):
        calls["count"] += 1
        base = real_stat(path, *args, **kwargs)
        # 第一次与第二次看到不同的大小：模拟扫描任务正在覆盖报告
        return _Info(base.st_size + calls["count"], base.st_mtime_ns)

    monkeypatch.setattr(os, "stat", fake_stat)
    with pytest.raises(ContractError) as excinfo:
        snapshot_report(report, scan_started_at=_started(0), now=NOW, with_sha256=False)
    assert excinfo.value.code is ErrorCode.REPORT_CHANGING
    assert excinfo.value.http_status == 409


def test_capabilities_close_cleaning_for_expired_report(report: Path):
    snapshot = snapshot_report(report, scan_started_at=_started(86400), now=NOW)
    capabilities = capabilities_for(snapshot, partial=False)
    assert capabilities["canView"] is True
    assert capabilities["canPreview"] is False
    assert capabilities["canApply"] is False
    assert capabilities["canRestore"] is True
    assert capabilities["reason"] == ErrorCode.REPORT_EXPIRED.value


def test_capabilities_close_cleaning_for_partial_report(report: Path):
    snapshot = snapshot_report(report, scan_started_at=_started(1), now=NOW)
    capabilities = capabilities_for(snapshot, partial=True)
    assert capabilities["canApply"] is False
    assert capabilities["reason"] == ErrorCode.REPORT_PARTIAL.value


def test_capabilities_allow_cleaning_for_fresh_report(report: Path):
    snapshot = snapshot_report(report, scan_started_at=_started(1), now=NOW)
    capabilities = capabilities_for(snapshot, partial=False)
    assert capabilities["canPreview"] and capabilities["canApply"]
    assert capabilities["reason"] is None


def test_capabilities_without_snapshot_disable_everything_but_view():
    capabilities = capabilities_for(None, partial=False)
    assert capabilities["canView"] is True
    assert capabilities["canPreview"] is False
    assert capabilities["canApply"] is False
    assert capabilities["canRestore"] is False
    assert capabilities["reason"] == ErrorCode.REPORT_MISSING.value


def test_report_view_includes_snapshot_and_capabilities(tmp_path: Path):
    from report_fixtures import write_file, write_report
    from web_fixtures import make_web_client

    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    root = tmp_path / "data"
    root.mkdir()
    a = write_file(root / "a.txt")
    b = write_file(root / "b.txt")
    report_path = write_report(tmp_path, [[a, b]], started_at=_started_now(30))

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    with make_web_client(app) as client:
        body = client.get("/api/report", params={"path": str(report_path)}).json()
    snapshot = body["snapshot"]
    assert snapshot["freshness"] == FRESHNESS_FRESH
    assert snapshot["capabilities"]["canApply"] is True
    assert isinstance(snapshot["fingerprint"]["mtimeNs"], str)


def test_report_view_still_loads_when_fingerprint_fails(tmp_path: Path, monkeypatch):
    from report_fixtures import write_file, write_report
    from web_fixtures import make_web_client

    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    root = tmp_path / "data"
    root.mkdir()
    a = write_file(root / "a.txt")
    b = write_file(root / "b.txt")
    report_path = write_report(tmp_path, [[a, b]], started_at=_started_now(30))

    def boom(*args, **kwargs):
        raise OSError("stat 失败")

    monkeypatch.setattr("dupfind.web.report_snapshot._stat_once", boom)
    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    with make_web_client(app) as client:
        response = client.get("/api/report", params={"path": str(report_path)})
    assert response.status_code == 200
    snapshot = response.json()["snapshot"]
    assert snapshot["fingerprint"] is None
    assert snapshot["capabilities"]["canApply"] is False
