"""M1 覆盖账（coverage 七分区）测试。

直接调用 ``run_scan``，不经 CLI 子进程；用 fixture_builder 构造确定性文件。
核心不变量：``sum(七项) == sameSizeFiles``，且每个同大小文件恰好落入一个分区。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fixture_builder import (
    DEFAULT_SIZE,
    content_bytes,
    make_copy_pair,
    make_hardlink_pair,
    make_same_size_different_content_pair,
    write_file,
)

from dupfind.config import Config
from dupfind.contracts import COVERAGE_PARTITIONS, COVERAGE_TOTAL_KEY
from dupfind.coverage import (
    CONTENT_COMPARE_FAILED,
    CONTENT_COMPARED,
    HASH_SKIPPED,
    NAME_FILTERED_OUT,
    SAMPLE_ONLY,
    SHARED,
    UNPROCESSED,
    compute_coverage,
    same_size_files,
)
from dupfind.models import FileEntry
from dupfind.pipeline import ScanOptions, run_scan
from dupfind.report import ReportError, build_report, load_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = DEFAULT_SIZE


def _scan(root: Path, **overrides) -> dict[str, int]:
    options = ScanOptions(
        root=str(root),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        cache_path=None,
        **overrides,
    )
    result = run_scan(options)
    assert result.coverage is not None
    assert result.stats.coverage == result.coverage
    return result.coverage


def _sum_partitions(coverage: dict[str, int]) -> int:
    return sum(coverage[name] for name in COVERAGE_PARTITIONS)


def _assert_invariant(coverage: dict[str, int]) -> None:
    assert _sum_partitions(coverage) == coverage[COVERAGE_TOTAL_KEY], coverage


# ---------------------------------------------------------------------------
# 契约一致性
# ---------------------------------------------------------------------------


def test_partition_names_match_contract() -> None:
    from dupfind.coverage import _PARTITION_ORDER, _TOTAL_KEY

    assert _PARTITION_ORDER == COVERAGE_PARTITIONS
    assert _TOTAL_KEY == COVERAGE_TOTAL_KEY


# ---------------------------------------------------------------------------
# sameSizeFiles 口径
# ---------------------------------------------------------------------------


def test_single_file_bucket_excluded(tmp_path: Path) -> None:
    """独一份大小的文件不计入覆盖账。"""
    make_copy_pair(tmp_path, stem="报告", ext=".pdf", size=SIZE, seed=1)
    write_file(tmp_path, "lonely.bin", size=SIZE * 2 + 7, seed=2)  # 独一份大小
    coverage = _scan(tmp_path)
    assert coverage[COVERAGE_TOTAL_KEY] == 2
    _assert_invariant(coverage)


def test_same_size_files_counts_paths_not_identities(tmp_path: Path) -> None:
    """sameSizeFiles 按路径计数：硬链接两条路径各算一个。"""
    a, b = make_copy_pair(tmp_path, stem="文件", ext=".txt", size=SIZE, seed=3)
    entries = [
        FileEntry(path=str(a), name=a.name, size=SIZE, mtime=0.0, attributes=0),
        FileEntry(path=str(b), name=b.name, size=SIZE, mtime=0.0, attributes=0),
    ]
    assert len(same_size_files(entries)) == 2


# ---------------------------------------------------------------------------
# 各分区
# ---------------------------------------------------------------------------


def test_content_compared_for_confirmed_pair(tmp_path: Path) -> None:
    make_copy_pair(tmp_path, stem="报告", ext=".pdf", size=SIZE, seed=4)
    coverage = _scan(tmp_path)
    assert coverage[CONTENT_COMPARED] == 2
    assert coverage[SHARED] == 0
    _assert_invariant(coverage)


def test_content_compared_includes_different_content(tmp_path: Path) -> None:
    """D1：全量比对完成但内容不同，仍记 contentCompared（不落 unprocessed）。

    构造首尾采样相同、中间不同的文件：采样阶段分不开，进入全量哈希才判不同。
    """
    big = SIZE * 8
    head, tail = b"H" * 4096, b"T" * 4096
    middle = big - 8192
    (tmp_path / "会议纪要.docx").write_bytes(head + b"A" * middle + tail)
    (tmp_path / "会议纪要-终版.docx").write_bytes(head + b"B" * middle + tail)
    coverage = _scan(tmp_path)
    assert coverage[CONTENT_COMPARED] == 2
    assert coverage[UNPROCESSED] == 0
    _assert_invariant(coverage)


def test_name_filtered_out(tmp_path: Path) -> None:
    """同大小、名字无关（img1/img12 不构成包含关系）→ nameFilteredOut。"""
    write_file(tmp_path, "img1.jpg", size=SIZE, seed=5)
    write_file(tmp_path, "img12.jpg", size=SIZE, seed=6)
    coverage = _scan(tmp_path)
    assert coverage[NAME_FILTERED_OUT] == 2
    assert coverage[CONTENT_COMPARED] == 0
    _assert_invariant(coverage)


def test_content_only_has_no_name_filtering(tmp_path: Path) -> None:
    """--content-only：名字无关的同大小文件也进入比对，nameFilteredOut 为 0。"""
    write_file(tmp_path, "img1.jpg", size=SIZE, seed=7)
    write_file(tmp_path, "img12.jpg", size=SIZE, seed=7)  # 同内容
    coverage = _scan(tmp_path, content_only=True)
    assert coverage[NAME_FILTERED_OUT] == 0
    assert coverage[CONTENT_COMPARED] == 2
    _assert_invariant(coverage)


def test_shared_whole_group(tmp_path: Path) -> None:
    """整组同一物理文件 → shared。"""
    from fixture_builder import HardlinkNotSupported

    try:
        make_hardlink_pair(tmp_path, stem="链接", ext=".bin", size=SIZE, seed=8)
    except HardlinkNotSupported as exc:
        pytest.skip(f"无法创建硬链接：{exc}")
    coverage = _scan(tmp_path)
    assert coverage[SHARED] == 2
    assert coverage[CONTENT_COMPARED] == 0
    _assert_invariant(coverage)


def test_shared_mixed_with_standalone(tmp_path: Path) -> None:
    """1 个独立副本 + 2 个互为硬链接 → 硬链接 shared，独立副本 contentCompared。"""
    body = content_bytes(SIZE, seed=9)
    write_file(tmp_path, "报告.bin", data=body)
    linked_a = write_file(tmp_path, "报告-副本.bin", data=body)
    linked_b = tmp_path / "报告-副本2.bin"
    try:
        os.link(linked_a, linked_b)
    except OSError as exc:
        pytest.skip(f"无法创建硬链接：{exc}")
    coverage = _scan(tmp_path)
    assert coverage[SHARED] == 2, coverage
    assert coverage[CONTENT_COMPARED] == 1, coverage
    _assert_invariant(coverage)


def test_shared_hardlink_survives_content_mode_with_other_same_size(tmp_path: Path) -> None:
    """按内容核对时，硬链接簇与同大小不同内容文件同组，仍应报出 shared 组。

    回归：候选组里硬链接簇折叠成一个采样代表；它与另一个同大小文件的采样
    摘要不同，两个采样桶都只剩 1 个代表。若只看「代表文件」的采样桶，这簇
    「这些路径其实是同一个文件」的 shared 组就会丢失。
    """
    from fixture_builder import HardlinkNotSupported

    try:
        make_hardlink_pair(tmp_path, stem="alpha", ext=".bin", size=SIZE, seed=60)
    except HardlinkNotSupported as exc:
        pytest.skip(f"无法创建硬链接：{exc}")
    write_file(tmp_path, "beta.bin", size=SIZE, seed=61)  # 同大小、不同内容、名字无关

    result = run_scan(
        ScanOptions(
            root=str(tmp_path),
            config=Config(),
            min_size=1024,
            sample_size=4096,
            threads=1,
            cache_path=None,
            content_only=True,
        )
    )
    shared = [g for g in result.groups if g.status == "shared"]
    assert len(shared) == 1, [g.status for g in result.groups]
    assert {Path(f.path).name for f in shared[0].files} == {"alpha.bin", "alpha-副本.bin"}
    assert result.coverage is not None
    assert result.coverage[SHARED] == 2, result.coverage
    assert result.coverage[SAMPLE_ONLY] == 1, result.coverage
    _assert_invariant(result.coverage)


def test_shared_hardlink_survives_confirm_branch_when_content_differs(tmp_path: Path) -> None:
    """采样摘要相同→进 _confirm→全量不同时，硬链接簇仍要报 shared 组。

    回归（审查发现）：上一条用例只覆盖「采样摘要不同→采样桶各剩 1 个」的
    分支。若硬链接簇的代表与另一同大小文件的**头尾采样相同**（只是中段不同），
    两者会进 _confirm 走全量哈希；全量不同时 ``len(stable) < 2`` 原本只打
    CONTENT_COMPARED 就 continue，不产任何 record，硬链接簇的 shared 信息
    从 groups 里消失，而 coverage 仍把这 2 条路径记为 shared —— 结果页的
    「硬链接组」显示 0，与覆盖账自相矛盾。
    """
    from fixture_builder import HardlinkNotSupported

    # 文件必须大于 sample_size（4KB），否则首尾采样会覆盖整个文件，无法构造
    # 「采样相同但全量不同」。
    big = SIZE * 8
    try:
        make_hardlink_pair(tmp_path, stem="alpha", ext=".bin", size=big, seed=60)
    except HardlinkNotSupported as exc:
        pytest.skip(f"无法创建硬链接：{exc}")
    # 头尾 4KB 与 alpha 相同、中段不同：采样摘要一致，但全量哈希不同
    original = content_bytes(big, seed=60)
    head, tail = original[:4096], original[-4096:]
    body = b"\x00" * (big - 8192)
    write_file(tmp_path, "beta.bin", data=head + body + tail)

    result = run_scan(
        ScanOptions(
            root=str(tmp_path),
            config=Config(),
            min_size=1024,
            sample_size=4096,
            threads=1,
            cache_path=None,
            content_only=True,
        )
    )
    shared = [g for g in result.groups if g.status == "shared"]
    assert len(shared) == 1, [g.status for g in result.groups]
    assert {Path(f.path).name for f in shared[0].files} == {"alpha.bin", "alpha-副本.bin"}
    assert result.coverage is not None
    assert result.coverage[SHARED] == 2, result.coverage
    assert result.coverage[CONTENT_COMPARED] == 1, result.coverage
    _assert_invariant(result.coverage)


def test_no_hash_overrides_content_only(tmp_path: Path) -> None:
    """--no-hash 必须压过「按内容核对」默认值：名字无关的同大小文件不成组。

    回归（审查发现）：content_only 改为默认 True 后，``--no-hash`` 若仍走
    content_only_groups，会把整卷所有同大小文件塞进一个 suspect 组，与
    ``--no-hash``「只做名字+大小筛选」的语义和 README 描述相悖。
    """
    # 两个名字互不相关、内容不同的同大小文件
    write_file(tmp_path, "alpha.bin", size=SIZE, seed=1)
    write_file(tmp_path, "omega.bin", size=SIZE, seed=2)

    result = run_scan(
        ScanOptions(
            root=str(tmp_path),
            config=Config(),
            min_size=1024,
            sample_size=4096,
            threads=1,
            cache_path=None,
            no_hash=True,
            content_only=True,  # 新默认值：不能盖过 no_hash
        )
    )
    assert result.groups == [], [g.status for g in result.groups]
    assert result.coverage is not None
    assert result.coverage[NAME_FILTERED_OUT] == 2, result.coverage
    assert result.coverage[HASH_SKIPPED] == 0, result.coverage
    _assert_invariant(result.coverage)


def test_hash_skipped_with_no_hash(tmp_path: Path) -> None:
    """--no-hash：进入候选组的文件记 hashSkipped。"""
    make_copy_pair(tmp_path, stem="报告", ext=".pdf", size=SIZE, seed=10)
    coverage = _scan(tmp_path, no_hash=True)
    assert coverage[HASH_SKIPPED] == 2
    assert coverage[CONTENT_COMPARED] == 0
    _assert_invariant(coverage)


def test_sample_only_when_sample_digest_unique(tmp_path: Path) -> None:
    """采样成功但采样摘要唯一（首尾不同、中间不同）→ sampleOnly。"""
    # 构造同大小、名字包含，但首尾采样不同 → 采样摘要唯一
    write_file(tmp_path, "报告.pdf", data=b"A" * SIZE)
    write_file(tmp_path, "报告-副本.pdf", data=b"B" * SIZE)
    coverage = _scan(tmp_path)
    assert coverage[SAMPLE_ONLY] == 2, coverage
    assert coverage[CONTENT_COMPARED] == 0
    _assert_invariant(coverage)


def test_content_compare_failed_on_hash_error(tmp_path: Path, monkeypatch) -> None:
    """全量哈希读取失败 → contentCompareFailed，且不变量仍成立。"""
    import dupfind.verify as verify

    make_copy_pair(tmp_path, stem="报告", ext=".pdf", size=SIZE, seed=11)
    real_full = verify.full_digest
    calls = {"n": 0}

    def flaky_full(path: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("模拟读取失败")
        return real_full(path)

    monkeypatch.setattr(verify, "full_digest", flaky_full)
    coverage = _scan(tmp_path)
    assert coverage[CONTENT_COMPARE_FAILED] == 1, coverage
    assert coverage[CONTENT_COMPARED] == 1, coverage
    _assert_invariant(coverage)


def _partial_scan_after_traversal(root: Path, *, no_hash: bool = False) -> dict[str, int]:
    """模拟「遍历已完成，但扫描被标记为 partial」：隔离 scanner 的 should_stop，
    只让 partial 位生效，从而精确验证遍历期取消的归属。

    真实 CLI Ctrl-C 在遍历期触发 ``KeyboardInterrupt``，scanner 已收集到的文件
    仍留在 ``result.files``；这里用 FakeScanner 复现该状态。
    """
    import dupfind.pipeline as pipeline
    from dupfind.scanner import Scanner as RealScanner

    class PartialScanner:
        def __init__(self, root_, excluder, *, min_size, max_depth=None, on_excluded=None, on_progress=None, should_stop=None):
            self._inner = RealScanner(
                root_, excluder, min_size=min_size, max_depth=max_depth,
                on_excluded=on_excluded, on_progress=on_progress, should_stop=None,
            )

        def scan(self):
            result = self._inner.scan()
            result.stats.partial = True
            return result

    original = pipeline.Scanner
    pipeline.Scanner = PartialScanner
    try:
        options = ScanOptions(
            root=str(root), config=Config(), min_size=1024, sample_size=4096,
            threads=1, cache_path=None, no_hash=no_hash,
        )
        result = run_scan(options)
        assert result.stats.partial is True
        assert result.coverage is not None
        return result.coverage
    finally:
        pipeline.Scanner = original


def test_unprocessed_when_traversal_partial(tmp_path: Path) -> None:
    """遍历期取消（partial）→ 已发现的候选组文件全部 unprocessed。"""
    make_copy_pair(tmp_path, stem="文件", ext=".pdf", size=SIZE, seed=12)
    coverage = _partial_scan_after_traversal(tmp_path)
    assert coverage[COVERAGE_TOTAL_KEY] == 2, coverage
    assert coverage[UNPROCESSED] == 2, coverage
    assert coverage[CONTENT_COMPARED] == 0
    _assert_invariant(coverage)


def test_traversal_partial_wins_over_no_hash(tmp_path: Path) -> None:
    """D3：遍历期取消 + --no-hash → 记 unprocessed（partial 优先），不记 hashSkipped。"""
    make_copy_pair(tmp_path, stem="文件", ext=".pdf", size=SIZE, seed=15)
    coverage = _partial_scan_after_traversal(tmp_path, no_hash=True)
    assert coverage[COVERAGE_TOTAL_KEY] == 2, coverage
    assert coverage[UNPROCESSED] == 2, coverage
    assert coverage[HASH_SKIPPED] == 0, coverage
    _assert_invariant(coverage)


def test_unprocessed_when_cancelled_during_verify(tmp_path: Path) -> None:
    """校验期取消 → 已处理的组照常、未处理的组 unprocessed。

    隔离 scanner 的 should_stop，只让 verifier 在第 2 组前停下。
    """
    import dupfind.pipeline as pipeline
    from dupfind.scanner import Scanner as RealScanner

    make_copy_pair(tmp_path, stem="文件", ext=".pdf", size=SIZE, seed=13)
    make_copy_pair(tmp_path, stem="资料", ext=".pdf", size=SIZE + 1, seed=14)
    calls = {"n": 0}

    def stop_after_first() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    class TraversalScanner:
        def __init__(self, root_, excluder, *, min_size, max_depth=None, on_excluded=None, on_progress=None, should_stop=None):
            self._inner = RealScanner(
                root_, excluder, min_size=min_size, max_depth=max_depth,
                on_excluded=on_excluded, on_progress=on_progress, should_stop=None,
            )

        def scan(self):
            return self._inner.scan()

    original = pipeline.Scanner
    pipeline.Scanner = TraversalScanner
    try:
        options = ScanOptions(
            root=str(tmp_path), config=Config(), min_size=1024, sample_size=4096,
            threads=1, cache_path=None, should_stop=stop_after_first,
        )
        result = run_scan(options)
    finally:
        pipeline.Scanner = original
    coverage = result.coverage
    assert coverage is not None
    _assert_invariant(coverage)
    # 第 1 组（2 个文件）已处理 → contentCompared；第 2 组未处理 → unprocessed
    assert coverage[CONTENT_COMPARED] == 2, coverage
    assert coverage[UNPROCESSED] == 2, coverage


# ---------------------------------------------------------------------------
# 不变量与装配
# ---------------------------------------------------------------------------


def test_compute_coverage_remainder_goes_to_unprocessed(tmp_path: Path) -> None:
    """进了候选组但没打标签的文件由余数兜底为 unprocessed。"""
    a = FileEntry(path="D:/x/a.bin", name="a.bin", size=100, mtime=0.0, attributes=0)
    b = FileEntry(path="D:/x/b.bin", name="b.bin", size=100, mtime=0.0, attributes=0)
    coverage = compute_coverage([a, b], candidates=[[a, b]], outcomes={})
    assert coverage[UNPROCESSED] == 2
    assert coverage[COVERAGE_TOTAL_KEY] == 2


def test_compute_coverage_rejects_unknown_partition(tmp_path: Path) -> None:
    """未知分区名必须报错，不能悄悄计入某个桶。"""
    from dupfind.contracts import ContractError

    a = FileEntry(path="D:/x/a.bin", name="a.bin", size=100, mtime=0.0, attributes=0)
    b = FileEntry(path="D:/x/b.bin", name="b.bin", size=100, mtime=0.0, attributes=0)
    with pytest.raises(ContractError):
        compute_coverage([a, b], candidates=[[a, b]], outcomes={id(a): "bogus", id(b): SHARED})


def test_every_same_size_file_lands_exactly_once(tmp_path: Path) -> None:
    """性质型：多种组合下，每文件恰一个分区，且七项和 == sameSizeFiles。"""
    # 一个包含多种情形的目录：同内容对、不同内容对、名字无关对、独一份
    make_copy_pair(tmp_path, stem="甲", ext=".pdf", size=SIZE, seed=20)
    make_same_size_different_content_pair(tmp_path, stem="乙", ext=".docx", size=SIZE + 1, seed_a=21, seed_b=22)
    write_file(tmp_path, "img1.jpg", size=SIZE + 2, seed=23)
    write_file(tmp_path, "img12.jpg", size=SIZE + 2, seed=24)
    write_file(tmp_path, "solo.bin", size=SIZE + 3, seed=25)
    coverage = _scan(tmp_path)
    _assert_invariant(coverage)
    # 独一份大小的 solo.bin 不计入
    assert coverage[COVERAGE_TOTAL_KEY] == 6


# ---------------------------------------------------------------------------
# 报告落盘与兼容
# ---------------------------------------------------------------------------


def test_report_writes_and_reloads_coverage(tmp_path: Path) -> None:
    make_copy_pair(tmp_path, stem="报告", ext=".pdf", size=SIZE, seed=30)
    result = run_scan(
        ScanOptions(root=str(tmp_path), config=Config(), min_size=1024, sample_size=4096, threads=1)
    )
    payload = build_report(result.stats, result.groups)
    assert payload["scan"]["coverage"][COVERAGE_TOTAL_KEY] == 2
    path = tmp_path / "report.json"
    import json

    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    document = load_report(path)
    assert document.coverage is not None
    assert document.coverage[COVERAGE_TOTAL_KEY] == 2


def test_build_report_rejects_bad_coverage(tmp_path: Path) -> None:
    """写入端自检：七项和 != total 时抛 ReportError，不写出坏报告。"""
    from datetime import datetime

    from dupfind.models import ScanStats

    stats = ScanStats(root=str(tmp_path), started_at=datetime.now().astimezone())
    stats.coverage = {name: 0 for name in COVERAGE_PARTITIONS}
    stats.coverage[COVERAGE_TOTAL_KEY] = 5  # 七项和为 0，与 5 不符
    with pytest.raises(ReportError):
        build_report(stats, [])


def test_old_report_without_coverage(tmp_path: Path) -> None:
    """旧报告没有 scan.coverage → document.coverage is None，绝不补 0。"""
    import json

    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
        },
        "groups": [],
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    document = load_report(path)
    assert document.coverage is None


def test_load_report_rejects_invalid_coverage(tmp_path: Path) -> None:
    """scan.coverage 七项和与 total 不符 → load_report 抛 ReportError。"""
    import json

    bad = {name: 0 for name in COVERAGE_PARTITIONS}
    bad[COVERAGE_TOTAL_KEY] = 3
    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
            "coverage": bad,
        },
        "groups": [],
    }
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ReportError):
        load_report(path)


def test_load_report_rejects_null_coverage(tmp_path: Path) -> None:
    """显式 "coverage": null 是非法形状，不能当成「旧报告没有覆盖记录」。"""
    import json

    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
            "coverage": None,
        },
        "groups": [],
    }
    path = tmp_path / "null.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ReportError):
        load_report(path)


def test_load_report_tolerates_unknown_coverage_keys(tmp_path: Path) -> None:
    """coverage 内的未知键按报告 v1 规则容忍并忽略，不参与七分区求和。"""
    import json

    counts = {name: 0 for name in COVERAGE_PARTITIONS}
    counts[COVERAGE_TOTAL_KEY] = 0
    counts["futureMetadata"] = {"nested": True}
    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
            "coverage": counts,
        },
        "groups": [],
    }
    path = tmp_path / "unknown.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    document = load_report(path)
    assert document.coverage is not None
    assert "futureMetadata" not in document.coverage
    assert document.coverage[COVERAGE_TOTAL_KEY] == 0


def test_cli_scan_maps_coverage_error_to_report_exit_code(tmp_path: Path, monkeypatch) -> None:
    """CLI scan 遇到 build_report 的 ReportError 应退出码 3，而不是 traceback + 1。"""
    from typer.testing import CliRunner

    import dupfind.cli as cli_module
    from harness import isolation_flags

    make_copy_pair(tmp_path, stem="文件", ext=".pdf", size=SIZE, seed=40)
    out = tmp_path / "report.json"

    def boom(stats, groups, **kwargs):
        raise ReportError("模拟覆盖账自检失败")

    monkeypatch.setattr(cli_module, "build_report", boom)
    runner = CliRunner()
    result = runner.invoke(
        cli_module.app,
        ["scan", str(tmp_path), "--out", str(out), *isolation_flags(tmp_path)],
    )
    assert result.exit_code == 3, (result.exit_code, result.stdout, result.exception)
