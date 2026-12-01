"""restore / empty 的行为测试。

重点覆盖四件事：崩溃后从 journal 恢复、幂等、冲突处理、清空时的安全护栏。
"""

from __future__ import annotations

import json
import ntpath
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_builder import DEFAULT_SIZE, content_bytes  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = DEFAULT_SIZE


def _write_manifest(
    trash: Path,
    actions: list[dict],
    *,
    report: str = "report.json",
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


def _trash_target(source: Path, trash: Path) -> Path:
    """apply 的镜像布局：<trash>/<盘符>/<src 相对盘符的路径>。"""
    drive, rest = ntpath.splitdrive(str(source))
    return trash / drive[0].upper() / rest.lstrip("\\")


def _hardlink_or_skip(source: Path, target: Path) -> None:
    """创建硬链接；临时目录在 exFAT/网络盘上时跳过用例，而不是 ERROR。"""
    try:
        os.link(source, target)
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持硬链接")


def _move_to_trash(source: Path, trash: Path) -> Path:
    """模拟 apply 的移动，返回隔离区内的目标路径。"""
    target = _trash_target(source, trash)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)
    return target


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------


def test_restore_moves_files_back(tmp_path):
    """还原后文件回到原位置，隔离区清空。"""
    from dupfind.restore import RestoreOptions, run_restore

    data = tmp_path / "data"
    data.mkdir()
    source = data / "报告.pdf"
    source.write_bytes(content_bytes(SIZE, seed=1))
    original_bytes = source.read_bytes()

    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file() and source.read_bytes() == original_bytes
    assert not target.exists()


def test_restore_dry_run_moves_nothing(tmp_path):
    """dry-run 不移动任何文件。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=2))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=True))
    assert not source.exists() and target.exists(), "dry-run 不应移动文件"


def test_restore_is_idempotent(tmp_path):
    """重复执行 restore 不应报错，也不应产生重复文件。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=3))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=False))
    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 1, "第二次执行没有可还原的动作"
    assert source.is_file()
    assert len(list(source.parent.iterdir())) == 1, "重复还原产生了多余文件"


def test_restore_recovers_from_journal_after_crash(tmp_path):
    """快照未写出（进程被杀）时，journal 仍能完整还原。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=4))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    # 只有 journal，没有快照 —— 模拟 save() 之前崩溃
    trash.mkdir(parents=True, exist_ok=True)
    journal = trash / "manifest-20260101-000000.json.journal"
    journal.write_text(
        json.dumps({"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"})
        + "\n",
        encoding="utf-8",
    )

    code = run_restore(journal, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file(), "journal 中的动作未被还原"


def test_restore_recovers_action_left_pending(tmp_path):
    """移动已发生、但 status 还停在 pending 时，也必须还原。

    apply 的顺序是「写 journal(pending) → 移动 → 标记 completed」。进程在移动
    之后、标记之前被杀，journal 里就只有 pending —— 跳过它文件会永远留在隔离区。
    """
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=15))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "pending"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file(), "停在 pending 的动作被跳过了，文件卡在隔离区"


def test_restore_pending_without_move_is_noop(tmp_path):
    """pending 但移动根本没发生（原文件还在原位）：不应报错，也不应移动任何东西。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=16))
    trash = tmp_path / "trash"
    target = _trash_target(source, trash)  # 隔离区里并不存在

    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "pending"}],
    )
    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 1, "没有可还原的动作时应返回 1"
    assert source.is_file() and source.read_bytes() == content_bytes(SIZE, seed=16)


def test_restore_journal_tolerates_truncated_line(tmp_path):
    """崩溃可能留下半行 JSON，解析时应跳过而不是整份失败。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=5))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    trash.mkdir(parents=True, exist_ok=True)
    journal = trash / "manifest-20260101-000000.json.journal"
    journal.write_text(
        json.dumps({"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"})
        + "\n"
        + '{"groupId": 2, "src": "D:\\\\trunc',  # 半行
        encoding="utf-8",
    )

    code = run_restore(journal, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file()


def test_restore_conflict_skip_keeps_existing(tmp_path):
    """原位置已有文件时，skip 模式不动它。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=6))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    # 原位置被新文件占用
    source.write_bytes(b"NEW CONTENT")
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False, on_conflict="skip"))
    assert code == 1, "冲突跳过属于「没事可做」，不是失败"
    assert source.read_bytes() == b"NEW CONTENT"
    assert target.exists(), "冲突时隔离区文件应保留"


def test_restore_failure_exit_code_is_2(tmp_path):
    """真正的失败（越界路径）退出码为 2，与「没事可做」的 1 区分开。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=12))
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"KEEP")

    trash = tmp_path / "trash"
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(victim), "size": SIZE, "status": "completed"}],
    )
    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 2, "失败应返回 2"


def test_restore_conflict_rename_preserves_both(tmp_path):
    """rename 模式把还原内容另存，两边都保留。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=7))
    original = source.read_bytes()
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    source.write_bytes(b"NEW CONTENT")
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=False, on_conflict="rename"))
    restored = list(source.parent.glob("a.restored-*"))
    assert restored, "未生成另存文件"
    assert restored[0].read_bytes() == original
    assert source.read_bytes() == b"NEW CONTENT"


def test_restore_overwrite_dry_run_does_not_delete(tmp_path):
    """overwrite + dry-run 绝不能删除已存在的原文件 —— 这是不可逆操作。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=9))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    source.write_bytes(b"NEW CONTENT")
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=True, on_conflict="overwrite"))
    assert source.read_bytes() == b"NEW CONTENT", "dry-run 删除了已存在的文件"
    assert target.exists(), "dry-run 移动了隔离区文件"


def test_restore_overwrite_replaces_existing(tmp_path):
    """overwrite 实际执行时用隔离区内容替换原位置文件。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=11))
    original = source.read_bytes()
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    source.write_bytes(b"NEW CONTENT")
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=False, on_conflict="overwrite"))
    assert source.read_bytes() == original
    assert not target.exists()


def test_empty_keeps_manifest_when_payload_fails(tmp_path):
    """清空 payload 失败时，manifest 仍应保留，否则还原记录丢失。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")
    manifest = _write_manifest(trash, [])

    run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    assert manifest.is_file()


def test_restore_rejects_dst_outside_trash(tmp_path):
    """dst 不在该 manifest 的 trash 内时拒绝，防止伪造 manifest 搬运任意文件。"""
    from dupfind.restore import RestoreOptions, run_restore

    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"IMPORTANT")
    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=8))

    trash = tmp_path / "trash"
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(victim), "size": SIZE, "status": "completed"}],
    )

    run_restore(manifest, RestoreOptions(dry_run=False))
    assert victim.exists() and victim.read_bytes() == b"IMPORTANT", "越界路径被搬运了"


def test_restore_directory_processes_all_manifests(tmp_path):
    """传目录时处理其中全部 manifest。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    sources = []
    actions = []
    for index in range(2):
        source = tmp_path / "data" / f"f{index}.bin"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(content_bytes(SIZE, seed=10 + index))
        target = _move_to_trash(source, trash)
        sources.append(source)
        actions.append(
            {"groupId": index, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}
        )
    _write_manifest(trash, actions)

    run_restore(trash, RestoreOptions(dry_run=False))
    assert all(source.is_file() for source in sources)


# ---------------------------------------------------------------------------
# empty
# ---------------------------------------------------------------------------


def test_empty_removes_files_and_keeps_manifests(tmp_path):
    """清空后隔离区文件消失，manifest 默认保留。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "data" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    manifest = _write_manifest(trash, [])

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    assert code == 0
    assert not payload.exists()
    assert manifest.is_file(), "manifest 应默认保留"
    assert trash.is_dir(), "trash 根目录不应被删除"


def test_empty_purge_manifests_removes_them(tmp_path):
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    manifest = _write_manifest(trash, [])

    run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=False))
    assert not payload.exists()
    assert not manifest.exists()


def test_empty_dry_run_deletes_nothing(tmp_path):
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    _write_manifest(trash, [])

    run_empty(str(trash), EmptyOptions(dry_run=True))
    assert payload.is_file(), "dry-run 不应删除文件"


def test_empty_refuses_directory_without_manifest(tmp_path):
    """没有 manifest 的目录不是隔离区 —— 用户很可能把资料目录写错了，必须拒绝。

    ``empty`` 是不可逆的，一旦照删就再也拿不回来。
    """
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    innocent = tmp_path / "照片"
    innocent.mkdir()
    photo = innocent / "旅行.jpg"
    photo.write_bytes(b"JPEGDATA")

    with pytest.raises(RestoreError, match="看起来不是隔离区"):
        run_empty(str(innocent), EmptyOptions(dry_run=False))
    assert photo.is_file(), "非隔离区目录里的文件被删了"


def test_empty_refuses_drive_root(tmp_path):
    """拒绝清空盘符根目录 —— 这是不可逆操作的最后一道护栏。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    with pytest.raises(RestoreError, match="盘符根目录"):
        run_empty("D:\\", EmptyOptions(dry_run=False))


@pytest.mark.parametrize(
    "target",
    [
        "C:\\Windows",
        "C:\\Windows ",
        "C:\\PROGRA~1",
        "C:\\ProgramData",
    ],
)
def test_empty_refuses_system_directories(target):
    """empty 是不可逆操作，绝不能清空系统目录，也不能被等价写法绕过。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    with pytest.raises(RestoreError, match="受保护|盘符根目录"):
        run_empty(target, EmptyOptions(dry_run=False))


def test_forged_trash_field_is_ignored(tmp_path):
    """manifest 里声明的 trash 字段不可信，必须以文件实际位置为准。

    否则伪造 trash="C:\\\\" 就能让任意路径通过「dst 必须在 trash 内」的校验，
    把系统文件搬到攻击者指定的位置。
    """
    from dupfind.restore import RestoreOptions, load_manifest, run_restore

    victim = tmp_path / "victim.dll"
    victim.write_bytes(b"SYSTEM IMPORTANT")
    src = tmp_path / "data" / "innocent.bin"
    src.parent.mkdir()
    trash = tmp_path / "trash"
    trash.mkdir()

    forged = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(src), "dst": str(victim), "size": 16, "status": "completed"}],
    )
    # 手工把 trash 字段改成盘符根目录
    data = json.loads(forged.read_text(encoding="utf-8"))
    data["trash"] = str(Path(tmp_path.anchor))
    forged.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    document = load_manifest(forged)
    assert document.trash == str(trash), "trash 字段不应被 manifest 内容覆盖"

    code = run_restore(forged, RestoreOptions(dry_run=False))
    assert code == 2
    assert victim.exists() and victim.read_bytes() == b"SYSTEM IMPORTANT", "受害者文件被搬走了"


def test_restore_refuses_protected_src(tmp_path, capsys):
    """伪造的 manifest 想把文件写进系统目录，必须拒绝。

    dst 做成合法镜像路径，让 ``protected_reason`` 成为唯一拒绝原因 ——
    否则镜像校验会先拒掉，这条安全分支等于没被测到。
    """
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    protected_src = Path("C:/Windows/System32/evil.dll")
    payload = _trash_target(protected_src, trash)
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")
    manifest = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(protected_src),
                "dst": str(payload),
                "size": 1,
                "status": "completed",
            }
        ],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 2, "写入系统目录的伪造动作未被拒绝"
    assert payload.exists(), "被拒绝时隔离区文件应保留"
    assert "受保护" in capsys.readouterr().out


def test_restore_missing_drive_does_not_crash(tmp_path):
    """原盘符已不存在时，该动作失败但整批还原不中断，隔离区文件保留。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    payload = trash / "Z" / "nonexistent" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 10)
    manifest = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": "Z:\\nonexistent\\a.bin",
                "dst": str(payload),
                "size": 10,
                "status": "completed",
            }
        ],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 2, "失败应返回 2"
    assert payload.exists(), "失败时隔离区文件必须保留"


def test_restore_directory_finds_journal_only_manifest(tmp_path):
    """传目录时，只有 journal、没有快照的 manifest 也必须被发现并还原。

    apply 期间进程被强杀，快照还没写出 —— 这正是 journal 存在的意义。
    """
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=13))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)

    journal = trash / "manifest-20260101-000000.json.journal"
    journal.write_text(
        json.dumps({"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"})
        + "\n",
        encoding="utf-8",
    )

    code = run_restore(trash, RestoreOptions(dry_run=False))
    assert code == 0
    assert source.is_file(), "目录模式漏掉了只有 journal 的 manifest"


def test_empty_purge_keeps_manifests_when_payload_fails(tmp_path):
    """payload 删不掉时不能连 manifest 一起删 —— 那些文件还要靠它还原。

    用「独占句柄占住文件」制造真正的删除失败：只读属性不再是失败原因，
    ``remove_file`` 会先清掉只读位（见下一个用例）。
    """
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.win32 import close_handle, open_exclusive

    trash = tmp_path / "trash"
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")
    manifest = _write_manifest(trash, [])

    handle = open_exclusive(str(payload))
    try:
        code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=False))
    finally:
        close_handle(handle)

    assert code == 2
    assert manifest.is_file(), "删除失败时 manifest 被一并删掉了"
    assert payload.is_file(), "前提不成立：被占用的文件被删掉了，测试没覆盖到失败分支"


def test_empty_removes_readonly_files(tmp_path):
    """只读文件必须能被删掉。

    微信/QQ 收到的文件、很多安装包都带只读位，而 Windows 上 ``os.unlink``
    对只读文件一律返回 ``WinError 5``。不清掉这一位，「清空隔离区」会对
    这类文件全部失败，用户看到的是「永远删不掉」。
    """
    import stat

    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "E" / "wechat" / "NETOBDCBAK5.zip"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    os.chmod(payload, stat.S_IREAD)
    _write_manifest(trash, [])

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))

    assert code == 0, "只读文件导致清空失败"
    assert not payload.exists(), "只读文件没有被删除"
    assert not (trash / "E").exists(), "空目录没有被清理"


def test_empty_reports_why_a_file_could_not_be_removed(tmp_path, capsys):
    """删除失败时要说明是哪个文件、什么原因，否则用户只看到「失败 1」无从下手。"""
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.win32 import close_handle, open_exclusive

    trash = tmp_path / "trash"
    payload = trash / "C" / "locked.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")
    _write_manifest(trash, [])

    handle = open_exclusive(str(payload))
    try:
        run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    finally:
        close_handle(handle)

    output = capsys.readouterr().out
    assert "locked.bin" in output
    assert "[失败]" in output


def test_restore_idempotent_when_journal_present(tmp_path):
    """快照写回后必须清掉 journal，否则 journal 的旧状态会盖掉「已还原」。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=14))
    trash = tmp_path / "trash"
    target = _move_to_trash(source, trash)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )
    journal = trash / "manifest-20260101-000000.json.journal"
    journal.write_text(
        json.dumps({"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"})
        + "\n",
        encoding="utf-8",
    )

    assert run_restore(manifest, RestoreOptions(dry_run=False)) == 0
    assert not journal.exists(), "写回快照后 journal 未清理，旧状态会覆盖已还原状态"
    # 第二次执行：不应再次「还原」一个已经不存在的隔离区文件
    assert run_restore(manifest, RestoreOptions(dry_run=False)) == 1


def test_empty_does_not_follow_junction(tmp_path):
    """隔离区里的 junction 不能被跟随，否则会删到隔离区之外的文件。"""
    import subprocess

    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    trash.mkdir()
    (trash / "real.bin").write_bytes(b"x" * 10)
    _write_manifest(trash, [])

    victim = tmp_path / "victim"
    victim.mkdir()
    important = victim / "important.txt"
    important.write_text("KEEP ME", encoding="utf-8")

    link = trash / "link"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(victim)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")

    run_empty(str(trash), EmptyOptions(dry_run=False))
    assert important.exists(), "junction 被跟随，删到了隔离区之外的文件"
    assert not (trash / "real.bin").exists(), "隔离区内的真实文件应被删除"


def test_empty_prune_does_not_touch_junction_target(tmp_path):
    """清理空目录时绝不能顺着 junction 删到外面去。

    ``os.walk`` 会跟随 junction，随后对 ``trash\\link\\sub`` 调 rmdir 删掉的
    其实是链接指向的外部真实目录 —— 即使 empty 已经跳过了链接本身。
    """
    import subprocess

    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    trash.mkdir()
    _write_manifest(trash, [])
    outside = tmp_path / "outside"
    empty_subdir = outside / "empty_sub"
    empty_subdir.mkdir(parents=True)

    link = trash / "link"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")

    run_empty(str(trash), EmptyOptions(dry_run=False))
    assert empty_subdir.is_dir(), "顺着 junction 删掉了隔离区之外的目录"


def test_empty_prunes_empty_dirs(tmp_path):
    """清空后应删掉空的镜像目录，但保留 trash 根。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    nested = trash / "C" / "deep" / "dir"
    nested.mkdir(parents=True)
    (nested / "a.bin").write_bytes(b"x")
    _write_manifest(trash, [])

    run_empty(str(trash), EmptyOptions(dry_run=False))
    assert not (trash / "C").exists(), "空目录未被清理"
    assert trash.is_dir()


def test_empty_deletes_files_beyond_max_path(tmp_path):
    r"""镜像目录可能超过 260 字符：不带 ``\\?\`` 前缀遍历会漏掉这些文件。

    ``os.walk`` 拿到的是普通路径，深层文件根本列不出来，于是 empty 打印
    「删除 0 个文件」并返回 0，用户以为空间释放了，文件其实还在隔离区。
    """
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.win32 import long_path

    trash = tmp_path / "trash"
    deep = trash / "C"
    for index in range(11):
        deep = deep / (f"p{index:02d}_" + "a" * 18)
    os.makedirs(long_path(str(deep)))
    deep_file = deep / "buried.bin"
    assert len(str(deep_file)) > 260
    with open(long_path(str(deep_file)), "w", encoding="utf-8") as handle:
        handle.write("x" * 10)
    _write_manifest(trash, [])

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    assert code == 0
    assert not os.path.exists(long_path(str(deep_file))), "超过 260 字符的文件没有被删除"
    assert not (trash / "C").exists(), "深层空目录没有被清理"


# ---------------------------------------------------------------------------
# 数据丢失风险（审查发现）
# ---------------------------------------------------------------------------


def test_empty_refuses_nested_lookalike_manifest(tmp_path):
    r"""嵌套的 ``manifest-assets.json`` 是用户数据，不能当成「这是隔离区」的证据。

    否则 ``dupfind empty D:\MyProject`` 会删掉项目里除该文件以外的一切。
    """
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    project = tmp_path / "MyProject"
    assets = project / "assets"
    assets.mkdir(parents=True)
    (assets / "manifest-assets.json").write_text("{}", encoding="utf-8")
    thesis = project / "thesis-final.docx"
    thesis.write_bytes(b"MY THESIS")

    with pytest.raises(RestoreError, match="看起来不是隔离区"):
        run_empty(str(project), EmptyOptions(dry_run=False))
    assert thesis.is_file(), "真实目录里的文件被删了"


def test_empty_preserves_lookalike_manifest_inside_real_trash(tmp_path):
    """真隔离区里若有嵌套的同名文件，它是 payload，不是还原记录。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload_dir = trash / "C" / "proj" / "assets"
    payload_dir.mkdir(parents=True)
    lookalike = payload_dir / "manifest-assets.json"
    lookalike.write_text("{}", encoding="utf-8")
    _write_manifest(trash, [])

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    assert code == 0
    assert not lookalike.exists(), "嵌套的同名文件被误当成 manifest 保留了"


def test_empty_refuses_junction_root(tmp_path):
    """trash 根是 junction 时，os.walk 会顺着它删到外面去，必须拒绝。"""
    import subprocess

    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    real = tmp_path / "RealDocs"
    real.mkdir()
    keep = real / "family-photos.zip"
    keep.write_bytes(b"PHOTOS")
    _write_manifest(real, [])

    link = tmp_path / "trash-link"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(real)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")

    with pytest.raises(RestoreError, match="junction"):
        run_empty(str(link), EmptyOptions(dry_run=False))
    assert keep.is_file(), "顺着 junction 删掉了隔离区之外的文件"


def test_restore_completed_but_in_place_persists_restored(tmp_path):
    """completed 的动作文件已在原位（上次还原后没来得及写快照）：必须落盘，
    否则 manifest 永远停在 completed，状态文件也就永远显示「已处置」。"""
    from dupfind.restore import RestoreOptions, run_restore

    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=31))
    trash = tmp_path / "trash"
    manifest_path = _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(source),
                "dst": str(_trash_target(source, trash)),
                "size": SIZE,
                "status": "completed",
            }
        ],
    )

    code = run_restore(manifest_path, RestoreOptions(dry_run=False))
    assert code == 0
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["actions"][0]["status"] == "restored"


def test_empty_keeps_journal_with_manifests(tmp_path):
    """keep_manifests 时 journal 必须与快照一起保留：崩溃后 journal 才是最新事实。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    manifest_path = _write_manifest(trash, [])
    journal = Path(str(manifest_path) + ".journal")
    journal.write_text("", encoding="utf-8")

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True))
    assert code == 0
    assert manifest_path.is_file()
    assert journal.is_file(), "journal 被当成普通文件删掉了"

    code = run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=False))
    assert code == 0
    assert not manifest_path.exists()
    assert not journal.exists()


# ---------------------------------------------------------------------------
# 按报告 / 按组的还原范围
# ---------------------------------------------------------------------------


def _moved_file(tmp_path: Path, trash: Path, name: str, seed: int) -> tuple[Path, Path]:
    source = tmp_path / "data" / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(content_bytes(SIZE, seed=seed))
    return source, _move_to_trash(source, trash)


def test_restore_filters_by_report(tmp_path):
    """指定报告时只还原该报告的 manifest，另一份报告的记录原样保留。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report_a = tmp_path / "report-a.json"
    report_b = tmp_path / "report-b.json"
    report_a.write_text("{}", encoding="utf-8")
    report_b.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    first = _moved_file(tmp_path, trash, "a.bin", seed=40)
    second = _moved_file(tmp_path, trash, "b.bin", seed=41)
    for index, (report, (source, target)) in enumerate(((report_a, first), (report_b, second))):
        _write_manifest(
            trash,
            [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
            report=str(report),
            name=f"manifest-20260101-00000{index}.json",
        )

    stats = RestoreStats()
    code = run_restore(trash, RestoreOptions(dry_run=False, report=str(report_a)), stats=stats)
    assert code == 0
    assert first[0].is_file() and not first[1].exists()
    assert not second[0].exists() and second[1].is_file(), "另一份报告的文件被误还原"
    assert stats.filtered_manifests == 1


def test_restore_report_filter_skips_relative_report(tmp_path):
    """旧版 manifest 的相对 report 无法可靠解析，按报告还原时必须跳过。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=42)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report="report.json",
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False, report=str(tmp_path / "report.json")), stats=stats)
    assert code == 1
    assert not source.exists() and target.is_file()
    assert stats.filtered_manifests == 1


def test_restore_group_filter_only_touches_selected_group(tmp_path):
    """按组还原只动选中的组，未选中的动作在写回后仍是 completed。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    actions = []
    moved = []
    for index, group_id in enumerate((1, 2), start=50):
        source, target = _moved_file(tmp_path, trash, f"g{group_id}.bin", seed=index)
        actions.append(
            {"groupId": group_id, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}
        )
        moved.append((source, target))
    manifest = _write_manifest(trash, actions, report=str(report))

    stats = RestoreStats()
    code = run_restore(
        manifest,
        RestoreOptions(dry_run=False, report=str(report), group_ids=frozenset({1})),
        stats=stats,
    )
    assert code == 0
    assert moved[0][0].is_file() and not moved[0][1].exists()
    assert not moved[1][0].exists() and moved[1][1].is_file()
    assert stats.filtered_actions == 1
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    status_by_group = {item["groupId"]: item["status"] for item in saved["actions"]}
    assert status_by_group == {1: "restored", 2: "completed"}


def test_restore_group_filter_aggregates_across_manifests(tmp_path):
    """同一个组跨多份 manifest（partial 重试）时，按组还原要全部还原。"""
    from dupfind.restore import RestoreOptions, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    moved = []
    for index in range(2):
        source, target = _moved_file(tmp_path, trash, f"retry{index}.bin", seed=60 + index)
        moved.append((source, target))
        _write_manifest(
            trash,
            [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
            report=str(report),
            name=f"manifest-20260101-00001{index}.json",
        )

    code = run_restore(
        trash, RestoreOptions(dry_run=False, report=str(report), group_ids=frozenset({1}))
    )
    assert code == 0
    assert all(source.is_file() for source, _ in moved)
    assert not any(target.exists() for _, target in moved)


def test_restore_group_filter_cannot_cross_report(tmp_path):
    """组号只在报告内唯一：另一份报告的同号组不能被组过滤命中。"""
    from dupfind.restore import RestoreOptions, run_restore

    report_a = tmp_path / "report-a.json"
    report_b = tmp_path / "report-b.json"
    report_a.write_text("{}", encoding="utf-8")
    report_b.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    first = _moved_file(tmp_path, trash, "a.bin", seed=70)
    second = _moved_file(tmp_path, trash, "b.bin", seed=71)
    for index, (report, (source, target)) in enumerate(((report_a, first), (report_b, second))):
        _write_manifest(
            trash,
            [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
            report=str(report),
            name=f"manifest-20260101-00002{index}.json",
        )

    code = run_restore(
        trash,
        RestoreOptions(dry_run=False, report=str(report_a), group_ids=frozenset({1})),
    )
    assert code == 0
    assert first[0].is_file() and not first[1].exists()
    assert not second[0].exists() and second[1].is_file()


def test_restore_scope_filter_zero_hit_returns_one(tmp_path):
    """过滤后没有任何命中仍是「没事可做」的退出码 1。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=72)
    manifest = _write_manifest(
        trash,
        [{"groupId": 2, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(report),
    )

    stats = RestoreStats()
    code = run_restore(
        manifest,
        RestoreOptions(dry_run=False, report=str(report), group_ids=frozenset({1})),
        stats=stats,
    )
    assert code == 1
    assert stats.filtered_actions == 1
    assert not source.exists() and target.is_file()


def test_restore_rejects_non_mirror_dst(tmp_path):
    """dst 必须与 src 构成镜像路径，否则伪造 manifest 能搬走隔离区里的其他文件。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    source, _ = _moved_file(tmp_path, trash, "a.bin", seed=73)
    source.write_bytes(b"ORIGINAL")  # 原位置重新出现，模拟被别的文件占用
    letter = ntpath.splitdrive(str(source))[0][0].upper()
    wrong = trash / letter / "other" / "a.bin"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"OTHER BATCH")
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(wrong), "size": SIZE, "status": "completed"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 2, "非镜像 dst 未被拒绝"
    assert source.read_bytes() == b"ORIGINAL"
    assert wrong.read_bytes() == b"OTHER BATCH"


def test_restore_counts_already_restored_separately(tmp_path):
    """幂等命中单独计数，预览才能把「真正会移动」和「已在原处」分开。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=74)
    os.replace(target, source)  # 模拟上次还原成功但没来得及写回
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 0
    assert stats.restored == 1
    assert stats.already_restored == 1


def test_restore_reports_state_sync_failure(tmp_path):
    """报告不可读导致状态同步失败时，还原本身成功但要标记 state_synced=False。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    missing_report = tmp_path / "missing-report.json"
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=75)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(missing_report),
    )

    stats = RestoreStats()
    code = run_restore(
        manifest, RestoreOptions(dry_run=False, report=str(missing_report)), stats=stats
    )
    assert code == 0
    assert source.is_file()
    assert stats.state_synced is False


def test_restore_report_filter_skips_unreadable_manifest(tmp_path):
    """按报告还原时，一份损坏的其他批次不能让整批失败。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=76)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(report),
        name="manifest-20260101-000030.json",
    )
    (trash / "manifest-20260101-000031.json").write_text("{not json", encoding="utf-8")

    stats = RestoreStats()
    code = run_restore(trash, RestoreOptions(dry_run=False, report=str(report)), stats=stats)
    assert code == 0
    assert source.is_file()
    assert stats.unreadable_manifests == 1
    assert manifest.is_file()


# ---------------------------------------------------------------------------
# 审查回归：镜像路径、相对 report、状态同步失败
# ---------------------------------------------------------------------------


def test_restore_mirror_accepts_extensionless_conflict_suffix(tmp_path):
    """无扩展名文件的 .dupfind-N 冲突名必须能还原，不能被当成扩展名变化。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "LICENSE"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=80))
    base = _trash_target(source, trash)
    target = base.with_name(base.name + ".dupfind-1")
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0, "无扩展名文件的 .dupfind-N 冲突名被误判为伪造"
    assert source.is_file() and not target.exists()


def test_restore_mirror_normalizes_dot_segments(tmp_path):
    """src/dst 里的 "." 段在 apply 时会原样保留，还原时必须先规约再比较。"""
    from dupfind.restore import RestoreOptions, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=81))
    drive, _ = ntpath.splitdrive(str(source))
    relative = ntpath.relpath(str(source), drive + "\\")
    dot_relative = ntpath.join(ntpath.dirname(relative), ".", ntpath.basename(relative))
    src_text = ntpath.join(drive + "\\", dot_relative)
    dst_text = ntpath.join(str(trash), ntpath.splitdrive(str(source))[0][0].upper(), dot_relative)
    target = Path(dst_text)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": src_text, "dst": dst_text, "size": SIZE, "status": "completed"}],
    )

    code = run_restore(manifest, RestoreOptions(dry_run=False))
    assert code == 0, "含 . 段的合法路径被镜像校验拒绝"
    assert source.is_file() and not target.exists()


def test_restore_report_filter_rejects_relative_report_even_if_cwd_matches(tmp_path, monkeypatch):
    """相对 report 不能按当前 CWD 猜成绝对路径，即使猜中的文件确实存在。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=82)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report="report.json",
    )
    report_path = tmp_path / "report.json"
    report_path.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    stats = RestoreStats()
    code = run_restore(
        manifest, RestoreOptions(dry_run=False, report=str(report_path)), stats=stats
    )
    assert code == 1
    assert stats.filtered_manifests == 1
    assert not source.exists() and target.is_file()


def test_restore_relative_report_marks_state_unsynced(tmp_path):
    """有 report 字段但不是绝对路径时无法可靠同步状态，必须标记未同步。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=83)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report="report.json",
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 0
    assert source.is_file()
    assert stats.state_synced is False


def test_restore_persist_failure_marks_state_unsynced(tmp_path, monkeypatch):
    from dupfind import restore as restore_module
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=84)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(report),
    )
    monkeypatch.setattr(restore_module, "_persist", lambda document: False)

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False, report=str(report)), stats=stats)
    assert code == 0
    assert stats.persist_failures == 1
    assert stats.state_synced is False


def test_restore_single_corrupt_manifest_with_report_raises(tmp_path):
    """显式指定的单个 manifest 读不出来时不能静默当成「没事可做」。"""
    from dupfind.restore import RestoreError, RestoreOptions, run_restore

    trash = tmp_path / "trash"
    trash.mkdir()
    corrupt = trash / "manifest-20260101-000000.json"
    corrupt.write_text("{not json", encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")

    with pytest.raises(RestoreError):
        run_restore(corrupt, RestoreOptions(dry_run=False, report=str(report)))


def test_restore_samefile_completed_is_finalized(tmp_path):
    """src/dst 是同一物理文件（硬链接）时，completed 也要写回并同步状态。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    trash = tmp_path / "trash"
    source = tmp_path / "data" / "a.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(content_bytes(SIZE, seed=90))
    target = _trash_target(source, trash)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(source, target)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False), stats=stats)
    assert code == 0
    assert stats.already_restored == 1
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["actions"][0]["status"] == "restored"


def test_restore_skips_journal_with_invalid_utf8(tmp_path):
    """崩溃留下的半截多字节 UTF-8 不能让预览/还原抛 UnicodeDecodeError。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=91)
    _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(report),
        name="manifest-20260101-000040.json",
    )
    bad = trash / "manifest-20260101-000041.json.journal"
    bad.write_bytes(b'{"groupId": 1, "src": "\xe4\xb8')

    stats = RestoreStats()
    code = run_restore(trash, RestoreOptions(dry_run=False, report=str(report)), stats=stats)
    assert code == 0
    assert source.is_file()
    assert stats.filtered_manifests == 1  # 坏 journal 没有 report，按报告过滤跳过


def test_restore_unreadable_manifest_skips_state_sync(tmp_path):
    """有 manifest 读不出来时，sync 也会漏看它，必须跳过同步而不是误删状态。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=92)
    _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report=str(report),
        name="manifest-20260101-000050.json",
    )
    (trash / "manifest-20260101-000051.json").write_text("{not json", encoding="utf-8")

    stats = RestoreStats()
    code = run_restore(trash, RestoreOptions(dry_run=False, report=str(report)), stats=stats)
    assert code == 0
    assert source.is_file()
    assert stats.unreadable_manifests == 1
    assert stats.state_synced is False, "有坏 manifest 时不能声称状态已同步"


def test_restore_whole_trash_aborts_on_corrupt_manifest(tmp_path):
    """整区还原保持原语义：任何一份 manifest 读不出来都在移动前中止。"""
    from dupfind.restore import RestoreError, RestoreOptions, run_restore

    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=93)
    _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        name="manifest-20260101-000060.json",
    )
    (trash / "manifest-20260101-000061.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(RestoreError):
        run_restore(trash, RestoreOptions(dry_run=False))
    assert not source.exists() and target.is_file(), "中止前不应移动任何文件"


def test_restore_manifest_without_report_requires_whole_trash(tmp_path):
    """没有 report 字段的快照整区可还原，按报告过滤时必须跳过。"""
    from dupfind.restore import RestoreOptions, RestoreStats, run_restore

    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    trash = tmp_path / "trash"
    source, target = _moved_file(tmp_path, trash, "a.bin", seed=94)
    manifest = _write_manifest(
        trash,
        [{"groupId": 1, "src": str(source), "dst": str(target), "size": SIZE, "status": "completed"}],
        report="",
    )

    stats = RestoreStats()
    code = run_restore(manifest, RestoreOptions(dry_run=False, report=str(report)), stats=stats)
    assert code == 1
    assert stats.filtered_manifests == 1
    assert target.is_file()

    assert run_restore(manifest, RestoreOptions(dry_run=False)) == 0
    assert source.is_file()


def test_empty_refuses_fake_manifest_in_user_directory(tmp_path):
    """根下恰好有 manifest-<时间戳>.json 不等于它是隔离区。

    这份假记录没有 trash 字段；旧实现只认文件名，会把整个资料目录当 payload
    永久删除。现在必须拒绝，且文件原样保留。
    """
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    innocent = tmp_path / "照片"
    innocent.mkdir()
    photo = innocent / "旅行.jpg"
    photo.write_bytes(b"JPEGDATA")
    fake = innocent / "manifest-20260101-000000.json"
    fake.write_text(json.dumps({"version": 1, "actions": []}), encoding="utf-8")

    with pytest.raises(RestoreError, match="没有一份是有效的 dupfind 隔离区记录"):
        run_empty(str(innocent), EmptyOptions(dry_run=False))
    assert photo.is_file(), "假 manifest 目录里的文件被删了"
    assert fake.is_file()


def test_empty_accepts_legacy_manifest_with_matching_trash(tmp_path):
    """旧隔离区没有 marker，但 manifest 的 trash 与所在目录一致时仍可清空。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    _write_manifest(trash, [])

    assert run_empty(str(trash), EmptyOptions(dry_run=False)) == 0
    assert not payload.exists()


def test_empty_keeps_new_trash_marker(tmp_path):
    """新建隔离区会写身份标记；empty 必须保留它，否则下次不再被识别。"""
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.trash import TrashManager, trash_marker_path

    trash = tmp_path / "trash"
    TrashManager(str(trash)).ensure()
    marker = Path(trash_marker_path(str(trash)))
    assert marker.is_file(), "新建隔离区没有写身份标记"

    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    _write_manifest(trash, [])

    assert run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=False)) == 0
    assert not payload.exists()
    assert marker.is_file(), "empty 把隔离区身份标记删掉了"


def test_empty_refuses_marker_pointing_to_another_directory(tmp_path):
    """标记必须指向当前目录；把隔离区整体搬走后不能继续清空。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    trash = tmp_path / "trash"
    trash.mkdir()
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    (trash / ".dupfind-trash.json").write_text(
        json.dumps({"version": 1, "trash": str(tmp_path / "elsewhere")}),
        encoding="utf-8",
    )

    with pytest.raises(RestoreError, match="标记指向另一个目录"):
        run_empty(str(trash), EmptyOptions(dry_run=False))
    assert payload.is_file()


def test_move_back_does_not_overwrite_existing_target(tmp_path):
    """rename 冲突分支必须保留两者；目标已存在时返回 False，内容不变。"""
    from dupfind.restore import _move_back

    target = tmp_path / "report.pdf"
    target.write_bytes(b"ORIGINAL")
    incoming = tmp_path / "trash" / "report.pdf"
    incoming.parent.mkdir()
    incoming.write_bytes(b"FROM-TRASH")

    assert _move_back(str(target), str(incoming), replace=False) is False
    assert target.read_bytes() == b"ORIGINAL"
    assert incoming.read_bytes() == b"FROM-TRASH"

    assert _move_back(str(target), str(incoming), replace=True) is True
    assert target.read_bytes() == b"FROM-TRASH"


def test_empty_actual_freed_excludes_external_hardlinks(tmp_path):
    """隔离区里的副本还有外部硬链接时，删除它并不会释放空间。"""
    from dupfind.restore import EmptyOptions, EmptyStats, run_empty

    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 4096)
    external = tmp_path / "external.bin"
    _hardlink_or_skip(source, external)

    trash = tmp_path / "trash"
    payload = trash / "C" / "data" / "source.bin"
    payload.parent.mkdir(parents=True)
    _hardlink_or_skip(source, payload)
    _write_manifest(trash, [])

    stats = EmptyStats()
    assert run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True), stats=stats) == 0
    assert not payload.exists()
    assert source.is_file() and external.is_file(), "外部硬链接不应被删除"
    assert stats.removed_files == 1
    assert stats.removed_bytes == 0, "仍有外部硬链接，实际释放必须是 0"
    assert stats.shared_files == 1
    assert stats.shared_bytes > 0
    assert stats.removed_allocated_bytes > 0
    assert stats.scanned_files == 1
    assert stats.reclaimable_bytes == 0, "有外部硬链接的物理文件不计入预计可释放"


def test_trash_manager_does_not_bless_existing_directory(tmp_path):
    """ensure 只能给「新建」的目录写标记；已存在的资料目录绝不能补标记。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty
    from dupfind.trash import TRASH_MARKER_NAME, TrashManager

    from dupfind.trash import TrashError

    trash = tmp_path / "photos"
    trash.mkdir()
    keep = trash / "IMG_0001.jpg"
    keep.write_bytes(b"x" * 10)

    with pytest.raises(TrashError, match="非隔离区内容"):
        TrashManager(str(trash)).ensure()
    assert not (trash / TRASH_MARKER_NAME).exists(), "ensure 给已存在的目录补了标记"
    with pytest.raises(RestoreError, match="不是隔离区"):
        run_empty(str(trash), EmptyOptions(dry_run=False))
    assert keep.is_file()


def test_trash_marker_supports_long_trash_root(tmp_path):
    """隔离区根路径超过 MAX_PATH 时，marker 仍要能写能读。"""
    from dupfind.trash import TrashManager, read_trash_marker, trash_marker_path
    from dupfind.win32 import long_path

    deep = tmp_path
    for _ in range(5):
        deep = deep / ("d" * 40)
    assert len(str(deep)) > 260, "测试前提不成立：路径不够长"

    try:
        TrashManager(str(deep)).ensure()
        assert os.path.isfile(long_path(trash_marker_path(str(deep))))
        assert read_trash_marker(str(deep)) is not None
        TrashManager(str(deep)).ensure()
    finally:
        # pytest 的临时目录清理走普通路径，先自行用长路径前缀删掉
        shutil.rmtree(long_path(str(deep)), ignore_errors=True)


def test_trash_manager_wraps_marker_write_failure(tmp_path, monkeypatch):
    """marker 写失败（磁盘满/杀软锁）要变成可读的业务错误，而不是裸 OSError。"""
    from dupfind import trash as trash_module

    def boom(path):
        raise OSError("disk full")

    monkeypatch.setattr(trash_module, "write_trash_marker", boom)
    with pytest.raises(trash_module.TrashError, match="无法写入隔离区标记"):
        trash_module.TrashManager(str(tmp_path / "trash")).ensure()


def test_trash_manager_adopts_existing_empty_directory(tmp_path):
    """用户预先 mkdir 的空隔离区也应补上标记；否则 purge 后再也无法识别。"""
    from dupfind.trash import TRASH_MARKER_NAME, TrashManager

    trash = tmp_path / "trash"
    trash.mkdir()
    TrashManager(str(trash)).ensure()
    assert (trash / TRASH_MARKER_NAME).is_file()


def test_trash_manager_accepts_legacy_trash_layout(tmp_path):
    """旧隔离区没有 marker，但根下是 manifest + 盘符镜像目录，应当放行。"""
    from dupfind.trash import TrashManager

    trash = tmp_path / "trash"
    (trash / "C" / "Users").mkdir(parents=True)
    (trash / "manifest-20260101-000000.json").write_text("{}", encoding="utf-8")
    (trash / "manifest-20260101-000000.json.journal").write_text("", encoding="utf-8")

    TrashManager(str(trash)).ensure()


def test_trash_manager_accepts_own_marker_and_rejects_foreign_one(tmp_path):
    """已存在的隔离区：标记指向自己时放行，指向别处时报错。"""
    from dupfind.trash import TRASH_MARKER_NAME, TrashError, TrashManager

    trash = tmp_path / "trash"
    TrashManager(str(trash)).ensure()
    TrashManager(str(trash)).ensure()
    assert (trash / TRASH_MARKER_NAME).is_file()

    other = tmp_path / "other"
    other.mkdir()
    (other / TRASH_MARKER_NAME).write_text(
        json.dumps({"version": 1, "trash": str(trash)}), encoding="utf-8"
    )
    with pytest.raises(TrashError, match="另一个目录"):
        TrashManager(str(other)).ensure()


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ("{not json", "无法读取"),
        ("[]", "格式不正确"),
        ('{"version": 1}', "缺少 trash"),
        ('{"version": 99, "trash": "C:\\\\x"}', "版本不支持"),
    ],
)
def test_empty_refuses_corrupt_marker(tmp_path, payload, match):
    """标记损坏时必须拒绝清空，不能回退成「没有标记」去猜。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    trash = tmp_path / "trash"
    payload_file = trash / "C" / "a.bin"
    payload_file.parent.mkdir(parents=True)
    payload_file.write_bytes(b"x" * 100)
    (trash / ".dupfind-trash.json").write_text(payload, encoding="utf-8")

    with pytest.raises(RestoreError, match=match):
        run_empty(str(trash), EmptyOptions(dry_run=False))
    assert payload_file.is_file()

    from dupfind.trash import TrashError, TrashManager

    with pytest.raises(TrashError, match=match):
        TrashManager(str(trash)).ensure()


def test_empty_rejects_relative_marker_trash_even_from_that_directory(tmp_path, monkeypatch):
    """相对 trash 会按 CWD 解析，不能因为「恰好在该目录里启动」就通过校验。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    trash = tmp_path / "资料"
    payload = trash / "旅行.jpg"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"JPEG")
    (trash / ".dupfind-trash.json").write_text(
        json.dumps({"version": 1, "trash": "."}), encoding="utf-8"
    )

    monkeypatch.chdir(trash)
    with pytest.raises(RestoreError, match="不是本地绝对路径"):
        run_empty(str(trash), EmptyOptions(dry_run=False))
    assert payload.is_file()


def test_empty_rejects_relative_manifest_trash_even_from_that_directory(tmp_path, monkeypatch):
    """旧 manifest 的 trash 是 "." 时同样不能按 CWD 认定为隔离区。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    innocent = tmp_path / "照片"
    photo = innocent / "旅行.jpg"
    innocent.mkdir()
    photo.write_bytes(b"JPEG")
    (innocent / "manifest-20260101-000000.json").write_text(
        json.dumps({"version": 1, "trash": ".", "actions": []}), encoding="utf-8"
    )

    monkeypatch.chdir(innocent)
    with pytest.raises(RestoreError, match="没有一份是有效的 dupfind 隔离区记录"):
        run_empty(str(innocent), EmptyOptions(dry_run=False))
    assert photo.is_file()


def test_empty_rejects_journal_with_relative_paths(tmp_path, monkeypatch):
    """journal 兜底不能接受相对 src/dst —— 它们会按 CWD 解析成任意位置。"""
    from dupfind.restore import EmptyOptions, RestoreError, run_empty

    innocent = tmp_path / "资料"
    keep = innocent / "旅行.jpg"
    innocent.mkdir()
    keep.write_bytes(b"JPEG")
    (innocent / "manifest-20260101-000000.json.journal").write_text(
        json.dumps({"src": "旅行.jpg", "dst": "旅行.jpg", "size": 4}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(innocent)
    with pytest.raises(RestoreError, match="没有一份是有效的 dupfind 隔离区记录"):
        run_empty(str(innocent), EmptyOptions(dry_run=False))
    assert keep.is_file()


def test_empty_keeps_marker_with_changed_case(tmp_path):
    """NTFS 大小写不敏感：改名后的 marker 仍必须被认出来并保留。"""
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.trash import TrashManager

    trash = tmp_path / "trash"
    TrashManager(str(trash)).ensure()
    marker = trash / ".DUPFIND-TRASH.JSON"
    (trash / ".dupfind-trash.json").rename(marker)
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    _write_manifest(trash, [])

    assert run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=False)) == 0
    assert not payload.exists()
    assert marker.is_file(), "empty 把大小写不同的身份标记当 payload 删了"


def test_empty_allows_marker_only_trash_without_manifest(tmp_path):
    """apply 建好隔离区、还没落 manifest 就崩溃时，marker 足以证明身份。"""
    from dupfind.restore import EmptyOptions, run_empty
    from dupfind.trash import TrashManager, trash_marker_path

    trash = tmp_path / "trash"
    TrashManager(str(trash)).ensure()
    payload = trash / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)

    assert run_empty(str(trash), EmptyOptions(dry_run=False)) == 0
    assert not payload.exists()
    assert Path(trash_marker_path(str(trash))).is_file()


def test_restore_rename_retries_after_target_appears(tmp_path, monkeypatch):
    """探测与 rename 之间目标被抢建时，必须换名字重试而不是报失败。"""
    from dupfind import restore as restore_module

    source = tmp_path / "a.bin"
    source.write_bytes(b"ORIGINAL")
    trash = tmp_path / "trash"
    dst = _move_to_trash(source, trash)
    dst.write_bytes(b"FROM-TRASH")
    source.write_bytes(b"ORIGINAL")  # 原位置后来又出现了同名文件
    _write_manifest(
        trash,
        [
            {
                "groupId": 1,
                "src": str(source),
                "dst": str(dst),
                "size": 10,
                "status": "completed",
                "error": None,
            }
        ],
    )

    real = restore_module._conflict_target
    calls: list[str] = []

    def racing(src: str) -> str:
        candidate = real(src)
        if not calls:
            # 模拟另一个进程在探测之后、rename 之前抢建了目标
            Path(candidate).write_bytes(b"COMPETITOR")
        calls.append(candidate)
        return candidate

    monkeypatch.setattr(restore_module, "_conflict_target", racing)
    stats = restore_module.RestoreStats()
    code = restore_module.run_restore(
        str(trash), restore_module.RestoreOptions(dry_run=False, on_conflict="rename"), stats=stats
    )

    assert code == 0 and stats.restored == 1
    assert len(calls) >= 2, "目标被抢建后没有重新生成名字重试"
    assert source.read_bytes() == b"ORIGINAL"
    assert Path(calls[0]).read_bytes() == b"COMPETITOR"
    assert Path(calls[-1]).read_bytes() == b"FROM-TRASH"


def test_empty_accepts_journal_only_trash(tmp_path):
    """崩溃后只剩 journal、没有快照时，合法动作行仍可证明这是隔离区。"""
    from dupfind.restore import EmptyOptions, run_empty

    trash = tmp_path / "trash"
    payload = trash / "C" / "data" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 100)
    journal = trash / "manifest-20260101-000000.json.journal"
    journal.write_text(
        json.dumps(
            {
                "groupId": 1,
                "src": r"C:\data\a.bin",
                "dst": str(payload),
                "size": 100,
                "status": "completed",
                "error": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True)) == 0
    assert not payload.exists()
    assert journal.is_file()


def test_empty_hardlink_group_not_counted_when_one_link_fails(tmp_path):
    """同一物理文件只要有一条链接没删掉，就不能算「已移除」，更不能算释放。"""
    from dupfind.restore import EmptyOptions, EmptyStats, run_empty
    from dupfind.win32 import close_handle, open_exclusive

    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 4096)
    trash = tmp_path / "trash"
    first = trash / "C" / "a.bin"
    second = trash / "C" / "b.bin"
    first.parent.mkdir(parents=True)
    _hardlink_or_skip(source, first)
    _hardlink_or_skip(source, second)
    source.unlink()
    _write_manifest(trash, [])

    handle = open_exclusive(str(first))
    try:
        stats = EmptyStats()
        code = run_empty(
            str(trash), EmptyOptions(dry_run=False, keep_manifests=True), stats=stats
        )
    finally:
        close_handle(handle)

    assert code == 2
    assert stats.removed_files == 1
    assert stats.failed == 1
    # 组内还有一条链接没删掉：不计入「已移除物理文件」的任何字节
    assert stats.removed_bytes == 0
    assert stats.removed_logical_bytes == 0
    assert stats.removed_allocated_bytes == 0
    assert stats.shared_files == 0, "链接还在隔离区内，不是「外部硬链接」"


def test_empty_unknown_allocated_falls_back_to_logical_size(tmp_path, monkeypatch):
    """读不到实际占用时，占用合计按逻辑大小估算，但不计入「实际释放」。"""
    from dupfind import restore as restore_module

    payload = tmp_path / "trash" / "C" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * 1234)
    _write_manifest(tmp_path / "trash", [])
    monkeypatch.setattr(restore_module, "allocated_size", lambda path: None)

    stats = restore_module.EmptyStats()
    code = restore_module.run_empty(
        str(tmp_path / "trash"),
        restore_module.EmptyOptions(dry_run=False, keep_manifests=True),
        stats=stats,
    )

    assert code == 0
    assert stats.removed_files == 1
    assert stats.allocated_unknown_files == 1
    assert stats.removed_allocated_bytes == 1234
    assert stats.removed_bytes == 0
    assert stats.reclaimable_bytes == 0


def test_empty_actual_freed_counts_closed_hardlink_group(tmp_path):
    """隔离区内同一物理文件的全部链接都删除时，只计一次释放量。"""
    from dupfind.restore import EmptyOptions, EmptyStats, run_empty

    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 4096)

    trash = tmp_path / "trash"
    first = trash / "C" / "a.bin"
    second = trash / "C" / "b.bin"
    first.parent.mkdir(parents=True)
    _hardlink_or_skip(source, first)
    _hardlink_or_skip(source, second)
    source.unlink()  # 只剩隔离区内的两条链接
    _write_manifest(trash, [])

    stats = EmptyStats()
    assert run_empty(str(trash), EmptyOptions(dry_run=False, keep_manifests=True), stats=stats) == 0
    assert stats.removed_files == 2
    assert stats.shared_files == 0
    assert stats.removed_bytes > 0
    assert stats.removed_allocated_bytes == stats.removed_bytes
    assert stats.removed_logical_bytes > 0
    assert stats.scanned_files == 2, "扫描计数的是链接数"
    assert stats.scanned_logical_bytes == 4096, "同一物理文件只按一份计入逻辑大小"
    assert stats.reclaimable_bytes == stats.removed_bytes
    assert stats.allocated_unknown_files == 0


# ---------------------------------------------------------------------------
# 旧隔离区认领（--adopt）
# ---------------------------------------------------------------------------


def test_adopt_trash_writes_marker_for_legacy_layout(tmp_path):
    from dupfind.restore import adopt_trash
    from dupfind.trash import TRASH_MARKER_NAME

    trash = tmp_path / "legacy-trash"
    payload = trash / "C" / "data" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(content_bytes(SIZE, seed=120))
    _write_manifest(trash, [])

    marker = Path(adopt_trash(trash))
    assert marker == trash / TRASH_MARKER_NAME
    assert marker.is_file()
    assert payload.is_file(), "认领不能删除隔离区内容"
    saved = json.loads(marker.read_text(encoding="utf-8"))
    assert saved["trash"] == str(trash)

    assert Path(adopt_trash(trash)) == marker, "重复认领应幂等"


def test_adopt_trash_rejects_directory_without_manifest(tmp_path):
    from dupfind.restore import RestoreError, adopt_trash
    from dupfind.trash import TRASH_MARKER_NAME

    folder = tmp_path / "not-a-trash"
    folder.mkdir()
    (folder / "important.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(RestoreError, match="manifest"):
        adopt_trash(folder)
    assert not (folder / TRASH_MARKER_NAME).exists(), "拒绝时不能留下身份标记"


def test_adopt_trash_rejects_foreign_marker(tmp_path):
    from dupfind.restore import RestoreError, adopt_trash
    from dupfind.trash import TRASH_MARKER_NAME

    trash = tmp_path / "trash"
    trash.mkdir()
    _write_manifest(trash, [])
    (trash / TRASH_MARKER_NAME).write_text(
        json.dumps({"version": 1, "trash": str(tmp_path / "other")}, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(RestoreError, match="另一个目录"):
        adopt_trash(trash)
