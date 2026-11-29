"""M3-S2：inspect_trash 统一枚举、逻辑批次与隔离区指纹。

核心不变量：
* 枚举是**文件系统口径**：未登记文件、manifest 已删的文件同样计入；
* 批次是**逻辑批次**：快照 + journal 合并为一行，journal-only 也算一批；
* 指纹必须对完整枚举计算，截断时 ``truncated=true`` 且不能用于还原；
* marker 缺失/损坏 → 不生成指纹（``trash_invalid`` 语义）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096


def _write_manifest(trash: Path, actions: list[dict], *, name: str = "manifest-20260101-000000.json") -> Path:
    trash.mkdir(parents=True, exist_ok=True)
    path = trash / name
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "createdAt": "2026-01-01T00:00:00+08:00",
                "report": "report.json",
                "trash": str(trash),
                "actions": actions,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _make_trash(tmp_path: Path) -> tuple[Path, list[Path]]:
    from dupfind.trash import TrashManager

    trash = tmp_path / "trash"
    TrashManager(str(trash)).ensure()  # 写 marker
    payloads = []
    for index in range(3):
        path = trash / "C" / "data" / f"a{index}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * SIZE)
        payloads.append(path)
    _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": rf"C:\data\a{index}.bin",
                "dst": str(path),
                "size": SIZE,
                "status": "completed",
            }
            for index, path in enumerate(payloads)
        ],
    )
    return trash, payloads


# ---------------------------------------------------------------------------
# inspect_trash
# ---------------------------------------------------------------------------


def test_inspect_counts_unregistered_files(tmp_path):
    """未登记文件也会被 empty 删除，必须计入枚举与指纹，不能只按 manifest 汇总。"""
    from dupfind.restore import inspect_trash

    trash, payloads = _make_trash(tmp_path)
    orphan = trash / "C" / "data" / "orphan.bin"
    orphan.write_bytes(b"y" * SIZE)

    inspection = inspect_trash(trash)
    assert inspection.files == 4
    assert orphan in inspection.payload
    assert inspection.manifest_count == 1
    assert inspection.truncated is False
    assert inspection.skipped_links == 0


def test_inspect_truncates_and_flags(tmp_path):
    from dupfind.restore import inspect_trash

    trash, _ = _make_trash(tmp_path)
    inspection = inspect_trash(trash, max_files=2)
    assert inspection.truncated is True
    assert inspection.files == 2


def test_inspect_refuses_non_trash_directory(tmp_path):
    from dupfind.restore import RestoreError, inspect_trash

    innocent = tmp_path / "照片"
    innocent.mkdir()
    (innocent / "a.jpg").write_bytes(b"JPEG")
    with pytest.raises(RestoreError, match="看起来不是隔离区"):
        inspect_trash(innocent)


def test_inspect_rejects_fake_manifest_directory(tmp_path):
    """根下恰好有个 manifest-*.json 不等于隔离区：假记录没有 trash 字段。"""
    from dupfind.restore import RestoreError, inspect_trash

    innocent = tmp_path / "照片"
    innocent.mkdir()
    (innocent / "a.jpg").write_bytes(b"JPEG")
    (innocent / "manifest-20260101-000000.json").write_text(
        json.dumps({"version": 1, "actions": []}), encoding="utf-8"
    )
    with pytest.raises(RestoreError, match="没有一份是有效的 dupfind 隔离区记录"):
        inspect_trash(innocent)


# ---------------------------------------------------------------------------
# 逻辑批次
# ---------------------------------------------------------------------------


def test_batches_merge_snapshot_and_journal(tmp_path):
    """快照 + journal 是同一批：必须合并成一行，size 为两者之和。"""
    from dupfind.restore import inspect_trash

    trash, _ = _make_trash(tmp_path)
    snapshot = next(trash.glob("manifest-*.json"))
    journal = Path(str(snapshot) + ".journal")
    journal.write_text('{"groupId": 9, "src": "C:\\\\x", "dst": "C:\\\\y"}\n', encoding="utf-8")

    inspection = inspect_trash(trash)
    assert inspection.manifest_count == 1, "同一批的快照与 journal 不能算两批"
    batch = inspection.batches[0]
    assert batch.size == snapshot.stat().st_size + journal.stat().st_size
    assert batch.mtime_ns == max(snapshot.stat().st_mtime_ns, journal.stat().st_mtime_ns)
    assert batch.journal_only is False


def test_journal_only_batch_is_counted(tmp_path):
    """崩溃后只剩 journal：批次仍要出现，否则用户看不到也还原不了。"""
    from dupfind.restore import inspect_trash

    trash, _ = _make_trash(tmp_path)
    snapshot = next(trash.glob("manifest-*.json"))
    journal = Path(str(snapshot) + ".journal")
    journal.write_text('{"groupId": 1, "src": "C:\\\\x", "dst": "C:\\\\y"}\n', encoding="utf-8")
    snapshot.unlink()

    inspection = inspect_trash(trash)
    assert inspection.manifest_count == 1
    assert inspection.batches[0].journal_only is True


def test_batches_are_sorted_by_mtime(tmp_path):
    from dupfind.restore import inspect_trash

    trash, _ = _make_trash(tmp_path)
    older = _write_manifest(trash, [], name="manifest-20250101-000000.json")
    os.utime(older, (1_600_000_000, 1_600_000_000))

    inspection = inspect_trash(trash)
    mtimes = [batch.mtime_ns for batch in inspection.batches]
    assert mtimes == sorted(mtimes)
    assert inspection.batches[0].path.endswith("manifest-20250101-000000.json")


# ---------------------------------------------------------------------------
# 指纹
# ---------------------------------------------------------------------------


def test_fingerprint_matches_contract_fields(tmp_path):
    from dupfind.contracts import TrashFingerprint
    from dupfind.restore import inspect_trash, trash_fingerprint

    trash, payloads = _make_trash(tmp_path)
    inspection = inspect_trash(trash)
    fingerprint = trash_fingerprint(inspection)

    assert isinstance(fingerprint, TrashFingerprint)
    assert fingerprint.file_count == 3
    assert fingerprint.manifest_count == 1
    assert fingerprint.truncated is False
    assert fingerprint.bytes == inspection.allocated_bytes
    # 往返序列化必须一致（digest 覆盖全部字段）
    assert TrashFingerprint.from_dict(fingerprint.to_dict()).same_as(fingerprint)
    assert fingerprint.same_identity(fingerprint)


def test_fingerprint_changes_when_payload_changes(tmp_path):
    from dupfind.restore import inspect_trash, trash_fingerprint

    trash, _ = _make_trash(tmp_path)
    first = trash_fingerprint(inspect_trash(trash))
    (trash / "C" / "data" / "a0.bin").write_bytes(b"z" * SIZE)
    second = trash_fingerprint(inspect_trash(trash))
    assert first.payload_sha256 != second.payload_sha256
    assert not first.same_as(second)


def test_fingerprint_changes_when_marker_changes(tmp_path):
    """marker 摘要对原始字节计算：改一个字段就必须变化。"""
    from dupfind.restore import inspect_trash, trash_fingerprint

    trash, _ = _make_trash(tmp_path)
    first = trash_fingerprint(inspect_trash(trash))
    marker = trash / ".dupfind-trash.json"
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["createdAt"] = "2030-01-01T00:00:00+08:00"
    marker.write_text(json.dumps(data), encoding="utf-8")
    second = trash_fingerprint(inspect_trash(trash))
    assert first.marker_sha256 != second.marker_sha256
    assert not first.same_identity(second)


def test_fingerprint_requires_marker(tmp_path):
    """无 marker 的旧隔离区必须先 CLI --adopt，Web 不能替它「祝福」。"""
    from dupfind.restore import RestoreError, inspect_trash, trash_fingerprint

    trash, _ = _make_trash(tmp_path)
    (trash / ".dupfind-trash.json").unlink()
    inspection = inspect_trash(trash)
    with pytest.raises(RestoreError, match="--adopt"):
        trash_fingerprint(inspection)


def test_truncated_fingerprint_cannot_be_restored(tmp_path):
    """截断枚举的指纹不能签发还原令牌：未枚举到的文件也可能被清空。"""
    from dupfind.contracts import ContractError
    from dupfind.restore import inspect_trash, trash_fingerprint

    trash, _ = _make_trash(tmp_path)
    fingerprint = trash_fingerprint(inspect_trash(trash, max_files=1))
    assert fingerprint.truncated is True
    assert not fingerprint.same_as(fingerprint)
    assert fingerprint.to_dict()["truncated"] is True
    # RestoreToken 的构造会拒绝 truncated 指纹
    from dupfind.contracts import ReportFingerprint

    report = ReportFingerprint(
        path=r"C:\reports\r.json", size=1, mtime_ns=1, scan_started_at=None
    )
    with pytest.raises(ContractError):
        from dupfind.contracts import RestoreToken

        RestoreToken.create(
            report=report,
            trash=fingerprint,
            manifest_signature="0" * 64,
            on_conflict="skip",
            effective_group_ids=[1],
            preview_digest="1" * 64,
            issued_at="2026-11-29T10:00:00+08:00",
        )


def test_empty_uses_inspection_and_reports_batches(tmp_path):
    """run_empty 与 inspect 同源：预览数字 == 实际处理集合。"""
    from dupfind.restore import EmptyOptions, EmptyStats, run_empty

    trash, payloads = _make_trash(tmp_path)
    orphan = trash / "C" / "data" / "orphan.bin"
    orphan.write_bytes(b"y" * SIZE)

    stats = EmptyStats()
    assert run_empty(str(trash), EmptyOptions(dry_run=True), stats=stats) == 0
    assert stats.scanned_files == 4
    assert stats.kept_manifests == 1

    stats = EmptyStats()
    assert run_empty(str(trash), EmptyOptions(dry_run=False), stats=stats) == 0
    assert stats.removed_files == 4
    assert not orphan.exists()
    assert next(trash.glob("manifest-*.json")).is_file()


def test_empty_refuses_truncated_trash(tmp_path, monkeypatch):
    """截断的隔离区不能清空：用户看到的数字小于实际会被删除的文件。"""
    import dupfind.restore as restore_module

    trash, _ = _make_trash(tmp_path)
    monkeypatch.setattr(restore_module, "MAX_INSPECT_FILES", 1)
    with pytest.raises(restore_module.RestoreError, match="无法安全清空"):
        restore_module.run_empty(str(trash), restore_module.EmptyOptions(dry_run=True))
    assert all(path.is_file() for path in trash.rglob("*.bin"))
