"""目录级判定缓存（PathJudgement）必须与原逐文件判定完全等价。

视图与处置计划按目录缓存保护/隔离区判定，把全盘报告的 realpath 从按文件
降到按目录；这里守住三件事：

* 语义：任何路径（普通、8.3 短名、尾随点、junction、文件名本身是程序数据
  目录名、`/` 或 `..` 拼写）的判定结果与 ``protection_category`` /
  ``protected_reason`` / ``apply._is_in_trash`` 一致；
* 接线：``clusters_with_meta`` 带与不带 judgement 的结果一致；
* 成本：构建视图时每目录只计算一次（``_compute`` 次数与目录数同量级）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from report_fixtures import write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


def _policy():
    from dupfind.protection import default_policy

    return default_policy()


def _make_junction(link: Path, target: Path) -> None:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")


def _assert_same(judgement, path: str, *, policy, trash) -> None:
    """与逐文件原判定比较；基线用**独立** cache，避免探针污染掩盖差异。"""
    from dupfind.apply import _is_in_trash
    from dupfind.protection import protected_reason, protection_category
    from dupfind.safety import CanonicalCache

    baseline = CanonicalCache()
    assert judgement.protection_category(path) == protection_category(path, policy, baseline), path
    assert judgement.protected_reason(path) == protected_reason(path, baseline, policy), path
    assert judgement.in_trash(path) == _is_in_trash(path, trash, baseline), path


def test_judgement_matches_file_level_judgement(tmp_path):
    from dupfind.judgement import PathJudgement
    from dupfind.safety import CanonicalCache

    policy = _policy()
    trash = tmp_path / "trash"
    trash.mkdir()
    judgement = PathJudgement(policy, str(trash), CanonicalCache())

    work = tmp_path / "work"
    regular = write_file(work / "普通.txt", size=32)
    tilde = write_file(work / "备份~1.txt", size=32)
    # 文件名本身是程序数据目录名（与下面的同名目录分开，避免文件/目录冲突）
    appdata_file = write_file(tmp_path / "file-named" / "AppData", size=32)
    in_trash = write_file(trash / "C" / "work" / "普通.txt", size=32)
    outside = write_file(tmp_path / "other" / "x.bin", size=32)
    # 真实目录名含 AppData，用于验证 / 与 \ 两种写法一致
    appdata_dir_file = write_file(work / "AppData" / "a.bin", size=32)

    slash_work = str(work).replace("\\", "/")
    paths = [
        str(regular),
        str(tilde),
        str(appdata_file),
        str(in_trash),
        str(outside),
        str(work / "尾随点."),
        str(tmp_path / "不存在" / "a~2.txt"),
        "C:\\Windows\\System32\\notepad.exe",
        "C:\\pagefile.sys",
        str(appdata_dir_file),
        slash_work + "/AppData/a.bin",
        # .. 拼写与规范拼写指向同一物理目录，但名字分段不同
        str(work / "AppData" / ".." / "AppData" / "a.bin"),
    ]
    for path in paths:
        _assert_same(judgement, path, policy=policy, trash=str(trash))

    # 两种分隔符混用不能互相污染：各自与逐文件判定一致
    _assert_same(judgement, slash_work + "/AppData/b.bin", policy=policy, trash=str(trash))
    _assert_same(judgement, str(work / "AppData" / "b.bin"), policy=policy, trash=str(trash))


def test_judgement_matches_protected_directories(tmp_path):
    """非空的保护判定（软保护根、程序数据目录名）也必须按目录等价。"""
    from dupfind.judgement import PathJudgement
    from dupfind.protection import ProtectionPolicy
    from dupfind.safety import CanonicalCache

    protected_root = tmp_path / "protected"
    protected_root.mkdir()
    protected_file = write_file(protected_root / "a.bin", size=32)
    appdata_file = write_file(tmp_path / "AppData" / "b.bin", size=32)
    # soft_exclude 必须显式给一个不存在的目录：留空会让 __post_init__ 回落到
    # 环境 Temp，而测试文件恰好就在 %TEMP% 下。
    policy = ProtectionPolicy(
        soft=(str(protected_root),),
        soft_exclude=(str(tmp_path / "temp-exclude"),),
    )
    trash = tmp_path / "trash"
    trash.mkdir()
    cache = CanonicalCache()
    judgement = PathJudgement(policy, str(trash), cache)

    assert judgement.protection_category(str(protected_file)) == "soft"
    assert judgement.protected_reason(str(protected_file)) is not None
    assert judgement.protection_category(str(appdata_file)) == "program_data"
    assert judgement.protected_reason(str(appdata_file)) is not None
    for path in (str(protected_file), str(appdata_file)):
        _assert_same(judgement, path, policy=policy, trash=str(trash))


def test_judgement_matches_file_level_through_trash_junction(tmp_path):
    """隔离区本身是 junction 时，目录级判定不能失配。"""
    from dupfind.judgement import PathJudgement
    from dupfind.safety import CanonicalCache

    real = tmp_path / "real-trash"
    real.mkdir()
    inside = write_file(real / "C" / "data" / "a.bin", size=32)
    link = tmp_path / "trash-link"
    _make_junction(link, real)

    policy = _policy()
    judgement = PathJudgement(policy, str(link), CanonicalCache())
    assert judgement.in_trash(str(inside)) is True
    _assert_same(judgement, str(inside), policy=policy, trash=str(link))
    _assert_same(
        judgement,
        str(write_file(tmp_path / "work" / "a.bin", size=32)),
        policy=policy,
        trash=str(link),
    )


def test_judgement_matches_file_level_for_root_junction(tmp_path):
    """父目录经 junction 解析到盘符根时，根文件硬保护不能丢。"""
    from dupfind.judgement import PathJudgement
    from dupfind.safety import CanonicalCache

    link = tmp_path / "rootlink"
    _make_junction(link, Path(tmp_path.anchor))
    pagefile = str(link / "pagefile.sys")

    policy = _policy()
    judgement = PathJudgement(policy, None, CanonicalCache())
    _assert_same(judgement, pagefile, policy=policy, trash=None)
    assert judgement.protection_category(pagefile) == "hard"


def test_probe_name_never_collides_with_real_directory(tmp_path):
    """旧探针名可能恰好是真实隔离区目录名；修复后不能误判同父文件。"""
    from dupfind.judgement import PathJudgement
    from dupfind.safety import CanonicalCache

    data = tmp_path / "data"
    data.mkdir()
    file = write_file(data / "a.bin", size=32)
    trash = data / "__dupfind_judgement_probe__"
    trash.mkdir()
    policy = _policy()
    judgement = PathJudgement(policy, str(trash), CanonicalCache())
    assert judgement.in_trash(str(file)) is False
    _assert_same(judgement, str(file), policy=policy, trash=str(trash))


def test_clusters_with_meta_matches_without_judgement(tmp_path):
    """接线测试：带 judgement 的聚簇结果必须与逐文件基线完全一致。"""
    from dupfind.judgement import PathJudgement
    from dupfind.report import load_report
    from dupfind.report_filter import clusters_with_meta
    from dupfind.safety import CanonicalCache

    first = write_file(tmp_path / "data" / "a.bin", size=16)
    second = write_file(tmp_path / "data" / "b.bin", size=16)
    trash = tmp_path / "trash"
    trash.mkdir()
    report = write_report(tmp_path, [[first, second]], size=16)
    group = load_report(report).groups[0]
    policy = _policy()

    base = clusters_with_meta(group, policy=policy, trash=str(trash), cache=CanonicalCache())
    fast = clusters_with_meta(
        group,
        policy=policy,
        trash=str(trash),
        cache=CanonicalCache(),
        judgement=PathJudgement(policy, str(trash)),
    )
    assert [(item.protected, item.in_trash) for item in base.clusters] == [
        (item.protected, item.in_trash) for item in fast.clusters
    ]
    assert base.block_reason == fast.block_reason
    assert base.recommended_keep == fast.recommended_keep
    assert base.actionable == fast.actionable


def test_directory_cache_computes_once_per_directory(tmp_path, monkeypatch):
    """构建视图时每目录只计算一次，而不是每个文件一次。"""
    from dupfind.judgement import PathJudgement
    from dupfind.report import load_report
    from dupfind.web.report_view import build_view

    dirs = 100
    per_dir = 10
    root = tmp_path / "data"
    root.mkdir()
    groups = []
    for index in range(dirs):
        directory = root / f"dir{index:03d}"
        files = [write_file(directory / f"f{n}.bin", size=16) for n in range(per_dir)]
        for start in range(0, per_dir, 2):
            groups.append([files[start], files[start + 1]])
    report = write_report(tmp_path, groups, size=16)

    computed: list[str] = []
    original = PathJudgement._compute

    def counting(self, probe: str):
        computed.append(probe)
        return original(self, probe)

    monkeypatch.setattr(PathJudgement, "_compute", counting)

    document = load_report(report)
    view = build_view(document, policy=_policy(), trash=str(tmp_path / "trash"))
    assert len(view["groups"]) == len(groups)

    file_count = dirs * per_dir
    assert len(computed) < file_count, f"_compute {len(computed)} 次，未按目录复用（文件 {file_count} 个）"
    assert len(computed) <= dirs + 50, f"_compute {len(computed)} 次，目录 {dirs} 个"
