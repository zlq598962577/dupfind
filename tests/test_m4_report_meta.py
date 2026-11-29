"""M4-B1/B2：逐簇元信息、逐组推荐 keeper 与结果视图字段。

这些是「预览 = 执行 = 卡片」三方同源的护栏：卡片上的推荐保留与可释放量
必须与 ``plan_group`` / ``build_plan`` 的执行结果一致，否则用户会看到
「说保留 A、实际移走 A」或「卡片说 24MB、预览说 12MB」。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from dupfind.protection import ProtectionPolicy
from dupfind.report import ReportDocument, ReportFile, ReportGroup
from dupfind.report_filter import clusters_with_meta

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096
MTIME = 1_700_000_000.0


def _file(path: str, *, file_id: str | None, size_on_disk: int | None = SIZE, mtime: float = MTIME):
    return ReportFile(
        path=path,
        size_on_disk=size_on_disk,
        normalized_name=os.path.basename(path),
        mtime=mtime,
        file_id=file_id,
        shared=False,
        unstable=False,
    )


def _group(files, *, group_id: int = 1, size: int = SIZE) -> ReportGroup:
    return ReportGroup(id=group_id, status="confirmed", size=size, savings_bytes=size, files=files)


def _document(tmp_path: Path, groups) -> ReportDocument:
    return ReportDocument(
        version=1,
        path=tmp_path / "report.json",
        root=str(tmp_path),
        partial=False,
        groups=groups,
        raw_scan={"root": str(tmp_path)},
    )


# ---------------------------------------------------------------------------
# clusters_with_meta
# ---------------------------------------------------------------------------


def test_meta_marks_protected_and_in_trash_clusters(tmp_path):
    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    trash = str(tmp_path / "trash")
    trashed = str(Path(trash) / "C" / "data" / "cache.dat")
    user = str(tmp_path / "downloads" / "cache.dat")
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group(
        [
            _file(appdata, file_id="0x1"),
            _file(trashed, file_id="0x2"),
            _file(user, file_id="0x3"),
        ]
    )
    meta = clusters_with_meta(group, policy=policy, trash=trash)
    by_key = {cluster.key: cluster for cluster in meta.clusters}
    assert by_key["0x1"].protected is not None and not by_key["0x1"].movable
    assert by_key["0x2"].in_trash and not by_key["0x2"].movable
    assert by_key["0x3"].movable
    assert meta.actionable is True
    # 组内有受保护簇时，resolver 强制保留它（改选普通簇会被拒绝），
    # 因此推荐 keeper 就是受保护簇，可释放量也只对它有定义。
    assert meta.recommended_keep == appdata
    assert set(meta.freed_by_keeper) == {appdata}
    assert meta.freed_by_keeper[appdata] == SIZE * 2, "保留受保护簇时另外两簇都移走"
    # 普通簇可移走，但有受保护簇时不能选作 keeper（选了会把程序数据移走）
    assert by_key["0x3"].movable is True
    assert by_key["0x3"].can_keep is False
    assert by_key["0x1"].can_keep is True


def test_meta_freed_by_keeper_matches_plan(tmp_path):
    """卡片上每个 keeper 的可释放量必须与 build_plan 的实际 freed 一致。"""
    from dupfind.apply import ApplyOptions, build_plan

    files = [_file(str(tmp_path / name), file_id=f"0x{index}") for index, name in enumerate(("a.bin", "b.bin", "c.bin"))]
    group = _group(files)
    document = _document(tmp_path, [group])
    options = ApplyOptions(trash_dir=str(tmp_path / "trash"), keep_mode="shortest", dry_run=True)
    plan = build_plan(document, options)
    planned = plan.groups[0]
    meta = clusters_with_meta(group)
    keeper = os.path.basename(planned.keep[0].path)
    actual_keeper_path = next(path for path in meta.freed_by_keeper if path.endswith(keeper))
    assert meta.freed_by_keeper[actual_keeper_path] == planned.freed_bytes


def test_meta_reports_block_reason_for_single_cluster(tmp_path):
    link_a = _file(str(tmp_path / "a.bin"), file_id="0x1")
    link_b = _file(str(tmp_path / "b.bin"), file_id="0x1")
    meta = clusters_with_meta(_group([link_a, link_b]))
    assert meta.actionable is False
    assert meta.block_reason and "硬链接" in meta.block_reason
    assert meta.recommended_keep is None


def test_meta_respects_ignore_list(tmp_path):
    from dupfind.ignore import IgnoreList

    kept = _file(str(tmp_path / "a.bin"), file_id="0x1")
    ignored = _file(str(tmp_path / "ignored" / "b.bin"), file_id="0x2")
    ignore = IgnoreList(tmp_path / "ignore.json", [str(tmp_path / "ignored")])
    meta = clusters_with_meta(_group([kept, ignored]), ignore=ignore)
    by_key = {cluster.key: cluster for cluster in meta.clusters}
    assert by_key["0x2"].ignored and not by_key["0x2"].movable


# ---------------------------------------------------------------------------
# report_view 视图字段
# ---------------------------------------------------------------------------


def test_view_exposes_clusters_and_recommended_keep(tmp_path):
    from dupfind.web.report_view import build_view

    files = [_file(str(tmp_path / name), file_id=f"0x{index}") for index, name in enumerate(("报告.pdf", "报告 - 副本.pdf", "报告 - 副本(2).pdf"))]
    document = _document(tmp_path, [_group(files)])
    view = build_view(document)
    group = view["groups"][0]
    assert group["actionable"] is True
    assert group["blockReason"] is None
    assert group["recommendedKeep"].endswith("报告.pdf")
    assert len(group["clusters"]) == 3
    assert set(group["freedByKeeper"]) == {
        str(tmp_path / "报告.pdf"),
        str(tmp_path / "报告 - 副本.pdf"),
        str(tmp_path / "报告 - 副本(2).pdf"),
    }


def test_view_clusters_shape_matches_frontend(tmp_path):
    """``clusters`` 必须是「文件对象数组的数组」——前端组卡直接按簇渲染。"""
    from dupfind.web.report_view import build_view

    files = [_file(str(tmp_path / name), file_id=f"0x{index}") for index, name in enumerate(("a.bin", "b.bin"))]
    view = build_view(_document(tmp_path, [_group(files)]))
    group = view["groups"][0]
    assert isinstance(group["clusters"], list)
    assert len(group["clusters"]) == 2
    for cluster in group["clusters"]:
        assert isinstance(cluster, list) and cluster
        assert {"path", "size", "sizeOnDisk", "mtime", "category"} <= set(cluster[0])
    # 元信息平行放在 clusterMeta，带 canKeep / freedIfKept
    assert {row["key"] for row in group["clusterMeta"]} == {"0x0", "0x1"}
    assert all("canKeep" in row and "freedIfKept" in row for row in group["clusterMeta"])


def test_view_summary_savings_matches_freed_by_keeper(tmp_path):
    """概览的 savingsBytes 与推荐 keeper 的 freedByKeeper 必须是同一个数。"""
    from dupfind.web.report_view import build_view

    files = [_file(str(tmp_path / name), file_id=f"0x{index}") for index, name in enumerate(("a.bin", "b.bin", "c.bin"))]
    document = _document(tmp_path, [_group(files)])
    view = build_view(document)
    group = view["groups"][0]
    assert view["summary"]["savingsBytes"] == group["freedByKeeper"][group["recommendedKeep"]]


def test_view_marks_unactionable_group_with_block_reason(tmp_path):
    from dupfind.web.report_view import build_view

    appdata_a = r"C:\Users\me\AppData\Local\a\x.dat"
    appdata_b = r"C:\Users\me\AppData\Local\b\x.dat"
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group([_file(appdata_a, file_id="0x1"), _file(appdata_b, file_id="0x2")])
    view = build_view(_document(tmp_path, [group]), policy=policy)
    payload = view["groups"][0]
    assert payload["actionable"] is False
    assert payload["blockReason"]
    assert payload["movableClusters"] == 0


def test_view_exposes_fingerprint_and_freshness(tmp_path):
    """M4-B2：结果视图要带报告指纹与 24h 时效（由 server 注入 snapshot）。"""
    from report_fixtures import write_file, write_report

    root = tmp_path / "data"
    root.mkdir()
    write_file(root / "a.bin")
    write_file(root / "a - 副本.bin")
    report = write_report(tmp_path, [[root / "a.bin", root / "a - 副本.bin"]])

    from dupfind.web.report_snapshot import capabilities_for, snapshot_report
    from dupfind.report import load_report
    from dupfind.web.report_view import build_view

    document = load_report(report)
    snapshot = snapshot_report(report, scan_started_at=document.raw_scan.get("startedAt"))
    view = build_view(document)
    view["snapshot"] = {
        **snapshot.to_dict(),
        "capabilities": capabilities_for(snapshot, partial=False),
    }
    assert view["snapshot"]["fingerprint"]["kind"] == "report_fingerprint"
    assert view["snapshot"]["freshness"] == "fresh"
    assert view["snapshot"]["capabilities"]["canApply"] is True


def test_can_keep_excludes_ordinary_clusters_when_protected_present(tmp_path):
    """有受保护簇时，普通簇 canKeep=False —— 前端据此禁用单选。"""
    from dupfind.web.report_view import build_view

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    user_copy = r"D:\downloads\cache.dat"
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group([_file(appdata, file_id="0x1"), _file(user_copy, file_id="0x2")])
    view = build_view(_document(tmp_path, [group]), policy=policy)
    meta = {row["key"]: row for row in view["groups"][0]["clusterMeta"]}
    assert meta["0x1"]["canKeep"] is True
    assert meta["0x2"]["canKeep"] is False
    assert meta["0x2"]["movable"] is True, "可移走但不能选作保留项"
    assert view["groups"][0]["recommendedKeep"] == appdata


def test_unstable_file_is_not_swallowed_by_clusters(tmp_path):
    """不稳定文件不进物理簇，但前端按 clusters 渲染，必须仍能看到它。"""
    from dupfind.web.report_view import build_view

    stable_a = _file(str(tmp_path / "a.bin"), file_id="0x1")
    stable_b = _file(str(tmp_path / "b.bin"), file_id="0x2")
    unstable = ReportFile(
        path=str(tmp_path / "c.bin"),
        size_on_disk=SIZE,
        normalized_name="c",
        mtime=MTIME,
        file_id="0x3",
        shared=False,
        unstable=True,
    )
    group = ReportGroup(id=1, status="confirmed", size=SIZE, savings_bytes=SIZE, files=[stable_a, stable_b, unstable])
    gp = build_view(_document(tmp_path, [group]))["groups"][0]
    rendered = [path for cluster in gp["clusters"] for path in (item["path"] for item in cluster)]
    assert str(tmp_path / "c.bin") in rendered
    meta = next(row for row in gp["clusterMeta"] if row["paths"] == [str(tmp_path / "c.bin")])
    assert meta["unstable"] is True
    assert meta["movable"] is False and meta["canKeep"] is False
    assert gp["actionable"] is True, "不稳定文件不阻止组内其余可处置簇"


def test_view_matches_plan_when_hardlink_cluster_touches_ignore(tmp_path):
    """硬链接簇有一条链在忽略目录里 → 整簇不可处置，视图必须与 build_plan 一致。

    忽略是整簇语义（数据仍由忽略目录里的链持有）。原来视图按可见文件重算
    簇，会把这组标成可清理，而预览会跳过它 —— 「卡片说能清、点下去说没有」。
    """
    from dupfind.apply import ApplyOptions, build_plan
    from dupfind.ignore import IgnoreList
    from dupfind.web.report_view import build_view

    ignored_link = _file(r"D:\data\ignored\x.bin", file_id="0x1")
    kept_link = _file(r"D:\data\keep\x.bin", file_id="0x1")
    other = _file(r"D:\data\c.bin", file_id="0x2")
    group = _group([ignored_link, kept_link, other])
    document = _document(tmp_path, [group])
    ignore = IgnoreList(tmp_path / "ignore.json", [r"D:\data\ignored"])

    view = build_view(document, ignore=ignore)
    plan = build_plan(document, ApplyOptions(trash_dir=str(tmp_path / "trash"), keep_mode="shortest", ignore=ignore))

    view_groups = {item["id"]: item for item in view["groups"]}
    assert plan.group_count == 0
    assert plan.skipped == [(1, "组内文件位于忽略目录")]
    # 视图要么不展示这组，要么明确标成不可处置，不能声称可清理
    if 1 in view_groups:
        assert view_groups[1]["actionable"] is False
        assert view_groups[1]["blockReason"]
