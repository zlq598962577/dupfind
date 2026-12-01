"""基准目录（reference）：配置、路径判定、组标记、处置强制与 Web 端点。

核心承诺：

* 基准目录**不是保护**——它不阻止清理别处的副本，只决定「组内保留谁」；
* 基准目录里的那份一定保留，且由服务端强制（``plan_group`` 强制 keeper、
  ``_Executor._precheck`` 兜底），前端只做展示；
* 改动基准目录**不能**改变 ``ProtectionVersion``，否则会被误判成保护范围
  变化而让未执行的预览全部 409。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from dupfind.config import Config, ConfigError, load_config
from dupfind.judgement import PathJudgement
from dupfind.protection import ProtectionPolicy
from dupfind.report import ReportDocument, ReportFile, ReportGroup
from dupfind.report_filter import clusters_with_meta

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096
MTIME = 1_700_000_000.0

#: 一套不存在的「基准目录」路径：判定只做路径规约，不需要真实存在。
LIBRARY = r"D:\Library"


def _file(path: str, *, file_id: str, size: int = SIZE, mtime: float = MTIME) -> ReportFile:
    return ReportFile(
        path=path,
        size_on_disk=size,
        normalized_name=os.path.basename(path),
        mtime=mtime,
        file_id=file_id,
        shared=False,
        unstable=False,
    )


def _group(files, *, group_id: int = 1, size: int = SIZE) -> ReportGroup:
    return ReportGroup(id=group_id, status="confirmed", size=size, savings_bytes=size, files=files)


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "dupfind.toml"
    path.write_text(body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def test_config_parses_reference_dirs(tmp_path):
    path = _write_config(
        tmp_path,
        '[reference]\ndirs = ["D:\\\\Library", "E:\\\\Photos"]\n',
    )
    config = load_config(path)
    assert config.reference_dirs == [r"D:\Library", r"E:\Photos"]


def test_config_reference_table_is_optional(tmp_path):
    assert load_config(_write_config(tmp_path, "")).reference_dirs == []
    # 空表与没有 dirs 都是「没有基准目录」，不是错误
    assert load_config(_write_config(tmp_path, "[reference]\n")).reference_dirs == []


@pytest.mark.parametrize(
    "entry",
    [
        'dirs = ["relative\\\\dir"]',
        'dirs = ["D:\\\\"]',
        'dirs = ["\\\\server\\\\share"]',
        'dirs = ["D:\\\\ok\\\\x."]',
        'dirs = ["D:\\\\ok\\\\CON"]',
        'dirs = ["D:\\\\ok\\\\a:b"]',
    ],
)
def test_config_rejects_invalid_reference_paths(tmp_path, entry):
    """基准目录与保护目录同一套校验：相对路径、盘符根等必须当场报错。"""
    path = _write_config(tmp_path, f"[reference]\n{entry}\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_config_normalizes_reference_parent_segments(tmp_path):
    path = _write_config(tmp_path, "[reference]\ndirs = ['D:\\\\a\\\\..\\\\b']\n")
    assert load_config(path).reference_dirs == [r"D:\b"]


def test_config_rejects_non_table_reference(tmp_path):
    path = _write_config(tmp_path, 'reference = "D:\\\\Library"\n')
    with pytest.raises(ConfigError):
        load_config(path)


# ---------------------------------------------------------------------------
# 策略层：路径判定与版本不变量
# ---------------------------------------------------------------------------


def _policy(root: str = LIBRARY, **overrides) -> ProtectionPolicy:
    return ProtectionPolicy(reference=(root,), **overrides)


def test_reference_reason_covers_subdirectories():
    policy = _policy()
    assert policy.reference_reason(r"D:\Library\a.bin") is not None
    assert policy.reference_reason(r"D:\Library\sub\deep\a.bin") is not None
    # 命中原因带目录名，界面能解释「为什么保留这一份」
    assert "Library" in policy.reference_reason(r"D:\Library\sub\a.bin")


def test_reference_reason_does_not_match_neighbours():
    policy = _policy()
    assert policy.reference_reason(r"D:\Downloads\a.bin") is None
    # 前缀相同但不是子目录（Library2）不能误命中
    assert policy.reference_reason(r"D:\Library2\a.bin") is None


def test_reference_reason_ignores_case_and_trailing_separator():
    assert _policy(r"D:\Library\\").reference_reason(r"D:\Library\a.bin") is not None
    assert _policy().reference_reason(r"D:\LIBRARY\a.bin") is not None
    assert _policy(r"d:\library").reference_reason(r"D:\Library\sub\a.bin") is not None


def test_reference_reason_is_empty_without_config():
    assert ProtectionPolicy().reference_reason(r"D:\Library\a.bin") is None


def test_reference_is_not_protection():
    """基准目录不改变保护类别：文件不会因此变成「不可移动的受保护文件」。"""
    from dupfind.protection import protection_category

    policy = _policy()
    assert policy.soft_reason(r"D:\Library\a.bin") is None
    assert policy.program_data_reason(r"D:\Library\a.bin") is None
    assert protection_category(r"D:\Library\a.bin", policy) is None


def test_reference_survives_disabled_policy():
    """``enabled=False`` 是软保护排障开关；基准目录是用户显式写下的保留意图。"""
    policy = _policy(enabled=False)
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\a.bin") is None
    assert policy.reference_reason(r"D:\Library\a.bin") is not None


def test_reference_does_not_change_protection_version():
    """基准目录不进 ``policySha256``：改它不该让旧预览全部 409。"""
    base = ProtectionPolicy().version()
    with_reference = _policy().version()
    assert base.same_as(with_reference)
    assert base.policy_sha256 == with_reference.policy_sha256


def test_summary_lists_reference_separately():
    summary = _policy().summary()
    assert summary["reference"] == [LIBRARY]
    assert LIBRARY not in summary["soft"]


def test_from_config_carries_reference_dirs():
    policy = ProtectionPolicy.from_config(Config(reference_dirs=[LIBRARY, LIBRARY]))
    # 重复项去重，比较走规约路径
    assert len(policy.reference) == 1
    assert policy.reference_reason(r"D:\Library\a.bin") is not None


# ---------------------------------------------------------------------------
# 目录级判定缓存
# ---------------------------------------------------------------------------


def test_path_judgement_exposes_reference():
    judgement = PathJudgement(_policy())
    assert judgement.reference_reason(r"D:\Library\sub\a.bin") is not None
    # 同一目录的第二个文件命中目录级缓存，结果一致
    assert judgement.reference_reason(r"D:\Library\sub\b.bin") is not None
    assert judgement.reference_reason(r"D:\Downloads\a.bin") is None


# ---------------------------------------------------------------------------
# 组标记：reference 簇强制作为 keeper
# ---------------------------------------------------------------------------


def test_meta_marks_reference_cluster_as_forced_keeper():
    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    meta = clusters_with_meta(group, policy=_policy())
    by_key = {cluster.key: cluster for cluster in meta.clusters}
    assert by_key["0x1"].reference is not None
    assert by_key["0x1"].movable is False
    assert by_key["0x1"].can_keep is True
    # 普通副本可以移走，但不能被选作 keeper（那会把「原件」移走）
    assert by_key["0x2"].movable is True
    assert by_key["0x2"].can_keep is False
    assert meta.actionable is True
    assert meta.recommended_keep == original
    assert set(meta.freed_by_keeper) == {original}


def test_meta_reports_two_reference_clusters_as_blocked():
    group = _group(
        [
            _file(r"D:\Library\a\a.bin", file_id="0x1"),
            _file(r"D:\Library\b\a.bin", file_id="0x2"),
        ]
    )
    meta = clusters_with_meta(group, policy=_policy())
    assert meta.actionable is False
    assert meta.block_reason is not None and "基准目录" in meta.block_reason


# ---------------------------------------------------------------------------
# 处置强制：plan_group
# ---------------------------------------------------------------------------


def test_plan_group_keeps_reference_cluster():
    from dupfind.apply import plan_group

    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    keep, removals, problem = plan_group(group, "shortest", policy=_policy())
    assert problem is None
    assert [item.path for item in keep] == [original]
    assert [item.path for cluster in removals for item in cluster] == [copy]


def test_plan_group_rejects_two_reference_clusters():
    from dupfind.apply import plan_group

    group = _group(
        [
            _file(r"D:\Library\a\a.bin", file_id="0x1"),
            _file(r"D:\Library\b\a.bin", file_id="0x2"),
        ]
    )
    keep, removals, problem = plan_group(group, "shortest", policy=_policy())
    assert problem is not None and "基准目录" in problem
    assert not keep and not removals


def test_plan_group_rejects_reference_and_protected_conflict():
    """受保护簇与基准簇不是同一簇时两份都不能动，整组无从处置。"""
    from dupfind.apply import plan_group

    protected = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    group = _group([_file(protected, file_id="0x1"), _file(r"D:\Library\a.bin", file_id="0x2")])
    policy = ProtectionPolicy(
        soft=(r"C:\Users\me\AppData\Local",),
        reference=(LIBRARY,),
    )
    keep, removals, problem = plan_group(group, "shortest", policy=policy)
    assert problem is not None and "基准目录" in problem
    assert not keep and not removals


def test_explicit_keeper_cannot_move_reference_file():
    from dupfind.apply import plan_group

    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    keep, removals, problem = plan_group(
        group, "shortest", policy=_policy(), keep_path=copy
    )
    assert problem is not None and "基准目录" in problem
    assert not keep and not removals


def test_explicit_keeper_may_be_the_reference_cluster():
    from dupfind.apply import plan_group

    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    keep, removals, problem = plan_group(
        group, "shortest", policy=_policy(), keep_path=original
    )
    assert problem is None
    assert [item.path for item in keep] == [original]
    assert [item.path for cluster in removals for item in cluster] == [copy]


def test_executor_precheck_refuses_reference_file(tmp_path):
    """执行层兜底：即使 keeper 被伪造，基准目录里的文件也绝不移动。"""
    from dupfind.apply import ApplyOptions, ApplyStats, _Executor

    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    document = ReportDocument(
        version=1,
        path=tmp_path / "report.json",
        root="D:\\",
        partial=False,
        groups=[group],
        raw_scan={"root": "D:\\"},
    )
    options = ApplyOptions(
        trash_dir=str(tmp_path / "trash"), keep_mode="shortest", protection=_policy()
    )
    executor = _Executor(document, options, ApplyStats())
    problem = executor._precheck(group, group.files[0], group.files[1])
    assert problem is not None and "基准目录" in problem


# ---------------------------------------------------------------------------
# 预览令牌链路：基准簇是 keeper，执行端重建一致
# ---------------------------------------------------------------------------


def test_plan_token_round_trip_keeps_reference_cluster(tmp_path):
    from dupfind.apply import ApplyOptions, build_plan
    from dupfind.contracts import ReportFingerprint
    from dupfind.web.plan import build_plan_token, current_protection_version, plan_from_token

    original = r"D:\Library\a.bin"
    copy = r"D:\Downloads\a.bin"
    group = _group([_file(original, file_id="0x1"), _file(copy, file_id="0x2")])
    document = ReportDocument(
        version=1,
        path=os.path.join(r"D:\reports", "r.json"),
        root="D:\\",
        partial=False,
        groups=[group],
        raw_scan={"root": "D:\\"},
    )
    policy = _policy()
    options = ApplyOptions(
        trash_dir=r"D:\trash", keep_mode="shortest", dry_run=False, assume_yes=True,
        protection=policy,
    )
    plan = build_plan(document, options)
    token = build_plan_token(
        document,
        plan,
        report=ReportFingerprint(
            path=r"D:\reports\r.json", size=1, mtime_ns=1, scan_started_at=None
        ),
        protection=current_protection_version(policy),
    )
    assert token.items[0].keep_path == original
    rebuilt = plan_from_token(document, token, trash=r"D:\trash", policy=policy)
    assert rebuilt.group_count == 1
    assert rebuilt.groups[0].keep[0].path == original


# ---------------------------------------------------------------------------
# Web 端点：视图标记与预览跳过码
# ---------------------------------------------------------------------------


@pytest.fixture
def web_setup(tmp_path, web_client):
    from report_fixtures import write_file, write_report
    from web_fixtures import make_app

    library = tmp_path / "Library"
    data = tmp_path / "data"
    original = write_file(library / "报告.pdf")
    copy = write_file(data / "报告.pdf")
    report = write_report(tmp_path, [[original, copy]])
    app = make_app(tmp_path, config=Config(reference_dirs=[str(library)]))
    client = web_client(app)
    return client, report, library, data


def _preview(client, report: Path, trash: Path, **extra):
    payload = {"reportPath": str(report), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    return client.post("/api/apply/preview", json=payload)


def test_report_view_marks_reference_files(web_setup):
    client, report, library, data = web_setup
    response = client.get("/api/report", params={"path": str(report)})
    assert response.status_code == 200, response.text
    body = response.json()
    group = body["groups"][0]
    files = {item["path"]: item for item in group["files"]}
    original = files[str(library / "报告.pdf")]
    copy = files[str(data / "报告.pdf")]
    assert original["reference"] is not None
    assert original["movable"] is False
    assert copy["reference"] is None
    assert copy["movable"] is True
    assert group["referenceFiles"] == 1
    # 基准簇不可移动：可勾选簇只剩副本那一簇
    assert group["movableClusters"] == 1
    metas = {meta["paths"][0]: meta for meta in group["clusterMeta"]}
    assert metas[str(library / "报告.pdf")]["reference"] is not None
    assert metas[str(library / "报告.pdf")]["movable"] is False
    assert metas[str(data / "报告.pdf")]["reference"] is None
    # 保护面板单独列出基准目录，界面据此解释「为什么保留这一份」
    assert body["protection"]["reference"] == [str(library)]


def test_preview_keeps_reference_original_by_default(web_setup, tmp_path):
    client, report, library, data = web_setup
    response = _preview(client, report, tmp_path / "trash")
    assert response.status_code == 200, response.text
    row = response.json()["groups"][0]
    assert row["skipped"] is None
    assert row["keepPath"] == str(library / "报告.pdf")
    assert {item["path"] for item in row["removals"]} == {str(data / "报告.pdf")}


def test_preview_refuses_keeper_that_moves_reference(web_setup, tmp_path):
    client, report, library, data = web_setup
    response = _preview(
        client,
        report,
        tmp_path / "trash",
        items=[{"groupId": 1, "keepPath": str(data / "报告.pdf")}],
    )
    assert response.status_code == 200, response.text
    row = response.json()["groups"][0]
    assert row["skipped"] == "reference"
    assert row["keepPath"] is None
