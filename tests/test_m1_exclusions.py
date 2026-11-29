"""M1-1 排除分类与进度、M1-3 报告 scan.options 快照。

排除原因从「中文文本」改成「稳定分类码」后，必须保证：
* 每个分类码只统计到对应的桶，且 dirs/files 计数正确；
* 目录级跳过的文件数不可知，报告里带 ``filesKnown=false``，绝不显示 0；
* 报告写入 ``scan.options``，读取端对旧报告返回 None（不补默认值）；
* 进度回调带当前目录与分类聚合，校验阶段不再声称有「当前目录」。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fixture_builder import DEFAULT_SIZE, make_copy_pair, write_file

from dupfind.config import Config
from dupfind.exclude import (
    EXCLUSION_DIR_NAME,
    EXCLUSION_EXTENSION,
    EXCLUSION_IGNORE_DIR,
    EXCLUSION_MAX_DEPTH,
    EXCLUSION_SYSTEM_DIR,
    EXCLUSION_TOO_SMALL,
    EXCLUSION_LABELS,
    Exclusion,
    Excluder,
    exclusion_kind,
)
from dupfind.pipeline import ScanOptions, ScanProgress, run_scan
from dupfind.report import ReportError, build_report, load_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = DEFAULT_SIZE


# ---------------------------------------------------------------------------
# 排除分类
# ---------------------------------------------------------------------------


def test_exclusion_labels_cover_kind_contract():
    """每个分类码都必须能回答「作用对象是文件还是目录」，否则文件数可不可知无从判断。"""
    for code in EXCLUSION_LABELS:
        assert exclusion_kind(code) in ("dir", "file")
    assert exclusion_kind(EXCLUSION_SYSTEM_DIR) == "dir"
    assert exclusion_kind(EXCLUSION_EXTENSION) == "file"
    # 未知分类码按文件处理：宁可显示「已知 0 个」也不要宣称「有未知数量」
    assert exclusion_kind("future_code") == "file"


def test_dir_exclusion_returns_stable_code():
    excluder = Excluder(Config(), "D:\\")
    found = excluder.dir_exclusion(r"D:\Windows", "Windows")
    assert isinstance(found, Exclusion)
    assert found.code == EXCLUSION_SYSTEM_DIR
    assert "Windows" in found.message

    any_level = excluder.dir_exclusion(r"D:\proj\node_modules", "node_modules")
    assert any_level is not None and any_level.code == EXCLUSION_DIR_NAME

    # 旧的文本接口保持可用：CLI 的 --show-excluded 仍按文本打印
    assert excluder.dir_reason(r"D:\Windows", "Windows") == found.message


def test_ignore_subtree_hits_ignore_dir_code():
    excluder = Excluder(Config(), r"D:\data", ignore_dirs=[r"D:\data\cache"])
    found = excluder.dir_exclusion(r"D:\data\cache\sub", "sub")
    assert found is not None and found.code == EXCLUSION_IGNORE_DIR


def test_disabled_excluder_returns_nothing():
    excluder = Excluder(Config(), "D:\\", enabled=False)
    assert excluder.dir_exclusion(r"D:\Windows", "Windows") is None
    assert excluder.file_exclusion(r"D:\Windows\a.exe", "a.exe", 0, 1) is None


# ---------------------------------------------------------------------------
# 扫描统计
# ---------------------------------------------------------------------------


def _scan(root: Path, **overrides):
    options = ScanOptions(
        root=str(root),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        cache_path=None,
        **overrides,
    )
    return run_scan(options)


def test_scanner_counts_dir_and_extension(tmp_path: Path) -> None:
    """目录黑名单命中记 dirs，扩展名黑名单命中记 files；两者互不串桶。"""
    # 构造：node_modules 下一份文件（整棵子树被跳过，不枚举），根下一份 .exe
    write_file(tmp_path, r"node_modules\a.txt")
    write_file(tmp_path, "setup.exe")
    make_copy_pair(tmp_path, directory="docs", stem="报告", ext=".pdf")

    result = _scan(tmp_path)
    stats = result.stats
    assert stats.exclusions[EXCLUSION_DIR_NAME].dirs == 1
    assert stats.exclusions[EXCLUSION_DIR_NAME].files == 0
    assert stats.exclusions[EXCLUSION_EXTENSION].files == 1
    # 总计与旧字段同源：excluded_dirs / excluded_files 必须与分类求和一致
    assert stats.excluded_dirs == sum(item.dirs for item in stats.exclusions.values())
    assert stats.excluded_files == sum(item.files for item in stats.exclusions.values())


def test_max_depth_exclusion_is_counted(tmp_path: Path) -> None:
    """超过递归深度的目录必须计入分类：用户看见目录里有文件，报告却一个都没有。"""
    write_file(tmp_path, r"a\b\deep.bin")
    write_file(tmp_path, r"a\b\deep - 副本.bin")
    result = _scan(tmp_path, max_depth=1)
    bucket = result.stats.exclusions.get(EXCLUSION_MAX_DEPTH)
    assert bucket is not None and bucket.dirs == 1
    assert result.stats.files_scanned == 0


def test_too_small_files_are_counted(tmp_path: Path) -> None:
    write_file(tmp_path, "tiny.txt", size=10)
    write_file(tmp_path, "tiny - 副本.txt", size=10)
    result = _scan(tmp_path)
    assert result.stats.exclusions[EXCLUSION_TOO_SMALL].files == 2


def test_progress_reports_current_dir_and_exclusions(tmp_path: Path) -> None:
    """进度必须带「正在检查哪个目录」；校验阶段不该再声称有当前目录。"""
    write_file(tmp_path, r"docs\a.pdf")
    write_file(tmp_path, r"docs\a - 副本.pdf")
    seen: list[ScanProgress] = []
    _scan(tmp_path, on_progress=seen.append)
    scanning = [item for item in seen if item.phase == "scanning"]
    assert scanning, "遍历阶段必须有进度回调"
    assert any(item.current_dir for item in scanning)
    done = [item for item in seen if item.phase == "done"]
    assert done and done[-1].current_dir == ""
    assert isinstance(done[-1].exclusions, dict)


# ---------------------------------------------------------------------------
# 报告 scan.options / scan.exclusions
# ---------------------------------------------------------------------------


def test_report_writes_options_and_exclusions(tmp_path: Path) -> None:
    write_file(tmp_path, r"node_modules\a.txt")
    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    options = ScanOptions(
        root=str(tmp_path),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=2,
        max_depth=3,
        no_hash=True,
        cache_path=None,
    )
    result = run_scan(options)
    payload = build_report(result.stats, result.groups, options=options.snapshot())
    scan = payload["scan"]
    assert scan["options"]["mode"] == "no_hash"
    assert scan["options"]["minSize"] == 1024
    assert scan["options"]["maxDepth"] == 3
    assert scan["options"]["threads"] == 2
    assert scan["options"]["hashAlgorithm"] is None
    assert scan["options"]["toolVersion"]
    rows = {row["code"]: row for row in scan["exclusions"]}
    assert rows[EXCLUSION_DIR_NAME]["dirs"] == 1
    # 目录级跳过不枚举子树：文件数不可知，必须显式声明，不能是 0 冒充
    assert rows[EXCLUSION_DIR_NAME]["filesKnown"] is False
    assert rows[EXCLUSION_DIR_NAME]["kind"] == "dir"


def test_report_options_absent_when_not_given(tmp_path: Path) -> None:
    """不传 options 时报告里不该出现该键：缺字段与「空设置」是两回事。"""
    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    result = _scan(tmp_path)
    payload = build_report(result.stats, result.groups)
    assert "options" not in payload["scan"]


def test_load_report_parses_options_and_exclusions(tmp_path: Path) -> None:
    write_file(tmp_path, r"node_modules\a.txt")
    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    options = ScanOptions(
        root=str(tmp_path),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        content_only=True,
        cache_path=None,
    )
    result = run_scan(options)
    payload = build_report(result.stats, result.groups, options=options.snapshot())
    report = tmp_path / "report.json"
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    document = load_report(report)
    assert document.options is not None and document.options["mode"] == "content"
    assert document.exclusions is not None
    assert document.exclusions[0]["code"] == EXCLUSION_DIR_NAME


def test_load_report_old_report_has_no_options(tmp_path: Path) -> None:
    """旧报告没有 scan.options / scan.exclusions：返回 None，绝不补默认值。"""
    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
        },
        "groups": [],
    }
    report = tmp_path / "old.json"
    report.write_text(json.dumps(payload), encoding="utf-8")
    document = load_report(report)
    assert document.options is None
    assert document.exclusions is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda scan: scan.update(options=[]),
        lambda scan: scan.update(options="x"),
        lambda scan: scan.update(exclusions={}),
        lambda scan: scan.update(exclusions=[{"code": ""}]),
        lambda scan: scan.update(exclusions=[{"code": "dir_name", "dirs": "1"}]),
    ],
)
def test_load_report_rejects_malformed_scan_extensions(tmp_path: Path, mutate) -> None:
    scan: dict = {
        "root": str(tmp_path),
        "startedAt": "2026-11-29T10:00:00+08:00",
        "partial": False,
    }
    mutate(scan)
    report = tmp_path / "bad.json"
    report.write_text(
        json.dumps({"version": 1, "scan": scan, "groups": []}), encoding="utf-8"
    )
    with pytest.raises(ReportError):
        load_report(report)


def test_view_exposes_exclusions_and_options(tmp_path: Path) -> None:
    """结果视图要透出 scan.exclusions 与 scan.options，前端跳过面板才有的显示。"""
    from dupfind.web.report_view import build_view

    write_file(tmp_path, r"node_modules\a.txt")
    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    options = ScanOptions(
        root=str(tmp_path),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        cache_path=None,
    )
    result = run_scan(options)
    payload = build_report(result.stats, result.groups, options=options.snapshot())
    report = tmp_path / "report.json"
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    view = build_view(load_report(report))
    assert view["options"]["mode"] == "name"
    assert view["exclusions"][0]["code"] == EXCLUSION_DIR_NAME
    assert view["exclusions"][0]["filesKnown"] is False


def test_view_old_report_has_null_exclusions(tmp_path: Path) -> None:
    from dupfind.web.report_view import build_view

    payload = {
        "version": 1,
        "scan": {"root": str(tmp_path), "startedAt": "2026-11-29T10:00:00+08:00", "partial": False},
        "groups": [],
    }
    report = tmp_path / "old.json"
    report.write_text(json.dumps(payload), encoding="utf-8")
    view = build_view(load_report(report))
    assert view["exclusions"] is None
    assert view["options"] is None


def test_exclusion_files_known_when_code_hits_files(tmp_path: Path) -> None:
    """同一分类码命中文件时，文件数就是已知的，不能固定按「目录类」标未知。

    ``glob`` 规则既能匹配目录也能匹配文件；重解析点也可能是文件。
    按分类码写死 ``filesKnown`` 会把「glob 命中 7 个文件」显示成「另有未知数量」。
    """
    from dupfind.models import ExclusionStat
    from dupfind.report import _exclusion_rows

    rows = _exclusion_rows(
        {
            "glob": ExclusionStat(dirs=0, files=7),
            "reparse_point": ExclusionStat(dirs=2, files=0),
            "dir_name": ExclusionStat(dirs=3, files=0),
        }
    )
    by_code = {row["code"]: row for row in rows}
    assert by_code["glob"]["filesKnown"] is True
    assert by_code["reparse_point"]["filesKnown"] is False
    assert by_code["dir_name"]["filesKnown"] is False


@pytest.mark.parametrize(
    "row",
    [
        {"code": "glob", "dirs": 0, "files": 1, "filesKnown": "false"},
        {"code": "glob", "dirs": -1, "files": 1},
        {"code": "glob", "dirs": 0, "files": -1},
    ],
)
def test_load_report_rejects_bad_exclusion_row(tmp_path: Path, row) -> None:
    scan = {
        "root": str(tmp_path),
        "startedAt": "2026-11-29T10:00:00+08:00",
        "partial": False,
        "exclusions": [row],
    }
    report = tmp_path / "bad.json"
    report.write_text(json.dumps({"version": 1, "scan": scan, "groups": []}), encoding="utf-8")
    with pytest.raises(ReportError):
        load_report(report)


def test_task_snapshot_files_known_matches_report(tmp_path: Path) -> None:
    """扫描任务快照与最终报告的 filesKnown 必须同一口径。"""
    from dupfind.models import ExclusionStat
    from dupfind.web.tasks import ScanTask

    task = ScanTask(id="t", root=str(tmp_path), report_path="x", min_size=0, no_hash=False, content_only=False, max_depth=None)
    task.exclusions = {}
    from dupfind.pipeline import ScanProgress

    task.apply_progress(
        ScanProgress(
            phase="scanning",
            files_scanned=0,
            excluded_dirs=0,
            excluded_files=0,
            access_denied=0,
            errors=0,
            candidate_groups=0,
            processed_groups=0,
            confirmed_groups=0,
            partial=False,
            exclusions={
                "glob": ExclusionStat(dirs=0, files=7),
                "reparse_point": ExclusionStat(dirs=2, files=0),
            },
        )
    )
    assert task.exclusions["glob"]["filesKnown"] is True
    assert task.exclusions["reparse_point"]["filesKnown"] is False


def test_epoch_mtime_report_is_viewable(tmp_path: Path) -> None:
    """mtime 落在 1970 附近的报告不能让结果页 500（Windows 无法表示）。"""
    from dupfind.units import iso_from_mtime
    from dupfind.web.report_view import build_view

    assert iso_from_mtime(0.0) is None
    write_file(tmp_path, "a.bin")
    write_file(tmp_path, "a - 副本.bin")
    payload = {
        "version": 1,
        "scan": {"root": str(tmp_path), "startedAt": "2026-11-29T10:00:00+08:00", "partial": False},
        "groups": [
            {
                "id": 1,
                "status": "confirmed",
                "size": 2048,
                "savingsBytes": 2048,
                "files": [
                    {
                        "path": str(tmp_path / name),
                        "normalizedName": "a",
                        "mtime": "1970-01-01T00:00:00+00:00",
                        "fileId": f"0x{i}",
                        "shared": False,
                        "unstable": False,
                        "sizeOnDisk": 2048,
                    }
                    for i, name in enumerate(("a.bin", "a - 副本.bin"))
                ],
            }
        ],
    }
    report = tmp_path / "epoch.json"
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    view = build_view(load_report(report))
    assert view["groups"][0]["files"][0]["mtime"] is None
