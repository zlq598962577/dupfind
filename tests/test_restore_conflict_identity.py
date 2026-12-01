"""还原校验：``.dupfind-N`` 冲突后缀必须与 manifest 记录的处置序号一致。

README 已知限制「冲突后缀可被认领」的回归用例。旧逻辑只校验 dst 的镜像
形状，``.dupfind-`` 后的数字任意；隔离区里预先存在的 ``a.dupfind-1.txt``
就能被一份 dst 指向它的 manifest 认领。新格式在动作里记录 ``dstBase``
（不带后缀的镜像目标）与 ``conflictIndex``，还原时按记录精确重建 dst。

兼容：完全没有这两个字段的旧 manifest 仍走形状校验，不因格式升级而无法还原。
"""

from __future__ import annotations

import json
import ntpath
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_builder import DEFAULT_SIZE, content_bytes  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = DEFAULT_SIZE


def _mirror_base(source: Path, trash: Path) -> Path:
    """apply 的镜像布局：``<trash>\\<盘符>\\<src 相对盘符的路径>``（无冲突后缀）。"""
    drive, rest = ntpath.splitdrive(str(source))
    return trash / drive[0].upper() / rest.lstrip("\\")


def _conflict_name(base: Path, index: int) -> Path:
    return base.with_name(f"{base.stem}.dupfind-{index}{base.suffix}")


def _write_manifest(
    trash: Path,
    actions: list[dict],
    *,
    report: str = "",
    name: str = "manifest-20260101-000000.json",
) -> Path:
    """按 apply 产出的格式写一份 manifest 快照。"""
    trash.mkdir(parents=True, exist_ok=True)
    path = trash / name
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "createdAt": "2026-01-01T00:00:00+08:00",
                "report": report,
                "trash": str(trash),
                "actions": actions,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _prepared_conflict(
    tmp_path: Path, *, occupied: int
) -> tuple[Path, Path, Path, Path]:
    """构造一次**真实**处置：base 与前 ``occupied`` 个冲突名已被占用。

    返回 ``(manifest 路径, 源路径, base, 实际落点)``。
    """
    from dupfind.trash import Manifest, TrashManager

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(content_bytes(SIZE, seed=90))

    base = _mirror_base(source, trash)
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_bytes(b"occupied-base")
    for index in range(1, occupied + 1):
        _conflict_name(base, index).write_bytes(f"occupied-{index}".encode())

    manager = TrashManager(str(trash))
    plan = manager.plan_target(str(source))
    assert plan.conflict_index == occupied + 1, "构造前提不成立：冲突序号不对"
    landed = Path(plan.path)
    os.replace(source, landed)

    manifest = Manifest(str(trash), "")
    manifest.add(
        group_id=1,
        source=str(source),
        target=str(landed),
        size=SIZE,
        status="completed",
        dst_base=plan.base,
        conflict_index=plan.conflict_index,
    )
    manifest.close()
    return Path(manifest.path), source, base, landed


def _rewrite(manifest: Path, mutate) -> None:
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    mutate(payload["actions"][0])
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 记录侧：target 规划与 manifest 写入
# ---------------------------------------------------------------------------


def test_plan_target_reports_base_and_conflict_index(tmp_path):
    """``plan_target`` 必须给出无后缀 base 与本次冲突序号。"""
    from dupfind.trash import TrashManager

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x")
    base = _mirror_base(source, trash)

    first = TrashManager(str(trash)).plan_target(str(source))
    assert first.conflict_index == 0, "无冲突时序号应为 0"
    assert Path(first.path) == base
    assert Path(first.base) == base

    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_bytes(b"taken")
    second = TrashManager(str(trash)).plan_target(str(source))
    assert second.conflict_index == 1
    assert Path(second.path) == _conflict_name(base, 1)
    assert Path(second.base) == base, "base 必须保持无后缀"


def test_manifest_records_dst_base_and_conflict_index(tmp_path):
    """``Manifest.add`` 在给出参数时把两个字段写进 journal 与快照。"""
    from dupfind.trash import Manifest

    trash = tmp_path / "trash"
    trash.mkdir()
    manifest = Manifest(str(trash), "")
    manifest.add(
        group_id=1,
        source=r"D:\data\a.txt",
        target=r"D:\t\a.dupfind-2.txt",
        size=1,
        dst_base=r"D:\t\a.txt",
        conflict_index=2,
    )
    manifest.add(group_id=2, source=r"D:\data\b.txt", target=r"D:\t\b.txt", size=1)

    journal = Path(manifest.journal_path)
    lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_group = {line["groupId"]: line for line in lines}
    assert by_group[1]["dstBase"] == r"D:\t\a.txt"
    assert by_group[1]["conflictIndex"] == 2
    assert "dstBase" not in by_group[2] and "conflictIndex" not in by_group[2]

    manifest.close()
    snapshot = json.loads(Path(manifest.path).read_text(encoding="utf-8"))
    rows = {row["groupId"]: row for row in snapshot["actions"]}
    assert rows[1]["dstBase"] == r"D:\t\a.txt"
    assert rows[1]["conflictIndex"] == 2
    assert "dstBase" not in rows[2] and "conflictIndex" not in rows[2]


# ---------------------------------------------------------------------------
# 还原侧：精确比较
# ---------------------------------------------------------------------------


def test_restore_roundtrips_recorded_conflict(tmp_path):
    """真实处置产生的 ``a.dupfind-1.txt`` 仍能按记录正确还原。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    manifest, source, _base, landed = _prepared_conflict(tmp_path, occupied=1)
    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 0, "真实冲突批次被拒绝还原"
    assert stats.restored == 1
    assert source.is_file()
    assert not landed.exists()


def test_restore_rejects_dst_not_matching_recorded_index(tmp_path):
    """记录序号为 2、dst 却指向预先存在的 ``a.dupfind-1.txt``：必须拒绝。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    manifest, source, base, landed = _prepared_conflict(tmp_path, occupied=1)
    fake = _conflict_name(base, 1)
    assert fake.is_file() and landed.is_file(), "构造前提：预置文件与真实落点都在"

    _rewrite(manifest, lambda action: action.__setitem__("dst", str(fake)))

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 2, "序号不一致的 dst 被当成可还原"
    assert stats.failed == 1
    assert not source.exists(), "被拒绝的动作不能把预置文件搬回原处"
    assert fake.is_file() and landed.is_file()


def test_restore_rejects_suffix_when_recorded_index_zero(tmp_path):
    """记录为无冲突（序号 0），dst 却带 ``.dupfind-1`` 后缀：必须拒绝。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=92))
    base = _mirror_base(source, trash)
    fake = _conflict_name(base, 1)
    fake.parent.mkdir(parents=True, exist_ok=True)
    fake.write_bytes(content_bytes(SIZE, seed=93))
    source.unlink()  # 模拟已处置：源文件已移入隔离区（这里放的是伪造落点）
    manifest = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(source),
                "dst": str(fake),
                "size": SIZE,
                "status": "completed",
                "dstBase": str(base),
                "conflictIndex": 0,
            }
        ],
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 2
    assert stats.failed == 1
    assert not source.exists() and fake.is_file()


def test_restore_rejects_dst_base_outside_mirror(tmp_path):
    """dstBase 本身必须精确等于 src 的镜像路径，不能指向别处。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    manifest, source, _base, landed = _prepared_conflict(tmp_path, occupied=0)
    elsewhere = tmp_path / "elsewhere" / "a.txt"
    _rewrite(manifest, lambda action: action.__setitem__("dstBase", str(elsewhere)))

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 2
    assert stats.failed == 1
    assert landed.is_file() and not source.exists()


def test_restore_rejects_incomplete_conflict_record(tmp_path):
    """只写了 dstBase、没有合法 conflictIndex 的记录视为不完整，拒绝还原。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    manifest, source, _base, landed = _prepared_conflict(tmp_path, occupied=0)
    _rewrite(manifest, lambda action: action.__setitem__("conflictIndex", "0"))

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 2, "半新半旧的记录被静默回退成形状校验"
    assert stats.failed == 1
    assert landed.is_file() and not source.exists()


# ---------------------------------------------------------------------------
# 兼容：旧 manifest 仍按形状校验
# ---------------------------------------------------------------------------


def test_restore_accepts_legacy_manifest_without_conflict_fields(tmp_path):
    """不含新字段的旧 manifest 仍按镜像形状还原（这是格式升级的兼容底线）。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=94))
    base = _mirror_base(source, trash)
    legacy_target = _conflict_name(base, 1)
    legacy_target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, legacy_target)
    manifest = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(source),
                "dst": str(legacy_target),
                "size": SIZE,
                "status": "completed",
            }
        ],
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 0, "旧格式 manifest 被新校验拒绝，破坏了向后兼容"
    assert stats.restored == 1
    assert source.is_file() and not legacy_target.exists()


def test_restore_legacy_manifest_accepts_any_suffix_number(tmp_path):
    """旧格式仍接受任意数字后缀（保持旧行为，不与新格式混用）。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "LICENSE"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=95))
    base = _mirror_base(source, trash)
    legacy_target = base.with_name(base.name + ".dupfind-7")
    legacy_target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, legacy_target)
    manifest = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(source),
                "dst": str(legacy_target),
                "size": SIZE,
                "status": "completed",
            }
        ],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0, "旧格式的无扩展名冲突名被新校验误伤"
    assert source.is_file() and not legacy_target.exists()


# ---------------------------------------------------------------------------
# 不误伤：源文件名本身就像冲突名
# ---------------------------------------------------------------------------

def test_restore_accepts_source_named_like_conflict_suffix(tmp_path):
    """源文件本身叫 ``a.dupfind-1.txt`` 时，无冲突记录（序号 0）必须能还原。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore
    from dupfind.trash import Manifest, TrashManager

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.dupfind-1.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=96))

    plan = TrashManager(str(trash)).plan_target(str(source))
    assert plan.conflict_index == 0, "源文件名里的 .dupfind-1 不应被当成冲突"
    landed = Path(plan.path)
    landed.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, landed)

    manifest = Manifest(str(trash), "")
    manifest.add(
        group_id=1,
        source=str(source),
        target=str(landed),
        size=SIZE,
        status="completed",
        dst_base=plan.base,
        conflict_index=plan.conflict_index,
    )
    manifest.close()

    stats = RestoreStats()
    code = run_restore(Path(manifest.path), RestoreOptions(dry_run=False), stats=stats)
    assert code == 0
    assert source.is_file() and not landed.exists()


# ---------------------------------------------------------------------------
# 写回：还原状态持久化不能丢字段
# ---------------------------------------------------------------------------


def test_restore_persist_keeps_conflict_fields(tmp_path):
    """还原写回快照时必须保留 dstBase/conflictIndex，否则下次校验会退化。"""
    from dupfind.restore import RestoreOptions, run_restore

    manifest, source, base, landed = _prepared_conflict(tmp_path, occupied=1)
    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file() and not landed.exists()

    saved = json.loads(manifest.read_text(encoding="utf-8"))
    action = saved["actions"][0]
    assert action["status"] == "restored"
    assert action["dstBase"] == str(base)
    assert action["conflictIndex"] == 2


# ---------------------------------------------------------------------------
# 端到端：真实 apply 产出的 manifest 一定带新字段
# ---------------------------------------------------------------------------


def test_apply_writes_conflict_fields_end_to_end(cli, tmp_path):
    """真实处置后 manifest 记录 dstBase/conflictIndex，且还原按记录还原。"""
    from harness import COMMIT_FLAGS, apply_report, find_manifests, find_mirrored_file, scan
    from fixture_builder import make_copy_pair

    root = tmp_path / "data"
    root.mkdir()
    keep, dup = make_copy_pair(root, stem="report", ext=".pdf", size=SIZE, seed=91)
    report_path = tmp_path / "report.json"
    assert scan(cli, root, report_path).returncode == 0

    trash = tmp_path / "trash"
    result = apply_report(
        cli, report_path, "--trash", trash, "--keep", "shortest", "--yes", *COMMIT_FLAGS
    )
    assert result.returncode == 0, result.debug()

    manifests = find_manifests(trash)
    assert manifests, "apply 未产出 manifest"
    actions = json.loads(manifests[0].read_text(encoding="utf-8"))["actions"]
    completed = [action for action in actions if action["status"] == "completed"]
    assert completed, "没有 completed 动作"
    for action in completed:
        assert action.get("dstBase"), f"动作缺 dstBase: {action}"
        assert isinstance(action.get("conflictIndex"), int), f"动作缺 conflictIndex: {action}"
        assert not isinstance(action.get("conflictIndex"), bool)
        if action["conflictIndex"] == 0:
            assert action["dst"] == action["dstBase"]
        else:
            assert ".dupfind-" in action["dst"]

    mirror = find_mirrored_file(trash, dup)
    assert mirror is not None and keep.is_file()
